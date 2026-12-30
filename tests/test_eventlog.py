"""Tests for :mod:`bakar.eventlog` against the committed hermetic fixture.

The fixture (``tests/fixtures/bitbake_eventlog.json``) mimics bitbake's
``BB_DEFAULT_EVENTLOG`` output: JSON Lines of ``{"class","vars"}`` where
``vars`` is base64(pickle(event)), plus one ``{"allvariables": ...}`` line, an
unrecognized event class, and a deliberately truncated trailing line. These
tests prove the reader decodes the recognized events without ever importing
``bb``, skips what it should skip, and produces the schema the downstream
``bitbake-events.json`` contract depends on.
"""

from __future__ import annotations

import base64
import json
import pickle
import sys
from pathlib import Path
from typing import Any

import pytest

from bakar import eventlog, eventlog_normalize
from bakar.steps.build_ui import BuildUIState

FIXTURE = Path(__file__).parent / "fixtures" / "bitbake_eventlog.json"


class _StubStats:
    """Stand-in for bb.runqueue's runQueueStats (decoded via the stub unpickler).

    The attributes are annotation-only: each test assigns the subset the event
    class it stands in for actually carries, so nothing is bound at class level.
    """

    total: int
    completed: int
    active: int
    setscene_total: int


class _StubEvent:
    """Stand-in for a bitbake event, carrying whichever fields a test needs.

    Annotation-only, as for :class:`_StubStats` - the union of every field the
    bitbake event classes under test read, none of them bound at class level.
    """

    stats: _StubStats
    time: float
    type: str
    _package: str
    _task: str
    _mc: str
    pid: int
    logfile: str
    taskname: str
    taskfile: str
    _localdata: str
    cpu: float
    io: float
    memory: float
    disk_usage: dict[str, _StubDiskUsageSample]
    _dev: str
    _type: str
    _free: int
    _mountpoint: str
    _failures: int
    _interrupted: int


class _StubDiskUsageSample:
    """Stand-in for bb.event.DiskUsageSample (nested inside MonitorDiskEvent.disk_usage)."""

    def __init__(self, available_bytes: int, free_bytes: int, total_bytes: int) -> None:
        self.available_bytes = available_bytes
        self.free_bytes = free_bytes
        self.total_bytes = total_bytes


def _encode_event(obj: object) -> str:
    """base64(pickle(obj)) - the wire format of an event log ``vars`` payload."""
    # Encodes a stub this module just built, to reproduce bitbake's own wire
    # format. The rule guards against UNpickling untrusted input; re-encoding
    # as JSON would delete the format under test.
    # nosemgrep: python.lang.security.deserialization.pickle.avoid-pickle
    return base64.b64encode(pickle.dumps(obj)).decode("ascii")


@pytest.mark.unit
def test_normalize_decodes_task_fields() -> None:
    """TaskFailed/TaskStarted decode to recipe/task/logfile from the pickle."""
    artifact = eventlog_normalize.normalize(FIXTURE)
    tasks = {(t["recipe"], t["task"]): t for t in artifact["tasks"]}

    started = tasks[("busybox-1.36.1-r0", "do_compile")]
    assert started["pid"] == 4242
    assert started["logfile"] == ("/work/build/tmp/work/cortexa53/busybox/1.36.1-r0/temp/log.do_compile.4242")

    failed = tasks[("linux-imx-6.12-r0", "do_compile")]
    assert failed["outcome"] == "failed"
    assert failed["logfile"] == ("/work/build/tmp/work/imx95/linux-imx/6.12-r0/temp/log.do_compile.5151")


@pytest.mark.unit
def test_normalize_captures_runqueue_total(tmp_path: Path) -> None:
    """normalize records the runqueue total/completed/active from the latest
    runQueueTaskStarted.stats, so consumers can show how far the build has to go."""
    stats = _StubStats()
    stats.total = 120
    stats.completed = 80
    stats.active = 3
    stats.setscene_total = 0
    event = _StubEvent()
    event.stats = stats

    log = tmp_path / "el.json"
    log.write_text(
        json.dumps({"class": "bb.runqueue.runQueueTaskStarted", "vars": _encode_event(event)}) + "\n",
        encoding="utf-8",
    )

    build = eventlog_normalize.normalize(log)["build"]
    assert build["tasks_total"] == 120
    assert build["tasks_completed"] == 80
    assert build["tasks_active"] == 3


