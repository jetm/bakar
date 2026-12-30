"""Tests for :mod:`bakar.observability` console-phase-headers and RunLogger.

Focused on the ``_console_header`` mechanism: headers must appear in
``console.log`` but not be emitted to the Rich/stderr console.
"""

from __future__ import annotations

import errno
import json
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import click
import pytest
import typer

from bakar import eventlog_normalize, native_ledger
from bakar.kas_read import KasYamlError
from bakar.observability import (
    RUN_ID_TS_FORMAT,
    RunLogger,
    run_id_epoch,
)
from bakar.run_records import (
    RunEventStats,
    iter_run_events,
    last_run_event,
    run_error_failure,
    terminal_exit_code,
)
from bakar.steps import kas_artifacts

if TYPE_CHECKING:
    from pathlib import Path


class _RaisingFH:
    """Events-file stand-in whose ``write`` always raises ``OSError``.

    Swapped in for ``RunLogger._events_fh`` to simulate the events.jsonl
    write itself failing - the path ``warn()`` -> ``_emit()`` takes when
    reporting a persistence failure.
    """

    def write(self, *_args: Any, **_kwargs: Any) -> None:
        raise OSError("disk full")

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass


@pytest.mark.unit
def test_step_start_writes_header_to_console_log(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log:
        log.step_start("kas_build")

        content = log.console_path.read_text()

    assert "kas_build" in content
    # UTC ISO timestamp - look for the 'T' separating date and time
    lines = [ln for ln in content.splitlines() if "kas_build" in ln and ln.startswith("──")]
    assert len(lines) >= 1, f"no header line found in:\n{content}"
    header = lines[0]
    assert "T" in header  # UTC ISO timestamp present


@pytest.mark.unit
def test_step_ok_writes_header_to_console_log(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log:
        log.step_ok("repo_sync")

        content = log.console_path.read_text()

    lines = [ln for ln in content.splitlines() if "repo_sync" in ln and ln.startswith("──")]
    assert len(lines) >= 1


@pytest.mark.unit
def test_step_fail_writes_header_to_console_log(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log:
        log.step_fail("kas_build", "exit code 1")

        content = log.console_path.read_text()

    lines = [ln for ln in content.splitlines() if "kas_build" in ln and ln.startswith("──")]
    assert len(lines) >= 1


@pytest.mark.unit
def test_step_skip_does_not_write_header(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log:
        log.step_skip("repo_sync", "dry-run")

        content = log.console_path.read_text()

    header_lines = [ln for ln in content.splitlines() if ln.startswith("──")]
    assert len(header_lines) == 0


@pytest.mark.unit
def test_events_jsonl_unchanged_by_headers(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log:
        log.step_start("kas_build")
        log.step_ok("kas_build")

    import json

    events = [json.loads(ln) for ln in log.events_path.read_text().splitlines() if ln]
    step_events = [e for e in events if e.get("event") in {"step_start", "step_ok"}]
    assert len(step_events) == 2
    for e in step_events:
        assert set(e.keys()) <= {"ts", "event", "step"}, f"unexpected extra keys in {e}"


@pytest.mark.unit
def test_header_not_emitted_to_rich_console(tmp_path: Path) -> None:
    """The Rich/stderr console must NOT receive the header line."""
    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log, patch.object(log.console, "print") as mock_print:
        log.step_start("kas_build")
        calls = [str(c) for c in mock_print.call_args_list]

    # The Rich console.print should not have been called with the header marker
    header_calls = [c for c in calls if "──" in c]
    assert len(header_calls) == 0, f"header marker was emitted to Rich console: {calls}"


@pytest.mark.unit
def test_persist_bitbake_events_writes_artifact_and_announces(tmp_path: Path) -> None:
    """A run dir with a raw event log produces bitbake-events.json plus one announce."""
    import json
    from pathlib import Path as _Path

    fixture = _Path(__file__).parent / "fixtures" / "bitbake_eventlog.json"
    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log:
        log.eventlog_path.write_bytes(fixture.read_bytes())
        log.persist_bitbake_events()

        assert log.bitbake_events_path.is_file()
        artifact = json.loads(log.bitbake_events_path.read_text())
        assert set(artifact) >= {"schema_version", "build", "tasks", "setscene", "failures"}

    events = [json.loads(ln) for ln in log.events_path.read_text().splitlines() if ln]
    announce = [e for e in events if e.get("step") == "bitbake_events"]
    assert len(announce) == 1
    assert announce[0]["event"] == "step_ok"
    assert announce[0]["path"] == str(log.bitbake_events_path)


@pytest.mark.unit
def test_persist_bitbake_events_noop_without_raw_log(tmp_path: Path) -> None:
    """No raw log: nothing is written, nothing is announced, no exception raised."""
    import json

    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log:
        assert not log.eventlog_path.exists()
        log.persist_bitbake_events()

        assert not log.bitbake_events_path.exists()

    events = [json.loads(ln) for ln in log.events_path.read_text().splitlines() if ln]
    announce = [e for e in events if e.get("step") == "bitbake_events"]
    assert announce == []


@pytest.mark.unit
@pytest.mark.parametrize(
    ("exit_status", "logged", "recorded"),
    [
        (0, "success", "success"),
        (1, "success", "failed"),
        (-9, "success", "failed"),
        (1, "interrupted", "interrupted"),
        (1, "unknown", "unknown"),
    ],
)
def test_persist_run_artifacts_nonzero_rc_never_records_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_status: int, logged: str, recorded: str
) -> None:
    """A run that exited nonzero is not recorded as success, whatever the event log says."""
    monkeypatch.setattr(eventlog_normalize, "normalize", lambda _raw: {"build": {"outcome": logged}, "tasks": []})
    monkeypatch.setattr(native_ledger, "effective_sstate_dir", lambda _dir: None)

    with RunLogger(tmp_path / "runs") as log:
        log.eventlog_path.write_text("{}\n")
        kas_artifacts.persist_run_artifacts(MagicMock(), log, exit_status=exit_status)
        artifact = json.loads(log.bitbake_events_path.read_text())

    assert artifact["build"]["outcome"] == recorded


@pytest.mark.unit
def test_persist_sccache_stats_writes_per_language_keys(tmp_path: Path) -> None:
    """The writer produces readable JSON carrying the per-language keys."""
    import json

    doc = {
        "cache_hits": 52697,
        "cache_misses": 4333,
        "hits_by_lang": {"C/C++": 52186, "Rust": 511},
        "misses_by_lang": {"Assembler": 70, "C/C++": 4263},
        "per_node": {"10.42.0.2": 5107},
    }
    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log:
        log.persist_sccache_stats(doc)

        assert log.sccache_stats_path.is_file()
        written = json.loads(log.sccache_stats_path.read_text())
        assert written["hits_by_lang"] == {"C/C++": 52186, "Rust": 511}
        assert written["misses_by_lang"] == {"Assembler": 70, "C/C++": 4263}

    events = [json.loads(ln) for ln in log.events_path.read_text().splitlines() if ln]
    announce = [e for e in events if e.get("step") == "sccache_stats"]
    assert len(announce) == 1
    assert announce[0]["event"] == "step_ok"


@pytest.mark.unit
def test_persist_sccache_stats_noop_when_unwritable(tmp_path: Path) -> None:
    """A write failure is swallowed: no raise, and the doc is not written."""
    doc = {"hits_by_lang": {"C/C++": 1}, "misses_by_lang": {}}
    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log:
        # Make the target path a directory so write_text raises OSError.
        log.sccache_stats_path.mkdir(parents=True, exist_ok=True)
        log.persist_sccache_stats(doc)  # must not raise
        assert log.sccache_stats_path.is_dir()


@pytest.mark.unit
def test_persist_sccache_stats_noop_for_none_doc(tmp_path: Path) -> None:
    """A None doc (no running daemon) writes nothing and does not raise."""
    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log:
        log.persist_sccache_stats(None)
        assert not log.sccache_stats_path.exists()


@pytest.mark.unit
def test_persist_ccache_stats_writes_file(tmp_path: Path) -> None:
    """The writer serializes the given ccache doc verbatim, including ``window``."""
    import json

    doc = {"cache_hits": 5, "cache_misses": 2, "hit_rate": 0.71, "window": "build"}
    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log:
        log.persist_ccache_stats(doc)

        assert log.ccache_stats_path.is_file()
        written = json.loads(log.ccache_stats_path.read_text())
        assert written == doc
        assert written["window"] == "build"

    events = [json.loads(ln) for ln in log.events_path.read_text().splitlines() if ln]
    announce = [e for e in events if e.get("step") == "ccache_stats"]
    assert len(announce) == 1
    assert announce[0]["event"] == "step_ok"


@pytest.mark.unit
def test_persist_ccache_stats_noop_for_none_doc(tmp_path: Path) -> None:
    """A None/empty doc writes nothing and does not raise."""
    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log:
        log.persist_ccache_stats(None)
        assert not log.ccache_stats_path.exists()


@pytest.mark.unit
def test_persist_ccache_stats_noop_when_unwritable(tmp_path: Path) -> None:
    """A write failure is swallowed: no raise, and no file is written."""
    doc = {"cache_hits": 1, "cache_misses": 0, "hit_rate": 1.0, "window": "build"}
    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log:
        # Make the target path a directory so write_text raises OSError.
        log.ccache_stats_path.mkdir(parents=True, exist_ok=True)
        log.persist_ccache_stats(doc)  # must not raise
        assert log.ccache_stats_path.is_dir()


@pytest.mark.unit
def test_persist_bitbake_events_stamps_run_id(tmp_path: Path) -> None:
    """The persisted artifact's build.run_id matches this RunLogger's run_id."""
    import json
    from pathlib import Path as _Path

    fixture = _Path(__file__).parent / "fixtures" / "bitbake_eventlog.json"
    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log:
        log.eventlog_path.write_bytes(fixture.read_bytes())
        log.persist_bitbake_events()

        artifact = json.loads(log.bitbake_events_path.read_text())
        assert artifact["build"]["run_id"] == log.run_id
        assert artifact["build"]["run_id"] is not None


@pytest.mark.unit
def test_persist_bitbake_events_never_raises_when_report_path_also_fails(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Task 1.1: a write failure must not re-raise through warn()'s own write.

    ``persist_bitbake_events``'s except branch reports the failure via
    ``self.warn()``, which itself calls ``self._emit()`` and performs the same
    kind of events.jsonl write. Before the fix, a second write failure there
    re-raised straight through the handler meant to report the first one.
    """
    from pathlib import Path as _Path

    fixture = _Path(__file__).parent / "fixtures" / "bitbake_eventlog.json"
    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log:
        log.eventlog_path.write_bytes(fixture.read_bytes())
        # Make bitbake_events_path a directory so write_text() raises OSError.
        log.bitbake_events_path.mkdir(parents=True, exist_ok=True)
        # Make the events.jsonl write (warn() -> _emit()) fail too.
        log._events_fh = _RaisingFH()

        log.persist_bitbake_events()  # must not raise

    assert "failed to write event" in caplog.text


@pytest.mark.unit
def test_run_id_default_factory_carries_a_pid_suffix(tmp_path: Path) -> None:
    """run_id must not be the bare timestamp - two builds started in the same
    wall-clock second on one host would otherwise generate identical run_ids,
    and that value names the run directory."""
    import os

    with RunLogger(tmp_path) as log:
        assert log.run_id.startswith(f"{log.run_id[:15]}-")
        assert log.run_id == f"{log.run_id[:15]}-{os.getpid()}"


@pytest.mark.unit
def test_run_id_leading_15_chars_still_parse_as_the_start_timestamp(tmp_path: Path) -> None:
    """Consumers that need the start time (kas_build.py's eventlog watermark,
    commands/monitor.py's elapsed-time display) slice the first 15 chars
    rather than parse the whole run_id - this pins that the slice is always a
    valid ``%Y%m%d-%H%M%S`` timestamp regardless of the pid's width."""
    from datetime import datetime

    with RunLogger(tmp_path) as log:
        datetime.strptime(log.run_id[:15], "%Y%m%d-%H%M%S")  # raises on mismatch


@pytest.mark.unit
def test_persist_task_timings_never_raises_when_report_path_also_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Task 1.1/1.2: same never-raises contract for persist_task_timings.

    Forces the underlying ``task_timings.update_from_events`` write to raise
    ``OSError`` and, on top of that, forces the events.jsonl write used by
    ``warn()`` -> ``_emit()`` to fail too - neither failure may propagate.
    """
    from bakar import task_timings

    def _raise(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(task_timings, "update_from_events", _raise)

    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log:
        log._events_fh = _RaisingFH()

        log.persist_task_timings(tmp_path / "timings.json")  # must not raise

    assert "failed to persist task timings" in caplog.text


@pytest.mark.unit
def test_persist_psi_samples_writes_sibling_file(tmp_path: Path) -> None:
    """PSI samples are written to the psi_samples_path sibling file, not events.jsonl."""
    import json

    samples = [
        {"ts": "2026-07-09T00:00:00Z", "cpu": 12.0, "io": 5.0, "memory": 1.0},
        {"ts": "2026-07-09T00:00:05Z", "cpu": 40.0, "io": 8.0, "memory": 2.0},
    ]
    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log:
        log.persist_psi_samples(samples)

        assert log.psi_samples_path.is_file()
        written = json.loads(log.psi_samples_path.read_text())
        assert written == samples

    events = [json.loads(ln) for ln in log.events_path.read_text().splitlines() if ln]
    announce = [e for e in events if e.get("step") == "psi_samples"]
    assert len(announce) == 1
    assert announce[0]["event"] == "step_ok"
    # Sibling file only - the raw samples must never be folded into the
    # normalized bitbake-events.json artifact.
    assert not log.bitbake_events_path.exists()


@pytest.mark.unit
def test_persist_psi_samples_noop_for_empty_list(tmp_path: Path) -> None:
    """An empty or None sample list writes nothing and does not raise."""
    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log:
        log.persist_psi_samples(None)
        log.persist_psi_samples([])
        assert not log.psi_samples_path.exists()


@pytest.mark.unit
def test_persist_psi_samples_noop_when_unwritable(tmp_path: Path) -> None:
    """A write failure is swallowed: no raise, and no file is written."""
    samples = [{"ts": "2026-07-09T00:00:00Z", "cpu": 1.0, "io": 0.0, "memory": 0.0}]
    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log:
        # Make the target path a directory so write_text raises OSError.
        log.psi_samples_path.mkdir(parents=True, exist_ok=True)
        log.persist_psi_samples(samples)  # must not raise
        assert log.psi_samples_path.is_dir()


@pytest.mark.unit
def test_persist_disk_samples_writes_sibling_file(tmp_path: Path) -> None:
    """Disk samples are written to the disk_samples_path sibling file, not events.jsonl."""
    import json

    samples = [
        {"time": 1720000000.0, "used_bytes": 1000},
        {"time": 1720000005.0, "used_bytes": 5000},
    ]
    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log:
        log.persist_disk_samples(samples)

        assert log.disk_samples_path.is_file()
        written = json.loads(log.disk_samples_path.read_text())
        assert written == samples

    events = [json.loads(ln) for ln in log.events_path.read_text().splitlines() if ln]
    announce = [e for e in events if e.get("step") == "disk_samples"]
    assert len(announce) == 1
    assert announce[0]["event"] == "step_ok"
    # Sibling file only - the raw samples must never be folded into the
    # normalized bitbake-events.json artifact.
    assert not log.bitbake_events_path.exists()


@pytest.mark.unit
def test_persist_disk_samples_noop_for_empty_list(tmp_path: Path) -> None:
    """An empty or None sample list writes nothing and does not raise."""
    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log:
        log.persist_disk_samples(None)
        log.persist_disk_samples([])
        assert not log.disk_samples_path.exists()


@pytest.mark.unit
def test_persist_disk_samples_noop_when_unwritable(tmp_path: Path) -> None:
    """A write failure is swallowed: no raise, and no file is written."""
    samples = [{"time": 1720000000.0, "used_bytes": 1000}]
    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log:
        # Make the target path a directory so write_text raises OSError.
        log.disk_samples_path.mkdir(parents=True, exist_ok=True)
        log.persist_disk_samples(samples)  # must not raise
        assert log.disk_samples_path.is_dir()


@pytest.mark.unit
def test_iter_run_events_yields_records_in_order(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    events.write_text('{"event": "step_start", "step": "a"}\n{"event": "step_ok", "step": "a"}\n')
    assert [r["event"] for r in iter_run_events(events)] == ["step_start", "step_ok"]


@pytest.mark.unit
def test_iter_run_events_missing_file_yields_nothing(tmp_path: Path) -> None:
    stats = RunEventStats()
    assert list(iter_run_events(tmp_path / "absent.jsonl", stats=stats)) == []
    assert stats.skipped == 0


@pytest.mark.unit
def test_iter_run_events_skips_truncated_final_line(tmp_path: Path) -> None:
    """An interrupted build's half-written last line must not hide the prefix."""
    events = tmp_path / "events.jsonl"
    events.write_text('{"event": "step_start", "step": "kas_build"}\n{"event": "step_')
    stats = RunEventStats()
    records = list(iter_run_events(events, stats=stats))
    assert [r["step"] for r in records] == ["kas_build"]
    assert stats.skipped == 1


@pytest.mark.unit
def test_iter_run_events_distinguishes_corrupt_from_empty(tmp_path: Path) -> None:
    empty = tmp_path / "empty.jsonl"
    empty.write_text("")
    corrupt = tmp_path / "corrupt.jsonl"
    corrupt.write_text("not json\nalso not json\n")

    empty_stats = RunEventStats()
    corrupt_stats = RunEventStats()
    assert list(iter_run_events(empty, stats=empty_stats)) == []
    assert list(iter_run_events(corrupt, stats=corrupt_stats)) == []
    assert empty_stats.skipped == 0
    assert corrupt_stats.skipped == 2


@pytest.mark.unit
def test_iter_run_events_skips_non_object_json(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    events.write_text('42\n{"event": "step_ok"}\n')
    stats = RunEventStats()
    assert [r["event"] for r in iter_run_events(events, stats=stats)] == ["step_ok"]
    assert stats.skipped == 1


@pytest.mark.unit
def test_last_run_event_returns_final_match(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    events.write_text(
        '{"event": "step_fail", "step": "sync"}\n'
        '{"event": "step_ok", "step": "gen_kas"}\n'
        '{"event": "step_fail", "step": "kas_build"}\n'
    )
    last = last_run_event(events, lambda rec: rec.get("event") == "step_fail")
    assert last is not None
    assert last["step"] == "kas_build"


@pytest.mark.unit
def test_last_run_event_none_when_no_match(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    events.write_text('{"event": "step_ok", "step": "sync"}\n')
    assert last_run_event(events, lambda rec: rec.get("event") == "step_fail") is None


@pytest.mark.unit
@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        ([{"event": "run_end", "exit_code": 0}], 0),
        ([{"event": "run_error", "exit_code": 2}], 2),
        ([{"event": "run_error", "exit_code": 2}, {"event": "run_end", "exit_code": 0}], 0),
        ([{"event": "run_end", "exit_code": 0}, {"event": "run_error", "exit_code": 2}], 2),
        ([{"event": "run_end", "exit_code": True}], None),
        ([{"event": "run_end", "exit_code": "0"}], None),
        ([{"event": "run_end"}], None),
        ([{"event": "step_ok", "exit_code": 0}], None),
    ],
)
def test_terminal_exit_code(tmp_path: Path, lines: list[dict[str, Any]], expected: int | None) -> None:
    (tmp_path / "events.jsonl").write_text("".join(json.dumps(rec) + "\n" for rec in lines))
    assert terminal_exit_code(tmp_path) == expected


@pytest.mark.unit
def test_terminal_exit_code_none_without_events_file(tmp_path: Path) -> None:
    assert terminal_exit_code(tmp_path) is None


@pytest.mark.unit
def test_check_start_and_check_end_write_events_only(tmp_path: Path) -> None:
    """check_start/check_end must write to events.jsonl and skip the console.

    Doctor already prints a summary table for check results, so unlike
    step_start/step_ok these emitters must not touch console.log or the
    Rich console.
    """
    runs_dir = tmp_path / "runs"
    with RunLogger(runs_dir) as log, patch.object(log.console, "print") as mock_print:
        log.check_start("nfs_cache_writable")
        log.check_end("nfs_cache_writable", status="ok", severity="warn", seconds=0.42)
        calls = [str(c) for c in mock_print.call_args_list]

    import json

    events = [json.loads(ln) for ln in log.events_path.read_text().splitlines() if ln]
    check_events = [e for e in events if e.get("event") in {"check_start", "check_end"}]
    assert len(check_events) == 2

    start, end = check_events
    assert start["event"] == "check_start"
    assert start["check"] == "nfs_cache_writable"

    assert end["event"] == "check_end"
    assert end["check"] == "nfs_cache_writable"
    assert end["status"] == "ok"
    assert end["severity"] == "warn"
    assert end["seconds"] == 0.42

    # No console-log header and no Rich console output for either call.
    assert not log.console_path.read_text()
    header_calls = [c for c in calls if "──" in c]
    assert len(header_calls) == 0, f"header marker was emitted to Rich console: {calls}"


def _set_tz(monkeypatch: pytest.MonkeyPatch, tz: str) -> None:
    monkeypatch.setenv("TZ", tz)
    time.tzset()


@pytest.fixture
def _restore_tz(monkeypatch: pytest.MonkeyPatch):
    """Re-read the TZ environment after monkeypatch has restored it."""
    yield
    monkeypatch.undo()
    time.tzset()


def test_run_id_prefix_is_utc_timestamp_then_pid() -> None:
    import os
    import re

    # The field has a default_factory, but dataclasses types it as _MISSING_TYPE.
    rid = RunLogger.__dataclass_fields__["run_id"].default_factory()  # ty: ignore[not-callable]
    assert re.fullmatch(r"\d{8}-\d{6}-" + str(os.getpid()), rid)
    assert run_id_epoch(rid) is not None


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset")
@pytest.mark.parametrize("tz", ["America/New_York", "Asia/Tokyo", "UTC"])
@pytest.mark.usefixtures("_restore_tz")
def test_run_id_epoch_parses_prefix_as_utc_and_rejects_others(monkeypatch: pytest.MonkeyPatch, tz: str) -> None:
    _set_tz(monkeypatch, tz)
    assert run_id_epoch("20260102-030405-77") == 1767323045
    assert run_id_epoch("20260102-030405") == 1767323045


@pytest.mark.unit
@pytest.mark.parametrize(
    "bad", ["", "latest", "2026010-2030405-1", "20261301-030405", "x0260102-030405", "20260102_030405"]
)
def test_run_id_epoch_rejects_malformed_names(bad: str) -> None:
    assert run_id_epoch(bad) is None


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset")
@pytest.mark.parametrize("tz", ["America/New_York", "Asia/Tokyo", "UTC"])
@pytest.mark.usefixtures("_restore_tz")
def test_run_id_epoch_pins_utc_epochs_under_any_tz(monkeypatch: pytest.MonkeyPatch, tz: str) -> None:
    """The same id resolves to one exact instant whatever the host zone, including the US fall-back hour."""
    _set_tz(monkeypatch, tz)
    assert run_id_epoch("20260102-030405-1") == 1767323045
    assert run_id_epoch("20260716-120500-1") == 1784203500
    assert run_id_epoch("20261101-013000-1") == 1793496600
    assert run_id_epoch("20261101-083000-1") == 1793521800
    assert run_id_epoch("20261101-0130") is None


class _FrozenDatetime(datetime):
    """datetime whose now() is a fixed UTC instant, ignoring the host zone."""

    @classmethod
    def now(cls, tz=None):
        return cls(2026, 3, 4, 5, 6, 7, tzinfo=UTC).astimezone(tz)


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset")
@pytest.mark.usefixtures("_restore_tz")
def test_run_id_timestamp_is_utc_on_a_host_west_of_utc(monkeypatch: pytest.MonkeyPatch) -> None:
    from bakar import observability

    _set_tz(monkeypatch, "America/Costa_Rica")
    monkeypatch.setattr(observability, "datetime", _FrozenDatetime)
    # The field has a default_factory, but dataclasses types it as _MISSING_TYPE.
    rid = RunLogger.__dataclass_fields__["run_id"].default_factory()  # ty: ignore[not-callable]
    assert rid.startswith("20260304-050607-")


def test_run_id_shape_is_unchanged_by_the_utc_clock() -> None:
    import re

    # The field has a default_factory, but dataclasses types it as _MISSING_TYPE.
    rid = RunLogger.__dataclass_fields__["run_id"].default_factory()  # ty: ignore[not-callable]
    assert re.fullmatch(r"\d{8}-\d{6}-\d+", rid)
    assert len(rid[:15]) == len(f"{datetime.now(UTC):{RUN_ID_TS_FORMAT}}") == 15


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset")
@pytest.mark.usefixtures("_restore_tz")
def test_run_id_round_trips_to_creation_time(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_tz(monkeypatch, "America/Costa_Rica")
    before = time.time()
    # The field has a default_factory, but dataclasses types it as _MISSING_TYPE.
    rid = RunLogger.__dataclass_fields__["run_id"].default_factory()  # ty: ignore[not-callable]
    epoch = run_id_epoch(rid)
    assert epoch is not None
    assert abs(epoch - before) < 2


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset")
@pytest.mark.usefixtures("_restore_tz")
def test_run_started_epoch_elapsed_time_is_correct_west_of_utc(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import calendar

    from bakar.commands._run_roots import _run_started_epoch

    _set_tz(monkeypatch, "America/Costa_Rica")
    run_dir = tmp_path / "20260304-050607-4242"
    run_dir.mkdir()
    started = calendar.timegm((2026, 3, 4, 5, 6, 7))
    monkeypatch.setattr(time, "time", lambda: started + 10.0)
    epoch = _run_started_epoch(run_dir)
    assert epoch is not None
    assert time.time() - epoch == 10.0


def _write_events(run_dir: Path, *records: dict[str, Any]) -> None:
    import json

    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "events.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))


@pytest.mark.unit
def test_feed_ready_round_trips_through_last_feed_ready(tmp_path: Path) -> None:
    from bakar.run_records import last_feed_ready

    with RunLogger(tmp_path / "runs") as log:
        log.feed_ready(["htop", "mc:jetson-l4t:nvidia-kernel-oot"], "2026-wrynose/local")
        run_dir = log.run_dir
    assert last_feed_ready(run_dir) == {
        "recipes": ["htop", "mc:jetson-l4t:nvidia-kernel-oot"],
        "codename": "2026-wrynose/local",
    }


@pytest.mark.unit
def test_feed_ready_takes_the_latest_event(tmp_path: Path) -> None:
    from bakar.run_records import last_feed_ready

    run_dir = tmp_path / "run"
    _write_events(
        run_dir,
        {"event": "feed_ready", "recipes": ["vim"], "codename": "2024-scarthgap/local"},
        {"event": "feed_ready", "recipes": ["htop"], "codename": "2026-wrynose/local"},
    )
    assert last_feed_ready(run_dir) == {"recipes": ["htop"], "codename": "2026-wrynose/local"}


@pytest.mark.unit
def test_last_feed_ready_is_none_without_the_event(tmp_path: Path) -> None:
    from bakar.run_records import last_feed_ready

    with RunLogger(tmp_path / "runs") as log:
        log.build_config("generic", "qemux86-64", "host", None)
        run_dir = log.run_dir
    assert last_feed_ready(run_dir) is None
    assert last_feed_ready(tmp_path / "no-such-run") is None


@pytest.mark.unit
@pytest.mark.parametrize("recipes", [[], ["htop", 3], ["htop", ""], "htop", None, {"htop": 1}])
def test_last_feed_ready_is_none_for_malformed_recipes(tmp_path: Path, recipes: object) -> None:
    from bakar.run_records import last_feed_ready

    run_dir = tmp_path / "run"
    _write_events(run_dir, {"event": "feed_ready", "recipes": recipes, "codename": "2026-wrynose/local"})
    assert last_feed_ready(run_dir) is None


@pytest.mark.unit
@pytest.mark.parametrize("codename", [None, 42, ["2026-wrynose/local"]])
def test_last_feed_ready_codename_is_none_when_not_a_string(tmp_path: Path, codename: object) -> None:
    from bakar.run_records import last_feed_ready

    run_dir = tmp_path / "run"
    _write_events(run_dir, {"event": "feed_ready", "recipes": ["htop"], "codename": codename})
    assert last_feed_ready(run_dir) == {"recipes": ["htop"], "codename": None}


@pytest.mark.unit
def test_feed_ready_raises_when_the_events_file_cannot_be_written(tmp_path: Path) -> None:
    with RunLogger(tmp_path / "runs") as log:
        real = log._events_fh
        log._events_fh = _RaisingFH()
        try:
            with pytest.raises(OSError, match="disk full"):
                log.feed_ready(["htop"], None)
        finally:
            log._events_fh = real


@pytest.mark.unit
def test_feed_ready_raises_on_a_closed_events_file(tmp_path: Path) -> None:
    with RunLogger(tmp_path / "runs") as log:
        log._events_fh.close()
        with pytest.raises(OSError, match="feed_ready"):
            log.feed_ready(["htop"], None)


@pytest.mark.unit
def test_feed_ready_raises_before_the_run_is_entered(tmp_path: Path) -> None:
    with pytest.raises(OSError, match="not open"):
        RunLogger(tmp_path / "runs").feed_ready(["htop"], None)


_REFUSAL = "1 repository blocks this build:\n  meta-x (/p): carries kas patches [x]"


@pytest.mark.unit
def test_run_error_writes_the_message_to_console_log_only(tmp_path: Path) -> None:
    import re

    from bakar import observability

    runs_dir = tmp_path / "runs"
    # Patched outside the `with` so it is still patched when the logger exits.
    with (
        patch.object(observability.console, "print") as mock_print,
        pytest.raises(RuntimeError),
        RunLogger(runs_dir) as log,
    ):
        raise RuntimeError(_REFUSAL)
    lines = log.console_path.read_text().splitlines()
    header = re.compile(r"^── \[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\] run_error ──$")
    idx = next(i for i, ln in enumerate(lines) if header.match(ln))
    section = "\n".join(lines[idx + 1 :])
    assert section.startswith("Traceback")
    assert section.endswith(f"RuntimeError: {_REFUSAL}")
    mock_print.assert_not_called()


@pytest.mark.unit
def test_run_error_event_keeps_its_fields(tmp_path: Path) -> None:
    import json

    with pytest.raises(RuntimeError), RunLogger(tmp_path / "runs") as log:
        raise RuntimeError(_REFUSAL)
    events = [json.loads(ln) for ln in log.events_path.read_text().splitlines() if ln]
    (rec,) = [e for e in events if e["event"] == "run_error"]
    assert rec["error"] == _REFUSAL
    assert rec["error_type"] == "RuntimeError"
    assert rec["exit_code"] == 1


@pytest.mark.unit
@pytest.mark.parametrize(
    "exc",
    [
        None,
        typer.Exit(code=1),
        typer.Exit(code=0),
        SystemExit(2),
        KeyboardInterrupt(),
        click.exceptions.Exit(2),
        KasYamlError(""),
    ],
    ids=["clean", "typer-exit-1", "typer-exit-0", "systemexit-2", "keyboard-interrupt", "click-exit-2", "bakar-empty"],
)
def test_deliberate_exits_write_no_run_error_section(tmp_path: Path, exc: BaseException | None) -> None:
    runs_dir = tmp_path / "runs"
    if exc is None:
        with RunLogger(runs_dir) as log:
            pass
    else:
        with pytest.raises(type(exc)), RunLogger(runs_dir) as log:
            raise exc
    assert log.console_path.read_text() == ""


@pytest.mark.unit
def test_systemexit_with_text_writes_that_text(tmp_path: Path) -> None:
    with pytest.raises(SystemExit), RunLogger(tmp_path / "runs") as log:
        raise SystemExit("boom")
    lines = log.console_path.read_text().splitlines()
    assert "run_error" in lines[0]
    assert lines[1] == "SystemExit: boom"


def _run_error_section(tmp_path: Path, exc: Exception) -> list[str]:
    """End a run on ``exc`` and return the console.log lines below the ``run_error`` header."""
    with pytest.raises(type(exc)), RunLogger(tmp_path / "runs") as log:
        raise exc
    lines = log.console_path.read_text().splitlines()
    assert "run_error" in lines[0]
    return lines[1:]


@pytest.mark.unit
def test_unexpected_exception_section_names_the_raising_file(tmp_path: Path) -> None:
    section = _run_error_section(tmp_path, KeyError("MACHINE"))
    assert section[0].startswith("Traceback")
    assert any(__file__ in ln for ln in section)
    assert section[-1] == "KeyError: 'MACHINE'"


@pytest.mark.unit
def test_empty_assertion_error_writes_its_traceback(tmp_path: Path) -> None:
    section = _run_error_section(tmp_path, AssertionError())
    assert section[0].startswith("Traceback")
    assert section[-1] == "AssertionError"


@pytest.mark.unit
def test_traceback_with_a_non_utf8_path_is_still_written(tmp_path: Path) -> None:
    section = _run_error_section(tmp_path, OSError("no such file: /srv/\udcff"))
    assert section[0].startswith("Traceback")
    assert section[-1] == "OSError: no such file: /srv/\\udcff"


@pytest.mark.unit
def test_bakar_error_type_keeps_its_one_line(tmp_path: Path) -> None:
    assert _run_error_section(tmp_path, KasYamlError("bad overlay")) == ["KasYamlError: bad overlay"]


@pytest.mark.unit
def test_click_error_type_keeps_its_one_line(tmp_path: Path) -> None:
    assert _run_error_section(tmp_path, click.UsageError("no such option")) == ["UsageError: no such option"]


@pytest.mark.unit
def test_run_error_failure_reads_type_and_text() -> None:
    rec = {"event": "run_error", "error_type": "RuntimeError", "error": "boom"}
    assert run_error_failure(rec) == ("RuntimeError", "boom")


@pytest.mark.unit
@pytest.mark.parametrize("error", ["", 3, None, "absent"])
def test_run_error_failure_without_usable_text(error: object) -> None:
    rec: dict[str, Any] = {"event": "run_error", "error_type": "RuntimeError"}
    if error != "absent":
        rec["error"] = error
    assert run_error_failure(rec) == ("RuntimeError", None)


@pytest.mark.unit
@pytest.mark.parametrize("rec", [{}, {"error_type": ""}, {"error_type": 3}])
def test_run_error_failure_without_a_type_is_none(rec: dict) -> None:
    assert run_error_failure(rec) is None


class _FullDisk:
    """Stands in for ``console_path``: every open fails like a full filesystem."""

    def open(self, *_a: Any, **_kw: Any) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")


@pytest.mark.unit
def test_unopenable_console_log_does_not_change_the_raised_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    with pytest.raises(RuntimeError, match="boom"), RunLogger(tmp_path / "runs") as log:
        # After entry: the file handler is built from console_path on entry.
        monkeypatch.setattr(type(log), "console_path", property(lambda _self: _FullDisk()))
        raise RuntimeError("boom")
    events = [json.loads(ln) for ln in log.events_path.read_text().splitlines() if ln]
    assert [e["event"] for e in events if e["event"] == "run_error"] == ["run_error"]


@pytest.mark.unit
def test_undecodable_message_does_not_change_the_raised_exception(tmp_path: Path) -> None:
    import json

    with pytest.raises(RuntimeError, match="bad"), RunLogger(tmp_path / "runs") as log:
        raise RuntimeError("bad path /x/\udcff")
    events = [json.loads(ln) for ln in log.events_path.read_text().splitlines() if ln]
    assert events[-1]["event"] == "run_error"


@pytest.mark.unit
@pytest.mark.parametrize("reason", ["path [/x] missing", "bad [red] tag", "open [bracket"])
def test_step_fail_and_skip_record_a_reason_that_looks_like_markup(tmp_path: Path, reason: str) -> None:
    import json

    with RunLogger(tmp_path / "runs") as log:
        log.step_fail("probe", reason, error=reason)
        log.step_skip("probe2", reason)
    events = [json.loads(ln) for ln in log.events_path.read_text().splitlines() if ln]
    assert [e["reason"] for e in events if e["event"] in ("step_fail", "step_skip")] == [reason, reason]


@pytest.mark.unit
def test_env_snapshot_masks_credentials_and_keeps_dispatch_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = {
        "BB_HASHSERVE_PASSWORD": "hunter2-hashserve",
        "BAKAR_FEED_TOKEN": "hunter2-token",
        "SSTATE_MIRRORS": "file://.* https://u:hunter2-url@h/sstate/PATH",
        "BB_GIT_SHALLOW_FETCH_EXTRA_OPTIONS": "hunter2-options",
        "BAKAR_DISPATCH_KAS": "/ws/kas/a.yml:/ws/kas/b.yml",
        "BAKAR_DISPATCH_WORKSPACE": "/ws",
        "DL_DIR": "/srv/downloads",
    }
    for name, value in recorded.items():
        monkeypatch.setenv(name, value)

    with RunLogger(tmp_path / "runs") as log:
        content = log.env_snapshot_path.read_text()

    assert "hunter2" not in content
    lines = content.splitlines()
    assert "BB_HASHSERVE_PASSWORD=***" in lines
    assert "SSTATE_MIRRORS=file://.* https://***@h/sstate/PATH" in lines
    for name in ("BAKAR_DISPATCH_KAS", "BAKAR_DISPATCH_WORKSPACE", "DL_DIR"):
        assert f"{name}={recorded[name]}" in lines
