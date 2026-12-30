"""The ``bakar clean-cache --full`` cold reset, with the directory resolution.

The refusal rules live in ``_cache_reset_guards``, the local deletes in
``_cache_reset_wipe`` and the cluster checks in ``_cache_reset_cluster``.

``clean_cache`` imports this module, so nothing here may import it back.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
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


def _leads_to_a_removed_sibling(link: Path, workspace: Path) -> bool:
    """Whether the dangling *link* names a missing ``build-*`` path directly in *workspace*.

    Such a link, ``build-latest`` after a reset removed ``build-a``, leaves nothing behind.
    A link loop resolves to a link, and is not one of these.
    """
    target = link.resolve()
    return target.parent == workspace.resolve() and target.name.startswith("build-") and not target.is_symlink()


def _resolve_build_dirs(override: Path | None) -> list[Path]:
    """Resolve the per-node build dir(s) to wipe.

    Precedence: ``--build-dir`` override, then the ``BUILD_DIR`` env var, then
    every ``build-*`` directory under the workspace found by walking up from CWD.
    A link there whose target is missing (an unmounted disk) is listed too, so it
    is reported, unless :func:`_leads_to_a_removed_sibling`.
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
    return sorted(
        p
        for p in ws.glob("build-*")
        if p.is_dir() or (p.is_symlink() and not p.exists() and not _leads_to_a_removed_sibling(p, ws))
    )


def _sstate_setting() -> str:
    """Name of the setting ``_resolve_sstate_dir`` reads when no flag is given."""
    return "SSTATE_DIR" if os.environ.get("SSTATE_DIR") else "sstate_dir"


def _build_dir_setting(override: Path | None) -> str:
    """Name of the source ``_resolve_build_dirs`` takes its directories from."""
    if override is not None:
        return "--build-dir"
    return "BUILD_DIR" if os.environ.get("BUILD_DIR") else "build directory"


@dataclass(frozen=True, kw_only=True)
class _ResetTargets:
    """What a cold reset stops, empties and removes, resolved once and accepted by the guards."""

    sstate: Path
    build_dirs: list[Path]
    ccache: Path | None
    cache_dirs: list[Path]
    reset_cmd: str
    binary_root: Path
    bind_host: str
    protected: list[Path]
    emptied_links: list[Path]
    kept_links: list[Path]
    # Resolved before any delete: the current directory may be one the reset removes.
    workspace: Path | None
    marker_roots: list[Path]


def _refuse_empty_override(
    sstate_override: Path | None, build_dir_override: Path | None, ccache_override: Path | None
) -> None:
    """Exit 2 when a directory flag was given an empty value.

    An empty value, usually an unset shell variable, parses as "." and would
    make the current directory the one to delete, here and on every secondary.
    """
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


def _resolve_reset_targets(
    sstate_override: Path | None, build_dir_override: Path | None, ccache_override: Path | None
) -> _ResetTargets:
    """Resolve every directory the reset touches, or exit 2 when one is missing or unsafe."""
    _refuse_empty_override(sstate_override, build_dir_override, ccache_override)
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
    # Judged before any delete: the current directory and a link's configuration may be gone later.
    protected = _cache_reset_wipe._protected_paths([*build_dirs, binary_root])
    emptied_links = [b for b in build_dirs if _cache_reset_guards._is_emptied_link(b)]
    kept_links = [b for b in build_dirs if b.is_symlink() and b not in emptied_links]
    # The workspace the build directories were listed under. A nearer directory holding only qcom/
    # builds there too, so the marker search looks at both.
    nearer = _cache_reset_guards._reset_workspace_from_cwd()
    workspace = _find_workspace_from_cwd() or nearer
    marker_roots = [*build_dirs, *([nearer] if nearer is not None and nearer != workspace else [])]
    return _ResetTargets(
        sstate=sstate,
        build_dirs=build_dirs,
        ccache=ccache,
        cache_dirs=cache_dirs,
        reset_cmd=reset_cmd,
        binary_root=binary_root,
        bind_host=bind_host,
        protected=protected,
        emptied_links=emptied_links,
        kept_links=kept_links,
        workspace=workspace,
        marker_roots=marker_roots,
    )


def _stop_daemons(targets: _ResetTargets) -> int:
    # Lazy import to avoid any future import cycle if hashserv/prserv grow deps.
    from bakar import hashserv, prserv

    _cache_reset_guards._log("stopping hashserv/prserv daemons (if running) ...")
    hashserv.stop(targets.sstate)
    prserv.stop(targets.sstate, binary_root=targets.binary_root, bind_host=targets.bind_host)
    return 0


def _empty_sstate(sstate: Path) -> int:
    _cache_reset_guards._log("emptying shared sstate in place (can take a while on a large cache) ...")
    leftover = _cache_reset_wipe._empty_dir_in_place(sstate)
    for path, err in leftover:
        _print_leftover(sstate, path, err)
    if not leftover:
        _cache_reset_guards._log("shared sstate emptied")
    return len(leftover)


