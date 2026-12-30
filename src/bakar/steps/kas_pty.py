"""PTY and Live-UI orchestration for the kas build step.

Split out of :mod:`bakar.steps.kas_build`, which imports ``_run_pty_with_ui``,
``_PlainFrameController`` and a few helpers from here. The test suite patches
``kas_build._run_pty_with_ui`` and ``kas_build.subprocess.Popen`` expecting those
patches to reach this module's code. ``subprocess`` is a shared singleton module
object, so patching an attribute on it works regardless of which module imported
it. A patch on a NAME bound in ``kas_build``'s own namespace
(``_run_pty_with_ui``) does not propagate here automatically.
``_PLAIN_STATUS_INTERVAL`` is defined here, so tests patch it on this module
(``kas_pty._PLAIN_STATUS_INTERVAL``) and ``_PlainFrameController._loop`` reads it
as a plain module global.

``_build_env`` lives in :mod:`bakar.steps.kas_env` and is read through the module
object, so a test patches it there.
"""

from __future__ import annotations

import os
import pty
import re
import subprocess
import threading
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from rich.live import Live

from bakar import bsp_detect, build_scope, build_stop, journal, launch_record
from bakar.cache_render import (
    build_end_summary_plain,
    build_end_summary_rich,
    cache_delta,
    cache_hit_pct,
    ccache_doc,
    cluster_doc,
    daemon_doc,
    render_ccache_cache,
    render_cluster,
    render_sccache_cache,
)

# ``BuildConfig``, ``RunLogger`` and ``BuildUIState`` are imported at runtime, not
# under TYPE_CHECKING, because they annotate fields of ``_PtyCtx`` and a guarded
# import leaves ``get_type_hints`` on that dataclass raising ``NameError``
# (see ``test_pty_ctx_carries_every_field_unchanged`` /
# ``test_arity_boundaries.py``, which introspects every packed-context
# dataclass this way).
from bakar.config import BuildConfig  # noqa: TC001 - runtime-required, see the comment above
from bakar.eventlog import tail_events
from bakar.observability import RunLogger  # noqa: TC001 - runtime-required, see the comment above
from bakar.output_mode import OutputMode
from bakar.probes import probe_build_daemon, probe_ccache, probe_cluster
from bakar.steps import kas_env, repo_reuse
from bakar.steps.build_ui import BuildUIState  # noqa: TC001 - runtime-required, see the comment above
from bakar.steps.build_ui_phase import _fmt_stall
from bakar.steps.build_ui_render import make_renderable, plain_status_line

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import TextIO

    from rich.console import Console
    from rich.live_render import VerticalOverflowMethod

# knotty in TTY mode emits ANSI CSI escapes to manipulate the cursor and
# redraw progress lines in place.  We strip both the standard CSI form
# (ESC [ ... letter) and the less common OSC form (ESC ] ... BEL) before
# writing to kas.log so downstream tools (triage, grep, bakar log) see
# clean plain text.  The regex is deliberately conservative; anything
# exotic gets left as-is.  See ``bakar log`` for the downstream reader.
ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")
ANSI_OSC_RE = re.compile(r"\x1b\][^\x07]*\x07")
LINE_SPLIT_RE = re.compile(rb"\r\n|\n|\r")


def _strip_ansi(s: str) -> str:
    return ANSI_OSC_RE.sub("", ANSI_CSI_RE.sub("", s))


# How often the stall watchdog samples running-task log freshness.
_STALL_POLL_SECS = 30

# How often the error watchdog checks for a task failure. Short on purpose -
# unlike the stall watchdog (which waits out a long silence threshold before
# it even starts caring), this one exists to react as fast as possible once
# ui.had_task_failures flips true, matching _heartbeat's cadence.
_ERROR_POLL_SECS = 1

# Plain-mode status heartbeat tick. The TICK is the throttle: the status thread
# samples the current build state once per interval (level-sampled), so a task
# storm cannot flood the log. plain_status_line() only dedups identical lines.
_PLAIN_STATUS_INTERVAL = 2.0


