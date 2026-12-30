"""bakar insights subcommand - per-recipe/per-task analytics for a completed run.

Renders four independently-selectable report sections computed by
:mod:`bakar.insights_sstate`, :mod:`bakar.insights_timing`,
:mod:`bakar.insights_pressure`, and :mod:`bakar.insights_disk` from a
resolved run directory's persisted artifacts:

- ``--sstate``: per-recipe sstate cache hit/miss breakdown.
- ``--timing``: per-task wall-clock duration, top-N slowest tasks, and a
  best-effort critical-path section computed from this run's own captured
  dependency graph.
- ``--pressure``: PSI CPU/IO/memory time-share summary with a verdict.
- ``--disk``: per-run disk-usage growth with an optional threshold warning.

With no flags, all four sections render. Run-dir selection mirrors
``bakar report``: an explicit run ID argument, or the latest run under the
resolved workspace's search roots when omitted - never an aggregate across
multiple runs, so a ``--preset`` multi-release build's ``bakar insights`` (no
selector) targets and names exactly one run.

The critical-path sub-section is computed from this run's own captured
dependency graph - the ``task-depends.dot`` written into the run directory
during the build (see :func:`_dependency_source`), never a fresh
``bitbake -g <recipe>`` invocation. The reader correlates that capture
against the run's own build window and raises with a specific reason when
it cannot be used, rather than returning a sentinel - see that function for
the exact failure modes. The path is then gated on its own graph-join rate
(:class:`bakar.insights_timing.GraphJoin`, 95% threshold): below that rate
the section refuses rather than publishing a chain over a partially-joined
graph.

That has a consequence worth stating rather than leaving to be discovered: the
concurrency floor is ``max(CPU floor, critical path)`` and needs BOTH bounds, so
it renders unavailable whenever either one is - most commonly when the graph
join falls short of its gate, or when no dependency graph was captured for
this run at all. It degrades rather than falling back to the CPU floor alone,
which would put a throughput bound under a concurrency bound's name - see
:class:`bakar.insights_timing.ConcurrencyFloor`. A ``buildstats_source`` IS
supplied, so the join and CPU-floor sections render for real from
``cfg.resolved_tmpdir`` - for the capture correlated with the reported run's own
build window, never simply the newest one (see :func:`_buildstats_source`).

The artifact itself comes from the run's persisted ``bitbake-events.json`` when
one exists, and only from re-normalizing the raw log when it does not. The
persisted copy is the one written on the BUILD host, and it is what makes the
recorded core count beside the CPU floor a true statement - see
:func:`_load_artifact`.
"""

from __future__ import annotations

import json
import platform
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

import typer
from rich.markup import escape

from bakar import buildstats, eventlog_normalize, native_ledger, task_timings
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
    registered_run_root,
    resolve_run_config,
)
from bakar.fmt import neutralize
from bakar.insights_disk import disk_report
from bakar.insights_natives import NativesInputs, NativesReport, natives_report
from bakar.insights_pressure import pressure_report
from bakar.insights_sstate import sstate_report
from bakar.insights_timing import correlation_window, timing_report
from bakar.observability import RunLogger
from bakar.run_records import last_build_config
from bakar.steps import kas_build

if TYPE_CHECKING:
    from collections.abc import Callable

    from bakar.config import BuildConfig

_SIZE_SUFFIXES: dict[str, int] = {
    "b": 1,
    "kb": 1024,
    "mb": 1024**2,
    "gb": 1024**3,
    "tb": 1024**4,
    "k": 1024,
    "m": 1024**2,
    "g": 1024**3,
    "t": 1024**4,
}


def _parse_size_bytes(raw: str) -> int:
    """Parse a human-readable size like ``"5GB"`` or ``"512"`` into bytes.

    A bare integer (no suffix) is interpreted as already being in bytes.
    Suffixes are case-insensitive and use binary (1024-based) multiples,
    matching how disk sizes are commonly reported (5GB = 5 * 1024**3 bytes).
    Raises :class:`typer.BadParameter` for an unparseable value.
    """
    text = raw.strip()
    for suffix, multiplier in sorted(_SIZE_SUFFIXES.items(), key=lambda pair: -len(pair[0])):
        if text.lower().endswith(suffix) and text[: -len(suffix)].strip():
            number = text[: -len(suffix)].strip()
            try:
                return int(float(number) * multiplier)
            except ValueError:
                break
    try:
        return int(text)
    except ValueError:
        raise typer.BadParameter(f"could not parse size: {raw!r} (expected e.g. '5GB' or a byte count)") from None


