"""The ``bakar clean-cache --full`` cold reset, with the directory resolution and refusal rules.

``clean_cache`` imports this module, so nothing here may import it back.
"""

from __future__ import annotations

import errno
import os
import shutil
import stat
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING

import typer

import bakar.commands._app as _state
from bakar import build_layout
from bakar.commands._app import console
from bakar.commands._helpers import _find_workspace_from_cwd
from bakar.commands._tree_removal import (
    _cache_inside_reason,
    _print_leftover,
    _remove_tree_report,
    _sweep_dead_trash,
    _unplaceable_reason,
)
from bakar.commands._workspace import _is_workspace_root
from bakar.diagnostics import markup_safe
from bakar.fmt import neutralize
from bakar.fsremove import _with_residue, parallel_apply
from bakar.sccache_cluster import (
    RESET_BUSY,
    RESET_UNKNOWN,
    SCCACHE_DIST_DIRS,
    _remote_reset_cmd,
    _reset_dist_server_cmd,
    _resolve_secondaries,
    _sccache_client_cache_dirs,
    build_probe_script,
    is_build_process,
    parse_build_probe,
)
from bakar.ssh_host import require_ssh_host

if TYPE_CHECKING:
    from collections.abc import Callable


def _resolve_sstate_dir(override: Path | None) -> Path | None:
    """Return the effective SSTATE_DIR: CLI override > env var > user config."""
    if override is not None:
        return override
    env_val = os.environ.get("SSTATE_DIR")
    if env_val:
        return Path(env_val)
    cfg = _state._USER_CONFIG
    if cfg is not None and cfg.sstate_dir:
        return Path(cfg.sstate_dir)
    return None


def _resolve_ccache_dir(override: Path | None) -> Path | None:
    """Return the effective ccache dir: CLI override > config shared/explicit > workspace.

    Mirrors :attr:`bakar.config.BuildConfig.effective_ccache_dir`: an explicit
    ``build.ccache_dir`` or ``build.ccache_shared`` selects a shared location;
    otherwise the per-workspace ``<workspace>/ccache`` is used, found by walking
    up from CWD. Returns None when none of these resolve (not in a workspace and
    no shared cache configured), signalling the caller to skip ccache.
    """
    if override is not None:
        return override
    cfg = _state._USER_CONFIG
    shared = (
        build_layout.shared_ccache_dir(cfg.ccache_dir, ccache_shared=cfg.ccache_shared) if cfg is not None else None
    )
    if shared is not None:
        return shared
    ws = _find_workspace_from_cwd()
    return ws / "ccache" if ws is not None else None


# Post-reset distribution verification: servers re-register with the scheduler a
# few seconds after ``systemctl restart``, so poll rather than probe once.
_DIST_VERIFY_RETRIES = 15
_DIST_VERIFY_INTERVAL = 2.0  # seconds between dist-status polls

_PROC = Path("/proc")

# Seconds for a node's answer: its ssh may wait for a typed password, and a loaded /proc scans slowly.
_NODE_ANSWER_TIMEOUT = 300


def _log(msg: str) -> None:
    """Print one cold-reset progress line, mirroring the script's ``log`` output."""
    console.print(f"cold-reset: {markup_safe(msg)}", highlight=False)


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


def _verify_distribution() -> None:
    """Confirm sccache-dist has a ready server after the reset, or warn.

    A cold reset restarts the server; verifying the scheduler sees it again
    before returning stops the command from reporting success while the cluster
    is still down. Non-fatal: re-registration can lag the poll window, so a
    failure is surfaced as a warning rather than a non-zero exit.
    """
    if shutil.which("sccache") is None:
        _log("sccache not on PATH; skipping distribution verification")
        return
    from bakar.probes import probe_cluster

    _log("verifying sccache-dist distribution is back ...")
    for attempt in range(_DIST_VERIFY_RETRIES):
        report = probe_cluster()
        cap = report.capacity
        if report.reachable and cap is not None and cap.num_servers >= 1:
            _log(f"distribution OK: {cap.num_servers} server(s), {cap.num_cpus} cpus")
            return
        if attempt < _DIST_VERIFY_RETRIES - 1:
            time.sleep(_DIST_VERIFY_INTERVAL)
    console.print(
        "[yellow]warning:[/] sccache-dist reported no ready server after the reset; "
        "distribution may be degraded - check `sccache --dist-status`."
    )