class _PlainFrameController:
    """Frame controller for plain (CI) output: no Rich ``Live``, a throttled status thread.

    Exposes the exact surface :class:`_PtyRun` calls on a Rich ``Live`` - ``console``,
    ``stop()``, ``start(*, refresh=False)``, and writable ``transient`` /
    ``vertical_overflow`` attributes - as
    no-ops / plain writes, so ``_run_pty_with_ui`` needs no plain-mode branches. As a context
    manager it starts a daemon thread that prints ``plain_status_line(ui)`` on a fixed
    ``_PLAIN_STATUS_INTERVAL`` tick and joins it on exit (before the caller prints its
    post-build summary), so a stale heartbeat cannot interleave with the final lines.
    """

    def __init__(self, ui: BuildUIState, console: Console, stop_event: threading.Event) -> None:
        self.console = console
        self.transient = False
        # Read and written by the failure-freeze path, which is shared with the
        # Rich branch; plain mode has no live region for it to affect.
        self.vertical_overflow: VerticalOverflowMethod = "ellipsis"
        self._ui = ui
        self._stop_event = stop_event
        self._thread: threading.Thread | None = None

    def stop(self) -> None:
        """No-op: there is no Live region to tear down in plain mode."""

    def start(self, *, refresh: bool = False) -> None:
        """No-op: mirrors ``Live.start(refresh=...)`` so the freeze/restart path is safe."""

    def _loop(self) -> None:  # pragma: no cover - timing-driven daemon thread
        while not self._stop_event.wait(timeout=_PLAIN_STATUS_INTERVAL):
            line = plain_status_line(self._ui)
            if line is not None:
                # markup=False: the status line contains literal brackets (e.g.
                # "bakar[build]") that Rich would otherwise parse as style tags.
                self.console.print(line, markup=False)

    def __enter__(self) -> _PlainFrameController:
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        # Set the stop event ourselves so the status thread always terminates,
        # even if the body raised before its own stop_event.set() (e.g. a Ctrl-C
        # during thread startup) - otherwise the join would time out with the
        # daemon still emitting heartbeats during teardown.
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2 * _PLAIN_STATUS_INTERVAL)


@dataclass(slots=True)
class _PtyOutcome:
    """Result of a PTY-driven run: the child exit code plus stall-abort context.

    ``stall_tasks`` is the list of running task labels at the moment the stall
    watchdog aborted the build (``None`` for a normal exit), so the caller can
    record a ``stall-timeout`` step_fail instead of a bare exit code.

    ``cache_backend``/``cache_doc`` carry the active backend name and its
    per-build cache delta (computed at teardown), so the caller can print the
    build-end summary at the post-block site. Both are ``None`` when no cache
    backend was active.
    """

    rc: int | None
    stall_tasks: list[str] | None = None
    cache_backend: str | None = None
    cache_doc: dict | None = None


def _build_fail_reason(rc: int | None, stall_tasks: list[str] | None) -> str:
    """Compose the step_fail reason for a build, naming stuck tasks on a stall abort."""
    if stall_tasks:
        return f"stall-timeout: {', '.join(stall_tasks)}"
    if rc is not None:
        return f"exit_code={rc}"
    return "wrapper-crash"


def _build_fail_error(rc: int | None, stall_tasks: list[str] | None, first_error: str | None) -> str | None:
    """Return the captured error line for a plain nonzero exit, else None.

    A stall abort or a wrapper crash keeps its own reason; attaching an
    unrelated earlier error line to it would misattribute the failure.
    """
    # A negative status is death by signal (an OOM kill is -9); the exit status
    # is then the better reason, and an earlier unrelated error line would hide it.
    if stall_tasks or rc is None or rc < 0:
        return None
    return first_error or None


def _print_cache_summary(log: RunLogger, backend: str | None, doc: dict | None, output_mode: OutputMode) -> None:
    """Print the build-end cache-usage summary at the post-block summary site.

    Called from the runner's finally, after the live frame has closed, so the
    summary cannot interleave with a heartbeat frame. Best-effort: emits nothing
    when no cache backend was active and never crashes a completed build.
    """
    if not doc or backend is None:
        return
    try:
        if output_mode is OutputMode.PLAIN:
            # markup=False: the ``bakar[cache]`` prefix has literal brackets that
            # Rich would otherwise parse as a style tag (as the heartbeat does).
            summary = build_end_summary_plain(doc, backend)
            if summary:
                log.console.print(summary, markup=False)
        else:
            log.console.print(build_end_summary_rich(doc, backend))
    except Exception:  # noqa: BLE001 - best-effort; never crash a completed build
        return


