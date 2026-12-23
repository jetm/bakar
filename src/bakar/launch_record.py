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

import json
import os
import socket
from dataclasses import dataclass, field
from pathlib import Path

from bakar.atomic_write import atomic_write_text

_PID_FILENAME = "build.pid"
_META_FILENAME = "build.meta.json"
_PID_MAX = 2**31 - 1
_HOST_MODE = "host"
_UNKNOWN_MODE = "unknown"
_LEADER_KAS = "kas"
_LEADER_BITBAKE = "bitbake"


def write_pid(run_dir: Path, pgid: int) -> None:
    """Write ``pgid`` as a single decimal line to ``run_dir/build.pid``."""
    atomic_write_text(run_dir / _PID_FILENAME, f"{pgid}\n")


def remove_pid(run_dir: Path) -> None:
    """Remove ``run_dir/build.pid`` and ``build.meta.json``; no-op if absent."""
    (run_dir / _PID_FILENAME).unlink(missing_ok=True)
    (run_dir / _META_FILENAME).unlink(missing_ok=True)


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
    """

    pgid: int | None
    mode: str
    leader: str = _LEADER_KAS
    host: str | None = field(default=None, compare=False)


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
        "host": socket.gethostname(),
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
    host = obj.get("host")
    return LaunchRecord(
        host=host if isinstance(host, str) else None,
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
