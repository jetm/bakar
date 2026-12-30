"""bakar mirror subcommand - host-side premirror tarball seeder.

Turns an upstream git URL into a BitBake-compatible mirror tarball entirely
host-side - no kas invocation and no manifest/kas-YAML argument.

The pipeline is:

1. ``git clone --bare --mirror <url> <tempdir>/<project>``
2. rewrite the clone's remote URL without its userinfo, when it has one
3. read the last committer date via ``git log --all -1 --format=%cD``
4. ``tar -czf <partial> --owner oe:0 --group oe:0 --mtime <date> .`` from the clone,
   then rename ``<partial>`` to the final name
5. remove the temporary clone directory

The committer-date ``--mtime`` makes the tarball byte-stable across re-runs of
the same revision, and ``--owner oe:0 --group oe:0`` matches the ownership
BitBake expects in a ``git2_*`` premirror tarball.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Annotated
from urllib.parse import unquote, urlparse

import typer
from rich.markup import escape

import bakar.commands._app as _state
from bakar.commands._app import app, console
from bakar.commands._helpers import _find_workspace_from_cwd
from bakar.fmt import mask_url_userinfo

if TYPE_CHECKING:
    from collections.abc import Generator
    from types import FrameType

# To the last ``@`` of the authority: a password may hold an unquoted ``@``.
_USERINFO = re.compile(r"\A([A-Za-z][A-Za-z0-9+.-]*://)[^/?#]*@")
_URL_HOST_PATH = re.compile(r"\A[A-Za-z][A-Za-z0-9+.-]*://([^/?#]*)([^?#]*)")
# git reads ``[user@]host:path`` as ssh when the colon comes before any slash.
_SCP_HOST_PATH = re.compile(r"\A(?:[^/:]*@)?([^/:]+):(.*)", re.DOTALL)

# The limit of one file name on every file system a DL_DIR is likely to use.
_NAME_MAX_BYTES = 255


def _without_userinfo(url: str) -> str:
    """Return *url* without the ``user:password@`` part."""
    return _USERINFO.sub(r"\1", url)


def _host_and_path(url: str) -> tuple[str, str]:
    """Split *url* into the host with its port, and the path, as BitBake does.

    BitBake has no ``user@host:path`` form; a recipe writes that repository as
    ``git://host/path;protocol=ssh``, so its host and path are returned.
    """
    # The userinfo goes first: a ``;`` in a password would read as the start of the parameters.
    if match := _URL_HOST_PATH.match(_without_userinfo(url).split(";", 1)[0]):
        host = match[1].lower().replace("[", "").replace("]", "").removesuffix(":")
        return host, unquote(match[2]) or "/"
    if match := _SCP_HOST_PATH.match(url):
        return match[1].lower(), "/" + match[2].removeprefix("/")
    return "", url


def mirror_tarball_name(url: str) -> str:
    """Return BitBake's mirror-tarball filename for *url*.

    The same rule as ``urldata_init`` in BitBake's ``git.py``, which looks the
    file up by this name: ``git2_<host><path>.tar.gz`` without the scheme and
    the user, ``:`` in the host and ``/`` and ``*`` in the path as ``.``, a
    space or parenthesis in the path as ``_``, and one leading ``.`` removed.
    For example ``https://github.com/openembedded/meta-openembedded.git``
    becomes ``git2_github.com.openembedded.meta-openembedded.git.tar.gz``.
    """
    host, path = _host_and_path(url)
    stem = host.replace(":", ".") + path.translate(str.maketrans("/* ()", "..___"))
    return f"git2_{stem.removeprefix('.')}.tar.gz"


def resolve_output_dir(output_dir: Path | None, dl_dir: str | None) -> Path:
    """Resolve the directory the mirror tarball is written to.

    Precedence, highest to lowest:

    1. ``output_dir`` - the ``--output-dir`` flag, when supplied.
    2. ``dl_dir`` - the configured ``DL_DIR``, but only when it is a non-empty
       string. ``cfg.dl_dir`` is frequently ``None`` (an unset user-config
       override), so ``None`` or ``""`` falls through.
    3. The current directory.
    """
    if output_dir is not None:
        return output_dir
    if dl_dir:
        return Path(dl_dir)
    return Path.cwd()


def _project_name(url: str) -> str:
    """Return the bare-clone directory name derived from *url*.

    Uses the last path segment with any ``.git`` suffix preserved, falling
    back to ``mirror`` when the URL has no usable path component.
    """
    name = Path(urlparse(url).path).name
    return name or "mirror"


def _print_plain(markup: str) -> None:
    """Print *markup* with its escaped values exactly as they are, so a printed path can be copied."""
    console.print(markup, soft_wrap=True, highlight=False, emoji=False)


def _refuse_destination(dest: Path) -> None:
    """Exit 1 when the tarball cannot or must not be written at *dest*."""
    size = len(os.fsencode(dest.name))
    if size > _NAME_MAX_BYTES:
        _print_plain(
            f"[red]tarball name too long[/]: {size} bytes, and a file name holds at most {_NAME_MAX_BYTES}: "
            f"{escape(dest.name)}"
        )
        raise typer.Exit(code=1)
    # The rename would replace the link itself, for example one into a shared premirror.
    if dest.is_symlink():
        _print_plain(
            f"[red]refusing to replace a symbolic link[/]: {escape(str(dest))} points to "
            f"{escape(str(dest.readlink()))}; remove the link or choose another --output-dir"
        )
        raise typer.Exit(code=1)


@contextlib.contextmanager
def _exit_on_termination() -> Generator[None]:
    """Turn SIGTERM and SIGHUP into ``SystemExit`` so ``finally`` blocks run.

    Their default action ends Python at once. The first signal makes the process
    ignore both, so a second one cannot cut the cleanup short. A signal that is
    already ignored (``nohup``) stays ignored, and outside the main thread no
    handler can be set.
    """
    previous = {}

    def leave(number: int, _frame: FrameType | None) -> None:
        for each in previous:
            signal.signal(each, signal.SIG_IGN)
        raise SystemExit(128 + number)

    if threading.current_thread() is threading.main_thread():
        for number in (signal.SIGTERM, signal.SIGHUP):
            handler = signal.getsignal(number)
            if handler is not signal.SIG_IGN:
                previous[number] = handler
                signal.signal(number, leave)
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def _run(argv: list[str], failure: str, *, cwd: Path | None = None) -> str:
    """Run *argv* and return its stdout; on a non-zero exit print *failure* and exit with that code."""
    proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        # git can repeat the URL, and with it the password, in its error text.
        console.print(f"[red]{failure}[/]\n{escape(mask_url_userinfo(proc.stderr.strip()))}")
        raise typer.Exit(code=proc.returncode)
    return proc.stdout


def _pack_mirror(git_url: str, clone_dir: Path, partial: Path) -> None:
    """Clone *git_url* into *clone_dir* and pack the clone into *partial*."""
    _run(["git", "clone", "--bare", "--mirror", git_url, str(clone_dir)], "git clone failed")

    # git records the URL in the clone's config, which is packed. The remote's name
    # is read back because the user's clone.defaultRemoteName can change it, and from
    # the clone's own config: `git remote` also lists remotes set in the global one.
    clean_url = _without_userinfo(git_url)
    if clean_url != git_url:
        failure = "removing the credentials from the clone failed"
        listing = ["git", "-C", str(clone_dir), "config", "--local", "--name-only", "--get-regexp"]
        url_key = _run([*listing, r"^remote\..*\.url$"], failure).splitlines()[0]
        remote = url_key.removeprefix("remote.").removesuffix(".url")
        _run(["git", "-C", str(clone_dir), "remote", "set-url", remote, clean_url], failure)

    mtime = _run(
        ["git", "-C", str(clone_dir), "log", "--all", "-1", "--format=%cD"], "reading committer date failed"
    ).strip()
    _run(
        ["tar", "-czf", str(partial), "--owner", "oe:0", "--group", "oe:0", "--mtime", mtime, "."],
        "tar failed",
        cwd=clone_dir,
    )


@app.command()
def mirror(
    git_url: Annotated[
        str,
        typer.Argument(help="Upstream git URL to seed a premirror tarball from."),
    ],
    output_dir: Annotated[
        Path | None,
        typer.Option(
            "--output-dir",
            "-o",
            help="Directory to write the tarball to. Defaults to the configured DL_DIR, else the current directory.",
        ),
    ] = None,
) -> None:
    """Seed a BitBake premirror `git2_*.tar.gz` tarball from a git URL.

    Clones the repository bare-and-mirrored into a temporary directory, reads
    the last committer date, and packs a byte-stable tarball owned by `oe:0`.
    Runs entirely on the host; kas is not involved.
    """
    for tool in ("git", "tar"):
        if shutil.which(tool) is None:
            console.print(f"[red]{tool} not found on PATH[/]; install {tool} to use bakar mirror.")
            raise typer.Exit(code=1)

    in_workspace = _find_workspace_from_cwd() is not None
    dl_dir = _state._USER_CONFIG.dl_dir if (_state._USER_CONFIG is not None and in_workspace) else None
    # tar runs inside the clone, so a relative path would be read from there.
    # absolute(), not resolve(): a symbolic link the user typed stays as typed.
    dest_dir = resolve_output_dir(output_dir, dl_dir).absolute()
    dest = dest_dir / mirror_tarball_name(git_url)
    _refuse_destination(dest)
    dest_dir.mkdir(parents=True, exist_ok=True)

    # BitBake takes any file with the final name for a finished mirror, so tar writes
    # elsewhere. tar creates the file itself: mkstemp would make it owner-only. The name
    # does not repeat the final one, which can already be as long as a name may be.
    partial = dest_dir / f".bakar-mirror-{uuid.uuid4().hex}.tmp"
    with _exit_on_termination():
        tmp = Path(tempfile.mkdtemp(prefix="bakar-mirror-"))
        try:
            _pack_mirror(git_url, tmp / _project_name(git_url), partial)
            os.replace(partial, dest)
        finally:
            partial.unlink(missing_ok=True)
            shutil.rmtree(tmp, ignore_errors=True)

    _print_plain(f"[green]wrote[/] {escape(str(dest))}")
