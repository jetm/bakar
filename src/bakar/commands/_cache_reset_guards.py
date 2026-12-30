"""What ``bakar clean-cache`` refuses to delete, and the scan of this host for a running build.

``_cache_reset``, its wipe and cluster modules and ``clean_cache`` import this
module, so nothing here may import them back.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import typer

import bakar.commands._app as _state
from bakar import lock_gate, run_discovery
from bakar.commands._app import console
from bakar.commands._tree_removal import _cache_inside_reason, _containment_reason, _unplaceable_reason
from bakar.commands._workspace import _is_workspace_root
from bakar.diagnostics import markup_safe
from bakar.fmt import neutralize, strip_control
from bakar.sccache_cluster import SCCACHE_DIST_DIRS, is_build_process
from bakar.steps import lock_marker

if TYPE_CHECKING:
    from collections.abc import Sequence

_PROC = Path("/proc")


def _log(msg: str) -> None:
    """Print one cold-reset progress line, mirroring the script's ``log`` output."""
    # Stripped first: a control character inside a tag would hide it from the escaping.
    console.print(f"cold-reset: {markup_safe(strip_control(msg))}", highlight=False)


def _bitbake_build_running() -> tuple[bool, str | None]:
    """Return ``(running, evidence)`` if a bitbake build is live on this host.

    The ``--full`` cold-reset kills the sccache client daemon and restarts the
    sccache-dist server machine-wide; doing that mid-build SIGKILLs an in-flight
    compile and aborts the whole build. The build dir passed to ``--full`` does
    not bound the blast radius (the daemon/server ops are host-global and a build
    may run from any workspace), so the guard is a host-wide procfs scan for a
    live bitbake cooker/worker rather than a per-run-dir check. ``evidence`` is
    the matching cmdline, for the refusal message.

    Raises ``OSError`` when the scan read no process at all, or found no build and
    cannot read process 1, because neither says that no build runs.
    """
    scanned = 0
    for proc in _PROC.iterdir():
        if not proc.name.isdigit():
            continue
        try:
            cmdline = (proc / "cmdline").read_bytes()
        except OSError:
            continue
        scanned += 1
        if is_build_process(cmdline.split(b"\x00")):
            return (True, cmdline.replace(b"\x00", b" ").decode("utf-8", "replace").strip())
    if not scanned:
        raise OSError(f"no process's command line could be read in {_PROC}")
    # Process 1 is readable by everyone, unless /proc hides the processes of other users.
    (_PROC / "1" / "cmdline").read_bytes()
    return (False, None)


def _link_desc(c: Path) -> str:
    """``<path>``, or ``<link> -> <resolved target>`` when *c* is a symlink."""
    if c.is_symlink():
        return f"{c} -> {c.resolve()}"
    return str(c)


def _is_reset_workspace_root(path: Path) -> bool:
    """``_is_workspace_root``, plus a directory holding ``qcom/``.

    The qcom layout is recognised only by this deletion guard:
    ``_find_workspace_from_cwd`` selects a workspace, and a wider match there
    would change what every other command resolves to.
    """
    return _is_workspace_root(path) or (path / "qcom").is_dir()


def _reset_workspace_from_cwd() -> Path | None:
    """The nearest workspace root at or above the cwd, a ``qcom/`` one included."""
    cur = Path.cwd().resolve()
    return next((c for c in (cur, *cur.parents) if _is_reset_workspace_root(c)), None)


def _refused_wipe_target(target: Path, protected: list[Path]) -> str | None:
    """Why emptying *target* is refused, or None when it is a legitimate cache root.

    Refused: ``/``, the home directory or an ancestor of it, a workspace root,
    and any directory that equals or contains a protected path (the current
    workspace, a build dir). A target nested inside the workspace is not an
    ancestor and stays allowed. All paths must already be resolved.
    """
    if target == Path("/"):
        return "the filesystem root"
    try:
        home = Path.home().resolve()
    except RuntimeError, OSError:
        home = None
    if home is not None and target == home:
        return "the home directory"
    if home is not None and target in home.parents:
        return "an ancestor of the home directory"
    if _is_reset_workspace_root(target):
        return "a workspace root"
    for p in protected:
        if target == p:
            return "a build directory or the working directory"
        if target in p.parents:
            return f"an ancestor of the workspace {p}" if _is_reset_workspace_root(p) else f"an ancestor of {p}"
    return None


