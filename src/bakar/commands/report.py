"""bakar report subcommand - success-path summary of a completed build run."""

from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import sys
from typing import TYPE_CHECKING, Annotated, NoReturn

import typer

import bakar.commands._app as _state
from bakar.commands import _doctor_gate
from bakar.commands._app import app, console
from bakar.commands._helpers import (
    WorkspaceOption,
    _bbsetup_workspace,
    _find_workspace_from_cwd,
    _workspace_from_cwd,
)
from bakar.commands._run_roots import (
    _find_run,
    candidate_runs_dirs,
    registered_run_dir,
    registered_run_entry,
    resolve_run_config,
)
from bakar.report import assemble_report

if TYPE_CHECKING:
    from pathlib import Path

    from bakar.commands._run_roots import RunFamily
    from bakar.report import ReportSummary


NOT_REGISTERED = (
    "bakar report: run {run_id} is not in the run registry; "
    "only registered runs (started with --detach) are reachable without a workspace"
)


_UNREGISTERED_MARKER = "only registered runs (started with --detach)"


def run_on_host_noting_unregistered(
    command: str, host: str, options: list[str], run_id: str, workspace: Path | None
) -> int:
    """Run ``bakar <command>`` on ``host`` and name the host when it reports an unregistered run.

    The host's own message carries ``_UNREGISTERED_MARKER``; any other exit 1
    (no data, a failed read) gets no host-naming line, so it is not misdiagnosed.
    """
    from bakar.commands._remote_query import REMOTE_STATUS_TIMEOUT, run_on_host

    captured = io.StringIO()
    with contextlib.redirect_stderr(captured):
        code = run_on_host(
            host,
            command,
            options,
            run_id,
            workspace=workspace,
            capture_timeout=REMOTE_STATUS_TIMEOUT,
            transport_exit=2,
        )
    err = captured.getvalue()
    print(err, end="", file=sys.stderr)
    if code == 1 and _UNREGISTERED_MARKER in " ".join(err.split()):
        print(
            f"bakar {command}: {host} has no registered run {run_id}; "
            "only registered runs (started with --detach) are reachable",
            file=sys.stderr,
        )
    return code


def _report_on_host(
    host: str, run_id: str | None, manifest: str | None, workspace: Path | None, json_out: bool, show_sstate: bool
) -> NoReturn:
    """Run ``bakar report <run id>`` on ``host`` and exit with its status."""
    if manifest is not None:
        print("bakar report: -f/--manifest names a local path and cannot be combined with --on", file=sys.stderr)
        raise typer.Exit(code=2)
    if run_id is None:
        print("bakar report: --on needs a run id (the host's latest run is not addressable)", file=sys.stderr)
        raise typer.Exit(code=2)
    options = (["--json"] if json_out else []) + (["--show-sstate"] if show_sstate else [])
    code = run_on_host_noting_unregistered("report", host, options, run_id, workspace)
    raise typer.Exit(code=code)


@app.command("report")
def report(
    run_id: Annotated[
        str | None,
        typer.Argument(help="Run ID (YYYYMMDD-HHMMSS-PID). Latest if omitted."),
    ] = None,
    manifest: Annotated[
        str | None,
        typer.Option("--manifest", "-f", help="Manifest filename used to dispatch BSP family"),
    ] = None,
    workspace: WorkspaceOption = None,
    json_out: Annotated[
        bool,
        typer.Option("--json", help="Emit the summary as a single JSON object on stdout."),
    ] = False,
    show_sstate: Annotated[
        bool,
        typer.Option("--show-sstate", help="Show the sstate summary section."),
    ] = False,
    on: Annotated[
        str | None,
        typer.Option("--on", help="Report on the run on this host over ssh instead of locally."),
    ] = None,
) -> None:
    """Summarize a completed build run from its structured logs.

    Reads the resolved run's `events.jsonl` and layer git state and prints
    the run id, build status, duration, deploy directory and image size, and
    per-layer SHAs. With `--json` the same fields are emitted as one JSON
    object. Kernel version and recipe count are best-effort and omitted when
    unavailable.

    Outside a workspace a run id resolves through the registry of detached
    runs. `--on HOST` runs the same report on the host, which reaches only
    runs registered there (started with `--detach`).
    """
    if on is not None:
        _report_on_host(on, run_id, manifest, workspace, json_out, show_sstate)
    run_dir, family = _locate_run(run_id, workspace)
    cfg = resolve_run_config(run_dir, family, manifest)

    summary = assemble_report(run_dir, cfg)

    effective_show_sstate = show_sstate or (_state._USER_CONFIG is not None and _state._USER_CONFIG.show_sstate_summary)
    ccache_stats = _read_ccache_stats(run_dir)

    if json_out:
        payload = _json_payload(summary, show_sstate=effective_show_sstate, ccache_stats=ccache_stats)
        # stdout, not the shared console. This is the one place the project's
        # stream convention is visible in a single module: the machine-readable
        # payload is piped, so it goes to stdout, while the human report below
        # goes to stderr with every other command's output. See
        # ``commands/_app.py`` for why, and copy this shape when adding a
        # machine-readable format elsewhere.
        print(json.dumps(payload))
        return

    _print_summary(summary)
    _doctor_gate._print_layer_hashes(cfg, hashes=summary.layers)
    if effective_show_sstate:
        _print_sstate(summary)
    # Presence of the buildhistory dir is the gate - no flag. ``assemble_report``
    # already parsed the tree and recorded whether it exists, so the section and
    # its JSON fields appear only when the user opted into buildhistory.
    if summary.has_buildhistory:
        _print_buildhistory(summary)
    if summary.cache_by_language:
        _print_cache_by_language(summary)
    if ccache_stats is not None:
        _print_ccache(ccache_stats)
    if any(stat.count for stat in summary.task_family_rollup.values()):
        _print_task_families(summary)


