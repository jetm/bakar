"""The bitbake lock ownership-marker protocol: its errors and how the marker is claimed.

Split out of :mod:`bakar.steps.kas_lock`, which keeps the stale-lock clear and
the removal gate and reads these names through this module.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import os
import socket
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from bakar import lock_gate, proc_tree
from bakar.fmt import neutralize

if TYPE_CHECKING:
    from collections.abc import Generator

    from bakar.config import BuildConfig
    from bakar.observability import RunLogger


class LockHeldByPeerError(Exception):
    """Raised by :func:`lock_owner_marker` when a peer host holds the ownership marker."""

    def __init__(self, host: str, marker: Path | None = None) -> None:
        self.host = host
        self.marker = marker
        super().__init__(f"bitbake lock owned by peer host {host!r}")


class LockUnattributableError(LockHeldByPeerError):
    """The marker could not be attributed while a lock is present on a shared filesystem.

    A subclass of :class:`LockHeldByPeerError` so the acquirer call sites in
    :mod:`bakar.steps.kas_build` keep refusing before launch. ``host`` is a
    placeholder, since no host could be read.
    """

    def __init__(self, marker: Path) -> None:
        super().__init__("unknown (marker unreadable)", marker=marker)
        self.args = (
            f"bitbake lock marker {marker} could not be attributed (unreadable or empty) while bitbake.lock is "
            f"present on a shared or unverifiable filesystem; if no build is running on any node, "
            f"delete {marker} and bitbake.lock manually and retry",
        )


class LockMarkerUnsupportedError(LockUnattributableError):
    """The ownership marker could not be published because ``os.link`` failed.

    Subclasses :class:`LockUnattributableError` so the acquirer call sites in
    :mod:`bakar.steps.kas_build` refuse before launch and print the message
    without a traceback. The marker is published by hard link so no reader ever
    sees it empty; a filesystem without hard links (CIFS without unix
    extensions, some FUSE mounts) cannot offer that, and falling back to an
    exclusive create would expose an empty marker that a second node may
    overwrite. BitBake itself needs hard links in its build directory.
    """

    def __init__(self, marker: Path, cause: OSError) -> None:
        super().__init__(marker)
        text = os.strerror(cause.errno) if cause.errno else str(cause)
        if cause.errno in _HARDLINK_UNSUPPORTED_ERRNOS:
            self.args = (
                f"cannot publish bitbake lock ownership marker {marker}: the build directory's filesystem does not "
                f"support hard links ({text}), which the ownership marker needs; build on a filesystem that does",
            )
        else:
            self.args = (
                f"cannot publish bitbake lock ownership marker {marker}: link failed ({text}) and the marker does "
                f"not name this host; the marker is published by hard link, so retry or build on a filesystem "
                f"that supports hard links; if a stale directory view caused this and no build runs on any node, "
                f"delete the marker {marker} by hand",
            )


class LockMarkerOutcomeUnknownError(LockUnattributableError):
    """Publishing the ownership marker failed and whether it landed could not be determined."""

    def __init__(self, marker: Path, cause: OSError | None = None) -> None:
        super().__init__(marker)
        detail = f" ({_errno_text(cause)})" if cause is not None else ""
        self.args = (
            f"the outcome of publishing bitbake lock ownership marker {marker} could not be determined{detail}; it "
            f"may name this host, and re-running bakar here clears it; if no build runs on any node, delete the "
            f"marker {marker} by hand",
        )


class LockMarkerFileError(LockUnattributableError):
    """A marker file operation failed before anything was published (or while removing it).

    Raised for the temp-file create, write, mode change, the marker's
    directory, and the removal of this node's own marker, so no bare
    ``OSError`` escapes :func:`lock_owner_marker` or the stale-lock clear.
    """

    def __init__(
        self, marker: Path, cause: OSError, action: str = "publish the marker", *, subject: str | None = None
    ) -> None:
        super().__init__(marker)
        if subject is not None:
            # A stale lock or socket, not the marker: name that file and say it was left in place.
            self.args = (
                f"cannot {action} {marker}: {_errno_text(cause)}; the {subject} was left as it was. "
                f"If no build runs on any node, delete {marker} by hand and retry.",
            )
            return
        published = "nothing was published" if action == "publish the marker" else "the marker was left as it was"
        self.args = (
            f"cannot {action} for bitbake lock ownership marker {marker}: {_errno_text(cause)}; {published}. "
            f"{lock_gate.manual_clear_hint(marker)}",
        )


def _errno_text(exc: OSError) -> str:
    return os.strerror(exc.errno) if exc.errno else str(exc)


_MARKER_REREAD_DELAY_S = 0.2
_MARKER_CREATE_ATTEMPTS = 3

# errnos from link(2) meaning the filesystem has no hard links (CIFS without
# unix extensions, some FUSE); EXDEV is deliberately absent, the temp file
# shares the marker's directory. Used only to pick the refusal wording.
_HARDLINK_UNSUPPORTED_ERRNOS = frozenset({errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP})


def _chmod_to_umask_default(path: Path) -> None:
    """Give a mkstemp file (mode 0600) the mode ``open(path, "x")`` would have used.

    A peer node running as another uid must be able to read the published
    marker; an unreadable one is refused as unattributable.
    """
    umask = os.umask(0)
    os.umask(umask)
    path.chmod(0o666 & ~umask)


def _marker_names_host(marker: Path, local_host: str) -> bool:
    """True when ``marker`` exists and holds exactly ``local_host``."""
    try:
        return marker.read_bytes().decode("utf-8", errors="replace") == local_host
    except OSError:
        return False


def _link_landed(tmp: Path, marker: Path, local_host: str) -> bool | None:
    """After a failed ``os.link``, report whether the link landed: True, False, or None when unprovable.

    True when the marker names this host, the temp file gained a second name,
    or both paths are the same inode. False when the temp file is readable and
    the marker is absent or another inode. None on any other OSError, so the
    caller refuses with the marker named instead of guessing.
    """
    if _marker_names_host(marker, local_host):
        return True
    try:
        tmp_stat = os.stat(tmp)
        if tmp_stat.st_nlink >= 2:
            return True
        try:
            marker_stat = os.stat(marker)
        except FileNotFoundError:
            return False
        return os.path.samestat(tmp_stat, marker_stat)
    except OSError:
        return None


def _write_temp_marker(marker: Path, local_host: str) -> Path:
    """Write ``local_host`` to a unique temp file beside ``marker``; any OSError becomes a refusal.

    Nothing is published here, so a failure leaves no temp file behind and
    raises :class:`LockMarkerFileError` instead of a bare ``OSError``.
    """
    tmp: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(dir=str(marker.parent), prefix=f".{marker.name}.")
        tmp = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(local_host)
        _chmod_to_umask_default(tmp)
    except OSError as exc:
        if tmp is not None:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
        raise LockMarkerFileError(marker, exc) from exc
    return tmp


def _create_marker_exclusive(marker: Path, local_host: str) -> bool:
    """Create ``marker`` holding ``local_host`` in one step; False when it already exists.

    The content is written to a temp file in the marker's directory and
    hard-linked to the marker path, so no reader on any node ever sees an
    empty marker. ``os.link`` fails with ``FileExistsError`` when the target
    exists. Any other ``OSError`` may be the NFS lost-reply case where the link
    succeeded but the reply did not arrive: the marker then already holds
    ``local_host`` and counts as created. Otherwise the failure raises
    :class:`LockMarkerUnsupportedError` (hard links unsupported, or an I/O
    error): the marker is never published by any path that exposes it empty.
    """
    tmp = _write_temp_marker(marker, local_host)
    try:
        try:
            os.link(tmp, marker)
        except FileExistsError:
            return False
        except OSError as exc:
            landed = _link_landed(tmp, marker, local_host)
            if landed:
                return True
            if landed is None:
                raise LockMarkerOutcomeUnknownError(marker, exc) from exc
            raise LockMarkerUnsupportedError(marker, exc) from exc
        return True
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def _replace_marker(marker: Path, local_host: str) -> None:
    """Atomically overwrite ``marker`` with ``local_host`` (temp file + ``os.replace``)."""
    tmp = _write_temp_marker(marker, local_host)
    try:
        try:
            os.replace(tmp, marker)
        except OSError as exc:
            if _marker_names_host(marker, local_host):
                return
            raise LockMarkerOutcomeUnknownError(marker, exc) from exc
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def _claim_existing_marker(cfg: BuildConfig, marker: Path, local_host: str) -> None:
    """Take over an ownership marker that already exists, or refuse.

    Every decision comes from one :func:`lock_gate.read_marker` classification
    per read, so the torn/garbled rules live in one place. Returns once the
    marker holds ``local_host``; raises when it cannot be attributed to this host.

    - A different host's name -> :class:`LockHeldByPeerError`.
    - This host's name -> left as it is: it already attributes the lock here.
    - Readable but garbled -> replaced: a peer publishes by hard link, so a
      live peer's marker is never garbled; only a crash leaves one.
    - Unreadable or empty, still so after one re-read -> the lock gate is
      consulted once and ANY refusal is honoured; only a ``None`` verdict
      (confirmed-local filesystem) replaces. On a network or unverifiable
      build directory the marker may belong to a live peer whose write is not
      yet visible, so it is never overwritten.
    - Absent (it vanished since the failed create) -> the exclusive create is
      retried, up to ``_MARKER_CREATE_ATTEMPTS`` times, and never replaced
      non-exclusively; still not created -> :class:`LockUnattributableError`.
    """
    for _attempt in range(_MARKER_CREATE_ATTEMPTS):
        state, owner = lock_gate.read_marker(cfg)
        if state in ("unreadable", "empty"):
            time.sleep(_MARKER_REREAD_DELAY_S)
            state, owner = lock_gate.read_marker(cfg)
        if state == "absent":
            if _create_marker_exclusive(marker, local_host):
                return
            continue
        if state == "owner" and owner is not None and owner != local_host:
            raise LockHeldByPeerError(owner, marker=marker)
        if state == "owner" and owner == local_host:
            return
        if state in ("unreadable", "empty"):
            refusal = lock_gate.lock_mutation_guard(cfg)
            if refusal is not None:
                if refusal.reason == "peer-held" and refusal.host:
                    raise LockHeldByPeerError(refusal.host, marker=marker)
                raise LockUnattributableError(marker)
        _replace_marker(marker, local_host)
        return
    raise LockUnattributableError(marker)


def peer_lock_reason(exc: LockHeldByPeerError) -> str:
    """Failure reason for a peer-held bitbake lock.

    An unattributable marker has only a placeholder host, so its own message is
    logged: it names the marker path and the manual clear. A plain peer reason
    appends the manual-clear hint when the refusal carries its marker. Both
    embed a build-directory path, so they go through :func:`bakar.fmt.neutralize`,
    which strips control characters as well as escaping markup.
    """
    if isinstance(exc, LockUnattributableError):
        return neutralize(exc)
    reason = f"bitbake lock claimed by peer host {neutralize(exc.host)} during acquire; aborting before launch"
    if exc.marker is not None:
        reason += f" {neutralize(lock_gate.manual_clear_hint(exc.marker))}"
    return reason


# One file per process that holds the marker, named ``<pid>.<token>.<host>`` and
# locked for as long as it does. A file nobody has locked belongs to a dead process.
_HOLDERS_DIRNAME = ".bakar-holders"


@contextmanager
def marker_guard(marker: Path) -> Generator[None]:
    """Serialise this host's holder changes and marker removals for one build directory.

    Without it a command could see no other holder, lose the CPU while a build
    adopts the existing marker, and then remove it. The lock is on the build
    directory itself, so there is no guard file to leave behind; the marker
    already keeps other hosts out.
    """
    fd = -1
    try:
        fd = os.open(marker.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError as exc:
        if fd >= 0:
            os.close(fd)
        raise LockMarkerFileError(marker, exc) from exc
    try:
        yield
    finally:
        os.close(fd)


@dataclass
class _Holder:
    """This process's own locked holder file."""

    path: Path
    fd: int

    def withdraw(self) -> None:
        """Unlock and remove the file, and the directory once it is empty. Safe to repeat."""
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1
        with contextlib.suppress(OSError):
            self.path.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            self.path.parent.rmdir()


