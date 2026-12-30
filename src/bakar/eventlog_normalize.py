"""Fold bitbake's event log into the ``bitbake-events.json`` artifact.

The line and payload decoding lives in :mod:`bakar.eventlog`; this module owns
what the decoded events add up to.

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

import copy
import os
import re
from typing import TYPE_CHECKING, Any

from bakar import eventlog

if TYPE_CHECKING:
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

# PARALLEL_MAKE is a make flag string ("-j 16 -l 32"), not a bare count. Only the
# job flag counts: "-l" is a load limit.
_JOBS_FLAG = re.compile(r"(?:^|\s)(?:-j|--jobs)[\s=]*(\d+)(?=\s|$)")
_BARE_INT = re.compile(r"\s*(\d+)\s*")


def _positive_int(raw: Any) -> int | None:
    """Job count in ``raw`` (a bare integer or a ``-j`` flag) when positive, else ``None``.

    The last ``-j`` wins, as it does in make. An unset, empty, or unparseable
    value returns ``None`` rather than a guess: a wrong divisor is worse than an
    absent one, because absent degrades with a note and wrong prints a floor
    nobody can check.
    """
    if not isinstance(raw, str):
        return None
    bare = _BARE_INT.fullmatch(raw)
    counts = [bare.group(1)] if bare else _JOBS_FLAG.findall(raw)
    if not counts:
        return None
    value = int(counts[-1])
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
    primary source precisely because ``steps.kas_env._build_env`` builds a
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
            # Runqueue progress from the latest runQueueTask* stats. tasks_total
            # is the full planned task count (constant once the runqueue is built);
            # tasks_completed/tasks_active track progress. None until the first
            # runQueueTask* event is seen (e.g. still parsing).
            "tasks_total": None,
            "tasks_completed": None,
            "tasks_active": None,
        }
        # Keyed by (multiconfig, recipe, task) so a task's start/end events merge into one row.
        self.tasks: dict[tuple[str, Any, Any], dict[str, Any]] = {}
        # Latest task each worker process started; see _classified_row.
        self._key_by_pid: dict[Any, tuple[str, Any, Any]] = {}
        self.failures: list[dict[str, Any]] = []
        self.setscene: dict[str, Any] = {"covered": 0, "notcovered": 0, "total": 0}
        self.psi: dict[str, Any] = {"samples": []}
        self.disk: dict[str, Any] = {"samples": [], "full_events": []}
        self.variables: dict[str, Any] = {}
        self.saw_failure = False

    def keep_variables(self, dump: dict[str, Any]) -> None:
        _keep_wanted_variables(dump, self.variables)

    def _task_row(self, event: eventlog._EventStub) -> dict[str, Any]:
        key = eventlog._task_key(event)
        row = self.tasks.get(key)
        if row is None:
            row = {
                "recipe": eventlog._first(event, "_package"),
                "task": eventlog._first(event, "_task", "taskname"),
                "outcome": None,
                "started": None,
                "completed": None,
                "pid": None,
                "logfile": None,
                "cache_backend": None,
            }
            self.tasks[key] = row
        return row

    def _classified_row(self, event: eventlog._EventStub) -> dict[str, Any]:
        """Return the row a cache-backend event classifies.

        The bbclass cannot name its multiconfig: reading ``BB_CURRENT_MC`` there
        would put it in the task hash. It fires from the process that fired
        ``TaskStarted``, so the pid tells the configurations apart.
        """
        pid = eventlog._first(event, "pid")
        started = self._key_by_pid.get(pid)
        if pid is not None and started is not None and started[1:] == eventlog._task_key(event)[1:]:
            return self.tasks[started]
        return self._task_row(event)

    def _complete_build(self, event: eventlog._EventStub) -> None:
        build = self.build
        build["completed"] = eventlog._first(event, "time", "timestamp")
        # bitbake counts some failures here without firing a TaskFailed for them.
        if eventlog._first(event, "_failures"):
            self.saw_failure = True
        if self.saw_failure:
            build["outcome"] = "failed"
        elif eventlog._first(event, "_interrupted"):
            build["outcome"] = "interrupted"
        elif build["outcome"] == "unknown":
            build["outcome"] = "success"
        if build["outcome"] == "success" and build["tasks_total"] is not None:
            # A skip event is fired before its task is counted, so the last stats
            # of a build that ran everything can still read one short.
            build["tasks_completed"] = build["tasks_total"]

    def _fold_runqueue_stats(self, stats: Any) -> None:
        """Take the latest runqueue and setscene counters; both climb during the build."""
        build = self.build
        rq_total = eventlog._stat(stats, "total")
        if rq_total is not None:
            build["tasks_total"] = rq_total
            build["tasks_completed"] = eventlog._stat(stats, "completed") or 0
            build["tasks_active"] = eventlog._stat(stats, "active") or 0
        covered = eventlog._stat(stats, "setscene_covered")
        notcovered = eventlog._stat(stats, "setscene_notcovered")
        total = eventlog._stat(stats, "setscene_total")
        if covered is not None or notcovered is not None or total is not None:
            self.setscene.update(covered=covered or 0, notcovered=notcovered or 0, total=total or 0)

    def consume(self, class_name: str, event: eventlog._EventStub) -> None:
        build = self.build
        failures = self.failures
        psi = self.psi
        disk = self.disk
        _task_row = self._task_row
        if class_name == eventlog._BUILD_STARTED:
            build["started"] = eventlog._first(event, "time", "timestamp")
        elif class_name == eventlog._BUILD_COMPLETED:
            self._complete_build(event)
        elif class_name == eventlog._TASK_STARTED:
            row = _task_row(event)
            row["started"] = eventlog._first(event, "time", "timestamp")
            row["pid"] = eventlog._first(event, "pid")
            self._key_by_pid[row["pid"]] = eventlog._task_key(event)
            if row["logfile"] is None:
                row["logfile"] = eventlog._first(event, "logfile")
        elif (
            class_name == eventlog._METADATA_EVENT
            and getattr(event, "type", None) == eventlog._CACHE_BACKEND_EVENT_TYPE
        ):
            # task 1.2's bbclass fires a MetadataEvent with _package/_task set to
            # the same identity keys TaskStarted uses, so _classified_row merges
            # this into the existing task row. The classification string rides in
            # _localdata; identity is read only from _package/_task and the pid.
            row = self._classified_row(event)
            row["cache_backend"] = eventlog._first(event, "_localdata")
        elif class_name == eventlog._TASK_SUCCEEDED:
            row = _task_row(event)
            row["outcome"] = "succeeded"
            row["completed"] = eventlog._first(event, "time", "timestamp")
        elif class_name == eventlog._TASK_FAILED:
            row = _task_row(event)
            row["outcome"] = "failed"
            row["completed"] = eventlog._first(event, "time", "timestamp")
            logfile = eventlog._first(event, "logfile")
            if logfile is not None:
                row["logfile"] = logfile
            self.saw_failure = True
            failures.append(
                {
                    "recipe": eventlog._first(event, "_package"),
                    "task": eventlog._first(event, "_task", "taskname"),
                    "logfile": logfile,
                    "errprinted": eventlog._first(event, "errprinted"),
                }
            )
        elif class_name == eventlog._TASK_FAILED_SILENT:
            # setscene failure: tracked in tasks, NEVER in top-level failures.
            row = _task_row(event)
            row["outcome"] = "failed_silent"
            row["completed"] = eventlog._first(event, "time", "timestamp")
            logfile = eventlog._first(event, "logfile")
            if logfile is not None:
                row["logfile"] = logfile
        elif class_name in eventlog._RUNQUEUE_TASK_CLASSES:
            self._fold_runqueue_stats(getattr(event, "stats", None))
        elif class_name == eventlog._PSI_EVENT:
            psi["samples"].append(
                {
                    "time": eventlog._first(event, "time", "timestamp"),
                    "cpu": eventlog._first(event, "cpu"),
                    "io": eventlog._first(event, "io"),
                    "memory": eventlog._first(event, "memory"),
                }
            )
        elif class_name in eventlog._DISK_USAGE_CLASSES:
            # Real bb.event.MonitorDiskEvent carries one ``disk_usage`` dict
            # (device root path -> a DiskUsageSample with available_bytes/
            # free_bytes/total_bytes) - NOT flat path/used/free/total
            # attributes on the event itself. DiskUsageSample is never fired
            # as its own top-level event in upstream bitbake (it has no
            # Event base class), so the bare-attribute fallback below only
            # guards a hypothetical future standalone emission.
            usage = eventlog._first(event, "disk_usage")
            if isinstance(usage, dict):
                for path, sample in usage.items():
                    total = eventlog._first(sample, "total_bytes")
                    free = eventlog._first(sample, "free_bytes")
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
                        "free": eventlog._first(event, "free_bytes"),
                        "total": eventlog._first(event, "total_bytes"),
                    }
                )
        elif class_name == eventlog._DISK_FULL:
            # Real bb.event.DiskFull.__init__(self, dev, type, freespace,
            # mountpoint) sets _dev/_type/_free/_mountpoint - it carries no
            # time/path/message attribute at all.
            disk["full_events"].append(
                {
                    "dev": eventlog._first(event, "_dev"),
                    "type": eventlog._first(event, "_type"),
                    "free_bytes": eventlog._first(event, "_free"),
                    "mountpoint": eventlog._first(event, "_mountpoint"),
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
    bitbake's ``BBUIHelper``). Task and setscene stats come from the latest
    ``runQueueTask*`` event seen. ``build["outcome"]`` is ``unknown``,
    ``success``, ``failed`` or ``interrupted``. Absent optional fields are
    emitted as ``null``/empty, never dropped.

    A missing, empty, or wholly-malformed log yields an artifact with empty
    collections and an ``unknown`` build outcome rather than raising.
    """
    state = _NormalizeState()
    if raw_path is None or not raw_path.is_file():
        return state.result(record_host=record_host)

    for class_name, event in eventlog._iter_events(raw_path, on_variables=state.keep_variables):
        state.consume(class_name, event)
    return state.result(record_host=record_host)


def running_tasks(run_dir: Path) -> list[eventlog.RunningTask]:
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

    return eventlog.running_from_rows(rows)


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
            decoded = eventlog._recognized_line(raw.decode("utf-8", errors="replace"), self._state.keep_variables)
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

    def running_tasks(self) -> list[eventlog.RunningTask]:
        """Return the running tasks, selected exactly as :func:`running_tasks` does."""
        return eventlog.running_from_rows(list(self._state.tasks.values()))
