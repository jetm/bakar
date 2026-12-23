"""Shared helpers used across bakar subcommands.

Pure functions and display utilities that do not themselves register
Typer commands. Every subcommand module imports from here rather than
from ``cli``.

Workspace resolution and BSP dispatch live in :mod:`bakar.commands._workspace`;
overlay resolution lives in :mod:`bakar.commands._overlays`. Only the names
that ``commands/*.py`` modules import from here are re-exported below.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import typer
from rich.table import Table

from bakar import detach_records
from bakar.bsp_detect import is_bbsetup_workspace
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
from bakar.fmt import neutralize
from bakar.layers import collect_layer_hashes
from bakar.observability import run_id_epoch

if TYPE_CHECKING:
    from rich.console import Console

    from bakar.bsp_model import BspModel
    from bakar.config import BuildConfig, ResolveRequest
    from bakar.layers import LayerHash
    from bakar.output_mode import OutputMode
    from bakar.steps.kas_lock import GateVerdict
    from bakar.vendor_config import BspFamily

__all__ = [
    "GLOBAL_MODE_EXCLUSIONS",
    "_INVOCATION",
    "_MANIFEST_FAMILIES",
    "_WORKSPACE_HELP",
    "CheckResult",
    "QueryTarget",
    "RunFamily",
    "Severity",
    "StackDispatch",
    "Status",
    "WorkspaceOption",
    "_SstateRender",
    "_bbsetup_workspace",
    "_bsp_from_cwd",
    "_clean_build_dir",
    "_combine_overlays_with_tuning",
    "_dispatch_bsp",
    "_dispatch_from_yaml",
    "_enter_workspace",
    "_family_from_workspace_contents",
    "_find_run",
    "_find_workspace_from_cwd",
    "_host_extra_overlays",
    "_normalize_dispatch",
    "_overlay_for",
    "_print_diagnosis",
    "_print_gate_refusal",
    "_print_layer_hashes",
    "_print_sstate_summary",
    "_refuse_if_build_live",
    "_render_sstate_lines",
    "_resolve_workspace",
    "_run_doctor_gate",
    "_tuning_extra_overlays",
    "_uninitialized_bbsetup_dir",
    "_workspace_callback",
    "_workspace_from_cwd",
    "apply_mold_overrides",
    "apply_sccache_overrides",
    "apply_scope_override",
    "candidate_runs_dirs",
    "declare_global_mode_exclusion",
    "global_no_scope",
    "global_output_mode_override",
    "global_sccache_dist_override",
    "invoking_cwd",
    "logical_path",
    "normalize_stack_dispatch",
    "registered_run_dir",
    "registered_run_entry",
    "registered_run_root",
    "resolve_global_config",
    "resolve_query_target",
    "split_kas_yaml_arg",
]


def global_output_mode_override() -> OutputMode | None:
    """Return the global ``--plain``/``--ci``/``--rich`` override, or None for auto-detect.

    A late import avoids a circular dependency between ``_helpers`` and ``_app``.
    """
    import bakar.commands._app as _state
    from bakar.output_mode import OutputMode

    opts = _state._GLOBAL_OPTIONS
    if opts.plain:
        return OutputMode.PLAIN
    if opts.rich_output:
        return OutputMode.RICH
    return None


def apply_sccache_overrides(cfg: BuildConfig) -> BuildConfig:
    """Apply the global ``--sccache-scheduler`` flag to cfg.

    Now that ``--sccache-dist`` is threaded into ``resolve()`` directly via
    ``sccache_dist_override``, this only points the client at the scheduler
    URL when one is given. A no-op when the global flag is not set.
    """
    import bakar.commands._app as _state

    scheduler = _state._GLOBAL_OPTIONS.sccache_scheduler
    if scheduler is not None:
        cfg = replace(cfg, sccache_scheduler_url=scheduler)
    return cfg


def global_no_scope() -> bool:
    """Return the global ``--no-scope`` flag set on the top-level callback.

    A late import avoids a circular dependency between ``_helpers`` and ``_app``.
    """
    import bakar.commands._app as _state

    return _state._GLOBAL_OPTIONS.no_scope


def global_sccache_scheduler() -> str | None:
    """Return the global ``--sccache-scheduler`` URL, or None if not set.

    A late import avoids a circular dependency between ``_helpers`` and ``_app``.
    """
    import bakar.commands._app as _state

    return _state._GLOBAL_OPTIONS.sccache_scheduler


def global_sccache_dist_override() -> bool | None:
    """Return the global ``--sccache-dist`` override, or None if not set.

    A late import avoids a circular dependency between ``_helpers`` and ``_app``.
    """
    import bakar.commands._app as _state

    if _state._GLOBAL_OPTIONS.sccache_dist:
        return True
    return None


def apply_scope_override(cfg: BuildConfig) -> BuildConfig:
    """Fold the global ``--no-scope`` flag into cfg (disable the transient scope).

    Mirrors ``apply_sccache_overrides``/``apply_mold_overrides``: the callback
    stores the flag on ``_app``; here it clears ``cfg.scope`` so ``run_build`` /
    ``run_shell_live`` launch the build unwrapped. A no-op when the flag is
    unset - the config-resolved default (``[build] scope``) stands.
    """
    if global_no_scope():
        return replace(cfg, scope=False)
    return cfg


def apply_mold_overrides(cfg: BuildConfig) -> BuildConfig:
    """Apply the global ``--mold`` / ``--mold-baseline`` / ``--mold-global`` flags to cfg.

    Mirrors ``apply_sccache_overrides``: the callback stores the flag state in
    module globals on ``_app``; here they are folded into cfg. ``--mold-baseline``
    is the symmetric bfd measurement arm, so it enables mold in ``baseline`` mode;
    ``--mold-global`` enables the deny-list (``MOLD_EXCLUDED_PN``) arm the bbclass
    already implements but which is otherwise unreachable from any bakar surface;
    ``--mold`` enables it in the default ``list`` mode. ``--mold-global`` together
    with ``--mold-baseline`` selects ``baseline-global`` - the bfd arm at deny-list
    scope, to A/B against a ``global`` mold build. A no-op when no flag is set; the
    ``_app`` callback rejects every multi-flag combination except that one pair.
    """
    import bakar.commands._app as _state

    opts = _state._GLOBAL_OPTIONS
    if opts.mold_baseline and opts.mold_global:
        cfg = replace(cfg, mold=True, mold_mode="baseline-global")
    elif opts.mold_baseline:
        cfg = replace(cfg, mold=True, mold_mode="baseline")
    elif opts.mold_global:
        cfg = replace(cfg, mold=True, mold_mode="global")
    elif opts.mold:
        cfg = replace(cfg, mold=True, mold_mode="list")
    return cfg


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
    from bakar.config import resolve

    dist = global_sccache_dist_override()
    request = replace(
        request,
        sccache_dist_override=request.sccache_dist_override if dist is None else dist,
    )
    cfg = resolve(request)
    cfg = apply_sccache_overrides(cfg)
    cfg = apply_scope_override(cfg)
    return apply_mold_overrides(cfg)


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
    ws = _resolve_workspace(workspace, kas_yaml=stack.kas_yaml, family=stack.family, strict_routing=strict_routing)
    cfg = resolve_global_config(
        ResolveRequest(
            workspace=ws,
            bsp_family=stack.family,
            spec=BSPSpec(manifest=stack.manifest, machine=machine),
            kas_yaml=stack.kas_yaml,
            user_config=_state._USER_CONFIG,
        )
    )
    return QueryTarget(
        stack.family, stack.bsp, cfg, _overlay_for(stack.bsp), _combine_overlays_with_tuning(stack.extras, cfg)
    )


# ---------------------------------------------------------------------------
# Build-directory cleanup
# ---------------------------------------------------------------------------


def _print_leftover(target: Path, path: Path, err: BaseException) -> None:
    """Print one undeletable leftover in the wording ``bakar clean`` uses."""
    from bakar.commands import console

    total = getattr(err, "residue_count", 1)
    more = f" (+{total - 1} more undeletable entries)" if total > 1 else ""
    # Build-tree filenames are untrusted: ``x[`` raises MarkupError, ``[id].js``
    # loses its text, and an OSC escape reaches the terminal.
    console.print(
        f"[red]could not fully remove[/] {neutralize(target)}: {neutralize(path)}: {neutralize(err)}{more}",
        highlight=False,
    )


def _remove_tree_report(target: Path, description: str, *, label: Path | None = None) -> bool:
    """Remove ``target`` via ``parallel_rmtree``; return False naming the residue.

    ``label`` is the path shown in the "removed" line when ``target`` is a
    trash sibling standing in for the directory the user asked to remove.

    A partial removal must not read as success: the caller would go on to build
    on a half-deleted tree. Prints "removed" only when nothing was left behind.
    """
    from bakar.commands import console
    from bakar.fsremove import parallel_rmtree

    residue = parallel_rmtree(target, description=description)
    if residue is not None:
        path, err = residue
        _print_leftover(target, path, err)
        return False
    console.print(f"[green]removed[/] {neutralize(label if label is not None else target)}")
    return True


_TRASH_PREFIX = ".bakar-trash-"
_TRASH_RE = re.compile(r"^\.bakar-trash-(\d+)-")


def _restore_trash(target: Path, trash: Path) -> None:
    """Put an undeleted ``trash`` back under ``target`` so a rerun retries as before.

    When ``target`` is occupied (a build started meanwhile) the trash stays and
    its path is printed; the next run's sweep handles it once this pid is dead.
    """
    from bakar.commands import console

    if os.path.lexists(target):
        console.print(
            f"[yellow]left the undeleted remainder at {neutralize(trash)} "
            f"({neutralize(target)} was recreated meanwhile)[/]",
            highlight=False,
        )
        return
    try:
        trash.rename(target)
    except OSError as exc:
        console.print(
            f"[yellow]could not restore {neutralize(target)} ({neutralize(exc)}); "
            f"the remainder is at {neutralize(trash)}[/]",
            highlight=False,
        )


def _remove_trees_or_exit(items: list[tuple[Path, str]]) -> None:
    """Remove every ``(target, description)``; exit 1 on any residue.

    Every target is first renamed to a sibling ``.bakar-trash-<pid>-<name>`` and
    only then are the trashes deleted, so a build that starts while any delete
    runs creates fresh directories the removal never touches (the live-build
    gate ran before the delete and cannot see it). A residue or an interrupt
    renames the undeleted trashes back (:func:`_restore_trash`) so a rerun sees
    exactly what it saw before. A failed rename falls back to an in-place delete
    and says so.
    """
    from bakar.commands import console

    moved: list[tuple[Path, Path, str]] = []
    in_place: list[tuple[Path, str]] = []
    for target, description in items:
        trash = target.with_name(f"{_TRASH_PREFIX}{os.getpid()}-{target.name}")
        try:
            target.rename(trash)
        except OSError as exc:
            console.print(
                f"[yellow]warning: could not move {neutralize(target)} aside ({neutralize(exc)}); "
                "removing it in place[/]",
                highlight=False,
            )
            in_place.append((target, description))
        else:
            moved.append((target, trash, description))

    pending = list(moved)
    try:
        while pending:
            target, trash, description = pending[0]
            if not _remove_tree_report(trash, description, label=target):
                break
            pending.pop(0)
    except BaseException:
        # KeyboardInterrupt included: a half-deleted tree under a name nothing
        # looks at would let the rerun report success over leftovers.
        for target, trash, _ in pending:
            _restore_trash(target, trash)
        raise
    if pending:
        for target, trash, _ in pending:
            _restore_trash(target, trash)
        raise typer.Exit(1)
    for target, description in in_place:
        if not _remove_tree_report(target, description):
            raise typer.Exit(1)


def _remove_tree_or_exit(target: Path, description: str) -> None:
    """Remove ``target`` via :func:`_remove_trees_or_exit`; exit 1 on any residue."""
    _remove_trees_or_exit([(target, description)])


def _sweep_dead_trash(*parents: Path) -> None:
    """Delete ``.bakar-trash-<pid>-*`` siblings under ``parents`` whose pid is dead.

    A run killed between the rename and the delete strands its trash under a
    name nothing else looks at. Trash of a live pid is never touched (that run
    may still be deleting it). Leftovers are reported, not fatal.
    """
    from bakar.commands import console
    from bakar.proc_tree import pid_alive

    for parent in dict.fromkeys(parents):
        try:
            entries = sorted(parent.iterdir())
        except OSError:
            continue
        for entry in entries:
            m = _TRASH_RE.match(entry.name)
            if m is None or pid_alive(int(m.group(1))):
                continue
            if not _remove_tree_report(entry, f"Sweeping {entry.name}/"):
                console.print(f"[yellow]stale trash remains at {neutralize(entry)}[/]", highlight=False)


def _refuse_if_build_live(
    cfg: BuildConfig,
    *,
    action: str = "remove the build directory",
    doing: str = "removing the build directory",
) -> None:
    """Exit 1 before any removal when a build still holds this build directory.

    A ``peer-held`` marker refuses outright. The guard never reports a build
    running on THIS node (a marker naming this host returns None), so every
    non-peer verdict also consults :func:`kas_lock.local_build_holder`.
    ``unattributable`` and ``shared-inaction`` with no local holder only warn
    (``clean`` is the recovery path from an unreadable lock), after one
    re-read of the marker so a single failed read cannot pass for "no owner".
    """
    from bakar.commands import console
    from bakar.steps import kas_lock

    verdict = kas_lock.removal_gate_verdict(cfg)
    if verdict.refuses:
        _print_gate_refusal(verdict, action)
        raise typer.Exit(1)
    if verdict.kind == "warn":
        console.print(
            f"[yellow]warning: {markup_safe(verdict.warning)}; {doing} anyway[/]",
            highlight=False,
            soft_wrap=True,
        )


def _print_gate_refusal(verdict: GateVerdict, action: str) -> None:
    """Print the one refusal wording for a refusing :class:`GateVerdict`."""
    from bakar.commands import console

    console.print(
        f"[red]refusing to {action}: {markup_safe(verdict.label)}[/]{markup_safe(verdict.refusal)}",
        highlight=False,
        soft_wrap=True,
    )


def _clean_build_dir(cfg: BuildConfig, *, gated: bool = False) -> None:
    """Remove the BSP-specific ``build/`` dir. Shared by ``bakar clean``
    and ``bakar build --clean``. No-op if the dir is already absent; exits 1
    when the removal leaves anything behind.

    Uses :func:`bakar.fsremove.parallel_rmtree` - the same pooled-removal path
    ``clean-cache`` uses for sstate GC - so wiping a multi-hundred-GB ``tmp/``
    parallelizes per-recipe subtree deletion instead of serializing one rmtree.

    ``gated=True`` means the caller already ran :func:`_refuse_if_build_live`
    and the check is not repeated (a second run would print the unattributable
    warning twice).
    """
    if not gated:
        _refuse_if_build_live(cfg)
    build_dir = cfg.bsp_root / cfg.build_dir_name
    tmpdir = cfg.resolved_tmpdir
    # tmpdir.parent is build_dir, where the bitbake-setup clean strands the trash of a killed tmp-only removal.
    _sweep_dead_trash(build_dir.parent, tmpdir.parent)
    items: list[tuple[Path, str]] = []
    if build_dir.exists():
        items.append((build_dir, f"Removing {build_dir.name}/"))
    # The build directory moves aside before it is deleted, so a build
    # published during the delete finds none of the old tree.
    if items:
        _remove_trees_or_exit(items)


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


def _run_doctor_gate(cfg: BuildConfig, log, bsp: BspModel | None, *, dry_run: bool = False) -> None:
    """Run pre-flight checks; raise typer.Exit(2) on any blocking failure.

    A dry run leaves out ``dl-mirror-links``, the one check that writes to the
    filesystem, so ``--dry-run`` creates nothing.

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
    results = run_all(cfg, bsp, on_check=_on_check, exclude={"dl-mirror-links"} if dry_run else None)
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