def _publish_holder(marker: Path, local_host: str) -> _Holder:
    """Create and lock this process's holder file. The caller holds :func:`marker_guard`.

    Also removes files of dead holders on this host, which only the guard makes
    safe: a file is briefly unlocked between its creation and its lock.
    """
    holders = marker.parent / _HOLDERS_DIRNAME
    holder = _Holder(holders / f"{os.getpid()}.{os.urandom(4).hex()}.{local_host}", -1)
    try:
        holders.mkdir(exist_ok=True)
        for path, pid in _local_holder_files(holders, local_host):
            if not _holder_is_live(path, pid):
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)
        holder.fd = os.open(holder.path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o666)
        # Blocking: a prober may hold the shared lock for a moment.
        fcntl.flock(holder.fd, fcntl.LOCK_EX)
    except OSError as exc:
        holder.withdraw()
        raise LockMarkerFileError(marker, exc) from exc
    return holder


def _local_holder_files(holders: Path, local_host: str) -> list[tuple[Path, int]]:
    """``(path, pid)`` of this host's holder files; a peer's pid means nothing here."""
    try:
        paths = sorted(holders.iterdir())
    except OSError:
        return []
    found = []
    for path in paths:
        pid, _, rest = path.name.partition(".")
        if pid.isdecimal() and rest.partition(".")[2] == local_host:
            found.append((path, int(pid)))
    return found


