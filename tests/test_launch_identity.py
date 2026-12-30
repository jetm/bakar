"""The launch record names processes by boot id, pid and start ticks, not by pid alone."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from bakar import launch_record, proc_tree

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


@pytest.fixture
def spawn() -> Iterator[Callable[[], subprocess.Popen[bytes]]]:
    """Start group leaders whose argv reads as a kas process; kill them at the end."""
    procs: list[subprocess.Popen[bytes]] = []

    def _spawn() -> subprocess.Popen[bytes]:
        proc = subprocess.Popen(["bash", "-c", "read -r _", "kas"], stdin=subprocess.PIPE, start_new_session=True)
        procs.append(proc)
        # Until the exec, the child still shows this test's own argv.
        deadline = time.monotonic() + 10
        while b"read -r _" not in Path(f"/proc/{proc.pid}/cmdline").read_bytes():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        return proc

    yield _spawn
    for proc in procs:
        proc.kill()
        proc.wait()
        assert proc.stdin is not None
        proc.stdin.close()


def _meta(run_dir: Path) -> dict:
    return json.loads((run_dir / "build.meta.json").read_text())


def _edit_meta(run_dir: Path, **changes: object) -> None:
    (run_dir / "build.meta.json").write_text(json.dumps(_meta(run_dir) | changes))


def _start_from_proc(pid: int) -> int:
    return int(Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[19])


def test_record_holds_the_leader_identity(tmp_path: Path, spawn) -> None:
    proc = spawn()
    launch_record.write_launch_record(tmp_path, pgid=proc.pid, mode="host")

    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    assert _meta(tmp_path)["boot_id"] == boot
    assert _meta(tmp_path)["leader_start"] == _start_from_proc(proc.pid)
    record = launch_record.read_launch_record(tmp_path)
    assert (record.boot_id, record.leader_start) == (boot, _start_from_proc(proc.pid))
    assert launch_record.is_build_running(tmp_path) == (True, proc.pid, True)
    assert launch_record.leader_identity_matches(record) is True


@pytest.mark.parametrize("change", [{"leader_start": 1}, {"boot_id": "an-earlier-boot"}], ids=["start", "boot"])
def test_reused_leader_pid_is_not_the_build(tmp_path: Path, spawn, change: dict) -> None:
    """The live process is a kas group leader, but not the recorded one."""
    proc = spawn()
    launch_record.write_launch_record(tmp_path, pgid=proc.pid, mode="host")
    _edit_meta(tmp_path, **change)

    assert launch_record.is_build_running(tmp_path) == (False, proc.pid, False)
    assert launch_record.leader_identity_matches(launch_record.read_launch_record(tmp_path)) is False


def test_group_that_outlives_its_leader_still_counts_as_live(tmp_path: Path) -> None:
    """A leader that is gone is not a reused pid: the group's members are still the build's."""
    proc = subprocess.Popen(
        ["bash", "-c", "sleep 60 & echo $!; read -r _", "kas"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    assert proc.stdin is not None
    assert proc.stdout is not None
    child = int(proc.stdout.readline())
    # The pid file descriptor stays bound to this child, whatever its number becomes.
    child_fd = os.pidfd_open(child)
    try:
        launch_record.write_launch_record(tmp_path, pgid=proc.pid, mode="host")
        proc.stdin.close()
        proc.wait()
        assert launch_record.is_build_running(tmp_path) == (True, proc.pid, False)
        assert launch_record.leader_identity_matches(launch_record.read_launch_record(tmp_path)) is None
    finally:
        signal.pidfd_send_signal(child_fd, signal.SIGKILL)
        os.close(child_fd)
        proc.stdout.close()


def test_old_record_is_judged_by_command_line_alone(tmp_path: Path, spawn) -> None:
    proc = spawn()
    launch_record.write_launch_record(tmp_path, pgid=proc.pid, mode="host")
    old = {key: _meta(tmp_path)[key] for key in ("pgid", "mode", "leader", "host")}
    (tmp_path / "build.meta.json").write_text(json.dumps(old))

    assert launch_record.is_build_running(tmp_path) == (True, proc.pid, True)
    assert launch_record.leader_identity_matches(launch_record.read_launch_record(tmp_path)) is None
    assert launch_record.record_procs(tmp_path, [proc.pid]) is False
    assert _meta(tmp_path) == old
    assert launch_record.live_procs(tmp_path) == []


def test_recorded_processes_merge_and_read_back(tmp_path: Path, spawn) -> None:
    leader, first, second = spawn(), spawn(), spawn()
    launch_record.write_launch_record(tmp_path, pgid=leader.pid, mode="host")
    _edit_meta(tmp_path, later_field="kept")

    assert launch_record.record_procs(tmp_path, [first.pid]) is True
    assert launch_record.record_procs(tmp_path, [first.pid, second.pid]) is True

    assert _meta(tmp_path)["procs"] == [
        {"pid": pid, "start": _start_from_proc(pid)} for pid in sorted((first.pid, second.pid))
    ]
    assert _meta(tmp_path)["later_field"] == "kept"
    assert launch_record.live_procs(tmp_path) == sorted((first.pid, second.pid))


def test_recording_the_same_processes_again_does_not_rewrite(tmp_path: Path, spawn) -> None:
    leader = spawn()
    launch_record.write_launch_record(tmp_path, pgid=leader.pid, mode="host")
    launch_record.record_procs(tmp_path, [leader.pid])
    before = (tmp_path / "build.meta.json").stat().st_ino

    assert launch_record.record_procs(tmp_path, [leader.pid]) is True

    assert (tmp_path / "build.meta.json").stat().st_ino == before


def test_recording_without_a_sidecar_writes_nothing(tmp_path: Path) -> None:
    launch_record.write_pid(tmp_path, os.getpid())

    assert launch_record.record_procs(tmp_path, [os.getpid()]) is False

    assert [path.name for path in tmp_path.iterdir()] == ["build.pid"]
    assert launch_record.live_procs(tmp_path) == []


@pytest.mark.parametrize(
    "change", [{"host": "another-host"}, {"host": None}, {"boot_id": "an-earlier-boot"}], ids=["host", "none", "boot"]
)
def test_process_of_another_host_or_boot_is_not_live(tmp_path: Path, spawn, change: dict) -> None:
    proc = spawn()
    launch_record.write_launch_record(tmp_path, pgid=proc.pid, mode="host")
    launch_record.record_procs(tmp_path, [proc.pid])
    _edit_meta(tmp_path, **change)

    assert launch_record.live_procs(tmp_path) == []
    # Pids of this boot must not be filed under another one.
    before = _meta(tmp_path)
    assert launch_record.record_procs(tmp_path, [os.getpid()]) is False
    assert _meta(tmp_path) == before


def test_reused_process_pid_is_not_live(tmp_path: Path, spawn) -> None:
    proc = spawn()
    launch_record.write_launch_record(tmp_path, pgid=proc.pid, mode="host")
    _edit_meta(tmp_path, procs=[{"pid": proc.pid, "start": 1}])

    assert launch_record.live_procs(tmp_path) == []
    # The recorded process is gone, so its number is free for the one that has it now.
    launch_record.record_procs(tmp_path, [proc.pid])
    assert launch_record.live_procs(tmp_path) == [proc.pid]


def test_zombie_is_not_live(tmp_path: Path, spawn) -> None:
    proc = spawn()
    launch_record.write_launch_record(tmp_path, pgid=proc.pid, mode="host")
    launch_record.record_procs(tmp_path, [proc.pid])
    assert launch_record.live_procs(tmp_path) == [proc.pid]

    proc.kill()
    # Wait for the exit without reaping, so the pid stays as a zombie.
    os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)

    assert proc_tree.proc_start_ticks(proc.pid) is not None
    assert launch_record.live_procs(tmp_path) == []


@pytest.mark.parametrize(
    "procs", [None, "x", [1], [{"pid": "1", "start": 1}], [{"pid": True, "start": 1}], [{"pid": -1, "start": 1}]]
)
def test_malformed_process_list_names_nothing(tmp_path: Path, procs: object) -> None:
    launch_record.write_launch_record(tmp_path, pgid=os.getpid(), mode="host")
    _edit_meta(tmp_path, procs=procs)

    assert launch_record.live_procs(tmp_path) == []
    assert launch_record.read_launch_record(tmp_path).host == socket.gethostname()


def test_concurrent_recorders_lose_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The launcher and a `bakar stop` may both add processes at the same moment."""
    launch_record.write_launch_record(tmp_path, pgid=os.getpid(), mode="host")
    monkeypatch.setattr(proc_tree, "proc_start_ticks", lambda pid: pid)
    pids = range(1000, 1040)
    gate = threading.Barrier(len(pids))

    def _record(pid: int) -> None:
        gate.wait()
        launch_record.record_procs(tmp_path, [pid])

    threads = [threading.Thread(target=_record, args=(pid,)) for pid in pids]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(launch_record.read_launch_record(tmp_path).procs) == list(pids)