def _built_machine(cfg: BuildConfig) -> str:
    """Return the machine this launch builds: ``KAS_MACHINE`` wins over the kas files.

    Qualcomm runs bitbake with its own ``MACHINE``, so it keeps the configured one.
    """
    if cfg.bsp_family == "qcom":
        return cfg.machine
    machine = os.environ.get("KAS_MACHINE")
    if not machine and cfg.bsp_family == "bbsetup":
        # cfg.machine is a placeholder here; the generated kas file names the machine.
        machine = bsp_detect.machine_from_yaml(getattr(cfg, "kas_yaml", Path()))
    return machine or cfg.machine


@dataclass(frozen=True, slots=True, kw_only=True)
class _PtyCtx:
    """The eight :func:`_run_pty_with_ui` parameters, packed into one argument.

    Field names match the former parameter names one-for-one. A
    transposed or dropped field is caught by
    ``test_pty_ctx_carries_every_field_unchanged``, which checks both call
    sites field by field, guarded by
    ``test_pty_ctx_has_no_two_fields_sharing_type_and_default`` - no two
    fields here share a type and a default, which is what lets one all-fields
    test stand in for a one-at-a-time sweep.
    """

    cmd: list[str]
    cfg: BuildConfig
    log: RunLogger
    ui: BuildUIState
    stop_event: threading.Event
    show_layers: bool = False
    output_mode: OutputMode = OutputMode.RICH
    scope_unit: str | None = None


@dataclass(slots=True, kw_only=True)
class _PtyState:
    """What a run has reached so far, readable by the cleanup after a failure at any point.

    The ``first_*``/``last_*`` docs come from the cache-probe thread. The last
    ones let the build-end persist reuse that probe rather than issuing a second
    one after the build completes. The first ones snapshot the FIRST SUCCESSFUL
    PROBE (see ``_PtyRun._refresh_cache``), NOT build start: the thread's initial
    refresh races the build process and can fail (daemon/cache not up yet), in
    which case the doc stays None until a later iteration succeeds. Any cache
    activity between build start and that first successful probe is therefore
    excluded from the build-end delta. This is a deliberate tradeoff, not a bug:
    closing the gap would require a synchronous pre-loop baseline snapshot, which
    is riskier than the narrow accuracy gap it leaves. In the degenerate case
    where the probe only ever succeeds once (first == last), the delta is
    honestly all-zero - not wrong, just narrow.
    """

    master_fd: int
    # -1 once the parent's copy is closed.
    slave_fd: int
    rc: int | None = None
    stall_tasks: list[str] | None = None
    # Per-build cache delta for the build-end summary, filled at teardown.
    cache_backend: str | None = None
    cache_doc: dict | None = None
    # None until setup built it, so the cleanup can close the run's journal
    # record even if a later setup step raised.
    emitter: journal.JournalEmitter | None = None
    # The build child, once started; the cleanup asks it whether it still runs.
    child: subprocess.Popen | None = None
    last_daemon_doc: dict | None = None
    first_daemon_doc: dict | None = None
    last_ccache_doc: dict | None = None
    first_ccache_doc: dict | None = None


