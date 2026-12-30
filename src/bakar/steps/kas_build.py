"""Run the kas build and the live bitbake runs bakar starts.

:mod:`bakar.steps.kas_yaml` resolves the kas YAML and its overlays, and
:mod:`bakar.steps.kas_dryrun` renders the dry-run output; this step launches
kas on the result. The ``kas shell`` and subcommand runners are in
:mod:`bakar.steps.kas_shell`.

Builds invoke ``kas`` directly on the host. Overlays, parallelism, PTY, UI
parsing and telemetry all run on that one path.

A pseudo-TTY is allocated for the kas subprocess so that bitbake's knotty
interactive UI is enabled, which emits footer lines including
``Currently N running tasks (X of Y)`` and per-task lines like
``N: PF do_task - elapsed (pid P)`` several times per second.
These are parsed by :mod:`bakar.steps.build_ui` into a Rich Live
display. The PTY also means bitbake's stdout is line-flushed rather
than block-buffered, so ``bakar log`` and the progress bar stay
responsive during long compile phases.

The live UI streams raw kas.log lines through unchanged and rewrites no
recipe-log paths.
"""

from __future__ import annotations

import shutil
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rich.markup import escape

from bakar import (
    build_scope,
    build_stop,
    native_ledger,
    task_timings,
)
from bakar.config import BuildConfig
from bakar.fmt import neutralize
from bakar.observability import RunLogger
from bakar.output_mode import OutputMode
from bakar.psi import PSI_DIMS, apply_autocalibration, read_psi_avg10
from bakar.steps import kas_artifacts, kas_dryrun, kas_lock, kas_shell
from bakar.steps.build_ui import BuildUIState
from bakar.steps.kas_graph_capture import (
    GRAPH_ARTIFACTS,  # noqa: F401 - re-exported for external/test imports
    GRAPH_CAPTURE_IDLE_TIMEOUT_S,  # noqa: F401 - re-exported for external/test imports
    GRAPH_CAPTURE_TIMEOUT_S,  # noqa: F401 - re-exported for external/test imports
    GRAPH_MARKER_NAME,  # noqa: F401 - re-exported for external/test imports
    _capture_dependency_graph,
    graph_capture_command,  # noqa: F401 - re-exported for external/test imports
)
from bakar.steps.kas_lock import (
    _lock_refusal_message,
    clear_stale_bitbake_locks,
)
from bakar.steps.kas_overlay import (
    _inject_literal_ccache,  # noqa: F401 - re-exported for external/test imports
    _inject_literal_mold,  # noqa: F401 - re-exported for external/test imports
    _inject_literal_parallelism,  # noqa: F401 - re-exported for external/test imports
    _inject_literal_sccache,  # noqa: F401 - re-exported for external/test imports
    _resolve_parallelism,  # noqa: F401 - re-exported for external/test imports
)
from bakar.steps.kas_pty import (
    _build_fail_error,
    _build_fail_reason,
    _built_machine,
    _PlainFrameController,  # noqa: F401 - re-exported for external/test imports
    _print_cache_summary,
    _PtyCtx,
    _PtyOutcome,
    _run_pty_with_ui,
)
from bakar.steps.lock_marker import (
    LockHeldByPeerError,
    lock_owner_marker,
    peer_lock_reason,
)
from bakar.triage import write_error_report
from bakar.user_config import user_config_path

if TYPE_CHECKING:
    from collections.abc import Callable

    from bakar.config import BuildConfig
    from bakar.observability import RunLogger


