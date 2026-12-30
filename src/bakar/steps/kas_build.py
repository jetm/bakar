"""Run the kas build and the other kas commands bakar starts.

:mod:`bakar.steps.kas_yaml` resolves the kas YAML and its overlays, and
:mod:`bakar.steps.kas_dryrun` renders the dry-run output; this step launches
kas on the result.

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
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rich.markup import escape

from bakar import (
    build_scope,
    build_stop,
    cache_mounts,
    hashserv,
    native_ledger,
    task_timings,
)
from bakar.config import BuildConfig
from bakar.fmt import neutralize
from bakar.kas_errors import KasConfigError
from bakar.observability import RunLogger
from bakar.output_mode import OutputMode
from bakar.psi import PSI_DIMS, apply_autocalibration, read_psi_avg10
from bakar.release_workspace import (
    ReleaseRoutingError,
)
from bakar.steps import kas_artifacts, kas_dryrun, kas_env, kas_lock, repo_reuse
from bakar.steps import kas_yaml as step_yaml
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

if TYPE_CHECKING:
    from collections.abc import Generator
    from typing import IO

    from bakar.config import BuildConfig
    from bakar.observability import RunLogger


def cache_mount_refusal(cfg: BuildConfig) -> str | None:
    """Return a refusal message when bitbake must not be launched, else ``None``.

    Called at the head of every launch function (:func:`run_build`,
    :func:`run_shell_live`, :func:`run_shell_capture`), before
    ``clear_stale_bitbake_locks`` and before environment assembly. Checks
    cache-mount readiness first (cache-mount-readiness spec, launch-gate
    requirement): a blocking directory - unresponsive, errored, or a
    fallback to local disk where fstab declares NFS - means bitbake would
    otherwise parse against a cache that is wedged or silently not shared.
    Every effective cache target blocks on the same problem, regardless of
    criticality (see :attr:`~bakar.cache_mounts.CacheMountStatus.blocking`) - the
    spec's "any effective cache directory" wording carries no carve-out for a
    non-critical (ccache) target. Only when no cache mount is blocking does
    it fall through to :func:`bakar.hashserv.daemon_state_refusal`
    (daemon-state-filesystem-guard spec, hard-stop requirement), which
    refuses a hashserv/prserv state directory sitting on a network
    filesystem.
    """
    detail = cache_mounts.cache_mount_blocking_detail(cache_mounts.assess_cache_mounts(cfg.effective_cache_targets))
    if detail is not None:
        return f"{detail}; {cache_mounts.CACHE_MOUNT_REMEDIATION_HINT}"
    return hashserv.daemon_state_refusal(cfg)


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


@dataclass(frozen=True, kw_only=True, slots=True)
class ShellCapture:
    """Where a captured kas shell command writes its output and how its process is run."""

    stdout_path: Path
    stderr_path: Path | None = None
    step: str = "kas_shell_capture"
    python_executable: Path | None = None
    env_overrides: dict[str, str] | None = None
    timeout: float | None = None
    isolate_process_group: bool = False
    #: False when the caller owns the step's events: the capture then logs none of
    #: its own step_start, step_ok or step_fail (a refusal becomes a warning), so
    #: a caller that logs one step for the whole check does not leave a second,
    #: differently named failed step beside it.
    emit_events: bool = True


@dataclass(frozen=True, kw_only=True, slots=True)
class KasSubcommand:
    """One kas subcommand invocation plus where its output goes and how long it may run."""

    subcommand: str
    extra_args: list[str]
    step: str = "kas_subcommand"
    capture_to: Path | None = None
    timeout: float | None = None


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

    refusal = cache_mount_refusal(cfg)
    if refusal is not None:
        log.step_fail(step, reason=refusal)
        return 1

    try:
        lock_outcome = clear_stale_bitbake_locks(cfg)
    except LockHeldByPeerError as exc:
        log.step_fail(step, reason=peer_lock_reason(exc), exit_code=1)
        return 1
    for removed_path in lock_outcome.removed:
        log.warn(f"removed stale bitbake lock: {neutralize(removed_path)} (owning process was gone)")
    if lock_outcome.refusal is not None:
        log.step_fail(step, reason=_lock_refusal_message(lock_outcome.refusal))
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
    kas_arg = _kas_arg_for_step(log, step, cfg, kas_yaml, overlay_source, extra_overlays, log.warn)
    if cfg.is_meta_avocado:
        n_overlays = len([kas_yaml, overlay_source, *(extra_overlays or [])])
        log.info(
            f"kas dump: flattened {n_overlays} overlays -> "
            f"{kas_dryrun._friendly_overlay_path(Path(kas_arg), cfg.workspace)}"
        )

    stop_event = threading.Event()

    # PSI auto-calibration: sample host /proc/pressure peaks during the build so
    # the recommended pressure_max_* can be written afterwards.
    psi_peaks: dict[str, float] = {}
    # Raw time-series samples for post-hoc reporting (bakar insights --pressure),
    # persisted as a sibling file (RunLogger.psi_samples_path) - not folded into
    # the normalized bitbake-events.json artifact. Kept separate from psi_peaks,
    # which only tracks the per-dim max for auto-calibration.
    psi_samples: list[dict[str, Any]] = []
    psi_sampler: threading.Thread | None = None
    if cfg.psi_autocalibrate and read_psi_avg10("cpu") is not None:
        psi_peaks = dict.fromkeys(PSI_DIMS, 0.0)

        def psi_loop() -> None:  # pragma: no cover
            while not stop_event.wait(timeout=5):
                sample: dict[str, Any] = {"ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
                for dim in PSI_DIMS:
                    value = read_psi_avg10(dim)
                    sample[dim] = value
                    if value is not None and value > psi_peaks[dim]:
                        psi_peaks[dim] = value
                psi_samples.append(sample)

        psi_sampler = threading.Thread(target=psi_loop, daemon=True)  # pragma: no cover
        psi_sampler.start()

    # Host-side disk-usage samples for the run's build directory, persisted as
    # a sibling file (RunLogger.disk_samples_path) - see bakar.insights_disk.
    # Sampled on the same 5s cadence as psi_loop above so the two host-side
    # samplers share one cadence rather than inventing an independent one.
    disk_samples: list[dict[str, Any]] = []
    disk_sample_dir = cfg.bsp_root / "build"

    def disk_loop() -> None:  # pragma: no cover
        while not stop_event.wait(timeout=5):
            try:
                used_bytes = shutil.disk_usage(disk_sample_dir).used
            except OSError:
                continue
            disk_samples.append({"time": time.time(), "used_bytes": used_bytes})

    disk_sampler = threading.Thread(target=disk_loop, daemon=True)  # pragma: no cover
    disk_sampler.start()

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
                        stop_event=stop_event,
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
        except _HOST_PREREQUISITE_ERRORS as exc:
            # Record the real cause as the step's error text before the exception
            # propagates, and mark the step terminated so the finally block does
            # not add a ``wrapper-crash`` record that would hide it.
            log.step_fail(step, reason=_HOST_PREREQUISITE_REASON, exit_code=1, error=str(exc))
            terminated = True
            raise
        rc, stall_tasks = outcome.rc, outcome.stall_tasks
        if rc == 0:
            deploy = cfg.resolved_tmpdir / "deploy" / "images" / _built_machine(cfg)
            log.step_ok(step, deploy_dir=str(deploy), exit_code=rc)
            _autocalibrate_psi(cfg, psi_peaks, log)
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
        # The capture re-dumps the kas config, and that dump overwrites the
        # generated YAML the build just ran from. It flattens ``ctx.extra_overlays``,
        # which does not carry the build's tuning overlays (they arrive as this
        # function's argument), so without them the file is left with the base
        # overlay only - no mold, hashequiv, uninative or arch probes.
        #
        # A post-build run skips this and the persistence below: the run dir's
        # graph, bitbake-events.json and samples describe the main build, and
        # a failing CVE run's events would otherwise mark the run as failed.
        if rc == 0 and main_build:
            _capture_dependency_graph(replace(ctx, extra_overlays=list(extra_overlays or [])), log)
        # Normalize the raw bitbake event log into bitbake-events.json for both
        # outcomes. Best-effort: a no-op when bitbake wrote no event log.
        # Belt-and-braces alongside the RunLogger-side never-raises fix (task
        # 1.1): a failure here must not crash the CLI after a completed build.
        if main_build:
            native_summary = kas_artifacts.persist_run_artifacts(cfg, log, timings_path=timings_path)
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
        stop_event.set()
        if psi_sampler is not None:
            psi_sampler.join(timeout=5)
        disk_sampler.join(timeout=5)
        if main_build:
            log.persist_psi_samples(psi_samples)
            log.persist_disk_samples(disk_samples)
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

    refusal = cache_mount_refusal(cfg)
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
    kas_arg = _kas_arg_for_step(log, "kas_shell_live", cfg, kas_yaml, overlay_source, ctx.extra_overlays, log.warn)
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
        except _HOST_PREREQUISITE_ERRORS as exc:
            log.step_fail("kas_shell_live", reason=_HOST_PREREQUISITE_REASON, exit_code=1, error=str(exc))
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
    """
    if not cfg.psi_autocalibrate or not peaks:
        return {}
    current: dict[str, float | None] = {
        "cpu": cfg.pressure_max_cpu,
        "io": cfg.pressure_max_io,
        "memory": cfg.pressure_max_memory,
    }
    changes = apply_autocalibration(current, peaks, config_path)
    if changes:
        summary = ", ".join(f"pressure_max_{dim}={changes[dim]}" for dim in PSI_DIMS if dim in changes)
        log.info(f"PSI auto-calibrated: {summary} (written to ~/.config/bakar/config.toml)")
    else:
        log.info("PSI auto-calibrate: thresholds already optimal, no change")
    return changes


