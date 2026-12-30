"""Stops a running build and reports one that was interrupted.

``bakar stop`` signals the build's process group with SIGINT, waits for it to
drain, and escalates through SIGTERM to SIGKILL when asked to. The record that
says which group to signal lives in :mod:`bakar.launch_record`; whether this
node may touch the build's lock state is decided in :mod:`bakar.lock_gate`.

Both are read through their module, never by from-import, so a test that
patches one of their names is seen here too.
"""

from __future__ import annotations

import contextlib
import os
import shlex
import signal
import socket
import threading
import time

# Runtime, not TYPE_CHECKING-guarded: these names annotate fields of
# ``_WaitCtx``, and a guarded import leaves ``get_type_hints`` on that
# dataclass raising ``NameError``. That is why the noqas sit here rather than
# the imports moving back.
from collections.abc import Callable, Generator  # noqa: TC003
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path  # noqa: TC003
from typing import TYPE_CHECKING

from rich.console import Console  # noqa: TC002
from rich.markup import escape
from rich.panel import Panel

from bakar import eventlog_normalize, launch_record, lock_gate, proc_tree, run_records
from bakar.eventlog import RunningTask  # noqa: TC001
from bakar.fmt import neutralize
from bakar.run_records import iter_run_events, write_stop_request

if TYPE_CHECKING:
    import subprocess

    from bakar.config import BuildConfig

_STOP_TERM_SECONDS = 5
_EVENTS_FILENAME = "events.jsonl"
# Empty file in a run dir: its unclean stop was already reported at a build start.
_UNCLEAN_REPORTED_FILENAME = "unclean-stop-reported"
# How long ``survives_stop`` gives a bitbake server to finish after its client ended.
_SURVIVOR_GRACE_SECONDS = 2.0
_SURVIVOR_POLL_SECONDS = 0.1

# Liveness tri-state read by ``_graceful_wait`` and the host liveness probe.
_ALIVE = "alive"
_DEAD = "dead"
_ERROR = "error"

# Wait-loop tuning. The graceful wait is UNBOUNDED (no grace cap); these only
# govern the live-progress view and the runtime-death guard, never how long we
# are willing to wait for a build to drain.
_STOP_POLL_SECONDS = 1.0  # liveness/render cadence
_STOP_STALE_SECONDS = 10.0  # running-set unchanged this long -> spinner fallback
_STOP_HINT_SECONDS = 30.0  # cadence of the "press Ctrl-C to force" hint
_RUNTIME_ERROR_CAP = 5  # consecutive liveness-query errors before giving up


def _wait_sigint_handler(_signum: int, _frame: object) -> None:  # pragma: no cover - real signal path
    """Convert a SIGINT delivered during the wait into a ``KeyboardInterrupt``.

    Scoped to the wait loop only (installed/restored by :func:`_graceful_wait`)
    so a Ctrl-C escalates the stop instead of tearing the process down.
    """
    raise KeyboardInterrupt


def _render_running(out: Console, tasks: list[RunningTask], elapsed: float) -> None:
    """Render the live per-task progress view (bitbake is still draining)."""
    out.print(f"Waiting for {len(tasks)} running task(s) to finish (elapsed {elapsed:.0f}s)")
    now = time.time()
    for t in tasks:
        if t.started_epoch is None:
            per = ""
        else:
            per = f" {max(0.0, now - t.started_epoch):.0f}s"
        out.print(f"  {t.recipe}:{t.task}{per}")


def _render_spinner(out: Console, elapsed: float, target_desc: str, *, show_hint: bool) -> None:
    """Render the spinner fallback used when the event log is frozen/unavailable."""
    line = f"Waiting for build to finish (elapsed {elapsed:.0f}s)"
    if show_hint:
        line += f" - still waiting; press Ctrl-C to force {escape(f'[{target_desc}]')}"
    out.print(line)


@dataclass(frozen=True, kw_only=True)
class _WaitCtx:
    """The fourteen :func:`_graceful_wait` parameters, packed into one argument.

    Field names match the former keyword-only parameter names one-for-one, so a
    call site reads the same after the repack.
    """

    liveness: Callable[[], str]
    escalate: Callable[[], object]
    target_desc: str
    run_dir: Path | None = None
    console_out: Console | None = None
    error_cap: int = _RUNTIME_ERROR_CAP
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    tasks_reader: Callable[[Path], list[RunningTask]] | None = None
    poll_interval: float = _STOP_POLL_SECONDS
    stale_after: float = _STOP_STALE_SECONDS
    hint_interval: float = _STOP_HINT_SECONDS
    install_signal: bool = True
    grace_seconds: float = 0


def _incremental_reader() -> Callable[[Path], list[RunningTask]]:
    """Return a per-wait running-task reader that decodes only appended log bytes.

    One ``IncrementalEventLog`` is held per wait (rebuilt if the run dir changes),
    replacing a full ``normalize`` of the event log on every poll. Its task list
    is selected the same way ``eventlog_normalize.running_tasks`` selects it.
    """
    log: eventlog_normalize.IncrementalEventLog | None = None
    log_dir: Path | None = None

    def read(run_dir: Path) -> list[RunningTask]:
        nonlocal log, log_dir
        if log is None or log_dir != run_dir:
            log = eventlog_normalize.IncrementalEventLog(run_dir / "bitbake_eventlog.json")
            log_dir = run_dir
        try:
            log.poll()
            return log.running_tasks()
        except Exception:  # noqa: BLE001 - a poll mid-shutdown must degrade to no tasks, as running_tasks does
            return []

    return read