def _load_artifact(log: RunLogger) -> dict:
    """Read the run's artifact, preferring the one persisted ON THE BUILD HOST.

    ``bitbake-events.json`` is written by ``RunLogger.persist_bitbake_events``
    at the end of the build, so its ``host`` block records the machine that ran
    the build. Re-normalizing the raw ``bitbake_eventlog.json`` here instead
    re-runs ``eventlog_normalize._host_block`` on whatever machine is doing the
    ANALYSIS, and the CPU floor then divides by the analysing host's core count
    while printing "recorded at capture" beside it - a false provenance claim,
    and the exact defect design D4 exists to avoid.

    A run predating schema 5 has ``host: None`` in its persisted artifact. That
    is left alone: it degrades to the CPU floor's "no recorded core count" note,
    which is the correct outcome. Synthesizing a host block here would trade a
    withheld floor for a falsely-attributed one.

    Falls back to normalizing the raw log only when the persisted artifact is
    absent or unreadable - the pre-persist runs. That fallback runs
    ``eventlog_normalize._host_block`` HERE, on the analysing host, so the
    ``host`` block it synthesizes describes this machine and not the one that
    built. Keeping it would reintroduce the same false-provenance claim on the
    fallback path that preferring the persisted artifact removed from the
    primary one: patching ``os.cpu_count`` on the analysing host moved the
    reported divisor with it, under a note reading "recorded at capture".

    So the block is dropped. The floor then degrades to its existing "no
    recorded core count" note, which is the same trade the pre-schema-5 case
    above makes - a withheld floor beats a falsely attributed one. Every other
    section of the artifact is untouched, because none of them claims to
    describe the build host.
    """
    persisted = log.bitbake_events_path
    if persisted.is_file():
        try:
            data = json.loads(persisted.read_text())
        except OSError, ValueError:
            data = None
        if isinstance(data, dict):
            return data
    return eventlog_normalize.normalize(log.eventlog_path, record_host=False)


def _buildstats_source(tmpdir: Path, window: tuple[float, float] | None) -> Callable[[], buildstats.BuildstatsRun]:
    """Return the zero-argument buildstats reader for one named run."""

    def read() -> buildstats.BuildstatsRun:
        if window is None:
            # Still let discovery run. Short-circuiting straight to
            # "uncorrelated" reported an ABSENT tree as though a capture had
            # been found and merely could not be matched to this run - the
            # spec's first requirement is that those stay distinct outcomes,
            # and a reader sent looking for a mis-correlated capture that was
            # never there is exactly the confusion it forbids. ``read_run``
            # settles absent and empty before it selects anything, so asking it
            # first costs one stat on the tree that is not there.
            discovered = buildstats.discover(tmpdir)
            if discovered is not None:
                return discovered
            return buildstats.BuildstatsRun(
                outcome="uncorrelated",
                note=(
                    "this run's artifact records no build start/finish pair, so none of the "
                    f"captures under {Path(tmpdir) / buildstats.BUILDSTATS_DIR_NAME} can be "
                    "shown to belong to it"
                ),
            )
        return buildstats.read_run(tmpdir, window=window)

    return read


#: How long after a build's end a capture may still be counted as its own.
#: Generous on purpose: the job is to reject a graph from a DIFFERENT build -
#: which is hours or days away - not to police the seconds between a build's
#: last task and the capture that follows it. A tight bound here would reject
#: honest captures on a loaded machine and buy nothing against the case that
#: matters.
GRAPH_CORRELATION_TOLERANCE_S = 3600.0