# Host prerequisite failures raised while the build environment is prepared.
# The same four are caught at the CLI for the printed error line; the steps
# record them so the run record names the cause instead of ``wrapper-crash``.
_HOST_PREREQUISITE_ERRORS = (
    kas_env.BuildtoolsMissingError,
    kas_env.BitbakeBinMissingError,
    hashserv.NetworkStateDirError,
    ReleaseRoutingError,
)
_HOST_PREREQUISITE_REASON = "host-prerequisite"


@contextmanager
def _preparing_step(log: RunLogger, step: str | None) -> Generator[None]:
    """Fail ``step`` when preparing its kas run raises, then re-raise.

    ``step`` is None when the caller records the failure itself.
    """
    try:
        yield
    except KasConfigError as exc:
        if step is not None:
            log.step_fail(step, reason="kas-config", exit_code=1, error=exc.summary)
        raise
    except _HOST_PREREQUISITE_ERRORS as exc:
        if step is not None:
            log.step_fail(step, reason=_HOST_PREREQUISITE_REASON, exit_code=1, error=str(exc))
        raise


def _kas_arg_for_step(log: RunLogger, step: str | None, *args: Any) -> str:
    """``step_yaml._build_kas_arg(*args)``, failing ``step`` when it cannot prepare the configuration."""
    with _preparing_step(log, step):
        return step_yaml._build_kas_arg(*args)