@dataclass(slots=True)
class KasBuildContext:
    """Bundles the four per-call parameters shared by every kas step function."""

    cfg: BuildConfig
    log: RunLogger
    kas_yaml: Path
    overlay_source: Path
    keep_going: bool = False
    dry_run: bool = False
    # kas target override (kas build --target <TARGET>); None builds the YAML's
    # own target. Must land before any `-- <bitbake-args>` separator in the argv.
    target: str | None = None
    # Human-output mode for the live build display. RICH drives the Rich Live;
    # PLAIN swaps in a line-oriented, ANSI-free frame controller (set by build.py).
    output_mode: OutputMode = OutputMode.RICH
    # User-supplied overlays from colon syntax (machine.yml:extra.yml:...).
    # Materialized and appended after the bakar tuning overlay in the kas arg.
    extra_overlays: list[Path] = field(default_factory=list)
    # Step name run_build records its events under. A post-build kas run (the
    # CVE report target) shares the build's RunLogger and passes its own
    # post-build step so triage never reads its failure as the build's. Only
    # the main build ("kas_build") writes the run dir's error-report.json,
    # dependency graph, bitbake-events.json and samples: they describe the
    # build the run dir is for, and a post-build run would overwrite them.
    step: str = "kas_build"
    # Kas argument a build has already prepared. The kas_shell runners use it
    # as is instead of preparing one; run_build and run_shell_live always
    # prepare their own.
    kas_arg: str | None = None


def _record_build_paths(cfg: BuildConfig, log: RunLogger) -> None:
    """Record the build's TMPDIR and SSTATE_DIR so ``bakar status --detail`` can probe their disks.

    Never stops the build: any failure becomes one warn line.
    """
    try:
        log.build_paths(cfg.resolved_tmpdir, native_ledger.effective_sstate_dir(cfg.sstate_dir))
    except Exception as exc:  # noqa: BLE001 - a diagnostic event must never stop the build
        log.warn(f"could not record build paths: {neutralize(str(exc))}")


def _record_build_config(cfg: BuildConfig, log: RunLogger) -> None:
    """Record the build's family, machine, mode and work mount for ``bakar ps`` and ``bakar triage``.

    Never stops the build: any failure becomes one warn line.
    """
    try:
        family = cfg.bsp_family if cfg.bsp_family in ("nxp", "ti") else "generic"
        log.build_config(
            family,
            _built_machine(cfg),
            "host",
            None,
        )
    except Exception as exc:  # noqa: BLE001 - a diagnostic event must never stop the build
        log.warn(f"could not record build config: {neutralize(str(exc))}")