def _dependency_source(run_dir: Path, window: tuple[float, float] | None) -> Callable[[], tuple[str, str]]:
    """Return the zero-argument reader for this run's captured dependency graph.

    Raises rather than returning a sentinel when the graph cannot be used.
    :func:`~bakar.insights_timing._compute_critical_path` catches any exception
    from this callable and renders the message as the unavailability note, so
    raising is what carries a specific reason to the reader - where returning
    ``None`` would collapse "no graph was captured", "the graph belongs to a
    different build" and "no source was supplied" into one blank line.

    Provenance is checked rather than inferred from co-location. A run directory
    is per-run, so a stale graph is unlikely - but "unlikely" is what the
    buildstats join gate was also told, and the marker costs one read.
    """

    def read() -> tuple[str, str]:
        marker_path = run_dir / kas_build.GRAPH_MARKER_NAME
        try:
            marker = json.loads(marker_path.read_text())
        except OSError as exc:
            raise RuntimeError(f"no dependency graph captured for this run ({exc})") from exc
        except ValueError as exc:
            raise RuntimeError(f"dependency-graph marker at {marker_path} is unreadable ({exc})") from exc
        if not isinstance(marker, dict):
            raise RuntimeError(  # noqa: TRY004 - corrupt data in a file, not a caller type error
                f"dependency-graph marker at {marker_path} is not an object"
            )

        captured_at = marker.get("captured_at")
        if not isinstance(captured_at, int | float):
            raise RuntimeError(  # noqa: TRY004 - corrupt data in a file, not a caller type error
                "dependency-graph marker records no capture time, so it cannot be correlated"
            )
        if window is None:
            raise RuntimeError(
                "this run's artifact records no build start/finish pair, so the captured graph "
                "cannot be shown to belong to it"
            )
        start, end = window
        if not (start <= captured_at <= end + GRAPH_CORRELATION_TOLERANCE_S):
            raise RuntimeError(
                f"the captured graph does not belong to this run: captured at {captured_at:.0f}, "
                f"outside the run's window {start:.0f}-{end:.0f}"
            )

        texts: list[str] = []
        for name in kas_build.GRAPH_ARTIFACTS:
            path = run_dir / name
            try:
                texts.append(path.read_text(errors="replace"))
            except OSError as exc:
                raise RuntimeError(f"dependency graph incomplete: {name} unreadable ({exc})") from exc
        return texts[0], texts[1]

    return read


def _load_json_list(path: Path) -> list[dict]:
    """Read ``path`` as a JSON list, returning ``[]`` when absent or malformed."""
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text())
    except OSError, ValueError:
        return []
    return data if isinstance(data, list) else []


def _render_sstate(report) -> None:
    console.print("[bold]sstate:[/]")
    if report.message is not None:
        console.print(f"  {escape(report.message)}")
        return
    for stat in report.recipes:
        # stat.recipe comes from the on-disk event log, not a trusted
        # constant - escape it so a recipe name containing "[...]" can't be
        # parsed as Rich markup (same class of bug already fixed in _render_disk).
        console.print(
            f"  {escape(stat.recipe)}: {stat.hits} hits, {stat.misses} misses, {stat.miss_ratio * 100:.1f}% miss"
        )


def _render_timing(report) -> None:
    # Printed FIRST, above the durations it qualifies. Every number below is
    # comparable only against another run in the same regime - 26.4 min cold
    # against 8.9 min seeded is a 65% swing on this fleet - so a reader who
    # sees the timings before the regime has already begun the comparison the
    # regime line exists to prevent.
    console.print("[bold]regime:[/]")
    console.print(f"  {escape(report.regime.note)}")
    console.print("[bold]timing:[/]")
    if not report.top_slowest:
        console.print("  no timing data found for run")
    for d in report.top_slowest:
        baseline = ""
        if d.baseline_mean is not None:
            baseline = f" (baseline mean {d.baseline_mean:.1f}s)"
        # d.recipe/d.task come from the on-disk event log - escape for the
        # same reason as _render_sstate above.
        console.print(f"  {escape(d.recipe)}:{escape(d.task)}: {d.duration:.1f}s{baseline}")
    # Each section renders its own lines rather than being reformatted here:
    # the refusal wording and the "no duration reaches a refused section"
    # invariant belong to the section that decided to refuse, and a second
    # formatter at the call site is a second place for a refused number to leak
    # back in. Notes carry on-disk paths and recipe names, so escape as above.
    for header, section in (
        ("critical path", report.critical_path),
        ("graph join", report.graph_join),
        ("buildstats join", report.buildstats_join),
        ("cpu floor", report.cpu_floor),
        ("concurrency floor", report.concurrency_floor),
        ("task churn", report.task_churn),
    ):
        console.print(f"[bold]{header}:[/]")
        for line in section.report_lines():
            console.print(escape(line))


def _render_pressure(report) -> None:
    console.print("[bold]pressure:[/]")
    if not report.available:
        console.print(f"  {report.verdict}")
        return
    for dim, pct in report.time_share.items():
        console.print(f"  {dim}: {pct:.1f}%")
    console.print(f"  verdict: {report.verdict}")


_DEFAULT_TOP = 10

_HASH_PREFIX_RE = re.compile(r"[0-9a-fA-F]{2}")