def _holds_checkouts(path: Path) -> bool:
    """Whether a directory up to two levels below *path* is a git checkout; True when one cannot be listed.

    Two levels reach ``layers/<repo>``. ``build/`` is the build's own output.
    """
    try:
        children = [c for c in path.iterdir() if c.name != "build" and c.is_dir()]
        return any(
            (child / ".git").exists() or any((below / ".git").exists() for below in child.iterdir())
            for child in children
        )
    except OSError:
        return True


def _has_bitbake_conf(path: Path) -> bool:
    """Whether *path* is recognisably a build directory, a link judged by its target.

    A ``build-*`` name may hold its configuration directly or under ``build/``.
    Any other directory must hold no source tree: a poky checkout or a BSP root
    also has ``build/conf/bblayers.conf``. A link named ``build-*`` is such an
    other directory that may use either place; under ``build/`` it must also hold
    no layer checkout, which a kas work directory does.
    """
    direct = (path / "conf" / "bblayers.conf").is_file()
    nested = (path / "build" / "conf" / "bblayers.conf").is_file()
    if path.resolve().name.startswith("build-"):
        return direct or nested
    if any((path / marker).exists() for marker in (".git", ".repo", "sources")):
        return False
    return direct or (nested and path.name.startswith("build-") and not _holds_checkouts(path))


def _is_emptied_link(build_dir: Path) -> bool:
    """Whether the reset empties the target of *build_dir* and keeps the link.

    A link to anything but a build directory is left alone with its target, which
    is a leftover unless :func:`_is_empty_dir`.
    """
    return build_dir.is_symlink() and _has_bitbake_conf(build_dir)


def _lacks_bitbake_conf(path: Path) -> bool:
    """True for an existing, non-empty directory that is not recognisably a build directory.

    A directory that cannot be listed counts as non-empty, so it is refused.
    """
    return path.is_dir() and not _has_bitbake_conf(path) and not _is_empty_dir(path)


def _is_empty_dir(path: Path) -> bool:
    """Whether *path* is a directory, or a link to one, that was listed and has no entry."""
    try:
        return not any(path.iterdir())
    except OSError:
        return False


def _full_reset_refusal(
    *,
    sstate: tuple[str, Path],
    build: tuple[str, list[Path]],
    ccache: tuple[str, Path | None],
    client_caches: list[Path],
) -> str | None:
    """Why the first unsafe directory is refused, or None.

    Each pair holds the setting's name and what it resolved to; ``client_caches``
    are the sccache client directories, which no setting names. A ccache
    root that is a symlink is left to :func:`_wipe_local_dir`, which refuses it
    at its own step after the others ran, except when the downloads lie in its target.
    """
    # First: resolving a relative path below would judge a directory the build never uses.
    unplaceable = _unplaceable_reason(*sstate)
    if unplaceable is None and ccache[1] is not None:
        unplaceable = _unplaceable_reason(ccache[0], ccache[1])
    if unplaceable is not None:
        return unplaceable
    build_setting, build_dirs = build
    ws = _reset_workspace_from_cwd()
    workspace = [ws] if ws is not None else []
    cache_protected = [*workspace, *(b.resolve() for b in build_dirs)]

    checks = [(*sstate, cache_protected)]
    ccache_setting, ccache_dir = ccache
    if ccache_dir is not None and not ccache_dir.is_symlink():
        checks.append((ccache_setting, ccache_dir, cache_protected))
    checks.extend((build_setting, b, workspace) for b in build_dirs)
    for setting, path, protected in checks:
        reason = _refused_wipe_target(path.resolve(), protected)
        if reason is not None:
            return f"{setting} {_link_desc(path)} is {reason}"

    if build_setting == "BUILD_DIR":
        for b in build_dirs:
            if _lacks_bitbake_conf(b):
                return (
                    f"{build_setting} {_link_desc(b)} is not empty and is not a BitBake build directory "
                    "(name it with --build-dir to remove it anyway)"
                )
    # The reset removes the sccache-dist directories with sudo, so a link there
    # loses the link only, and their root-only contents need not be resolved.
    emptied_links = [b for b in build_dirs if _is_emptied_link(b)]
    trees = [*(b for b in build_dirs if b not in emptied_links), *SCCACHE_DIST_DIRS]
    emptied = [*emptied_links, *([ccache_dir] if ccache_dir is not None else []), *client_caches]
    # The sstate root is kept for its NFS clients, so no other step may take it along.
    # Not _cache_inside_reason: there SSTATE_DIR would win over --sstate-dir.
    reason = _containment_reason([sstate], trees, emptied=emptied)
    if reason is not None:
        return reason
    # The caches are emptied anyway; the downloads are not the reset's to delete.
    user_cfg = _state._USER_CONFIG
    return _cache_inside_reason(
        trees,
        {"DL_DIR": user_cfg.dl_dir if user_cfg is not None else None},
        emptied=[sstate[1], *emptied],
    )