def _spawn_child(ctx: _PtyCtx, state: _PtyState) -> subprocess.Popen:
    """Start ``ctx.cmd`` on the pty slave and write the launch record that names it."""
    cfg = ctx.cfg
    log = ctx.log
    with kas_env.naming_missing_kas():
        proc = subprocess.Popen(  # pragma: no cover
            ctx.cmd,
            cwd=cfg.bsp_root,
            # stdin must be a TTY too: the build sees stdout as a TTY
            # (via slave_fd) and a TTY-aware child expects stdin to be
            # one as well. Sharing the same pty slave across
            # stdin/stdout/stderr satisfies that.
            # We never write to master_fd, so the child's stdin reads
            # block indefinitely - which is fine for a batch build.
            stdin=state.slave_fd,
            stdout=state.slave_fd,
            stderr=state.slave_fd,
            # scope_env re-adds the user-bus vars systemd-run needs (a no-op
            # for an unscoped launch); the curated _build_env otherwise omits
            # them. See bakar.build_scope.scope_env.
            env=build_scope.scope_env(
                kas_env._build_env(cfg, eventlog_path=str(log.eventlog_path), warn=log.warn), cfg
            ),
            start_new_session=True,
            close_fds=True,
        )
    state.child = proc
    os.close(state.slave_fd)
    state.slave_fd = -1
    # A reuse build holds the workspace's whole-run lock; keep it for the build's own life.
    repo_reuse.keep_in_use_until_exit(cfg.workspace, proc)
    # Persist the build PGID so `bakar stop` can target this run.
    # proc.pid is the PGID because start_new_session=True above makes
    # the child a process-group leader.
    launch_record.write_launch_record(log.run_dir, pgid=proc.pid, mode="host")
    return proc


def _start_journal(ctx: _PtyCtx, state: _PtyState) -> journal.JournalEmitter:
    """Open the run's journal record and send ``build_start``.

    Structured milestones only - the build's output stays in kas.log.
    ``scope_unit`` is the join key: it lets a reader line these records up
    against systemd's own "Consumed ... CPU time" / OOM / memory-peak lines for
    the same unit, which is the correlation a log file cannot provide.
    """
    cfg = ctx.cfg
    machine = _built_machine(cfg)
    emitter = journal.JournalEmitter(
        {
            "run_id": ctx.log.run_id,
            "machine": machine or "",
            "workspace": str(cfg.bsp_root),
            **({"scope_unit": ctx.scope_unit} if ctx.scope_unit else {}),
        },
        enabled=cfg.journal,
    )
    state.emitter = emitter
    emitter.send(
        "build_start",
        f"build started: machine={machine} workspace={cfg.bsp_root}",
        **journal.health_fields(cfg.resolved_tmpdir),
    )
    return emitter


def _make_frame(ctx: _PtyCtx) -> Live | _PlainFrameController:
    """Return the frame context manager for the output mode.

    It shares the run logger's console so log.info() (the parse-complete line)
    coordinates with the live region instead of printing onto the same line as
    the setup bar.
    """
    if ctx.output_mode is OutputMode.PLAIN:
        return _PlainFrameController(ctx.ui, ctx.log.console, ctx.stop_event)
    return Live(get_renderable=partial(make_renderable, ctx.ui), console=ctx.log.console, refresh_per_second=8)


def _start_thread(target: Callable[[], None]) -> threading.Thread:
    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread


@dataclass(slots=True, kw_only=True)
class _PtyRun:
    """The worker threads of one started build, and the state they share.

    Built once the child runs and the frame is open, so ``proc``, ``emitter``
    and ``live`` are always set here. What the cleanup also needs lives in
    ``state``.
    """

    ctx: _PtyCtx
    state: _PtyState
    proc: subprocess.Popen
    kas_log: TextIO
    emitter: journal.JournalEmitter
    live: Live | _PlainFrameController
    # One-shot layer display: kas materializes bblayers.conf early in
    # the build (manifest paths have it even earlier, from setup-env),
    # so the heartbeat polls for it and prints the panel above the
    # live region as soon as the data exists - at the START of the
    # build, where it is useful, instead of after it finishes.
    layers_pending: bool
    live_frozen: bool = False
    # Rich's Live.stop() sets vertical_overflow="visible" so its final
    # frame renders uncropped, and never puts it back. The freeze
    # restarts the Live afterwards, so the value has to be carried
    # across the stop by hand - see the restore in _resume_live.
    frozen_overflow: VerticalOverflowMethod = "ellipsis"
    event_feed_count: int = 0
    event_feed_error: str = ""

    def _freeze_live(self) -> None:  # pragma: no cover
        """Stop the Live, committing the collapsed frame, and journal the failure."""
        self.frozen_overflow = self.live.vertical_overflow
        self.live.stop()
        self.live_frozen = True
        # Emitted at the freeze rather than at build end so the
        # failure is timestamped when it happened - a stop_on_error
        # build keeps running for minutes afterwards while already
        # -started tasks drain.
        report = self.ctx.ui.journal_report()
        self.emitter.send(
            "task_failed",
            f"task failed: {report.get('first_failure', 'unknown')}",
            priority=journal.PRIORITY_ERROR,
            **report,
        )

    def _resume_live(self) -> None:  # pragma: no cover
        self.live.start(refresh=True)
        # Undo Live.stop()'s one-way flip to "visible". Left alone,
        # every later frame renders uncropped, so Rich's cursor-up
        # erase is sized for a panel taller than the terminal,
        # overshoots, and each refresh stacks a fresh copy of the
        # panel instead of redrawing in place.
        self.live.vertical_overflow = self.frozen_overflow
        self.live_frozen = False
        self.ctx.ui.notify_restarted()

    def _process_line(self, line: str) -> None:  # pragma: no cover
        ui = self.ctx.ui
        self.kas_log.write(line + "\n")
        self.kas_log.flush()
        msg = ui.process_line(line)
        # Failure freeze: stop the Live BEFORE printing the first
        # error line of a task failure, committing the collapsed
        # frame (pipeline, sstate, failure count) into the
        # scrollback above the failure text about to stream.
        if not self.live_frozen and ui.take_fail_freeze():
            self._freeze_live()
        if msg:
            self.live.console.print(msg)
        info = ui.take_pending_log()
        if info:
            self.ctx.log.info(info)
        alerts = ui.take_pending_alerts()
        for alert in alerts:
            self.live.console.print(alert)
        # Resume the Live once the failure context has fully landed:
        # after the TaskFailed alert block (event feed), or on the
        # next task-counter line (regex fallback, where no event
        # will arrive).
        if self.live_frozen and (alerts or ui.take_pending_restart()):
            self._resume_live()

    def pump(self) -> None:  # pragma: no cover
        buf = b""
        while True:
            try:
                chunk = os.read(self.state.master_fd, 8192)
            except OSError:
                # EIO fires on Linux when the slave side closes
                # (child exited). Treat as EOF.
                break
            if not chunk:
                break
            buf += chunk
            while True:
                m = LINE_SPLIT_RE.search(buf)
                if m is None:
                    break
                raw = buf[: m.start()]
                buf = buf[m.end() :]
                if not raw:
                    continue
                line = _strip_ansi(raw.decode("utf-8", errors="replace"))
                self._process_line(line)
        if buf:
            tail = _strip_ansi(buf.decode("utf-8", errors="replace"))
            if tail:
                self._process_line(tail)

    def _show_layers(self) -> None:  # pragma: no cover - depends on bblayers.conf appearing mid-build
        from bakar.layers import collect_layer_hashes, layer_hash_table

        hashes = collect_layer_hashes(self.ctx.cfg)
        if hashes:
            self.live.console.print(layer_hash_table(hashes))
            self.layers_pending = False

    def heartbeat(self) -> None:
        while not self.ctx.stop_event.wait(timeout=1):
            if self.proc.poll() is not None:
                break
            # `bakar stop` signals a detached server only by its recorded identity.
            launch_record.record_servers(self.ctx.log.run_dir)
            if self.layers_pending:  # pragma: no cover - PTY-thread path
                self._show_layers()

    def event_tail(self) -> None:  # pragma: no cover
        # Authoritative feed: drive the live model from bitbake's
        # structured event log. ui.process_line (regex) stays as the
        # degraded fallback. A tailer error must never crash the
        # build, but it must not die silently either - the count and
        # error are reported after the build so a dead feed (live UI
        # quietly running on the regex fallback) is diagnosable.
        try:
            for class_name, event in tail_events(self.ctx.log.eventlog_path, self.ctx.stop_event):
                self.ctx.ui.process_event(class_name, event)
                self.event_feed_count += 1
        except Exception as exc:  # noqa: BLE001 - event feed errors are captured and reported; must not crash the build thread
            self.event_feed_error = f"{type(exc).__name__}: {exc}"

    def stall_watchdog(self) -> None:  # pragma: no cover
        # Self-guard against a wedged task (e.g. a deadlocked final
        # link): when every running task's log has been silent past
        # cfg.stall_abort_secs, SIGINT the build so it fails cleanly
        # naming the stuck task instead of spinning until the user
        # Ctrl-C's. bitbake's own keepalive output flows through the
        # PTY pump, so raw output cannot be the signal - log freshness
        # is what distinguishes a wedge from a slow-but-alive compile.
        cfg = self.ctx.cfg
        if cfg.stall_abort_secs <= 0:
            return
        while not self.ctx.stop_event.wait(timeout=_STALL_POLL_SECS):
            if self.proc.poll() is not None:
                break
            report = self.ctx.ui.stall_report()
            if report is None:
                continue
            stalled, labels = report
            if stalled >= cfg.stall_abort_secs:
                self.state.stall_tasks = labels
                self.ctx.log.warn(
                    f"build stalled: no log output for {_fmt_stall(stalled)} from running "
                    f"task(s) {', '.join(labels)}; aborting. Disable with "
                    "`bakar settings set build.stall_abort_secs 0`."
                )
                build_stop.stop_running_proc(self.proc)
                break

    def error_watchdog(self) -> None:  # pragma: no cover
        # SIGINT the build the moment any task fails, instead of
        # waiting for bitbake's own halt-on-failure to drain every
        # already-running task on its own schedule. bitbake already
        # stops scheduling *new* tasks the instant a task fails
        # regardless of this setting - this only stops bakar's live
        # view from rendering a misleadingly-normal progress display
        # while it waits for tasks that started before the failure
        # (which can run for a long time) to finish on their own.
        if not self.ctx.cfg.stop_on_error:
            return
        while not self.ctx.stop_event.wait(timeout=_ERROR_POLL_SECS):
            if self.proc.poll() is not None:
                break
            if self.ctx.ui.had_task_failures:
                self.ctx.log.warn(
                    "build failed: a task reported failure; aborting immediately. "
                    "Disable with `bakar settings set build.stop_on_error false`."
                )
                build_stop.stop_running_proc(self.proc)
                break

    def journal_progress(self) -> None:  # pragma: no cover - timing-driven daemon thread
        """Emit one full progress snapshot per ``journal_interval`` tick.

        Level-sampled rather than event-driven on purpose: the value is a
        record that keeps arriving on a predictable cadence, so a run that
        stopped moving shows up as an unchanged snapshot instead of as
        silence, which is indistinguishable from a finished build.
        """
        if not self.emitter.enabled:
            return
        cfg = self.ctx.cfg
        while not self.ctx.stop_event.wait(timeout=max(1, cfg.journal_interval)):
            report = self.ctx.ui.journal_report()
            self.emitter.send(
                "progress",
                "build progress: " + " ".join(f"{k}={v}" for k, v in report.items()),
                **report,
                **journal.health_fields(cfg.resolved_tmpdir),
                **journal.cache_fields(self.state.last_daemon_doc, self.state.last_ccache_doc),
            )

    def _sccache_lines(self) -> list:  # pragma: no cover
        cfg = self.ctx.cfg
        cluster = probe_cluster(cfg.sccache_scheduler_url)
        daemon = probe_build_daemon()
        lines = render_cluster(cluster_doc(cluster, cfg.sccache_scheduler_url))
        doc = daemon_doc(daemon) if daemon.running else None
        if doc is not None:
            self.state.last_daemon_doc = dict(doc)
            if self.state.first_daemon_doc is None:
                self.state.first_daemon_doc = dict(doc)
            # Live badge is status, not accounting: cumulative
            # so-far hit rate plus the current daemon verdict.
            self.ctx.ui.set_cache_badge(
                active=True,
                hit_pct=cache_hit_pct(doc["cache_hits"], doc["cache_misses"]),
                verdict=doc["verdict"],
            )
        lines.append(render_sccache_cache(doc))
        return lines

    def _ccache_lines(self) -> list:  # pragma: no cover
        doc = ccache_doc(probe_ccache(self.ctx.cfg.effective_ccache_dir))
        if doc is not None:
            self.state.last_ccache_doc = dict(doc)
            if self.state.first_ccache_doc is None:
                self.state.first_ccache_doc = dict(doc)
            # ccache has no distribution: cache badge only,
            # no verdict (suppresses the dist badge/token).
            self.ctx.ui.set_cache_badge(active=True, hit_pct=doc["hit_rate"], verdict=None)
        return [render_ccache_cache(doc)]

    def _refresh_cache(self) -> None:  # pragma: no cover
        # Best-effort cosmetic probe: a failure here must never crash
        # or spew from this daemon thread, so swallow everything (the
        # probes are never-raise in production; this guards the test
        # harness and any unforeseen edge).
        try:
            lines = self._sccache_lines() if self.ctx.cfg.use_sccache_dist else self._ccache_lines()
            self.ctx.ui.set_dist_lines(lines)
        except Exception:  # noqa: BLE001 - cosmetic probe, never crash the build thread
            return

    def cache_probe(self) -> None:  # pragma: no cover
        # Refresh the cluster/cache header lines shown in the build UI.
        # sccache-dist builds show the cluster + sccache daemon lines;
        # ccache builds show a single ccache hit/miss line. No-op when
        # neither cache launcher is active.
        if not (self.ctx.cfg.use_sccache_dist or self.ctx.cfg.ccache):
            return
        self._refresh_cache()  # show immediately
        while not self.ctx.stop_event.wait(timeout=3):
            self._refresh_cache()

    def wait_for_child(self) -> None:
        """Run the worker threads until the child exits, then join them.

        An interrupt during the wait stops the build and waits again; a second
        one leaves from there with ``state.rc`` unset and the threads running.
        """
        pump = _start_thread(self.pump)
        heartbeat = _start_thread(self.heartbeat)
        event_tail = _start_thread(self.event_tail)
        watchdog = _start_thread(self.stall_watchdog)
        error_watchdog = _start_thread(self.error_watchdog)
        cache_probe = _start_thread(self.cache_probe)
        _start_thread(self.journal_progress)
        try:
            self.state.rc = self.proc.wait()
        except KeyboardInterrupt:
            build_stop.stop_running_proc(self.proc)
            self.state.rc = self.proc.wait()
        self.ctx.stop_event.set()
        pump.join(timeout=5)
        heartbeat.join(timeout=2)
        watchdog.join(timeout=2)
        error_watchdog.join(timeout=2)
        if self.layers_pending:  # pragma: no cover - fast build finished before first heartbeat tick
            self._show_layers()
        event_tail.join(timeout=5)
        # Join the cache probe so the last_* docs are current before
        # persist_cache_stats reads them.
        cache_probe.join(timeout=1)

    def persist_cache_stats(self) -> None:
        """Persist this-build cache deltas and keep the active one for the summary.

        The raw counters are cumulative odometers, so persist the DELTA, not the
        lifetime total, for whichever backend was active; the probe branches are
        mutually exclusive so exactly one artifact is written. The caller of
        :func:`_run_pty_with_ui` prints the summary after the live frame closed.
        Best-effort: a persistence failure must never crash a completed build.
        """
        state = self.state
        log = self.ctx.log
        try:
            sccache_delta = cache_delta(state.first_daemon_doc, state.last_daemon_doc)
            ccache_delta = cache_delta(state.first_ccache_doc, state.last_ccache_doc)
            log.persist_sccache_stats(sccache_delta)
            log.persist_ccache_stats(ccache_delta)
            if sccache_delta is not None:
                state.cache_backend, state.cache_doc = "sccache", sccache_delta
            elif ccache_delta is not None:
                state.cache_backend, state.cache_doc = "ccache", ccache_delta
        except Exception as exc:  # noqa: BLE001 - best-effort; never crash the build
            log.warn(f"failed to persist cache stats: {exc}")

    def warn_dead_event_feed(self) -> None:
        log = self.ctx.log
        if self.event_feed_error:
            log.warn(f"bitbake event feed died ({self.event_feed_error}); live UI ran on regex fallback")
        elif self.event_feed_count == 0:
            log.warn(f"bitbake event feed inactive (0 events from {log.eventlog_path}); live UI ran on regex fallback")

    def settle_frame(self) -> None:
        """Choose what the live frame shows when it closes."""
        ui = self.ctx.ui
        if self.state.rc == 0:
            # Freeze the final frame with every reached pipeline
            # segment checked (Live renders once more on exit);
            # without this the header ends on a spinner forever.
            ui.finish()
        elif ui.had_task_failures:
            # Each failure's pipeline status and context already
            # committed inline (frozen frame + alert block);
            # repeating the frame here would wedge it between the
            # failure text and the runner's exit lines. No-op when
            # the Live is still frozen (already out of the way).
            self.live.transient = True
        else:
            # Failed without a recorded task failure (parse abort,
            # setup error): keep a collapsed closing status.
            ui.finish_failed()


