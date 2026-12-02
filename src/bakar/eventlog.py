"""Host-side reader for bitbake's persisted event log.

bitbake writes a structured event log when ``BB_DEFAULT_EVENTLOG`` is set
(``cooker.py:304`` honors it literally). The log is JSON Lines: most lines
are ``{"class": "bb.build.TaskFailed", "vars": "<base64(pickle(event))>"}``
where the payload is a base64-encoded Python pickle of the bb event object;
one line is ``{"allvariables": {...}}`` (the variable dump).

bakar runs on the host and does NOT bundle bitbake, so the payload cannot be
unpickled the normal way - ``bb.*`` is not importable and version drift between
the writing bitbake and any host ``bb`` would break a naive ``pickle.loads``.

This module decodes each ``vars`` payload with a restricted
:class:`pickle.Unpickler` whose :meth:`find_class` returns an inert stub class.
The stub accepts arbitrary constructor args and arbitrary attribute assignment,
capturing the event's instance ``__dict__`` without ever importing ``bb``.
Fields are then extracted by name with ``getattr`` fallbacks, so unknown event
classes degrade to "skipped" and a renamed field degrades to ``None`` rather
than raising. The ``bb`` package is never imported; no bitbake dependency
is added.

:func:`normalize` reads a raw log path and returns the normalized artifact dict
matching the ``bitbake-events.json`` schema (the downstream contract):

    {schema_version, build, host, tasks, setscene, failures, psi, disk}

``host`` (added in schema version 5) records the divisor candidates for a
CPU floor AT CAPTURE TIME, on the build host: ``cpu_count`` plus the build's
own ``bb_number_threads``/``parallel_make``, read from the raw log's
``allvariables`` dump where it carries them and from the environment otherwise.
The floor is computed later, possibly on a different machine, and
a divisor read at analysis time would silently change the answer - analysing a
capture on a bigger box lowers the floor and overstates the saving with nothing
printed. Recording it here is what makes the same capture yield the same floor
anywhere.

``psi`` and ``disk`` (added in schema version 3) carry discrete pressure and
disk-usage events captured from the raw log - ``psi.samples`` from
``PSIEvent`` records, ``disk.samples`` from ``MonitorDiskEvent``/
``DiskUsageSample`` records, and ``disk.full_events`` from ``DiskFull``
records. Both default to empty when the raw log carries none of those
classes.

Absent optional fields are emitted as ``null``/empty, never dropped.
"""

from __future__ import annotations

import base64
import binascii
import copy
import io
import json
import os
import pickle
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable
    from pathlib import Path

# Bumped when the artifact shape changes so downstream consumers
# (build-insights, triage) can detect format drift.
SCHEMA_VERSION = 5

# Environment names carrying the build's own parallelism, most specific first.
# bakar exports the BAKAR_* pair from ``[build]`` config (see
# ``overlays/bakar-tuning-*.yml``, which reads them to set the bitbake vars);
# the bare names cover a build configured outside bakar.
_BB_THREADS_ENV = ("BAKAR_BB_NUMBER_THREADS", "BB_NUMBER_THREADS")
_PARALLEL_MAKE_ENV = ("BAKAR_PARALLEL_MAKE", "PARALLEL_MAKE")

# PARALLEL_MAKE is a make flag string ("-j 16"), not a bare count.
_FIRST_INT = re.compile(r"\d+")

# bitbake event class names (the JSON line's ``class`` field) we recognize.
# Each decoded event is classified by this string, NOT by isinstance - the
# stub is inert and carries no real type identity.
_BUILD_STARTED = "bb.event.BuildStarted"
_BUILD_COMPLETED = "bb.event.BuildCompleted"
_TASK_STARTED = "bb.build.TaskStarted"
_TASK_SUCCEEDED = "bb.build.TaskSucceeded"
_TASK_FAILED = "bb.build.TaskFailed"
_TASK_FAILED_SILENT = "bb.build.TaskFailedSilent"
_RUNQUEUE_TASK_STARTED = "bb.runqueue.runQueueTaskStarted"
_PSI_EVENT = "bb.event.PSIEvent"
_MONITOR_DISK_EVENT = "bb.event.MonitorDiskEvent"
_DISK_USAGE_SAMPLE = "bb.event.DiskUsageSample"
_DISK_FULL = "bb.event.DiskFull"
_METADATA_EVENT = "bb.event.MetadataEvent"
# The literal ``type`` string the cache_classify.bbclass fires on the
# MetadataEvent that classifies a task's cache backend (sccache/ccache/none).
_CACHE_BACKEND_EVENT_TYPE = "bakar-cache-backend"