RunFamily = Literal["nxp", "ti", "qcom", "generic", "bbsetup"]


def candidate_runs_dirs(workspace: Path, kas_yaml: Path | None = None) -> list[tuple[Path, RunFamily]]:
    """Return every run-search root for ``workspace``, each tagged with its family.

    The union of the locations ``report``, ``insights``, ``triage`` and
    ``triage.find_runs`` each used to spell for themselves, in a stable order:

    - ``<ws>/nxp``, ``<ws>/ti`` run roots (``BuildConfig.bsp_root/build/runs``);
    - the qcom roots ``<ws>/qcom/build-<distro>/runs`` (``BuildConfig`` names the
      qcom BUILDDIR ``build-<distro>`` under ``bsp_root = <ws>/qcom``);
    - ``<ws>/build/runs`` (generic, or ``bbsetup`` when ``ws`` is a bitbake-setup
      workspace) and every ``<ws>/build-*/build/runs`` (meta-avocado);
    - the preset fan-outs ``<ws>/build/*/build/runs`` (generic or bbsetup),
      ``<ws>/build/*/{nxp,ti}/build/runs`` and ``<ws>/build/*/qcom/build-*/runs``;
    - ``<yaml-parent>/build/runs`` when ``kas_yaml`` is given (BYO build).

    Fixed roots are listed whether or not they exist (callers skip missing
    directories); glob-derived roots only appear when present. Duplicates are
    dropped by resolved path, first tag wins.
    """
    root_family: RunFamily = "bbsetup" if is_bbsetup_workspace(workspace) else "generic"
    out: list[tuple[Path, RunFamily]] = [
        (workspace / "nxp" / "build" / "runs", "nxp"),
        (workspace / "ti" / "build" / "runs", "ti"),
    ]
    out.extend((d, "qcom") for d in sorted(workspace.glob("qcom/build-*/runs")))
    out.append((workspace / "build" / "runs", root_family))
    out.extend((d, "generic") for d in sorted(workspace.glob("build-*/build/runs")))
    out.extend((d, root_family) for d in sorted(workspace.glob("build/*/build/runs")))
    out.extend((d, "nxp") for d in sorted(workspace.glob("build/*/nxp/build/runs")))
    out.extend((d, "ti") for d in sorted(workspace.glob("build/*/ti/build/runs")))
    out.extend((d, "qcom") for d in sorted(workspace.glob("build/*/qcom/build-*/runs")))
    if kas_yaml is not None:
        out.append((kas_yaml.resolve().parent / "build" / "runs", "generic"))

    seen: set[Path] = set()
    unique: list[tuple[Path, RunFamily]] = []
    for runs_dir, family in out:
        key = runs_dir.resolve()
        if key not in seen:
            seen.add(key)
            unique.append((runs_dir, family))
    return unique