def _locate_run(run_id: str | None, workspace: Path | None) -> tuple[Path, RunFamily]:
    """Return the run directory to report and its BSP family, or exit 1 with the reason."""
    family: RunFamily
    registered = registered_run_dir(run_id)
    in_workspace = workspace is not None or _find_workspace_from_cwd() is not None
    if registered is None and run_id is not None and not in_workspace:
        print(NOT_REGISTERED.format(run_id=run_id), file=sys.stderr)
        raise typer.Exit(code=1)
    if registered is not None and not in_workspace:
        # Outside any workspace the registry is the only source.
        runs_dirs: list[tuple[Path, RunFamily]] = []
        not_found_label = ""
        family = "generic"
    elif (setup_dir := _bbsetup_workspace(workspace)) is not None:
        runs_dirs = candidate_runs_dirs(setup_dir)
        not_found_label = f"{setup_dir / 'build' / 'runs'}"
        family = "bbsetup"
    else:
        runs_dirs = candidate_runs_dirs(workspace or _workspace_from_cwd())
        not_found_label = "nxp/build/runs/, ti/build/runs/, or build/runs/"
        family = "nxp"  # provisional default; overwritten by the resolved run's label below

    found = _find_run(runs_dirs, run_id)
    if found is None and registered is not None:
        # The workspace lookup keeps precedence; the registry is the fallback.
        found = registered_run_entry(registered)
    if found is None:
        if run_id:
            console.print(f"[red]Run {run_id} not found under {not_found_label}[/]")
        else:
            console.print(f"[yellow]No runs found under {not_found_label}.[/]")
        raise typer.Exit(code=1)

    run_dir, label = found
    if family != "bbsetup":
        family = label
    return run_dir, family


def _read_ccache_stats(run_dir: Path) -> dict | None:
    """Return the run's raw ccache tool counters, or ``None`` when absent or unreadable.

    ccache builds persist them to ccache-stats.json (the sccache stats live in
    the eventlog-derived cache_by_language section instead). A missing file
    omits its section without error. Best-effort: a decode failure yields no
    section.
    """
    ccache_path = run_dir / "ccache-stats.json"
    try:
        if ccache_path.is_file():
            return json.loads(ccache_path.read_text())
    except OSError, ValueError:
        return None
    return None


def _json_payload(summary: ReportSummary, *, show_sstate: bool, ccache_stats: dict | None) -> dict:
    """Build the ``--json`` object; optional sections are added only when they apply."""
    payload = {
        "run_id": summary.run_id,
        "status": summary.status,
        "duration_s": summary.duration_s,
        "deploy_dir": summary.deploy_dir,
        "image_size": summary.image_size,
        "layers": [dataclasses.asdict(layer) for layer in summary.layers],
        "build_revision": summary.build_revision,
        "cache_by_language": {lang: dataclasses.asdict(stat) for lang, stat in summary.cache_by_language.items()},
        "dist_by_node": summary.dist_by_node,
        "task_family_rollup": {family: dataclasses.asdict(stat) for family, stat in summary.task_family_rollup.items()},
        "go_compile_seconds": summary.go_compile_seconds,
    }
    if show_sstate:
        payload.update(
            {
                "sstate_wanted": summary.sstate_wanted,
                "sstate_local": summary.sstate_local,
                "sstate_mirrors": summary.sstate_mirrors,
                "sstate_missed": summary.sstate_missed,
                "sstate_current": summary.sstate_current,
                "sstate_match_pct": summary.sstate_match_pct,
                "sstate_complete_pct": summary.sstate_complete_pct,
            }
        )
    if summary.has_buildhistory:
        payload.update(
            {
                "buildhistory_imagesize_kib": summary.buildhistory_imagesize_kib,
                "top_packages": [list(pkg) for pkg in summary.top_packages],
                "pkg_count": summary.pkg_count,
                "layers_dirty": summary.layers_dirty,
            }
        )
    if ccache_stats is not None:
        payload["ccache_cache"] = {
            "cache_hits": ccache_stats.get("cache_hits"),
            "cache_misses": ccache_stats.get("cache_misses"),
            "hit_rate": ccache_stats.get("hit_rate"),
            "window": ccache_stats.get("window"),
        }
    return payload