def _graceful_wait(*, ctx: _WaitCtx) -> str:
    """Wait until ``ctx.liveness()`` says the target is gone, or the grace elapses.

    The exit gate is liveness, never ``tasks == 0``: bitbake may still finalize
    (sstate writes, cooker shutdown) after the last task drains, so only a
    ``_DEAD`` liveness result ends the wait on its own. Returns one of:

    - ``"drained"``      - ``liveness()`` returned ``_DEAD``;
    - ``"escalated"``    - a Ctrl-C, or ``grace_seconds`` elapsing, fired the
      SIGTERM->SIGKILL ``escalate()`` ladder;
    - ``"lost_runtime"`` - ``error_cap`` consecutive ``_ERROR`` liveness queries
      (liveness could not be determined); the caller should exit 1.

    A single ``_ERROR`` keeps waiting (re-query before concluding). Progress is
    read from ``tasks_reader(run_dir)``; when the running set is empty or has not
    changed for ``stale_after`` seconds (a frozen event log), the view degrades to
    a spinner + elapsed with a periodic Ctrl-C hint so stale, non-decrementing
    rows are never left on screen.

    ``grace_seconds`` defaults to 0, which preserves the original unbounded
    wait (a Ctrl-C is the only way to escalate). A caller with no interactive
    terminal - a script, or an agent driving ``bakar stop`` through a
    backgrounded shell - has no way to deliver that Ctrl-C, so a positive
    ``grace_seconds`` gives it a bounded alternative: once elapsed reaches the
    value, the wait escalates on its own exactly as a Ctrl-C would.

    ``clock``/``sleep``/``liveness``/``tasks_reader`` are injectable seams so the
    branching logic is unit-testable without real sleeps or signals; set
    ``install_signal=False`` on the context to skip the SIGINT handler in tests.
    """
    out = ctx.console_out if ctx.console_out is not None else lock_gate.console
    start = ctx.clock()
    error_streak = 0
    last_signature: frozenset[tuple[str, str]] | None = None
    last_change = start
    last_hint = start
    read_tasks = ctx.tasks_reader if ctx.tasks_reader is not None else _incremental_reader()

    prev_handler = None
    if ctx.install_signal:
        prev_handler = signal.signal(signal.SIGINT, _wait_sigint_handler)  # pragma: no cover
    try:
        while True:
            status = ctx.liveness()
            if status == _DEAD:
                return "drained"
            if status == _ERROR:
                error_streak += 1
                if error_streak >= ctx.error_cap:
                    return "lost_runtime"
            else:
                error_streak = 0

            now = ctx.clock()
            elapsed = now - start
            if ctx.grace_seconds > 0 and elapsed >= ctx.grace_seconds:
                ctx.escalate()
                return "escalated"
            tasks = read_tasks(ctx.run_dir) if ctx.run_dir is not None else []
            signature = frozenset((t.recipe, t.task) for t in tasks)
            if signature != last_signature:
                last_signature = signature
                last_change = now
            stale = (now - last_change) >= ctx.stale_after

            if tasks and not stale:
                _render_running(out, tasks, elapsed)
            else:
                show_hint = (now - last_hint) >= ctx.hint_interval
                if show_hint:
                    last_hint = now
                _render_spinner(out, elapsed, ctx.target_desc, show_hint=show_hint)

            ctx.sleep(ctx.poll_interval)
    except KeyboardInterrupt:
        ctx.escalate()
        return "escalated"
    finally:
        if prev_handler is not None:
            signal.signal(signal.SIGINT, prev_handler)  # pragma: no cover


def stop_running_proc(proc: subprocess.Popen) -> None:
    """Stop the live build ``proc`` in-process.

    Shared by the in-process Ctrl-C handler and the stall watchdog: one
    ``os.killpg(proc.pid, signal.SIGINT)``, the PGID path that is correct when
    bitbake is a real descendant of the build's session leader.
    """
    os.killpg(proc.pid, signal.SIGINT)


@dataclass(frozen=True)
class _KilledProc:
    """One process the scoped reaper signalled, recorded for the audit log."""

    pid: int
    signal: str  # "SIGTERM" or "SIGKILL"
    cmdline: str


def _short_cmd(cmdline: str, limit: int = 60) -> str:
    """Trim ``cmdline``, its NUL separators shown as spaces, to ``limit`` chars for a one-line audit note."""
    trimmed = cmdline.replace("\0", " ").strip()
    return trimmed if len(trimmed) <= limit else trimmed[: limit - 3] + "..."


class IgnoredSigint:
    """The SIGINT handler of one :func:`sigint_ignored` block: ``seen`` says a Ctrl-C came."""

    seen = False

    def __call__(self, _signum: int, _frame: object) -> None:
        self.seen = True


@contextlib.contextmanager
def sigint_ignored() -> Generator[IgnoredSigint]:
    """Ignore SIGINT for the duration of the block, in the main thread only.

    Yields the record of an ignored SIGINT, for a caller that must still end
    afterwards. A nested block hands its record on to the enclosing one.

    ``signal.signal`` raises ``ValueError`` in any other thread, so the block
    runs unprotected there.
    """
    record = IgnoredSigint()
    previous = None
    if threading.current_thread() is threading.main_thread():
        previous = signal.signal(signal.SIGINT, record)
    try:
        yield record
    finally:
        # None also stands for a handler that was not installed from Python.
        if previous is not None:
            signal.signal(signal.SIGINT, previous)
            if record.seen and isinstance(previous, IgnoredSigint):
                previous.seen = True