@pytest.mark.unit
def test_normalize_does_not_import_bb() -> None:
    """The no-bitbake-dependency guarantee: ``bb`` must not be imported."""
    # Guard against a polluted interpreter from an earlier import elsewhere.
    bb_before = {name for name in sys.modules if name == "bb" or name.startswith("bb.")}
    assert not bb_before, f"bb already imported before the call: {bb_before}"

    eventlog_normalize.normalize(FIXTURE)

    bb_after = {name for name in sys.modules if name == "bb" or name.startswith("bb.")}
    assert not bb_after, f"normalize() imported bb modules: {bb_after}"


@pytest.mark.unit
def test_unknown_event_class_is_skipped() -> None:
    """The unrecognized class line contributes no task and raises nothing."""
    artifact = eventlog_normalize.normalize(FIXTURE)

    # The fixture's recognized task lines: busybox (started+succeeded merge to
    # one row), linux-imx (failed), zlib (failed_silent). The unknown class
    # and allvariables lines must NOT add rows.
    assert len(artifact["tasks"]) == 3
    recipes = {t["recipe"] for t in artifact["tasks"]}
    assert recipes == {"busybox-1.36.1-r0", "linux-imx-6.12-r0", "zlib-1.3-r0"}


@pytest.mark.unit
def test_allvariables_line_is_not_an_event() -> None:
    """The variable dump must not be parsed as a task or failure."""
    artifact = eventlog_normalize.normalize(FIXTURE)

    for task in artifact["tasks"]:
        assert task["recipe"] is not None
        assert "allvariables" not in (task["recipe"] or "")
    # No failure should originate from the allvariables dump either.
    assert all("MACHINE" not in (f["recipe"] or "") for f in artifact["failures"])


@pytest.mark.unit
def test_truncated_trailing_line_is_tolerated() -> None:
    """A truncated final line is skipped; the artifact still normalizes."""
    # Confirm the fixture really does end with a truncated (non-JSON) tail so
    # the test asserts something real.
    last_line = FIXTURE.read_text(encoding="utf-8").splitlines()[-1]
    with pytest.raises(ValueError):
        json.loads(last_line)

    artifact = eventlog_normalize.normalize(FIXTURE)
    assert artifact["schema_version"] == eventlog_normalize.SCHEMA_VERSION
    assert len(artifact["tasks"]) == 3


@pytest.mark.unit
def test_normalize_returns_schema_keys() -> None:
    """The artifact has exactly the contract's top-level keys."""
    artifact = eventlog_normalize.normalize(FIXTURE)
    assert artifact["schema_version"] == eventlog_normalize.SCHEMA_VERSION
    assert set(artifact) == {"schema_version", "build", "host", "tasks", "setscene", "failures", "psi", "disk"}


@pytest.mark.unit
def test_normalize_prunes_dead_schema_fields() -> None:
    """The pruned build.preset/build.release/setscene.per_recipe fields must
    stay gone, and SCHEMA_VERSION must reflect every later shape change - it is
    now 5, for the ``host`` block that records the build host's core count."""
    artifact = eventlog_normalize.normalize(FIXTURE)

    assert eventlog_normalize.SCHEMA_VERSION == 5
    assert artifact["schema_version"] == eventlog_normalize.SCHEMA_VERSION
    assert "preset" not in artifact["build"]
    assert "release" not in artifact["build"]
    assert "per_recipe" not in artifact["setscene"]


@pytest.mark.unit
def test_failed_silent_in_tasks_but_not_failures() -> None:
    """TaskFailedSilent is recorded in tasks but excluded from failures."""
    artifact = eventlog_normalize.normalize(FIXTURE)

    silent = [t for t in artifact["tasks"] if t["outcome"] == "failed_silent"]
    assert len(silent) == 1
    assert silent[0]["recipe"] == "zlib-1.3-r0"
    assert silent[0]["task"] == "do_fetch_setscene"

    failure_recipes = {f["recipe"] for f in artifact["failures"]}
    assert "zlib-1.3-r0" not in failure_recipes
    assert failure_recipes == {"linux-imx-6.12-r0"}


