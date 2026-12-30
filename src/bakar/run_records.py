"""Readers for a run directory's records, and the control files beside them.

``bakar.observability.RunLogger`` writes ``events.jsonl``; this module reads it
back, and owns the stop-request record that ``bakar stop`` writes next to it.
"""

from __future__ import annotations

import contextlib
import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bakar import launch_record, proc_tree

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class RunEventStats:
    """Out-parameter recording how many ``events.jsonl`` lines failed to parse.

    The readers below skip an unparseable line so an interrupted build - whose
    log ends in a half-written record - still reads back from its intact
    prefix. The cost of skipping is that a wholly corrupt log looks exactly
    like an empty one. A caller that needs to tell those apart passes an
    instance here and reads ``skipped`` afterwards.
    """

    skipped: int = 0


def iter_run_events(
    events_path: Path,
    *,
    stats: RunEventStats | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield every parsed record in ``events.jsonl``, in file order.

    A line that is not a JSON object is skipped and reading continues with the
    remainder; pass ``stats`` to learn how many were dropped. A missing file
    yields nothing, which is not a skip - there were no lines to drop.
    """
    if not events_path.is_file():
        return
    # errors="replace" because a build killed mid-write can leave a partial
    # UTF-8 sequence at EOF; that must degrade to one unparseable line rather
    # than making the whole intact prefix unreadable.
    with events_path.open(encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                if stats is not None:
                    stats.skipped += 1
                continue
            if not isinstance(rec, dict):
                if stats is not None:
                    stats.skipped += 1
                continue
            yield rec


def last_run_event(
    events_path: Path,
    predicate: Callable[[dict[str, Any]], bool],
    *,
    stats: RunEventStats | None = None,
) -> dict[str, Any] | None:
    """Return the last record in ``events.jsonl`` satisfying ``predicate``.

    Shares :func:`iter_run_events`' skip policy, including ``stats``.
    """
    last: dict[str, Any] | None = None
    for rec in iter_run_events(events_path, stats=stats):
        if predicate(rec):
            last = rec
    return last


def _recorded_path(value: object) -> Path | None:
    if not isinstance(value, str) or not value:
        return None
    path = Path(value)
    return path if path.is_absolute() else None


def last_build_paths(run_dir: Path) -> tuple[Path | None, Path | None]:
    """Return ``(tmpdir, sstate_dir)`` from the run's last ``build_paths`` event.

    A value that is not a non-empty absolute path string reads back as None, and
    a missing ``events.jsonl`` or a run that never recorded the event gives
    ``(None, None)``.
    """
    rec = last_run_event(run_dir / "events.jsonl", lambda r: r.get("event") == "build_paths")
    if rec is None:
        return None, None
    return _recorded_path(rec.get("tmpdir")), _recorded_path(rec.get("sstate_dir"))


def last_build_config(run_dir: Path) -> dict[str, object] | None:
    """Return the run's last ``build_config`` event as a dict, or None.

    The dict carries ``family``, ``machine``, ``mode`` and ``work_mount``.
    ``work_mount`` is None unless it is a non-empty absolute path string. A
    missing ``events.jsonl`` or a run that never recorded the event gives None.
    """
    rec = last_run_event(run_dir / "events.jsonl", lambda r: r.get("event") == "build_config")
    if rec is None:
        return None
    return {
        "family": rec.get("family"),
        "machine": rec.get("machine"),
        "mode": rec.get("mode"),
        "work_mount": _recorded_path(rec.get("work_mount")),
    }


def last_feed_ready(run_dir: Path) -> dict[str, object] | None:
    """Return the run's last ``feed_ready`` event as a dict, or None.

    The dict carries ``recipes`` (a non-empty list of non-empty strings) and
    ``codename`` (None unless a string). A missing ``events.jsonl``, a run
    that never recorded the event, or a latest event whose ``recipes`` is
    malformed gives None.
    """
    rec = last_run_event(run_dir / "events.jsonl", lambda r: r.get("event") == "feed_ready")
    if rec is None:
        return None
    recipes = rec.get("recipes")
    if not isinstance(recipes, list) or not recipes or not all(isinstance(r, str) and r for r in recipes):
        return None
    codename = rec.get("codename")
    return {"recipes": list(recipes), "codename": codename if isinstance(codename, str) else None}


STOP_REQUEST_FILENAME = "stop-request.json"
STOP_REQUEST_BY = "bakar stop"
STOPPED_STEP = "stopped"
STOPPED_ERROR = "stopped by bakar stop"


def write_stop_request(run_dir: Path, *, force: bool = False) -> bool:
    """Record that ``bakar stop`` is about to signal this run's build.

    The record goes into its own file, never ``events.jsonl``, which only the
    running ``RunLogger`` appends to. The write is a temp file plus
    ``os.replace`` so a reader never sees a partial record. Returns False
    without raising when ``run_dir`` is not a directory or any OSError occurs.
    """
    if not run_dir.is_dir():
        return False
    record = {"requested_at": _utc_now_iso(), "by": STOP_REQUEST_BY, "force": force}
    tmp = run_dir / f".stop-request.{os.getpid()}.tmp"
    try:
        tmp.write_text(json.dumps(record) + "\n")
        os.replace(tmp, run_dir / STOP_REQUEST_FILENAME)
    except OSError:
        # On a read-only mount the unlink fails too, even for a file never made.
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        return False
    return True


def read_stop_request(run_dir: Path) -> dict | None:
    """Return the run's stop-request record, or None when absent or unusable."""
    try:
        data = json.loads((run_dir / STOP_REQUEST_FILENAME).read_text())
    except OSError, ValueError:
        return None
    return data if isinstance(data, dict) else None


def terminal_exit_code(run_dir: Path) -> int | None:
    """The exit code of the run's last ``run_end`` or ``run_error`` event.

    None when there is no such event, or its ``exit_code`` is absent, not an integer or a boolean.
    """
    rec = last_run_event(run_dir / "events.jsonl", lambda r: r.get("event") in ("run_end", "run_error"))
    if rec is None:
        return None
    code = rec.get("exit_code")
    # bool is an int subclass; a boolean is not a recorded exit status.
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    return None


def _record_epoch(rec: dict[str, Any]) -> float | None:
    """Epoch seconds of a record's ISO-8601 ``ts``, or None when it does not parse."""
    ts = rec.get("ts")
    if not isinstance(ts, str):
        return None
    try:
        parsed = datetime.fromisoformat(ts)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def run_ended_at(run_dir: Path) -> float | None:
    """Epoch seconds of the run's last ``run_end`` or ``run_error`` record.

    None when the log holds no such record or that record's ``ts`` does not parse.
    """
    rec = last_run_event(run_dir / "events.jsonl", lambda r: r.get("event") in ("run_end", "run_error"))
    return None if rec is None else _record_epoch(rec)


def last_record_at(run_dir: Path) -> float | None:
    """Epoch seconds of the last record in ``events.jsonl`` whose ``ts`` parses."""
    last: float | None = None
    for rec in iter_run_events(run_dir / "events.jsonl"):
        epoch = _record_epoch(rec)
        if epoch is not None:
            last = epoch
    return last


def frontend_pid(run_id: str) -> int | None:
    """The front-end pid a run id embeds: the integer after its last hyphen."""
    tail = run_id.rsplit("-", 1)[-1]
    return int(tail) if tail.isdecimal() and "-" in run_id else None


def _run_id_epoch(run_id: str) -> float | None:
    """Epoch seconds of a run id's UTC timestamp, or None when it does not parse.

    ``bakar.observability`` owns the format but imports this module.
    """
    try:
        return datetime.strptime(run_id[:15], "%Y%m%d-%H%M%S").replace(tzinfo=UTC).timestamp()
    except ValueError:
        return None


# The run id and the kernel's boot time are both cut to whole seconds, and the
# front end takes its run id right after it starts.
_START_SLACK_S = 5.0


def _started_after_run(pid: int, run_id: str) -> bool:
    """True when process ``pid`` started after ``run_id`` was taken, so it cannot be that run."""
    taken = _run_id_epoch(run_id)
    started = proc_tree._proc_started(pid)
    return taken is not None and started is not None and started > taken + _START_SLACK_S


def frontend_alive(run_dir: Path) -> bool:
    """True while the run's front-end process is alive and is a bakar process.

    A later process can have got the pid. The cmdline check rejects one that is
    not bakar. The identity in the launch record rejects another bakar; without
    one (an older bakar wrote the record, or the build step is not running) a
    process that started after the run id was taken is rejected. The calling
    process's own pid never counts: it is not that run's front end, and in a
    container every bakar can be pid 1.
    """
    pid = frontend_pid(run_dir.name)
    if pid is None or pid <= 0 or pid == os.getpid():
        return False
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    if b"bakar" not in cmdline:
        return False
    verdict = launch_record.frontend_identity_matches(run_dir, pid)
    return not _started_after_run(pid, run_dir.name) if verdict is None else verdict


def step_fail_text(rec: dict) -> str | None:
    """Return the failure text of a ``step_fail`` record, preferring ``error``."""
    for key in ("error", "reason"):
        value = rec.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def run_error_failure(rec: dict) -> tuple[str, str | None] | None:
    """Return ``(error_type, error_text)`` of a ``run_error`` record, or None without a type."""
    error_type = rec.get("error_type")
    if not isinstance(error_type, str) or not error_type:
        return None
    text = rec.get("error")
    return error_type, text if isinstance(text, str) and text else None
