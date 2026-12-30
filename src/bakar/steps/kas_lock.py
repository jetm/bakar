"""Bitbake lock/ownership arbitration for the kas build step.

Split out of :mod:`bakar.steps.kas_build`. Consumers import these
names from this module directly (``kas_graph_capture`` takes
``_lock_holder_has_activity`` from here), so a test patches a name in the module
that looks it up: ``bakar.steps.kas_lock`` for calls made inside this module,
and the consuming module's own namespace for a name it imported. The NFS probe
is the exception: it is looked up through :mod:`bakar.mounts` at call time, so
one patch of ``bakar.mounts.is_path_on_nfs`` reaches every NFS decision.
"""

from __future__ import annotations

import contextlib
import os
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from rich.markup import escape

from bakar import launch_record, lock_gate, mounts, observability, proc_tree
from bakar.fmt import neutralize, strip_control
from bakar.steps import lock_marker

if TYPE_CHECKING:
    from bakar.config import BuildConfig


def _lock_pid_is_live_bitbake(pid: int) -> bool:
    """True when ``pid`` is a live process that looks like bitbake.

    Liveness comes from :func:`proc_tree.pid_alive`, which also refuses a pid
    that is not a plain positive int in range. A dead PID, or a live PID whose
    ``/proc/<pid>/cmdline`` does not mention ``bitbake`` (PID reuse), is NOT a
    live bitbake process. A live PID this node cannot read ``cmdline`` for
    (``PermissionError``, or the ``/proc`` entry raced away) is conservatively
    treated as a live bitbake process - the lock is left alone rather than
    risk deleting a real build's lock.
    """
    if not proc_tree.pid_alive(pid):
        return False
    cmdline_path = Path(f"/proc/{pid}/cmdline")
    if cmdline_path.exists():
        try:
            raw = cmdline_path.read_bytes()
        except OSError:
            return True
        cmdline = raw.replace(b"\x00", b" ").decode(errors="replace")
        return "bitbake" in cmdline.lower()
    return True


def _lock_holder_has_activity(build_dir: Path) -> bool:
    """True when the lock holder's process tree has activity beyond a bare idle server.

    bitbake's cookerdaemon can persist after a build finishes (a nonzero
    ``BB_SERVER_TIMEOUT``, or stress-parse's persistent-server mode) so later
    invocations reconnect instead of re-spawning - a documented happy path.
    A bare idle server must NOT trip ``held-locally``, or the very next
    ``bakar build`` on this node would refuse instead of reconnecting.

    Reuses :func:`proc_tree._collect_build_pids`' argv-scan machinery: its
    ``all_pids`` is the argv-matched cooker plus PGID members plus their
    transitive ``/proc``-ppid descendants (workers, clients). More than the
    bare cooker PID itself in that set means genuine worker/client activity.

    Defined here and imported by name into
    :mod:`bakar.steps.kas_graph_capture`. Each importer holds its own binding,
    so patch the module whose code does the lookup: ``kas_lock`` for this
    module's calls, ``kas_graph_capture`` for its ``_wait_for_cooker_idle``.
    """
    procs = proc_tree._collect_build_pids(build_dir, None)
    return len(procs.all_pids) > 1


# An empty or unreadable bitbake.lock beside this host's marker reads as a build
# still starting up (bitbake creates the lock and writes its pid as a separate
# later step) only while the newest run is younger than this.
_EMPTY_LOCK_RECENT_RUN_S = 300.0

# The two files a launch record is made of. A run directory holding neither has
# no record, so the scan passes over it without reading or querying anything.
_LAUNCH_RECORD_FILES = (launch_record._META_FILENAME, launch_record._PID_FILENAME)


def _run_dirs_newest_first(cfg: BuildConfig) -> list[Path]:
    try:
        return sorted((d for d in cfg.runs_dir.iterdir() if d.is_dir()), reverse=True)
    except OSError:
        return []