def _holder_is_live(path: Path, pid: int) -> bool:
    """True when ``path`` is locked, or cannot be probed while its ``pid`` is alive.

    Probes with a shared lock, so two probes of a dead holder's file never read
    each other as the holder.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    except FileNotFoundError:
        return False
    except OSError:
        return proc_tree.pid_alive(pid)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return proc_tree.pid_alive(pid)
    finally:
        os.close(fd)
    return False


def marker_holder_pids(marker: Path) -> list[int]:
    """Pids of the live processes on this host inside :func:`lock_owner_marker`, this one included. Never writes."""
    files = _local_holder_files(marker.parent / _HOLDERS_DIRNAME, socket.gethostname())
    return [pid for path, pid in files if _holder_is_live(path, pid)]


def other_marker_holder(marker: Path) -> int | None:
    """Pid of a live marker holder on this host other than this process, else None."""
    return next((pid for pid in marker_holder_pids(marker) if pid != os.getpid()), None)


@contextmanager
def lock_owner_marker(cfg: BuildConfig, log: RunLogger) -> Generator[None]:
    """Claim the TOPDIR's ownership marker for the duration of one bitbake launch.

    On enter: atomically create the marker with its full content (temp file +
    ``os.link``, see :func:`_create_marker_exclusive`) recording this node's
    hostname. If the marker already exists, :func:`_claim_existing_marker`
    decides: a FOREIGN owner raises :class:`LockHeldByPeerError` without
    entering the ``with`` body (the caller must not launch bitbake); an OWN or
    readable-but-GARBLED marker is overwritten atomically and the launch
    proceeds. A marker that is unreadable or empty twice (0.2 s apart) is
    attributed by the lock gate, and any refusal it returns raises: only a
    confirmed-local filesystem lets the launch overwrite it.

    For the whole body this process also keeps a locked holder file (see
    :func:`marker_holder_pids`), published before the marker is claimed, so no
    other command that ends meanwhile removes the marker.

    On exit: the marker is removed IFF no other holder remains, ``bitbake.lock``
    is absent at that point (read fresh, never cached) AND the marker still
    reads exactly this node's hostname - this is NEVER gated on the launch's
    return code or on any exception. A marker a peer rewrote meanwhile, or one
    that cannot be read, belongs to someone else and is left alone. If the lock
    is still present (e.g. the launch was SIGKILLed and bitbake never got to
    clean up), the marker is left in place so the next run's row-3 recovery in
    :func:`clear_stale_bitbake_locks` can reclaim it.
    """
    marker = lock_gate.lock_marker_path(cfg)
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise LockMarkerFileError(marker, exc) from exc
    local_host = socket.gethostname()
    with marker_guard(marker):
        holder = _publish_holder(marker, local_host)
        try:
            if not _create_marker_exclusive(marker, local_host):
                _claim_existing_marker(cfg, marker, local_host)
        except BaseException:
            holder.withdraw()
            raise
    try:
        yield
    finally:
        _release_marker(marker, holder, local_host, log)


def _release_marker(marker: Path, holder: _Holder, local_host: str, log: RunLogger) -> None:
    """Withdraw ``holder``, then remove the marker when nothing else needs it. Never raises."""
    lock = marker.parent / "bitbake.lock"
    try:
        with marker_guard(marker):
            holder.withdraw()
            if not marker_holder_pids(marker) and not lock.exists() and _marker_names_host(marker, local_host):
                marker.unlink(missing_ok=True)
    except (LockMarkerFileError, OSError) as exc:
        holder.withdraw()
        cause = exc.__cause__ if isinstance(exc, LockMarkerFileError) else exc
        if not isinstance(cause, FileNotFoundError):  # the build directory itself is gone
            log.warn(f"could not remove bitbake lock ownership marker {neutralize(marker)}: {neutralize(cause)}")
