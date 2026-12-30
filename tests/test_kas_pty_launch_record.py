"""The PTY launcher keeps the launch record for as long as its build child runs."""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from bakar import launch_record, proc_tree, run_records
from bakar.config import BuildConfig
from bakar.observability import RunLogger
from bakar.steps import kas_env, kas_pty
from bakar.steps.build_ui import BuildUIState

if TYPE_CHECKING:
    from pathlib import Path


class _FakeProc:
    """A child whose ``wait`` plays back a script and whose ``poll`` tracks it."""

    pid = 424242

    def __init__(self, waits: list[int | type[BaseException]]) -> None:
        self._waits = waits
        self.returncode: int | None = None

    def wait(self) -> int:
        step = self._waits.pop(0)
        if not isinstance(step, int):
            raise step
        self.returncode = step
        return step

    def poll(self) -> int | None:
        return self.returncode


def _cfg(workspace: Path) -> BuildConfig:
    cfg = BuildConfig(
        workspace=workspace,
        bsp_family="nxp",
        machine="imx8mp-var-dart",
        distro="fsl-imx-xwayland",
        image="core-image-minimal",
        manifest="imx-6.6.52-2.2.2.xml",
        repo_url="https://example.invalid/repo.git",
        repo_branch="scarthgap",
        ccache=False,
        sccache_dist=False,
        journal=False,
    )
    cfg.bsp_root.mkdir(parents=True, exist_ok=True)
    return cfg


@pytest.fixture
def launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Run the real launcher against a fake child and return its run directory."""
    stop_event = threading.Event()
    run_dirs: list[Path] = []
    monkeypatch.setattr(kas_env, "_build_env", lambda _cfg, **_kw: {})
    # The fake pid is not a process group of ours; nothing may be signalled.
    monkeypatch.setattr(kas_pty.build_stop, "stop_running_proc", lambda _proc: None)

    def _launch(popen) -> None:
        monkeypatch.setattr(kas_pty.subprocess, "Popen", popen)
        cfg = _cfg(tmp_path)
        with RunLogger(runs_dir=tmp_path / "runs") as log:
            run_dirs.append(log.run_dir)
            ui = BuildUIState(start_monotonic=1.0)
            kas_pty._run_pty_with_ui(kas_pty._PtyCtx(cmd=["true"], cfg=cfg, log=log, ui=ui, stop_event=stop_event))

    yield _launch, run_dirs
    # An escaping interrupt skips the launcher's own set(); release its threads.
    stop_event.set()


def test_second_interrupt_with_live_child_keeps_the_record(launch) -> None:
    run, run_dirs = launch
    proc = _FakeProc([KeyboardInterrupt, KeyboardInterrupt])

    with pytest.raises(KeyboardInterrupt):
        run(lambda *_a, **_kw: proc)

    assert (run_dirs[0] / "build.pid").read_text().strip() == "424242"
    assert (run_dirs[0] / "build.meta.json").exists()


@pytest.mark.parametrize("waits", [[0], [KeyboardInterrupt, 130]], ids=["normal", "one-interrupt"])
def test_exited_child_leaves_no_record(launch, waits: list[int | type[BaseException]]) -> None:
    run, run_dirs = launch
    proc = _FakeProc(waits)

    run(lambda *_a, **_kw: proc)

    assert not (run_dirs[0] / "build.pid").exists()
    assert not (run_dirs[0] / "build.meta.json").exists()


@pytest.mark.parametrize(
    ("requested", "cooker_alive", "kept"),
    [(True, True, True), (False, True, False), (True, False, False)],
    ids=["stopped-cooker-lives", "no-stop-request", "stopped-nothing-alive"],
)
def test_record_survives_stop_only_while_the_build_lives(
    launch, monkeypatch: pytest.MonkeyPatch, requested: bool, cooker_alive: bool, kept: bool
) -> None:
    run, run_dirs = launch
    groups: list[int] = []
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda pgid: groups.append(pgid) or False)
    monkeypatch.setattr(proc_tree, "_bitbake_server_alive", lambda _rd: cooker_alive)
    monkeypatch.setattr(proc_tree, "_collect_build_pids", lambda *_a: SimpleNamespace(cooker=set()))
    monkeypatch.setattr(kas_pty.build_stop, "_SURVIVOR_GRACE_SECONDS", 0.0)

    class _StoppedProc(_FakeProc):
        def wait(self) -> int:
            if requested:
                (run_dir,) = (run_dirs[0].parent).iterdir()
                assert run_records.write_stop_request(run_dir)
            return super().wait()

    run(lambda *_a, **_kw: _StoppedProc([-9]))

    assert (run_dirs[0] / "build.pid").exists() is kept
    assert (run_dirs[0] / "build.meta.json").exists() is kept
    # The child leads the build's process group, so its pid is the one asked about.
    assert set(groups) == ({_FakeProc.pid} if requested else set())


def test_heartbeat_records_the_server_the_lock_names(launch, tmp_path: Path) -> None:
    """A second Ctrl-C leaves a record that names the detached server by identity."""
    run, run_dirs = launch
    lock = tmp_path / "bitbake.lock"
    # Real processes, started before the fixture replaces Popen.
    idle = ["bash", "-c", "read -r _"]
    leader = subprocess.Popen(idle, stdin=subprocess.PIPE, start_new_session=True)
    server = subprocess.Popen(
        ["/x/bin/bitbake-server", *idle[1:], str(lock)],
        executable=shutil.which("bash"),
        stdin=subprocess.PIPE,
        start_new_session=True,
    )
    lock.write_text(f"{server.pid}\n")

    class _LedProc(_FakeProc):
        pid = leader.pid

        def wait(self) -> int:
            (run_dir,) = (tmp_path / "runs").iterdir()
            deadline = time.monotonic() + 10
            while not launch_record.live_procs(run_dir) and time.monotonic() < deadline:
                time.sleep(0.05)
            return super().wait()

    try:
        with pytest.raises(KeyboardInterrupt):
            run(lambda *_a, **_kw: _LedProc([KeyboardInterrupt, KeyboardInterrupt]))
        assert launch_record.live_procs(run_dirs[0]) == [server.pid]
    finally:
        for proc in (leader, server):
            proc.kill()
            proc.wait()
            assert proc.stdin is not None
            proc.stdin.close()


def test_child_never_started_still_removes_the_record(launch, monkeypatch: pytest.MonkeyPatch) -> None:
    run, run_dirs = launch
    removed: list[Path] = []
    monkeypatch.setattr(kas_pty.launch_record, "remove_pid", removed.append)

    def _fail(*_a, **_kw):
        raise OSError("no such binary")

    with pytest.raises(OSError, match="no such binary"):
        run(_fail)

    assert removed == run_dirs