def _resolve_build_dirs(override: Path | None) -> list[Path]:
    """Resolve the per-node build dir(s) to wipe.

    Precedence: ``--build-dir`` override, then the ``BUILD_DIR`` env var, then
    every ``build-*`` directory under the workspace found by walking up from CWD.
    Returns [] when none resolve, signalling the caller to skip the build-dir step.
    """
    if override is not None:
        return [override]
    env_val = os.environ.get("BUILD_DIR")
    if env_val:
        return [Path(env_val)]
    ws = _find_workspace_from_cwd()
    if ws is None:
        return []
    return sorted(p for p in ws.glob("build-*") if p.is_dir())


def _remove_child(child: Path) -> tuple[Path, BaseException] | None:
    """Remove one direct child of an emptied root; return ``(path, error)`` on residue.

    A directory goes through ``shutil.rmtree``, which walks by descriptor and
    refuses a symlink, so a symlink a peer swaps into a peer-writable sstate tree
    after listing cannot redirect the delete outside it. The path-based
    :func:`bakar.fsremove.parallel_rmtree` re-resolves names and would follow it.
    An entry already gone (another node emptied it first) is not residue.
    """
    try:
        st = child.lstat()
        if not stat.S_ISDIR(st.st_mode):
            child.unlink()
            return None
    except FileNotFoundError:
        return None
    except OSError as exc:
        return (child, exc)

    errors: list[tuple[Path, OSError]] = []

    def _onexc(func: object, p: str, exc: BaseException) -> None:
        if isinstance(exc, FileNotFoundError):
            return
        if isinstance(exc, OSError):
            errors.append((Path(p), exc.with_traceback(None)))

    shutil.rmtree(child, onexc=_onexc)
    if not errors:
        return None
    # A directory refused as non-empty only repeats the residue below it.
    causes = [e for e in errors if e[1].errno not in (errno.ENOTEMPTY, errno.EEXIST)] or errors
    first_path, first_err = causes[0]
    return (first_path, _with_residue(first_err, len(causes), errors))


def _empty_dir_in_place(path: Path) -> list[tuple[Path, BaseException]]:
    """Delete every child of *path* but keep *path* itself (NFS-safe).

    Removing and recreating an NFS-exported directory swaps its inode and breaks
    every client mount (the secondary sees ESTALE). Emptying its contents in place
    cools the shared cache for all nodes while preserving the export root. Creates
    *path* first when absent - bakar doctor needs it to exist.

    Returns ``(path, error)`` for each child that could not be fully removed, or
    the root itself when it cannot be created or listed; an empty list means
    *path* is now empty. Children are removed across the shared pool, each by
    :func:`_remove_child`.
    """
    try:
        path.mkdir(parents=True, exist_ok=True)
        children = list(path.iterdir())
    except OSError as exc:
        return [(path, exc)]
    results = parallel_apply(children, _remove_child, f"Emptying {neutralize(path.name)}/", show_eta=False)
    return [r for r in results if r is not None]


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


def _lacks_bitbake_conf(path: Path) -> bool:
    """True for an existing, non-empty directory that is not recognisably a build directory.

    A ``build-*`` name may hold its configuration directly or under ``build/``.
    Any other directory must hold it directly and no source tree: a poky
    checkout or a BSP root also has ``build/conf/bblayers.conf``.
    A directory that cannot be listed counts as non-empty, so it is refused.
    """
    if not path.is_dir():
        return False
    direct = (path / "conf" / "bblayers.conf").is_file()
    if path.resolve().name.startswith("build-"):
        if direct or (path / "build" / "conf" / "bblayers.conf").is_file():
            return False
    elif direct and not any((path / marker).exists() for marker in (".git", ".repo", "sources")):
        return False
    try:
        return any(path.iterdir())
    except OSError:
        return True


def _sstate_setting() -> str:
    """Name of the setting ``_resolve_sstate_dir`` reads when no flag is given."""
    return "SSTATE_DIR" if os.environ.get("SSTATE_DIR") else "sstate_dir"


def _build_dir_setting(override: Path | None) -> str:
    """Name of the source ``_resolve_build_dirs`` takes its directories from."""
    if override is not None:
        return "--build-dir"
    return "BUILD_DIR" if os.environ.get("BUILD_DIR") else "build directory"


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
    # The caches are emptied anyway; the downloads are not the reset's to delete.
    user_cfg = _state._USER_CONFIG
    # The reset removes the sccache-dist directories with sudo, so a link there
    # loses the link only, and their root-only contents need not be resolved.
    return _cache_inside_reason(
        [*build_dirs, *SCCACHE_DIST_DIRS],
        {"DL_DIR": user_cfg.dl_dir if user_cfg is not None else None},
        emptied=[
            sstate[1],
            *([ccache_dir] if ccache_dir is not None else []),
            *client_caches,
        ],
    )