@sigint_ignored()
def _escalate_host(pgid: int | None, run_dir: Path | None = None) -> list[_KilledProc]:
    """SIGTERM->SIGKILL the whole scoped process set for this build.

    A further Ctrl-C does not cancel it: SIGINT is ignored until it returns, and
    it ends within its own grace period.

    Three targeting layers, unioned so a wedged, detached cooker cannot survive:

    1. the wrapper's process group ``pgid`` (``killpg``);
    2. bitbake-server's own PID from ``bitbake.lock`` - a different session, so
       ``killpg`` structurally cannot reach it (see ``_read_bitbake_server_pid``).
       Verified against its live cmdline first (see
       ``_bitbake_server_pid_verified``) so a stale, recycled PID is never
       signalled;
    3. the argv-scoped set - the cooker matched by this build's
       lock/sock/cookerdaemon.log paths in ``/proc`` plus its descendants
       (bitbake-worker, task subprocesses, orphans reparented to init). Layer 3
       reaches a cooker whose ``bitbake.lock`` first line is unreadable and its
       reparented workers, which neither the PGID nor the lock-PID path finds.

    Each layer gets SIGTERM, one ``_STOP_TERM_SECONDS`` grace window, then
    SIGKILL only for whatever is still alive. Every signalled PID is printed
    (SIGTERM/SIGKILL + cmdline) and returned as the layer-3 audit list. The
    grace window itself is skipped when the SIGTERM rung delivered nothing -
    there is nothing to wait out, and the caller (a build already reporting
    its own completion, or an interrupt handler) should not pay a real
    ``_STOP_TERM_SECONDS`` for a no-op. Layer 2 is re-verified against
    :func:`proc_tree._bitbake_server_pid_verified` again before the SIGKILL, not only
    before the SIGTERM: the two rungs are ``_STOP_TERM_SECONDS`` apart, which
    is the same recycled-PID window this function exists to close, only wider
    - the PID it SIGTERM'd can exit and be reused by the kernel during the
    wait, and the SIGKILL must not trust a verification that old.
    """
    topdir = run_dir.parent.parent if run_dir is not None else None
    bb_pid = proc_tree._read_bitbake_server_pid(run_dir) if run_dir is not None else None
    if bb_pid is not None and topdir is not None and not proc_tree._bitbake_server_pid_verified(bb_pid, topdir):
        lock_gate._say(f"  bitbake.lock pid {bb_pid} no longer matches this build (stale/recycled) - not signalling")
        bb_pid = None
    scoped = proc_tree._collect_build_pids(run_dir.parent.parent, pgid) if run_dir is not None else None
    scoped_pids = sorted(scoped.all_pids) if scoped is not None else []
    killed: list[_KilledProc] = []

    # --- SIGTERM rung ---
    signalled_anything = False
    if pgid is not None and pgid > 0 and proc_tree._killpg(pgid, signal.SIGTERM):
        lock_gate._say(f"  SIGTERM process group {pgid}")
        signalled_anything = True
    if bb_pid is not None and proc_tree._kill_pid(bb_pid, signal.SIGTERM):
        lock_gate._say(f"  SIGTERM bitbake-server pid {bb_pid}")
        signalled_anything = True
    for pid in scoped_pids:
        cmdline = proc_tree._proc_cmdline(pid)
        if proc_tree._kill_pid(pid, signal.SIGTERM):
            killed.append(_KilledProc(pid, "SIGTERM", cmdline))
            lock_gate._say(f"  SIGTERM pid {pid} ({_short_cmd(cmdline)})")
            signalled_anything = True

    if not signalled_anything:
        return killed

    time.sleep(_STOP_TERM_SECONDS)

    # --- SIGKILL rung (survivors only) ---
    if pgid is not None and pgid > 0 and proc_tree._pgid_alive(pgid) and proc_tree._killpg(pgid, signal.SIGKILL):
        lock_gate._say(f"  SIGKILL process group {pgid}")
    if (
        bb_pid is not None
        and proc_tree.pid_alive(bb_pid)
        and topdir is not None
        and proc_tree._bitbake_server_pid_verified(bb_pid, topdir)
        and proc_tree._kill_pid(bb_pid, signal.SIGKILL)
    ):
        lock_gate._say(f"  SIGKILL bitbake-server pid {bb_pid}")
    for pid in scoped_pids:
        if proc_tree.pid_alive(pid):
            cmdline = proc_tree._proc_cmdline(pid)
            if proc_tree._kill_pid(pid, signal.SIGKILL):
                killed.append(_KilledProc(pid, "SIGKILL", cmdline))
                lock_gate._say(f"  SIGKILL pid {pid} ({_short_cmd(cmdline)})")
    return killed


def escalate_process_tree(leader_pid: int, run_dir: Path | None = None) -> list[_KilledProc]:
    """Public entry onto the SIGTERM->SIGKILL ladder for a self-led subprocess.

    ``leader_pid`` is a child's PID, not a process-group id, and the group is
    derived here rather than trusted from the caller. A child spawned WITHOUT
    ``start_new_session=True`` sits in bakar's own process group, so handing its
    pid to :func:`_escalate_host` as a pgid would signal bakar itself along with
    everything else sharing that group. The equality check below is what makes
    that unrepresentable: it refuses unless the child leads a group containing
    only itself and its descendants.

    Exists so callers outside this module (the post-build graph capture in
    :mod:`bakar.steps.kas_build`) can reach the ladder without reaching for a
    private name. Escalating rather than merely abandoning the child matters
    because the timed-out process is a ``bitbake -g`` whose cooker holds
    ``bitbake.lock``: killing the parent alone would strand that cooker and
    refuse the next build on this directory.

    Falls back to ``pgid=None`` - never an early ``return []`` - when the
    leader is already gone or fails the self-led check: ``_escalate_host``'s
    ``bitbake.lock``-PID and argv-scoped cooker layers key off ``run_dir``,
    not off this leader's pgid, so a leader that already exited (or that this
    function correctly refuses to signal) says nothing about whether the
    cooker it spawned is still alive and still holding the lock. Returning
    early here would skip those two run_dir-scoped layers entirely on exactly
    the timing where the wrapper died first and the detached cooker outlived
    it - the case this function exists to catch.

    Returns the layer-3 audit list from :func:`_escalate_host`.
    """
    try:
        pgid: int | None = os.getpgid(leader_pid)
    except OSError:
        pgid = None
    else:
        if pgid != leader_pid:
            lock_gate._say(
                f"  refusing to signal pid {leader_pid}: its process group is {pgid}, "
                "which is not its own - signalling it would reach bakar too"
            )
            pgid = None
    return _escalate_host(pgid, run_dir)


