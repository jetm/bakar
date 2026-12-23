"""The Qualcomm stop chain with a real process: build step, run discovery, stop.

A fake ``setup-environment`` puts a fake ``bitbake`` on PATH, so the step, the
launch record, the leader check, the discovery and the signals are all real.
Only the group the step itself started is ever signalled, and the fake ends by
itself after about 20 seconds should a test fail to stop it.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING, Any

import pytest

from bakar import build_stop, launch_record, run_discovery
from bakar.observability import RunLogger
from bakar.steps import qcom_build
from tests.conftest import make_build_config

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from bakar.config import BuildConfig

pytestmark = pytest.mark.unit

_WAIT_SECONDS = 20

_BITBAKE = """#!/bin/sh
trap 'echo "NOTE: shutting down"; exit 130' INT
echo "NOTE: Executing Tasks"
i=0
while [ "$i" -lt 200 ]; do
    sleep 0.1
    i=$((i + 1))
done
"""


@pytest.fixture
def children(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[subprocess.Popen[str]]]:
    """Every shell the step starts, killed at teardown if it is still running."""
    started: list[subprocess.Popen[str]] = []
    real_popen = subprocess.Popen

    def recording_popen(argv: list[str], **kwargs: Any) -> subprocess.Popen[str]:
        proc = real_popen(argv, **kwargs)
        if argv[0] == "bash":
            started.append(proc)
        return proc

    monkeypatch.setattr(qcom_build.subprocess, "Popen", recording_popen)
    try:
        yield started
    finally:
        for proc in started:
            if proc.poll() is not None:
                continue
            if os.getpgid(proc.pid) == proc.pid:
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
            proc.wait(timeout=_WAIT_SECONDS)


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nfs_probe: Callable[[bool | None], None]) -> BuildConfig:
    """A Qualcomm workspace whose vendor script puts the fake ``bitbake`` on PATH."""
    nfs_probe(False)
    monkeypatch.setattr(qcom_build, "qcom_buildtools_prefix", lambda *_a, **_kw: "")
    qcom = tmp_path / "qcom"
    bin_dir = tmp_path / "bin"
    qcom.mkdir()
    bin_dir.mkdir()
    (bin_dir / "bitbake").write_text(_BITBAKE)
    (bin_dir / "bitbake").chmod(0o755)
    (qcom / "setup-environment").write_text(f'PATH="{bin_dir}:$PATH"\nexport PATH\n')
    return make_build_config(
        workspace=tmp_path, bsp_family="qcom", machine="exmp-q911", distro="qcom-wayland", scope=False
    )


def _group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_until(condition: Callable[[], object]) -> bool:
    deadline = time.monotonic() + _WAIT_SECONDS
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def test_a_running_qcom_build_is_found_and_stopped(cfg: BuildConfig, children: list[subprocess.Popen[str]]) -> None:
    """Discovery sees the running build, and the stop returns only once its whole group is gone."""
    results: list[int] = []
    with RunLogger(cfg.runs_dir) as log:
        # A daemon, so a build that cannot be stopped fails the test instead of hanging the worker.
        build = threading.Thread(
            target=lambda: results.append(qcom_build.run(cfg, log, target="an-image")),
            daemon=True,
        )
        build.start()
        # The run log is buffered, so the process itself is what shows BitBake has started.
        assert _wait_until(lambda: children and _runs_bitbake(children[0].pid))

        live = run_discovery.live_workspace_runs(cfg.workspace)

        assert [candidate.run_dir for candidate in live] == [log.run_dir]
        pgid = children[0].pid
        assert launch_record.read_launch_record(log.run_dir).pgid == pgid

        assert build_stop.stop_run(live[0].run_dir, live[0].cfg, grace_seconds=10) is True

        assert not _group_exists(pgid)
        build.join(timeout=_WAIT_SECONDS)
        assert not build.is_alive()
        # 130 is the fake's answer to SIGINT: the stop did not need to escalate.
        assert results == [130]
        assert "shutting down" in log.kas_log_path.read_text()
        assert not (log.run_dir / "build.pid").exists()
        assert not (log.run_dir / "build.meta.json").exists()
        assert run_discovery.live_workspace_runs(cfg.workspace) == []


def _runs_bitbake(pid: int) -> bool:
    """True once ``pid`` is the fake front end and has a ``sleep`` child, so its trap is set."""
    try:
        with open(f"/proc/{pid}/task/{pid}/children", encoding="ascii") as fh:
            has_child = bool(fh.read().split())
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return has_child and b"/bitbake\0" in fh.read()
    except OSError:
        return False


def test_an_interrupt_reaches_the_real_bitbake(
    cfg: BuildConfig, children: list[subprocess.Popen[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Ctrl-C while the output is echoed stops the child, which no longer shares the terminal's group."""

    class _InterruptOnce:
        fired = False

        def write(self, text: str) -> int:
            if "Executing Tasks" in text and not self.fired:
                self.fired = True
                raise KeyboardInterrupt
            return len(text)

        def flush(self) -> None:
            pass

    with RunLogger(cfg.runs_dir) as log:
        with monkeypatch.context() as patched:
            patched.setattr(sys, "stderr", _InterruptOnce())
            try:
                rc = qcom_build.run(cfg, log, target="an-image")
            except KeyboardInterrupt:
                pytest.fail("the interrupt escaped the stream")

        assert rc == 130
        assert "shutting down" in log.kas_log_path.read_text()
        assert not _group_exists(children[0].pid)
        assert not (log.run_dir / "build.pid").exists()