def _print_summary(summary: ReportSummary) -> None:
    """Print the run id, status and the headline fields that have a value."""
    console.print(f"[bold]::[/] report {summary.run_id}")
    status_colour = "green" if summary.status == "success" else "red"
    console.print(f"status: [{status_colour}]{summary.status}[/]")
    if summary.duration_s is not None:
        console.print(f"duration: {summary.duration_s:.0f}s")
    if summary.deploy_dir:
        console.print(f"deploy: {summary.deploy_dir}")
    if summary.image_size is not None:
        console.print(f"image size: {summary.image_size} bytes")
    if summary.build_revision is not None:
        console.print(f"build_revision: {summary.build_revision}")


def _print_sstate(summary: ReportSummary) -> None:
    """Print the sstate summary section."""
    _doctor_gate._render_sstate_lines(
        console,
        render=_doctor_gate._SstateRender(
            wanted=summary.sstate_wanted,
            local=summary.sstate_local,
            mirrors=summary.sstate_mirrors,
            missed=summary.sstate_missed,
            current=summary.sstate_current,
            match_pct=summary.sstate_match_pct,
            complete_pct=summary.sstate_complete_pct,
            header_style="bold",
        ),
    )


def _print_buildhistory(summary: ReportSummary) -> None:
    """Print the buildhistory section."""
    console.print("[bold]buildhistory:[/]")
    if summary.buildhistory_imagesize_kib is not None:
        console.print(f"  image size: {summary.buildhistory_imagesize_kib} KiB")
    if summary.pkg_count is not None:
        console.print(f"  packages: {summary.pkg_count}")
    if summary.top_packages:
        console.print("  top packages:")
        for pkg, size in summary.top_packages:
            console.print(f"    {pkg}: {size} KiB")
    if summary.layers_dirty:
        console.print(f"  dirty layers: {', '.join(summary.layers_dirty)}")


def _print_cache_by_language(summary: ReportSummary) -> None:
    """Print per-language cache hits and, when distributed, the per-node counts."""
    console.print("[bold]cache by language:[/]")
    for lang, stat in summary.cache_by_language.items():
        console.print(f"  {lang}: {stat.hits} hits, {stat.misses} misses, {stat.hit_rate:.1f}% hit rate")
    if summary.dist_by_node:
        console.print("  distribution:")
        for node, count in summary.dist_by_node.items():
            console.print(f"    {node}: {count}")


def _print_ccache(ccache_stats: dict) -> None:
    """Print the raw ccache tool counters.

    Deliberately free of per-language claims: the sccache cache_by_language
    section is eventlog-derived and the two can visibly disagree post-delta.
    Older artifacts predate the "window" field, so fall back to the historical
    "this build" label.
    """
    window_label = "lifetime" if ccache_stats.get("window") == "lifetime" else "this build"
    console.print(f"[bold]ccache ({window_label}):[/]")
    console.print(f"  hits: {ccache_stats.get('cache_hits', 0)}")
    console.print(f"  misses: {ccache_stats.get('cache_misses', 0)}")
    console.print(f"  hit rate: {ccache_stats.get('hit_rate', 0.0):.1f}%")


def _print_task_families(summary: ReportSummary) -> None:
    """Print time and share per task family, then the Go compile time."""
    total_family_s = sum(stat.seconds for stat in summary.task_family_rollup.values())
    console.print("[bold]task families:[/]")
    for task_family, stat in summary.task_family_rollup.items():
        share = 100.0 * stat.seconds / total_family_s if total_family_s else 0.0
        console.print(f"  {task_family}: {stat.seconds:.0f}s, {stat.count} tasks, {share:.1f}%")
    console.print(f"  go compile: {summary.go_compile_seconds:.0f}s")