def stop_build(
    bsp_root: Path, cfg: BuildConfig | None = None, *, force: bool = False, grace_seconds: float = 0
) -> bool:
    """Stop the most recent build, targeting it by execution mode.

    ``cfg`` gates PID trust, not just file mutation: on a shared NFS TOPDIR,
    ``bitbake.lock`` is also a kill-target selector with no identity check, so
    a peer-owned marker must refuse the ENTIRE stop before any signal is sent
    - reading a peer's PID number and signalling whatever local process holds
    it would be strictly worse than the file-deletion race this gate exists to
    prevent elsewhere. The gate is consulted FIRST, before the run-dir scan
    even starts: on ``"peer-held"``, ``"unattributable"``, or
    ``"shared-inaction"`` this refuses immediately and returns ``False``
    without touching anything (no run dir is scanned, no PID is read, no
    signal is sent, and the launch record is left in place). ``"peer-held"``
    and ``"unattributable"`` mean a live-looking lock exists and ownership
    cannot be confirmed; ``"shared-inaction"`` means the lock reads absent but
    the same node-local liveness probes used by the scan below cannot
    distinguish a genuinely idle workspace from a peer's live build hidden by
    NFS negative-lookup caching, so it must refuse just as hard rather than
    falling through to a scan that has no way to tell the two cases apart.
    Only a ``None`` verdict (this node owns the marker, or the filesystem is
    confirmed local) skips the gate entirely.
    ``cfg=None`` (no ``BuildConfig`` available) skips the gate entirely and
    preserves prior node-local-only behavior.

    Scans run dirs under ``bsp_root/<build_dir_name>/runs`` for the one to stop
    (see :func:`_select_run`). Taking only the lexically-latest
    run missed a live build whenever a later clean-recipe or second build left
    a newer but finished run dir. Returns ``True`` when a build was targeted
    (host PGID signalled), ``False`` when none is
    targetable (no run dir, every run is finished/unresolvable, or the
    ownership gate refused).

    Host mode sends SIGINT then waits (via ``_graceful_wait``) until the PGID
    is gone, escalating through SIGTERM -> SIGKILL on Ctrl-C, ``force``, or
    ``grace_seconds`` elapsing (0, the default, waits unbounded - only a
    Ctrl-C or ``force`` escalates). A scan that reaches a run keeps its launch
    record (``build.pid`` + ``build.meta.json``) while a process of the build
    lives, so the stop can be repeated, and removes it otherwise (see
    ``stop_run``); a refused stop (see above) returns before the scan and leaves
    the record untouched.
    """
    if cfg is not None:
        refusal = lock_gate.lock_mutation_guard(cfg)
        if refusal is not None:
            lock_gate._say_stop_refusal(refusal)
            return False

    build_dir_name = cfg.build_dir_name if cfg is not None else "build"
    runs_dir = bsp_root / build_dir_name / "runs"
    try:
        run_dirs = sorted(runs_dir.iterdir())
    except OSError:
        lock_gate._say("no running build found")
        return False
    if not run_dirs:
        lock_gate._say("no running build found")
        return False
    return stop_run(_select_run(run_dirs), cfg, force=force, grace_seconds=grace_seconds)


def _select_run(run_dirs: list[Path]) -> Path:
    """Pick the run to stop from ``run_dirs``, which are sorted oldest first and not empty.

    Not just the latest: a clean-recipe or a second build creates a newer run
    dir. In this order, the newest run whose leader lives, the newest whose
    recorded processes live, and the newest host run while any cooker or server
    runs in the build directory, so that :func:`stop_run` can decide about it.
    Falls back to the latest run, for the not-found message and the cleanup of
    a stale record.
    """
    hosts = [d for d in reversed(run_dirs) if launch_record.read_launch_record(d).mode == "host"]
    for candidate in hosts:
        live, _pgid, cmdline_ok = launch_record.is_build_running(candidate)
        if live and cmdline_ok:
            return candidate
    for candidate in hosts:
        if launch_record.live_procs(candidate):
            return candidate
    if hosts and _live_servers(hosts[0]):
        return hosts[0]
    return run_dirs[-1]