#: Examples shown per cause group.
_NATIVES_EXAMPLES = 5


def _sstate_namespaces(sstate_dir: Path) -> list[Path]:
    """Top-level sstate directories that are namespaces (``universal``, ``cachyos``).

    Dot-directories and the two-hex-character hash-prefix directories that hold
    the objects themselves are not namespaces.
    """
    try:
        entries = sorted(sstate_dir.iterdir())
    except OSError:
        return []
    return [e for e in entries if e.is_dir() and not e.name.startswith(".") and not _HASH_PREFIX_RE.fullmatch(e.name)]


def _native_seed_dirs(sstate_dir: Path) -> list[Path]:
    """The per-release ``<sstate>/.native-seed/<release>`` directories that exist.

    bitbake symlinks siginfo fetched through ``SSTATE_MIRRORS=file://.../.native-seed/...``
    into SSTATE_DIR, so the helper must be allowed to open those symlink targets. The
    seed directories are bakar-owned and sit under the sstate root the user already
    trusts for object content. One ``iterdir``, no recursion.
    """
    try:
        return sorted(e for e in (sstate_dir / ".native-seed").iterdir() if e.is_dir())
    except OSError:
        return []


def _render_natives(report: NativesReport) -> None:
    console.print("[bold]natives:[/]")
    if report.error:
        console.print(f"  [red]{neutralize(report.error)}[/]")
        return
    if report.message:
        console.print(f"  {neutralize(report.message)}")
    console.print(f"  executed tasks: {report.executed_tasks}, restored: {report.restored}")
    console.print(
        f"  rebuilt recipes: {report.rebuilt_recipes} "
        f"(attributed {report.attributed}, not recoverable {report.not_recoverable}, "
        f"no previous signature {report.no_previous}, unchanged {report.unchanged})"
    )
    for group in report.groups:
        examples = ", ".join(
            f"{neutralize(recipe)}:{neutralize(task)}" for recipe, task in group.examples[:_NATIVES_EXAMPLES]
        )
        console.print(
            f"  {neutralize(group.kind)} {neutralize(group.subject)}: {group.recipes} recipes"
            + (f" (e.g. {examples})" if examples else "")
        )
    for title, groups in (
        ("not recoverable", report.not_recoverable_groups),
        ("no previous signature", report.no_previous_groups),
    ):
        for rgroup in groups:
            console.print(f"  {title}: {neutralize(rgroup.reason)}: {rgroup.recipes} recipes")


def _render_disk(report) -> None:
    console.print("[bold]disk:[/]")
    if report.message is not None:
        console.print(f"  {escape(report.message)}")
    elif report.growth_bytes is not None:
        console.print(f"  growth: {report.growth_bytes} bytes")
    if report.warning is not None:
        console.print(f"  [yellow]{escape(report.warning)}[/]")
    for event in report.full_events:
        # event["message"]/["path"] is free-form bitbake error text (e.g. a
        # bracketed path) - escape it so Rich never parses it as markup
        # (matches the existing convention in commands/presets.py).
        console.print(f"  [red]disk full:[/] {escape(str(event))}")