def resolve_run_config(run_dir: Path, family: RunFamily, manifest: str | None = None) -> BuildConfig:
    """Resolve the ``BuildConfig`` rooted at the workspace that owns ``run_dir``.

    ``report`` and ``insights`` read layer hashes, buildhistory and timing
    baselines off ``cfg.bsp_root``, so it must come from the selected run's own
    location rather than the workspace the user passed: a preset fan-out run
    (``<ws>/build/<preset>/{nxp,ti,qcom}/...``) lives in a sub-workspace.

    - ``generic``/``bbsetup``: ``run_dir.parents[2]`` is the bsp root
      (``ws/build/runs/ID`` -> ``ws``; ``ws/build/<p>/build/runs/ID`` ->
      ``ws/build/<p>``), resolved as ``bbsetup`` so ``bsp_root == workspace``
      (a kas-yaml sentinel would mis-detect meta-avocado from the path).
    - ``nxp``/``ti``/``qcom``: ``run_dir.parents[3]`` is the workspace that
      holds the ``<family>`` dir (``ws/nxp/build/runs/ID`` -> ``ws``).
    """
    import bakar.commands._app as _state
    from bakar.config import BSPSpec, ResolveRequest, resolve

    if family in ("generic", "bbsetup"):
        workspace = run_dir.parents[2]
        bsp_family: RunFamily = "bbsetup"
    else:
        workspace = run_dir.parents[3]
        bsp_family = family
    distro: str | None = None
    if family == "qcom":
        # ``<ws>/qcom/build-<distro>/runs/<id>``: the distro is encoded in the
        # run's own path, and resolving the default would read another
        # distro's bblayers.conf and TMPDIR.
        dir_name = run_dir.parents[1].name
        distro = dir_name.removeprefix("build-") or None
    return resolve(
        ResolveRequest(
            workspace=workspace,
            bsp_family=bsp_family,
            spec=BSPSpec(manifest=manifest, distro=distro),
            user_config=_state._USER_CONFIG,
        )
    )


