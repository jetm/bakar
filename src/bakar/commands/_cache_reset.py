"""The ``bakar clean-cache --full`` cold reset, with the directory resolution.

The refusal rules live in ``_cache_reset_guards``, the local deletes in
``_cache_reset_wipe`` and the cluster checks in ``_cache_reset_cluster``.

``clean_cache`` imports this module, so nothing here may import it back.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import typer

import bakar.commands._app as _state
from bakar import build_layout
from bakar.commands import _cache_reset_cluster, _cache_reset_guards, _cache_reset_wipe
from bakar.commands._app import console
from bakar.commands._helpers import _find_workspace_from_cwd
from bakar.commands._tree_removal import _print_leftover, _remove_tree_report, _sweep_dead_trash
from bakar.fmt import neutralize
from bakar.sccache_cluster import (
    RESET_BUSY,
    RESET_UNKNOWN,
    _remote_reset_cmd,
    _reset_dist_server_cmd,
    _resolve_secondaries,
    _sccache_client_cache_dirs,
)

if TYPE_CHECKING:
    from collections.abc import Callable

# The client daemon's command line is its own path and nothing else, wherever sccache
# is installed. A compile carries arguments, so the no-space rule leaves it alone.
_BARE_DAEMON = "^([^ ]*/)?sccache$"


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


def _sstate_setting() -> str:
    """Name of the setting ``_resolve_sstate_dir`` reads when no flag is given."""
    return "SSTATE_DIR" if os.environ.get("SSTATE_DIR") else "sstate_dir"


def _build_dir_setting(override: Path | None) -> str:
    """Name of the source ``_resolve_build_dirs`` takes its directories from."""
    if override is not None:
        return "--build-dir"
    return "BUILD_DIR" if os.environ.get("BUILD_DIR") else "build directory"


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
    refusal = _cache_reset_guards._full_reset_refusal(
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

        _cache_reset_guards._log("stopping hashserv/prserv daemons (if running) ...")
        hashserv.stop(sstate)
        prserv.stop(sstate, binary_root=binary_root, bind_host=bind_host)
        return 0

    def _empty_sstate() -> int:
        _cache_reset_guards._log("emptying shared sstate in place (can take a while on a large cache) ...")
        leftover = _cache_reset_wipe._empty_dir_in_place(sstate)
        for path, err in leftover:
            _print_leftover(sstate, path, err)
        if not leftover:
            _cache_reset_guards._log("shared sstate emptied")
        return len(leftover)

    # Judged before any delete: the current directory and a link's configuration may be gone later.
    protected = _cache_reset_wipe._protected_paths([*build_dirs, binary_root])
    emptied_links = [b for b in build_dirs if _cache_reset_guards._is_emptied_link(b)]
    kept_links = [b for b in build_dirs if b.is_symlink() and b not in emptied_links]

    def _build_dir_desc(b: Path) -> str:
        if b in emptied_links:
            return f"empty in place (keep the link): {_cache_reset_guards._link_desc(b)}"
        if b in kept_links and _cache_reset_guards._is_empty_dir(b):
            return f"nothing to empty (already empty): {_cache_reset_guards._link_desc(b)}"
        if b in kept_links:
            return f"keep (no BitBake configuration there): {_cache_reset_guards._link_desc(b)}"
        return f"rm -rf (local): {b}"

    def _wipe_build_dir(b: Path) -> int:
        if b in kept_links:
            return _cache_reset_wipe._keep_linked_dir(b)
        _sweep_dead_trash(b.parent)
        _cache_reset_guards._log(f"wiping local build dir {b} ...")
        if b in emptied_links:
            return _cache_reset_wipe._empty_linked_build_dir(b, protected)
        return 0 if _remove_tree_report(b, f"Removing {neutralize(b.name)}/") else 1

    def _wipe_cache_dir(c: Path) -> int:
        _cache_reset_guards._log(f"wiping sccache client disk cache {neutralize(c)} ...")
        return _cache_reset_wipe._wipe_local_dir(c, protected)

    def _wipe_ccache_dir(c: Path) -> int:
        # --full is a cold reset: age-based ccache eviction is not enough, the
        # local ccache dir is wiped whole so the next build starts empty.
        _cache_reset_guards._log(f"wiping local ccache dir {neutralize(c)} ...")
        return _cache_reset_wipe._wipe_local_dir(c, protected)

    def _stop_client_daemon() -> int:
        _cache_reset_guards._log("stopping the sccache client daemon (if running) ...")
        try:
            subprocess.run(["pkill", "-f", _BARE_DAEMON], check=False)
        except FileNotFoundError:
            pass
        return 0

    def _reset_pc1() -> int:
        _cache_reset_guards._log("resetting sccache-dist server on PC1 (local) ...")
        rc = subprocess.run(["bash", "-c", reset_cmd], check=False).returncode
        if rc != 0:
            console.print(f"[red]PC1 sccache-dist server reset failed[/] (exit {rc})", highlight=False)
            return 1
        _cache_reset_guards._log("PC1 sccache-dist server reset + restarted")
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
            targets = _cache_reset_cluster._valid_nodes(nodes)
            failed = len(nodes) - len(targets)
        if not targets:
            if failed:
                _cache_reset_guards._log("no secondary build server left to reset; see above.")
            else:
                _cache_reset_guards._log("no secondary build servers detected; reset PC1 only.")
            return failed
        dl_dir = os.environ.get("DL_DIR") or (user_cfg.dl_dir if user_cfg is not None else None)
        caches = [sstate, *([Path(dl_dir)] if dl_dir else [])]
        remote_cmd = _remote_reset_cmd(build_dirs, reset_cmd, guarded=guarded, caches=caches)
        for node in targets:
            _cache_reset_guards._log(f"resetting {neutralize(node)}: local build dir + sccache-dist server ...")
            rc = subprocess.run(
                ["ssh", "-t", "-o", "ConnectTimeout=15", "--", node, remote_cmd],
                check=False,
            ).returncode
            if rc == 0:
                _cache_reset_guards._log(f"{neutralize(node)} reset complete")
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
    actions.extend((_build_dir_desc(b), lambda b=b: _wipe_build_dir(b)) for b in build_dirs)
    actions.extend(
        (f"rm -rf (local): {_cache_reset_guards._link_desc(c)}", lambda c=c: _wipe_cache_dir(c)) for c in cache_dirs
    )
    if ccache is not None:
        actions.append(
            (f"rm -rf (local ccache): {_cache_reset_guards._link_desc(ccache)}", lambda c=ccache: _wipe_ccache_dir(c))
        )
    actions.append((f"pkill -f '{_BARE_DAEMON}'", _stop_client_daemon))
    actions.append((f"PC1 (local): {reset_cmd}", _reset_pc1))
    removed_there = " ".join(str(b) for b in build_dirs)
    actions.append(
        (
            f"on each secondary build server: rm -rf {removed_there}, then reset sccache-dist "
            "(servers resolved via sccache --dist-status at run time; "
            "a link there is kept and only a build directory behind it is emptied)",
            _reset_secondaries,
        )
    )

    _cache_reset_guards._log("cold-reset starting")
    _cache_reset_guards._log(f"shared SSTATE_DIR  = {sstate}")
    if build_dirs:
        _cache_reset_guards._log("per-node build dir(s) = " + ", ".join(str(b) for b in build_dirs))
    else:
        _cache_reset_guards._log("per-node build dir(s) = <none resolved; build-dir wipe skipped>")
    if ccache is not None:
        _cache_reset_guards._log(f"local ccache dir   = {ccache}")
    else:
        _cache_reset_guards._log("local ccache dir   = <none resolved; ccache wipe skipped>")

    def _print_plan() -> None:
        for desc, _thunk in actions:
            console.print(f"  {neutralize(desc)}", highlight=False)

    if dry_run:
        console.print()
        console.print("[bold]Dry run - no changes made.[/] Plan:", highlight=False)
        _print_plan()
        return

    if not force:
        idle_nodes = _cache_reset_cluster._check_for_builds(_cache_reset_cluster._listed_nodes)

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
            idle_nodes = _cache_reset_cluster._check_for_builds(lambda: answered)

    if not force:
        # Asking the nodes can take minutes; refuse while still nothing is stopped or removed.
        _cache_reset_guards._refuse_if_build_running_here()

    leftovers = 0
    stopped = False
    server_reset = True
    for i, (desc, thunk) in enumerate(actions):
        # The first step was checked just above. The secondaries are scanned for too:
        # a node sees only its own processes, not a build started on this host.
        if not force and not stopped and i > 0:
            stopped = _cache_reset_guards._build_started_here()
            # The server restart is the last local step, so only an earlier stop misses it.
            server_reset = not stopped or thunk is _reset_secondaries
        if stopped:
            _cache_reset_guards._log(f"skipped: {neutralize(desc)}")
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
        _cache_reset_cluster._verify_distribution()
    if leftovers:
        console.print(f"[red]cold-reset finished with {leftovers} leftover(s); see above[/]", highlight=False)
        raise typer.Exit(code=1)
    _cache_reset_guards._log("cold-reset complete")