def _wipe_local_dir(c: Path, extra_protected: list[Path] | None = None) -> int:
    """Wipe a local cache dir; return the leftover count.

    A symlinked root is resolved and its target emptied in place, keeping the
    link: removing only the link would report the cache removed while every
    cached object in the target stays warm. A target that
    :func:`_refused_wipe_target` rejects is refused and counted as a leftover,
    so a cache link cannot be pointed at the workspace.
    """
    if not c.is_symlink():
        return 0 if _remove_tree_report(c, f"Removing {neutralize(c.name)}/") else 1
    target = c.resolve()
    if not target.is_dir():
        _log(f"{neutralize(c)} is a symlink that does not reach a directory; nothing to wipe")
        return 0
    protected = [p.resolve() for p in (extra_protected or [])]
    ws = _find_workspace_from_cwd()
    if ws is not None:
        protected.append(ws.resolve())
        protected.extend(b.resolve() for b in ws.glob("build-*") if b.is_dir())
    reset_ws = _reset_workspace_from_cwd()
    if reset_ws is not None:
        protected.append(reset_ws)
    reason = _refused_wipe_target(target, protected)
    if reason is not None:
        shown_link, shown_target, shown_why = neutralize(c), neutralize(target), neutralize(reason)
        console.print(
            f"[red]refusing to empty[/] {shown_link} -> {shown_target}: the target is {shown_why}",
            highlight=False,
        )
        return 1
    leftover = _empty_dir_in_place(target)
    for path, err in leftover:
        _print_leftover(target, path, err)
    if not leftover:
        shown_target, shown_link = neutralize(target), neutralize(c)
        console.print(f"[green]emptied[/] {shown_target} (via symlink {shown_link})", highlight=False)
    return len(leftover)


def _refuse_if_build_running_here() -> None:
    """Exit 1 when a bitbake build runs on this host, or when the scan cannot tell."""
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


def _build_started_here() -> bool:
    """Whether the reset must stop midway: a build runs on this host now, or the scan cannot tell."""
    try:
        running, evidence = _bitbake_build_running()
    except OSError as exc:
        why = f"could not check this host again for a running bitbake build ({exc})"
    else:
        if not running:
            return False
        why = f"a bitbake build started on this host: {evidence}"
    console.print(
        f"[red]cold-reset stopped:[/] {neutralize(why)}. The remaining steps are skipped; "
        "run the reset again when no build runs.",
        highlight=False,
        soft_wrap=True,
    )
    return True


def _valid_nodes(nodes: list[str]) -> list[str]:
    """The *nodes* ssh can take as a destination; every other one is named and dropped."""
    valid: list[str] = []
    for node in nodes:
        try:
            valid.append(require_ssh_host(node, what="secondary node"))
        except ValueError as exc:
            _log(f"{neutralize(exc)}; it will not be reset")
    return valid


def _ask_nodes(nodes: list[str]) -> list[str]:
    """Ask each node for a running bitbake build; return them when every one answered there is none.

    Exits 1, after asking all of them, when a build runs on any node or when one
    could not be asked or gave no clear answer: the reset of the shared sstate
    hurts a build there too.
    """
    from bakar.steps import dispatch_ssh

    valid = _valid_nodes(nodes)
    unanswered = [n for n in nodes if n not in valid]
    building: list[tuple[str, str]] = []
    script = build_probe_script()
    for node in valid:
        _log(f"asking {neutralize(node)} for a running bitbake build ...")
        try:
            # The reset's own ssh may ask for a password, so this one may too.
            proc = dispatch_ssh._ssh_bash_capture(node, script, batch_mode=False, timeout=_NODE_ANSWER_TIMEOUT)
        except OSError as exc:
            why = str(exc)
        else:
            state, evidence = parse_build_probe(proc.stdout)
            # Counts even when ssh failed afterwards: the node did say that it builds.
            if state == "running":
                building.append((node, evidence))
                continue
            if proc.returncode == 0 and state == "idle":
                continue
            if proc.returncode == 0:
                why = "it gave no clear answer"
            else:
                detail = proc.stderr.strip().splitlines()
                why = f"ssh exit {proc.returncode}" + (f": {detail[-1]}" if detail else "")
        unanswered.append(node)
        console.print(
            f"[yellow]could not tell whether a build runs on {neutralize(node)}[/] ({neutralize(why)})",
            highlight=False,
            soft_wrap=True,
        )
    if building:
        for node, evidence in building:
            console.print(
                f"[red]Refusing --full: a bitbake build is running on {neutralize(node)}.[/]\n"
                f"[dim]{neutralize(evidence)}[/]",
                highlight=False,
            )
        console.print(
            "Nothing was removed. Stop the build there (`bakar stop`) and retry, or pass --force to override.",
            highlight=False,
        )
        raise typer.Exit(code=1)
    if unanswered:
        names = ", ".join(neutralize(n) for n in unanswered)
        console.print(
            f"[red]Refusing --full: no answer from secondary node(s) {names}[/]; nothing was removed. "
            "Make them reachable, or set SECONDARY_NODES to the nodes to reset (`none` for no node), "
            "or pass --force to reset without asking.",
            highlight=False,
            soft_wrap=True,
        )
        raise typer.Exit(code=1)
    return valid