def _marker_topdirs(build_dirs: Sequence[Path], workspaces: Sequence[Path]) -> list[Path]:
    """Every directory whose ownership marker the reset looks at, listed afresh on each call.

    A build directory keeps its marker directly or one level down, a preset builds
    under ``<workspace>/build/<output>``, and a kas file in a subdirectory builds
    next to itself, which is found up to three levels below the workspace. Each
    of *workspaces* is searched this way.
    """
    roots: list[Path] = []
    beside_kas_files: list[Path] = []
    for workspace in workspaces:
        roots += [workspace, *(p for p in workspace.glob("build/*") if p.is_dir())]
        beside_kas_files += [p for depth in (1, 2, 3) for p in workspace.glob("*/" * depth + "build")]
    roots += build_dirs
    topdirs = [topdir for root in roots for topdir in run_discovery.workspace_topdirs(root)]
    return list(dict.fromkeys([*build_dirs, *topdirs, *beside_kas_files]))


def _marker_holder_here(build_dirs: Sequence[Path], workspaces: Sequence[Path]) -> str | None:
    """Name the first live process on this host that holds a build directory's marker, or None.

    It holds the marker before bitbake starts, when the process scan sees no build yet.
    """
    for topdir in _marker_topdirs(build_dirs, workspaces):
        pid = lock_marker.other_marker_holder(lock_gate.marker_path(topdir))
        if pid is not None:
            return f"process {pid} holds the build directory {topdir}"
    return None


def _refuse_if_build_running_here(build_dirs: Sequence[Path] = (), workspaces: Sequence[Path] = ()) -> None:
    """Exit 1 when a build runs on this host, or when the scan cannot tell.

    A process that holds the marker of one of *build_dirs*, or of a build directory
    of *workspaces*, counts as a build. With neither given, only the scan decides.
    """
    try:
        running, evidence = _bitbake_build_running()
    except OSError as exc:
        console.print(
            f"[red]Refusing --full: could not check this host for a running bitbake build[/] ({neutralize(exc)}); "
            "nothing was removed. Pass --force to reset without the check.",
            highlight=False,
            soft_wrap=True,
        )
        raise typer.Exit(code=1) from exc
    if running:
        console.print(
            "[red]Refusing --full: a bitbake build is running.[/] The cold-reset "
            "restarts the sccache-dist server and would abort it.\n"
            f"[dim]{neutralize(evidence)}[/]\n"
            "Stop the build (`bakar stop`) and retry, or pass --force to override.",
            highlight=False,
        )
        raise typer.Exit(code=1)
    holder = _marker_holder_here(build_dirs, workspaces)
    if holder is not None:
        console.print(
            f"[red]Refusing --full: a build directory is in use:[/] {neutralize(holder)}; nothing was removed. "
            "Wait for that command or stop it and retry, or pass --force to override.",
            highlight=False,
            soft_wrap=True,
        )
        raise typer.Exit(code=1)


def _build_started_here(build_dirs: Sequence[Path] = (), workspaces: Sequence[Path] = ()) -> bool:
    """Whether the reset must stop midway: a build runs on this host now, or the scan cannot tell.

    Never reads the current directory, which the reset may have removed.
    """
    try:
        running, evidence = _bitbake_build_running()
    except OSError as exc:
        why = f"could not check this host again for a running bitbake build ({exc})"
    else:
        if running:
            why = f"a bitbake build started on this host: {evidence}"
        else:
            holder = _marker_holder_here(build_dirs, workspaces)
            if holder is None:
                return False
            why = f"a build directory is in use now: {holder}"
    console.print(
        f"[red]cold-reset stopped:[/] {neutralize(why)}. The remaining steps are skipped; "
        "run the reset again when no build runs.",
        highlight=False,
        soft_wrap=True,
    )
    return True