_TASK_CLASSES = frozenset(
    {
        _TASK_STARTED,
        _TASK_SUCCEEDED,
        _TASK_FAILED,
        _TASK_FAILED_SILENT,
    }
)

# MonitorDiskEvent and DiskUsageSample are both disk-usage snapshots (the
# former from bitbake's periodic disk monitor, the latter a one-off sample);
# both fold into disk["samples"] identically.
_DISK_USAGE_CLASSES = frozenset({_MONITOR_DISK_EVENT, _DISK_USAGE_SAMPLE})

_RECOGNIZED_CLASSES = _TASK_CLASSES | {
    _BUILD_STARTED,
    _BUILD_COMPLETED,
    _RUNQUEUE_TASK_STARTED,
    _PSI_EVENT,
    _MONITOR_DISK_EVENT,
    _DISK_USAGE_SAMPLE,
    _DISK_FULL,
    _METADATA_EVENT,
}


class _EventStub:
    """Inert stand-in for any pickled bitbake event class.

    Accepts arbitrary ``__init__`` args and arbitrary attribute assignment so
    that whatever pickle restores - via ``__init__``, ``__setstate__``, or a
    direct ``instance.__dict__`` update - lands as plain attributes we can read
    with ``getattr``. No real ``bb`` class is ever imported or constructed.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        # Some events are reconstructed via __init__ with positional args we
        # cannot name; stash them so nothing is lost, then absorb kwargs.
        if args:
            object.__setattr__(self, "_stub_args", args)
        for key, value in kwargs.items():
            object.__setattr__(self, key, value)

    def __setstate__(self, state: Any) -> None:
        # Pickle calls this (when present) instead of updating __dict__ directly.
        if isinstance(state, dict):
            for key, value in state.items():
                object.__setattr__(self, key, value)
        else:
            object.__setattr__(self, "_stub_state", state)

    def __setattr__(self, name: str, value: Any) -> None:
        object.__setattr__(self, name, value)

    def __getattr__(self, name: str) -> Any:
        # Any attribute the event did not define reads as None instead of
        # raising AttributeError, so field extraction never crashes.
        return None


class _StubUnpickler(pickle.Unpickler):
    """Unpickler that resolves every class to :class:`_EventStub`."""

    def find_class(self, module: str, name: str) -> type:
        return _EventStub


def _decode_event(payload: str) -> _EventStub | None:
    """Base64-decode and unpickle one ``vars`` payload into a stub.

    Returns ``None`` (rather than raising) on any decode/unpickle failure so a
    single malformed event never aborts the whole log.
    """
    try:
        raw = base64.b64decode(payload)
    except binascii.Error, ValueError:
        return None
    try:
        obj = _StubUnpickler(io.BytesIO(raw)).load()
    except Exception:  # noqa: BLE001 - any pickle error (truncated stream, opcode, version drift) degrades to skip
        return None
    return obj if isinstance(obj, _EventStub) else None


def _first(event: _EventStub, *names: str) -> Any:
    """Return the first non-None attribute among ``names``, else None."""
    for name in names:
        value = getattr(event, name, None)
        if value is not None:
            return value
    return None


def _iter_events(raw_path: Path, on_variables: Callable[[dict[str, Any]], None] | None = None):
    """Yield ``(class_name, event_stub)`` for each recognized event line.

    Skips the ``{"allvariables": ...}`` line, lines whose class is
    unrecognized, lines that fail to decode, and a truncated/malformed
    trailing line - none of these raise.

    ``on_variables``, when supplied, is handed the ``allvariables`` dump as it
    goes past. The dump is still skipped as an event; this hook exists so a
    caller that needs a build variable (:func:`_host_block` needs the build's
    own parallelism) gets it from the pass already reading the file rather than
    opening a multi-hundred-megabyte log a second time.
    """
    # errors="replace": a non-UTF-8 or truncated-mid-multibyte log (aborted or
    # concurrent build) must not raise UnicodeDecodeError during line iteration,
    # which would escape the per-line guard in _decode_line and crash the caller.
    with raw_path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            decoded = _recognized_line(raw_line, on_variables)
            if decoded is not None:
                yield decoded


def _recognized_line(raw_line: str, on_variables: Callable[[dict[str, Any]], None] | None = None):
    """Decode one raw log line into ``(class_name, event)`` or ``None``.

    The per-line half of :func:`_iter_events`, shared with
    :class:`IncrementalEventLog` so the batch and incremental readers agree on
    which lines count.
    """
    line = raw_line.strip()
    if not line:
        return None
    # Filter by class before decoding the payload so unrecognized lines
    # never reach _decode_event.
    try:
        record = json.loads(line)
    except json.JSONDecodeError, ValueError:
        return None
    if not isinstance(record, dict):
        return None
    if "allvariables" in record:
        dump = record["allvariables"]
        if on_variables is not None and isinstance(dump, dict):
            on_variables(dump)
        return None
    if record.get("class") not in _RECOGNIZED_CLASSES:
        return None
    return _decode_record(record)


def _decode_line(line: str) -> tuple[str, _EventStub] | None:
    """Decode one stripped JSONL line into ``(class_name, event)`` or ``None``.

    Applies the same per-line guards as :func:`_iter_events` (skip blanks, bad
    JSON, non-dict records, the ``allvariables`` dump, and records missing a
    str ``class``/``vars``), but does NOT filter on ``_RECOGNIZED_CLASSES`` -
    the live feed needs ``bb.event.ParseProgress``/``bb.event.CacheLoadProgress``
    too. Returns ``None`` for any line that should be skipped.
    """
    if not line:
        return None
    try:
        record = json.loads(line)
    except json.JSONDecodeError, ValueError:
        return None
    return _decode_record(record)


def _decode_record(record: Any) -> tuple[str, _EventStub] | None:
    """Decode one already-parsed JSONL record into ``(class_name, event)`` or ``None``.

    Applies the same per-record guards as :func:`_decode_line` (skip non-dict
    records, the ``allvariables`` dump, and records missing a str
    ``class``/``vars``) but takes the parsed dict directly, so a caller that
    already ran ``json.loads`` (e.g. :func:`_iter_events`, which class-filters on
    the parsed record) does not decode the same line twice. Does NOT filter on
    ``_RECOGNIZED_CLASSES``. Returns ``None`` for any record that should be skipped.
    """
    if not isinstance(record, dict) or "allvariables" in record:
        return None
    class_name = record.get("class")
    payload = record.get("vars")
    if not isinstance(class_name, str) or not isinstance(payload, str):
        return None
    event = _decode_event(payload)
    if event is None:
        return None
    return class_name, event


def tail_events(path: Path, stop_event: threading.Event):
    """Follow a growing bitbake event log and yield decoded events as they land.

    A streaming counterpart to :func:`_iter_events` for the live build display.
    It waits (short poll) for ``path`` to appear when absent at start, yields
    every pre-existing event, then keeps following the file: on EOF it sleeps
    briefly and re-checks, yielding each newly-appended line. Unlike the batch
    path it yields *every* line that decodes regardless of class (the live feed
    needs ``ParseProgress``/``CacheLoadProgress``, which are not in
    ``_RECOGNIZED_CLASSES``); only the ``allvariables`` dump and undecodable
    lines are skipped.

    Only newline-terminated lines are processed: a partial trailing line (the
    writer mid-append) is buffered and re-read once complete, mirroring
    ``normalize``'s truncation tolerance. The reader stops once ``stop_event``
    is set, draining any remaining complete lines first; if the stop fires
    before the file is ever created, it returns without yielding. No ``bb``
    module is imported.
    """
    while not path.is_file():
        if stop_event.wait(0.2):
            return

    with path.open("r", encoding="utf-8", errors="replace") as fh:
        while True:
            offset = fh.tell()
            chunk = fh.readline()
            if chunk.endswith("\n"):
                decoded = _decode_line(chunk.strip())
                if decoded is not None:
                    yield decoded
                continue
            # Either EOF or a partial trailing line still being written.
            # Rewind so the incomplete line is re-read once it completes.
            fh.seek(offset)
            if stop_event.is_set():
                return
            stop_event.wait(0.2)


def _task_key(event: _EventStub) -> tuple[Any, Any]:
    recipe = _first(event, "_package")
    task = _first(event, "_task", "taskname")
    return recipe, task


def _positive_int(raw: Any) -> int | None:
    """First integer in ``raw``, when it is positive, else ``None``.

    ``PARALLEL_MAKE`` is a make flag string (``"-j 16"``), not a bare count, so
    the digits have to be dug out. An unset, empty, or unparseable value returns
    ``None`` rather than a guess: a wrong divisor is worse than an absent one,
    because absent degrades with a note and wrong prints a floor nobody can
    check.
    """
    if not isinstance(raw, str) or not raw:
        return None
    match = _FIRST_INT.search(raw)
    if match is None:
        return None
    value = int(match.group())
    return value if value > 0 else None


#: The only variables the ``allvariables`` dump is read for. Retaining the whole
#: dump would hold every bitbake variable - each with its per-variable assignment
#: ``history`` list - live for the duration of :func:`normalize`, over a log the
#: docstring above calls multi-hundred-megabyte. Two scalars is what the host
#: block needs.
_WANTED_VARIABLES = frozenset(_BB_THREADS_ENV + _PARALLEL_MAKE_ENV)


def _dump_scalar(raw: Any) -> Any:
    """Unwrap one entry of bitbake's ``allvariables`` dump to its value.

    ``cooker.getAllKeysWithFlags`` maps each variable to a DICT - ``{"v": "16",
    "history": [...], ...}`` - not to the bare string (``bb/ui/eventreplay.py``
    reads ``variable['v']``). Reading the mapping as if it were the value makes
    both parallelism knobs ``None`` on every real build while a hand-written
    string fixture keeps passing.
    """
    return raw.get("v") if isinstance(raw, dict) else raw


def _keep_wanted_variables(dump: dict[str, Any], into: dict[str, Any]) -> None:
    """Copy only the parallelism knobs out of an ``allvariables`` dump."""
    for name in _WANTED_VARIABLES:
        if name in dump:
            into[name] = _dump_scalar(dump[name])


def _knob(names: tuple[str, ...], variables: dict[str, Any]) -> int | None:
    """Read a parallelism knob from the build's variable dump, then the environment.

    The dump wins because it is the build's OWN value - what bitbake actually
    ran with, whatever set it. The environment is a fallback rather than the
    primary source precisely because ``steps.kas_build._build_env`` builds a
    curated env for the kas subprocess instead of exporting into this process,
    so bakar's own ``os.environ`` carries the ``BAKAR_*`` pair only when the
    user exported it by hand.
    """
    for source in (variables, os.environ):
        for name in names:
            value = _positive_int(source.get(name))
            if value is not None:
                return value
    return None


def _host_block(variables: dict[str, Any] | None = None) -> dict[str, Any]:
    """Record this host's CPU-floor divisor candidates at capture time.

    ``cpu_count`` is the divisor the floor uses; the two parallelism knobs are
    recorded beside it so an analysis that disagrees with A4 (that
    ``os.cpu_count()`` is the right divisor) has the alternative already
    captured rather than needing the build re-run. All three are ``None`` when
    unavailable - never substituted from a default.

    ``variables`` holds the parallelism knobs :func:`_keep_wanted_variables`
    lifted out of the raw log's ``allvariables`` dump, already unwrapped to
    their scalar values - not the dump itself.
    """
    return {
        "cpu_count": os.cpu_count(),
        "bb_number_threads": _knob(_BB_THREADS_ENV, variables or {}),
        "parallel_make": _knob(_PARALLEL_MAKE_ENV, variables or {}),
    }


class _NormalizeState:
    """Accumulated :func:`normalize` state, fed one decoded event at a time.

    Owning the per-event fold here lets :func:`normalize` (one pass over a whole
    file) and :class:`IncrementalEventLog` (appends over many polls) share one
    definition of how events become task rows, so the two views cannot drift.
    """

    def __init__(self) -> None:
        self.build: dict[str, Any] = {
            "started": None,
            "completed": None,
            "outcome": "unknown",
            "run_id": None,
            # Runqueue progress from the latest runQueueTaskStarted.stats. tasks_total
            # is the full planned task count (constant once the runqueue is built);
            # tasks_completed/tasks_active track progress. None until the first
            # runQueueTaskStarted is seen (e.g. still parsing).
            "tasks_total": None,
            "tasks_completed": None,
            "tasks_active": None,
        }
        # Keyed by (recipe, task) so a task's start/end events merge into one row.
        self.tasks: dict[tuple[Any, Any], dict[str, Any]] = {}
        self.failures: list[dict[str, Any]] = []
        self.setscene: dict[str, Any] = {"covered": 0, "notcovered": 0, "total": 0}
        self.psi: dict[str, Any] = {"samples": []}
        self.disk: dict[str, Any] = {"samples": [], "full_events": []}
        self.variables: dict[str, Any] = {}
        self.setscene_seen = False
        self.saw_failure = False

    def keep_variables(self, dump: dict[str, Any]) -> None:
        _keep_wanted_variables(dump, self.variables)

    def _task_row(self, event: _EventStub) -> dict[str, Any]:
        key = _task_key(event)
        row = self.tasks.get(key)
        if row is None:
            row = {
                "recipe": _first(event, "_package"),
                "task": _first(event, "_task", "taskname"),
                "outcome": None,
                "started": None,
                "completed": None,
                "pid": None,
                "logfile": None,
                "cache_backend": None,
            }
            self.tasks[key] = row
        return row

    def consume(self, class_name: str, event: _EventStub) -> None:
        build = self.build
        failures = self.failures
        setscene = self.setscene
        psi = self.psi
        disk = self.disk
        _task_row = self._task_row
        if class_name == _BUILD_STARTED:
            build["started"] = _first(event, "time", "timestamp")
        elif class_name == _BUILD_COMPLETED:
            build["completed"] = _first(event, "time", "timestamp")
            if build["outcome"] == "unknown":
                build["outcome"] = "failed" if self.saw_failure else "success"
        elif class_name == _TASK_STARTED:
            row = _task_row(event)
            row["started"] = _first(event, "time", "timestamp")
            row["pid"] = _first(event, "pid")
            if row["logfile"] is None:
                row["logfile"] = _first(event, "logfile")
        elif class_name == _METADATA_EVENT and getattr(event, "type", None) == _CACHE_BACKEND_EVENT_TYPE:
            # task 1.2's bbclass fires a MetadataEvent with _package/_task set to
            # the same identity keys TaskStarted uses, so _task_row (via _task_key)
            # merges this into the existing task row. The classification string
            # rides in _localdata; identity is read only from _package/_task.
            row = _task_row(event)
            row["cache_backend"] = _first(event, "_localdata")
        elif class_name == _TASK_SUCCEEDED:
            row = _task_row(event)
            row["outcome"] = "succeeded"
            row["completed"] = _first(event, "time", "timestamp")
        elif class_name == _TASK_FAILED:
            row = _task_row(event)
            row["outcome"] = "failed"
            row["completed"] = _first(event, "time", "timestamp")
            logfile = _first(event, "logfile")
            if logfile is not None:
                row["logfile"] = logfile
            self.saw_failure = True
            failures.append(
                {
                    "recipe": _first(event, "_package"),
                    "task": _first(event, "_task", "taskname"),
                    "logfile": logfile,
                    "errprinted": _first(event, "errprinted"),
                }
            )
        elif class_name == _TASK_FAILED_SILENT:
            # setscene failure: tracked in tasks, NEVER in top-level failures.
            row = _task_row(event)
            row["outcome"] = "failed_silent"
            row["completed"] = _first(event, "time", "timestamp")
            logfile = _first(event, "logfile")
            if logfile is not None:
                row["logfile"] = logfile
        elif class_name == _RUNQUEUE_TASK_STARTED:
            stats = getattr(event, "stats", None)
            # Runqueue progress: total is constant, completed/active climb. Take
            # the latest reading so a mid-build snapshot reflects current state.
            rq_total = _stat(stats, "total")
            if rq_total is not None:
                build["tasks_total"] = rq_total
                build["tasks_completed"] = _stat(stats, "completed") or 0
                build["tasks_active"] = _stat(stats, "active") or 0
            if not self.setscene_seen:
                covered = _stat(stats, "setscene_covered")
                notcovered = _stat(stats, "setscene_notcovered")
                total = _stat(stats, "setscene_total")
                if covered is not None or notcovered is not None or total is not None:
                    setscene["covered"] = covered or 0
                    setscene["notcovered"] = notcovered or 0
                    setscene["total"] = total or 0
                    self.setscene_seen = True
        elif class_name == _PSI_EVENT:
            psi["samples"].append(
                {
                    "time": _first(event, "time", "timestamp"),
                    "cpu": _first(event, "cpu"),
                    "io": _first(event, "io"),
                    "memory": _first(event, "memory"),
                }
            )
        elif class_name in _DISK_USAGE_CLASSES:
            # Real bb.event.MonitorDiskEvent carries one ``disk_usage`` dict
            # (device root path -> a DiskUsageSample with available_bytes/
            # free_bytes/total_bytes) - NOT flat path/used/free/total
            # attributes on the event itself. DiskUsageSample is never fired
            # as its own top-level event in upstream bitbake (it has no
            # Event base class), so the bare-attribute fallback below only
            # guards a hypothetical future standalone emission.
            usage = _first(event, "disk_usage")
            if isinstance(usage, dict):
                for path, sample in usage.items():
                    total = _first(sample, "total_bytes")
                    free = _first(sample, "free_bytes")
                    used = total - free if isinstance(total, (int, float)) and isinstance(free, (int, float)) else None
                    disk["samples"].append(
                        {
                            "path": path,
                            "used": used,
                            "free": free,
                            "total": total,
                        }
                    )
            else:
                disk["samples"].append(
                    {
                        "path": None,
                        "used": None,
                        "free": _first(event, "free_bytes"),
                        "total": _first(event, "total_bytes"),
                    }
                )
        elif class_name == _DISK_FULL:
            # Real bb.event.DiskFull.__init__(self, dev, type, freespace,
            # mountpoint) sets _dev/_type/_free/_mountpoint - it carries no
            # time/path/message attribute at all.
            disk["full_events"].append(
                {
                    "dev": _first(event, "_dev"),
                    "type": _first(event, "_type"),
                    "free_bytes": _first(event, "_free"),
                    "mountpoint": _first(event, "_mountpoint"),
                }
            )

    def result(self, *, record_host: bool, detach: bool = False) -> dict[str, Any]:
        """Build the artifact dict; ``detach=True`` deep-copies it off live state."""
        build = dict(self.build)
        if build["outcome"] == "unknown" and self.saw_failure:
            build["outcome"] = "failed"
        artifact = {
            "schema_version": SCHEMA_VERSION,
            "build": build,
            "host": _host_block(self.variables) if record_host else None,
            "tasks": list(self.tasks.values()),
            "setscene": self.setscene,
            "failures": self.failures,
            "psi": self.psi,
            "disk": self.disk,
        }
        return copy.deepcopy(artifact) if detach else artifact


def normalize(raw_path: Path, *, record_host: bool = True) -> dict[str, Any]:
    """Read a raw bitbake event log and return the normalized artifact.

    The returned dict always has exactly these top-level keys::

        {schema_version, build, host, tasks, setscene, failures, psi, disk}

    ``host`` carries the build host's ``cpu_count`` and its
    ``bb_number_threads``/``parallel_make`` where reachable, read HERE rather
    than at analysis time (see the module docstring). It is present on the
    missing-log early return too - the host is knowable even when the build
    recorded nothing, and omitting it there would make an unreadable log
    indistinguishable from a pre-schema-5 artifact.

    ``record_host=False`` emits ``host`` as ``None`` instead. Pass it whenever
    this call is NOT running on the machine that built - reading an old run's
    raw log during analysis, say - because ``_host_block`` describes the
    process's own machine and every consumer reads that field as the build
    host's. The key stays present either way, so the shape does not change and
    a reader cannot tell this apart from a genuine pre-schema-5 artifact, which
    is correct: in both cases nothing knows the build host's core count.

    The flag lives here rather than at the call site because the caller
    previously blanked the field itself, which coupled it to this module's key
    name - rename ``host`` and that assignment silently stops neutralizing the
    block, and the false-provenance defect returns with nothing failing.

    ``failures[]`` entries carry ``recipe`` (from ``_package``), ``task``
    (from ``_task``/``taskname``), ``logfile``, and ``errprinted``.
    ``TaskFailedSilent`` (setscene) is recorded in ``tasks`` with outcome
    ``failed_silent`` but excluded from top-level ``failures`` (mirrors
    bitbake's ``BBUIHelper``). Setscene stats come from the first
    ``runQueueTaskStarted.stats`` seen. Absent optional fields are emitted as
    ``null``/empty, never dropped.

    A missing, empty, or wholly-malformed log yields an artifact with empty
    collections and an ``unknown`` build outcome rather than raising.
    """
    state = _NormalizeState()
    if raw_path is None or not raw_path.is_file():
        return state.result(record_host=record_host)

    for class_name, event in _iter_events(raw_path, on_variables=state.keep_variables):
        state.consume(class_name, event)
    return state.result(record_host=record_host)


def _stat(stats: Any, name: str) -> Any:
    """Read ``name`` from a stats object that may be a stub or a dict."""
    if stats is None:
        return None
    if isinstance(stats, dict):
        return stats.get(name)
    return getattr(stats, name, None)


@dataclass(frozen=True)
class RunningTask:
    """A bitbake task that has started but not yet completed.

    ``started_epoch`` is the task's start time in epoch seconds (from the
    ``TaskStarted`` event), or ``None`` when the writer omitted it.
    """

    recipe: str
    task: str
    started_epoch: float | None
    cache_backend: str | None = None


def running_tasks(run_dir: Path) -> list[RunningTask]:
    """Return the tasks currently running for ``run_dir`` from its live event log.

    Reads ``<run_dir>/bitbake_eventlog.json`` via :func:`normalize` and returns
    one :class:`RunningTask` per task row whose ``outcome`` is ``None`` and whose
    ``started`` is set - the same running-task selection
    :func:`bakar.commands.monitor._build_progress` performs. Completed tasks
    (any ``outcome``) are excluded.

    Never raises: an absent, unreadable, malformed, or truncated event log yields
    ``[]`` so a caller polling a build mid-shutdown cannot crash.
    """
    try:
        artifact = normalize(run_dir / "bitbake_eventlog.json")
        rows = artifact["tasks"]
    except Exception:  # noqa: BLE001 - any read/normalize failure degrades to no running tasks
        return []

    return running_from_rows(rows)


def running_from_rows(rows: list[dict[str, Any]]) -> list[RunningTask]:
    """Select the running tasks from already-normalized ``tasks`` rows.

    A row counts as running when its ``outcome`` is ``None`` and its ``started``
    is set; completed tasks (any ``outcome``) are excluded. Owning this selection
    here lets a caller that already holds a normalized artifact (e.g.
    :func:`bakar.commands.monitor._build_progress`) reuse its ``tasks`` rows
    instead of re-normalizing the same log, while keeping the running-task
    definition in one place so the monitor view and ``bakar stop`` cannot drift.
    """
    return [
        RunningTask(
            recipe=row.get("recipe", ""),
            task=row.get("task", ""),
            started_epoch=row.get("started"),
            cache_backend=row.get("cache_backend"),
        )
        for row in rows
        if row.get("outcome") is None and row.get("started") is not None
    ]


class IncrementalEventLog:
    """Follow a growing bitbake event log, decoding only what was appended.

    Each :meth:`poll` reads from the stored byte offset to the last newline in
    the file, folds those complete lines into the same accumulator
    :func:`normalize` uses, and advances the offset. A trailing partial line
    (the writer mid-append) is left unread until its newline arrives, so
    :meth:`normalized` after any poll equals ``normalize`` on the file truncated
    to its last newline.

    The reader starts over from zero when the file shrinks below the stored
    offset, its inode changes (replaced, rotated), or it disappears. A replace
    that keeps the inode and grows past the old offset cannot be told from an
    append; bitbake does not do that to a live log.

    Memory is the normalized state, not the log: raw lines are dropped after
    folding.

    One deliberate difference from :func:`normalize`: a line whose processing
    raises (a ``RecursionError`` from a deeply nested payload, a field of the
    wrong type) is skipped here, so one bad line cannot stall a live reader
    forever, while :func:`normalize` lets the exception propagate. On a log
    containing such a line :meth:`normalized` therefore does not equal
    ``normalize`` (which raises). Every skip increments :attr:`skipped_lines`,
    so the divergence is observable rather than silent; the counter resets
    with the rest of the state when the log is replaced or shrinks.
    """

    def __init__(self, path: Path, *, record_host: bool = True) -> None:
        self._path = path
        self._record_host = record_host
        self._reset()

    def _reset(self) -> None:
        self.skipped_lines = 0
        self._state = _NormalizeState()
        self._offset = 0
        self._inode: int | None = None

    @property
    def offset(self) -> int:
        """Bytes of the log consumed so far (always at a line boundary)."""
        return self._offset

    def poll(self) -> None:
        """Consume complete lines appended since the previous poll. Never raises on I/O.

        The offset advances line by line, before the line is folded in, so a
        line that cannot be processed is skipped like an unrecognised one and
        never causes earlier lines to be replayed on the next poll. A trailing
        line without its newline is left unread.
        """
        try:
            fh = self._path.open("rb")
        except OSError:
            self._reset()
            return
        with fh:
            try:
                st = os.fstat(fh.fileno())
                if (self._inode is not None and st.st_ino != self._inode) or st.st_size < self._offset:
                    self._reset()
                self._inode = st.st_ino
                fh.seek(self._offset)
                while True:
                    # One line at a time keeps memory at the longest line, not the log.
                    raw = fh.readline()
                    if not raw.endswith(b"\n"):
                        return
                    self._offset += len(raw)
                    self._fold(raw)
            except OSError:
                return

    def _fold(self, raw: bytes) -> None:
        try:
            decoded = _recognized_line(raw.decode("utf-8", errors="replace"), self._state.keep_variables)
            if decoded is not None:
                self._state.consume(*decoded)
        except Exception:  # noqa: BLE001 - an unprocessable line (RecursionError, bad field type) is skipped like an unrecognised one
            self.skipped_lines += 1

    def normalized(self, *, detach: bool = True) -> dict[str, Any]:
        """Return the artifact :func:`normalize` would give for the consumed prefix.

        The default deep-copies the artifact, which costs O(state) per call but
        keeps the result valid after later polls. ``detach=False`` returns the
        live accumulator without copying: cheap, for a read-only consumer that
        finishes with the result before the next :meth:`poll` (the monitor's
        refresh loop). The caller must not mutate it, and must not hold it
        across a poll, which mutates it in place.
        """
        return self._state.result(record_host=self._record_host, detach=detach)

    def running_tasks(self) -> list[RunningTask]:
        """Return the running tasks, selected exactly as :func:`running_tasks` does."""
        return running_from_rows(list(self._state.tasks.values()))
