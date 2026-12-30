"""Shared writer of self-contained package repositories.

A self-contained repository holds its RPMs flat beside the ``repodata`` that
indexes them. It is built whole in a sibling directory and swapped in only after
``createrepo_c`` succeeds, so a failed or killed run leaves the previous
repository untouched, and a rebuilt RPM that reuses a file name never replaces a
file the previous metadata still checksums.

Callers decide ownership before calling. Nothing outside ``repo_dir``,
``.<name>.new``, ``.<name>.old`` and ``.<name>.pkglist`` beside it is touched.
"""

from __future__ import annotations

import contextlib
import errno
import os
import shutil
import signal
import stat
import subprocess
import tempfile
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

CREATEREPO_TIMEOUT = 1800.0
_OUTPUT_TAIL_BYTES = 1000


# os.link failures that mean "no hardlink here", where a copy still works. EPERM and
# EACCES cover fs.protected_hardlinks refusing a source the caller does not own.
_LINK_UNSUPPORTED = frozenset({errno.EXDEV, errno.EMLINK, errno.ENOSYS, errno.EPERM, errno.EACCES})


class SelfContainedError(Exception):
    """A self-contained repository could not be written; the message is one line."""


def _place(rpm_name: str, source: Path, dest: Path) -> None:
    """Land ``source`` at ``dest`` without following a symlink, and require a regular file.

    The link does not dereference ``source``; the copy fallback opens it with
    ``O_NOFOLLOW``, so a source swapped for a symlink never puts the target's
    bytes in the overlay. A placed entry that is not a regular file raises
    ``SelfContainedError`` naming the package.
    """
    try:
        try:
            os.link(source, dest, follow_symlinks=False)
        except NotImplementedError:
            _copy_nofollow(rpm_name, source, dest)
        except OSError as exc:
            if exc.errno not in _LINK_UNSUPPORTED:
                raise
            _copy_nofollow(rpm_name, source, dest)
    except OSError as exc:
        raise SelfContainedError(f"cannot place {rpm_name} at {dest}: {exc.strerror or exc}") from exc
    if not stat.S_ISREG(dest.lstat().st_mode):
        raise SelfContainedError(f"{rpm_name} is not a regular file at {source}")


def _copy_nofollow(rpm_name: str, source: Path, dest: Path) -> None:
    try:
        in_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SelfContainedError(f"{rpm_name} is not a regular file at {source}") from exc
        raise
    with os.fdopen(in_fd, "rb") as src:
        st = os.fstat(src.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise SelfContainedError(f"{rpm_name} is not a regular file at {source}")
        out_fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, stat.S_IMODE(st.st_mode))
        with os.fdopen(out_fd, "wb") as out:
            shutil.copyfileobj(src, out)
            os.utime(out.fileno(), ns=(st.st_atime_ns, st.st_mtime_ns))


def _run_createrepo(repo_dir: Path, pkglist: Path, timeout: float) -> None:
    """Index ``repo_dir`` with ``createrepo_c``, listing exactly the files in ``pkglist``.

    The child leads its own process group so a timeout kills it and its helpers,
    and only that group.
    """
    cmd = ["createrepo_c", "--general-compress-type", "gz", "--pkglist", str(pkglist), str(repo_dir)]
    with tempfile.TemporaryFile() as out:
        child = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            child.wait(timeout=timeout)
        except BaseException:
            # A timeout or a keyboard interrupt: kill the group and reap before it propagates.
            with contextlib.suppress(OSError):
                if os.getpgid(child.pid) == child.pid:
                    os.killpg(child.pid, signal.SIGKILL)
            child.wait()
            raise
        if child.returncode != 0:
            # Only the tail is read: the tool can print one warning line per package.
            out.seek(0, os.SEEK_END)
            out.seek(max(0, out.tell() - _OUTPUT_TAIL_BYTES))
            tail = out.read().decode("utf-8", "replace")
            raise subprocess.CalledProcessError(child.returncode, cmd, output=tail)


def write_repository(
    repo_dir: Path,
    rpms: Mapping[str, Path],
    *,
    files: Mapping[str, str] | None = None,
    timeout: float = CREATEREPO_TIMEOUT,
) -> None:
    """Replace ``repo_dir`` with a repository holding exactly ``rpms`` plus ``files``.

    ``rpms`` maps the landed file name to its source; ``files`` maps a file name
    to text written beside them (the callers' ownership markers). Raises
    ``SelfContainedError`` and leaves ``repo_dir`` as it was on any failure.
    """
    name = repo_dir.name
    if not name or name in {".", ".."} or repo_dir.parent == repo_dir:
        raise SelfContainedError(f"cannot write a repository at {repo_dir}: it has no usable name or parent")
    parent = repo_dir.parent
    new = parent / f".{name}.new"
    old = parent / f".{name}.old"
    pkglist = parent / f".{name}.pkglist"
    # A run killed between the two renames leaves the previous repository only as
    # .old; put it back before the stale cleanup below would delete the last good copy.
    if old.exists() and not repo_dir.exists():
        old.rename(repo_dir)
    for stale in (new, old):
        shutil.rmtree(stale, ignore_errors=True)
    pkglist.unlink(missing_ok=True)
    try:
        new.mkdir(parents=True)
        for rpm_name, source in rpms.items():
            _place(rpm_name, source, new / rpm_name)
        for file_name, text in (files or {}).items():
            (new / file_name).write_text(text)
        pkglist.write_text("".join(f"{n}\n" for n in rpms))
        _run_createrepo(new, pkglist, timeout)
        if repo_dir.exists():
            repo_dir.rename(old)
        new.rename(repo_dir)
    except subprocess.CalledProcessError as exc:
        _cleanup(new, pkglist)
        # The failed inputs are removed above, so the tool's own words are the only record of why it refused.
        detail = " ".join(str(exc.output or "").split())
        suffix = f": {detail}" if detail else ""
        raise SelfContainedError(f"{exc.cmd[0]} exited with status {exc.returncode}{suffix}") from exc
    except subprocess.TimeoutExpired as exc:
        _cleanup(new, pkglist)
        raise SelfContainedError(f"createrepo_c timed out after {exc.timeout:g}s") from exc
    except OSError as exc:
        if old.exists() and not repo_dir.exists():
            old.rename(repo_dir)
        _cleanup(new, pkglist)
        raise SelfContainedError(f"cannot write {repo_dir}: {exc}") from exc
    except BaseException:
        # An interrupt propagates, but the previous repository and the temporary names are put right first.
        if old.exists() and not repo_dir.exists():
            old.rename(repo_dir)
        _cleanup(new, pkglist)
        raise
    pkglist.unlink(missing_ok=True)
    shutil.rmtree(old, ignore_errors=True)


def _cleanup(new: Path, pkglist: Path) -> None:
    """Drop the half-built directory and the list file after a failed build."""
    shutil.rmtree(new, ignore_errors=True)
    pkglist.unlink(missing_ok=True)