def stop_run(run_dir: Path, cfg: BuildConfig | None = None, *, force: bool = False, grace_seconds: float = 0) -> bool:
    """Stop one already-selected run directory's build.

    Holds the SIGINT/escalate/verify sequence ``stop_build`` used to run
    inline once it had picked a run dir - extracted so a caller with its own
    run-dir selection (workspace-wide discovery, ``--run <id>``) can target a
    specific run without duplicating this ladder per candidate.

    ``cfg`` gates PID trust exactly as it does in ``stop_build``, and the
    NFS lock-ownership gate is checked here independently: ``stop_build``
    already checks it before it scans for a run to select, and that check
    stays in place unchanged. This is a second, independent layer for any
    caller that reaches ``stop_run`` directly with a pre-selected
    ``run_dir`` - skipping it would let a caller that bypasses the
    root-level scan (workspace-wide discovery targeting a run under a
    peer-held root) signal a build it does not own. Both copies are
    deliberate; this one is not dead code even when every existing caller
    still goes through ``stop_build`` first. ``cfg=None`` skips the gate
    entirely, matching ``stop_build``'s own no-``BuildConfig``-available
    degraded mode - ``stop_build`` passes its own possibly-``None`` ``cfg``
    straight through once it has picked a run dir, so this stays optional
    rather than mandatory.
    """
    if cfg is not None:
        refusal = lock_gate.lock_mutation_guard(cfg)
        if refusal is not None:
            lock_gate._say_stop_refusal(refusal)
            return False

    record = launch_record.read_launch_record(run_dir)
    if record.mode == "host":
        req = _StopRequest(run_dir=run_dir, cfg=cfg, record=record, force=force, grace_seconds=grace_seconds)
        # Until the first look below succeeds, an interrupt must still find the group.
        pgid = record.pgid
        try:
            live, pgid, cmdline_ok = launch_record.is_build_running(run_dir)
            if not (live and cmdline_ok and pgid is not None):
                # A number that is not this build's any more must not reach a
                # signal, a wait or a final check.
                pgid = _own_group(record, pgid)
                return _stop_leaderless(req, pgid)
            # While the leader lives, the servers are provably this build's. Record
            # them before the first signal, which can end the leader.
            launch_record.record_servers(run_dir, scan=True)
            # Mark the run as user-stopped. Only while the front-end that records
            # the outcome is still alive: with the wrapper gone the run already
            # recorded how it ended, and a lingering cooker being cleaned up
            # must not relabel that failure as a stop. The result is ignored; a
            # failed write leaves the run reading as an ordinary failure.
            write_stop_request(run_dir, force=force)
            return _drive_stop(req, _host_target(pgid, req), pgid)
        finally:
            # An incomplete or interrupted stop keeps the record, so it can be repeated.
            if not proc_tree._host_build_alive(pgid, run_dir):
                _drop_record(run_dir)

    # Any other recorded mode (a legacy pidfile, or a sidecar naming the removed
    # container mode) has no stop path: nothing here knows how to target it, and
    # bakar no longer queries a container runtime to learn whether it still runs.
    # Only a run with no record at all is a finished host run.
    if not (run_dir / launch_record._META_FILENAME).exists() and not (run_dir / launch_record._PID_FILENAME).exists():
        return _stop_unrecorded_run(run_dir, cfg)
    lock_gate._say(
        "cannot target build: unknown launch mode (an older bakar, maybe a container build); stop it manually"
    )
    if not proc_tree._host_build_alive(record.pgid, run_dir):
        _drop_record(run_dir)
    return False


def _drop_record(run_dir: Path) -> None:
    """Remove the launch record, and say so when the files have to stay."""
    failure = launch_record.remove_pid(run_dir)
    if failure is not None:
        lock_gate._say(f"could not remove the launch record: {failure}")


@dataclass(frozen=True, kw_only=True)
class _StopRequest:
    """One :func:`stop_run` call on a host run: its arguments and the record it read."""

    run_dir: Path
    cfg: BuildConfig | None
    record: launch_record.LaunchRecord
    force: bool
    grace_seconds: float


@dataclass(frozen=True, kw_only=True)
class _StopTarget:
    """How to ask one build to end, see whether it lives, and force it."""

    desc: str
    interrupt: Callable[[], None]
    alive: Callable[[], bool]
    escalate: Callable[[], object]


def _stop_leaderless(req: _StopRequest, pgid: int | None) -> bool:
    """Stop what is left of a build whose group leader is gone.

    A wedged detached cooker, which ``killpg`` cannot see, may still hold the
    build. With nothing running this is an idempotent clean-tree stop. The
    leader no longer proves whose cooker it is, so the recorded identity must:
    a cooker that the record does not hold can be a later session's and is
    named, not signalled. Only a record without identities, which an older
    bakar wrote, still goes by command line and start time.
    """
    run_dir = req.run_dir
    found = _live_servers(run_dir)
    if req.record.boot_id is None:
        if not found:
            return _nothing_to_stop(req, pgid)
        request = run_records.read_stop_request(run_dir)
        if request is not None and not predates_stop(run_dir, request):
            lock_gate._say(
                f"the bitbake processes of this build directory (pids {sorted(found)}) started after this run "
                "was stopped; they belong to another session and are not signalled"
            )
            return False
        target = _host_target(None, req)
    else:
        survivors = _survivor_tree(run_dir)
        others = sorted(found - survivors.keys())
        if others:
            lock_gate._say(
                f"bitbake processes (pids {others}) run in this build directory, but the launch record does not "
                "name them; they can belong to another session and are not signalled"
            )
        if not survivors:
            if not others:
                return _nothing_to_stop(req, pgid)
            _name_leaderless_group(pgid)
            return False
        target = _survivor_target(run_dir, survivors)
    lock_gate._say("wrapper process gone; a detached cooker is still running - escalating")
    return _drive_stop(req, target, pgid)


def _name_leaderless_group(pgid: int | None) -> bool:
    """Report a group that outlived its leader; True when there is one.

    Its number may also be reused by now, so it is reported, not signalled.
    """
    if pgid is None or not proc_tree._pgid_alive(pgid):
        return False
    lock_gate._say(
        f"processes of process group {pgid} may still be running; bakar does not signal "
        f"a group whose leader has exited - list them with: pgrep -a -g {pgid}"
    )
    return True


def _nothing_to_stop(req: _StopRequest, pgid: int | None) -> bool:
    """No cooker or server is left: name a leftover group, or clear stale files and succeed."""
    if _name_leaderless_group(pgid):
        return False
    removed = lock_gate._report_stale_cleanup(req.run_dir, req.cfg)
    lock_gate._say("no running build" + ("; cleaned stale lock/socket" if removed else ""))
    return True