def _find_run[Family: str](
    runs_dirs: list[tuple[Path, Family]],
    run_id: str | None,
) -> tuple[Path, Family] | None:
    """Locate a run directory by ID across the supplied search roots.

    Each entry is a ``(runs_dir, label)`` pair so the caller can mix
    the per-BSP roots (``workspace/nxp/build/runs``,
    ``workspace/ti/build/runs``) with a generic BYO root
    (``<yaml-parent>/build/runs``). With ``run_id=None`` returns the
    most recent run across all roots; with an explicit ID, the first
    matching entry. Returns ``None`` when nothing matches.
    """
    candidates: list[tuple[Path, Family]] = []
    for runs_dir, label in runs_dirs:
        if not runs_dir.is_dir():
            continue
        candidates.extend((entry, label) for entry in runs_dir.iterdir() if entry.is_dir())

    if not candidates:
        return None

    if run_id is None:
        candidates.sort(key=lambda pair: pair[0].name, reverse=True)
        return candidates[0]

    for run_dir, label in candidates:
        if run_dir.name == run_id:
            return (run_dir, label)
    return None


def registered_run_dir(run_id: str | None) -> Path | None:
    """The recorded run directory of a detached run registered under ``run_id``.

    Resolves through the host's detach registry, the only source when the
    current directory is no workspace.
    """
    if run_id is None:
        return None
    return detach_records.run_dir_for_run(run_id)


def registered_run_root(run_dir: Path) -> Path:
    """The build root of a run dir laid out ``<root>/build/runs/<id>``; its parent otherwise."""
    parts = run_dir.parents
    return parts[2] if len(parts) > 2 else run_dir.parent


def registered_run_entry(run_dir: Path) -> tuple[Path, RunFamily]:
    """A registered run as a ``(run_dir, family)`` pair; the registry records no family, so ``generic``."""
    return (run_dir, "generic")


def _run_started_epoch(run_dir: Path) -> float | None:
    """Best-effort build start time (epoch seconds) from the run-dir name.

    bitbake's BuildStarted event carries no timestamp, so the event log cannot
    supply one. The run directory is named ``YYYYMMDD-HHMMSS-<pid>`` at the
    start time in UTC (the pid suffix disambiguates two builds started in
    the same second - see RunLogger.run_id), so parse the leading 15-char
    timestamp and ignore the rest. Returns None when the name does not parse.
    """
    return run_id_epoch(run_dir.name)
