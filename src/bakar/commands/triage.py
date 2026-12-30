"""bakar triage subcommand - post-mortem the last build run."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

from bakar import build_layout, detach_records
from bakar.bsp_detect import is_meta_avocado_yaml, layer_repo_of
from bakar.commands import _run_roots
from bakar.commands._app import app, console
from bakar.commands._helpers import (
    WorkspaceOption,
    _bbsetup_workspace,
    _find_workspace_from_cwd,
    _resolve_workspace,
    _workspace_from_cwd,
)
from bakar.commands._run_roots import (
    RunFamily,
    _find_run,
    candidate_runs_dirs,
    registered_run_dir,
    registered_run_entry,
    registered_run_root,
)
from bakar.diagnostics import markup_safe
from bakar.log_text import excerpt_line
from bakar.release_workspace import ReleaseRoutingError
from bakar.run_records import STOPPED_STEP, last_build_config, last_run_event
from bakar.triage import analyse, is_build_failure_event, read_failure_log, terminal_run_error
from bakar.user_config import load_user_config

if TYPE_CHECKING:
    from bakar.triage import TriageReport

_BITBAKE_EVENTS_FILENAME = "bitbake-events.json"

_LOG_NOTES = {
    "outside": "logfile outside workspace, not read",
    "unreadable": "logfile unreadable on host",
}


def _run_has_failure(run_dir: Path) -> bool:
    """Report whether a run directory recorded a build failure.

    Prefers the structured ``bitbake-events.json`` (a non-empty
    ``failures[]``); falls back to a ``step_fail`` event in
    ``events.jsonl`` for run dirs predating the artifact, then to a run
    that ended on a non-zero ``run_error`` (an uncaught exception). A run
    dir that records none of these is treated as not-failed so default
    selection skips successful runs.
    """
    if _read_structured_failures(run_dir):
        return True
    events_path = run_dir / "events.jsonl"
    if last_run_event(events_path, is_build_failure_event) is not None:
        return True
    return terminal_run_error(events_path) is not None


def _read_structured_failures(run_dir: Path) -> list[dict] | None:
    """Return the normalized ``failures[]`` list, or ``None`` when absent.

    ``None`` signals "no structured artifact for this run" so the caller
    falls back to the ``kas.log`` analysis. An artifact present but with an
    empty ``failures[]`` returns ``[]`` (a parsed-but-clean run), which is
    distinct from ``None``.
    """
    events_path = run_dir / _BITBAKE_EVENTS_FILENAME
    if not events_path.is_file():
        return None
    try:
        data = json.loads(events_path.read_text())
    except json.JSONDecodeError, UnicodeDecodeError, OSError:
        # UnicodeDecodeError (a corrupt-UTF-8 artifact) is not an OSError, so it
        # must be named explicitly to fall back to kas.log rather than crash.
        return None
    if not isinstance(data, dict):
        return None
    failures = data.get("failures")
    if not isinstance(failures, list):
        return []
    return [f for f in failures if isinstance(f, dict)]


def _print_structured_failures(failures: list[dict], workspace: Path, translate_root: Path | None = None) -> None:
    """Render the structured failure records, reading each task log through
    ``read_failure_log`` (container-path translation, containment, tail and
    hints).
    """
    for failure in failures:
        recipe = failure.get("recipe") or "?"
        task = failure.get("task") or "?"
        console.print(
            f"[red]✗[/] recipe [bold]{markup_safe(str(recipe))}[/] task [bold]{markup_safe(str(task))}[/] failed",
            soft_wrap=True,
        )

        log = read_failure_log(failure.get("logfile"), workspace, translate_root=translate_root)
        if log.state == "outside":
            console.print(f"[dim]logfile outside workspace, not read: {markup_safe(str(log.path))}[/]", soft_wrap=True)
        elif log.state == "unreadable":
            console.print(f"[dim]logfile (unreadable on host): {markup_safe(str(log.path))}[/]", soft_wrap=True)
        elif log.state == "read":
            assert log.path is not None
            console.print(f"[bold]task log:[/] {markup_safe(str(log.path))}", soft_wrap=True)
            console.print(f"[dim]{markup_safe(log.path.name)} (tail):[/]", soft_wrap=True)
            for line in log.tail:
                sys.stderr.write(f"  {line.rstrip()}\n")
            sys.stderr.flush()
            if log.suggestions:
                console.print("[cyan]suggestions:[/]")
                for s in log.suggestions:
                    console.print(f"  - {markup_safe(s)}", soft_wrap=True)


def _resolve_triage_dirs(
    kas_yaml: Path | None,
    workspace: Path | None,
) -> tuple[list[tuple[Path, RunFamily]], Path, str, Path]:
    """Resolve the run directories, report root, not-found label, and container
    translation workspace for triage.

    Handles three workspace shapes: BYO kas YAML, bbsetup workspace, and
    standard nxp/ti/avocado workspace. The standard shape also discovers
    preset fan-out run dirs (``<ws>/build/<preset-subdir>/build/runs``) so
    triage can select among the per-release run dirs one ``bakar build
    --preset`` produces.

    The fourth element (``translation_workspace``) is the root against which
    container ``/work/`` paths are translated to host paths. It differs from
    ``report_root`` only for meta-avocado kas YAMLs, where ``KAS_WORK_DIR``
    is the yaml's grandparent (workspace root) rather than ``bsp_root``.
    """
    if kas_yaml is not None:
        resolved = kas_yaml.resolve()
        # Before the build-dir choice: routing (or -w naming a release
        # workspace) is what turns on the reuse policy that choice reads.
        ws = _resolve_workspace(workspace, kas_yaml=resolved, family="generic", strict_routing=False)
        try:
            shared_dir = is_meta_avocado_yaml(resolved) or (
                build_layout.layer_reuse_applies(resolved) and layer_repo_of(resolved, strict=False) is not None
            )
            # Same build root the build used: the routed release workspace
            # (when [workspaces] maps this release) and the per-worktree dir.
            build_dir = (
                build_layout.meta_avocado_build_dir_name(
                    resolved, build_layout.worktree_build_template(load_user_config()), strict=False
                )
                if shared_dir
                else None
            )
        except ReleaseRoutingError as exc:
            console.print(f"[red]{markup_safe(str(exc))}[/]", soft_wrap=True)
            raise typer.Exit(code=2) from exc
        if build_dir is not None:
            build_root = ws / build_dir
            translation_workspace = build_root.parent
        else:
            build_root = resolved.parent
            translation_workspace = build_root
        runs_dirs: list[tuple[Path, RunFamily]] = [
            (build_root / "build" / "runs", "generic"),
        ]
        report_root = build_root
        not_found_label = f"{runs_dirs[0][0]}"
    elif (setup_dir := _bbsetup_workspace(workspace)) is not None:
        runs_dirs = candidate_runs_dirs(setup_dir)
        report_root = setup_dir
        translation_workspace = setup_dir
        not_found_label = f"{setup_dir / 'build' / 'runs'}"
    else:
        ws = workspace or _workspace_from_cwd()
        # One shared set of roots (nxp/ti/qcom, meta-avocado build-*, and the
        # preset fan-out dirs) so triage, report and insights find the same
        # runs. compose_preset_output_path() encodes <distro>-<machine>-<version>
        # in the fan-out subdir, which --preset/--release match against.
        runs_dirs = candidate_runs_dirs(ws)
        avocado_dirs = sorted(ws.glob("build-*/build/runs"))
        if avocado_dirs:
            not_found_label = " or ".join(str(d) for d in avocado_dirs[:2])
        else:
            not_found_label = "nxp/build/runs/ or ti/build/runs/"
        report_root = ws
        translation_workspace = ws
    return runs_dirs, report_root, not_found_label, translation_workspace


def _select_run(
    runs_dirs: list[tuple[Path, RunFamily]],
    *,
    run_id: str | None,
    preset: str | None,
    release: str | None,
) -> tuple[Path, RunFamily] | None:
    """Choose the run dir to triage among the resolved candidates.

    An explicit ``run_id`` (from the positional argument or ``--run``)
    delegates to ``_find_run`` and overrides every other selector. The
    ``--preset``/``--release`` selectors filter candidates by a
    case-insensitive substring match against the run dir's resolved path
    (the preset subdir name encodes distro/machine/release). With no
    selector the default is the most-recent run dir that recorded a
    failure; when no candidate recorded a failure (or when only one
    candidate exists at all), it falls back to the single most-recent run
    so today's single-build behavior is preserved.
    """
    if run_id is not None:
        return _find_run(runs_dirs, run_id)

    candidates: list[tuple[Path, RunFamily]] = []
    for runs_dir, label in runs_dirs:
        if not runs_dir.is_dir():
            continue
        candidates.extend((entry, label) for entry in runs_dir.iterdir() if entry.is_dir())

    if preset:
        needle = preset.lower()
        candidates = [c for c in candidates if needle in str(c[0].resolve()).lower()]
    if release:
        needle = release.lower()
        candidates = [c for c in candidates if needle in str(c[0].resolve()).lower()]

    if not candidates:
        return None

    candidates.sort(key=lambda pair: pair[0].name, reverse=True)

    # Preserve single-build behavior: one candidate means no fan-out choice.
    if len(candidates) == 1:
        return candidates[0]

    for run_dir, label in candidates:
        if _run_has_failure(run_dir):
            return (run_dir, label)
    # No candidate recorded a failure; fall back to the most recent.
    return candidates[0]


def _registered_run_dir(run_id: str | None) -> Path | None:
    """The recorded run directory of a detached run registered under ``run_id``.

    Kept as a name here so the path-translation tests can patch it.
    """
    return registered_run_dir(run_id)


def _translation_root_for(run_dir: Path, fallback: Path) -> Path:
    """The root ``/work/`` maps to for ``run_dir``: its recorded ``work_mount``
    when the run dir lies under it, else ``fallback``. Translation only; the
    recorded value is never a containment root."""
    cfg = last_build_config(run_dir)
    mount = cfg.get("work_mount") if cfg else None
    if not isinstance(mount, str | Path):
        return fallback
    try:
        run_dir.resolve().relative_to(Path(mount).resolve())
    except ValueError, OSError:
        return fallback
    return Path(mount)


def _emit_triage_json(
    run_id: str,
    failing_step: str | None,
    fail_reason: str | None,
    recipe_log: str | None,
    suggestions: list[str],
    *,
    recipe_log_tail: list[str],
    recipe_log_note: str | None,
) -> None:
    doc = {
        "version": 1,
        "run_id": run_id,
        "failing_step": failing_step,
        "fail_reason": fail_reason,
        "recipe_log": recipe_log,
        "recipe_log_tail": [text for raw in recipe_log_tail if (text := excerpt_line(raw))],
        "recipe_log_note": recipe_log_note,
        "suggestions": suggestions,
    }
    typer.echo(json.dumps(doc, indent=2))


def _print_report(report: TriageReport) -> None:
    """Render the ``kas.log`` analysis as formatted text."""
    if report.failing_step == STOPPED_STEP:
        console.print("[yellow]■[/] run was stopped by bakar stop - cancelled on purpose, not a failure to diagnose")
    elif report.failing_step:
        console.print(
            f"[red]✗[/] step [bold]{markup_safe(report.failing_step)}[/] failed: "
            f"{markup_safe(report.fail_reason or 'no reason recorded')}",
            soft_wrap=True,
        )
    elif report.excluded_post_build_failure:
        # The build itself succeeded - this step_fail is correctly excluded
        # from failure attribution - but "no step_fail events found" would be
        # false of the file, and would hide that the post-build capture hung.
        console.print(
            f"[green]build succeeded[/] - [yellow]{markup_safe(report.excluded_post_build_failure)}[/]",
            soft_wrap=True,
        )
    else:
        console.print("[green]no step_fail events found[/]")

    if report.kas_log_tail:
        console.print("[dim]kas.log (tail):[/]")
        for line in report.kas_log_tail:
            sys.stderr.write(f"  {line.rstrip()}\n")
        sys.stderr.flush()
    if report.recipe_log:
        console.print(f"[bold]bitbake recipe log:[/] {markup_safe(str(report.recipe_log))}", soft_wrap=True)
        if report.recipe_log_tail:
            console.print(f"[dim]{markup_safe(report.recipe_log.name)} (tail):[/]", soft_wrap=True)
            for line in report.recipe_log_tail:
                sys.stderr.write(f"  {line.rstrip()}\n")
            sys.stderr.flush()
    if report.suggestions:
        console.print("[cyan]suggestions:[/]")
        for s in report.suggestions:
            console.print(f"  - {markup_safe(s)}", soft_wrap=True)


@app.command()
def triage(
    run_id: Annotated[str | None, typer.Argument(help="Run ID (YYYYMMDD-HHMMSS-PID). Latest if omitted.")] = None,
    run: Annotated[
        str | None,
        typer.Option("--run", help="Run ID to triage (alias for the positional argument; takes precedence)."),
    ] = None,
    preset: Annotated[
        str | None,
        typer.Option("--preset", help="Restrict run-dir selection to a preset (matches the preset build subdir name)."),
    ] = None,
    release: Annotated[
        str | None,
        typer.Option(
            "--release",
            help="Restrict run-dir selection to a release (matches the release/version in the build subdir name).",
        ),
    ] = None,
    kas_yaml: Annotated[
        Path | None,
        typer.Option(
            "--kas-yaml",
            "-k",
            help="kas YAML for a BYO build; runs live next to it under <yaml-parent>/build/runs/.",
        ),
    ] = None,
    workspace: WorkspaceOption = None,
    output_json: Annotated[
        bool,
        typer.Option("--json", "-j", help="Output triage result as JSON instead of formatted text."),
    ] = False,
    on: Annotated[
        str | None,
        typer.Option("--on", help="Triage the run on this host over ssh instead of locally."),
    ] = None,
) -> None:
    """Surface the last failed step of the named run (or the most recent).

    Without `--kas-yaml` searches both `nxp/build/runs/` and
    `ti/build/runs/` under the workspace, plus any preset fan-out run dirs
    under `build/<preset-subdir>/build/runs/`. Pass `--kas-yaml my.yml`
    for a BYO build whose runs live next to the YAML
    (`<yaml-parent>/build/runs/`); the BSP family is inferred from
    the run directory's location and reported as `generic` for
    generic BYO YAMLs.

    Under preset fan-out (multiple candidate run dirs) the default is the
    most-recent run dir that recorded a failure. Use `--run` (or the
    positional run ID), `--preset`, or `--release` to override that
    default selection. When the selected run dir holds a
    `bitbake-events.json` artifact, the failing recipe/task and a tail of
    the recorded task logfile are read from it; otherwise triage falls back
    to its `kas.log` analysis.
    """
    effective_run_id = run if run is not None else run_id
    if on is not None:
        if kas_yaml is not None:
            print("bakar triage: -k/--kas-yaml names a local path and cannot be combined with --on", file=sys.stderr)
            raise typer.Exit(code=2)
        from bakar.commands._remote_query import REMOTE_STATUS_TIMEOUT, run_on_host

        options = ["--json"] if output_json else []
        if preset is not None:
            options += ["--preset", preset]
        if release is not None:
            options += ["--release", release]
        raise typer.Exit(
            code=run_on_host(
                on,
                "triage",
                options,
                effective_run_id,
                workspace=workspace,
                capture_timeout=REMOTE_STATUS_TIMEOUT,
                transport_exit=2,
            )
        )

    unit_dir: Path | None = None
    if effective_run_id is not None and detach_records.is_unit_name(effective_run_id):
        unit = effective_run_id
        unit_run_id, unit_dir = _run_roots._unit_run(unit)
        if unit_run_id is None:
            console.print(f"[red]Unit {markup_safe(unit)} has no registered run yet[/]", soft_wrap=True)
            raise typer.Exit(code=1)
        print(f"bakar triage: unit {unit} -> latest registered run {unit_run_id}", file=sys.stderr)
        effective_run_id = unit_run_id

    # Two releases can share a run id, so a unit's own recorded directory wins
    # over any lookup by id.
    if unit_dir is not None and not unit_dir.is_dir():
        unit_dir = None
    registered = unit_dir or _registered_run_dir(effective_run_id)
    if registered is not None and (
        unit_dir is not None or (kas_yaml is None and workspace is None and _find_workspace_from_cwd() is None)
    ):
        # With the unit's directory, or outside any workspace, the registry is the
        # only source; skip workspace discovery, which outside one would end with
        # "Not inside a BSP workspace".
        runs_dirs: list[tuple[Path, RunFamily]] = []
        report_root = translation_workspace = registered_run_root(registered)
        not_found_label = ""
    else:
        runs_dirs, report_root, not_found_label, translation_workspace = _resolve_triage_dirs(kas_yaml, workspace)
    found = _select_run(runs_dirs, run_id=effective_run_id, preset=preset, release=release)
    if found is None and registered is not None:
        # The workspace lookup keeps precedence; the registry is the fallback.
        found = registered_run_entry(registered)
        report_root = translation_workspace = registered_run_root(registered)
    if found is None:
        if effective_run_id:
            console.print(
                f"[red]Run {markup_safe(effective_run_id)} not found under {markup_safe(not_found_label)}[/]",
                soft_wrap=True,
            )
        else:
            console.print(f"[yellow]No runs found under {markup_safe(not_found_label)}.[/]", soft_wrap=True)
        raise typer.Exit(code=1)

    run_dir, _label = found
    if not output_json:
        console.print(f"[bold]::[/] triage {markup_safe(run_dir.name)}", soft_wrap=True)

    # Structured-failure-first: when the normalized artifact is present, name
    # the failing recipe/task and print the recorded logfile excerpt instead
    # of scraping kas.log. Absent artifact (or no recorded failures) falls
    # through to the kas.log analysis below.
    structured = _read_structured_failures(run_dir)
    translate_root = _translation_root_for(run_dir, translation_workspace)
    if output_json and structured:
        f0 = structured[0]
        log = read_failure_log(f0.get("logfile"), translation_workspace, translate_root=translate_root)
        _emit_triage_json(
            run_dir.name,
            f"{f0.get('recipe')}:{f0.get('task')}",
            None,
            str(log.path) if log.path else None,
            list(log.suggestions),
            recipe_log_tail=log.tail,
            recipe_log_note=_LOG_NOTES.get(log.state),
        )
        return
    if structured:
        _print_structured_failures(structured, translation_workspace, translate_root)
        return

    # analyse translates against report_root, so that is the fallback a run
    # without a record keeps; a recorded mount root replaces it.
    report = analyse(run_dir, report_root, translate_root=_translation_root_for(run_dir, report_root))
    if output_json:
        _emit_triage_json(
            run_dir.name,
            report.failing_step,
            report.fail_reason,
            str(report.recipe_log) if report.recipe_log else None,
            list(report.suggestions),
            recipe_log_tail=report.recipe_log_tail,
            recipe_log_note=None,
        )
        return

    _print_report(report)