def _host_target(pgid: int | None, req: _StopRequest) -> _StopTarget:
    """The verified group ``pgid`` (None for no group) and the build directory's bitbake server."""
    run_dir = req.run_dir

    def interrupt() -> None:
        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGINT)
            except ProcessLookupError:
                # The group is already gone; a detached cooker may not be.
                pass
            except PermissionError:
                lock_gate._say(f"could not signal process group {pgid}: permission denied")
            else:
                lock_gate._say(f"Sent SIGINT to build PGID {pgid}...")
        bb_pid = proc_tree._read_bitbake_server_pid(run_dir)
        if bb_pid is not None and proc_tree._bitbake_server_pid_verified(bb_pid, run_dir.parent.parent):
            proc_tree._kill_pid(bb_pid, signal.SIGINT)

    def escalate() -> None:
        leader_known = req.record.leader_start is not None
        verdict = launch_record.leader_identity_matches(req.record) if leader_known else True
        if verdict is not True:
            # The leader ended during the wait, so a cooker found by its command
            # line can be a later session's by now. False is proof that the group
            # number is another process's too.
            with sigint_ignored():
                _escalate_host(None if verdict is False else pgid, None)
                _escalate_survivors(run_dir, _survivor_tree(run_dir))
            return
        _escalate_host(pgid, run_dir)

    return _StopTarget(
        desc=f"PGID {pgid}" if pgid else "detached cooker",
        interrupt=interrupt,
        alive=lambda: proc_tree._host_build_alive(pgid, run_dir),
        escalate=escalate,
    )


def _survivor_target(run_dir: Path, survivors: dict[int, int]) -> _StopTarget:
    """The recorded servers that still live, and their descendants.

    ``survivors`` grows during the wait, so a task that outlives its server is
    still waited for and killed.
    """

    def interrupt() -> None:
        for pid in launch_record.live_procs(run_dir):
            if pid in survivors and _signal_identity(pid, survivors[pid], signal.SIGINT):
                lock_gate._say(f"Sent SIGINT to bitbake server pid {pid}...")

    def alive() -> bool:
        survivors.update(_survivor_tree(run_dir))
        return any(proc_tree.identity_alive(pid, start) for pid, start in survivors.items())

    return _StopTarget(
        desc="detached cooker",
        interrupt=interrupt,
        alive=alive,
        escalate=lambda: _escalate_survivors(run_dir, survivors),
    )


def _drive_stop(req: _StopRequest, target: _StopTarget, pgid: int | None) -> bool:
    """Signal ``target``, wait for it, clean up, and report. ``pgid`` is only looked at."""
    run_dir = req.run_dir
    if req.force:
        lock_gate._say(f"Force-stopping build ({target.desc}) - SIGTERM -> SIGKILL...")
        target.escalate()
    else:
        target.interrupt()
        _graceful_wait(
            ctx=_WaitCtx(
                liveness=lambda: _ALIVE if target.alive() else _DEAD,
                escalate=target.escalate,
                target_desc=target.desc,
                run_dir=run_dir,
                grace_seconds=req.grace_seconds,
            )
        )
    _outlives_grace(pgid, run_dir)
    lock_gate._report_stale_cleanup(run_dir, req.cfg)
    reasons = lock_gate._verify_clean(run_dir, pgid, cfg=req.cfg)
    if not reasons:
        lock_gate._say("stopped")
        return True
    lock_gate._say("stop incomplete - the following remain:")
    for reason in reasons:
        lock_gate._say(f"  - {reason}")
    # Only while a second stop has something that it may signal.
    live, _pgid, leader_ok = launch_record.is_build_running(run_dir)
    if (live and leader_ok) or launch_record.live_procs(run_dir):
        command = ["bakar", "stop"]
        # A kas file picks its own build directory, which a workspace search can miss.
        if req.cfg is not None and req.cfg.kas_yaml_override is not None:
            command.append(str(req.cfg.kas_yaml_override))
        command += ["--run", run_dir.name]
        if req.cfg is not None:
            command += ["-w", str(req.cfg.workspace)]
        lock_gate._say(f"to try again: {shlex.join(command)}")
    return False


def _survivor_tree(run_dir: Path) -> dict[int, int]:
    """``pid -> start ticks`` of the recorded processes that still live and of their descendants.

    Never holds this process or a member of its group.
    """
    seeds = launch_record.live_procs(run_dir)
    if not seeds:
        return {}
    starts: dict[int, int] = {}
    children: dict[int, list[int]] = {}
    for pid in proc_tree._all_pids():
        # One read gives parent and start time, so both are of the same process.
        fields = proc_tree._stat_after_name(pid, proc_tree._PROC_ROOT)
        try:
            parent, starts[pid] = int(fields[1]), int(fields[19])
        except ValueError, IndexError:
            continue
        children.setdefault(parent, []).append(pid)
    recorded = launch_record.read_launch_record(run_dir).procs
    stack = [pid for pid in seeds if pid in starts and starts[pid] == recorded.get(pid)]
    tree: dict[int, int] = {}
    while stack:
        pid = stack.pop()
        if pid in tree or _in_own_group(pid):
            continue
        tree[pid] = starts[pid]
        stack.extend(children.get(pid, ()))
    return tree


def _in_own_group(pid: int) -> bool:
    try:
        return os.getpgid(pid) == os.getpgrp()
    except OSError:
        return False


def _signal_identity(pid: int, start: int, sig: int) -> bool:
    """Send ``sig`` to ``pid`` only while it is the process that started at ``start`` ticks.

    The file descriptor stays bound to one process, so the number cannot be
    reused between the check and the signal.
    """
    try:
        fd = os.pidfd_open(pid)
    except OSError:
        return False
    try:
        if not proc_tree.identity_alive(pid, start):
            return False
        signal.pidfd_send_signal(fd, sig)
    except OSError:
        return False
    finally:
        os.close(fd)
    return True


