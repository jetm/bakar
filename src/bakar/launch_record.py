"""The launch record a build leaves in its run dir.

``bakar build`` launches kas via ``subprocess.Popen`` with
``start_new_session=True``, so the kas process leads a new process
group. This module persists that PGID to a ``build.pid`` file in the run dir,
with a ``build.meta.json`` sidecar beside it, so a separate ``bakar stop``
invocation can target the build precisely instead of brute-forcing a ``pkill``
that risks hitting other workspaces' daemons.

Mirrors the procfs/PID-liveness pattern in :mod:`bakar.hashserv`: liveness via
``os.kill(pgid, 0)``, identity via a ``/proc/<pgid>/cmdline`` check whose rule
the launch record's ``leader`` picks.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import socket
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from bakar import proc_tree
from bakar.atomic_write import atomic_write_text

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable

_PID_FILENAME = "build.pid"
_META_FILENAME = "build.meta.json"
_FRONTEND_FILENAME = "frontend.json"
_PID_MAX = 2**31 - 1
_HOST_MODE = "host"
_UNKNOWN_MODE = "unknown"
_LEADER_KAS = "kas"
_LEADER_BITBAKE = "bitbake"


def write_pid(run_dir: Path, pgid: int) -> None:
    """Write ``pgid`` as a single decimal line to ``run_dir/build.pid``."""
    atomic_write_text(run_dir / _PID_FILENAME, f"{pgid}\n")


@contextlib.contextmanager
def _record_lock(run_dir: Path) -> Generator[None]:
    """Serialize a merge into the sidecar with other merges and with its removal.

    The launcher and a ``bakar stop`` in another process both do these. The lock
    is taken on the directory itself, so it leaves no file behind. A file system
    that cannot lock a directory (NFS) runs the block without the lock.
    """
    try:
        fd = os.open(run_dir, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        yield
        return
    try:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def remove_pid(run_dir: Path) -> OSError | None:
    """Remove ``run_dir/build.pid`` and ``build.meta.json``; no-op if absent.

    Never raises ``OSError``: the first failure is returned, after both files
    were tried, so a read-only run directory does not turn a finished stop or
    build into a traceback.
    """
    failure: OSError | None = None
    with _record_lock(run_dir):
        for name in (_PID_FILENAME, _META_FILENAME):
            try:
                (run_dir / name).unlink(missing_ok=True)
            except OSError as exc:
                failure = failure or exc
    return failure


@dataclass(frozen=True)
class LaunchRecord:
    """Describes how a build was launched, for ``bakar stop`` to target it.

    ``mode`` is ``"host"`` for a build ``bakar stop`` can target, else
    ``"unknown"``: a legacy pidfile, a malformed sidecar, or a record naming a
    removed launch mode all read as unknown and have no stop path. ``pgid`` is
    the recorded process-group id, or ``None`` for a missing run. ``leader`` is
    the kind of process that leads the group, ``"kas"`` or ``"bitbake"``; a
    record naming neither reads as ``"kas"``. ``host`` is the name of the host
    that launched the build, or ``None`` when the record holds none.

    ``boot_id`` and ``leader_start`` (clock ticks since boot) tell the recorded
    group leader from a later process with the same number; both are ``None`` in
    a record an older bakar wrote. ``procs`` maps the pid of each process
    :func:`record_procs` added to its start ticks. ``frontend_pid`` and
    ``frontend_start`` name the bakar process that wrote the record; both are
    ``None`` in an older record.
    """

    pgid: int | None
    mode: str
    leader: str = _LEADER_KAS
    host: str | None = field(default=None, compare=False)
    boot_id: str | None = field(default=None, compare=False)
    leader_start: int | None = field(default=None, compare=False)
    procs: dict[int, int] = field(default_factory=dict, compare=False)
    frontend_pid: int | None = field(default=None, compare=False)
    frontend_start: int | None = field(default=None, compare=False)


def write_launch_record(
    run_dir: Path,
    *,
    pgid: int,
    mode: str,
    leader: str = _LEADER_KAS,
) -> None:
    """Write the ``build.meta.json`` sidecar and the ``build.pid`` back-compat file.

    The JSON sidecar records ``pgid``/``mode``/``leader`` so ``bakar stop`` can
    target the build, and the boot id and the leader's start time so a later
    process that got the same number is not taken for it. The calling process is
    recorded the same way, as the run's front end. Call it before the
    leader is reaped, or its start time cannot be read. ``write_pid`` is still
    called so a ``build.pid`` holding the PGID exists for back-compat with
    tooling that only knows about the pidfile.
    """
    frontend = os.getpid()
    payload = {
        "pgid": pgid,
        "mode": mode,
        "leader": leader,
        "host": socket.gethostname(),
        "boot_id": proc_tree.boot_id(),
        "leader_start": proc_tree.proc_start_ticks(pgid),
        "frontend_pid": frontend,
        "frontend_start": proc_tree.proc_start_ticks(frontend),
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


def _load_meta(run_dir: Path) -> dict | None:
    """The sidecar's JSON object, or ``None`` when it is missing or unparseable."""
    try:
        raw = _read_lenient(run_dir / _META_FILENAME)
        obj = json.loads(raw)
    except OSError, ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _parse_meta(run_dir: Path) -> LaunchRecord | None:
    """The sidecar's record, or ``None`` when it is missing or unparseable."""
    obj = _load_meta(run_dir)
    return None if obj is None else _record_from(obj)


