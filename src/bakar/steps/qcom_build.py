"""Run the QLI ``bitbake`` build in a bash subshell.

Unlike the kas families, a QLI build is not a kas build: it sources the QLI
``setup-environment`` to enter BUILDDIR (``build-<distro>``), then runs
``bitbake`` directly. ``bitbake`` must run in the SAME shell that sourced
buildtools + ``setup-environment`` (the exported env does not survive across
processes), so the whole pipeline is one ``bash -c`` invocation.

NOTE: this path has no kas live-UI / stall-watchdog (those are kas-specific);
v1 streams ``bitbake`` output line-by-line to the operator and the run log.
"""

from __future__ import annotations

import contextlib
import shlex
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any

from bakar import build_scope, build_stop, launch_record, proc_tree
from bakar.fmt import neutralize
from bakar.steps import kas_lock
from bakar.steps.kas_lock import (
    _lock_refusal_message,
    clear_stale_bitbake_locks,
)
from bakar.steps.lock_marker import (
    LockHeldByPeerError,
    lock_owner_marker,
    peer_lock_reason,
)
from bakar.steps.qcom_common import qcom_buildtools_prefix, qcom_env

if TYPE_CHECKING:
    from pathlib import Path

    from bakar.config import BuildConfig
    from bakar.observability import RunLogger


_FORWARDED_INTERRUPTS = 2
_REAP_SECONDS = 10.0
_SURVIVOR_SECONDS = 2.0


def _end_abandoned_build(proc: subprocess.Popen[Any], run_dir: Path) -> bool:
    """Kill everything the build started, the detached bitbake server included, and reap ``proc``.

    SIGINT is ignored meanwhile: one more Ctrl-C would cancel the kill and leave
    the build running. Returns False when something survived the kill.
    """
    with build_stop.sigint_ignored():
        # stderr may be what broke the stream, and the kill must still run.
        with contextlib.suppress(OSError):
            print("ending the build; this takes a few seconds", file=sys.stderr)
        # Before the kill: once the leader is dead, a server can no longer be told
        # from a later session's, and `bakar stop` needs the identity of a survivor.
        launch_record.record_servers(run_dir, scan=True)
        build_stop.escalate_process_tree(proc.pid, run_dir)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=_REAP_SECONDS)
        # A killed server takes a moment to go away, so one look right after SIGKILL lies.
        deadline = time.monotonic() + _SURVIVOR_SECONDS
        while proc_tree._host_build_alive(proc.pid, run_dir):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)
        return True


def _stream_build(argv: list[str], *, cwd: Path, env: dict[str, str], log_path: Path) -> int:
    """Run ``argv`` streaming stdout to the operator and ``log_path``.

    Non-PTY ``Popen`` mirroring ``dispatch_follow._stream_remote_build``:
    stdout is read line-by-line, echoed live, and mirrored into the run log.
    ``errors="replace"`` matches kas_build's decode convention so a non-UTF-8
    byte in Yocto output cannot crash the stream. Returns the bitbake exit code.

    The child leads its own process group, recorded in the run dir while it
    runs so ``bakar stop`` can target it. The terminal's Ctrl-C therefore no
    longer reaches it: the first two are forwarded and the stream is read on,
    because bitbake finishes its running tasks after the first and drops them
    after the second. A third one gives up: it ends the build and propagates.
    No exit from here leaves the build running without its record.
    """
    run_dir = log_path.parent
    interrupts = 0
    finished = False
    proc: subprocess.Popen[Any] = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    assert proc.stdout is not None  # PIPE is set above
    try:
        launch_record.write_launch_record(run_dir, pgid=proc.pid, mode="host", leader="bitbake")
        with log_path.open("w", encoding="utf-8") as fh:
            echoing = True
            while True:
                try:
                    for line in proc.stdout:
                        # The echoed stream is diagnostics, so it goes to stderr like every
                        # other human-facing line (see ``commands/_app.py``). The kas
                        # families never write build output to stdout, and a family that
                        # did would make `bakar build > payload` mean two different things
                        # depending on which BSP the workspace holds.
                        # Best effort: a `tee` that the same Ctrl-C killed must not end
                        # a build that is draining. kas.log still gets every line.
                        if echoing:
                            try:
                                print(line, end="", file=sys.stderr)
                            except OSError:
                                echoing = False
                        fh.write(line)
                        launch_record.record_servers(run_dir)
                    rc = proc.wait()
                except KeyboardInterrupt:
                    interrupts += 1
                    if interrupts > _FORWARDED_INTERRUPTS:
                        raise
                    try:
                        build_stop.stop_running_proc(proc)
                    except ProcessLookupError:
                        pass  # the build ended before the signal
                else:
                    finished = True
                    return rc
    finally:
        # A build that survived the kill keeps its record, for `bakar stop`. So does
        # one that `bakar stop` ended only in part: the client is gone, the cooker is not.
        gone = not build_stop.survives_stop(proc.pid, run_dir) if finished else _end_abandoned_build(proc, run_dir)
        if gone:
            launch_record.remove_pid(run_dir)