def _build_dir_desc(b: Path, targets: _ResetTargets) -> str:
    if b in targets.emptied_links:
        return f"empty in place (keep the link): {_cache_reset_guards._link_desc(b)}"
    if b in targets.kept_links and _cache_reset_guards._is_empty_dir(b):
        return f"nothing to empty (already empty): {_cache_reset_guards._link_desc(b)}"
    if b in targets.kept_links:
        return f"keep (no BitBake configuration there): {_cache_reset_guards._link_desc(b)}"
    return f"rm -rf (local): {b}"


def _wipe_build_dir(b: Path, targets: _ResetTargets) -> int:
    if b in targets.kept_links:
        # A sibling this reset removes counts, whether its turn has come or not.
        if _leads_to_a_removed_sibling(b, b.parent) and (not b.exists() or b.resolve() in targets.build_dirs):
            _cache_reset_guards._log(f"{neutralize(b)} names a build directory this reset removes; nothing else there")
            return 0
        return _cache_reset_wipe._keep_linked_dir(b)
    _sweep_dead_trash(b.parent)
    _cache_reset_guards._log(f"wiping local build dir {b} ...")
    if b in targets.emptied_links:
        return _cache_reset_wipe._empty_linked_build_dir(b, targets.protected)
    return 0 if _remove_tree_report(b, f"Removing {neutralize(b.name)}/") else 1


def _wipe_cache_dir(c: Path, protected: list[Path]) -> int:
    _cache_reset_guards._log(f"wiping sccache client disk cache {neutralize(c)} ...")
    return _cache_reset_wipe._wipe_local_dir(c, protected)


def _wipe_ccache_dir(c: Path, protected: list[Path]) -> int:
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


def _reset_pc1(reset_cmd: str) -> int:
    _cache_reset_guards._log("resetting sccache-dist server on PC1 (local) ...")
    rc = subprocess.run(["bash", "-c", reset_cmd], check=False).returncode
    if rc != 0:
        console.print(f"[red]PC1 sccache-dist server reset failed[/] (exit {rc})", highlight=False)
        return 1
    _cache_reset_guards._log("PC1 sccache-dist server reset + restarted")
    return 0


def _reset_node(node: str, remote_cmd: str, *, guarded: bool) -> bool:
    """Reset one secondary build server; False when it was not reset."""
    _cache_reset_guards._log(f"resetting {neutralize(node)}: local build dir + sccache-dist server ...")
    rc = subprocess.run(
        ["ssh", "-t", "-o", "ConnectTimeout=15", "--", node, remote_cmd],
        check=False,
    ).returncode
    if rc == 0:
        _cache_reset_guards._log(f"{neutralize(node)} reset complete")
        return True
    if guarded and rc in (RESET_BUSY, RESET_UNKNOWN):
        why = (
            "a bitbake build started there meanwhile"
            if rc == RESET_BUSY
            else "it could not tell whether a bitbake build runs there"
        )
        console.print(f"[red]{neutralize(node)} was not reset:[/] {neutralize(why)}", highlight=False, soft_wrap=True)
    else:
        console.print(f"[red]reset of {neutralize(node)} failed[/] (ssh exit {rc})", highlight=False)
    return False


def _reset_secondaries(targets: _ResetTargets, idle_nodes: list[str] | None) -> int:
    """Reset the nodes that answered idle, or with None (``--force``) the ones listed now."""
    guarded = idle_nodes is not None
    if idle_nodes is not None:
        nodes, failed = idle_nodes, 0
    else:
        listed = _resolve_secondaries()
        if listed is None:
            console.print(
                "[red]could not list the secondary build servers[/] (sccache --dist-status gave no server list); "
                "none will be reset. Set SECONDARY_NODES to name them, or to `none` when there are none.",
                highlight=False,
                soft_wrap=True,
            )
            return 1
        nodes = _cache_reset_cluster._valid_nodes(listed)
        failed = len(listed) - len(nodes)
    if not nodes:
        if failed:
            _cache_reset_guards._log("no secondary build server left to reset; see above.")
        else:
            _cache_reset_guards._log("no secondary build servers detected; reset PC1 only.")
        return failed
    user_cfg = _state._USER_CONFIG
    dl_dir = os.environ.get("DL_DIR") or (user_cfg.dl_dir if user_cfg is not None else None)
    caches = [targets.sstate, *([Path(dl_dir)] if dl_dir else [])]
    remote_cmd = _remote_reset_cmd(targets.build_dirs, targets.reset_cmd, guarded=guarded, caches=caches)
    for node in nodes:
        if not _reset_node(node, remote_cmd, guarded=guarded):
            failed += 1
    return failed


