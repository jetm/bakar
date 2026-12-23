"""Daemon stderr logs are readable by their owner only."""

from __future__ import annotations

import os
import stat
from typing import TYPE_CHECKING

import pytest

from bakar import daemon_log

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


def _spawn(log: Path) -> None:
    with daemon_log.stderr_target("sccache", log.parent) as fh:
        assert fh is not None
        fh.write(b"new\n")


def _refuse(log: Path) -> None:
    daemon_log.record_refusal(log, log.parent, "new")


def _refuse_append(log: Path) -> None:
    daemon_log.record_refusal(log, log.parent, "new", append=True)


@pytest.fixture
def log(tmp_path: Path) -> Path:
    return daemon_log.stderr_log_path("sccache", tmp_path)


@pytest.mark.parametrize("write", [_spawn, _refuse, _refuse_append])
@pytest.mark.parametrize("existing", [False, True], ids=["new", "world-readable"])
def test_log_is_owner_only(log: Path, write: Callable[[Path], None], *, existing: bool) -> None:
    if existing:
        log.write_bytes(b"old\n")
        log.chmod(0o644)

    # A permissive umask, so the mode comes from bakar and not from the environment.
    previous = os.umask(0)
    try:
        write(log)
    finally:
        os.umask(previous)

    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert log.read_bytes().endswith(b"new\n")


def test_log_that_cannot_be_made_private_is_not_used(log: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The spawn goes on without a log, and the descriptor is closed."""
    opened: list[int] = []

    def refuse(fd: int, _mode: int) -> None:
        opened.append(fd)
        raise PermissionError

    monkeypatch.setattr(os, "fchmod", refuse)

    with daemon_log.stderr_target("sccache", log.parent) as fh:
        assert fh is None

    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(opened[0])
