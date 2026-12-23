"""The sccache daemon's stderr log is readable by its owner only."""

from __future__ import annotations

import os
import stat
from typing import TYPE_CHECKING

import pytest

from bakar import daemon_log

if TYPE_CHECKING:
    from pathlib import Path


def _write(log: Path, *, private: bool) -> None:
    # A permissive umask, so the mode comes from bakar and not from the environment.
    previous = os.umask(0o002)
    try:
        with daemon_log.stderr_target("sccache", log.parent, log_path=log, private=private) as fh:
            assert fh is not None
            fh.write(b"new\n")
    finally:
        os.umask(previous)


@pytest.fixture
def log(tmp_path: Path) -> Path:
    return daemon_log.stderr_log_path("sccache", tmp_path)


@pytest.mark.parametrize("existing", [False, True], ids=["new", "world-readable"])
def test_a_private_log_is_owner_only(log: Path, *, existing: bool) -> None:
    if existing:
        log.write_bytes(b"old\n")
        log.chmod(0o644)

    _write(log, private=True)

    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert log.read_bytes() == b"new\n"


def test_a_private_log_is_a_new_file(log: Path) -> None:
    """A reader that already had the old log open sees nothing written afterwards."""
    log.write_bytes(b"old\n")

    with log.open("rb") as earlier:
        _write(log, private=True)

        assert earlier.read() == b"old\n"


def test_a_shared_log_keeps_its_group_access(log: Path) -> None:
    """The hash server and PR logs sit in an sstate directory several users share."""
    _write(log, private=False)

    assert stat.S_IMODE(log.stat().st_mode) == 0o664