def run(
    cfg: BuildConfig,
    log: RunLogger,
    *,
    target: str,
    keep_going: bool = False,
    dry_run: bool = False,
) -> int:
    """Source ``setup-environment`` and run ``bitbake <target>`` under it.

    Returns the bitbake exit code (non-zero is returned, not raised, so the
    caller's ``_finish_build`` renders the triage hint like the kas path).
    """
    log.step_start("qcom_build", target=target, machine=cfg.machine, distro=cfg.distro)
    if dry_run:
        # Mirror the kas dry-run contract: never invoke the builder.
        log.step_ok("qcom_build", dry_run=True, target=target)
        return 0

    qcom = cfg.workspace / cfg.workspace_subdir
    # ``-w`` and not BB_DEFAULT_EVENTLOG: a variable holding a per-run path enters
    # bitbake's configuration hash, and every build would re-parse all recipes.
    event_log = shlex.quote(str(log.run_dir / "bitbake_eventlog.json"))
    bitbake = f"bitbake -w {event_log} " + ("-k " if keep_going else "") + target
    command = f"{qcom_buildtools_prefix(log, step='qcom_build')}. ./setup-environment && {bitbake}"
    # Emit the artifacts bakar monitor/log/triage read: bitbake writes its
    # base64-pickled event log where _build_progress reads it, and the stream
    # lands in kas.log (bakar's conventional build-log name that
    # _recent_kas_errors, `bakar log`, and `bakar triage` all read). qcom is a
    # host build, so bitbake writes the host path directly.
    env = qcom_env(cfg)
    # Self-scope the build in a transient systemd user scope like the kas path
    # (build_scope.wrap_build_command), so qcom builds get the cgroup
    # memory/CPU/IO ceilings and survive session teardown. No-op when scoping is
    # disabled (``[build] scope = false``) or systemd-run is unavailable.
    argv = build_scope.wrap_build_command(
        ["bash", "-c", command], cfg, log, unit_suffix="build", in_use=lambda: kas_lock.local_build_holder(cfg)
    )
    env = build_scope.scope_env(env, cfg)
    # The doctor's lock check runs before the repository sync, so a crash in
    # between leaves a lock nobody attributed. Gate here, after the dry-run
    # return, and mark ownership around the multi-hour stream.
    try:
        lock_outcome = clear_stale_bitbake_locks(cfg)
        for removed_path in lock_outcome.removed:
            log.warn(f"removed stale bitbake lock: {neutralize(removed_path)} (owning process was gone)")
        if lock_outcome.refusal is not None:
            log.step_fail("qcom_build", reason=_lock_refusal_message(lock_outcome.refusal), target=target)
            return 1
        # Before the stream writes this run's own launch record.
        build_stop.check_unclean_stop(cfg.bsp_root, log.console, build_dir_name=cfg.build_dir_name)
        with lock_owner_marker(cfg, log):
            rc = _stream_build(argv, cwd=qcom, env=env, log_path=log.run_dir / "kas.log")
    except LockHeldByPeerError as exc:
        log.step_fail("qcom_build", reason=peer_lock_reason(exc), exit_code=1, target=target)
        return 1
    except OSError as exc:
        log.step_fail(
            "qcom_build", reason=f"unexpected {type(exc).__name__}: {neutralize(exc)}", exit_code=1, target=target
        )
        raise
    if rc != 0:
        log.step_fail("qcom_build", reason=f"bitbake exited {rc}", target=target)
    else:
        log.step_ok("qcom_build", target=target)
    return rc
