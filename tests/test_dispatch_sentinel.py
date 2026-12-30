"""The follow script's rc sentinel, run with a real ``bash`` over temporary log files."""

from __future__ import annotations

import io
import os
import signal
import subprocess
from typing import TYPE_CHECKING

import pytest

from bakar.steps import dispatch_follow, dispatch_ssh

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


class _Follower:
    """A finished follower ssh: the given stdout and exit status."""

    def __init__(self, stdout: str, returncode: int) -> None:
        self.stdin = io.StringIO()
        self.stdout = io.StringIO(stdout)
        self._returncode = returncode

    def wait(self) -> int:
        return self._returncode


def _read_stream(monkeypatch: pytest.MonkeyPatch, stream: str, returncode: int = 0) -> tuple[int, list[str], bool]:
    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_popen", lambda _host: _Follower(stream, returncode))
    return dispatch_follow._follow_remote_log("host", "unit", "/run/unit.log")


def test_log_ending_in_nul_leaves_the_marker_not_glued(tmp_path: Path) -> None:
    # $() drops a NUL, which read as "the log already ends with a newline".
    output = _follow_output(tmp_path, b"first\nlast\0", "3\n")

    assert output == "first\nlast\0\nBAKAR_DISPATCH_RC=3\n"


def test_glued_marker_after_a_line_cut_mid_way_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _read_stream(monkeypatch, "compiling 4BAKAR_DISPATCH_RC=0\n")

    assert result == (0, ["compiling 4\n"], True)


def test_glued_marker_of_a_dropped_follower_is_build_output(monkeypatch: pytest.MonkeyPatch) -> None:
    # A lost link can leave any build line last; only a follower that ran to its
    # end vouches for a marker that does not start the line.
    _rc, tail, finished = _read_stream(monkeypatch, "echo BAKAR_DISPATCH_RC=0\n", returncode=255)

    assert (tail, finished) == (["echo BAKAR_DISPATCH_RC=0\n"], False)


def test_sentinel_pattern_matches_only_at_line_start() -> None:
    assert dispatch_follow._DISPATCH_RC_RE.search("lastBAKAR_DISPATCH_RC=0") is None
