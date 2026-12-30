"""Shared helpers used across bakar subcommands.

Pure functions and display utilities that do not themselves register
Typer commands. Every subcommand module imports from here rather than
from ``cli``.

Workspace resolution and BSP dispatch live in :mod:`bakar.commands._workspace`;
overlay resolution lives in :mod:`bakar.commands._overlays`. Only the names
that ``commands/*.py`` modules import from here are re-exported below.

Build-directory removal lives in :mod:`bakar.commands._tree_removal`, run
directory lookup in :mod:`bakar.commands._run_roots`, the global flag
readers in :mod:`bakar.commands._global_flags`, and the doctor gate with the
report printers in :mod:`bakar.commands._doctor_gate`. None of their names is
re-exported here.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from bakar.commands import _global_flags
from bakar.commands._overlays import (
    _combine_overlays_with_tuning,
    _host_extra_overlays,
    _overlay_for,
    _tuning_extra_overlays,
)
from bakar.commands._workspace import (
    _INVOCATION,
    _MANIFEST_FAMILIES,
    _WORKSPACE_HELP,
    StackDispatch,
    WorkspaceOption,
    _bbsetup_workspace,
    _bsp_from_cwd,
    _dispatch_bsp,
    _dispatch_from_yaml,
    _enter_workspace,
    _family_from_workspace_contents,
    _find_workspace_from_cwd,
    _normalize_dispatch,
    _resolve_workspace,
    _uninitialized_bbsetup_dir,
    _workspace_callback,
    _workspace_from_cwd,
    invoking_cwd,
    logical_path,
    normalize_stack_dispatch,
    split_kas_yaml_arg,
)

if TYPE_CHECKING:
    from pathlib import Path

    from bakar.bsp_model import BspModel
    from bakar.config import BuildConfig, ResolveRequest
    from bakar.vendor_config import BspFamily

__all__ = [
    "GLOBAL_MODE_EXCLUSIONS",
    "_INVOCATION",
    "_MANIFEST_FAMILIES",
    "_WORKSPACE_HELP",
    "QueryTarget",
    "StackDispatch",
    "WorkspaceOption",
    "_apply_machine_flag",
    "_bbsetup_workspace",
    "_bsp_from_cwd",
    "_combine_overlays_with_tuning",
    "_dispatch_bsp",
    "_dispatch_from_yaml",
    "_enter_workspace",
    "_family_from_workspace_contents",
    "_find_workspace_from_cwd",
    "_host_extra_overlays",
    "_normalize_dispatch",
    "_overlay_for",
    "_resolve_workspace",
    "_tuning_extra_overlays",
    "_uninitialized_bbsetup_dir",
    "_workspace_callback",
    "_workspace_from_cwd",
    "declare_global_mode_exclusion",
    "invoking_cwd",
    "logical_path",
    "normalize_stack_dispatch",
    "resolve_global_config",
    "resolve_query_target",
    "split_kas_yaml_arg",
]


# Commands that deliberately do not resolve through ``resolve_global_config``,
# mapped to the reason. tests/test_global_container_flag.py walks every
# registered command and requires it to either reach the helper or appear here,
# so a new command that calls plain ``resolve()`` fails the suite until its
# author picks one. Only commands that do not launch kas belong here.
GLOBAL_MODE_EXCLUSIONS: dict[str, str] = {
    "bitbake-override": "edits the bitbake override repo and reports its status; launches no kas",
    "changelog": "diffs pinned layer SHAs from local repo data; launches no kas",
    "clean-cache": "garbage-collects sstate/downloads on disk; launches no kas",
    "cluster-info": "probes the sccache-dist scheduler over the network; no kas",
    "dispatch": "lists and removes the copies of bakar on a build host over ssh; launches no kas",
    "drift": "compares pin state with checkouts from local repo data; launches no kas",
    "feed": "manages the package feed; only `feed refresh` launches kas, via resolve_global_config",
    "for-all": "runs a user shell command in each source repo on the host; launches no kas",
    "gen-kas": "converts a manifest into a kas YAML file; launches no kas",
    "hashserv": "starts and stops the hash-equivalence server; no kas",
    "init": "interactive wizard that writes .bakar.toml; resolves no build config",
    "insights": "reads a finished run's artifacts through resolve_run_config; launches no kas",
    "log": "tails a run's log file; launches no kas",
    "mirror": "packs a download mirror on the host; launches no kas",
    "presets": "reads and edits the preset file; resolves no build config",
    "prserv": "starts and stops the PR server; no kas",
    "ps": "lists running builds from the process table; launches no kas",
    "report": "summarises a finished run through resolve_run_config; launches no kas",
    "run": "boots a built image in QEMU from the build dir; launches no kas",
    "sched-triage": "analyses scheduler events and journal output; launches no kas",
    "settings": "reads and writes ~/.config/bakar/config.toml; resolves no build config",
    "setup": "installs host prerequisites; resolves no build config",
    "sstate-seed": "copies sstate objects between directories; launches no kas",
    "status": "reads run records and unit state; launches no kas",
    "stop": "signals a running build found through its run directory; launches no kas",
    "triage": "analyses a failed run's logs; launches no kas",
    "wait": "polls run records and unit state; launches no kas",
}


def declare_global_mode_exclusion(command: str, reason: str) -> None:
    """Record that ``command`` intentionally skips the global build-mode flags."""
    GLOBAL_MODE_EXCLUSIONS[command] = reason


def resolve_global_config(request: ResolveRequest) -> BuildConfig:
    """Resolve ``request`` with every global build-mode flag folded in.

    Sets the sccache-dist override, resolves, then applies the sccache, scope
    and mold overrides. A flag that is unset leaves the request's own value
    alone, so a run with no global flag equals a plain ``resolve(request)``.
    """
    from bakar.config_resolve import resolve

    dist = _global_flags.global_sccache_dist_override()
    request = replace(
        request,
        sccache_dist_override=request.sccache_dist_override if dist is None else dist,
    )
    cfg = resolve(request)
    cfg = _global_flags.apply_sccache_overrides(cfg)
    cfg = _global_flags.apply_scope_override(cfg)
    return _global_flags.apply_mold_overrides(cfg)


def _apply_machine_flag(machine: str) -> None:
    """Make ``--machine`` the machine of a kas file build.

    kas takes the machine from its files or from ``KAS_MACHINE``, never from
    bakar's flag, so without this the flag would name a machine that is not built.
    """
    # Local: tests/test_module_boundaries.py keeps ``os`` and ``neutralize`` off this module.
    import os

    from bakar.commands import console
    from bakar.fmt import neutralize

    if os.environ.get("KAS_MACHINE") != machine:
        console.print(f"--machine: building {neutralize(machine)}, passed to kas as KAS_MACHINE", highlight=False)
    os.environ["KAS_MACHINE"] = machine


@dataclass(frozen=True)
class QueryTarget:
    """What a query command runs kas against: the configuration and its overlays."""

    family: BspFamily
    bsp: BspModel | None
    cfg: BuildConfig
    overlay_source: Path
    extra_overlays: list[Path]


def resolve_query_target(
    kas_yaml: str | None,
    manifest: str | None,
    workspace: Path | None,
    *,
    machine: str | None = None,
    strict_routing: bool = True,
) -> QueryTarget:
    """Dispatch a kas argument or manifest and resolve its :class:`QueryTarget`.

    ``kas_yaml`` may be a colon-joined stack; its extra files come first in
    ``extra_overlays``, ahead of the tuning overlays ``cfg`` opts into.
    ``strict_routing`` is passed to :func:`_resolve_workspace`.
    """
    import bakar.commands._app as _state
    from bakar.config import BSPSpec, ResolveRequest

    stack = normalize_stack_dispatch(kas_yaml, manifest)
    if stack.kas_yaml is not None and machine:
        _apply_machine_flag(machine)
    ws = _resolve_workspace(workspace, kas_yaml=stack.kas_yaml, family=stack.family, strict_routing=strict_routing)
    cfg = resolve_global_config(
        ResolveRequest(
            workspace=ws,
            bsp_family=stack.family,
            spec=BSPSpec(manifest=stack.manifest, machine=machine),
            kas_yaml=stack.kas_yaml,
            kas_extras=tuple(stack.extras),
            user_config=_state._USER_CONFIG,
        )
    )
    return QueryTarget(
        stack.family, stack.bsp, cfg, _overlay_for(stack.bsp), _combine_overlays_with_tuning(stack.extras, cfg)
    )


# ---------------------------------------------------------------------------
# Display
# ---------------------------------------------------------------------------


#: Lines of a failed capture echoed to the terminal; the capture dies with an ephemeral run directory.
FAILED_CAPTURE_TAIL_LINES = 50


def failed_capture_tail(text: str) -> str:
    """Return the last ``FAILED_CAPTURE_TAIL_LINES`` lines of ``text``, saying so when earlier ones are cut."""
    lines = text.splitlines()
    if len(lines) <= FAILED_CAPTURE_TAIL_LINES:
        return text
    tail = "\n".join(lines[-FAILED_CAPTURE_TAIL_LINES:])
    return f"(last {FAILED_CAPTURE_TAIL_LINES} of {len(lines)} lines)\n{tail}"