def _close_run(ctx: _PtyCtx, state: _PtyState) -> None:
    """Close the journal record, drop the launch record of a finished build, close the pty.

    Runs from the launcher's ``finally``, so an aborted or crashed run still
    closes its journal record; a start with no end is exactly the shape that
    makes a journal timeline unreadable.
    """
    if state.emitter is not None:
        report = ctx.ui.journal_report()
        state.emitter.send(
            "build_end",
            f"build finished: rc={state.rc} " + " ".join(f"{k}={v}" for k, v in report.items()),
            priority=journal.PRIORITY_INFO if state.rc == 0 else journal.PRIORITY_WARNING,
            rc=state.rc,
            **report,
            **journal.cache_fields(state.last_daemon_doc, state.last_ccache_doc),
        )
        state.emitter.close()
    # A second Ctrl-C leaves the wait while the build still runs, and
    # `bakar stop` needs the record to find it. A stop can also end kas and
    # leave the detached cooker: the record stays then too. The child leads
    # the build's process group, so its pid names the group.
    child = state.child
    if child is None or (child.poll() is not None and not build_stop.survives_stop(child.pid, ctx.log.run_dir)):
        launch_record.remove_pid(ctx.log.run_dir)
    if state.slave_fd != -1:
        try:
            os.close(state.slave_fd)
        except OSError:
            pass
    try:
        os.close(state.master_fd)
    except OSError:
        pass