@pytest.mark.unit
def test_omitted_optional_field_emitted_as_null() -> None:
    """An absent optional field surfaces as ``None``, never dropped."""
    artifact = eventlog_normalize.normalize(FIXTURE)

    # The failed task carries no TaskStarted line, so ``started`` is present
    # but null rather than missing from the row.
    failed = next(t for t in artifact["tasks"] if t["outcome"] == "failed")
    assert "started" in failed
    assert failed["started"] is None
    assert "pid" in failed
    assert failed["pid"] is None


@pytest.mark.unit
def test_metadata_event_classifies_cache_backend(tmp_path: Path) -> None:
    """A MetadataEvent with type ``bakar-cache-backend`` merges into the
    matching task row (matched via _package/_task) and sets cache_backend
    from _localdata - the positive classification case."""
    started = _StubEvent()
    started._package = "busybox-1.36.1-r0"
    started._task = "do_compile"
    started.time = 100.0

    classified = _StubEvent()
    classified._package = "busybox-1.36.1-r0"
    classified._task = "do_compile"
    classified.type = "bakar-cache-backend"
    classified._localdata = "sccache"

    log = tmp_path / "bitbake_eventlog.json"
    log.write_text(
        json.dumps({"class": "bb.build.TaskStarted", "vars": _encode_event(started)})
        + "\n"
        + json.dumps({"class": "bb.event.MetadataEvent", "vars": _encode_event(classified)})
        + "\n",
        encoding="utf-8",
    )

    artifact = eventlog_normalize.normalize(log)
    task = next(t for t in artifact["tasks"] if t["recipe"] == "busybox-1.36.1-r0")
    assert task["cache_backend"] == "sccache"


@pytest.mark.unit
def test_task_without_metadata_event_has_null_cache_backend(tmp_path: Path) -> None:
    """A task row with no classifying MetadataEvent carries cache_backend as
    ``None`` and present as a key - distinguishing "unclassified" from any
    classified value, never simply absent from the row."""
    started = _StubEvent()
    started._package = "zlib-1.3-r0"
    started._task = "do_fetch"
    started.time = 50.0

    log = tmp_path / "bitbake_eventlog.json"
    log.write_text(
        json.dumps({"class": "bb.build.TaskStarted", "vars": _encode_event(started)}) + "\n",
        encoding="utf-8",
    )

    artifact = eventlog_normalize.normalize(log)
    task = next(t for t in artifact["tasks"] if t["recipe"] == "zlib-1.3-r0")
    assert "cache_backend" in task
    assert task["cache_backend"] is None


@pytest.mark.unit
def test_non_utf8_log_does_not_raise(tmp_path: Path) -> None:
    """A non-UTF-8 byte in the log (aborted/concurrent build) must not raise
    UnicodeDecodeError out of normalize - it degrades to skipping that line."""
    raw = tmp_path / "bitbake_eventlog.json"
    good = FIXTURE.read_bytes().splitlines()[0]
    raw.write_bytes(good + b"\n" + b"\xff\xfe not utf-8 \x80\n")

    artifact = eventlog_normalize.normalize(raw)

    assert set(artifact) == {"schema_version", "build", "host", "tasks", "setscene", "failures", "psi", "disk"}


def _task_event(class_name: str, recipe: str, task: str, *, started: float | None = None) -> str:
    """Build one JSONL event line for ``class_name`` with recipe/task/time fields."""
    ev = _StubEvent()
    ev._package = recipe
    ev._task = task
    if started is not None:
        ev.time = started
    return json.dumps({"class": class_name, "vars": _encode_event(ev)})


def _write_eventlog(run_dir: Path, lines: list[str]) -> None:
    (run_dir / "bitbake_eventlog.json").write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.mark.unit