def _record_from(obj: dict) -> LaunchRecord:
    """Build the record from the sidecar's object; a field of the wrong type reads as absent."""
    mode = obj.get("mode")
    host = obj.get("host")
    boot = obj.get("boot_id")
    return LaunchRecord(
        host=host if isinstance(host, str) else None,
        pgid=_int_or_none(obj.get("pgid")),
        mode=mode if mode == _HOST_MODE else _UNKNOWN_MODE,
        leader=_LEADER_BITBAKE if obj.get("leader") == _LEADER_BITBAKE else _LEADER_KAS,
        boot_id=boot if isinstance(boot, str) else None,
        leader_start=_int_or_none(obj.get("leader_start")),
        procs=_procs_from(obj.get("procs")),
        frontend_pid=_int_or_none(obj.get("frontend_pid")),
        frontend_start=_int_or_none(obj.get("frontend_start")),
    )


def _int_or_none(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _procs_from(value: object) -> dict[int, int]:
    """``pid -> start`` of the well-formed entries of the sidecar's ``procs`` list."""
    procs: dict[int, int] = {}
    for entry in value if isinstance(value, list) else []:
        if not isinstance(entry, dict):
            continue
        pid, start = _int_or_none(entry.get("pid")), _int_or_none(entry.get("start"))
        if pid is not None and 0 < pid <= _PID_MAX and start is not None:
            procs[pid] = start
    return procs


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


def is_build_running(run_dir: Path) -> tuple[bool, int | None, bool]:
    """Inspect ``run_dir/build.pid`` and report build-process liveness.

    Returns ``(live, pgid, cmdline_ok)``:

    - ``pgid`` is the recorded process-group id, or ``None`` when the pidfile
      is missing or unparseable.
    - ``live`` is True iff ``os.killpg(pgid, 0)`` confirms the group exists and
      the record does not prove that the number was reused (see
      :func:`leader_identity_matches`).
    - ``cmdline_ok`` is True iff ``/proc/<pgid>/cmdline`` is readable and is the
      kind of process the launch record's ``leader`` names. For ``kas`` any
      null-separated field containing ``kas`` matches. That is a substring test,
      so a still-running build launched by an older bakar also matches; keep it
      a substring test. For ``bitbake`` a field must contain
      ``setup-environment`` or have the exact base name ``bitbake``. It is False
      when the process is dead or the procfs entry is unreadable, and when the
      record holds the leader's start time and the process does not have it.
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

    record = read_launch_record(run_dir)
    verdict = leader_identity_matches(record)
    if verdict is False:
        return (False, pgid, False)
    verified = verdict is True or record.leader_start is None
    return (True, pgid, verified and _leader_matches(pgid, record.leader) is True)


def leader_identity_matches(record: LaunchRecord) -> bool | None:
    """Whether the process at the recorded PGID is the recorded group leader.

    ``False`` proves that the recorded group is gone: its number now belongs to
    another process, or the record is from another boot. ``None`` proves nothing:
    the record holds no identity, or no process has the number, in which case
    members of the group can still be running.
    """
    if record.pgid is None or record.leader_start is None:
        return None
    if record.boot_id != proc_tree.boot_id():
        return False
    start = proc_tree.proc_start_ticks(record.pgid)
    return None if start is None else start == record.leader_start


def write_frontend_identity(run_dir: Path) -> None:
    """Record this process as the run's front end; a failed write loses only the check."""
    pid = os.getpid()
    payload = {"pid": pid, "start": proc_tree.proc_start_ticks(pid), "boot_id": proc_tree.boot_id()}
    with suppress(OSError):
        atomic_write_text(run_dir / _FRONTEND_FILENAME, json.dumps(payload) + "\n")


def frontend_identity_matches(run_dir: Path, pid: int) -> bool | None:
    """Whether the process ``pid`` is the front end that launched this run's build.

    ``False`` proves that it is not: the process that was recorded with this
    number has ended, or the record is from another boot. ``None`` proves
    nothing: no record holds an identity for ``pid``.
    """
    record = read_launch_record(run_dir)
    recorded_pid, start, recorded_boot = record.frontend_pid, record.frontend_start, record.boot_id
    if recorded_pid != pid or start is None or recorded_boot is None:
        # No build child is running: the identity taken when the run started.
        try:
            obj = json.loads((run_dir / _FRONTEND_FILENAME).read_text())
            recorded_pid, start, recorded_boot = obj["pid"], obj["start"], obj["boot_id"]
        except OSError, ValueError, KeyError, TypeError:
            return None
        if recorded_pid != pid or start is None or recorded_boot is None:
            return None
    boot = proc_tree.boot_id()
    if boot is None:
        return None
    return recorded_boot == boot and proc_tree.proc_start_ticks(pid) == start


def record_procs(run_dir: Path, pids: Iterable[int]) -> bool:
    """Add the identities (pid and start ticks) of ``pids`` to the sidecar.

    Call it only while each pid is known to be this build's. A pid that is
    already gone is left out, and a recorded pid with another start time is
    replaced, because the process recorded before has ended. Nothing is written
    when nothing changes, so a poll loop may call it on every turn.

    Returns False, and writes nothing, when there is no usable sidecar, when it
    names no boot (an older bakar wrote it), when it names another host or boot,
    or when the write fails. Never raises ``OSError``.
    """
    with _record_lock(run_dir):
        obj = _load_meta(run_dir)
        if obj is None:
            return False
        record = _record_from(obj)
        if not _is_this_boot(record):
            return False
        seen = {pid: start for pid in pids if (start := proc_tree.proc_start_ticks(pid)) is not None}
        merged = record.procs | seen
        if merged == record.procs:
            return True
        obj["procs"] = [{"pid": pid, "start": start} for pid, start in sorted(merged.items())]
        try:
            atomic_write_text(run_dir / _META_FILENAME, json.dumps(obj) + "\n")
        except OSError:
            return False
        return True


def record_servers(run_dir: Path, *, scan: bool = False) -> None:
    """Record the build's bitbake server, once ``bitbake.lock`` names one.

    ``scan`` also looks for servers whose command line names this build
    directory, at the cost of reading all of ``/proc``.

    Records nothing unless the recorded leader still runs: after its death a
    server on the same lock can be a later session's. It must be running after
    the servers were seen, so it is checked last. The leader is not reaped,
    because its number names the process group. Cheap enough for a poll loop,
    and never raises ``OSError``.
    """
    topdir = run_dir.parent.parent
    pids: set[int] = set()
    server = proc_tree._read_bitbake_server_pid(run_dir)
    # The server check accepts an unreadable command line; an identity needs a readable one.
    if (
        server is not None
        and proc_tree._proc_cmdline(server)
        and proc_tree._bitbake_server_pid_verified(server, topdir)
    ):
        pids.add(server)
    if scan:
        pids |= proc_tree._collect_build_pids(topdir, None).cooker
    if not pids:
        return
    record = read_launch_record(run_dir)
    if record.pgid is None or record.leader_start is None or not _is_this_boot(record):
        return
    if proc_tree.identity_alive(record.pgid, record.leader_start):
        record_procs(run_dir, pids)


def live_procs(run_dir: Path) -> list[int]:
    """Return the pids of the recorded processes that still run, sorted.

    Holds only what :func:`record_procs` added, so not the group leader. Empty
    when the record is from another host or boot, or names neither.
    """
    record = read_launch_record(run_dir)
    if not _is_this_boot(record):
        return []
    return sorted(pid for pid, start in record.procs.items() if proc_tree.identity_alive(pid, start))


def _is_this_boot(record: LaunchRecord) -> bool:
    """True when the record's pids and start ticks were taken on this host in this boot."""
    # Both: a container shares the boot id of its host but has its own pids.
    return record.boot_id is not None and record.boot_id == proc_tree.boot_id() and record.host == socket.gethostname()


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