def _reset_actions(targets: _ResetTargets, reset_secondaries: Callable[[], int]) -> list[tuple[str, Callable[[], int]]]:
    """Return every reset step as (description, thunk), in the order they run.

    The daemons stop before their database under the sstate dir goes, and the
    secondaries come last, after every local step.
    """
    protected = targets.protected
    actions: list[tuple[str, Callable[[], int]]] = [
        ("stop hashserv/prserv daemons (if running)", lambda: _stop_daemons(targets)),
        (f"empty in place (keep root): {targets.sstate}", lambda: _empty_sstate(targets.sstate)),
    ]
    actions.extend((_build_dir_desc(b, targets), lambda b=b: _wipe_build_dir(b, targets)) for b in targets.build_dirs)
    actions.extend(
        (f"rm -rf (local): {_cache_reset_guards._link_desc(c)}", lambda c=c: _wipe_cache_dir(c, protected))
        for c in targets.cache_dirs
    )
    if targets.ccache is not None:
        actions.append(
            (
                f"rm -rf (local ccache): {_cache_reset_guards._link_desc(targets.ccache)}",
                lambda c=targets.ccache: _wipe_ccache_dir(c, protected),
            )
        )
    actions.append((f"pkill -f '{_BARE_DAEMON}'", _stop_client_daemon))
    actions.append((f"PC1 (local): {targets.reset_cmd}", lambda: _reset_pc1(targets.reset_cmd)))
    removed_there = " ".join(str(b) for b in targets.build_dirs)
    actions.append(
        (
            f"on each secondary build server: rm -rf {removed_there}, then reset sccache-dist "
            "(servers resolved via sccache --dist-status at run time; "
            "a link there is kept and only a build directory behind it is emptied)",
            reset_secondaries,
        )
    )
    return actions


def _log_reset_targets(targets: _ResetTargets) -> None:
    _cache_reset_guards._log("cold-reset starting")
    _cache_reset_guards._log(f"shared SSTATE_DIR  = {targets.sstate}")
    if targets.build_dirs:
        _cache_reset_guards._log("per-node build dir(s) = " + ", ".join(str(b) for b in targets.build_dirs))
    else:
        _cache_reset_guards._log("per-node build dir(s) = <none resolved; build-dir wipe skipped>")
    if targets.ccache is not None:
        _cache_reset_guards._log(f"local ccache dir   = {targets.ccache}")
    else:
        _cache_reset_guards._log("local ccache dir   = <none resolved; ccache wipe skipped>")


def _print_plan(actions: list[tuple[str, Callable[[], int]]]) -> None:
    for desc, _thunk in actions:
        console.print(f"  {neutralize(desc)}", highlight=False)


def _run_reset_actions(
    actions: list[tuple[str, Callable[[], int]]],
    reset_secondaries: Callable[[], int],
    targets: _ResetTargets,
    *,
    force: bool,
) -> tuple[int, bool]:
    """Run the steps in order; return the leftover count and whether the server restart was reached."""
    leftovers = 0
    stopped = False
    server_reset = True
    for i, (desc, thunk) in enumerate(actions):
        # The caller checked the first step just before. The secondaries are scanned for too:
        # a node sees only its own processes, not a build started on this host.
        if not force and not stopped and i > 0:
            stopped = _cache_reset_guards._build_started_here(targets.marker_roots, targets.workspace)
            # The server restart is the last local step, so only an earlier stop misses it.
            server_reset = not stopped or thunk is reset_secondaries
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
    return leftovers, server_reset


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
    is also checked right before each local step, for a running build and for a process
    that holds a build directory's marker: one found before the first step
    refuses the reset, and one found later skips every step left, the secondaries
    included, and counts each as a failure. Resolving
    the nodes requires a live ``sccache --dist-status`` call, so a ``--dry-run``
    returns before it. With ``force``, when that call gives no server list, no
    node is reset and the reset counts one failure.
    """
    targets = _resolve_reset_targets(sstate_override, build_dir_override, ccache_override)

    # Set by the checks before the question; None with --force, which asks no node.
    idle_nodes: list[str] | None = None

    def _secondaries_step() -> int:
        # Reads idle_nodes when the step runs: the plan is built before the nodes are asked.
        return _reset_secondaries(targets, idle_nodes)

    actions = _reset_actions(targets, _secondaries_step)
    _log_reset_targets(targets)

    if dry_run:
        console.print()
        console.print("[bold]Dry run - no changes made.[/] Plan:", highlight=False)
        _print_plan(actions)
        return

    if not force:
        idle_nodes = _cache_reset_cluster._check_for_builds(_cache_reset_cluster._listed_nodes)

    if not yes:
        console.print()
        console.print("[bold]Plan:[/]", highlight=False)
        _print_plan(actions)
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
        _cache_reset_guards._refuse_if_build_running_here(targets.marker_roots, targets.workspace)

    leftovers, server_reset = _run_reset_actions(actions, _secondaries_step, targets, force=force)

    if server_reset:
        _cache_reset_cluster._verify_distribution()
    if leftovers:
        console.print(f"[red]cold-reset finished with {leftovers} leftover(s); see above[/]", highlight=False)
        raise typer.Exit(code=1)
    _cache_reset_guards._log("cold-reset complete")