def _finish_step(log: RunLogger, step: str, rc: int) -> None:
    """Log a step's terminal event, deriving pass/fail from its exit code.

    Sister helper for :func:`run_shell` and :func:`run_shell_capture`, which
    both wrap a subprocess whose only signal is a return code. Centralizes the
    ``reason`` string shape and ensures the structured ``exit_code`` field is
    always attached to ``step_fail`` events, not just embedded in the reason
    string.
    """
    if rc != 0:
        log.step_fail(step, reason=f"exit_code={rc}", exit_code=rc)
    else:
        log.step_ok(step, exit_code=rc)


def run_shell(
    ctx: KasBuildContext,
    args: list[str],
    command: str | None = None,
    *,
    take_lock_marker: bool = False,
) -> int:
    """Drop into a ``kas shell`` on the host, passing through extra args.

    When ``command`` is provided, kas runs it non-interactively
    via ``-c <command>`` instead of opening an interactive shell. The
    overlay is layered in via the same colon-joined arg as ``run_build``.

    The host must have the bitbake build prereqs installed (zstd, git, ...)
    and a bitbake-supported Python on PATH.

    ``take_lock_marker`` is an explicit opt-in from the caller: it runs the
    stale-lock gate before the launch and holds the lock-owner marker around
    the child. It is deliberately not derived from ``command``, because
    ``bakar bitbake --task devshell`` passes a command and an interactive
    session must not hold a marker for its unbounded lifetime.
    """
    cfg, log, kas_yaml, overlay_source = ctx.cfg, ctx.log, ctx.kas_yaml, ctx.overlay_source
    log.step_start("kas_shell", command=command)
    try:
        if take_lock_marker:
            cache_refusal = cache_mount_refusal(cfg)
            if cache_refusal is not None:
                log.step_fail("kas_shell", reason=cache_refusal, exit_code=1)
                return 1
            lock_outcome = clear_stale_bitbake_locks(cfg)
            for removed_path in lock_outcome.removed:
                log.warn(f"removed stale bitbake lock: {neutralize(removed_path)} (owning process was gone)")
            if lock_outcome.refusal is not None:
                log.step_fail("kas_shell", reason=_lock_refusal_message(lock_outcome.refusal), exit_code=1)
                return 1
        kas_arg = _kas_arg_for_step(log, "kas_shell", cfg, kas_yaml, overlay_source, ctx.extra_overlays)
        exe = "kas"
        cmd = [exe, "shell", kas_arg]
        if command is not None:
            cmd.extend(["-c", command])
        cmd.extend(args)
        with _preparing_step(log, "kas_shell"):
            env = kas_env._build_env(cfg, eventlog_path=str(log.eventlog_path))
        marker = lock_owner_marker(cfg, log) if take_lock_marker else nullcontext()
        with marker:
            proc = subprocess.Popen(cmd, cwd=cfg.bsp_root, env=env)
            # A reuse build holds the workspace's whole-run lock; keep it for the child's own life.
            repo_reuse.keep_in_use_until_exit(cfg.workspace, proc)
            rc = proc.wait()
    except LockHeldByPeerError as exc:
        log.step_fail("kas_shell", reason=peer_lock_reason(exc), exit_code=1)
        return 1
    except OSError as exc:
        log.step_fail("kas_shell", reason=f"unexpected {type(exc).__name__}: {neutralize(exc)}", exit_code=1)
        raise
    _finish_step(log, "kas_shell", rc)
    return rc


