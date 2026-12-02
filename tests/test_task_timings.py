"""Tests for :mod:`bakar.task_timings`.

Cover the Welford accumulator, the JSON read/write round-trip with the
exact file schema, the duration-extraction skip rules against the
``bitbake-events.json`` artifact shape, and the all-errors-return-empty
contract of :func:`load_baselines`.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from bakar import task_timings


@pytest.mark.unit
def test_default_path_is_under_state() -> None:
    assert Path.home() / ".local/state/bakar/task-timings.json" == task_timings.DEFAULT_TIMINGS_PATH


@pytest.mark.unit
def test_load_baselines_missing_file_returns_empty(tmp_path: Path) -> None:
    assert task_timings.load_baselines(tmp_path / "absent.json") == {}


@pytest.mark.unit
def test_load_baselines_malformed_json_returns_empty(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert task_timings.load_baselines(bad) == {}


@pytest.mark.unit
def test_load_baselines_missing_keys_returns_empty(tmp_path: Path) -> None:
    f = tmp_path / "t.json"
    f.write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
    assert task_timings.load_baselines(f) == {}


@pytest.mark.unit
def test_load_baselines_single_sample_zero_stddev(tmp_path: Path) -> None:
    f = tmp_path / "t.json"
    f.write_text(
        json.dumps({"schema_version": 2, "tasks": {"glibc:do_compile": {"count": 1, "mean": 10.0, "m2": 0.0}}}),
        encoding="utf-8",
    )
    baselines = task_timings.load_baselines(f)
    assert baselines == {"glibc:do_compile": (10.0, 0.0)}


@pytest.mark.unit
def test_load_baselines_sample_stddev(tmp_path: Path) -> None:
    # Two samples 10 and 20: mean 15, m2 = 50, sample var = 50/1 = 50.
    f = tmp_path / "t.json"
    f.write_text(
        json.dumps({"schema_version": 2, "tasks": {"glibc:do_compile": {"count": 2, "mean": 15.0, "m2": 50.0}}}),
        encoding="utf-8",
    )
    mean, stddev = task_timings.load_baselines(f)["glibc:do_compile"]
    assert mean == 15.0
    assert stddev == pytest.approx(math.sqrt(50.0))


@pytest.mark.unit
def test_welford_matches_batch_statistics() -> None:
    samples = [4.0, 8.0, 15.0, 16.0, 23.0, 42.0]
    entry: dict = {}
    for x in samples:
        task_timings._welford_update(entry, x)

    n = len(samples)
    expected_mean = sum(samples) / n
    expected_m2 = sum((x - expected_mean) ** 2 for x in samples)

    assert entry["count"] == n
    assert entry["mean"] == pytest.approx(expected_mean)
    assert entry["m2"] == pytest.approx(expected_m2)
    assert entry["min"] == min(samples)
    assert entry["max"] == max(samples)


@pytest.mark.unit
def test_welford_first_sample_defaults() -> None:
    entry: dict = {}
    task_timings._welford_update(entry, 7.0)
    assert entry == {"count": 1, "mean": 7.0, "m2": 0.0, "min": 7.0, "max": 7.0}


def _write_events(path: Path, tasks: list[dict]) -> None:
    path.write_text(json.dumps({"schema_version": 1, "tasks": tasks}), encoding="utf-8")


@pytest.mark.unit
def test_update_from_events_creates_file_and_parent(tmp_path: Path) -> None:
    events = tmp_path / "bitbake-events.json"
    _write_events(events, [{"recipe": "glibc-2.39-r0", "task": "do_compile", "started": 100.0, "completed": 130.0}])
    timings = tmp_path / "nested" / "task-timings.json"

    task_timings.update_from_events(events, timings)

    assert timings.is_file()
    data = json.loads(timings.read_text(encoding="utf-8"))
    assert data["schema_version"] == 2
    entry = data["tasks"]["glibc:do_compile"]
    assert entry["count"] == 1
    assert entry["mean"] == pytest.approx(30.0)
    assert entry["min"] == pytest.approx(30.0)
    assert entry["max"] == pytest.approx(30.0)


@pytest.mark.unit
def test_update_from_events_skips_missing_and_negative(tmp_path: Path) -> None:
    events = tmp_path / "events.json"
    _write_events(
        events,
        [
            {"recipe": "glibc-2.39-r0", "task": "do_compile", "started": 100.0, "completed": 130.0},
            {"recipe": "a-1.0-r0", "task": "do_install", "started": None, "completed": 5.0},
            {"recipe": "b-1.0-r0", "task": "do_fetch", "started": 5.0, "completed": None},
            {"recipe": "c-1.0-r0", "task": "do_clock_skew", "started": 200.0, "completed": 190.0},
            {"recipe": "x", "started": 1.0, "completed": 2.0},
        ],
    )
    timings = tmp_path / "t.json"
    task_timings.update_from_events(events, timings)

    data = json.loads(timings.read_text(encoding="utf-8"))
    assert set(data["tasks"]) == {"glibc:do_compile"}


@pytest.mark.unit
def test_update_from_events_accumulates_across_calls(tmp_path: Path) -> None:
    timings = tmp_path / "t.json"
    for completed in (110.0, 130.0):
        events = tmp_path / "events.json"
        _write_events(
            events, [{"recipe": "glibc-2.39-r0", "task": "do_compile", "started": 100.0, "completed": completed}]
        )
        task_timings.update_from_events(events, timings)

    baselines = task_timings.load_baselines(timings)
    mean, stddev = baselines["glibc:do_compile"]
    # Durations 10 and 30: mean 20, sample stddev sqrt(200).
    assert mean == pytest.approx(20.0)
    assert stddev == pytest.approx(math.sqrt(200.0))


@pytest.mark.unit
def test_update_from_events_tolerates_malformed_existing(tmp_path: Path) -> None:
    timings = tmp_path / "t.json"
    timings.write_text("garbage{", encoding="utf-8")
    events = tmp_path / "events.json"
    _write_events(events, [{"recipe": "glibc-2.39-r0", "task": "do_compile", "started": 100.0, "completed": 110.0}])

    task_timings.update_from_events(events, timings)

    data = json.loads(timings.read_text(encoding="utf-8"))
    assert data["tasks"]["glibc:do_compile"]["count"] == 1


@pytest.mark.unit
def test_update_from_events_missing_artifact_is_noop(tmp_path: Path) -> None:
    timings = tmp_path / "t.json"
    task_timings.update_from_events(tmp_path / "absent.json", timings)
    assert not timings.exists()


@pytest.mark.unit
def test_baseline_key_strips_pf_version() -> None:
    assert task_timings.baseline_key("glibc-2.39-r0", "do_compile") == "glibc:do_compile"
    assert task_timings.baseline_key("busybox-1.36.1-r0", "do_fetch") == "busybox:do_fetch"
    assert task_timings.baseline_key("gcc-cross-x86_64-13.2-r0", "do_compile") == "gcc-cross-x86_64:do_compile"
    # No version suffix: PF used verbatim. Empty recipe keeps the separator.
    assert task_timings.baseline_key("weird-pf", "do_x") == "weird-pf:do_x"
    assert task_timings.baseline_key("", "do_x") == ":do_x"


@pytest.mark.unit
def test_load_baselines_discards_old_schema_version(tmp_path: Path) -> None:
    f = tmp_path / "t.json"
    f.write_text(
        json.dumps({"schema_version": 1, "tasks": {"do_compile": {"count": 5, "mean": 9.0, "m2": 0.0}}}),
        encoding="utf-8",
    )
    assert task_timings.load_baselines(f) == {}


@pytest.mark.unit
def test_update_from_events_discards_old_schema_version(tmp_path: Path) -> None:
    timings = tmp_path / "t.json"
    timings.write_text(
        json.dumps({"schema_version": 1, "tasks": {"do_compile": {"count": 5, "mean": 9.0, "m2": 0.0}}}),
        encoding="utf-8",
    )
    events = tmp_path / "events.json"
    _write_events(events, [{"recipe": "glibc-2.39-r0", "task": "do_compile", "started": 100.0, "completed": 110.0}])

    task_timings.update_from_events(events, timings)

    data = json.loads(timings.read_text(encoding="utf-8"))
    # v1 bare-task data discarded wholesale; only the v2 recipe-keyed entry remains.
    assert data["schema_version"] == 2
    assert set(data["tasks"]) == {"glibc:do_compile"}
    assert data["tasks"]["glibc:do_compile"]["count"] == 1


@pytest.mark.unit
def test_timings_path_scoped_per_workspace_machine_mode(tmp_path: Path) -> None:
    a = task_timings.timings_path_for(tmp_path / "peridio-ws", "imx8mp-var-dart")
    b = task_timings.timings_path_for(tmp_path / "variscite-ws", "imx8mp-var-dart")
    c = task_timings.timings_path_for(tmp_path / "peridio-ws", "qemux86-64")
    d = task_timings.timings_path_for(tmp_path / "peridio-ws", "imx8mp-var-dart", host_mode=True)
    # Different workspace, machine, or mode -> different baseline file.
    assert len({a, b, c, d}) == 4
    # Same context -> deterministic path.
    assert a == task_timings.timings_path_for(tmp_path / "peridio-ws", "imx8mp-var-dart")
    assert a.name.endswith("-imx8mp-var-dart-container.json")
    assert d.name.endswith("-host.json")


@pytest.mark.unit
def test_a_non_finite_duration_never_reaches_the_baseline_store(tmp_path: Path) -> None:
    """`nan < 0` is False, so a bare sign check retains a non-finite duration.

    This one persists. A NaN folded into the baseline store is not a wrong
    number rendered once - it is written to disk and poisons every later
    comparison against that baseline. `json.loads` accepts `NaN` and
    `Infinity` natively, so a malformed or truncated events artifact reaches
    this path without anything exotic.
    """
    events = tmp_path / "bitbake-events.json"
    events.write_text(
        json.dumps(
            {
                "tasks": [
                    {"recipe": "a-1.0-r0", "task": "do_compile", "started": 0.0, "completed": float("nan")},
                    {"recipe": "b-1.0-r0", "task": "do_compile", "started": 0.0, "completed": 10.0},
                ]
            }
        )
    )
    timings = tmp_path / "timings.json"

    task_timings.update_from_events(events, timings)

    raw = timings.read_text() if timings.exists() else "{}"
    assert "NaN" not in raw
    assert "Infinity" not in raw
    for value in _all_numbers(json.loads(raw)):
        assert math.isfinite(value)


def _all_numbers(node: object) -> list[float]:
    """Every numeric leaf under ``node``, so the assertion cannot miss a nesting."""
    if isinstance(node, bool):
        return []
    if isinstance(node, int | float):
        return [float(node)]
    if isinstance(node, dict):
        return [n for v in node.values() for n in _all_numbers(v)]
    if isinstance(node, list):
        return [n for v in node for n in _all_numbers(v)]
    return []


def _one_task_events(path: Path, recipe: str, completed: float) -> Path:
    _write_events(path, [{"recipe": recipe, "task": "do_compile", "started": 100.0, "completed": completed}])
    return path


@pytest.mark.unit
def test_interrupted_write_keeps_previous_store_and_baselines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    timings = tmp_path / "t.json"
    task_timings.update_from_events(_one_task_events(tmp_path / "e1.json", "glibc-2.39-r0", 110.0), timings)
    before = timings.read_text(encoding="utf-8")

    def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(task_timings.json, "dump", boom)
    with pytest.raises(RuntimeError):
        task_timings.update_from_events(_one_task_events(tmp_path / "e2.json", "glibc-2.39-r0", 130.0), timings)
    monkeypatch.undo()

    assert timings.read_text(encoding="utf-8") == before
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.startswith("t.json.") and p.suffix != ".lock"]
    assert leftovers == []

    task_timings.update_from_events(_one_task_events(tmp_path / "e3.json", "glibc-2.39-r0", 130.0), timings)
    mean, _ = task_timings.load_baselines(timings)["glibc:do_compile"]
    assert mean == pytest.approx(20.0)


@pytest.mark.unit
def test_sequential_updates_both_persist(tmp_path: Path) -> None:
    timings = tmp_path / "t.json"
    task_timings.update_from_events(_one_task_events(tmp_path / "e1.json", "aaa-1.0-r0", 110.0), timings)
    task_timings.update_from_events(_one_task_events(tmp_path / "e2.json", "bbb-1.0-r0", 110.0), timings)
    assert {"aaa:do_compile", "bbb:do_compile"} <= set(task_timings.load_baselines(timings))


@pytest.mark.unit
def test_concurrent_updates_do_not_lose_each_other(tmp_path: Path) -> None:
    import threading

    timings = tmp_path / "t.json"
    n = 8
    barrier = threading.Barrier(n)
    errors: list[BaseException] = []

    def work(i: int) -> None:
        events = _one_task_events(tmp_path / f"e{i}.json", f"recipe{i}-1.0-r0", 110.0)
        try:
            barrier.wait()
            task_timings.update_from_events(events, timings)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    baselines = task_timings.load_baselines(timings)
    assert {f"recipe{i}:do_compile" for i in range(n)} <= set(baselines)
