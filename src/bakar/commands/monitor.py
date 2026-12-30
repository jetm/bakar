"""bakar monitor subcommand - one-view watch for a long sccache-dist build.

Aggregates three live signals for an in-flight Yocto/OE build:

- sccache-dist cluster load (``probe_cluster``)
- the build daemon's cache/dist stats (``probe_build_daemon``)
- bitbake task progress and recent failures, read from the run's event log

Two output modes mirror the rest of the CLI. The default is a refreshing
Rich live view on stderr; ``--json`` emits a single snapshot to stdout (and
exits), and ``--json --watch`` streams one compact NDJSON object per refresh
interval to stdout. Human/Rich output always goes to stderr so a piped
``--json`` consumer never sees decoration.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer
from rich.console import Group
from rich.markup import escape
from rich.table import Table
from rich.text import Text

import bakar.commands._app as _state
from bakar import eventlog_normalize, hashserv, prserv
from bakar.cache_render import (
    cache_backend_badge,
    ccache_doc,
    cluster_doc,
    daemon_doc,
    render_ccache_cache,
    render_ccache_cache_plain,
    render_cluster,
    render_cluster_plain,
    render_sccache_cache,
    render_sccache_cache_plain,
)
from bakar.commands._app import app, console
from bakar.commands._global_flags import global_output_mode_override, global_sccache_scheduler
from bakar.commands._helpers import (
    WorkspaceOption,
    _bsp_from_cwd,
    _dispatch_from_yaml,
    _family_from_workspace_contents,
    _resolve_workspace,
    resolve_global_config,
)
from bakar.commands._run_roots import _run_started_epoch
from bakar.commands.log import _resolve_run_dir
from bakar.config import BSPSpec, BuildConfig, ResolveRequest
from bakar.diagnostics import split_host_port
from bakar.eventlog import running_from_rows
from bakar.fmt import mask_endpoint
from bakar.launch_record import is_build_running
from bakar.output_mode import OutputMode, resolve_output_mode
from bakar.probes import probe_build_daemon, probe_ccache, probe_cluster
from bakar.run_records import frontend_alive, last_record_at, run_ended_at
from bakar.steps.build_ui import SEVERITY_PASSTHROUGH
from bakar.steps.build_ui_phase import _fmt_stall
from bakar.steps.build_ui_render import _task_style

if TYPE_CHECKING:
    from collections.abc import Callable

    from bakar.probes import BuildDaemonReport

# Never call probe_build_daemon more than once per this window so a fast
# refresh interval cannot stack heavy probes.
_DAEMON_THROTTLE_SECONDS = 3.0

# Tail length for the recent-failures panel.
_FAILURE_TAIL = 5

# How many kas.log severity lines to scan/keep.
_KAS_TAIL_LINES = 400

# Bytes first read from the end of kas.log. Typical severity output fits, but
# 400 lines of long ``| Running rustc ...`` output can exceed it, so the window
# grows (doubling) until it holds 400 complete lines, up to the hard cap below.
_KAS_TAIL_BYTES = 256 * 1024

# Hard cap on the growing tail window: bounds memory on a pathological log while
# staying far above any real 400-line tail.
_KAS_TAIL_MAX_BYTES = 8 * 1024 * 1024

# One incremental reader per monitored event log, so each refresh decodes only
# the bytes appended since the last one. The reader resets itself when the file
# shrinks, is replaced, or disappears.
_EVENT_READERS: dict[Path, eventlog_normalize.IncrementalEventLog] = {}


def _progress_artifact(path: Path) -> dict[str, Any]:
    """Return the normalized event-log artifact for ``path``, read incrementally."""
    reader = _EVENT_READERS.get(path)
    if reader is None:
        reader = _EVENT_READERS[path] = eventlog_normalize.IncrementalEventLog(path)
    reader.poll()
    # Monitor only reads the artifact, so skip the per-refresh deep copy.
    return reader.normalized(detach=False)


class _DaemonProbe:
    """Throttle wrapper around :func:`probe_build_daemon`.

    Calling the probe on every fast refresh would stack heavy subprocesses.
    This caches the last report and only re-probes once
    ``_DAEMON_THROTTLE_SECONDS`` have elapsed (monotonic clock), returning the
    cached value in between.
    """

    def __init__(self, throttle: float = _DAEMON_THROTTLE_SECONDS) -> None:
        self._throttle = throttle
        self._cached: BuildDaemonReport | None = None
        self._last: float | None = None

    def get(self) -> BuildDaemonReport:
        now = time.monotonic()
        if self._cached is None or self._last is None or (now - self._last) >= self._throttle:
            self._cached = probe_build_daemon()
            self._last = now
        return self._cached


def _resolve_scheduler_url(scheduler: str | None) -> str | None:
    """Resolve the scheduler URL the same way ``cluster-info`` does."""
    url = scheduler
    if url is None:
        url = global_sccache_scheduler()
    if url is None and _state._USER_CONFIG is not None:
        url = _state._USER_CONFIG.sccache_scheduler_url
    return url


def _recent_kas_errors(kas_log: Path, limit: int = _FAILURE_TAIL) -> list[str]:
    """Return the last ``limit`` ERROR/FATAL lines from ``kas_log``.

    Reuses ``build_ui.SEVERITY_PASSTHROUGH`` for the match but keeps only the
    hard-failure severities (ERROR/FATAL); WARNING/QA Issue lines are noise for
    a glance-and-go failure tail. Best-effort: a missing or unreadable log
    yields an empty list rather than raising.
    """
    try:
        with kas_log.open("rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            window = _KAS_TAIL_BYTES
            start = max(0, size - window)
            fh.seek(start)
            data = fh.read(size - start)
            newlines = data.count(b"\n")
            # More than _KAS_TAIL_LINES newlines leaves that many complete
            # lines after the partial first one is dropped below. Each doubling
            # reads only the bytes in front of what is already held.
            while start > 0 and window < _KAS_TAIL_MAX_BYTES and newlines <= _KAS_TAIL_LINES:
                window = min(window * 2, _KAS_TAIL_MAX_BYTES)
                new_start = max(0, size - window)
                fh.seek(new_start)
                prefix = fh.read(start - new_start)
                newlines += prefix.count(b"\n")
                data = prefix + data
                start = new_start
    except OSError:
        return []
    if start > 0:
        # The seek landed mid-line (or mid-character): drop the partial first line.
        nl = data.find(b"\n")
        data = data[nl + 1 :] if nl >= 0 else b""
    text = data.decode("utf-8", errors="replace")
    hits: list[str] = []
    for line in text.splitlines()[-_KAS_TAIL_LINES:]:
        m = SEVERITY_PASSTHROUGH.search(line)
        if m and m.group(1) in ("ERROR", "FATAL"):
            hits.append(line.strip())
    return hits[-limit:]


def _build_progress(run_dir: Path) -> dict[str, Any]:
    """Summarize bitbake task progress for ``run_dir`` from its event log.

    Reports the runqueue's planned/done/remaining task counts (so the view
    shows how far the build has to go), the currently-running tasks, elapsed
    wall time, and a tail of failures. Task totals come from the ``stats`` of
    the latest ``runQueueTask*`` event (started, completed, failed or skipped)
    the event log carries, and a clean build reports every task done; elapsed is
    derived from the run-dir name because BuildStarted has no timestamp. Reads only
    through :mod:`bakar.eventlog`, which decodes the base64-pickled raw log
    without importing bitbake.
    """
    event_log = run_dir / "bitbake_eventlog.json"
    artifact = _progress_artifact(event_log)
    reader = _EVENT_READERS.get(event_log)
    tasks = artifact["tasks"]

    succeeded = 0
    failed = 0
    setscene_rerun = 0
    for row in tasks:
        outcome = row.get("outcome")
        if outcome == "succeeded":
            succeeded += 1
        elif outcome == "failed":
            failed += 1
        elif outcome == "failed_silent":
            # setscene (sstate-restore) failure: bitbake re-runs the real task,
            # so this is a recovered cache miss, NOT a build failure. Count it
            # separately so the monitor never reports it as "N failed".
            setscene_rerun += 1

    # Running-task selection is owned by eventlog.running_from_rows so this view
    # and bakar stop cannot drift on which rows count as running. Reuse the rows
    # already normalized above instead of re-normalizing the same event log.
    running = running_from_rows(tasks)

    build = artifact["build"]
    completed = build.get("completed")

    live, _pgid, cmdline_ok = is_build_running(run_dir)
    run_live = (live and cmdline_ok) or frontend_alive(run_dir)

    start_epoch = _run_started_epoch(run_dir)
    if start_epoch is not None:
        end = run_ended_at(run_dir)
        if end is None:
            end = time.time() if run_live else last_record_at(run_dir)
        # A dead run that left no parseable record has no end to measure to;
        # falling back to now would grow its elapsed time forever.
        elapsed = None if end is None else max(0.0, end - start_epoch)
    else:
        elapsed = None

    # Runqueue total/completed (matches bitbake's "X of Y", which counts
    # setscene-covered tasks the executed-task log does not). Fall back to the
    # executed-task success count until the runqueue total is known.
    planned = build.get("tasks_total")
    rq_done = build.get("tasks_completed")
    done = rq_done if rq_done is not None else succeeded
    remaining = (planned - done) if (planned is not None and done is not None) else None

    return {
        "outcome": build.get("outcome"),
        "live": live,
        "started": build.get("started"),
        "completed": completed,
        "elapsed_seconds": elapsed,
        "tasks_total": planned,
        "tasks_done": done,
        "tasks_remaining": remaining,
        "tasks_running": len(running),
        "tasks_failed": failed,
        "tasks_setscene_rerun": setscene_rerun,
        "running": [
            {"recipe": r.recipe, "task": r.task, "cache_backend": r.cache_backend, "started": r.started_epoch}
            for r in running
        ],
        "failures": artifact["failures"][-_FAILURE_TAIL:],
        "skipped_lines": reader.skipped_lines if reader is not None else 0,
    }


def _skipped_notice(build: dict[str, Any]) -> str | None:
    """Return the notice for event-log lines that could not be read, if any."""
    skipped = build.get("skipped_lines")
    return f"{skipped} event line(s) could not be read" if skipped else None


# Extracted to bakar.diagnostics.split_host_port for reuse by the cluster
# preflight checks; kept as a module-local alias so the call site below and the
# tests that patch it are unchanged. The remaining caller is _central_running.
_split_host_port = split_host_port


def _central_daemon_status(cfg: BuildConfig) -> dict[str, Any]:
    """Report the central cross-node tier endpoints + liveness, or {} when unconfigured.

    When ``cfg.bb_hashserve`` / ``cfg.prserv_host`` are set the build points
    BB_HASHSERVE / PRSERV_HOST at the shared Rust/PostgreSQL services, so probe
    those endpoints (a plain TCP connect) rather than the per-workspace ports.
    The probe takes the configured value; the report masks its credential.
    """
    status: dict[str, Any] = {}
    if cfg.bb_hashserve:
        running = _central_running(hashserv.central_listening, cfg.bb_hashserve, hashserv.CENTRAL_DEFAULT_PORT)
        status["hashserv"] = {"url": mask_endpoint(cfg.bb_hashserve), "running": running}
    if cfg.prserv_host:
        running = _central_running(prserv.central_listening, cfg.prserv_host, prserv.CENTRAL_DEFAULT_PORT)
        status["prserv"] = {"host": mask_endpoint(cfg.prserv_host), "running": running}
    return status


def _central_running(listening: Callable[[str, int], bool], endpoint: str, default_port: int) -> bool:
    """Probe ``endpoint``; a host name the IDNA codec rejects counts as down.

    The endpoint's credential is dropped before the probe, so only the host
    and port reach the resolver.
    """
    try:
        return listening(*_split_host_port(endpoint, default_port))
    except UnicodeError:
        return False


def _daemon_status(cfg: BuildConfig) -> dict[str, Any]:
    """Resolve the cache-daemon addresses for the run, per service.

    Each of hashserv and prserv takes one of two tiers, selected by config:

    - **Central** (``cfg.bb_hashserve`` / ``cfg.prserv_host`` set): the build
      points BB_HASHSERVE / PRSERV_HOST at the shared Rust/PostgreSQL service
      and never starts the matching per-workspace daemon, so report and probe
      the central endpoint.
    - **Per-workspace** (that service not configured): bakar manages a
      bitbake-hashserv/prserv daemon keyed to the shared sstate dir and bound to
      ``cfg.cluster_bind_host``; report its address plus a liveness probe.
    """
    status = _central_daemon_status(cfg)
    bind_host = cfg.cluster_bind_host or "localhost"
    if "hashserv" not in status:
        # An adopted daemon keeps the port of its own command line, which differs
        # from the derived one. The record only counts while the daemon is alive.
        hs_running = hashserv.is_running(cfg.hashserv_state_key)
        state = hashserv.read_state(cfg.hashserv_state_key) if hs_running else None
        hs_port = state[1] if state else hashserv._workspace_port(cfg.hashserv_state_key)
        status["hashserv"] = {"url": hashserv.bound_url(hs_port, bind_host), "running": hs_running}
    if "prserv" not in status:
        pr_port = prserv._workspace_port(cfg.prserv_state_key)
        status["prserv"] = {
            "host": f"{bind_host}:{pr_port}",
            "running": prserv.is_running(cfg.prserv_state_key, bind_host=bind_host),
        }
    return status


def _daemon_rows(daemons: dict[str, Any]) -> list[tuple[str, str, bool]]:
    """Extract (name, addr, running) rows for the managed hashserv/prserv daemons.

    Shared by :func:`_render_daemons` (Rich) and :func:`_render_daemons_plain`
    (plain text) so the two renderers never drift on which daemons they list.
    """
    rendered: list[tuple[str, str, bool]] = []
    hs = daemons.get("hashserv")
    if hs:
        rendered.append(("hashserv", hs["url"].removeprefix("ws://"), hs["running"]))  # nosemgrep
    pr = daemons.get("prserv")
    if pr:
        rendered.append(("prserv", pr["host"], pr["running"]))
    return rendered


def _render_daemons(daemons: dict[str, Any]) -> Text | None:
    """Render the managed cluster-cache daemon addresses as one line.

    Returns ``None`` when no daemons are managed (non-host build) so the caller
    suppresses the line entirely rather than printing an empty header.
    """
    rendered = _daemon_rows(daemons)
    if not rendered:
        return None

    line = Text("daemons: ", style="bold")
    for i, (name, addr, running) in enumerate(rendered):
        if i:
            line.append(", ")
        line.append(f"{name} {addr} ")
        line.append("(up)" if running else "(down)", style="green" if running else "red")
    return line


def _snapshot(
    run_dir: Path, cfg: BuildConfig, url: str | None, daemon_probe: _DaemonProbe, daemons: dict[str, Any]
) -> dict[str, Any]:
    """Assemble one monitor snapshot doc (cache status + build progress).

    Mirrors the live build UI's cache-probe split (``steps/kas_build.py``'s
    ``_cache_probe``): both pick one doc type via the same
    ``if use_sccache_dist: ... elif ccache: ...`` precedence, sccache-dist
    winning when both launchers are genuinely active. This snapshot's own
    ``cluster``/``build_daemon`` vs ``ccache`` fields are therefore still
    mutually exclusive in what gets POPULATED here - that is a display
    precedence choice of this function, not a claim about the underlying
    launcher configuration. The launchers themselves follow the hybrid model
    in ``config.py`` (``BuildConfig.ccache``/``use_sccache_dist``): ccache
    stays selected as the compiler launcher for non-allow-listed recipes even
    when sccache-dist is on, so a hybrid build's ccache activity is real even
    on a snapshot where this function reports only the cluster/daemon docs.
    Both cluster/daemon and ccache are None when neither launcher is on.
    """
    cluster = None
    build_daemon = None
    ccache = None
    if cfg.use_sccache_dist:
        cluster = cluster_doc(probe_cluster(url), url)
        build_daemon = daemon_doc(daemon_probe.get())
    elif cfg.ccache:
        ccache = ccache_doc(probe_ccache(cfg.effective_ccache_dir))
    return {
        "run": run_dir.name,
        "cluster": cluster,
        "build_daemon": build_daemon,
        "ccache": ccache,
        "build": _build_progress(run_dir),
        "daemons": daemons,
    }


def _render(snapshot: dict[str, Any]) -> Group:
    """Render a monitor snapshot dict as a light Rich renderable for Live."""
    parts: list[Any] = []

    if snapshot["cluster"] is not None:
        parts.extend(render_cluster(snapshot["cluster"]))
        parts.append(render_sccache_cache(snapshot["build_daemon"]))
    elif snapshot["ccache"] is not None:
        parts.append(render_ccache_cache(snapshot["ccache"]))

    daemon_line = _render_daemons(snapshot.get("daemons") or {})
    if daemon_line is not None:
        parts.append(daemon_line)

    build = snapshot["build"]
    state = "live" if build["live"] else (build["outcome"] or "unknown")
    elapsed = build["elapsed_seconds"]
    elapsed_txt = _fmt_stall(int(elapsed)) if elapsed is not None else "?"
    done = build["tasks_done"] or 0
    total = build["tasks_total"]
    remaining = build["tasks_remaining"]
    if total:
        pct = f" {100 * done // total}%"
        tasks_txt = f"{done}/{total} tasks ({remaining} left){pct}"
    else:
        tasks_txt = f"{done} tasks done (total pending)"
    progress = Text("build: ", style="bold")
    progress.append(f"[{state}] ")
    progress.append(f"{tasks_txt}, {build['tasks_running']} running, ")
    failed_n = build["tasks_failed"]
    progress.append(f"{failed_n} failed", style="bold red" if failed_n else None)
    rerun_n = build.get("tasks_setscene_rerun") or 0
    if rerun_n:
        # recovered sstate-restore rejections, not build failures
        progress.append(f", {rerun_n} setscene re-runs", style="dim")
    progress.append(f"  elapsed {elapsed_txt}")
    parts.append(progress)
    notice = _skipped_notice(build)
    if notice is not None:
        parts.append(Text(notice, style="yellow"))

    if build["running"]:
        table = Table(show_edge=False, box=None, pad_edge=False)
        table.add_column("task", no_wrap=True)
        table.add_column("recipe", no_wrap=True)
        table.add_column("cache", no_wrap=True)
        for row in build["running"][:16]:
            task = row["task"] or "?"
            icon, colour = _task_style(task)
            glyph, badge_colour = cache_backend_badge(row.get("cache_backend"))
            table.add_row(
                Text(f"{icon} {task}", style=colour),
                Text(str(row["recipe"] or "?"), style="dim"),
                Text(glyph, style=badge_colour) if glyph else Text(""),
            )
        parts.append(table)

    failures = build["failures"]
    kas_errors = snapshot.get("kas_errors") or []
    if failures or kas_errors:
        parts.append(Text("recent failures:", style="bold red"))
        parts.extend(Text(f"  {f.get('recipe', '?')} {f.get('task', '?')}", style="red") for f in failures)
        parts.extend(Text(f"  {line}", style="red") for line in kas_errors)

    return Group(*parts)


def _monitor_error(msg: str, mode: OutputMode) -> None:
    """Print a monitor error, plain (typer.echo) under plain mode, else Rich-red."""
    if mode is OutputMode.PLAIN:
        typer.echo(msg, err=True)
    else:
        console.print(f"[red]{escape(msg)}[/]")


def _render_daemons_plain(daemons: dict[str, Any]) -> str | None:
    """Plain-text sibling of :func:`_render_daemons` (no markup/color)."""
    rendered = _daemon_rows(daemons)
    if not rendered:
        return None
    parts = [f"{name} {addr} ({'up' if running else 'down'})" for name, addr, running in rendered]
    return "daemons: " + ", ".join(parts)


def _render_plain(snapshot: dict[str, Any]) -> list[str]:
    """Render a monitor snapshot as plain text lines (no ANSI/glyphs).

    Reuses the same snapshot doc :func:`_render` consumes, so the plain and Rich
    views never drift on which fields they show.
    """
    lines: list[str] = []
    if snapshot["cluster"] is not None:
        lines.extend(render_cluster_plain(snapshot["cluster"]))
        lines.append(render_sccache_cache_plain(snapshot["build_daemon"]))
    elif snapshot["ccache"] is not None:
        lines.append(render_ccache_cache_plain(snapshot["ccache"]))

    daemon_line = _render_daemons_plain(snapshot.get("daemons") or {})
    if daemon_line is not None:
        lines.append(daemon_line)

    build = snapshot["build"]
    state = "live" if build["live"] else (build["outcome"] or "unknown")
    elapsed = build["elapsed_seconds"]
    elapsed_txt = _fmt_stall(int(elapsed)) if elapsed is not None else "?"
    done = build["tasks_done"] or 0
    total = build["tasks_total"]
    remaining = build["tasks_remaining"]
    if total:
        tasks_txt = f"{done}/{total} tasks ({remaining} left) {100 * done // total}%"
    else:
        tasks_txt = f"{done} tasks done (total pending)"
    rerun_n = build.get("tasks_setscene_rerun") or 0
    rerun_txt = f", {rerun_n} setscene re-runs" if rerun_n else ""
    lines.append(
        f"build: [{state}] {tasks_txt}, {build['tasks_running']} running, "
        f"{build['tasks_failed']} failed{rerun_txt}  elapsed {elapsed_txt}"
    )
    notice = _skipped_notice(build)
    if notice is not None:
        lines.append(notice)
    for row in build["running"][:16]:
        token = row.get("cache_backend")
        suffix = f"  cache={token}" if token else ""
        lines.append(f"  {row['task'] or '?'}  {row['recipe'] or '?'}{suffix}")

    failures = build["failures"]
    kas_errors = snapshot.get("kas_errors") or []
    if failures or kas_errors:
        lines.append("recent failures:")
        lines.extend(f"  {f.get('recipe', '?')} {f.get('task', '?')}" for f in failures)
        lines.extend(f"  {line}" for line in kas_errors)
    return lines


def _run_plain(
    run_dir: Path,
    cfg: BuildConfig,
    url: str | None,
    daemon_probe: _DaemonProbe,
    daemons: dict[str, Any],
    interval: float,
    *,
    once: bool = False,
) -> None:
    """Print plain-text snapshots to stderr until the build finishes (or once)."""
    try:
        while True:
            snapshot = _snapshot(run_dir, cfg, url, daemon_probe, daemons)
            snapshot["kas_errors"] = _recent_kas_errors(run_dir / "kas.log")
            for line in _render_plain(snapshot):
                typer.echo(line, err=True)
            if once or not snapshot["build"]["live"]:
                return
            time.sleep(interval)
    except KeyboardInterrupt:
        raise typer.Exit(code=0) from None


@app.command("monitor")
def monitor(
    kas_yaml: Annotated[
        Path | None,
        typer.Argument(
            exists=False,
            help="Optional kas YAML; runs live next to it under <yaml-parent>/build/runs/.",
        ),
    ] = None,
    run: Annotated[
        str | None,
        typer.Option("--run", help="Run ID (YYYYMMDD-HHMMSS-PID). Latest if omitted."),
    ] = None,
    scheduler: Annotated[
        str | None,
        typer.Option("--scheduler", help="Scheduler URL override (default: from --sccache-scheduler or config)"),
    ] = None,
    interval: Annotated[
        float,
        typer.Option("--interval", "-n", help="Refresh interval in seconds."),
    ] = 2.0,
    once: Annotated[
        bool,
        typer.Option("--once", help="Render a single snapshot then exit (non-watch)."),
    ] = False,
    output_json: Annotated[
        bool,
        typer.Option("--json", help="Emit one JSON snapshot to stdout and exit."),
    ] = False,
    watch: Annotated[
        bool,
        typer.Option("--watch", help="With --json, stream NDJSON (one object per interval)."),
    ] = False,
    workspace: WorkspaceOption = None,
) -> None:
    """Aggregate cluster load, build-daemon stats, and bitbake progress for a run.

    Default output is a refreshing Rich view on stderr. `--json` emits one
    snapshot doc to stdout and exits; `--json --watch` streams NDJSON, one
    compact object per `--interval` to stdout. Pass a positional kas YAML for
    BYO builds; runs are resolved next to the YAML. `--run` selects a specific
    run (default: latest).
    """
    mode = resolve_output_mode(global_output_mode_override(), isatty=sys.stderr.isatty(), ci_env=os.environ.get("CI"))
    if watch and not output_json:
        _monitor_error("--watch is only meaningful with --json", mode)
        raise typer.Exit(code=2)

    if kas_yaml is not None:
        family, _bsp = _dispatch_from_yaml(kas_yaml)
    else:
        ws_probe = _resolve_workspace(workspace, kas_yaml=kas_yaml, family=None, strict_routing=False)
        # cwd signal first (where the user stood), then a data-driven probe of
        # the workspace tree so `bakar monitor -w <qcom-ws>` run from anywhere
        # resolves qcom, then the historical nxp default.
        family = _bsp_from_cwd(ws_probe) or _family_from_workspace_contents(ws_probe) or "nxp"

    ws = _resolve_workspace(workspace, kas_yaml=kas_yaml, family=family, strict_routing=False)
    cfg = resolve_global_config(
        ResolveRequest(
            workspace=ws,
            bsp_family=family,
            spec=BSPSpec(manifest=None),
            kas_yaml=kas_yaml,
            user_config=_state._USER_CONFIG,
        )
    )
    runs_dir = cfg.runs_dir
    if not runs_dir.is_dir():
        if output_json:
            typer.echo(json.dumps({"error": "no runs yet; start one with `bakar build`"}, indent=2))
        else:
            _monitor_error("no runs yet; start one with `bakar build`", mode)
        raise typer.Exit(code=1)

    run_dir = _resolve_run_dir(runs_dir, run)
    url = _resolve_scheduler_url(scheduler)
    daemon_probe = _DaemonProbe()
    daemons = _daemon_status(cfg)

    if output_json and not watch:
        doc = _snapshot(run_dir, cfg, url, daemon_probe, daemons)
        typer.echo(json.dumps(doc, indent=2))
        return

    if output_json and watch:
        _run_watch(run_dir, cfg, url, daemon_probe, daemons, interval)
        return

    if once:
        if mode is OutputMode.PLAIN:
            _run_plain(run_dir, cfg, url, daemon_probe, daemons, interval, once=True)
        else:
            snapshot = _snapshot(run_dir, cfg, url, daemon_probe, daemons)
            snapshot["kas_errors"] = _recent_kas_errors(run_dir / "kas.log")
            console.print(_render(snapshot))
        return

    if mode is OutputMode.PLAIN:
        _run_plain(run_dir, cfg, url, daemon_probe, daemons, interval)
    else:
        _run_live(run_dir, cfg, url, daemon_probe, daemons, interval)


def _run_watch(
    run_dir: Path,
    cfg: BuildConfig,
    url: str | None,
    daemon_probe: _DaemonProbe,
    daemons: dict[str, Any],
    interval: float,
) -> None:
    """Stream NDJSON snapshots to stdout until the build finishes (one final snapshot)."""
    try:
        while True:
            doc = _snapshot(run_dir, cfg, url, daemon_probe, daemons)
            typer.echo(json.dumps(doc))
            if not doc["build"]["live"]:
                return
            time.sleep(interval)
    except KeyboardInterrupt:
        raise typer.Exit(code=0) from None


def _run_live(
    run_dir: Path,
    cfg: BuildConfig,
    url: str | None,
    daemon_probe: _DaemonProbe,
    daemons: dict[str, Any],
    interval: float,
) -> None:
    """Refresh a Rich live view on stderr until the build finishes, then a final frame."""
    from rich.live import Live

    def _snapshot_with_errors() -> dict[str, Any]:
        snapshot = _snapshot(run_dir, cfg, url, daemon_probe, daemons)
        snapshot["kas_errors"] = _recent_kas_errors(run_dir / "kas.log")
        return snapshot

    try:
        with Live(console=console, refresh_per_second=4) as live:
            while True:
                snapshot = _snapshot_with_errors()
                live.update(_render(snapshot))
                if not snapshot["build"]["live"]:
                    return
                time.sleep(interval)
    except KeyboardInterrupt:
        raise typer.Exit(code=0) from None