def test_running_tasks_reports_running(tmp_path: Path) -> None:
    """A started-but-not-completed task is reported; a completed one is excluded."""
    _write_eventlog(
        tmp_path,
        [
            _task_event("bb.build.TaskStarted", "busybox-1.36.1-r0", "do_compile", started=100.0),
            _task_event("bb.build.TaskStarted", "zlib-1.3-r0", "do_fetch", started=50.0),
            _task_event("bb.build.TaskSucceeded", "zlib-1.3-r0", "do_fetch"),
        ],
    )

    running = eventlog_normalize.running_tasks(tmp_path)

    assert running == [eventlog.RunningTask(recipe="busybox-1.36.1-r0", task="do_compile", started_epoch=100.0)]


@pytest.mark.unit
def test_running_tasks_excludes_completed(tmp_path: Path) -> None:
    """The committed fixture has no running task (busybox is succeeded)."""
    _write_eventlog(tmp_path, FIXTURE.read_text(encoding="utf-8").splitlines())

    assert eventlog_normalize.running_tasks(tmp_path) == []


@pytest.mark.unit
def test_running_tasks_absent_log_returns_empty(tmp_path: Path) -> None:
    """A run dir with no event log yields ``[]`` without raising."""
    assert eventlog_normalize.running_tasks(tmp_path) == []


@pytest.mark.unit
def test_running_tasks_malformed_log_returns_empty(tmp_path: Path) -> None:
    """A truncated/non-UTF-8 event log yields ``[]`` without raising."""
    (tmp_path / "bitbake_eventlog.json").write_bytes(b"\xff\xfe not json {\x80 truncated")

    assert eventlog_normalize.running_tasks(tmp_path) == []


@pytest.mark.unit
def test_normalize_psi_disk_absent_when_no_records(tmp_path: Path) -> None:
    """No PSIEvent/MonitorDiskEvent/DiskUsageSample/DiskFull records in the raw
    log yields empty psi/disk sections, the current schema_version, and no
    exception."""
    _write_eventlog(
        tmp_path,
        [_task_event("bb.build.TaskStarted", "busybox-1.36.1-r0", "do_compile", started=100.0)],
    )

    artifact = eventlog_normalize.normalize(tmp_path / "bitbake_eventlog.json")

    assert artifact["schema_version"] == eventlog_normalize.SCHEMA_VERSION
    assert artifact["psi"] == {"samples": []}
    assert artifact["disk"] == {"samples": [], "full_events": []}


@pytest.mark.unit
def test_normalize_captures_psi_event(tmp_path: Path) -> None:
    """A PSIEvent record decodes into psi.samples with cpu/io/memory fields."""
    ev = _StubEvent()
    ev.time = 42.0
    ev.cpu = 12.5
    ev.io = 60.0
    ev.memory = 3.0

    log = tmp_path / "bitbake_eventlog.json"
    log.write_text(
        json.dumps({"class": "bb.event.PSIEvent", "vars": _encode_event(ev)}) + "\n",
        encoding="utf-8",
    )

    artifact = eventlog_normalize.normalize(log)

    assert artifact["schema_version"] == eventlog_normalize.SCHEMA_VERSION
    assert artifact["psi"]["samples"] == [{"time": 42.0, "cpu": 12.5, "io": 60.0, "memory": 3.0}]
    assert artifact["disk"] == {"samples": [], "full_events": []}


