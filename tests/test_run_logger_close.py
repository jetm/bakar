"""RunLogger on a full disk, and run ids issued by one process."""

from __future__ import annotations

import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from bakar import observability
from bakar.observability import RunLogger

pytestmark = pytest.mark.unit

needs_dev_full = pytest.mark.skipif(not Path("/dev/full").exists(), reason="needs /dev/full")


def _fill_disk(log: RunLogger) -> list[logging.Handler]:
    """Point the events file and console.log at a device that refuses every flush."""
    log._events_fh.close()
    log._events_fh = Path("/dev/full").open("w")  # noqa: SIM115 - __exit__ closes it
    handlers = list(log._logger.handlers)
    for handler in handlers:
        if isinstance(handler, logging.FileHandler):
            previous = handler.setStream(Path("/dev/full").open("w"))  # noqa: SIM115 - __exit__ closes it
            assert previous is not None
            previous.close()
    return handlers


@needs_dev_full
def test_exit_on_full_disk_is_quiet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(logging, "raiseExceptions", False)

    with RunLogger(tmp_path / "runs") as log:
        handlers = _fill_disk(log)
        log.info("lost")

    assert handlers
    assert log._logger.handlers == []
    assert log._events_fh.closed


@needs_dev_full
def test_exit_on_full_disk_keeps_the_original_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(logging, "raiseExceptions", False)

    with pytest.raises(RuntimeError, match="build broke"), RunLogger(tmp_path / "runs") as log:
        _fill_disk(log)
        raise RuntimeError("build broke")


def test_run_ids_in_one_second_are_unique_and_keep_their_shape(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2031, 5, 6, 23, 59, 59, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(observability, "datetime", Frozen)

    ids = [RunLogger(tmp_path / "runs").run_id for _ in range(3)]

    pid = os.getpid()
    assert ids == [f"20310506-235959-{pid}", f"20310507-000000-{pid}", f"20310507-000001-{pid}"]
    assert all(re.fullmatch(r"\d{8}-\d{6}-\d+", rid) for rid in ids)