#: Grace window for reaping a capture the escalation ladder has just killed.
#: The ladder already spent its own SIGTERM->SIGKILL wait before returning, so
#: anything still unreaped here is stuck in uninterruptible state and waiting
#: longer would only re-block the teardown the timeout exists to unblock.
_CAPTURE_REAP_TIMEOUT_S = 5.0


def run_shell_capture(ctx: KasBuildContext, command: str, capture: ShellCapture) -> int:
    """Run ``kas shell -c <command>`` with output captured to file.

    Sister to :func:`run_shell`. Same env+cwd plumbing via
    :func:`_build_env`; the only difference is that stdout and stderr
    are merged and redirected to ``stdout_path`` instead of inheriting
    the parent terminal. Returns the kas exit code.

    Pass ``stderr_path`` to split the two streams instead: stdout stays
    clean in ``stdout_path`` and kas's own diagnostics (INFO progress
    chatter, error text) land in ``stderr_path``. Callers that treat the
    whole capture as a payload - ``bakar getvar`` reading
    ``bitbake-getvar --value`` - need the split; callers that scan the
    merged log for failure signatures (triage, stress-parse) must not
    pass it.

    Used by :mod:`bakar.steps.stress_parse` to capture each
    ``bitbake -p`` iteration's output to its own log file for offline
    fork-race signature scanning.

    ``python_executable`` is forwarded to :func:`_build_env` so the
    kas shell's PATH and BB_PYTHON3 point at a caller-chosen interpreter
    (obmalloc-patch validation).

    ``timeout`` bounds the wait in seconds and raises
    :exc:`subprocess.TimeoutExpired` when it fires; a Ctrl-C during the wait
    raises :exc:`KeyboardInterrupt` instead. Both escalate the child the same
    way before re-raising, via :func:`bakar.build_stop.escalate_process_tree`.
    It defaults to None - unbounded - because a deadline
    chosen for one caller is wrong for the other seven, several of which wrap
    a full build or a stress-parse loop. Raising rather than returning a
    sentinel keeps a timeout distinguishable from a command that merely
    exited non-zero.

    ``isolate_process_group`` puts the child in its own session, which is a
    precondition for the host-mode escalation above rather than a
    convenience: without it the child shares bakar's process group and the
    ladder refuses to signal it. It defaults to False so the callers that
    never time out keep the signal-propagation behaviour they have today - a
    Ctrl-C at the terminal reaches a shared-group child and would not reach
    an isolated one.
    """
    cfg, log, kas_yaml, overlay_source = ctx.cfg, ctx.log, ctx.kas_yaml, ctx.overlay_source
    stdout_path, stderr_path, step = capture.stdout_path, capture.stderr_path, capture.step
    timeout, isolate_process_group = capture.timeout, capture.isolate_process_group
    emit = capture.emit_events

    def step_fail(reason: str, **fields: Any) -> None:
        if emit:
            log.step_fail(step, reason=reason, **fields)
        else:
            log.warn(f"{step}: {reason}")

    def refused(reason: str) -> int:
        step_fail(reason, exit_code=1)
        # A caller that owns the step's events logs the one failed step itself, so it needs the cause, not a bare 1.
        if not emit:
            raise RuntimeError(reason)
        return 1

    if emit:
        log.step_start(step, command=command, stdout_path=str(stdout_path))

    refusal = cache_mount_refusal(cfg)
    if refusal is not None:
        return refused(refusal)

    try:
        lock_outcome = clear_stale_bitbake_locks(cfg)
    except LockHeldByPeerError as exc:
        return refused(peer_lock_reason(exc))
    for removed_path in lock_outcome.removed:
        log.warn(f"removed stale bitbake lock: {neutralize(removed_path)} (owning process was gone)")
    if lock_outcome.refusal is not None:
        return refused(_lock_refusal_message(lock_outcome.refusal))

    owned_step = step if emit else None
    kas_arg = _kas_arg_for_step(log, owned_step, cfg, kas_yaml, overlay_source, ctx.extra_overlays)
    exe = "kas"
    cmd = [exe, "shell", kas_arg, "-c", command]
    try:
        stdout_path.parent.mkdir(parents=True, exist_ok=True)
        if stderr_path is not None:
            stderr_path.parent.mkdir(parents=True, exist_ok=True)
        with ExitStack() as stack:
            stack.enter_context(lock_owner_marker(cfg, log))
            fh = stack.enter_context(stdout_path.open("wb"))
            stderr_target: int | IO[bytes] = subprocess.STDOUT
            if stderr_path is not None:
                stderr_target = stack.enter_context(stderr_path.open("wb"))
            with _preparing_step(log, owned_step):
                env = kas_env._build_env(
                    cfg,
                    python_executable=capture.python_executable,
                    eventlog_path=str(log.eventlog_path),
                )
            # Applied here rather than inside _build_env so an override reaches
            # only the caller that asked for it. SHELL is the motivating case:
            # kas hands a -c payload to $SHELL, so a bash-only payload needs it
            # pinned - but `bakar shell` spawns $SHELL as the user's interactive
            # shell, and pinning it there would silently replace their shell.
            if capture.env_overrides:
                env.update(capture.env_overrides)
            proc = subprocess.Popen(
                cmd,
                cwd=cfg.bsp_root,
                env=env,
                stdout=fh,
                stderr=stderr_target,
                start_new_session=isolate_process_group,
            )
            repo_reuse.keep_in_use_until_exit(cfg.workspace, proc)
            try:
                rc = proc.wait(timeout=timeout)
            except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
                interrupted = isinstance(exc, KeyboardInterrupt)
                if not isolate_process_group:
                    # Not isolated: this child shares bakar's own process group,
                    # so escalate_process_tree's pgid check would refuse it
                    # outright for a caller that never asked for any of this -
                    # the seven callers that never pass timeout= still raise
                    # KeyboardInterrupt here on an ordinary Ctrl-C.
                    # Propagate exactly as it did before this timeout/escalation
                    # path existed: no warn, no step_fail, no escalation attempt.
                    raise
                reason = "interrupted" if interrupted else f"no exit after {timeout:.0f}s"
                log.warn(f"{step}: {reason}; escalating the capture's process tree")
                build_stop.escalate_process_tree(proc.pid, log.run_dir)
                # Reap so the killed child does not linger as a zombie holding
                # the redirected file descriptors open.
                with suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=_CAPTURE_REAP_TIMEOUT_S)
                step_fail(reason, exit_code=proc.returncode)
                raise
    except LockHeldByPeerError as exc:
        return refused(peer_lock_reason(exc))
    except OSError as exc:
        step_fail(f"unexpected {type(exc).__name__}: {neutralize(exc)}", exit_code=1)
        raise
    if emit:
        _finish_step(log, step, rc)
    return rc