@pytest.mark.unit
def test_normalize_captures_disk_usage_and_full_events(tmp_path: Path) -> None:
    """MonitorDiskEvent.disk_usage (a dict of DiskUsageSample) folds into
    disk.samples; DiskFull's dev/type/free/mountpoint fields are tracked
    separately in disk.full_events - matching real bb.event.MonitorDiskEvent
    (self.disk_usage) and bb.event.DiskFull (self._dev/_type/_free/_mountpoint)
    from bitbake/lib/bb/event.py, not a flat path/used/free/total/message
    guess."""
    usage_event = _StubEvent()
    usage_event.disk_usage = {"/work/build": _StubDiskUsageSample(available_bytes=45, free_bytes=50, total_bytes=150)}

    full = _StubEvent()
    full._dev = "/dev/sda1"
    full._type = "ext4"
    full._free = 1024
    full._mountpoint = "/work/build"

    log = tmp_path / "bitbake_eventlog.json"
    log.write_text(
        "\n".join(
            [
                json.dumps({"class": "bb.event.MonitorDiskEvent", "vars": _encode_event(usage_event)}),
                json.dumps({"class": "bb.event.DiskFull", "vars": _encode_event(full)}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    artifact = eventlog_normalize.normalize(log)

    assert artifact["schema_version"] == eventlog_normalize.SCHEMA_VERSION
    assert artifact["disk"]["samples"] == [
        {"path": "/work/build", "used": 100, "free": 50, "total": 150},
    ]
    assert artifact["disk"]["full_events"] == [
        {"dev": "/dev/sda1", "type": "ext4", "free_bytes": 1024, "mountpoint": "/work/build"}
    ]
    assert artifact["psi"] == {"samples": []}


@pytest.mark.unit
def test_record_host_false_emits_a_null_host_block(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`_host_block` describes the CALLING machine, so analysis must be able to decline it.

    Every consumer reads `host` as the build host's. When an old run's raw log
    is normalized during analysis, the block synthesized here describes the
    analysing machine instead, and the CPU floor then prints a divisor under a
    note reading "recorded at capture" - the false-provenance defect this flag
    exists to keep out of that path.

    The flag lives in this module rather than at the call site because the
    caller used to blank the field itself, which coupled it to this module's key
    name: rename `host` and that assignment silently stops neutralizing the
    block.
    """
    _write_eventlog(
        tmp_path,
        [_task_event("bb.build.TaskStarted", "busybox-1.36.1-r0", "do_compile", started=100.0)],
    )
    log = tmp_path / "bitbake_eventlog.json"

    monkeypatch.setattr("os.cpu_count", lambda: 999)
    assert eventlog_normalize.normalize(log)["host"]["cpu_count"] == 999
    assert eventlog_normalize.normalize(log, record_host=False)["host"] is None

    # The value must not follow the analysing host on the declining path.
    monkeypatch.setattr("os.cpu_count", lambda: 4)
    assert eventlog_normalize.normalize(log, record_host=False)["host"] is None


@pytest.mark.unit
def test_record_host_false_keeps_the_key_present(tmp_path: Path) -> None:
    """A null `host` must stay indistinguishable from a pre-schema-5 artifact.

    Both mean the same thing - nothing knows the build host's core count - so
    dropping the key instead would make the shape differ for no reason and give
    a consumer a second case to handle.
    """
    _write_eventlog(
        tmp_path,
        [_task_event("bb.build.TaskStarted", "busybox-1.36.1-r0", "do_compile", started=100.0)],
    )

    artifact = eventlog_normalize.normalize(tmp_path / "bitbake_eventlog.json", record_host=False)

    assert "host" in artifact
    assert set(artifact) == {"schema_version", "build", "host", "tasks", "setscene", "failures", "psi", "disk"}


def _runqueue_line(kind: str, **stats: int) -> str:
    """Build one ``bb.runqueue.runQueueTask<kind>`` line carrying ``stats``."""
    ev = _StubEvent()
    ev.stats = _StubStats()
    for name, value in stats.items():
        setattr(ev.stats, name, value)
    return json.dumps({"class": f"bb.runqueue.runQueueTask{kind}", "vars": _encode_event(ev)})


def _build_completed_line(*, failures: int = 0, interrupted: int | None = 0) -> str:
    """Build a BuildCompleted line; ``interrupted=None`` mimics a bitbake without the flag."""
    ev = _StubEvent()
    ev._failures = failures
    if interrupted is not None:
        ev._interrupted = interrupted
    return json.dumps({"class": "bb.event.BuildCompleted", "vars": _encode_event(ev)})


def _normalize_lines(tmp_path: Path, lines: list[str]) -> dict[str, Any]:
    _write_eventlog(tmp_path, lines)
    return eventlog_normalize.normalize(tmp_path / "bitbake_eventlog.json")


@pytest.mark.unit
@pytest.mark.parametrize("interrupted", [1, 2])
def test_interrupted_build_is_not_success(tmp_path: Path, interrupted: int) -> None:
    """A stopped build ends with no failed task, only a non-zero ``_interrupted``."""
    build = _normalize_lines(
        tmp_path,
        [_runqueue_line("Completed", total=10, completed=4, active=0), _build_completed_line(interrupted=interrupted)],
    )["build"]

    assert build["outcome"] == "interrupted"
    assert build["tasks_completed"] == 4


@pytest.mark.unit
def test_interrupted_completion_replaces_an_earlier_success(tmp_path: Path) -> None:
    """The log ends interrupted, so an earlier clean completion does not decide."""
    lines = [_build_completed_line(), _build_completed_line(interrupted=1)]
    assert _normalize_lines(tmp_path, lines)["build"]["outcome"] == "interrupted"


@pytest.mark.unit
def test_build_completed_with_failures_is_failed(tmp_path: Path) -> None:
    """A failure bitbake counts without a TaskFailed event is not a clean build."""
    build = _normalize_lines(
        tmp_path,
        [_runqueue_line("Started", total=10, completed=4, active=0), _build_completed_line(failures=1)],
    )["build"]

    assert build["outcome"] == "failed"
    assert build["tasks_completed"] == 4


@pytest.mark.unit
@pytest.mark.parametrize("kind", ["Completed", "Failed", "Skipped"])
def test_task_stats_come_from_every_runqueue_event(tmp_path: Path, kind: str) -> None:
    """Progress follows the events that end a task, not only those that start one."""
    build = _normalize_lines(
        tmp_path,
        [
            _runqueue_line("Started", total=10, completed=4, active=2),
            _runqueue_line(kind, total=10, completed=5, active=1),
        ],
    )["build"]

    assert (build["tasks_total"], build["tasks_completed"], build["tasks_active"]) == (10, 5, 1)


@pytest.mark.unit
@pytest.mark.parametrize("interrupted", [0, None])
def test_clean_build_completes_every_task(tmp_path: Path, interrupted: int | None) -> None:
    """bitbake fires the skip event before counting it, so the last stats can read N-1."""
    build = _normalize_lines(
        tmp_path,
        [_runqueue_line("Skipped", total=10, completed=9, active=0), _build_completed_line(interrupted=interrupted)],
    )["build"]

    assert build["outcome"] == "success"
    assert build["tasks_completed"] == build["tasks_total"] == 10


@pytest.mark.unit
def test_latest_setscene_stats_are_kept(tmp_path: Path) -> None:
    """Setscene tasks run beside real ones, so the first counts are too low."""
    setscene = _normalize_lines(
        tmp_path,
        [
            _runqueue_line("Started", total=10, setscene_covered=1, setscene_notcovered=0, setscene_total=8),
            _runqueue_line("Completed", total=10, setscene_covered=6, setscene_notcovered=2, setscene_total=8),
            _runqueue_line("Started", total=10),
        ],
    )["setscene"]

    assert setscene == {"covered": 6, "notcovered": 2, "total": 8}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("-l 32 -j 16", 16),
        ("-j16 -l32", 16),
        ("--load-average=32 --jobs=16", 16),
        ("16", 16),
        (" 16 ", 16),
        ("-l 32", None),
        ("-j -l 32", None),
        ("-j 0", None),
    ],
)
def test_parallel_make_records_the_job_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str, expected: int | None
) -> None:
    """The load limit is never the parallelism, whichever order the flags come in."""
    for name in ("BAKAR_PARALLEL_MAKE", "PARALLEL_MAKE"):
        monkeypatch.delenv(name, raising=False)
    dump = json.dumps({"allvariables": {"PARALLEL_MAKE": {"v": value, "history": []}}})

    assert _normalize_lines(tmp_path, [dump])["host"]["parallel_make"] == expected


_MC_PF = "busybox-1.36.1-r0"


def _mc_line(class_name: str, mc: str | None, *, time: float = 1.0, pid: int | None = None) -> str:
    """One busybox do_compile event line from multiconfig ``mc`` (``None``: no ``_mc`` at all)."""
    ev = _StubEvent()
    ev._package = _MC_PF
    ev._task = "do_compile"
    ev.time = time
    if mc is not None:
        ev._mc = mc
    if pid is not None:
        ev.pid = pid
    return json.dumps({"class": class_name, "vars": _encode_event(ev)})


def _backend_line(backend: str, pid: int) -> str:
    """The cache-classify bbclass's event: it names no multiconfig, only its process."""
    ev = _StubEvent()
    ev._package = _MC_PF
    ev._task = "do_compile"
    ev.pid = pid
    ev.type = "bakar-cache-backend"
    ev._localdata = backend
    return json.dumps({"class": "bb.event.MetadataEvent", "vars": _encode_event(ev)})


@pytest.mark.unit
def test_multiconfig_tasks_are_separate_rows(tmp_path: Path) -> None:
    """The same recipe task in two multiconfigs keeps its own outcome, times and badge."""
    lines = [
        _mc_line("bb.build.TaskStarted", "", time=10.0, pid=100),
        _mc_line("bb.build.TaskStarted", "k3r5", time=20.0, pid=200),
        _backend_line("none", 200),
        _backend_line("ccache", 100),
        _mc_line("bb.build.TaskSucceeded", "", time=30.0),
    ]

    rows = _normalize_lines(tmp_path, lines)["tasks"]

    assert [(r["recipe"], r["started"], r["outcome"], r["cache_backend"]) for r in rows] == [
        (_MC_PF, 10.0, "succeeded", "ccache"),
        (_MC_PF, 20.0, None, "none"),
    ]


@pytest.mark.unit
@pytest.mark.parametrize("name", ["", "default"])
def test_multiconfig_default_has_one_identity(tmp_path: Path, name: str) -> None:
    """No ``_mc``, an empty one and older bitbake's ``default`` all name the default configuration."""
    lines = [_mc_line("bb.build.TaskStarted", name), _mc_line("bb.build.TaskSucceeded", None)]

    rows = _normalize_lines(tmp_path, lines)["tasks"]

    assert [r["outcome"] for r in rows] == ["succeeded"]


def _feed_ui(ui: BuildUIState, *lines: str) -> None:
    for line in lines:
        decoded = eventlog._decode_line(line)
        assert decoded is not None
        ui.process_event(*decoded)


@pytest.mark.unit
def test_multiconfig_tasks_are_separate_in_the_build_ui() -> None:
    """One configuration finishing leaves the other's task running."""
    ui = BuildUIState()
    _feed_ui(
        ui,
        _mc_line("bb.build.TaskStarted", "", pid=100),
        _mc_line("bb.build.TaskStarted", "k3r5", pid=200),
        _backend_line("ccache", 200),
    )
    assert {(t.pf, t.cache_backend) for t in ui._running.values()} == {
        (_MC_PF, None),
        (f"mc:k3r5:{_MC_PF}", "ccache"),
    }

    _feed_ui(ui, _mc_line("bb.build.TaskSucceeded", ""))

    assert ui.journal_report()["running_sample"] == f"mc:k3r5:{_MC_PF}:do_compile"


@pytest.mark.unit
def test_multiconfig_failure_is_counted_once_per_configuration() -> None:
    """knotty titles the failure ``mc:<name>:<PF>``, so its line and the event are one failure."""
    ui = BuildUIState()
    ui.process_line(f"ERROR: mc:k3r5:{_MC_PF} do_compile: oops")
    _feed_ui(ui, _mc_line("bb.build.TaskFailed", "k3r5"))
    assert ui.journal_report()["failed_tasks"] == 1

    _feed_ui(ui, _mc_line("bb.build.TaskFailed", ""))
    assert ui.journal_report()["failed_tasks"] == 2


@pytest.mark.unit
def test_multiconfig_setscene_tasks_are_separate_in_the_build_ui() -> None:
    """A setscene event names its configuration only in ``taskfile``."""
    ui = BuildUIState()

    def scene(kind: str, taskfile: str) -> str:
        ev = _StubEvent()
        ev.taskname = "do_package_setscene"
        ev.taskfile = taskfile
        return json.dumps({"class": f"bb.runqueue.sceneQueueTask{kind}", "vars": _encode_event(ev)})

    recipe = "/layers/busybox_1.36.1.bb"
    _feed_ui(ui, scene("Started", recipe), scene("Started", f"mc:k3r5:{recipe}"), scene("Completed", recipe))

    assert [t.pf for t in ui._running.values()] == ["mc:k3r5:busybox_1.36.1"]