def _run_id_pid(run_dir: Path) -> int | None:
    """The bakar pid a ``<timestamp>-<pid>`` run directory name ends with."""
    head, sep, tail = run_dir.name.rpartition("-")
    if not sep or len(head) != observability.RUN_ID_TS_LEN or not tail.isdigit():
        return None
    pid = int(tail)
    return pid if pid > 0 else None


def _has_launch_record(run_dir: Path) -> bool:
    """True when either record file exists, or cannot be ruled out (a stat this process may not make)."""
    for name in _LAUNCH_RECORD_FILES:
        try:
            (run_dir / name).stat()
        except FileNotFoundError, NotADirectoryError:
            continue
        except OSError:
            pass
        return True
    return False


@dataclass(frozen=True)
class _RecordState:
    """A launch record's verdict.

    ``live``: a record whose process group is alive and cmdline-verified.
    ``seed_pgid`` is the recorded group whenever it is alive, verified or not,
    so the argv scan counts its members (an attached client in its own
    session). ``report_pid`` is the host pid to name in a refusal.
    """

    live: bool
    seed_pgid: int | None
    report_pid: int | None


def _launch_record_state(run_dir: Path) -> _RecordState:
    """:class:`_RecordState` for the launch record in ``run_dir``."""
    alive, pgid, cmdline_ok = launch_record.is_build_running(run_dir)
    seed_pgid = pgid if alive and pgid is not None and pgid > 0 else None
    record = launch_record.read_launch_record(run_dir)
    report_pid = seed_pgid or record.pgid or _run_id_pid(run_dir)
    # A live record with no pid anywhere (a sidecar without pgid, a run
    # directory not named by RunLogger) cannot be named; RunLogger and
    # write_launch_record never produce one.
    live = alive and cmdline_ok and report_pid is not None
    return _RecordState(live, seed_pgid, report_pid)


