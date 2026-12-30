"""Shared helpers used across bakar subcommands.

Pure functions and display utilities that do not themselves register
Typer commands. Every subcommand module imports from here rather than
from ``cli``.

Workspace resolution and BSP dispatch live in :mod:`bakar.commands._workspace`;
overlay resolution lives in :mod:`bakar.commands._overlays`. Only the names
that ``commands/*.py`` modules import from here are re-exported below.

Build-directory removal lives in :mod:`bakar.commands._tree_removal`, run
directory lookup in :mod:`bakar.commands._run_roots` and the global flag
readers in :mod:`bakar.commands._global_flags`. None of their names is
re-exported here.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

import typer
from rich.table import Table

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
from bakar.diagnostics import (
    CheckEvent,
    CheckResult,
    Severity,
    Status,
    any_blocking_failure,
    blocking_failures,
    doctor_failure_text,
    group_results,
    markup_safe,
    run_all,
)
from bakar.layers import collect_layer_hashes

if TYPE_CHECKING:
    from pathlib import Path

    from rich.console import Console

    from bakar.bsp_model import BspModel
    from bakar.config import BuildConfig, ResolveRequest
    from bakar.layers import LayerHash
    from bakar.observability import RunLogger
    from bakar.vendor_config import BspFamily

__all__ = [
    "GLOBAL_MODE_EXCLUSIONS",
    "_INVOCATION",
    "_MANIFEST_FAMILIES",
    "_WORKSPACE_HELP",
    "CheckResult",
    "QueryTarget",
    "Severity",
    "StackDispatch",
    "Status",
    "WorkspaceOption",
    "_SstateRender",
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
    "_print_diagnosis",
    "_print_layer_hashes",
    "_print_sstate_summary",
    "_refuse_clean_if_blocked",
    "_render_sstate_lines",
    "_resolve_workspace",
    "_run_doctor_gate",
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


# Above this, a passing check's message is carrying evidence rather than
# restating the condition it just confirmed. See _print_diagnosis.
_PASS_NOTE_MIN_CHARS = 120


def _print_diagnosis(results: list[CheckResult]) -> None:
    from bakar.commands import console

    if all(r.status is Status.PASS for r in results):
        console.print(f"doctor: {len(results)}/{len(results)} checks passed")
        # The all-PASS path prints no table, so any detail a passing check
        # carried would be lost here. The rule: surface a PASS message only
        # when it is longer than _PASS_NOTE_MIN_CHARS. A check that merely
        # confirms its own condition says so in a few words ("no stale locks or
        # sockets"), and reprinting those would bury the summary line; a
        # message that runs long is carrying counted evidence instead - the
        # uninative-leak scan's artifact count and its per-class tally of the
        # dependencies it chose not to report, whose whole safety argument is
        # that nothing is hidden. Rendered with markup enabled, exactly as the
        # table below renders it, because the sink escapes the plain stored message.
        for r in results:
            if len(r.message) > _PASS_NOTE_MIN_CHARS:
                console.print(f"  [bold]{markup_safe(r.name)}[/]: {markup_safe(r.message)}")
        return
    table = Table(title="Pre-flight diagnosis", show_edge=False)
    table.add_column("Check", no_wrap=True)
    table.add_column("Sev")
    table.add_column("Status")
    table.add_column("Detail")
    for gi, (group_name, group_rows) in enumerate(group_results(results)):
        if gi > 0:
            table.add_section()
        table.add_row(f"[bold cyan]{group_name}[/]", "", "", "")
        for r in group_rows:
            status_colour = {
                Status.PASS: "green",
                Status.FAIL: {
                    Severity.BLOCK: "red",
                    Severity.WARN: "yellow",
                    Severity.INFO: "cyan",
                }[r.severity],
                Status.SKIP: "dim",
            }[r.status]
            table.add_row(
                f"  {r.name}",
                r.severity.value,
                f"[{status_colour}]{r.status.value}[/]",
                markup_safe(r.message),
            )
    console.print(table)
    hints = [(r, r.fix_hint) for r in results if r.status is Status.FAIL and r.fix_hint]
    if hints:
        console.print()
        for r, fix_hint in hints:
            console.print(f"[yellow]fix[/] [bold]{markup_safe(r.name)}[/]: {markup_safe(fix_hint)}")


def _run_doctor_gate(cfg: BuildConfig, log: RunLogger, bsp: BspModel | None, *, dry_run: bool = False) -> None:
    """Run pre-flight checks; raise typer.Exit(2) on any blocking failure.

    A dry run leaves out ``dl-mirror-links``, whose only work is to create
    links, and runs the other checks read-only, so ``--dry-run`` creates and
    deletes nothing.

    Checks always run. The full report is printed unless the report is hidden
    (the global ``--hide-doctor-report`` flag or ``[build] show_doctor_report =
    false``), in which case only build-blocking rows are shown. A blocking
    failure aborts the build regardless of whether the report is hidden.
    """
    import bakar.commands._app as _state

    def _on_check(event: CheckEvent) -> None:
        if event.phase == "start":
            log.check_start(event.name)
        else:
            log.check_end(event.name, status=event.status, severity=event.severity, seconds=event.seconds)

    log.step_start("doctor")
    results = run_all(cfg, bsp, on_check=_on_check, exclude={"dl-mirror-links"} if dry_run else None, read_only=dry_run)
    diag_path = log.run_dir / "diagnosis.txt"
    diag_path.write_text(
        "\n".join(f"{r.severity.value:5} {r.status.value:4} {r.name:22} {r.message}" for r in results) + "\n"
    )
    hide = _state._GLOBAL_OPTIONS.hide_doctor_report or (
        _state._USER_CONFIG is not None and not _state._USER_CONFIG.show_doctor_report
    )
    if hide:
        blocking = blocking_failures(results)
        if blocking:
            _print_diagnosis(blocking)
    else:
        _print_diagnosis(results)
    if any_blocking_failure(results):
        log.step_fail("doctor", reason="blocking failure", error=doctor_failure_text(results))
        raise typer.Exit(code=2)
    log.step_ok("doctor", checks=len(results))


# Checks the early pass of ``--clean`` leaves to the full gate that runs after the removal.
_AFTER_CLEAN_CHECKS: frozenset[str] = frozenset(
    {
        "bitbake-locks",  # deletes stale locks; the live-build gate judges the lock before a clean
        "override-syntax",  # reads the layer list inside the build directory
        "dl-mirror-links",  # creates links
    }
)


def _refuse_clean_if_blocked(cfg: BuildConfig, bsp: BspModel | None, *, tmpdir_only: bool = False) -> None:
    """Raise typer.Exit(2) before ``--clean`` removes anything when a pre-flight check blocks.

    :func:`_run_doctor_gate` records its result in a run directory inside the
    build directory, so it can only run after the clean. This pass records
    nothing and prints only the blocking rows, whatever the report setting.

    ``tmpdir_only`` is for a removal that keeps the layer list, which
    ``override-syntax`` can then judge up front.

    The checks get the tree to remove, so a link that goes with it neither
    causes a refusal nor hides one the full gate would raise after the removal.
    Given that tree, the disk check skips what the removal frees (its device and
    any mount of the same btrfs pool) and the uninative checks delete no cache
    entry and publish no ceiling record.
    """
    from bakar.commands import console

    exclude = _AFTER_CLEAN_CHECKS - {"override-syntax"} if tmpdir_only else _AFTER_CLEAN_CHECKS
    removed_tree = cfg.resolved_tmpdir if tmpdir_only else cfg.bsp_root / cfg.build_dir_name
    blocking = blocking_failures(run_all(cfg, bsp, exclude=exclude, removed_tree=removed_tree))
    if blocking:
        _print_diagnosis(blocking)
        console.print("[red]refusing --clean: a pre-flight check blocks; nothing was removed[/]")
        raise typer.Exit(code=2)


#: Lines of a failed capture echoed to the terminal; the capture dies with an ephemeral run directory.
FAILED_CAPTURE_TAIL_LINES = 50


def failed_capture_tail(text: str) -> str:
    """Return the last ``FAILED_CAPTURE_TAIL_LINES`` lines of ``text``, saying so when earlier ones are cut."""
    lines = text.splitlines()
    if len(lines) <= FAILED_CAPTURE_TAIL_LINES:
        return text
    tail = "\n".join(lines[-FAILED_CAPTURE_TAIL_LINES:])
    return f"(last {FAILED_CAPTURE_TAIL_LINES} of {len(lines)} lines)\n{tail}"


def _print_layer_hashes(cfg: BuildConfig, hashes: list[LayerHash] | None = None) -> None:
    """Print a ``layers:`` table of repo, short hash, and branch.

    Collects layer hashes via ``collect_layer_hashes(cfg)`` when ``hashes``
    is ``None``; otherwise reuses the precomputed list so the caller can
    avoid a second per-repo git query.

    Prints nothing when no layer hashes are available (no
    ``bblayers.conf`` yet, or every repo skipped).
    """
    from bakar.commands import console
    from bakar.layers import layer_hash_table

    if hashes is None:
        hashes = collect_layer_hashes(cfg)
    if not hashes:
        return
    console.print(layer_hash_table(hashes))


@dataclass(frozen=True, kw_only=True)
class _SstateRender:
    """The seven sstate counts plus the two presentation toggles.

    Packed into one object so the five same-typed count fields are named at
    every call site and a transposition becomes unexpressible rather than
    merely untested. ``header_style`` wraps the heading in a Rich markup tag
    (e.g. ``bold``); empty leaves it plain. ``highlight`` toggles Rich number
    highlighting.
    """

    wanted: int | None
    local: int | None
    mirrors: int | None
    missed: int | None
    current: int | None
    match_pct: int | None
    complete_pct: int | None
    header_style: str = ""
    highlight: bool = True


def _render_sstate_lines(console: Console, *, render: _SstateRender) -> None:
    """Render the 7-field sstate summary block to ``console``.

    Shared by the ``report`` command's success summary and
    ``_print_sstate_summary`` so the labels and ordering live in one place.
    """
    highlight = render.highlight
    header = f"[{render.header_style}]sstate summary:[/]" if render.header_style else "sstate summary:"
    console.print(header, highlight=highlight)
    console.print(f"  wanted: {render.wanted}", highlight=highlight)
    console.print(f"  local: {render.local}", highlight=highlight)
    console.print(f"  mirrors: {render.mirrors}", highlight=highlight)
    console.print(f"  missed: {render.missed}", highlight=highlight)
    console.print(f"  current: {render.current}", highlight=highlight)
    console.print(f"  match: {render.match_pct}%", highlight=highlight)
    console.print(f"  complete: {render.complete_pct}%", highlight=highlight)


def _print_sstate_summary(kas_log: Path) -> None:
    """Print the sstate summary from ``kas_log`` when the line is present.

    No-op when the summary line is absent (e.g. a dry-run or an interrupted
    build that never reached the sstate accounting phase).
    """
    from bakar.commands import console
    from bakar.report import _parse_sstate_summary

    sstate = _parse_sstate_summary(kas_log)
    if sstate.get("sstate_wanted") is None:
        return
    _render_sstate_lines(
        console,
        render=_SstateRender(
            wanted=sstate["sstate_wanted"],
            local=sstate["sstate_local"],
            mirrors=sstate["sstate_mirrors"],
            missed=sstate["sstate_missed"],
            current=sstate["sstate_current"],
            match_pct=sstate["sstate_match_pct"],
            complete_pct=sstate["sstate_complete_pct"],
            highlight=False,
        ),
    )
