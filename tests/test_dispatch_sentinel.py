"""The follow script's rc sentinel, run with a real ``bash`` over temporary log files."""

from __future__ import annotations

import os
import signal
import subprocess
from typing import TYPE_CHECKING

import pytest

from bakar.steps import dispatch_follow

if TYPE_CHECKING:
    from pathlib import Path


def _follow_output(tmp_path: Path, log_bytes: bytes, rc_text: str) -> str:
    """Run the generated follow script over a finished build and return its stdout."""
    log = tmp_path / "unit.log"
    log.write_bytes(log_bytes)
    (tmp_path / "unit.log.rc").write_text(rc_text)
    script = tmp_path / "follow.sh"
    script.write_text(dispatch_follow.build_follow_script("bakar-dispatch-test", str(log)))
    out = tmp_path / "out"
    # Without XDG_RUNTIME_DIR the script never consults the host's user manager.
    env = {key: value for key, value in os.environ.items() if key != "XDG_RUNTIME_DIR"}
    with out.open("wb") as sink:
        child = subprocess.Popen(["bash", str(script)], stdout=sink, stderr=sink, env=env, start_new_session=True)
        try:
            child.wait(timeout=20)
        except subprocess.TimeoutExpired:
            if os.getpgid(child.pid) == child.pid:
                os.killpg(child.pid, signal.SIGKILL)
            child.wait()
            raise
    return out.read_text()


@pytest.mark.parametrize(
    ("rc_text", "sentinel"),
    [("0\n", "BAKAR_DISPATCH_RC=0"), ("", "BAKAR_DISPATCH_LOST=1")],
)
def test_no_trailing_newline_keeps_the_sentinel_on_its_own_line(tmp_path: Path, rc_text: str, sentinel: str) -> None:
    output = _follow_output(tmp_path, b"first\nlast", rc_text)

    assert output == f"first\nlast\n{sentinel}\n"


@pytest.mark.parametrize("log_bytes", [b"first\nlast\n", b"first\n\n", b""])
def test_terminated_or_empty_log_gets_no_extra_line(tmp_path: Path, log_bytes: bytes) -> None:
    output = _follow_output(tmp_path, log_bytes, "3\n")

    assert output == f"{log_bytes.decode()}BAKAR_DISPATCH_RC=3\n"


def test_sentinel_pattern_matches_only_at_line_start() -> None:
    assert dispatch_follow._DISPATCH_RC_RE.search("lastBAKAR_DISPATCH_RC=0") is None