def _proc_comm(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/comm").read_bytes().decode(errors="replace").strip()
    except OSError:
        return ""


def _cooker_provably_idle(build_dir: Path, pid: int, seed_pgid: int | None) -> bool:
    """True only on positive evidence that ``pid`` is this build's idle cooker.

    Requires the pid to be argv-matched to this build directory (under its
    given or resolved path, since a symlinked workspace puts the resolved
    path in bitbake-server's argv) and verified by
    :func:`proc_tree._bitbake_server_pid_verified`, and the scan seeded with
    the launch record's group to find nothing else: no worker, client or other
    child. The one tolerated child is a fork of the cooker that never exec'd
    (identical argv, parent is the cooker) and is not a ``Parser-N`` process:
    that is the hashserv bitbake autostarts under ``BB_HASHSERVE=auto``, which
    lives as long as a warm idle cooker does.
    """
    topdirs = {build_dir}
    with contextlib.suppress(OSError, RuntimeError):
        topdirs.add(build_dir.resolve())
    cooker: set[int] = set()
    others: set[int] = set()
    for topdir in topdirs:
        scan = proc_tree._collect_build_pids(topdir, seed_pgid)
        if pid in scan.cooker and proc_tree._bitbake_server_pid_verified(pid, topdir):
            cooker.add(pid)
        others |= scan.all_pids
    if pid not in cooker:
        return False
    cooker_argv = proc_tree._proc_cmdline(pid)
    for other in others - {pid}:
        forked_service = (
            proc_tree._proc_ppid(other) == pid
            and proc_tree._proc_cmdline(other) == cooker_argv
            and not _proc_comm(other).startswith("Parser")
        )
        if not forked_service:
            return False
    return True


def _scan_launch_records(run_dirs: list[Path]) -> tuple[Path | None, _RecordState]:
    """``(run_dir, state)`` of the newest live launch record in ``run_dirs``, else ``(None, not-live state)``.

    ``run_dirs`` is newest first. Every directory holding a record is read,
    with no age or count window (a live build can sit behind any number of
    newer runs), and the scan stops at the first live one. With no live record
    the returned state carries the newest record's ``seed_pgid``. Never writes.
    """
    newest: _RecordState | None = None
    for run_dir in run_dirs:
        if not _has_launch_record(run_dir):
            continue
        for bad in launch_record.unreadable_launch_files(run_dir):
            lock_gate._say(f"warning: ignoring unreadable launch record {bad}")
        state = _launch_record_state(run_dir)
        if state.live:
            return run_dir, state
        if newest is None:
            newest = state
    return None, _RecordState(live=False, seed_pgid=newest.seed_pgid if newest else None, report_pid=None)


def _empty_lock_starter_pid(cfg: BuildConfig, run_dirs: list[Path]) -> int | None:
    """Pid of the run that is plausibly still creating an empty ``bitbake.lock``, else None.

    Only when the marker names this host and the newest run that is not the
    caller's own (its id does not carry ``os.getpid()``) started within
    :data:`_EMPTY_LOCK_RECENT_RUN_S` and its pid is still alive.
    """
    if lock_gate.read_marker_owner(cfg) != socket.gethostname():
        return None
    own = os.getpid()
    run_dir = next((d for d in run_dirs if _run_id_pid(d) != own), None)
    if run_dir is None:
        return None
    started = observability.run_id_epoch(run_dir.name)
    if started is None or time.time() - started > _EMPTY_LOCK_RECENT_RUN_S:
        return None
    starter = _run_id_pid(run_dir)
    if starter is None or not proc_tree.pid_alive(starter):
        return None
    return starter


def local_build_holder(cfg: BuildConfig) -> int | None:
    """Pid of a live local build holding this build directory, else None.

    Non-mutating probe for destructive callers:
    :func:`lock_gate.lock_mutation_guard` never reports ``held-locally``, so
    this layers an activity probe on top. It fails closed: another process
    inside :func:`lock_marker.lock_owner_marker` is a holder whatever the lock
    and the launch records say (a capture writes no record), a live launch
    record under ``cfg.runs_dir`` is a holder whether or not ``bitbake.lock``
    exists yet (kas writes the record before bitbake creates the lock), and a
    live bitbake pid in the lock is a holder unless the build is provably idle
    (see :func:`_cooker_provably_idle`). A bitbake-server with no child yet
    (task initialisation, sstate availability checks) or with only an attached
    client therefore still counts.

    A lock pid that is not a live bitbake on this host defers to a live launch
    record. An empty or unreadable lock with no live record is a server
    mid-startup only per :func:`_empty_lock_starter_pid`. An absent lock with
    no live record, a warm idle cooker with no launch record, and a dead or
    reused pid with no record return None. Never removes or writes anything.
    """
    holder = lock_marker.other_marker_holder(lock_gate.lock_marker_path(cfg))
    if holder is not None:
        return holder
    build_dir = cfg.bsp_root / cfg.build_dir_name
    lock = build_dir / "bitbake.lock"
    run_dirs = _run_dirs_newest_first(cfg)
    _found, record = _scan_launch_records(run_dirs)
    if not lock.exists():
        return record.report_pid if record.live else None
    pid = proc_tree.read_lock_pid(lock)

    if pid is None:
        if record.live:
            return record.report_pid
        return _empty_lock_starter_pid(cfg, run_dirs)

    if _lock_pid_is_live_bitbake(pid):
        if record.live or not _cooker_provably_idle(build_dir, pid, record.seed_pgid):
            return pid
        return None
    if record.live:
        return record.report_pid
    return None


def _live_launch_refusal(cfg: BuildConfig) -> lock_gate.LockRefusal | None:
    """A ``held-locally`` refusal naming the live build recorded under ``cfg.runs_dir``, else None.

    A live launch record means a build of this workspace is running even when
    its lock does not exist yet (the kas checkout phase). A crashed build
    leaves a record that is not live, so it never blocks recovery.
    """
    run_dir, state = _scan_launch_records(_run_dirs_newest_first(cfg))
    if run_dir is None:
        return None
    return lock_gate.LockRefusal(reason="held-locally", pid=state.report_pid, detail="")


def clear_stale_bitbake_locks(cfg: BuildConfig, *, remove: bool = True) -> lock_gate.LockClearOutcome:
    """Ownership-aware removal of stale bitbake lock and socket files.

    BitBake writes its PID into ``<build>/bitbake.lock`` at startup and
    removes it on clean exit. A crash leaves the lock and both Unix sockets
    (``bitbake.sock``, ``hashserve.sock``) behind, causing the next
    invocation to refuse to start ("bitbake is already running") - but on a
    shared NFS TOPDIR that "stale" lock may belong to a live build on a peer
    fleet node, so ownership is checked BEFORE absence/staleness in every
    branch below (never the reverse):

    1. The ownership marker (:func:`lock_gate.lock_marker_path`) names a
       PEER host -> refuse (``peer-held``); nothing is touched.
    2. The marker names THIS host and ``bitbake.lock`` is absent -> remove
       leftover sockets and this node's own marker.
    3. The marker names THIS host and ``bitbake.lock`` is present -> probe
       the recorded PID: a live bitbake process WITH worker/client activity
       refuses (``held-locally``); a live but IDLE bitbake process (bare
       cookerdaemon) is left alone so bitbake's warm-daemon reconnect keeps
       working; anything else (dead, reused, or the lock is still
       mid-startup) is handled as below.
    4. The marker is absent/garbled, the lock is PRESENT, and the TOPDIR is
       on a shared or unverifiable filesystem -> refuse (``unattributable``).
    5. The marker is absent/garbled, the lock is PRESENT, and the TOPDIR is
       CONFIRMED local -> today's PID probe, file-effect identical to
       before this change, except a live bitbake PID WITH worker/client
       activity now also refuses (``held-locally``) instead of silently
       doing nothing; a live but IDLE bitbake PID (bare cookerdaemon, no
       activity) is left alone so bitbake's warm-daemon reconnect keeps
       working (see :func:`_lock_holder_has_activity`). A dead lock pid with
       a live launch record refuses (``held-locally``), as in row 3.
    6. The marker is absent/garbled, the lock is ABSENT, and the TOPDIR is
       CONFIRMED local -> today's unconditional orphan-socket removal.
    7. The marker is absent/garbled, the lock is ABSENT, and the TOPDIR is
       shared/unverifiable -> nothing is removed (absence never justifies
       deletion on a shared filesystem); any leftover sockets are reported
       informationally via ``note``.

    While another local process holds the marker (:func:`lock_marker.other_marker_holder`)
    every row that would remove something removes nothing instead, without a
    refusal: that process may be a container build whose lock pid reads as dead
    on this host, and bitbake itself arbitrates between two clients.

    ``remove=False`` judges the same rows and removes nothing, for a run that
    must change nothing.
    """
    build_dir = cfg.bsp_root / cfg.build_dir_name
    lock = build_dir / "bitbake.lock"
    sockets = [build_dir / "bitbake.sock", build_dir / "hashserve.sock"]

    marker = lock_gate.lock_marker_path(cfg)

    def _remove_all() -> list[Path]:
        removed = []
        if not remove or lock_marker.other_marker_holder(marker) is not None:
            return removed
        for p in [lock, *sockets]:
            try:
                if p.exists() or p.is_socket():
                    p.unlink(missing_ok=True)
                    removed.append(p)
            except OSError as exc:
                kind = "lock file" if p == lock else "socket"
                raise lock_marker.LockMarkerFileError(p, exc, f"remove the stale bitbake {kind}", subject=kind) from exc
        return removed

    def _remove_own_marker() -> None:
        if not remove:
            return
        with lock_marker.marker_guard(marker):
            if lock_marker.marker_holder_pids(marker):
                return
            try:
                marker.unlink(missing_ok=True)
            except OSError as exc:
                raise lock_marker.LockMarkerFileError(marker, exc, "remove the marker") from exc

    owner = lock_gate.read_marker_owner(cfg)
    local_host = socket.gethostname()

    if owner is not None and owner != local_host:
        # Row 1: foreign marker - touch NOTHING.
        return lock_gate.LockClearOutcome(
            removed=[],
            refusal=lock_gate.LockRefusal(
                reason="peer-held",
                host=owner,
                detail=f"lock marker names {escape(owner)}",
                marker=lock_gate.lock_marker_path(cfg),
            ),
        )

    if owner is not None:
        # owner == local_host.
        if not lock.exists():
            # Row 2.
            live_refusal = _live_launch_refusal(cfg)
            if live_refusal is not None:
                return lock_gate.LockClearOutcome(removed=[], refusal=live_refusal)
            removed = _remove_all()
            _remove_own_marker()
            return lock_gate.LockClearOutcome(removed=removed)
        # Row 3.
        pid = proc_tree.read_lock_pid(lock)
        if pid is None:
            # Lock is mid-startup - this node's own build. Leave it intact.
            return lock_gate.LockClearOutcome(removed=[])
        if _lock_pid_is_live_bitbake(pid):
            if _lock_holder_has_activity(build_dir):
                return lock_gate.LockClearOutcome(
                    removed=[], refusal=lock_gate.LockRefusal(reason="held-locally", pid=pid)
                )
            # Live but idle (bare cookerdaemon, no worker/client activity) - the
            # server still owns this lock; leave it for bitbake's reconnect.
            return lock_gate.LockClearOutcome(removed=[])
        live_refusal = _live_launch_refusal(cfg)
        if live_refusal is not None:
            return lock_gate.LockClearOutcome(removed=[], refusal=live_refusal)
        removed = _remove_all()
        _remove_own_marker()
        return lock_gate.LockClearOutcome(removed=removed)

    # owner is None: marker absent or garbled.
    nfs = mounts.is_path_on_nfs(build_dir)
    shared_or_unknown = nfs is not False  # True (nfs) or None (unverifiable) both fail closed.

    if lock.exists():
        if shared_or_unknown:
            # Row 4.
            return lock_gate.LockClearOutcome(
                removed=[],
                refusal=lock_gate.LockRefusal(
                    reason="unattributable",
                    detail="lock present, no reliable owner, shared/unverifiable filesystem",
                    marker=lock_gate.lock_marker_path(cfg),
                ),
            )
        # Row 5: confirmed-local, today's probe.
        pid = proc_tree.read_lock_pid(lock)
        if pid is None:
            # Mid-startup lock on a confirmed-local fs - leave it intact.
            return lock_gate.LockClearOutcome(removed=[])
        if _lock_pid_is_live_bitbake(pid):
            if _lock_holder_has_activity(build_dir):
                return lock_gate.LockClearOutcome(
                    removed=[], refusal=lock_gate.LockRefusal(reason="held-locally", pid=pid)
                )
            # Live but idle (bare cookerdaemon, no worker/client activity) - the
            # server still owns this lock; leave it for bitbake's reconnect.
            return lock_gate.LockClearOutcome(removed=[])
        live_refusal = _live_launch_refusal(cfg)
        if live_refusal is not None:
            return lock_gate.LockClearOutcome(removed=[], refusal=live_refusal)
        removed = _remove_all()
        return lock_gate.LockClearOutcome(removed=removed)

    if not shared_or_unknown:
        # Row 6: confirmed-local, lock absent - today's unconditional orphan-socket removal.
        removed = _remove_all()
        return lock_gate.LockClearOutcome(removed=removed)

    # Row 7: shared/unverifiable, lock absent - absence never justifies deletion here.
    leftover = [p for p in sockets if p.exists() or p.is_socket()]
    note = (
        f"leftover sockets present but not removed (shared/unverifiable filesystem): "
        f"{', '.join(str(p) for p in leftover)}"
        if leftover
        else ""
    )
    return lock_gate.LockClearOutcome(removed=[], note=note)


def _lock_refusal_message(refusal: lock_gate.LockRefusal) -> str:
    """Human-readable description of a lock refusal.

    Plain text with control characters stripped: a Rich print site has to escape it.
    """
    hint = f" {lock_gate.manual_clear_hint(refusal.marker)}" if refusal.marker is not None else ""
    if refusal.reason == "peer-held":
        host = refusal.host or "another host"
        message = f"bitbake lock held by peer host {host}; refusing to start.{hint}"
    elif refusal.reason == "held-locally":
        pid = refusal.pid if refusal.pid is not None else "unknown"
        where = f" ({refusal.detail})" if refusal.detail else ""
        message = f"bitbake lock held locally by live process pid {pid}{where}; refusing to start"
    elif refusal.reason == "unattributable":
        message = (
            f"bitbake lock present with no reliable owner on a shared/unverifiable filesystem; refusing to start.{hint}"
        )
    else:
        message = f"bitbake lock refusal ({refusal.reason}): {refusal.detail or refusal.reason}"
    return strip_control(message)


@dataclass(frozen=True)
class GateVerdict:
    """Outcome of the removal gate: whether a build still holds a build directory.

    ``kind`` is ``clear`` (nothing holds it), ``warn`` (the lock cannot be
    attributed and no local build was found, so a caller may proceed after
    saying so), ``peer-held`` or ``held-locally`` (both refuse). The text
    pieces are already :func:`bakar.fmt.neutralize`d: ``label`` is the plain
    one-line cause, ``refusal`` the text that follows it in a refusal message,
    ``warning`` the whole warning line. ``reason`` and ``detail`` carry the
    guard's own refusal for logs.
    """

    kind: str
    pid: int | None = None
    label: str = ""
    refusal: str = ""
    warning: str = ""
    reason: str = ""
    detail: str = ""

    @property
    def refuses(self) -> bool:
        return self.kind in ("peer-held", "held-locally")


def removal_gate_verdict(cfg: BuildConfig) -> GateVerdict:
    """Decide whether anything may be removed from ``cfg``'s build directory.

    The single non-exiting core shared by the command layer's removal gate and
    stress-parse's per-iteration gate. :func:`lock_gate.lock_mutation_guard`
    never reports a build running on THIS node, so every non-peer verdict also
    consults :func:`local_build_holder`. An ``unattributable`` or
    ``shared-inaction`` verdict is re-read once after ``_MARKER_REREAD_DELAY_S``
    so a single failed or torn marker read cannot pass for "no owner".
    """
    refusal = lock_gate.lock_mutation_guard(cfg)
    if refusal is not None and refusal.reason in ("unattributable", "shared-inaction"):
        time.sleep(lock_marker._MARKER_REREAD_DELAY_S)
        refusal = lock_gate.lock_mutation_guard(cfg)
    reason = refusal.reason if refusal is not None else ""
    detail = refusal.detail if refusal is not None and refusal.detail else ""
    if refusal is not None and refusal.reason == "peer-held":
        host = neutralize(refusal.host) if refusal.host else "another host"
        marker = refusal.marker if refusal.marker is not None else lock_gate.lock_marker_path(cfg)
        return GateVerdict(
            kind="peer-held",
            label=f"build owned by {host}",
            refusal=f" (marker {neutralize(marker)}). {neutralize(lock_gate.manual_clear_hint(marker))}",
            reason=reason,
            detail=detail,
        )
    pid = local_build_holder(cfg)
    if pid is not None:
        marker = lock_gate.lock_marker_path(cfg)
        hint = f" {neutralize(lock_gate.manual_clear_hint(marker))}" if marker.exists() else ""
        # `bakar stop` signals only a recorded launch; a capture, prefetch or `shell -c` writes none.
        recorded = any(_launch_record_state(d).live for d in _run_dirs_newest_first(cfg) if _has_launch_record(d))
        advice = (
            "Run `bakar stop` first."
            if recorded
            else "Wait for it to finish or interrupt it; `bakar stop` cannot stop it."
        )
        return GateVerdict(
            kind="held-locally",
            pid=pid,
            label=f"a local build is running (pid {pid})",
            refusal=f". {advice}{hint}",
            reason=reason,
            detail=detail,
        )
    if refusal is not None and refusal.reason in ("unattributable", "shared-inaction"):
        marker = refusal.marker if refusal.marker is not None else lock_gate.lock_marker_path(cfg)
        return GateVerdict(
            kind="warn",
            label="cannot attribute the build lock",
            warning=f"cannot attribute the build lock (marker {neutralize(marker)})",
            reason=reason,
            detail=detail,
        )
    return GateVerdict(kind="clear", reason=reason, detail=detail)