def _listed_nodes() -> list[str]:
    """The secondary nodes to ask; exits 1 when they cannot be listed."""
    nodes = _resolve_secondaries()
    if nodes is None:
        console.print(
            "[red]Refusing --full: could not list the secondary build servers[/] "
            "(sccache --dist-status gave no server list); nothing was removed. Set SECONDARY_NODES to name them, "
            "or to `none` when there are none, or pass --force to reset without asking them.",
            highlight=False,
            soft_wrap=True,
        )
        raise typer.Exit(code=1)
    return nodes


def _check_for_builds(list_nodes: Callable[[], list[str]]) -> list[str]:
    """Refuse when a build runs here or a node does not answer that none runs; return the nodes.

    *list_nodes* is called only after this host passed, so a refusal here lists and asks nothing.
    """
    _refuse_if_build_running_here()
    return _ask_nodes(list_nodes())


def _run_full_reset(
    sstate_override: Path | None,
    build_dir_override: Path | None,
    ccache_override: Path | None,
    yes: bool,
    dry_run: bool,
    force: bool,
) -> None:
    """Total cold-reset of the sccache-dist cluster and Yocto caches.

    Faithful port of scripts/clean-all-cache.sh, extended to also wipe the local
    ccache dir. Resolves the shared sstate dir, the per-node build dir(s), and the
    ccache dir, refuses an unsafe one with exit 2 (dry run included, see
    :func:`_full_reset_refusal`), then builds one ordered list of (description,
    thunk) actions covering every step. ``dry_run`` prints each action's
    description without calling any thunk; a real run calls each thunk in order.
    Sharing one list between the two modes keeps the printed plan and the actual
    execution from drifting apart. A real run without ``force`` first looks for a
    running build on this host and asks every secondary node, and removes nothing
    unless the nodes could be listed and each one answered that none runs. When
    the confirmation was asked, both are checked again after the answer. This host
    is also scanned right before each local step: a build found before the first one
    refuses the reset, and one found later skips every step left, the secondaries
    included, and counts each as a failure. Resolving
    the nodes requires a live ``sccache --dist-status`` call, so a ``--dry-run``
    returns before it. With ``force``, when that call gives no server list, no
    node is reset and the reset counts one failure.
    """
    # An empty value, usually an unset shell variable, parses as "." and would
    # make the current directory the one to delete, here and on every secondary.
    for flag, override in (
        ("--sstate-dir", sstate_override),
        ("--build-dir", build_dir_override),
        ("--ccache-dir", ccache_override),
    ):
        if override == Path():
            console.print(
                f"[red]refusing --full:[/] {flag} is empty or '.'; name the directory; nothing was removed",
                highlight=False,
                soft_wrap=True,
            )
            raise typer.Exit(code=2)
    sstate = _resolve_sstate_dir(sstate_override)
    if sstate is None:
        console.print(
            "[red]SSTATE_DIR not set.[/] Export it as an env var or add "
            "'sstate_dir = \"/path\"' under \\[build] in ~/.config/bakar/config.toml"
        )
        raise typer.Exit(code=2)
    # A secondary node would resolve a relative path against its own login directory.
    build_dirs = [b.absolute() for b in _resolve_build_dirs(build_dir_override)]
    ccache = _resolve_ccache_dir(ccache_override)
    cache_dirs = _sccache_client_cache_dirs()
    refusal = _full_reset_refusal(
        sstate=("--sstate-dir" if sstate_override is not None else _sstate_setting(), sstate),
        build=(_build_dir_setting(build_dir_override), build_dirs),
        ccache=("--ccache-dir" if ccache_override is not None else "ccache_dir", ccache),
        client_caches=cache_dirs,
    )
    if refusal is not None:
        console.print(f"[red]refusing --full:[/] {neutralize(refusal)}; nothing was removed", highlight=False)
        raise typer.Exit(code=2)
    reset_cmd = _reset_dist_server_cmd()
    # The bitbake-prserv binary lives under the workspace root (sources/poky/bitbake,
    # sources/bitbake, or a sibling bitbake/ - see hashserv._find_binary), not inside a
    # build-* dir, so a workspace-root binary_root is required for the nxp/ti cluster
    # layout this reset targets; build_dirs[0]/cwd is a last-resort fallback only.
    binary_root = _find_workspace_from_cwd() or (build_dirs[0] if build_dirs else Path.cwd())
    user_cfg = _state._USER_CONFIG
    bind_host = (user_cfg.cluster_bind_host if user_cfg is not None else None) or "localhost"

    def _stop_daemons() -> int:
        # Lazy import to avoid any future import cycle if hashserv/prserv grow deps.
        from bakar import hashserv, prserv

        _log("stopping hashserv/prserv daemons (if running) ...")
        hashserv.stop(sstate)
        prserv.stop(sstate, binary_root=binary_root, bind_host=bind_host)
        return 0

    def _empty_sstate() -> int:
        _log("emptying shared sstate in place (can take a while on a large cache) ...")
        leftover = _empty_dir_in_place(sstate)
        for path, err in leftover:
            _print_leftover(sstate, path, err)
        if not leftover:
            _log("shared sstate emptied")
        return len(leftover)

    def _wipe_build_dir(b: Path) -> int:
        _sweep_dead_trash(b.parent)
        _log(f"wiping local build dir {b} ...")
        return 0 if _remove_tree_report(b, f"Removing {b.name}/") else 1

    def _wipe_cache_dir(c: Path) -> int:
        _log(f"wiping sccache client disk cache {neutralize(c)} ...")
        return _wipe_local_dir(c, [*build_dirs, binary_root])

    def _wipe_ccache_dir(c: Path) -> int:
        # --full is a cold reset: age-based ccache eviction is not enough, the
        # local ccache dir is wiped whole so the next build starts empty.
        _log(f"wiping local ccache dir {neutralize(c)} ...")
        return _wipe_local_dir(c, [*build_dirs, binary_root])

    def _stop_client_daemon() -> int:
        _log("stopping the sccache client daemon (if running) ...")
        try:
            subprocess.run(["pkill", "-f", "^/usr/bin/sccache$"], check=False)
        except FileNotFoundError:
            pass
        return 0

    def _reset_pc1() -> int:
        _log("resetting sccache-dist server on PC1 (local) ...")
        rc = subprocess.run(["bash", "-c", reset_cmd], check=False).returncode
        if rc != 0:
            console.print(f"[red]PC1 sccache-dist server reset failed[/] (exit {rc})", highlight=False)
            return 1
        _log("PC1 sccache-dist server reset + restarted")
        return 0

    # Set by the checks before the question; None with --force, which asks no node.
    idle_nodes: list[str] | None = None

    def _reset_secondaries() -> int:
        guarded = idle_nodes is not None
        if idle_nodes is not None:
            targets, failed = idle_nodes, 0
        else:
            nodes = _resolve_secondaries()
            if nodes is None:
                console.print(
                    "[red]could not list the secondary build servers[/] (sccache --dist-status gave no server list); "
                    "none will be reset. Set SECONDARY_NODES to name them, or to `none` when there are none.",
                    highlight=False,
                    soft_wrap=True,
                )
                return 1
            targets = _valid_nodes(nodes)
            failed = len(nodes) - len(targets)
        if not targets:
            if failed:
                _log("no secondary build server left to reset; see above.")
            else:
                _log("no secondary build servers detected; reset PC1 only.")
            return failed
        remote_cmd = _remote_reset_cmd(build_dirs, reset_cmd, guarded=guarded)
        for node in targets:
            _log(f"resetting {neutralize(node)}: local build dir + sccache-dist server ...")
            rc = subprocess.run(
                ["ssh", "-t", "-o", "ConnectTimeout=15", "--", node, remote_cmd],
                check=False,
            ).returncode
            if rc == 0:
                _log(f"{neutralize(node)} reset complete")
                continue
            failed += 1
            if guarded and rc in (RESET_BUSY, RESET_UNKNOWN):
                why = (
                    "a bitbake build started there meanwhile"
                    if rc == RESET_BUSY
                    else "it could not tell whether a bitbake build runs there"
                )
                console.print(
                    f"[red]{neutralize(node)} was not reset:[/] {neutralize(why)}", highlight=False, soft_wrap=True
                )
            else:
                console.print(f"[red]reset of {neutralize(node)} failed[/] (ssh exit {rc})", highlight=False)
        return failed

    actions: list[tuple[str, Callable[[], int]]] = [
        ("stop hashserv/prserv daemons (if running)", _stop_daemons),
        (f"empty in place (keep root): {sstate}", _empty_sstate),
    ]
    actions.extend((f"rm -rf (local): {b}", lambda b=b: _wipe_build_dir(b)) for b in build_dirs)
    actions.extend((f"rm -rf (local): {_link_desc(c)}", lambda c=c: _wipe_cache_dir(c)) for c in cache_dirs)
    if ccache is not None:
        actions.append((f"rm -rf (local ccache): {_link_desc(ccache)}", lambda c=ccache: _wipe_ccache_dir(c)))
    actions.append(("pkill -f '^/usr/bin/sccache$'", _stop_client_daemon))
    actions.append((f"PC1 (local): {reset_cmd}", _reset_pc1))
    removed_there = " ".join(str(b) for b in build_dirs)
    actions.append(
        (
            f"on each secondary build server: rm -rf {removed_there}, then reset sccache-dist "
            "(servers resolved via sccache --dist-status at run time)",
            _reset_secondaries,
        )
    )

    _log("cold-reset starting")
    _log(f"shared SSTATE_DIR  = {sstate}")
    if build_dirs:
        _log("per-node build dir(s) = " + ", ".join(str(b) for b in build_dirs))
    else:
        _log("per-node build dir(s) = <none resolved; build-dir wipe skipped>")
    if ccache is not None:
        _log(f"local ccache dir   = {ccache}")
    else:
        _log("local ccache dir   = <none resolved; ccache wipe skipped>")

    def _print_plan() -> None:
        for desc, _thunk in actions:
            console.print(f"  {neutralize(desc)}", highlight=False)

    if dry_run:
        console.print()
        console.print("[bold]Dry run - no changes made.[/] Plan:", highlight=False)
        _print_plan()
        return

    if not force:
        idle_nodes = _check_for_builds(_listed_nodes)

    if not yes:
        console.print()
        console.print("[bold]Plan:[/]", highlight=False)
        _print_plan()
        confirmed = typer.confirm("Proceed with the cold reset?")
        if not confirmed:
            console.print("Aborted.")
            raise typer.Exit
        # The question can stay open for a long time, and a build may have started meanwhile.
        if idle_nodes is not None:
            answered = idle_nodes
            idle_nodes = _check_for_builds(lambda: answered)

    if not force:
        # Asking the nodes can take minutes; refuse while still nothing is stopped or removed.
        _refuse_if_build_running_here()

    leftovers = 0
    stopped = False
    server_reset = True
    for i, (desc, thunk) in enumerate(actions):
        # The first step was checked just above. The secondaries are scanned for too:
        # a node sees only its own processes, not a build started on this host.
        if not force and not stopped and i > 0:
            stopped = _build_started_here()
            # The server restart is the last local step, so only an earlier stop misses it.
            server_reset = not stopped or thunk is _reset_secondaries
        if stopped:
            _log(f"skipped: {neutralize(desc)}")
            leftovers += 1
            continue
        # One failing step must not skip the rest of the reset.
        try:
            leftovers += thunk()
        except OSError as exc:
            shown_step, shown_exc = neutralize(desc), neutralize(exc)
            console.print(f"[red]cold-reset step failed[/] ({shown_step}): {shown_exc}", highlight=False)
            leftovers += 1

    if server_reset:
        _verify_distribution()
    if leftovers:
        console.print(f"[red]cold-reset finished with {leftovers} leftover(s); see above[/]", highlight=False)
        raise typer.Exit(code=1)
    _log("cold-reset complete")