@sigint_ignored()
def _escalate_survivors(run_dir: Path, survivors: dict[int, int]) -> None:
    """SIGTERM, one ``_STOP_TERM_SECONDS`` grace, then SIGKILL, for processes known by identity.

    The counterpart of :func:`_escalate_host` for a build whose leader is gone.
    ``survivors`` is brought up to date before each rung.
    """
    for sig in (signal.SIGTERM, signal.SIGKILL):
        survivors.update(_survivor_tree(run_dir))
        signalled = False
        for pid, start in sorted(survivors.items()):
            cmdline = proc_tree._proc_cmdline(pid)
            if _signal_identity(pid, start, sig):
                lock_gate._say(f"  {sig.name} pid {pid} ({_short_cmd(cmdline)})")
                signalled = True
        if not signalled:
            return
        if sig == signal.SIGTERM:
            time.sleep(_STOP_TERM_SECONDS)


def _number_reused(record: launch_record.LaunchRecord, pgid: int) -> bool:
    """True when ``pgid`` is proven to be another process's number now."""
    return (
        launch_record.leader_identity_matches(record) is False
        or launch_record._leader_matches(pgid, record.leader) is False
    )


def _own_group(record: launch_record.LaunchRecord, pgid: int | None) -> int | None:
    """Return ``pgid``, or None when it is unusable or proven to be another process's number now."""
    if pgid is None or pgid <= 0:
        return None
    if not _number_reused(record, pgid):
        return pgid
    if proc_tree._pgid_alive(pgid):
        lock_gate._say(f"recorded PGID {pgid} now belongs to another process - not signalling it")
    return None


def _stop_unrecorded_run(run_dir: Path, cfg: BuildConfig | None) -> bool:
    """Handle a run with no launch record.

    The record is removed when a build ends, so a finished host run lands here:
    there is nothing to stop. Clear a stale lock or socket, but only when no
    cooker or bitbake server is running for the tree, because a run with no
    record can also be a build still in its pre-launch phase. Always False: no
    build was targeted.
    """
    pids = _live_servers(run_dir)
    if pids:
        lock_gate._say(
            "cannot target build: no launch record, but a build process is still running "
            f"(pids {sorted(pids)}); stop it manually"
        )
        return False
    removed = lock_gate._report_stale_cleanup(run_dir, cfg)
    lock_gate._say("no running build found" + ("; cleaned stale lock/socket" if removed else ""))
    return False


def _live_servers(run_dir: Path) -> set[int]:
    """Pids of every live cooker and bitbake server of the build directory, whoever started them."""
    pids = set(proc_tree._collect_build_pids(run_dir.parent.parent, None).cooker)
    if proc_tree._bitbake_server_alive(run_dir):
        server = proc_tree._read_bitbake_server_pid(run_dir)
        if server is not None:
            pids.add(server)
    return pids


def _stopped_build_lives(run_dir: Path, record: launch_record.LaunchRecord, pgid: int | None, request: dict) -> bool:
    """True when a process of a run that was asked to stop is still there, not only a later session's.

    ``pgid`` is None when the group's number is reused.
    """
    if pgid is not None and pgid > 0 and proc_tree._pgid_alive(pgid):
        return True
    if record.boot_id is not None:
        return bool(launch_record.live_procs(run_dir))
    return proc_tree._host_build_alive(None, run_dir) and predates_stop(run_dir, request)


def predates_stop(run_dir: Path, request: dict) -> bool:
    """False when the build directory's cooker and server all started after the stop was asked for.

    Only for a record without process identities, which an older bakar wrote:
    it compares wall clock times, so a clock step can make it wrong.

    A record can outlive its build, and a later ``bakar shell`` or query starts
    a cooker under the same paths that no record names. True when there is no
    such process, when no start time can be read, or when the request's time
    cannot. A process without a readable start time is otherwise left out.
    """
    pids = _live_servers(run_dir)
    try:
        asked = datetime.fromisoformat(str(request.get("requested_at"))).timestamp()
    except ValueError:
        return True
    # A process that has exited since the scan has no start time and says nothing.
    starts = [started for pid in pids if (started := proc_tree._proc_started(pid)) is not None]
    # requested_at is cut to whole seconds.
    return not starts or any(started <= asked + 1 for started in starts)


def _outlives_grace(pgid: int | None, run_dir: Path) -> bool:
    """True when a process of the build is still there after ``_SURVIVOR_GRACE_SECONDS``.

    A server whose client ended, and a process just killed, take a moment to go away.
    """
    deadline = time.monotonic() + _SURVIVOR_GRACE_SECONDS
    while True:
        alive = proc_tree._host_build_alive(pgid, run_dir)
        if not alive or time.monotonic() >= deadline:
            return alive
        time.sleep(_SURVIVOR_POLL_SECONDS)


@sigint_ignored()
def survives_stop(pgid: int | None, run_dir: Path) -> bool:
    """True when a stop was requested for the run and a process of its build lives on.

    Without a stop request the answer is False at once: an idle bitbake server
    after a normal build is no reason to keep the launch record. With one, a
    server is still shutting down when its client has ended, so it gets two
    seconds before the answer is True. A Ctrl-C meanwhile is ignored: the
    launchers ask during their cleanup, and it would skip the rest of that.
    """
    if run_records.read_stop_request(run_dir) is None:
        return False
    return _outlives_grace(pgid, run_dir)