def _run_kas_child(cmd: list[str], cfg: BuildConfig, timeout: float | None, **popen_kwargs: Any) -> int:
    """``subprocess.run(cmd).returncode``, with a reuse build's whole-run lock kept for the child's life.

    ``subprocess.run`` never exposes the child's pid, so while this process
    holds the workspace's in-use lock the child is spawned and waited on by hand,
    with the same kill-on-timeout and kill-on-interrupt ``subprocess.run`` does.
    """
    if not repo_reuse.holds_in_use(cfg.workspace):
        return subprocess.run(  # pragma: no cover
            cmd, cwd=cfg.bsp_root, check=False, timeout=timeout, **popen_kwargs
        ).returncode
    with subprocess.Popen(cmd, cwd=cfg.bsp_root, **popen_kwargs) as proc:
        repo_reuse.keep_in_use_until_exit(cfg.workspace, proc)
        try:
            return proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise
        except BaseException:
            proc.kill()
            raise


def run_kas_subcommand(ctx: KasBuildContext, invocation: KasSubcommand) -> int:
    """Run a kas subcommand (e.g. ``dump``, ``lock``) with overlay assembly.

    Sister to :func:`run_shell`/:func:`run_shell_capture`. Runs ``kas`` and
    layers the overlay in via
    the same colon-joined arg as :func:`run_build`. Used by ``bakar dump``
    (subcommand ``dump``) and the BYO path of ``bakar lock`` (subcommand
    ``lock``).

    ``step`` names the event-log step this call reports under - defaulting to
    the generic ``kas_subcommand`` these two commands log unchanged. The
    post-build graph capture's kas-dump target resolution passes its own
    distinct name (``graph_capture_kas_dump``) so its failures never share an
    event-log step name with a genuine ``bakar dump``/``bakar lock`` failure -
    see :mod:`bakar.triage`'s ``_POST_BUILD_STEPS``, which used to exclude the
    shared name unconditionally and could have suppressed a real failure from
    either command had one ever run against the build's own persistent
    ``RunLogger`` instead of the ephemeral one both currently use.

    When ``capture_to`` is a path, the subprocess stdout is redirected to that
    file so large ``kas dump`` output streams to disk instead of buffering in
    memory; when None, stdout inherits the parent terminal. Returns the kas
    exit code.

    ``timeout`` bounds the wait in seconds; it defaults to None (unbounded) so
    the two existing callers - ``bakar dump`` and the BYO path of ``bakar
    lock`` - keep today's behaviour. A timeout returns 124 (the shell
    convention for a timed-out command) rather than raising: this command
    never holds the bitbake lock, so unlike :func:`run_shell_capture` a hang
    here costs only a wasted wait, not a stranded lock, and the existing
    non-zero-rc handling below already gives every caller a path to treat
    "could not run this" as a plain failure. ``subprocess.run``'s own
    ``timeout`` kills the direct child.
    """
    cfg, log, kas_yaml, overlay_source = ctx.cfg, ctx.log, ctx.kas_yaml, ctx.overlay_source
    subcommand, extra_args, step = invocation.subcommand, invocation.extra_args, invocation.step
    capture_to, timeout = invocation.capture_to, invocation.timeout
    log.step_start(step, subcommand=subcommand)
    kas_arg = _kas_arg_for_step(log, step, cfg, kas_yaml, overlay_source, ctx.extra_overlays)
    exe = "kas"
    cmd = [exe, subcommand, kas_arg, *extra_args]
    try:
        with _preparing_step(log, step):
            env = kas_env._build_env(cfg, ensure_hashserv=False, eventlog_path=str(log.eventlog_path))
        if capture_to is not None:
            capture_to.parent.mkdir(parents=True, exist_ok=True)
            with capture_to.open("wb") as fh:
                rc = _run_kas_child(cmd, cfg, timeout, stdout=fh, env=env)
        else:
            rc = _run_kas_child(cmd, cfg, timeout, env=env)
    except FileNotFoundError:
        log.step_fail(step, reason=f"{exe} not found")
        raise
    except subprocess.TimeoutExpired:
        # subprocess.run's own timeout already killed and reaped the direct child.
        log.step_fail(step, reason=f"{subcommand} timed out after {timeout:.0f}s")
        return 124
    if rc != 0:
        log.step_fail(step, reason=f"{subcommand} exited {rc}")
    else:
        log.step_ok(step, exit_code=rc)
    return rc