@dataclass(slots=True)
class _HostSamplers:
    """Host-side PSI and disk-usage samplers that run beside a build on one 5s cadence."""

    disk_dir: Path
    stop_event: threading.Event = field(default_factory=threading.Event)
    # Per-dim peaks of /proc/pressure, from which the recommended pressure_max_*
    # values are written after the build. Empty when PSI is not sampled.
    psi_peaks: dict[str, float] = field(default_factory=dict)
    # Raw time-series samples for post-hoc reporting (bakar insights --pressure),
    # persisted as a sibling file (RunLogger.psi_samples_path) - not folded into
    # the normalized bitbake-events.json artifact. Kept separate from psi_peaks,
    # which only tracks the per-dim max for auto-calibration.
    psi_samples: list[dict[str, Any]] = field(default_factory=list)
    # Disk-usage samples for the run's build directory, persisted as a sibling
    # file (RunLogger.disk_samples_path) - see bakar.insights_disk.
    disk_samples: list[dict[str, Any]] = field(default_factory=list)
    _threads: list[threading.Thread] = field(default_factory=list)

    def start(self, *, psi: bool) -> None:
        """Start the disk sampler, and the PSI sampler when ``psi`` is set and the host has PSI."""
        if psi and read_psi_avg10("cpu") is not None:
            self.psi_peaks = dict.fromkeys(PSI_DIMS, 0.0)
            self._start_thread(self._psi_loop)
        self._start_thread(self._disk_loop)

    def stop(self) -> None:
        """Signal the samplers and wait up to 5s for each."""
        self.stop_event.set()
        for thread in self._threads:
            thread.join(timeout=5)

    def _start_thread(self, loop: Callable[[], None]) -> None:
        thread = threading.Thread(target=loop, daemon=True)
        thread.start()
        self._threads.append(thread)

    def _psi_loop(self) -> None:  # pragma: no cover
        while not self.stop_event.wait(timeout=5):
            sample: dict[str, Any] = {"ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
            for dim in PSI_DIMS:
                value = read_psi_avg10(dim)
                sample[dim] = value
                if value is not None and value > self.psi_peaks[dim]:
                    self.psi_peaks[dim] = value
            self.psi_samples.append(sample)

    def _disk_loop(self) -> None:  # pragma: no cover
        while not self.stop_event.wait(timeout=5):
            try:
                used_bytes = shutil.disk_usage(self.disk_dir).used
            except OSError:
                continue
            self.disk_samples.append({"time": time.time(), "used_bytes": used_bytes})


def _clear_to_start(cfg: BuildConfig, log: RunLogger, step: str) -> bool:
    """Check the cache mount, then clear stale bitbake locks.

    Returns False when either refuses the build, after recording ``step`` as failed.
    """
    refusal = kas_shell.cache_mount_refusal(cfg)
    if refusal is not None:
        log.step_fail(step, reason=refusal)
        return False

    try:
        lock_outcome = clear_stale_bitbake_locks(cfg)
    except LockHeldByPeerError as exc:
        log.step_fail(step, reason=peer_lock_reason(exc), exit_code=1)
        return False
    for removed_path in lock_outcome.removed:
        log.warn(f"removed stale bitbake lock: {neutralize(removed_path)} (owning process was gone)")
    if lock_outcome.refusal is not None:
        log.step_fail(step, reason=_lock_refusal_message(lock_outcome.refusal))
        return False
    return True


def run_build(ctx: KasBuildContext, *, extra_overlays: list[Path] | None = None, show_layers: bool = False) -> int:
    """Run `kas build <kas_yaml>:<overlay>` with the measurement harness.

    The executable is `kas` on the host.

    Returns the build exit code. Does not raise - caller decides how to
    react to a nonzero status.

    ``overlay_source`` is the absolute path to the static
    overlay; this function copies it into ``<bsp_root>/.bakar/overlays/``
    so it is reachable from the build workspace.

    ``extra_overlays`` are additional kas YAML overlays to layer on top
    (colon-syntax: ``bakar build main.yml:extra.yml``). Each is materialized
    into ``.bakar/overlays/`` alongside the main tuning overlay.
    """
    cfg, log, kas_yaml, overlay_source = ctx.cfg, ctx.log, ctx.kas_yaml, ctx.overlay_source
    step = ctx.step
    main_build = step == "kas_build"

    if ctx.dry_run:
        for line in kas_dryrun.dry_run_preview_lines(
            cfg,
            kas_dryrun.KasBuildArgs(
                kas_yaml=kas_yaml,
                overlay_source=overlay_source,
                extra_overlays=extra_overlays,
                keep_going=ctx.keep_going,
                target=ctx.target,
            ),
        ):
            # Preview prose is for a human, so it goes to the diagnostic stream
            # with every other human-facing line (see ``commands/_app.py``);
            # ``bakar build --dry-run > payload`` leaves stdout empty.
            print(line, file=sys.stderr)
        log.step_skip(step, reason="dry-run")
        return 0

    if not _clear_to_start(cfg, log, step):
        return 1

    build_stop.check_unclean_stop(cfg.bsp_root, log.console, build_dir_name=cfg.build_dir_name)

    if cfg.sstate_mirrors_source == "seed":
        # Announced because of the size of the effect, not for completeness. A
        # native seed measured 65% of a cold build's wall-clock here, so a run
        # that quietly picked one up is not comparable with the run before it -
        # and this project lost a benchmark baseline to exactly that, when a
        # seed appeared mid-campaign and no run's output recorded which side of
        # it that run was on. An explicitly configured SSTATE_MIRRORS is not
        # announced: someone typed it, so nobody is surprised by it.
        log.info(f"sstate: consuming the native seed for this release ({cfg.sstate_mirrors})")

    log.step_start(
        step,
        yaml=str(kas_yaml),
        overlay=str(overlay_source),
        extra_overlays=[str(p) for p in (extra_overlays or [])],
    )
    _record_build_paths(cfg, log)
    _record_build_config(cfg, log)
    cfg.measurements_dir.mkdir(parents=True, exist_ok=True)
    kas_arg = kas_shell._kas_arg_for_step(log, step, cfg, kas_yaml, overlay_source, extra_overlays, log.warn)
    if cfg.is_meta_avocado:
        n_overlays = len([kas_yaml, overlay_source, *(extra_overlays or [])])
        log.info(
            f"kas dump: flattened {n_overlays} overlays -> "
            f"{kas_dryrun._friendly_overlay_path(Path(kas_arg), cfg.workspace)}"
        )

    samplers = _HostSamplers(disk_dir=cfg.bsp_root / "build")
    samplers.start(psi=cfg.psi_autocalibrate)

    cmd: list[str] = []
    exe = "kas"
    cmd += [exe, "build", kas_arg]
    if ctx.target:
        cmd += ["--target", ctx.target]
    if ctx.keep_going:
        cmd += ["--", "-k"]

    # Wrap in a transient systemd scope (default on) so the build survives
    # session teardown and runs under a cgroup memory ceiling; no-op when
    # disabled or systemd-run is unavailable. Must stay after the full kas
    # command is assembled and before the launch so proc.pid leads the scoped
    # build's process group.
    cmd = build_scope.wrap_build_command(
        cmd, cfg, log, unit_suffix="build", in_use=lambda: kas_lock.local_build_holder(cfg)
    )

    log.info(f"exec: {escape(' '.join(cmd))}")
    # Baselines are scoped per (workspace, machine): a different
    # project's builds must not train the stuck-task thresholds this one reads.
    timings_path = task_timings.timings_path_for(cfg.bsp_root, _built_machine(cfg))
    # ``ui`` is created before the try so the finally block can always read
    # its warn/error counts even if _run_pty_with_ui raises before returning.
    ui = BuildUIState(
        start_monotonic=log.start_monotonic,
        timings_path=timings_path,
        show_baseline_drift=cfg.show_baseline_drift,
    )
    terminated = False
    rc: int | None = None
    stall_tasks: list[str] | None = None
    outcome: _PtyOutcome | None = None
    native_summary: kas_artifacts.NativeRunSummary | None = None
    try:
        try:
            with lock_owner_marker(cfg, log):
                outcome = _run_pty_with_ui(
                    _PtyCtx(
                        cmd=cmd,
                        cfg=cfg,
                        log=log,
                        ui=ui,
                        stop_event=samplers.stop_event,
                        show_layers=show_layers,
                        output_mode=ctx.output_mode,
                        scope_unit=build_scope.unit_from_command(cmd),
                    )
                )
        except LockHeldByPeerError as exc:
            rc = 1
            log.step_fail(
                step,
                reason=peer_lock_reason(exc),
            )
            terminated = True
            return rc
        except kas_shell._HOST_PREREQUISITE_ERRORS as exc:
            # Record the real cause as the step's error text before the exception
            # propagates, and mark the step terminated so the finally block does
            # not add a ``wrapper-crash`` record that would hide it.
            log.step_fail(step, reason=kas_shell._HOST_PREREQUISITE_REASON, exit_code=1, error=str(exc))
            terminated = True
            raise
        rc, stall_tasks = outcome.rc, outcome.stall_tasks
        if rc == 0:
            deploy = cfg.resolved_tmpdir / "deploy" / "images" / _built_machine(cfg)
            log.step_ok(step, deploy_dir=str(deploy), exit_code=rc)
            _autocalibrate_psi(cfg, samplers.psi_peaks, log)
        else:
            build_error = _build_fail_error(rc, stall_tasks, ui.first_error)
            log.step_fail(
                step,
                reason=_build_fail_reason(rc, stall_tasks),
                exit_code=rc,
                kas_log=str(log.kas_log_path),
                **({"error": build_error} if build_error else {}),
            )
            if main_build:
                write_error_report(log.run_dir, cfg, rc, machine=_built_machine(cfg))
        # step_ok/step_fail above is the true terminal event for kas_build.
        # Mark terminated before the persistence tail so an exception escaping
        # copy_oe_eventlog_to_run_dir/persist_* cannot make the finally block
        # emit a duplicate terminal step event.
        terminated = True
        # Capture the dependency graph for a build that succeeded, before the
        # persistence tail. Only on rc == 0: a failed build's graph describes
        # what was attempted rather than what ran, and the tree it would be read
        # against may be inconsistent.
        #
        # The capture waits for the build's own cooker to go idle first. It has
        # to: at this point that cooker still holds the lock WITH activity, and
        # clear_stale_bitbake_locks refuses on exactly that - which is what the
        # first real build hit, every time. Never raises, never changes rc.
        #
        # The capture runs from the kas argument this build ran from. Preparing it
        # again would wait on the workspace lock, up to its limit while another
        # build clones, and overwrite the generated YAML. The overlays go along
        # because ``ctx`` does not carry the build's tuning overlays (they arrive
        # as this function's argument).
        #
        # A post-build run skips this and the persistence below: the run dir's
        # graph, bitbake-events.json and samples describe the main build, and
        # a failing CVE run's events would otherwise mark the run as failed.
        if rc == 0 and main_build:
            _capture_dependency_graph(replace(ctx, extra_overlays=list(extra_overlays or []), kas_arg=kas_arg), log)
        # Normalize the raw bitbake event log into bitbake-events.json for both
        # outcomes. Best-effort: a no-op when bitbake wrote no event log.
        # Belt-and-braces alongside the RunLogger-side never-raises fix (task
        # 1.1): a failure here must not crash the CLI after a completed build.
        if main_build:
            # No exit code at all is a failure too.
            native_summary = kas_artifacts.persist_run_artifacts(
                cfg, log, timings_path=timings_path, exit_status=-1 if rc is None else rc
            )
    finally:
        warn = ui.warn_count
        err = ui.error_count
        w_label = "warning" if warn == 1 else "warnings"
        e_label = "error" if err == 1 else "errors"
        log.console.print(f"{neutralize(warn)} {w_label}, {neutralize(err)} {e_label}")
        log.console.print(f"[dim]hint: bakar log --run {neutralize(log.run_dir.name)} to follow the full build log[/]")
        # Build-end cache-usage summary, printed at the post-block site (after
        # the live frame closed and its heartbeat joined) so it cannot interleave
        # with a frame. Emits nothing when no cache backend was active.
        if outcome is not None:
            _print_cache_summary(log, outcome.cache_backend, outcome.cache_doc, ctx.output_mode)
        if not terminated:
            # Wrapper crashed before the normal step_ok/step_fail path.  Emit
            # a terminal event anyway so events.jsonl never dead-ends at
            # step_start and `bakar triage` has something to find.
            if rc == 0:
                deploy = cfg.resolved_tmpdir / "deploy" / "images" / _built_machine(cfg)
                log.step_ok(step, deploy_dir=str(deploy), exit_code=rc)
            else:
                _report_opaque_failure(log, ui)
                crash_error = _build_fail_error(rc, stall_tasks, ui.first_error)
                log.step_fail(
                    step,
                    reason=_build_fail_reason(rc, stall_tasks),
                    exit_code=rc if rc is not None else -1,
                    kas_log=str(log.kas_log_path),
                    **({"error": crash_error} if crash_error else {}),
                )
                if main_build:
                    write_error_report(log.run_dir, cfg, rc if rc is not None else -1, machine=_built_machine(cfg))
        samplers.stop()
        if main_build:
            log.persist_psi_samples(samplers.psi_samples)
            log.persist_disk_samples(samplers.disk_samples)
        # Last statement of the finally so the build output ends with it.
        if native_summary is not None and native_summary.executed >= 1:
            log.console.print(
                f"native/cross: {native_summary.executed} tasks executed, {native_summary.restored} restored "
                f"from sstate - bakar insights --natives {log.run_id} explains why"
            )
    return rc if rc is not None else -1


# How many trailing kas.log lines to surface for an otherwise-silent failure.
_OPAQUE_FAILURE_TAIL_LINES = 15


def _report_opaque_failure(log: RunLogger, ui: BuildUIState) -> None:
    """Print the tail of ``kas.log`` when a failure produced no on-screen diagnosis.

    A launch-time failure - a transient-scope collision, a missing
    ``kas``, a kas config error - kills the child before
    bitbake emits a single event, so the live UI closes on ``0 warnings, 0
    errors`` and the step_fail carries only ``exit_code=1``. The real message
    lands in ``kas.log``, which a user has no reason to open. Surface its tail
    so the cause is on screen instead.

    No-op when the UI already reported a genuine bitbake failure (a task failure
    or any counted error), so a normal recipe failure is not followed by a
    redundant log dump. Best-effort: a missing or unreadable log stays silent.
    """
    if ui.had_task_failures or ui.error_count:
        return
    try:
        content = log.kas_log_path.read_text(errors="replace")
    except OSError:
        return
    tail = [line for line in content.splitlines() if line.strip()][-_OPAQUE_FAILURE_TAIL_LINES:]
    if not tail:
        return
    log.console.print(f"no bitbake output; last lines of {log.kas_log_path}:")
    for line in tail:
        # markup=False/highlight=False: log text may contain '[' that Rich would
        # otherwise parse as markup and raise MarkupError on.
        log.console.print(f"  {line}", markup=False, highlight=False)


def run_shell_live(ctx: KasBuildContext, command: str) -> int:
    """Run ``kas shell -c <command>`` with the live knotty UI.

    Sister to :func:`run_shell_capture`, but instead of capturing output to
    a file it pumps the child's PTY through :func:`_run_pty_with_ui` so the
    user sees knotty's live progress bar. Used for non-interactive
    ``bakar bitbake`` invocations (anything that is not ``devshell`` or
    ``listtasks``). Runs ``kas`` on the host; returns the child's exit code.
    """
    cfg, log, kas_yaml, overlay_source = ctx.cfg, ctx.log, ctx.kas_yaml, ctx.overlay_source
    log.step_start("kas_shell_live", command=command)

    refusal = kas_shell.cache_mount_refusal(cfg)
    if refusal is not None:
        log.step_fail("kas_shell_live", reason=refusal)
        return 1

    try:
        lock_outcome = clear_stale_bitbake_locks(cfg)
    except LockHeldByPeerError as exc:
        log.step_fail("kas_shell_live", reason=peer_lock_reason(exc), exit_code=1)
        return 1
    for removed_path in lock_outcome.removed:
        log.warn(f"removed stale bitbake lock: {neutralize(removed_path)} (owning process was gone)")
    if lock_outcome.refusal is not None:
        log.step_fail("kas_shell_live", reason=_lock_refusal_message(lock_outcome.refusal))
        return 1

    _record_build_paths(cfg, log)
    _record_build_config(cfg, log)
    kas_arg = kas_shell._kas_arg_for_step(
        log, "kas_shell_live", cfg, kas_yaml, overlay_source, ctx.extra_overlays, log.warn
    )
    exe = "kas"
    cmd = [exe, "shell", kas_arg, "-c", command]
    # A live `bakar bitbake` is a real build; scope it like run_build (no-op when
    # disabled or systemd-run is unavailable).
    cmd = build_scope.wrap_build_command(
        cmd, cfg, log, unit_suffix="bitbake", in_use=lambda: kas_lock.local_build_holder(cfg)
    )

    ui = BuildUIState(
        start_monotonic=log.start_monotonic,
        timings_path=task_timings.timings_path_for(cfg.bsp_root, _built_machine(cfg)),
        show_baseline_drift=cfg.show_baseline_drift,
    )
    stop_event = threading.Event()

    # Mirror run_build's terminal-event guarantee: if _run_pty_with_ui raises
    # before returning (e.g. kas missing -> FileNotFoundError), the
    # finally still sets stop_event (stopping the heartbeat thread), prints the
    # tally, and emits a step_fail so events.jsonl never dead-ends at step_start
    # and bakar triage has a terminal event to find.
    rc: int | None = None
    completed = False
    terminated = False
    outcome: _PtyOutcome | None = None
    try:
        try:
            with lock_owner_marker(cfg, log):
                outcome = _run_pty_with_ui(
                    _PtyCtx(
                        cmd=cmd,
                        cfg=cfg,
                        log=log,
                        ui=ui,
                        stop_event=stop_event,
                        output_mode=ctx.output_mode,
                        scope_unit=build_scope.unit_from_command(cmd),
                    )
                )
        except LockHeldByPeerError as exc:
            rc = 1
            log.step_fail(
                "kas_shell_live",
                reason=peer_lock_reason(exc),
            )
            terminated = True
            return rc
        except kas_shell._HOST_PREREQUISITE_ERRORS as exc:
            log.step_fail("kas_shell_live", reason=kas_shell._HOST_PREREQUISITE_REASON, exit_code=1, error=str(exc))
            terminated = True
            raise
        rc = outcome.rc
        completed = True
    finally:
        stop_event.set()
        warn = ui.warn_count
        err = ui.error_count
        w_label = "warning" if warn == 1 else "warnings"
        e_label = "error" if err == 1 else "errors"
        log.console.print(f"{neutralize(warn)} {w_label}, {neutralize(err)} {e_label}")
        # Build-end cache summary at the post-block site (see run_build).
        if outcome is not None:
            _print_cache_summary(log, outcome.cache_backend, outcome.cache_doc, ctx.output_mode)
        actual_rc = rc if rc is not None else -1
        if not terminated:
            if completed and actual_rc == 0:
                log.step_ok("kas_shell_live", exit_code=actual_rc)
            else:
                _report_opaque_failure(log, ui)
                fail_error = _build_fail_error(
                    rc if completed else None,
                    outcome.stall_tasks if outcome is not None else None,
                    ui.first_error,
                )
                log.step_fail(
                    "kas_shell_live",
                    reason=f"exit_code={actual_rc}" if completed else "wrapper-crash",
                    exit_code=actual_rc,
                    kas_log=str(log.kas_log_path),
                    **({"error": fail_error} if fail_error else {}),
                )
    return actual_rc


def _autocalibrate_psi(
    cfg: BuildConfig,
    peaks: dict[str, float],
    log: RunLogger,
    config_path: Path | None = None,
) -> dict[str, int]:
    """Write PSI-calibrated pressure_max_* after a successful build and report it.

    No-op (returns {}) when auto-calibration is disabled or no peaks were
    sampled. Returns the dict of values written so callers/tests can assert.
    A config that cannot be read or written is a warning, never a failed build.
    """
    if not cfg.psi_autocalibrate or not peaks:
        return {}
    current: dict[str, float | None] = {
        "cpu": cfg.pressure_max_cpu,
        "io": cfg.pressure_max_io,
        "memory": cfg.pressure_max_memory,
    }
    try:
        changes = apply_autocalibration(current, peaks, config_path)
    except (OSError, ValueError) as exc:
        path = config_path or user_config_path()
        log.warn(f"PSI auto-calibrate: could not update {neutralize(str(path))}: {neutralize(str(exc))}")
        return {}
    if changes:
        summary = ", ".join(f"pressure_max_{dim}={changes[dim]}" for dim in PSI_DIMS if dim in changes)
        log.info(f"PSI auto-calibrated: {summary} (written to ~/.config/bakar/config.toml)")
    else:
        log.info("PSI auto-calibrate: thresholds already optimal, no change")
    return changes