def test_removal_during_a_merge_does_not_bring_the_record_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    launch_record.write_launch_record(tmp_path, pgid=os.getpid(), mode="host")
    real_write = launch_record.atomic_write_text
    remover = threading.Thread(target=launch_record.remove_pid, args=(tmp_path,))

    def _write(path: Path, text: str) -> None:
        remover.start()
        remover.join(timeout=0.3)
        real_write(path, text)

    monkeypatch.setattr(launch_record, "atomic_write_text", _write)
    launch_record.record_procs(tmp_path, [os.getpid()])
    remover.join()

    assert list(tmp_path.iterdir()) == []


def test_failed_write_is_reported_not_raised(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    launch_record.write_launch_record(tmp_path, pgid=os.getpid(), mode="host")

    def _full(_path: Path, _text: str) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(launch_record, "atomic_write_text", _full)
    assert launch_record.record_procs(tmp_path, [os.getpid()]) is False


def test_start_ticks_survive_a_hostile_command_name(tmp_path: Path) -> None:
    stat = tmp_path / "77" / "stat"
    stat.parent.mkdir()
    fields = " ".join(["S", *map(str, range(4, 53))])
    stat.write_bytes(b"77 (a) Z 1 \xff) " + fields.encode() + b"\n")

    assert proc_tree.proc_start_ticks(77, tmp_path) == 22
    assert proc_tree.identity_alive(77, 22, tmp_path) is True
    assert proc_tree.identity_alive(77, 23, tmp_path) is False
    assert proc_tree.proc_start_ticks(78, tmp_path) is None
    assert proc_tree.boot_id(tmp_path) is None
