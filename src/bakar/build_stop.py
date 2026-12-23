"""Per-run build-process lifecycle helpers.

``bakar build`` launches kas via ``subprocess.Popen`` with
``start_new_session=True``, so the kas process leads a new process
group. This module persists that PGID to a ``build.pid`` file in the run dir
so a separate ``bakar stop`` invocation can target the build precisely instead
of brute-forcing a ``pkill`` that risks hitting other workspaces' daemons.

Mirrors the procfs/PID-liveness pattern in :mod:`bakar.hashserv`: liveness via
``os.kill(pgid, 0)``, identity via a ``/proc/<pgid>/cmdline`` check whose rule
the launch record's ``leader`` picks.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import socket
import sys
import time

# Runtime, not TYPE_CHECKING-guarded: both names annotate fields of
# ``_WaitCtx``, and a guarded import leaves ``get_type_hints`` on that
# dataclass raising ``NameError``. That is why the noqa sits here rather than
# the import moving back. ``Path`` and ``Console`` annotate fields too and are
# already imported at runtime above, so they need nothing here.
from collections.abc import Callable  # noqa: TC003
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from rich.console import Console
from rich.markup import escape
from rich.panel import Panel

from bakar import mounts, proc_tree
from bakar.atomic_write import atomic_write_text
from bakar.eventlog import (
    IncrementalEventLog,
    RunningTask,
)
from bakar.observability import iter_run_events, write_stop_request

if TYPE_CHECKING:
    import subprocess
    from typing import Literal

    from bakar.config import BuildConfig

_PID_FILENAME = "build.pid"
_META_FILENAME = "build.meta.json"
_STOP_TERM_SECONDS = 5
_EVENTS_FILENAME = "events.jsonl"
# Empty file in a run dir: its unclean stop was already reported at a build start.
_UNCLEAN_REPORTED_FILENAME = "unclean-stop-reported"

# Liveness tri-state read by ``_graceful_wait`` and the host liveness probe.
_ALIVE = "alive"
_DEAD = "dead"
_ERROR = "error"

# Stale bitbake artifacts left in the build TOPDIR by a forced/killed cooker.
# A stale ``bitbake.lock`` blocks the next build ("Cannot lock ... bitbake.lock").
# ``bitbake-cookerdaemon.log`` is a diagnostic log (like kas.log) and is kept.
_STALE_BITBAKE_FILES = ("bitbake.lock", "bitbake.sock", "hashserve.sock")

# Wait-loop tuning. The graceful wait is UNBOUNDED (no grace cap); these only
# govern the live-progress view and the runtime-death guard, never how long we
# are willing to wait for a build to drain.
_STOP_POLL_SECONDS = 1.0  # liveness/render cadence
_STOP_STALE_SECONDS = 10.0  # running-set unchanged this long -> spinner fallback
_STOP_HINT_SECONDS = 30.0  # cadence of the "press Ctrl-C to force" hint
_RUNTIME_ERROR_CAP = 5  # consecutive liveness-query errors before giving up

# Module-level Rich console for the out-of-process ``bakar stop`` wait view.
# build_stop sits below the commands tier, so it cannot import the shared
# console from ``commands._app``; it owns its own.
#
# stderr for the same reason ``commands/_app.py`` uses it, and that module
# carries the full rationale: stdout is reserved for machine-readable payloads,
# so everything a human reads goes here. Stop narration is diagnostics by
# definition, so it never belongs on stdout.
console = Console(stderr=True)


def _say(message: str) -> None:
    """Print one line of stop narration to the diagnostic stream.

    Every plain-text line this module emits goes through here rather than
    through a bare ``print``, so the stream choice above is made once instead of
    at thirty-odd call sites. Rich output keeps using ``console``; this is for
    the lines that must NOT be re-interpreted as markup - a signalled process's
    cmdline can contain ``[`` and would be eaten by ``console.print``.
    """
    print(message, file=sys.stderr)


def write_pid(run_dir: Path, pgid: int) -> None:
    """Write ``pgid`` as a single decimal line to ``run_dir/build.pid``."""
    atomic_write_text(run_dir / _PID_FILENAME, f"{pgid}\n")


def remove_pid(run_dir: Path) -> None:
    """Remove ``run_dir/build.pid`` and ``build.meta.json``; no-op if absent."""
    (run_dir / _PID_FILENAME).unlink(missing_ok=True)
    (run_dir / _META_FILENAME).unlink(missing_ok=True)


_PID_MAX = 2**31 - 1
_HOST_MODE = "host"
_UNKNOWN_MODE = "unknown"
_LEADER_KAS = "kas"
_LEADER_BITBAKE = "bitbake"


@dataclass(frozen=True)
class LaunchRecord:
    """Describes how a build was launched, for ``bakar stop`` to target it.

    ``mode`` is ``"host"`` for a build ``bakar stop`` can target, else
    ``"unknown"``: a legacy pidfile, a malformed sidecar, or a record naming a
    removed launch mode all read as unknown and have no stop path. ``pgid`` is
    the recorded process-group id, or ``None`` for a missing run. ``leader`` is
    the kind of process that leads the group, ``"kas"`` or ``"bitbake"``; a
    record naming neither reads as ``"kas"``.
    """

    pgid: int | None
    mode: str
    leader: str = _LEADER_KAS


def write_launch_record(
    run_dir: Path,
    *,
    pgid: int,
    mode: str,
    leader: str = _LEADER_KAS,
) -> None:
    """Write the ``build.meta.json`` sidecar and the ``build.pid`` back-compat file.

    The JSON sidecar records ``pgid``/``mode``/``leader`` so ``bakar stop`` can
    target the build. ``write_pid`` is still called so a ``build.pid`` holding
    the PGID exists for back-compat with tooling that only knows about the
    pidfile.
    """
    payload = {
        "pgid": pgid,
        "mode": mode,
        "leader": leader,
    }
    atomic_write_text(run_dir / _META_FILENAME, json.dumps(payload) + "\n")
    write_pid(run_dir, pgid)


def read_launch_record(run_dir: Path) -> LaunchRecord:
    """Read the launch record for ``run_dir``, degrading gracefully.

    Resolution order:

    - If ``build.meta.json`` exists and parses, return its fields.
    - Else if ``build.pid`` exists (a legacy run predating the sidecar), return
      an ``"unknown"``-mode record with the PGID from the pidfile.
    - Else return ``pgid=None, mode="unknown"``.

    Never raises on a missing or malformed run: an unparseable sidecar or
    pidfile degrades to the legacy/missing path rather than propagating.
    """
    meta = _parse_meta(run_dir)
    if meta is not None:
        return meta

    pid_file = run_dir / _PID_FILENAME
    try:
        pid_raw = _read_lenient(pid_file)
    except OSError:
        return LaunchRecord(pgid=None, mode=_UNKNOWN_MODE)
    try:
        legacy_pgid: int | None = int(pid_raw.strip())
    except ValueError:
        legacy_pgid = None
    return LaunchRecord(pgid=legacy_pgid, mode=_UNKNOWN_MODE)


def _read_lenient(path: Path) -> str:
    """Text of ``path`` decoded with ``errors="replace"``: a stray byte is never a decode error."""
    return path.read_bytes().decode(errors="replace")


def _parse_meta(run_dir: Path) -> LaunchRecord | None:
    """The sidecar's record, or ``None`` when it is missing or unparseable."""
    try:
        raw = _read_lenient(run_dir / _META_FILENAME)
        obj = json.loads(raw)
    except OSError, ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    pgid = obj.get("pgid")
    mode = obj.get("mode")
    return LaunchRecord(
        pgid=pgid if isinstance(pgid, int) and not isinstance(pgid, bool) else None,
        mode=mode if mode == _HOST_MODE else _UNKNOWN_MODE,
        leader=_LEADER_BITBAKE if obj.get("leader") == _LEADER_BITBAKE else _LEADER_KAS,
    )


def unreadable_launch_files(run_dir: Path) -> list[Path]:
    """Launch-record files in ``run_dir`` that exist but cannot be used as a record.

    A missing file is not listed. A pidfile that is not a positive int within
    ``pid_t`` range, or a sidecar that is not a JSON object, is. Never raises.
    """
    bad: list[Path] = []
    meta_path = run_dir / _META_FILENAME
    if meta_path.exists() and _parse_meta(run_dir) is None:
        bad.append(meta_path)
    pid_path = run_dir / _PID_FILENAME
    try:
        raw = _read_lenient(pid_path)
    except FileNotFoundError:
        pass
    except OSError:
        bad.append(pid_path)
    else:
        try:
            value = int(raw.strip())
        except ValueError:
            bad.append(pid_path)
        else:
            if not 0 < value <= _PID_MAX:
                bad.append(pid_path)
    return bad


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
    is selected the same way ``eventlog.running_tasks`` selects it.
    """
    log: IncrementalEventLog | None = None
    log_dir: Path | None = None

    def read(run_dir: Path) -> list[RunningTask]:
        nonlocal log, log_dir
        if log is None or log_dir != run_dir:
            log = IncrementalEventLog(run_dir / "bitbake_eventlog.json")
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
    out = ctx.console_out if ctx.console_out is not None else console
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


def is_build_running(run_dir: Path) -> tuple[bool, int | None, bool]:
    """Inspect ``run_dir/build.pid`` and report build-process liveness.

    Returns ``(live, pgid, cmdline_ok)``:

    - ``pgid`` is the recorded process-group id, or ``None`` when the pidfile
      is missing or unparseable.
    - ``live`` is True iff ``os.killpg(pgid, 0)`` confirms the group exists.
    - ``cmdline_ok`` is True iff ``/proc/<pgid>/cmdline`` is readable and is the
      kind of process the launch record's ``leader`` names. For ``kas`` any
      null-separated field containing ``kas`` matches. That is a substring test,
      so a still-running build launched by an older bakar also matches; keep it
      a substring test. For ``bitbake`` a field must contain
      ``setup-environment`` or have the exact base name ``bitbake``. It is False
      when the process is dead or the procfs entry is unreadable.
    """
    pid_file = run_dir / _PID_FILENAME
    try:
        raw = _read_lenient(pid_file)
    except OSError:
        return (False, None, False)
    try:
        pgid = int(raw.strip())
    except ValueError:
        return (False, None, False)
    if pgid <= 0:
        # A non-positive pgid would make os.killpg signal our own group (0)
        # or be invalid; treat a corrupted pidfile as not-running.
        return (False, pgid, False)

    if pgid > _PID_MAX:
        # Beyond pid_t: os.killpg would raise OverflowError, and no such group exists.
        return (False, None, False)

    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return (False, pgid, False)
    except OSError:
        # EPERM: the process exists but is owned by someone else. Treat it as
        # alive and let the cmdline check decide identity.
        pass

    return (True, pgid, _leader_matches(pgid, read_launch_record(run_dir).leader) is True)


def _leader_matches(pgid: int, leader: str) -> bool | None:
    """Whether process ``pgid`` is the kind of group leader the record names.

    ``None`` when its cmdline is unreadable or empty: the leader is dead. That
    is no mismatch, because the kernel does not reuse a group id while the
    group has members, so whatever is left in it still belongs to the build.
    """
    try:
        raw = Path(f"/proc/{pgid}/cmdline").read_bytes()
    except OSError:
        return None
    if not raw:
        return None
    fields = raw.split(b"\x00")
    if leader == _LEADER_BITBAKE:
        # Exact base name: bakar's own bitbake-hashserv and bitbake-prserv
        # daemons must never read as a build.
        return any(b"setup-environment" in field or field.rsplit(b"/", 1)[-1] == b"bitbake" for field in fields)
    return any(b"kas" in field for field in fields)


@dataclass(frozen=True)
class _KilledProc:
    """One process the scoped reaper signalled, recorded for the audit log."""

    pid: int
    signal: str  # "SIGTERM" or "SIGKILL"
    cmdline: str


def _short_cmd(cmdline: str, limit: int = 60) -> str:
    """Trim ``cmdline`` to ``limit`` chars for a one-line audit note."""
    trimmed = cmdline.strip()
    return trimmed if len(trimmed) <= limit else trimmed[: limit - 3] + "..."


def _escalate_host(pgid: int | None, run_dir: Path | None = None) -> list[_KilledProc]:
    """SIGTERM->SIGKILL the whole scoped process set for this build.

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
        _say(f"  bitbake.lock pid {bb_pid} no longer matches this build (stale/recycled) - not signalling")
        bb_pid = None
    scoped = proc_tree._collect_build_pids(run_dir.parent.parent, pgid) if run_dir is not None else None
    scoped_pids = sorted(scoped.all_pids) if scoped is not None else []
    killed: list[_KilledProc] = []

    # --- SIGTERM rung ---
    signalled_anything = False
    if pgid is not None and pgid > 0 and proc_tree._killpg(pgid, signal.SIGTERM):
        _say(f"  SIGTERM process group {pgid}")
        signalled_anything = True
    if bb_pid is not None and proc_tree._kill_pid(bb_pid, signal.SIGTERM):
        _say(f"  SIGTERM bitbake-server pid {bb_pid}")
        signalled_anything = True
    for pid in scoped_pids:
        cmdline = proc_tree._proc_cmdline(pid)
        if proc_tree._kill_pid(pid, signal.SIGTERM):
            killed.append(_KilledProc(pid, "SIGTERM", cmdline))
            _say(f"  SIGTERM pid {pid} ({_short_cmd(cmdline)})")
            signalled_anything = True

    if not signalled_anything:
        return killed

    time.sleep(_STOP_TERM_SECONDS)

    # --- SIGKILL rung (survivors only) ---
    if pgid is not None and pgid > 0 and proc_tree._pgid_alive(pgid) and proc_tree._killpg(pgid, signal.SIGKILL):
        _say(f"  SIGKILL process group {pgid}")
    if (
        bb_pid is not None
        and proc_tree._pid_alive(bb_pid)
        and topdir is not None
        and proc_tree._bitbake_server_pid_verified(bb_pid, topdir)
        and proc_tree._kill_pid(bb_pid, signal.SIGKILL)
    ):
        _say(f"  SIGKILL bitbake-server pid {bb_pid}")
    for pid in scoped_pids:
        if proc_tree._pid_alive(pid):
            cmdline = proc_tree._proc_cmdline(pid)
            if proc_tree._kill_pid(pid, signal.SIGKILL):
                killed.append(_KilledProc(pid, "SIGKILL", cmdline))
                _say(f"  SIGKILL pid {pid} ({_short_cmd(cmdline)})")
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
            _say(
                f"  refusing to signal pid {leader_pid}: its process group is {pgid}, "
                "which is not its own - signalling it would reach bakar too"
            )
            pgid = None
    return _escalate_host(pgid, run_dir)


# ---------------------------------------------------------------------------
# Lock-ownership gate.
#
# On a shared NFS TOPDIR (see ``tmpdir-local-override``), every node-local
# liveness probe below (os.kill/os.killpg/argv scan) is meaningless against a
# PID owned by a different fleet node: two nodes can each build a distinct
# TOPDIR from one shared checkout, so a peer's live ``bitbake.lock`` must
# never be read, deleted, or have its PID signalled by another node. The
# primitives here are the single shared gate every lock mutator (this
# module's stale-file cleanup, the doctor preflight, the stress-parse wipe)
# and every lock acquirer (``run_build``, ``run_shell_live``,
# ``run_shell_capture``) consults before touching the lock/socket files or a
# PID read from them.
# ---------------------------------------------------------------------------

_LOCK_MARKER_FILENAME = ".bakar-lock-host"


@dataclass(frozen=True)
class LockRefusal:
    """Why a lock mutator/acquirer refused to touch the build's lock state.

    ``reason`` is one of four verdicts:

    - ``"peer-held"`` - the ownership marker names another fleet node.
    - ``"held-locally"`` - this node owns the marker (or is the sole
      candidate on a confirmed-local filesystem) but a live cooker is using
      the lock. Not produced by :func:`lock_mutation_guard` itself (which has
      no activity probe); reserved for callers that layer an activity check
      on top, e.g. ``clear_stale_bitbake_locks``.
    - ``"unattributable"`` - no reliable owner (marker absent or garbled) and
      ``bitbake.lock`` is present on a shared or unverifiable filesystem.
    - ``"shared-inaction"`` - no reliable owner and the lock reads absent on
      a shared or unverifiable filesystem. NFS negative-lookup caching can
      report a peer's freshly-created lock as absent for up to ~60s, so a
      bare "safe" verdict here would let a caller run a blind unconditional
      unlink on the strength of that stale absence view.
    """

    reason: Literal["peer-held", "held-locally", "unattributable", "shared-inaction"]
    host: str | None = None
    pid: int | None = None
    detail: str = ""
    marker: Path | None = None


def manual_clear_hint(marker: Path) -> str:
    """One sentence telling the user how to clear a marker by hand.

    NFS attribute caching can leave a marker (and its ``bitbake.lock``) that
    no node will clear on its own; the user is the only party who knows
    whether a build still runs anywhere.
    """
    return f"If no build runs on any node, delete the marker {marker} and the bitbake.lock beside it by hand."


def _say_stop_refusal(refusal: LockRefusal) -> None:
    """Print why a stop was refused, plus the manual-clear hint when a marker is known."""
    if refusal.reason == "peer-held":
        # _say prints plain text to stderr, never through Rich markup
        # rendering, so the host name needs no escaping here.
        host = refusal.host if refusal.host else "another host"
        message = f"build owned by {host}; run `bakar stop` there"
    else:
        message = (
            f"cannot confirm this node owns the build lock ({refusal.reason}); "
            "refusing to send any signal - resolve ownership manually"
        )
    if refusal.marker is not None and refusal.reason in ("peer-held", "unattributable"):
        message = f"{message}. {manual_clear_hint(refusal.marker)}"
    _say(message)


@dataclass
class LockClearOutcome:
    """Result of a stale-lock clearing attempt: what was removed, if anything.

    ``refusal`` is ``None`` when the clear proceeded (``removed`` may still be
    empty - nothing was stale). A non-``None`` ``refusal`` means nothing was
    touched: ``removed`` is always ``[]`` in that case.
    """

    removed: list[Path]
    refusal: LockRefusal | None = None
    note: str = ""


def lock_marker_path(cfg: BuildConfig) -> Path:
    """Path to the ownership marker for ``cfg``'s TOPDIR.

    Lives at ``bsp_root/build_dir_name/.bakar-lock-host`` - the resolved
    TOPDIR, not a hardcoded ``"build"`` (qcom's BUILDDIR is
    ``build-<distro>``; see :attr:`BuildConfig.build_dir_name`).
    """
    return cfg.bsp_root / cfg.build_dir_name / _LOCK_MARKER_FILENAME


def read_marker(cfg: BuildConfig) -> tuple[Literal["absent", "unreadable", "empty", "garbled", "owner"], str | None]:
    """Classify the ownership marker once: ``(state, owner)``.

    The torn/garbled rules live here so every reader decides from the same
    classification. ``owner`` is the hostname only when ``state`` is
    ``"owner"``; every other state carries ``None``, and none of them may ever
    be treated as a peer:

    - ``absent`` - no marker file.
    - ``unreadable`` - ``OSError`` reading it.
    - ``empty`` - blank content, possibly a peer's mid-write on a filesystem
      with weak visibility.
    - ``garbled`` - an interrupted write left embedded control bytes or more
      than one line of content; a partial write from this node's own crash
      must not read as a peer lock.
    """
    try:
        raw_bytes = lock_marker_path(cfg).read_bytes()
    except FileNotFoundError:
        return "absent", None
    except OSError:
        return "unreadable", None
    try:
        raw = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        # Bytes no hostname can be made of: never a peer's name.
        return "garbled", None
    owner = raw.strip()
    if not owner:
        return "empty", None
    if "\n" in owner or "\x00" in owner or not owner.isprintable():
        return "garbled", None
    return "owner", owner


def read_marker_owner(cfg: BuildConfig) -> str | None:
    """Read the hostname recorded in the ownership marker, or ``None``.

    ``None`` covers every state :func:`read_marker` does not classify as
    ``"owner"``: absent, empty, unreadable or garbled.
    """
    return read_marker(cfg)[1]


def read_marker_state(cfg: BuildConfig) -> Literal["absent", "unreadable", "empty", "garbled", "owner"]:
    """The state half of :func:`read_marker`.

    The lock-acquire path needs to tell "could not read it" (``unreadable``, or
    ``empty``) apart from "read it and it is nonsense" (``garbled``), because
    only the former may belong to a live peer.
    """
    return read_marker(cfg)[0]


def lock_mutation_guard(cfg: BuildConfig) -> LockRefusal | None:
    """Return why ``cfg``'s lock/socket state must not be touched, or ``None``.

    ``None`` means the mutation (or the signal, for ``bakar stop``) is safe.
    Four verdicts, evaluated in order:

    1. The marker names a host other than this one -> ``"peer-held"``.
    2. The marker names this host -> ``None`` (this node owns the lock
       unconditionally, regardless of filesystem or lock-file state).
    3. The marker is absent/garbled, ``bitbake.lock`` is PRESENT, and the
       TOPDIR is on a shared or unverifiable filesystem -> ``"unattributable"``.
    4. The marker is absent/garbled, ``bitbake.lock`` is ABSENT, and the
       TOPDIR is on a shared or unverifiable filesystem -> ``"shared-inaction"``.
    5. Otherwise (marker absent/garbled but the filesystem is CONFIRMED
       local) -> ``None``.

    Calls ``mounts.is_path_on_nfs`` through the module, never a from-import, so a
    test patching ``bakar.mounts.is_path_on_nfs`` is seen at call time instead of
    leaving this guard reading the real ``/proc/mounts``.
    """
    marker = lock_marker_path(cfg)
    owner = read_marker_owner(cfg)
    if owner is not None:
        if owner != socket.gethostname():
            return LockRefusal(
                reason="peer-held", host=owner, detail=f"lock marker names {escape(owner)}", marker=marker
            )
        return None

    build_dir = cfg.bsp_root / cfg.build_dir_name
    nfs = mounts.is_path_on_nfs(build_dir)
    shared_or_unknown = nfs is not False  # True (nfs) or None (unverifiable) both fail closed
    if not shared_or_unknown:
        return None
    if (build_dir / "bitbake.lock").exists():
        return LockRefusal(
            reason="unattributable",
            detail="lock present, no reliable owner, shared/unverifiable filesystem",
            marker=marker,
        )
    return LockRefusal(
        reason="shared-inaction",
        detail="lock absent, no reliable owner, shared/unverifiable filesystem",
        marker=marker,
    )


def _clean_stale_bitbake_files(run_dir: Path) -> list[Path]:
    """Remove stale bitbake lock/socket files from the build TOPDIR.

    The TOPDIR is ``run_dir.parent.parent`` - the directory that CONTAINS the
    ``runs/`` dir (a resolved run dir is ``<TOPDIR>/runs/<timestamp>/``). A
    forced or killed bitbake leaves ``bitbake.lock`` and ``bitbake.sock``
    behind; a stale ``bitbake.lock`` makes the next build fail with
    "Cannot lock ... bitbake.lock". Call ONLY after the build is confirmed no
    longer running, so these files are guaranteed stale (never a live lock).
    ``bitbake-cookerdaemon.log`` is a diagnostic log and is left in place.

    Never raises: a missing or unremovable file is skipped (OSError). Returns
    the paths actually removed.
    """
    topdir = run_dir.parent.parent
    removed: list[Path] = []
    for name in _STALE_BITBAKE_FILES:
        path = topdir / name
        try:
            path.unlink()
        except OSError:
            continue
        removed.append(path)
    return removed


def _report_stale_cleanup(run_dir: Path, cfg: BuildConfig | None = None) -> list[Path]:
    """Remove stale bitbake lock/socket - only when nothing holds them - and log.

    ``cfg`` gates the removal on the shared ownership marker BEFORE the
    node-local argv holder-check: the argv scan alone cannot see a peer
    node's processes on a shared TOPDIR, so a refusal here must win over an
    empty (falsely-clear) local scan. ``cfg=None`` (no ``BuildConfig``
    available) skips the gate and preserves prior node-local-only behavior.

    A live process whose argv references this build's ``bitbake.lock`` /
    ``bitbake.sock`` is a holder; removing the lock out from under a running
    cooker would corrupt an in-flight build, so removal is gated on the
    argv-scan being empty. Returns the paths actually removed ([] when a holder
    is present, ownership is refused, or nothing was stale)."""
    if cfg is not None:
        refusal = lock_mutation_guard(cfg)
        if refusal is not None:
            # _say prints plain text to stderr, never through Rich markup
            # rendering, so the host name needs no escaping here.
            detail = f" ({refusal.host})" if refusal.host else ""
            _say(f"leaving bitbake.lock/bitbake.sock in place: ownership refused - {refusal.reason}{detail}")
            return []
    topdir = run_dir.parent.parent
    holders = proc_tree._collect_build_pids(topdir, None).cooker
    if holders:
        _say(f"leaving bitbake.lock/bitbake.sock in place: still held by pid(s) {sorted(holders)}")
        return []
    removed = _clean_stale_bitbake_files(run_dir)
    if removed:
        _say(f"removed stale bitbake files: {', '.join(p.name for p in removed)}")
    return removed


def _verify_clean(
    run_dir: Path,
    pgid: int | None,
    *,
    cfg: BuildConfig | None = None,
) -> list[str]:
    """Return reasons the build is NOT fully stopped ([] means verified clean).

    Confirms every target class named in the escalation is gone: the argv-scoped
    cooker/workers, the wrapper process group, bitbake-server's detached PID,
    and the stale ``bitbake.lock``
    / ``bitbake.sock``. ``bakar stop`` reports success only when this is empty.

    ``cfg`` makes this refusal-aware: when the shared ownership gate refuses
    (peer-held/unattributable/shared-inaction), the stale lock/socket files
    that ``_report_stale_cleanup`` correctly left untouched are NOT reported
    as "still present" (that refusal is itself a successful stop, not a
    failure), and the ``bitbake-server`` liveness probe - a node-local PID
    read from a lock this node does not own - is skipped entirely, since this
    node cannot know whether that PID even belongs to bitbake."""
    topdir = run_dir.parent.parent
    reasons: list[str] = []
    # stop_build already refuses before the run-dir scan on any guard verdict,
    # so this re-check only ever sees a refusal in the narrow TOCTOU window
    # where ownership changes between stop_build's initial check and this
    # later call (see design.md's Non-Goals). Not dead code.
    refusal = lock_mutation_guard(cfg) if cfg is not None else None
    cooker = proc_tree._collect_build_pids(topdir, pgid).cooker
    if cooker:
        reasons.append(f"bitbake cooker/worker still running (pids {sorted(cooker)})")
    if pgid is not None and pgid > 0 and proc_tree._pgid_alive(pgid):
        reasons.append(f"build process group {pgid} still alive")
    if refusal is None and proc_tree._bitbake_server_alive(run_dir):
        reasons.append("bitbake-server (from bitbake.lock) still alive")
    if refusal is None:
        reasons.extend(f"{name} still present in {topdir}" for name in _STALE_BITBAKE_FILES if (topdir / name).exists())
    return reasons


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

    Scans run dirs under ``bsp_root/<build_dir_name>/runs`` newest-first and
    targets the first whose build is still live (a verified live PGID).
    Taking only the lexically-latest
    run missed a live build whenever a later clean-recipe or second build left
    a newer but finished run dir. Returns ``True`` when a build was targeted
    (host PGID signalled), ``False`` when none is
    targetable (no run dir, every run is finished/unresolvable, or the
    ownership gate refused).

    Host mode sends SIGINT then waits (via ``_graceful_wait``) until the PGID
    is gone, escalating through SIGTERM -> SIGKILL on Ctrl-C, ``force``, or
    ``grace_seconds`` elapsing (0, the default, waits unbounded - only a
    Ctrl-C or ``force`` escalates). The launch
    record (``build.pid`` + ``build.meta.json``) is removed before returning
    on every path that reaches the run-dir scan; a refused stop (see above)
    returns before that point and leaves the launch record untouched.
    """
    if cfg is not None:
        refusal = lock_mutation_guard(cfg)
        if refusal is not None:
            _say_stop_refusal(refusal)
            return False

    build_dir_name = cfg.build_dir_name if cfg is not None else "build"
    runs_dir = bsp_root / build_dir_name / "runs"
    try:
        run_dirs = sorted(runs_dir.iterdir())
    except OSError:
        _say("no running build found")
        return False
    if not run_dirs:
        _say("no running build found")
        return False
    # Target the newest run whose build is actually live/targetable, not just
    # the lexically-latest: a clean-recipe or a second build creates a newer run
    # dir, so the running build is often not runs[-1]. A host run is targetable
    # while its PGID is live+verified. Fall back to the latest run when none is
    # targetable, so the not-found messaging and stale-record cleanup below still
    # apply to it exactly as before.
    target = None
    for candidate in reversed(run_dirs):
        candidate_record = read_launch_record(candidate)
        if candidate_record.mode == "host":
            live, _pgid, cmdline_ok = is_build_running(candidate)
            if live and cmdline_ok:
                target = candidate
                break
            # A wedged detached cooker (wrapper dead, but bitbake-server or an
            # argv-scoped cooker still alive) is targetable too, so a newer
            # finished run does not hide the build that actually needs stopping.
            if (
                proc_tree._bitbake_server_alive(candidate)
                or proc_tree._collect_build_pids(candidate.parent.parent, None).cooker
            ):
                target = candidate
                break
    run_dir = target if target is not None else run_dirs[-1]
    return stop_run(run_dir, cfg, force=force, grace_seconds=grace_seconds)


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
        refusal = lock_mutation_guard(cfg)
        if refusal is not None:
            _say_stop_refusal(refusal)
            return False

    record = read_launch_record(run_dir)
    if record.mode == "host":
        try:
            live, pgid, cmdline_ok = is_build_running(run_dir)
            wrapper_live = bool(live and cmdline_ok and pgid is not None)
            if not wrapper_live:
                if pgid is not None and pgid > 0 and _leader_matches(pgid, record.leader) is False:
                    # The number now belongs to an unrelated process: drop it so
                    # no signal, wait or final check below can reach that group.
                    _say(f"recorded PGID {pgid} now belongs to another process - not signalling it")
                    pgid = None
                # The wrapper is gone, but a wedged detached cooker (killpg can
                # not see it) or bitbake-server may still hold the build. Scan
                # by argv; if nothing runs, this is an idempotent clean-tree
                # stop: clear any stale lock/sock and succeed (requirement 5).
                topdir = run_dir.parent.parent
                if not proc_tree._collect_build_pids(topdir, None).cooker and not proc_tree._bitbake_server_alive(
                    run_dir
                ):
                    removed = _report_stale_cleanup(run_dir, cfg)
                    _say("no running build" + ("; cleaned stale lock/socket" if removed else ""))
                    return True
                _say("wrapper process gone; a detached cooker is still running - escalating")
            # A signal follows on both the graceful and forced paths: mark the
            # run as user-stopped first. Only while the front-end that records
            # the outcome is still alive: with the wrapper gone the run already
            # recorded how it ended, and a lingering cooker being cleaned up
            # must not relabel that failure as a stop. The result is ignored; a
            # failed write leaves the run reading as an ordinary failure.
            if wrapper_live:
                write_stop_request(run_dir, force=force)
            if not force:
                if pgid is not None and pgid > 0:
                    try:
                        os.killpg(pgid, signal.SIGINT)
                    except ProcessLookupError:
                        # The group is already gone; a detached cooker may not be.
                        pass
                    else:
                        _say(f"Sent SIGINT to build PGID {pgid}...")
                bb_pid = proc_tree._read_bitbake_server_pid(run_dir)
                if bb_pid is not None and proc_tree._bitbake_server_pid_verified(bb_pid, run_dir.parent.parent):
                    proc_tree._kill_pid(bb_pid, signal.SIGINT)
                _graceful_wait(
                    ctx=_WaitCtx(
                        liveness=lambda: _ALIVE if proc_tree._host_build_alive(pgid, run_dir) else _DEAD,
                        escalate=lambda: _escalate_host(pgid, run_dir),
                        target_desc=f"PGID {pgid}" if pgid else "detached cooker",
                        run_dir=run_dir,
                        grace_seconds=grace_seconds,
                    )
                )
            else:
                label = f"PGID {pgid}" if pgid else "detached cooker"
                _say(f"Force-stopping build ({label}) - SIGTERM -> SIGKILL...")
                _escalate_host(pgid, run_dir)
            _report_stale_cleanup(run_dir, cfg)
            reasons = _verify_clean(run_dir, pgid, cfg=cfg)
            if reasons:
                _say("stop incomplete - the following remain:")
                for reason in reasons:
                    _say(f"  - {reason}")
                return False
            _say("stopped")
            return True
        finally:
            remove_pid(run_dir)

    # Any other recorded mode (a legacy pidfile, or a sidecar naming the removed
    # container mode) has no stop path: nothing here knows how to target it, and
    # bakar no longer queries a container runtime to learn whether it still runs.
    # Only a run with no record at all is a finished host run.
    if not (run_dir / _META_FILENAME).exists() and not (run_dir / _PID_FILENAME).exists():
        return _stop_unrecorded_run(run_dir, cfg)
    _say("cannot target build: unknown launch mode (an older bakar, maybe a container build); stop it manually")
    remove_pid(run_dir)
    return False


def _stop_unrecorded_run(run_dir: Path, cfg: BuildConfig | None) -> bool:
    """Handle a run with no launch record.

    The record is removed when a build ends, so a finished host run lands here:
    there is nothing to stop. Clear a stale lock or socket, but only when no
    cooker or bitbake server is running for the tree, because a run with no
    record can also be a build still in its pre-launch phase. Always False: no
    build was targeted.
    """
    topdir = run_dir.parent.parent
    if proc_tree._collect_build_pids(topdir, None).cooker or proc_tree._bitbake_server_alive(run_dir):
        _say("cannot target build: no launch record, but a build process is still running; stop it manually")
        return False
    removed = _report_stale_cleanup(run_dir, cfg)
    _say("no running build found" + ("; cleaned stale lock/socket" if removed else ""))
    return False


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


def check_unclean_stop(bsp_root: Path, console: Console) -> None:
    """Warn at build start about a build already running or interrupted uncleanly.

    Scans every run dir under ``bsp_root/build/runs`` for a ``build.pid``. If a
    live build is found (PGID alive and cmdline verified), prints a warning that
    a build is already running and returns. Otherwise, for each stale pidfile
    (dead PGID) not reported before, prints a warning naming the interrupted step
    (from ``events.jsonl``) and pointing at ``kas.log`` for the in-flight recipe,
    then marks the run dir so later builds skip it. The pidfile stays:
    ``bakar stop`` and the lock checks still read it.

    Never raises: the entire body is wrapped in ``try/except`` so a detection
    bug cannot block a build. Returns ``None`` in all cases.
    """
    try:
        runs_dir = bsp_root / "build" / "runs"
        try:
            run_dirs = sorted(runs_dir.iterdir())
        except OSError:
            return

        for run_dir in run_dirs:
            if not (run_dir / _PID_FILENAME).exists():
                continue

            live, pgid, cmdline_ok = is_build_running(run_dir)
            if live and cmdline_ok:
                console.print(
                    Panel.fit(
                        f"A build is already running (PGID {pgid}) in\n"
                        f"  {run_dir}\n\n"
                        f"Stop it first with [bold]bakar stop[/] before starting a new build.",
                        title="[bold yellow]build already running[/]",
                        border_style="yellow",
                    )
                )
                return

            if live or (run_dir / _UNCLEAN_REPORTED_FILENAME).exists():
                continue

            step = _interrupted_step(run_dir)
            during = f" during step [bold]{step}[/]" if step is not None else ""
            body = (
                f"The previous build in\n"
                f"  {run_dir}\n"
                f"was interrupted uncleanly{during}.\n\n"
                f"Check [bold]kas.log[/] in that run dir for the recipe that was building."
            )
            console.print(
                Panel.fit(
                    body,
                    title="[bold yellow]previous build interrupted uncleanly[/]",
                    border_style="yellow",
                )
            )
            # A run dir that cannot be written warns again next time.
            with contextlib.suppress(OSError):
                (run_dir / _UNCLEAN_REPORTED_FILENAME).touch()
    except Exception:  # noqa: BLE001 - safety guard; detection bug must never block a build
        return