@app.command("insights")
def insights(
    run_id: Annotated[
        str | None,
        typer.Argument(help="Run ID (YYYYMMDD-HHMMSS-PID). Latest if omitted."),
    ] = None,
    manifest: Annotated[
        str | None,
        typer.Option("--manifest", "-f", help="Manifest filename used to dispatch BSP family"),
    ] = None,
    workspace: WorkspaceOption = None,
    show_sstate: Annotated[
        bool,
        typer.Option("--sstate", help="Show the per-recipe sstate hit/miss report."),
    ] = False,
    show_timing: Annotated[
        bool,
        typer.Option("--timing", help="Show the per-task timing and top-N-slowest report."),
    ] = False,
    show_pressure: Annotated[
        bool,
        typer.Option("--pressure", help="Show the PSI CPU/IO/memory pressure report."),
    ] = False,
    show_disk: Annotated[
        bool,
        typer.Option("--disk", help="Show the disk-usage growth report."),
    ] = False,
    show_natives: Annotated[
        bool,
        typer.Option(
            "--natives",
            help=(
                "Show the native/cross rebuild attribution report. Not part of the default view: "
                "it runs bitbake's signature comparison in a helper process."
            ),
        ),
    ] = False,
    top: Annotated[
        int,
        typer.Option("--top", help="Number of slowest tasks to show in the timing report."),
    ] = _DEFAULT_TOP,
    growth_threshold: Annotated[
        str | None,
        typer.Option("--growth-threshold", help="Warn when disk growth exceeds this size (e.g. 5GB)."),
    ] = None,
    on: Annotated[
        str | None,
        typer.Option("--on", help="Report on the run on this host over ssh instead of locally."),
    ] = None,
) -> None:
    """Render per-recipe/per-task analytics for a completed run.

    Reads the resolved run's normalized event artifact (and, for
    `--pressure`/`--disk`, its persisted PSI/disk-sample sibling files)
    and prints the requested sections. With no `--sstate`/`--timing`/
    `--pressure`/`--disk`/`--natives` flag, the four default sections render. Selects the
    latest run under the workspace's search roots unless an explicit run ID
    is given, and always names the run it reported on. Outside any workspace a
    run ID resolves through the detach registry; `--on HOST` runs the same
    report on that host for a registered run.
    """
    if on is not None:
        _insights_on_host(
            on,
            run_id,
            workspace=workspace,
            manifest=manifest,
            sections=[
                flag
                for flag, enabled in (
                    ("--sstate", show_sstate),
                    ("--timing", show_timing),
                    ("--pressure", show_pressure),
                    ("--disk", show_disk),
                    ("--natives", show_natives),
                )
                if enabled
            ],
            top=top,
            growth_threshold=growth_threshold,
        )

    registered = registered_run_dir(run_id)
    outside_workspace = workspace is None and _find_workspace_from_cwd() is None
    if run_id is not None and registered is None and outside_workspace:
        console.print(
            f"[red]Run {run_id} not found on {platform.node()}: only registered runs (started with --detach) "
            "are reachable outside a workspace[/]"
        )
        raise typer.Exit(code=1)

    family: Literal["nxp", "ti", "qcom", "generic", "bbsetup"]
    if registered is not None and outside_workspace:
        # Outside any workspace the registry is the only source; skip workspace
        # discovery, which would end with "Not inside a BSP workspace".
        ws = registered_run_root(registered)
        not_found_label = ""
        family = "generic"
        runs_dirs: list = []
    elif (setup_dir := _bbsetup_workspace(workspace)) is not None:
        ws = setup_dir
        not_found_label = f"{setup_dir / 'build' / 'runs'}"
        family = "bbsetup"
    else:
        ws = workspace or _workspace_from_cwd()
        not_found_label = "nxp/build/runs/, ti/build/runs/, or build/runs/"
        family = "nxp"  # provisional default; overwritten by the resolved run's label below
    if not (registered is not None and outside_workspace):
        runs_dirs = candidate_runs_dirs(ws)

    found = _find_run(runs_dirs, run_id)
    if found is None and registered is not None:
        # The workspace lookup keeps precedence; the registry is the fallback.
        found = registered_run_entry(registered)
        ws = registered_run_root(registered)
    if found is None:
        if run_id:
            console.print(f"[red]Run {run_id} not found under {not_found_label}[/]")
        else:
            console.print(f"[yellow]No runs found under {not_found_label}.[/]")
        raise typer.Exit(code=1)

    run_dir, label = found
    if family != "bbsetup":
        family = label
    log = RunLogger(runs_dir=run_dir.parent, run_id=run_dir.name)

    # timing_report's baseline annotation reads a per-BSP-root/machine/mode
    # scoped file (task_timings.timings_path_for) - the DEFAULT_TIMINGS_PATH
    # timing_report falls back to when no baselines_path is given is never
    # written to by a real build, so baseline annotation would silently never
    # fire without this. Resolve the config from the run's own root (as
    # ``bakar report`` does) to recover the same scoped path.
    cfg = resolve_run_config(run_dir, family, manifest)
    # The machine comes from the run's own record: the config does not know which
    # one an earlier build got from KAS_MACHINE or its kas files.
    recorded_machine = (last_build_config(run_dir) or {}).get("machine")
    baselines_path = task_timings.timings_path_for(
        cfg.bsp_root, recorded_machine if isinstance(recorded_machine, str) and recorded_machine else cfg.machine
    )

    threshold_bytes = _parse_size_bytes(growth_threshold) if growth_threshold is not None else None

    show_all = not (show_sstate or show_timing or show_pressure or show_disk or show_natives)

    console.print(f"[bold]:: insights {log.run_id}[/]")

    # Normalizing re-reads and re-unpickles the whole raw event log; load it
    # once and share it across sections instead of once per section.
    artifact: dict = {}
    if show_sstate or show_timing or show_disk or show_natives or show_all:
        artifact = _load_artifact(log)

    if show_sstate or show_all:
        _render_sstate(sstate_report(artifact))

    if show_timing or show_all:
        # ``cfg.resolved_tmpdir``, never a guessed ``<workspace>/build/tmp``: a
        # workspace can hold one build directory per machine, and the naive path
        # is empty on exactly the workspace whose per-machine directories hold
        # every capture (see :func:`bakar.buildstats.read_run`).
        #
        # ``window`` is what ties the capture to THIS run. This command takes an
        # explicit run id, so without it reporting on an older run joins that run
        # against the newest capture - a different build's records, which join at
        # near 100% because consecutive builds of one target execute a
        # near-identical (PN, task) set, so the gate passes over exactly the case
        # it exists to catch.
        #
        # An artifact with no build window cannot correlate at all, and falls
        # through to the same refusal rather than to ``read_run``'s newest-capture
        # default - which is right for a caller that wants whatever ran last, and
        # wrong for every caller that named a run.
        window = correlation_window(artifact)
        _render_timing(
            timing_report(
                artifact,
                top_n=top,
                baselines_path=baselines_path,
                buildstats_source=_buildstats_source(cfg.resolved_tmpdir, window),
                # Reads the graph this run captured at build time. The live
                # `bitbake -g` this command used to need is what made the
                # critical path - and with it the concurrency floor - impossible
                # from a persisted run directory: it is not a pure function over
                # one, and the recipe to graph is not knowable from one either.
                # Both are knowable at build time, so the capture moved there.
                dependency_source=_dependency_source(run_dir, window),
            )
        )

    if show_pressure or show_all:
        psi_samples = _load_json_list(log.psi_samples_path)
        _render_pressure(pressure_report(psi_samples))

    if show_disk or show_all:
        disk_samples = _load_json_list(log.disk_samples_path)
        _render_disk(disk_report(disk_samples, artifact, threshold_bytes=threshold_bytes))

    if show_natives:
        # A generic workspace resolves cfg against its per-machine build directory, but its
        # bitbake checkout sits at the workspace top, so the library is found from the workspace.
        lib_workspace = ws if family == "generic" else None
        natives = _natives_for(cfg, run_dir, artifact, lib_workspace)
        _render_natives(natives)
        if natives.error:
            raise typer.Exit(code=1)