def _run_pty_with_ui(ctx: _PtyCtx) -> _PtyOutcome:
    """Run ``ctx.cmd`` under a PTY, pumping its output into ``ctx.ui`` live.

    The pump thread writes every line to kas.log for `bakar log` to tail,
    parses bitbake counters into a rich Progress bar, and surfaces
    ERROR/WARNING/FATAL/QA Issue lines above the bar.  Nothing goes to
    sys.stdout directly - the Progress instance owns the terminal.

    PTY plumbing: openpty() gives us a (master, slave) fd pair. We pass
    slave as the child's stdout/stderr so the build sees a TTY, which
    makes bitbake's knotty UI interactive. knotty uses CR (no newline)
    to redraw its status line in place, so we read chunks and split on
    \\r, \\n, or \\r\\n manually instead of line-iterating.

    Returns a :class:`_PtyOutcome` carrying the child exit code (``rc`` is
    ``None`` only if the wrapper crashed before ``proc.wait()`` could run) and,
    when the stall watchdog aborted the build, the wedged task labels. Does not
    do step logging, warn/err printing, PSI calibration, or sampler management -
    the caller owns those.
    """
    master_fd, slave_fd = pty.openpty()  # pragma: no cover
    state = _PtyState(master_fd=master_fd, slave_fd=slave_fd)
    try:
        with ctx.log.kas_log_path.open("w", encoding="utf-8", buffering=1) as kas_log:
            proc = _spawn_child(ctx, state)
            emitter = _start_journal(ctx, state)
            with _make_frame(ctx) as live:
                run = _PtyRun(
                    ctx=ctx,
                    state=state,
                    proc=proc,
                    kas_log=kas_log,
                    emitter=emitter,
                    live=live,
                    layers_pending=ctx.show_layers,
                )
                run.wait_for_child()
                run.persist_cache_stats()
                run.warn_dead_event_feed()
                run.settle_frame()
    finally:
        _close_run(ctx, state)
    return _PtyOutcome(
        rc=state.rc, stall_tasks=state.stall_tasks, cache_backend=state.cache_backend, cache_doc=state.cache_doc
    )