def _interrupted_step(run_dir: Path) -> str | None:
    """Return the name of an interrupted step from ``run_dir/events.jsonl``.

    Each line is a JSON object with an ``event`` discriminator
    (``step_start`` paired with one of the terminal events ``step_ok`` /
    ``step_fail`` / ``step_skip``) and a coarse ``step`` label such as
    ``kas_build`` (NOT a recipe name). A step whose ``step_start`` has no
    matching terminal event is the interrupted step. Returns ``None`` when the
    file is absent, unreadable, or contains no unmatched ``step_start``.

    An unparseable line is skipped rather than aborting the read: this runs on
    the interrupted-build path, which is exactly when the log ends in a
    half-written record, so giving up on it would report "no interrupted step"
    for the one case the lookup exists to answer.
    """
    events_path = run_dir / _EVENTS_FILENAME

    started: list[str] = []
    ended: set[str] = set()
    try:
        for obj in iter_run_events(events_path):
            event = obj.get("event")
            step = obj.get("step")
            if not isinstance(step, str):
                continue
            if event == "step_start":
                started.append(step)
            elif event in ("step_ok", "step_fail", "step_skip"):
                ended.add(step)
    except OSError:
        return None

    for step in started:
        if step not in ended:
            return step
    return None


def check_unclean_stop(bsp_root: Path, console: Console, *, build_dir_name: str) -> None:
    """Warn at build start about a build already running or interrupted uncleanly.

    Scans every run dir under ``bsp_root/build/runs`` and
    ``bsp_root/build-*/runs`` (a Qualcomm build directory is
    ``build-<distro>``) for a ``build.pid``. If a
    live build is found (PGID alive and cmdline verified) in ``build_dir_name``,
    the directory the new build will use, prints a warning that
    a build is already running and returns; a live build in another directory
    does not conflict and is passed over. A run whose launch record names
    another host, and a build directory whose ownership
    marker names another host, are left alone, because their process groups
    cannot be checked from here. Otherwise, each stale pidfile is reported and its run
    dir marked so later builds skip it. A live group whose leader is
    not the process the launch record names has taken over a dead build's number,
    so its run counts as interrupted. A run whose bakar process is
    still alive, or whose pidfile is gone by the time it is looked at again, is
    finishing and is neither reported nor marked. A run that holds a stop request
    and has no living process of its own was stopped on purpose: it is marked without a
    warning, whatever a later session runs in its directory. A run whose record names no
    host, in a directory with no named owner on shared storage, is neither
    reported nor marked, because it can be another host's. The pidfile stays:
    ``bakar stop`` and the lock checks still read it.

    Never raises: the entire body is wrapped in ``try/except`` so a detection
    bug cannot block a build. Returns ``None`` in all cases.
    """
    try:
        run_dirs: list[Path] = []
        for build_dir in (bsp_root / "build", *sorted(bsp_root.glob("build-*"))):
            with contextlib.suppress(OSError):
                run_dirs.extend(sorted((build_dir / "runs").iterdir()))

        for run_dir in run_dirs:
            if not (run_dir / launch_record._PID_FILENAME).exists():
                continue
            if lock_gate.marker_names_another_host(run_dir.parent.parent):
                continue
            # Before the liveness check: a peer's group number means nothing here.
            record = launch_record.read_launch_record(run_dir)
            if record.host is not None and record.host != socket.gethostname():
                continue
            live, pgid, cmdline_ok = launch_record.is_build_running(run_dir)
            if live and cmdline_ok:
                if run_dir.parent.parent != bsp_root / build_dir_name:
                    continue
                console.print(
                    Panel.fit(
                        f"A build is already running (PGID {pgid}) in\n"
                        f"  {neutralize(run_dir)}\n\n"
                        f"Stop it first with [bold]bakar stop[/] before starting a new build.",
                        title="[bold yellow]build already running[/]",
                        border_style="yellow",
                    ),
                    highlight=False,
                )
                return

            # A live group led by something else took over a dead build's
            # number. An unreadable leader (None) still counts as alive.
            reused = pgid is not None and _number_reused(record, pgid)
            if (live and not reused) or (run_dir / _UNCLEAN_REPORTED_FILENAME).exists():
                continue
            # Front end first, record second: a front end that is gone can no
            # longer remove the record, so this order leaves no window.
            # A run id ends in its front end's pid. Our own is not that run's: in a
            # container every bakar can be pid 1.
            front_end = not run_dir.name.endswith(f"-{os.getpid()}") and run_records.frontend_alive(run_dir)
            if front_end or not (run_dir / launch_record._PID_FILENAME).exists():
                continue
            # A record naming this host settles it: the lock cleanup that runs before
            # this check removes the marker. Last: the other check starts a child process.
            if record.host is None and lock_gate.ownership_unknown(run_dir.parent.parent):
                continue
            # A stopped build that left nothing behind was not interrupted, although
            # its record stayed. The mark keeps a later build's cooker, which has the
            # same paths, from making it count again.
            request = run_records.read_stop_request(run_dir)
            if request is not None and not _stopped_build_lives(run_dir, record, None if reused else pgid, request):
                with contextlib.suppress(OSError):
                    (run_dir / _UNCLEAN_REPORTED_FILENAME).touch()
                continue

            step = _interrupted_step(run_dir)
            during = f" during step [bold]{neutralize(step)}[/]" if step is not None else ""
            body = (
                f"The previous build in\n"
                f"  {neutralize(run_dir)}\n"
                f"was interrupted uncleanly{during}.\n\n"
                f"Check [bold]kas.log[/] in that run dir for the recipe that was building."
            )
            console.print(
                Panel.fit(
                    body,
                    title="[bold yellow]previous build interrupted uncleanly[/]",
                    border_style="yellow",
                ),
                highlight=False,
            )
            # A run dir that cannot be written warns again next time.
            with contextlib.suppress(OSError):
                (run_dir / _UNCLEAN_REPORTED_FILENAME).touch()
    except Exception:  # noqa: BLE001 - safety guard; detection bug must never block a build
        return