def _insights_on_host(
    host: str,
    run_id: str | None,
    *,
    workspace: Path | None,
    manifest: str | None,
    sections: list[str],
    top: int,
    growth_threshold: str | None,
) -> None:
    """Run ``bakar insights`` on ``host`` for a registered run and exit with its status."""
    if manifest is not None:
        print("bakar insights: -f/--manifest names a local file and cannot be combined with --on", file=sys.stderr)
        raise typer.Exit(code=2)
    if run_id is None:
        print("bakar insights: --on needs a run ID: only registered runs are reachable on the host", file=sys.stderr)
        raise typer.Exit(code=2)
    from bakar.commands.report import run_on_host_noting_unregistered

    options = list(sections)
    if top != _DEFAULT_TOP:
        options += ["--top", str(top)]
    if growth_threshold is not None:
        options += ["--growth-threshold", growth_threshold]
    code = run_on_host_noting_unregistered("insights", host, options, run_id, workspace)
    raise typer.Exit(code=code)


def _natives_for(cfg: BuildConfig, run_dir: Path, artifact: dict, lib_workspace: Path | None = None) -> NativesReport:
    sstate_dir = native_ledger.effective_sstate_dir(cfg.sstate_dir)
    if sstate_dir is None:
        return NativesReport(error="no sstate directory is configured (set SSTATE_DIR or the sstate_dir config key)")
    inputs = NativesInputs(
        run_dir=run_dir,
        sstate_dir=sstate_dir,
        sstate_namespaces=_sstate_namespaces(sstate_dir),
        stamp_roots=native_ledger.stamp_roots(cfg.resolved_tmpdir, cfg.bsp_root / cfg.build_dir_name),
        bitbake_lib=(lib_workspace / "bitbake" if lib_workspace else cfg.bitbake_bin_path.parent) / "lib",
        extra_allowed_roots=_native_seed_dirs(sstate_dir),
    )
    return natives_report(artifact, inputs=inputs)
