"""Unit tests for bakar.build_stop lifecycle helpers.

Covers the pidfile round-trip, the procfs-cmdline liveness probe in
``is_build_running``, the mode-aware ``stop_build`` dispatch (host PGID
SIGINT->grace->SIGTERM->SIGKILL escalation, and the
legacy/untargetable run that signals nothing), and the unclean-stop scan in
``check_unclean_stop``. Every test is hermetic: no signals reach real
processes, ``time.sleep`` is monkeypatched to a no-op, and
``os.killpg`` is recorded rather than executed.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from rich.console import Console

from bakar import build_stop, launch_record, lock_gate, proc_tree, report, run_records, triage
from bakar.commands import triage as commands_triage
from bakar.observability import RunLogger
from bakar.steps.kas_shell import ShellCapture, run_shell_capture
from tests.conftest import make_build_config
from tests.test_kas_build_helpers import _capture_ctx, _FakeCaptureProc, _stub_capture_launch

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from bakar.config import BuildConfig

pytestmark = pytest.mark.unit


def _make_run_dir(bsp_root: Path, run_id: str = "20260618-120000") -> Path:
    """Create ``bsp_root/build/runs/<run_id>`` and return it."""
    run_dir = bsp_root / "build" / "runs" / run_id
    run_dir.mkdir(parents=True)
    return run_dir


# --- write_pid / remove_pid round-trip -------------------------------------


def test_write_pid_creates_decimal_pidfile(tmp_path: Path) -> None:
    """write_pid writes the decimal PGID followed by a newline."""
    launch_record.write_pid(tmp_path, 4242)

    pid_file = tmp_path / "build.pid"
    assert pid_file.exists()
    assert pid_file.read_text() == "4242\n"


def test_remove_pid_deletes_existing_file(tmp_path: Path) -> None:
    """remove_pid unlinks an existing build.pid."""
    launch_record.write_pid(tmp_path, 99)
    assert (tmp_path / "build.pid").exists()

    launch_record.remove_pid(tmp_path)

    assert not (tmp_path / "build.pid").exists()


def test_remove_pid_absent_is_noop(tmp_path: Path) -> None:
    """remove_pid on a missing build.pid does not raise."""
    launch_record.remove_pid(tmp_path)  # no file present
    assert not (tmp_path / "build.pid").exists()


# --- is_build_running -------------------------------------------------------


def test_is_build_running_live_pgid_wrong_cmdline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live PGID whose /proc cmdline lacks kas tokens -> cmdline_ok False.

    Mirrors ``test_is_build_running_cmdline_ok_true`` but with a non-kas cmdline:
    patch the ``/proc/<pgid>/cmdline`` read to a deterministic python/pytest value
    so the result never depends on whatever else shares this process group. Using
    the real leader cmdline is fragile - a concurrent ``bakar build`` in the same
    group makes the leader cmdline match ``kas`` and flips cmdline_ok to True.
    """
    pgid = os.getpgrp()
    launch_record.write_pid(tmp_path, pgid)
    proc_cmdline = Path(f"/proc/{pgid}/cmdline")
    real_read_bytes = Path.read_bytes

    def fake_read_bytes(self: Path) -> bytes:
        if self == proc_cmdline:
            return b"python3\x00-m\x00pytest\x00"
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", fake_read_bytes)

    live, pgid_out, cmdline_ok = launch_record.is_build_running(tmp_path)

    assert live is True
    assert pgid_out == pgid
    assert cmdline_ok is False


def test_is_build_running_dead_pid(tmp_path: Path) -> None:
    """A PID that does not exist reports live=False."""
    launch_record.write_pid(tmp_path, 9999999)

    live, pgid, cmdline_ok = launch_record.is_build_running(tmp_path)

    assert live is False
    assert pgid == 9999999
    assert cmdline_ok is False


def test_is_build_running_missing_pidfile(tmp_path: Path) -> None:
    """No build.pid -> not running, no pgid."""
    live, pgid, cmdline_ok = launch_record.is_build_running(tmp_path)

    assert live is False
    assert pgid is None
    assert cmdline_ok is False


def test_is_build_running_cmdline_ok_true(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live PGID whose /proc cmdline contains kas-container -> cmdline_ok True.

    The module reads the cmdline via ``Path.read_bytes()`` on
    ``/proc/<pgid>/cmdline``. Patch that exact seam: return a fake
    null-separated cmdline for the procfs path and defer to the real
    implementation for every other path so the pidfile read still works.
    """
    pgid = os.getpgrp()
    launch_record.write_pid(tmp_path, pgid)
    proc_cmdline = Path(f"/proc/{pgid}/cmdline")
    real_read_bytes = Path.read_bytes

    def fake_read_bytes(self: Path) -> bytes:
        if self == proc_cmdline:
            return b"kas-container\x00build\x00"
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", fake_read_bytes)

    live, pgid_out, cmdline_ok = launch_record.is_build_running(tmp_path)

    assert live is True
    assert pgid_out == pgid
    assert cmdline_ok is True


# --- stop_build -------------------------------------------------------------


def _record_killpg(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """Patch os.killpg to record (pgid, sig) calls instead of signalling."""
    calls: list[tuple[int, int]] = []

    def fake_killpg(pgid: int, sig: int) -> None:
        calls.append((pgid, sig))

    monkeypatch.setattr(build_stop.os, "killpg", fake_killpg)
    return calls


def test_stop_build_sigint_then_clean_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Host-mode force=False sends SIGINT; a quick PGID death stops escalation.

    The run is set up as a host launch record so stop_build takes the PGID path.
    is_build_running is stubbed to report a live, verified build. _pgid_alive
    returns False on the first grace poll so the loop exits before any
    escalation. remove_pid must run regardless.
    """
    run_dir = _make_run_dir(tmp_path)
    launch_record.write_launch_record(run_dir, pgid=4242, mode="host")

    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (True, 4242, True))
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: False)
    monkeypatch.setattr(build_stop.time, "sleep", lambda _s: None)
    calls = _record_killpg(monkeypatch)

    assert build_stop.stop_build(tmp_path) is True

    assert calls == [(4242, signal.SIGINT)]
    assert not (run_dir / "build.pid").exists()
    assert not (run_dir / "build.meta.json").exists()


def test_stop_build_targets_older_live_run_when_newest_is_dead(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """stop_build scans newest->oldest for the live build, not just runs[-1].

    A finished clean-recipe (or a second build) leaves a lexically-newer but
    dead run dir while an older build is still running. stop_build must target
    the older LIVE run rather than read the dead newest record and give up with
    'no running build found'.
    """
    older = _make_run_dir(tmp_path, "20260701-090000")
    newer = _make_run_dir(tmp_path, "20260701-100000")
    launch_record.write_launch_record(older, pgid=4242, mode="host")
    launch_record.write_launch_record(newer, pgid=5555, mode="host")

    def fake_running(run_dir: Path) -> tuple[bool, int | None, bool]:
        # Only the older run's build is alive; the newest is a finished run.
        if run_dir == older:
            return (True, 4242, True)
        return (False, 5555, False)

    monkeypatch.setattr(launch_record, "is_build_running", fake_running)
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: False)
    monkeypatch.setattr(build_stop.time, "sleep", lambda _s: None)
    calls = _record_killpg(monkeypatch)

    assert build_stop.stop_build(tmp_path) is True

    assert calls == [(4242, signal.SIGINT)]
    assert not (older / "build.pid").exists()


def test_escalate_host_sigterm_then_sigkill_when_lingering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_escalate_host sends SIGTERM then SIGKILL when the PGID survives the term wait."""
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: True)
    monkeypatch.setattr(build_stop.time, "sleep", lambda _s: None)
    calls = _record_killpg(monkeypatch)

    build_stop._escalate_host(4242)

    assert calls == [(4242, signal.SIGTERM), (4242, signal.SIGKILL)]


def test_escalate_host_no_sigkill_when_dead_after_sigterm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_escalate_host skips SIGKILL when the group is gone after SIGTERM."""
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: False)
    monkeypatch.setattr(build_stop.time, "sleep", lambda _s: None)
    calls = _record_killpg(monkeypatch)

    build_stop._escalate_host(4242)

    assert calls == [(4242, signal.SIGTERM)]


def test_escalate_process_tree_refuses_a_child_sharing_our_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The headline falsifier for the public wrapper.

    A child spawned without ``start_new_session=True`` sits in bakar's own
    process group, so signalling its pgid would kill bakar - and, in a build
    worker, every sibling sharing that group. The wrapper must refuse rather
    than escalate.
    """
    monkeypatch.setattr(build_stop.os, "getpgid", lambda _pid: 999)
    monkeypatch.setattr(build_stop.time, "sleep", lambda _s: None)
    calls = _record_killpg(monkeypatch)

    assert build_stop.escalate_process_tree(4242) == []
    assert calls == []


def test_escalate_process_tree_escalates_a_self_led_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A child that leads its own group is escalated through the usual ladder."""
    monkeypatch.setattr(build_stop.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: True)
    monkeypatch.setattr(build_stop.time, "sleep", lambda _s: None)
    calls = _record_killpg(monkeypatch)

    build_stop.escalate_process_tree(4242)

    assert calls == [(4242, signal.SIGTERM), (4242, signal.SIGKILL)]


def test_escalate_process_tree_is_quiet_when_the_child_is_already_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reaped pid makes ``getpgid`` raise; with no run_dir there is nothing
    else to check, so this is nothing to escalate."""

    def _gone(_pid: int) -> int:
        raise ProcessLookupError

    monkeypatch.setattr(build_stop.os, "getpgid", _gone)
    calls = _record_killpg(monkeypatch)

    assert build_stop.escalate_process_tree(4242) == []
    assert calls == []


def test_escalate_host_skips_the_grace_sleep_when_nothing_was_signalled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A genuine no-op (no pgid, no bb_pid, no scoped pids) must not pay the
    ``_STOP_TERM_SECONDS`` grace wait - there is nothing to wait out.

    Regression test: removing ``escalate_process_tree``'s early ``return []``
    (so run_dir-scoped detection still runs when the leader is gone) made
    every call fall through to this function, and this function used to sleep
    unconditionally between the SIGTERM and SIGKILL rungs. Deliberately does
    NOT patch ``time.sleep`` - a real 5s sleep would make this test itself
    slow, which is the failure this test exists to catch.
    """
    assert build_stop._escalate_host(None, None) == []


# --- a further Ctrl-C while the build is being killed -----------------------


def _interrupt_self(_seconds: float = 0) -> None:
    os.kill(os.getpid(), signal.SIGINT)


@pytest.mark.parametrize("entry", ["ladder", "graceful_wait"])
def test_second_interrupt_does_not_cancel_the_sigkill(monkeypatch: pytest.MonkeyPatch, entry: str) -> None:
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: True)
    monkeypatch.setattr(build_stop.time, "sleep", _interrupt_self)
    calls = _record_killpg(monkeypatch)
    before = signal.getsignal(signal.SIGINT)

    try:
        if entry == "ladder":
            build_stop._escalate_host(4242)
        else:
            ctx = build_stop._WaitCtx(
                liveness=lambda: build_stop._ALIVE,
                escalate=lambda: build_stop._escalate_host(4242),
                target_desc="pgid 4242",
                console_out=Console(file=io.StringIO()),
                sleep=_interrupt_self,
                install_signal=True,
            )
            assert build_stop._graceful_wait(ctx=ctx) == "escalated"
    except KeyboardInterrupt:
        pytest.fail("a second Ctrl-C cancelled the kill")

    assert calls == [(4242, signal.SIGTERM), (4242, signal.SIGKILL)]
    assert signal.getsignal(signal.SIGINT) is before


def test_second_interrupt_still_ends_a_child_that_ignores_sigterm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready = tmp_path / "ready"
    child = subprocess.Popen(
        # Bounded to about two minutes: if pytest dies before the cleanup below,
        # an endless copy holds up the next shutdown until systemd kills it.
        ["bash", "-c", 'trap "" TERM INT; : > "$1"; for _ in {1..1200}; do sleep 0.1; done', "bash", str(ready)],
        start_new_session=True,
    )
    timers = [threading.Timer(delay, _interrupt_self) for delay in (0.1, 0.25)]
    before = signal.getsignal(signal.SIGINT)
    try:
        assert os.getpgid(child.pid) == child.pid
        deadline = time.monotonic() + 5
        while not ready.exists():
            assert time.monotonic() < deadline, "the child never set its trap"
            time.sleep(0.01)
        monkeypatch.setattr(build_stop, "_STOP_TERM_SECONDS", 0.5)

        try:
            for timer in timers:
                timer.start()
            build_stop._escalate_host(child.pid)
            for timer in timers:
                timer.join()
        except KeyboardInterrupt:
            pytest.fail("a second Ctrl-C cancelled the kill")

        assert child.wait(timeout=5) == -signal.SIGKILL
        assert signal.getsignal(signal.SIGINT) is before
    finally:
        for timer in timers:
            timer.cancel()
        if child.poll() is None and os.getpgid(child.pid) == child.pid:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=5)


def test_second_interrupt_protection_is_left_out_off_the_main_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: True)
    monkeypatch.setattr(build_stop.time, "sleep", lambda _s: None)
    calls = _record_killpg(monkeypatch)
    before = signal.getsignal(signal.SIGINT)
    errors: list[Exception] = []

    def run() -> None:
        try:
            build_stop._escalate_host(4242)
        except Exception as exc:  # noqa: BLE001 - the assertion below reports it
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(timeout=10)

    assert errors == []
    assert calls == [(4242, signal.SIGTERM), (4242, signal.SIGKILL)]
    assert signal.getsignal(signal.SIGINT) is before


def test_second_interrupt_handler_is_put_back_when_the_kill_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_pgid: int, _sig: int) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(proc_tree, "_killpg", boom)
    before = signal.getsignal(signal.SIGINT)

    with pytest.raises(RuntimeError, match="boom"):
        build_stop._escalate_host(4242)

    assert signal.getsignal(signal.SIGINT) is before


def test_escalate_process_tree_still_reaches_a_detached_cooker_when_the_leader_is_gone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The leader dying first must not skip the run_dir-scoped layers.

    A detached bitbake-server (double-forked into its own session) is never a
    member of the leader's process group, so the leader already being gone
    says nothing about whether that cooker - and the bitbake.lock it holds -
    is still alive. Before this fix, a bare ``getpgid`` OSError returned []
    immediately and never even looked at run_dir.
    """
    run_dir = _make_run_dir(tmp_path)
    (run_dir.parent.parent / "bitbake.lock").write_text(f"{os.getpid()}\n")

    def _gone(_pid: int) -> int:
        raise ProcessLookupError

    monkeypatch.setattr(build_stop.os, "getpgid", _gone)
    monkeypatch.setattr(proc_tree, "_bitbake_server_pid_verified", lambda _pid, _topdir: True)
    monkeypatch.setattr(build_stop.time, "sleep", lambda _s: None)
    killpg_calls = _record_killpg(monkeypatch)

    kill_calls: list[tuple[int, int]] = []

    def fake_kill(pid: int, sig: int) -> None:
        kill_calls.append((pid, sig))
        raise ProcessLookupError

    monkeypatch.setattr(build_stop.os, "kill", fake_kill)

    build_stop.escalate_process_tree(4242, run_dir)

    assert (os.getpid(), signal.SIGTERM) in kill_calls
    # A gone leader has no pgid to derive - nothing must ever reach killpg.
    assert killpg_calls == []


def test_escalate_process_tree_still_reaches_a_detached_cooker_when_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refusing to killpg a group the leader does not own must not skip the
    run_dir-scoped layers either - same reasoning as the leader-gone case."""
    run_dir = _make_run_dir(tmp_path)
    (run_dir.parent.parent / "bitbake.lock").write_text(f"{os.getpid()}\n")

    monkeypatch.setattr(build_stop.os, "getpgid", lambda _pid: 999)
    monkeypatch.setattr(proc_tree, "_bitbake_server_pid_verified", lambda _pid, _topdir: True)
    monkeypatch.setattr(build_stop.time, "sleep", lambda _s: None)
    killpg_calls = _record_killpg(monkeypatch)

    kill_calls: list[tuple[int, int]] = []

    def fake_kill(pid: int, sig: int) -> None:
        kill_calls.append((pid, sig))
        raise ProcessLookupError

    monkeypatch.setattr(build_stop.os, "kill", fake_kill)

    build_stop.escalate_process_tree(4242, run_dir)

    assert (os.getpid(), signal.SIGTERM) in kill_calls
    # The refusal exists to prevent exactly this: killpg-ing a group (999)
    # bakar does not own. It must never be reached.
    assert killpg_calls == []


def test_stop_build_host_ctrl_c_runs_escalation_ladder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Ctrl-C during the host graceful wait escalates through SIGTERM -> SIGKILL.

    The unbounded wait no longer escalates on a timer; escalation is triggered
    only by the injected ``escalate`` callback firing. Stub ``_graceful_wait`` to
    invoke that callback (as a real Ctrl-C would) and assert the ladder runs.
    ``_pgid_alive`` is stateful: alive on the escalate SIGKILL-rung check (so the
    group is killed) then dead on the post-escalation verify (so `stop_build`
    confirms the tree is gone and returns True).
    """
    run_dir = _make_run_dir(tmp_path)
    launch_record.write_launch_record(run_dir, pgid=4242, mode="host")

    alive = {"n": 0}

    def _stateful_pgid_alive(_pgid: int) -> bool:
        alive["n"] += 1
        return alive["n"] == 1

    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (True, 4242, True))
    monkeypatch.setattr(proc_tree, "_pgid_alive", _stateful_pgid_alive)
    monkeypatch.setattr(build_stop.time, "sleep", lambda _s: None)

    def _fake_wait(*, ctx: build_stop._WaitCtx) -> str:
        ctx.escalate()
        return "escalated"

    monkeypatch.setattr(build_stop, "_graceful_wait", _fake_wait)
    calls = _record_killpg(monkeypatch)

    assert build_stop.stop_build(tmp_path) is True

    sigs = [sig for _pgid, sig in calls]
    assert sigs == [signal.SIGINT, signal.SIGTERM, signal.SIGKILL]
    assert all(pgid == 4242 for pgid, _sig in calls)
    assert not (run_dir / "build.pid").exists()


def test_stop_build_grace_seconds_threaded_to_graceful_wait(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """stop_build's grace_seconds reaches _graceful_wait unchanged."""
    run_dir = _make_run_dir(tmp_path)
    launch_record.write_launch_record(run_dir, pgid=4242, mode="host")

    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (True, 4242, True))
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: False)
    monkeypatch.setattr(build_stop.time, "sleep", lambda _s: None)
    _record_killpg(monkeypatch)

    captured: dict[str, Any] = {}

    def _fake_wait(*, ctx: build_stop._WaitCtx) -> str:
        captured["grace_seconds"] = ctx.grace_seconds
        return "drained"

    monkeypatch.setattr(build_stop, "_graceful_wait", _fake_wait)

    assert build_stop.stop_build(tmp_path, grace_seconds=45) is True
    assert captured["grace_seconds"] == 45


def test_stop_build_force_skips_sigint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Host-mode force=True sends SIGTERM first and never sends SIGINT."""
    run_dir = _make_run_dir(tmp_path)
    launch_record.write_launch_record(run_dir, pgid=4242, mode="host")

    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (True, 4242, True))
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: False)
    monkeypatch.setattr(build_stop.time, "sleep", lambda _s: None)
    calls = _record_killpg(monkeypatch)

    assert build_stop.stop_build(tmp_path, force=True) is True

    sigs = [sig for _pgid, sig in calls]
    assert signal.SIGINT not in sigs
    assert sigs[0] == signal.SIGTERM
    assert not (run_dir / "build.pid").exists()
    assert not (run_dir / "build.meta.json").exists()


def test_stop_build_no_running_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dead wrapper with no detached cooker is an idempotent clean-tree success.

    No wrapper, no argv-scoped cooker, and no live bitbake-server means nothing
    is signalled; ``stop_build`` clears any stale lock/sock and returns True
    (exit 0) rather than erroring, so a second ``bakar stop`` is a safe no-op.
    """
    run_dir = _make_run_dir(tmp_path)
    launch_record.write_launch_record(run_dir, pgid=4242, mode="host")

    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (False, None, False))
    monkeypatch.setattr(build_stop.time, "sleep", lambda _s: None)
    calls = _record_killpg(monkeypatch)

    assert build_stop.stop_build(tmp_path) is True

    assert calls == []
    assert not (run_dir / "build.pid").exists()
    assert not (run_dir / "build.meta.json").exists()


# --- bitbake-server detached-PID liveness -----------------------------------
#
# bb.daemonize.createDaemon double-forks and calls os.setsid() to start
# bitbake-server, so it is never a member of the kas-container/kas process
# group build.pid records - killpg(pgid, ...) structurally cannot reach it.
# It writes its own os.getpid() as bitbake.lock's first line/token (see
# bitbake/lib/bb/server/process.py), which is the only reliable liveness
# signal for it. These tests reproduce the incident: something kills the
# wrapper (a stray SIGQUIT keypress, here) without ever signaling the server,
# which keeps dispatching already-queued tasks. Before this fix, stop_build's
# liveness gate only checked _pgid_alive(pgid), so it declared "stopped" and
# deleted bitbake.lock/bitbake.sock while the real cooker was still running.


def test_stop_build_liveness_stays_alive_while_bitbake_server_pid_lives(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The liveness gate reports _ALIVE from a live bitbake.lock PID alone,
    even once the recorded PGID has already died - the exact incident this
    fixes: the wrapper is gone, but the detached cooker is not.
    """
    run_dir = _make_run_dir(tmp_path)
    launch_record.write_launch_record(run_dir, pgid=4242, mode="host")
    (run_dir.parent.parent / "bitbake.lock").write_text(f"{os.getpid()}\n")

    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (True, 4242, True))
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: False)
    _fake_clock(monkeypatch)
    monkeypatch.setattr(proc_tree, "_bitbake_server_pid_verified", lambda _pid, _topdir: True)
    _record_killpg(monkeypatch)
    # stop_build's initial SIGINT to bb_pid uses the real os.kill; bb_pid here
    # is this test process's own PID (to make _bitbake_server_alive's real
    # os.kill(pid, 0) probe see a genuinely live process), so a real SIGINT
    # would self-interrupt the test run. Stub it - the liveness lambda itself
    # is what this test is verifying, not the initial signal delivery.
    monkeypatch.setattr(build_stop.os, "kill", lambda _pid, _sig: None)

    # Call liveness() from inside the fake wait, mirroring how the real
    # unbounded loop uses it (repeatedly, before ever declaring drained) -
    # calling it after stop_build returns would see bitbake.lock already
    # deleted by the cleanup step that only runs once liveness reports dead.
    observed: list[str] = []

    def _fake_wait(*, ctx: build_stop._WaitCtx) -> str:
        observed.append(ctx.liveness())
        return "drained"

    monkeypatch.setattr(build_stop, "_graceful_wait", _fake_wait)

    assert build_stop.stop_build(tmp_path) is True
    assert observed == [build_stop._ALIVE]


def test_escalate_host_signals_bitbake_server_pid_too(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """force=True must reach bitbake-server's real PID, not just the PGID.

    Before this fix, --force only ever signalled the wrapper's process group,
    so a force-stop left the actual cooker running untouched. The PID is
    stubbed as verified here - _bitbake_server_pid_verified is exercised on
    its own below, for both the matching and the stale/recycled case.
    """
    run_dir = _make_run_dir(tmp_path)
    launch_record.write_launch_record(run_dir, pgid=4242, mode="host")
    (run_dir.parent.parent / "bitbake.lock").write_text("999999\n")

    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (True, 4242, True))
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: False)
    monkeypatch.setattr(build_stop.time, "sleep", lambda _s: None)
    monkeypatch.setattr(proc_tree, "_bitbake_server_pid_verified", lambda _pid, _topdir: True)
    _record_killpg(monkeypatch)

    kill_calls: list[tuple[int, int]] = []

    def fake_kill(pid: int, sig: int) -> None:
        kill_calls.append((pid, sig))
        raise ProcessLookupError

    monkeypatch.setattr(build_stop.os, "kill", fake_kill)

    assert build_stop.stop_build(tmp_path, force=True) is True
    assert (999999, signal.SIGTERM) in kill_calls


def test_escalate_host_does_not_signal_a_stale_recycled_bitbake_server_pid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bitbake.lock PID whose live cmdline no longer matches this build must
    never be signalled - the kernel may have recycled it onto an unrelated,
    but still LIVE, process in the gap between the lock read and the kill."""
    run_dir = _make_run_dir(tmp_path)
    launch_record.write_launch_record(run_dir, pgid=4242, mode="host")
    (run_dir.parent.parent / "bitbake.lock").write_text("999999\n")

    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (True, 4242, True))
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: False)
    monkeypatch.setattr(build_stop.time, "sleep", lambda _s: None)
    monkeypatch.setattr(proc_tree, "_proc_cmdline", lambda _pid: "/usr/bin/some-unrelated-daemon")
    _record_killpg(monkeypatch)

    kill_calls: list[tuple[int, int]] = []

    def fake_kill(pid: int, sig: int) -> None:
        kill_calls.append((pid, sig))
        if pid == 999999 and sig == 0:
            return  # the recycled pid IS alive - it is simply not ours
        raise ProcessLookupError

    monkeypatch.setattr(build_stop.os, "kill", fake_kill)

    assert build_stop.stop_build(tmp_path, force=True) is True
    assert (999999, signal.SIGTERM) not in kill_calls
    assert (999999, signal.SIGKILL) not in kill_calls


# --- mode-aware stop_build branching ---------------------------------------


def test_stop_build_host_record_signals_pgid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host record signals the PGID with SIGINT."""
    run_dir = _make_run_dir(tmp_path)
    launch_record.write_launch_record(run_dir, pgid=4242, mode="host")

    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (True, 4242, True))
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: False)
    monkeypatch.setattr(build_stop.time, "sleep", lambda _s: None)
    calls = _record_killpg(monkeypatch)

    assert build_stop.stop_build(tmp_path) is True

    assert calls == [(4242, signal.SIGINT)]
    assert not (run_dir / "build.pid").exists()
    assert not (run_dir / "build.meta.json").exists()


def _no_build_processes(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Report no cooker and no bitbake server; return the list _report_stale_cleanup appends to."""
    monkeypatch.setattr(
        proc_tree,
        "_collect_build_pids",
        lambda _td, _pgid, **_kw: proc_tree._ScopedProcs(cooker=frozenset(), all_pids=frozenset()),
    )
    monkeypatch.setattr(proc_tree, "_bitbake_server_alive", lambda _run_dir: False)
    cleaned: list[Path] = []
    monkeypatch.setattr(lock_gate, "_report_stale_cleanup", lambda rd, _cfg=None: cleaned.append(rd) or [])
    return cleaned


def test_stop_build_legacy_run_targets_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A legacy run (build.pid only, no build.meta.json) cannot be targeted.

    read_launch_record classifies a bare pidfile as unknown mode, so
    stop_build must signal nothing, return False, and print no "stopped"
    success line.
    """
    run_dir = _make_run_dir(tmp_path)
    launch_record.write_pid(run_dir, 4242)  # legacy: no build.meta.json

    monkeypatch.setattr(build_stop.time, "sleep", lambda _s: None)
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: False)
    calls = _record_killpg(monkeypatch)

    assert build_stop.stop_build(tmp_path) is False

    assert calls == []
    assert "stopped" not in capsys.readouterr().out
    assert not (run_dir / "build.pid").exists()
    assert not (run_dir / "build.meta.json").exists()


def test_stop_run_keeps_a_record_of_unknown_mode_while_its_group_lives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = _make_run_dir(tmp_path)
    launch_record.write_pid(run_dir, 4242)
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: True)
    calls = _record_killpg(monkeypatch)

    assert build_stop.stop_run(run_dir) is False

    assert calls == []
    assert (run_dir / "build.pid").exists()


def test_removed_mode_record_reads_as_unknown_and_stop_does_not_raise(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A record from the removed container mode reads as unknown and has no stop path.

    bakar no longer queries a container runtime, so it signals nothing, refuses
    with the stop-it-manually message and drops the record.
    """
    run_dir = _make_run_dir(tmp_path)
    (run_dir / "build.meta.json").write_text(
        json.dumps({"pgid": 4242, "mode": "container", "runtime": "docker", "container_label": "bakar.run_id=x"}) + "\n"
    )
    launch_record.write_pid(run_dir, 4242)
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: False)
    calls = _record_killpg(monkeypatch)

    assert launch_record.read_launch_record(run_dir).mode == "unknown"
    assert build_stop.stop_build(tmp_path) is False

    assert calls == []
    assert "unknown launch mode" in capsys.readouterr().err
    assert not (run_dir / "build.pid").exists()
    assert not (run_dir / "build.meta.json").exists()


def test_run_without_a_record_reports_no_running_build_and_cleans_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A finished host run has no launch record: say so, clean stale locks, exit False."""
    run_dir = _make_run_dir(tmp_path)
    cleaned = _no_build_processes(monkeypatch)
    calls = _record_killpg(monkeypatch)

    assert build_stop.stop_build(tmp_path) is False

    assert calls == []
    assert cleaned == [run_dir]
    captured = capsys.readouterr()
    assert "no running build found" in captured.err + captured.out
    assert "unknown launch mode" not in captured.err + captured.out


@pytest.mark.parametrize("process", ["cooker", "bitbake-server"])
def test_run_without_a_record_but_a_live_process_is_left_alone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    process: str,
) -> None:
    """No record plus a running cooker or bitbake server could be a build still launching: refuse."""
    run_dir = _make_run_dir(tmp_path)
    (run_dir.parent.parent / "bitbake.lock").write_text("778\n")
    cooker = frozenset({777}) if process == "cooker" else frozenset()
    monkeypatch.setattr(
        proc_tree,
        "_collect_build_pids",
        lambda _td, _pgid, **_kw: proc_tree._ScopedProcs(cooker=cooker, all_pids=cooker),
    )
    monkeypatch.setattr(proc_tree, "_bitbake_server_alive", lambda _run_dir: process == "bitbake-server")
    cleaned: list[Path] = []
    monkeypatch.setattr(lock_gate, "_report_stale_cleanup", lambda rd, _cfg=None: cleaned.append(rd) or [])
    calls = _record_killpg(monkeypatch)

    assert build_stop.stop_build(tmp_path) is False

    assert calls == []
    assert cleaned == []
    captured = capsys.readouterr()
    assert "no launch record, but a build process is still running" in captured.err + captured.out


# --- check_unclean_stop -----------------------------------------------------


def test_check_unclean_stop_stale_names_interrupted_step(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale build.pid with an unmatched step_start warns and names the step."""
    run_dir = _make_run_dir(tmp_path)
    launch_record.write_pid(run_dir, 9999999)  # dead PGID -> stale
    events = run_dir / "events.jsonl"
    events.write_text(json.dumps({"event": "step_start", "step": "kas_build"}) + "\n")

    # Dead PGID: is_build_running already reports live=False for 9999999, but
    # pin it explicitly so the test does not depend on PID 9999999 being unused.
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (False, 9999999, False))
    console = Console(record=True, width=100)

    build_stop.check_unclean_stop(tmp_path, console, build_dir_name="build")

    output = console.export_text()
    assert "interrupted uncleanly" in output
    assert "kas_build" in output


def test_interrupted_step_names_later_step_after_terminal_events(tmp_path: Path) -> None:
    """A step terminated by step_ok/step_fail/step_skip is not interrupted; a
    later step with no terminal event is."""
    run_dir = _make_run_dir(tmp_path)
    events = run_dir / "events.jsonl"
    events.write_text(
        json.dumps({"event": "step_start", "step": "sync"})
        + "\n"
        + json.dumps({"event": "step_ok", "step": "sync"})
        + "\n"
        + json.dumps({"event": "step_start", "step": "gen_kas"})
        + "\n"
        + json.dumps({"event": "step_skip", "step": "gen_kas"})
        + "\n"
        + json.dumps({"event": "step_start", "step": "kas_build"})
        + "\n"
    )

    assert build_stop._interrupted_step(run_dir) == "kas_build"


def test_interrupted_step_none_when_all_terminated(tmp_path: Path) -> None:
    """No interrupted step when every step_start has a terminal event."""
    run_dir = _make_run_dir(tmp_path)
    events = run_dir / "events.jsonl"
    events.write_text(
        json.dumps({"event": "step_start", "step": "sync"})
        + "\n"
        + json.dumps({"event": "step_fail", "step": "sync"})
        + "\n"
    )

    assert build_stop._interrupted_step(run_dir) is None


# --- truncated / corrupt events.jsonl ---------------------------------------


def _write_interrupted_events(run_dir: Path) -> None:
    """Write an ``events.jsonl`` shaped like a build killed mid-write.

    Every line but the last is intact; the last is a half-written JSON
    fragment, which is what a SIGKILL between ``write`` and the trailing
    newline leaves behind. The prefix records a completed ``kas_build``, a
    failed ``cve`` step, and an ``sbom`` step that never terminated - so each
    consumer of this log has a distinct, non-trivial answer to give.
    """
    lines = [
        json.dumps({"event": "run_start", "ts": "2026-06-18T12:00:00"}),
        json.dumps({"event": "step_start", "step": "sync"}),
        json.dumps({"event": "step_ok", "step": "sync"}),
        json.dumps({"event": "step_start", "step": "kas_build"}),
        json.dumps({"event": "step_ok", "step": "kas_build", "deploy_dir": "/work/build/deploy"}),
        json.dumps({"event": "step_start", "step": "cve"}),
        json.dumps({"event": "step_fail", "step": "cve", "reason": "cve db unavailable"}),
        json.dumps({"event": "step_start", "step": "sbom"}),
    ]
    truncated = '{"event": "step_ok", "step": "sb'
    (run_dir / "events.jsonl").write_text("\n".join(lines) + "\n" + truncated)


def test_interrupted_step_named_despite_truncated_final_line(tmp_path: Path) -> None:
    """A half-written final line does not hide the step from the intact prefix.

    This is the regression this whole consolidation exists for: the reader runs
    on the interrupted-build path, which is exactly when the log ends
    mid-record. Aborting on that line reports "no interrupted step" for the one
    case the lookup answers.
    """
    run_dir = _make_run_dir(tmp_path)
    _write_interrupted_events(run_dir)

    assert build_stop._interrupted_step(run_dir) == "sbom"


def test_truncated_final_line_skipped_not_fatal(tmp_path: Path) -> None:
    """The shared reader drops exactly the truncated line and keeps the rest."""
    run_dir = _make_run_dir(tmp_path)
    _write_interrupted_events(run_dir)

    stats = run_records.RunEventStats()
    records = list(run_records.iter_run_events(run_dir / "events.jsonl", stats=stats))

    assert stats.skipped == 1
    assert [rec["event"] for rec in records] == [
        "run_start",
        "step_start",
        "step_ok",
        "step_start",
        "step_ok",
        "step_start",
        "step_fail",
        "step_start",
    ]


def test_all_consumers_agree_on_truncated_log(tmp_path: Path) -> None:
    """The four ``events.jsonl`` consumers read the same intact prefix.

    One policy now serves all of them, so none may diverge on a log whose only
    defect is a truncated tail. Each assertion below names a value that only a
    skipping reader can produce - an aborting one yields ``None``/``failure``
    for every one of them.
    """
    run_dir = _make_run_dir(tmp_path)
    _write_interrupted_events(run_dir)
    cfg = make_build_config(workspace=tmp_path)

    assert build_stop._interrupted_step(run_dir) == "sbom"

    summary = report.assemble_report(run_dir, cfg)
    assert summary.status == "success"
    assert summary.deploy_dir == "/work/build/deploy"

    assert commands_triage._run_has_failure(run_dir) is True

    triaged = triage.analyse(run_dir, tmp_path)
    assert triaged.failing_step == "cve"
    assert triaged.fail_reason == "cve db unavailable"


def test_wholly_corrupt_log_distinguishable_from_empty(tmp_path: Path) -> None:
    """A log where nothing parses reports skips; an empty or absent one does not.

    Skipping is what keeps a truncated tail readable, and the cost is that a
    wholly corrupt log otherwise looks identical to one with no events at all.
    ``RunEventStats.skipped`` is the escape hatch that keeps those apart.
    """
    corrupt_dir = _make_run_dir(tmp_path, "20260618-130000")
    (corrupt_dir / "events.jsonl").write_text('{"event": "step_st\nnot json at all\n[1, 2, 3]\n')

    corrupt_stats = run_records.RunEventStats()
    corrupt_events = list(run_records.iter_run_events(corrupt_dir / "events.jsonl", stats=corrupt_stats))
    assert corrupt_events == []
    assert corrupt_stats.skipped == 3
    assert build_stop._interrupted_step(corrupt_dir) is None

    empty_dir = _make_run_dir(tmp_path, "20260618-140000")
    (empty_dir / "events.jsonl").write_text("")

    empty_stats = run_records.RunEventStats()
    assert list(run_records.iter_run_events(empty_dir / "events.jsonl", stats=empty_stats)) == []
    assert empty_stats.skipped == 0

    absent_dir = _make_run_dir(tmp_path, "20260618-150000")
    absent_stats = run_records.RunEventStats()
    assert list(run_records.iter_run_events(absent_dir / "events.jsonl", stats=absent_stats)) == []
    assert absent_stats.skipped == 0


def test_check_unclean_stop_no_pidfile_silent(tmp_path: Path) -> None:
    """An empty runs dir (no build.pid) prints nothing."""
    _make_run_dir(tmp_path)  # run dir exists but holds no build.pid
    console = Console(record=True, width=100)

    build_stop.check_unclean_stop(tmp_path, console, build_dir_name="build")

    assert console.export_text().strip() == ""


def _unclean_stop_output(bsp_root: Path) -> str:
    """What one ``check_unclean_stop`` call prints."""
    console = Console(record=True, width=300)
    build_stop.check_unclean_stop(bsp_root, console, build_dir_name="build")
    return console.export_text()


def _interrupted_run(bsp_root: Path, run_id: str = "20260618-120000") -> Path:
    """A run dir holding the pidfile of a build that left no live group behind.

    A run id ends in its front end's pid, and this test process has "bakar" in
    its command line, so the id gets a suffix above the largest possible pid.
    """
    run_dir = _make_run_dir(bsp_root, f"{run_id}-99999999")
    launch_record.write_pid(run_dir, 9999999)
    return run_dir


def test_check_unclean_stop_leaves_a_run_whose_front_end_is_alive_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The build process is gone but bakar is still storing results: no report, no marker."""
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (False, 9999999, False))
    run_dir = _interrupted_run(tmp_path)
    monkeypatch.setattr(run_records, "frontend_alive", lambda rd: rd == run_dir)

    assert _unclean_stop_output(tmp_path).strip() == ""
    assert not (run_dir / "unclean-stop-reported").exists()


def test_check_unclean_stop_leaves_a_run_that_removed_its_record_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record goes while the front end is looked up, so it is looked at afterwards."""
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (False, 9999999, False))
    run_dir = _interrupted_run(tmp_path)

    def finish(rd: Path) -> bool:
        launch_record.remove_pid(rd)
        return False

    monkeypatch.setattr(run_records, "frontend_alive", finish)

    assert _unclean_stop_output(tmp_path).strip() == ""
    assert not (run_dir / "unclean-stop-reported").exists()


# ``ws[1]`` is not a tag to Rich, ``ws[red]`` is swallowed, and ``ws[/x]`` (a
# directory ``ws[`` holding ``x]``) raises ``MarkupError``.
_BRACKETED = ["ws[1]", "ws[red]", "ws[/x]"]


@pytest.mark.parametrize("workspace", _BRACKETED)
def test_check_unclean_stop_prints_a_bracketed_path_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workspace: str
) -> None:
    """Brackets in the workspace path neither garble the warning nor end the scan."""
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (False, 9999999, False))
    bsp_root = tmp_path / workspace
    first = _interrupted_run(bsp_root, "20260618-120000")
    second = _interrupted_run(bsp_root, "20260618-130000")

    output = _unclean_stop_output(bsp_root)

    assert str(first) in output
    assert str(second) in output


@pytest.mark.parametrize("workspace", _BRACKETED)
def test_check_unclean_stop_prints_a_bracketed_path_of_a_running_build_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workspace: str
) -> None:
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (True, 4242, True))
    bsp_root = tmp_path / workspace
    run_dir = _interrupted_run(bsp_root)

    assert str(run_dir) in _unclean_stop_output(bsp_root)


def test_check_unclean_stop_prints_a_bracketed_step_name_whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (False, 9999999, False))
    run_dir = _interrupted_run(tmp_path)
    (run_dir / "events.jsonl").write_text(json.dumps({"event": "step_start", "step": "x[/]y"}) + "\n")

    assert "during step x[/]y." in _unclean_stop_output(tmp_path)


@pytest.mark.parametrize(
    ("raw", "reported"),
    [(b"sleep\x0060\x00", True), (b"", False), (None, False)],
    ids=["unrelated-process", "empty-cmdline", "unreadable-cmdline"],
)
def test_check_unclean_stop_reports_a_run_whose_group_number_was_recycled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: bytes | None, reported: bool
) -> None:
    """A live group led by something else is no build; an unknown leader still counts as alive."""
    _record_killpg(monkeypatch)
    _fake_cmdline(monkeypatch, 4242, raw)
    run_dir = _make_run_dir(tmp_path, "20260618-120000-99999999")
    launch_record.write_launch_record(run_dir, pgid=4242, mode="host")

    output = _unclean_stop_output(tmp_path)

    assert ("previous build interrupted uncleanly" in output) is reported
    assert (run_dir / "unclean-stop-reported").exists() is reported


def test_check_unclean_stop_warns_once_and_keeps_the_pidfile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The second build start is quiet about a run already reported."""
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (False, 9999999, False))
    run_dir = _interrupted_run(tmp_path)

    first = _unclean_stop_output(tmp_path)
    second = _unclean_stop_output(tmp_path)

    assert first.count("previous build interrupted uncleanly") == 1
    assert second.strip() == ""
    assert (run_dir / "build.pid").read_text() == "9999999\n"
    assert (run_dir / "unclean-stop-reported").read_bytes() == b""


def test_check_unclean_stop_reports_a_run_interrupted_later(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A reported run does not hide one interrupted since."""
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (False, 9999999, False))
    _interrupted_run(tmp_path, "20260618-120000")
    _unclean_stop_output(tmp_path)
    _interrupted_run(tmp_path, "20260618-130000")

    output = _unclean_stop_output(tmp_path)

    assert "20260618-130000" in output
    assert "20260618-120000" not in output


def test_check_unclean_stop_failing_marker_write_still_warns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A read-only run dir neither hides a warning nor ends the scan."""
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (False, 9999999, False))
    _interrupted_run(tmp_path, "20260618-120000")
    _interrupted_run(tmp_path, "20260618-130000")

    def refuse(self: Path, *_args: object, **_kwargs: object) -> None:
        raise PermissionError(self)

    monkeypatch.setattr(Path, "touch", refuse)

    output = _unclean_stop_output(tmp_path)

    assert "20260618-120000" in output
    assert "20260618-130000" in output


def test_check_unclean_stop_reports_a_live_build_at_every_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The marker never hides a build that is still running."""
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (True, 4242, True))
    run_dir = _interrupted_run(tmp_path)
    (run_dir / "unclean-stop-reported").touch()

    assert "build already running" in _unclean_stop_output(tmp_path)
    assert "build already running" in _unclean_stop_output(tmp_path)


@pytest.mark.parametrize("build_dir", ["build", "build-qcom-wayland"])
def test_check_unclean_stop_scans_every_build_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build_dir: str
) -> None:
    """A Qualcomm run lives in ``build-<distro>/runs`` and is reported like any other, once."""
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (False, 9999999, False))
    run_dir = tmp_path / build_dir / "runs" / "20260618-120000"
    run_dir.mkdir(parents=True)
    launch_record.write_pid(run_dir, 9999999)

    first = _unclean_stop_output(tmp_path)

    assert first.count("previous build interrupted uncleanly") == 1
    assert f"{build_dir}/runs/20260618-120000" in first.replace("\n", "")
    assert _unclean_stop_output(tmp_path).strip() == ""


def test_check_unclean_stop_ignores_a_live_build_of_another_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another distro's live build is no conflict and does not hide this one's interrupted run."""
    monkeypatch.setattr(launch_record, "is_build_running", lambda rd: (rd.parent.parent.name == "build-a", 4242, True))
    for build_dir in ("build-a", "build-b"):
        run_dir = tmp_path / build_dir / "runs" / "20260618-120000"
        run_dir.mkdir(parents=True)
        launch_record.write_pid(run_dir, 4242)
    console = Console(record=True, width=300)

    build_stop.check_unclean_stop(tmp_path, console, build_dir_name="build-b")

    output = console.export_text()
    assert "already running" not in output
    assert "build-b/runs" in output.replace("\n", "")


def test_check_unclean_stop_leaves_a_peer_hosts_build_directory_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A peer's live build looks dead from here, so it is neither reported nor marked."""
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (False, 9999999, False))
    run_dir = tmp_path / "build-b" / "runs" / "20260618-120000"
    run_dir.mkdir(parents=True)
    launch_record.write_pid(run_dir, 9999999)
    (tmp_path / "build-b" / ".bakar-lock-host").write_text("another-node\n", encoding="utf-8")

    assert _unclean_stop_output(tmp_path).strip() == ""
    assert not (run_dir / "unclean-stop-reported").exists()


def test_check_unclean_stop_reports_a_run_whose_marker_names_this_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A killed local build normally leaves its own marker behind."""
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (False, 9999999, False))
    run_dir = tmp_path / "build-b" / "runs" / "20260618-120000"
    run_dir.mkdir(parents=True)
    launch_record.write_pid(run_dir, 9999999)
    (tmp_path / "build-b" / ".bakar-lock-host").write_text(f"{socket.gethostname()}\n", encoding="utf-8")

    assert "previous build interrupted uncleanly" in _unclean_stop_output(tmp_path)
    assert (run_dir / "unclean-stop-reported").exists()


def test_check_unclean_stop_reports_runs_of_two_build_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build directory without ``runs`` does not end the scan of the others."""
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (False, 9999999, False))
    (tmp_path / "build-a").mkdir()
    for build_dir in ("build-b", "build-c", "builder"):
        run_dir = tmp_path / build_dir / "runs" / "20260618-120000"
        run_dir.mkdir(parents=True)
        launch_record.write_pid(run_dir, 9999999)

    output = _unclean_stop_output(tmp_path)

    assert "build-b/runs" in output
    assert "build-c/runs" in output
    assert "builder/runs" not in output


@pytest.mark.parametrize("live", [True, False], ids=["live", "dead"])
def test_check_unclean_stop_leaves_a_run_another_host_recorded_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live: bool
) -> None:
    """A share that looks local holds a peer's run: no running or interrupted report, no marker."""
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (live, 9999999, live))
    monkeypatch.setattr(launch_record, "_leader_matches", lambda _pgid, _leader: True)
    monkeypatch.setattr("bakar.mounts.is_path_on_nfs", lambda _path: False)
    run_dir = _make_run_dir(tmp_path, "20260618-120000-99999999")
    with monkeypatch.context() as peer:
        peer.setattr(launch_record.socket, "gethostname", lambda: "another-node")
        launch_record.write_launch_record(run_dir, pgid=9999999, mode="host")

    assert _unclean_stop_output(tmp_path).strip() == ""
    assert not (run_dir / "unclean-stop-reported").exists()


def _write_marker_state(build_dir: Path, state: str) -> None:
    """Put ``build_dir``'s ownership marker into one of the states that name no owner."""
    marker = build_dir / ".bakar-lock-host"
    if state == "unreadable":
        marker.mkdir()  # reading a directory raises OSError, also for root
    elif state == "empty":
        marker.write_bytes(b"")
    elif state == "garbled":
        marker.write_bytes(b"node-a\nnode-b\n")


@pytest.mark.parametrize("on_nfs", [True, None], ids=["shared", "undetermined"])
@pytest.mark.parametrize("state", ["absent", "unreadable", "empty", "garbled"])
def test_check_unclean_stop_leaves_a_run_of_unknown_owner_on_shared_storage_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, on_nfs: bool | None
) -> None:
    """Without a named owner the run can belong to a peer, so it is neither reported nor marked."""
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (False, 9999999, False))
    monkeypatch.setattr("bakar.mounts.is_path_on_nfs", lambda _path: on_nfs)
    run_dir = _interrupted_run(tmp_path)
    _write_marker_state(tmp_path / "build", state)

    assert _unclean_stop_output(tmp_path).strip() == ""
    assert not (run_dir / "unclean-stop-reported").exists()


def test_check_unclean_stop_reports_this_hosts_run_after_its_marker_is_cleared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lock cleanup removes the marker first; the launch record still names this host."""
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (False, 9999999, False))
    monkeypatch.setattr("bakar.mounts.is_path_on_nfs", lambda _path: True)
    run_dir = _make_run_dir(tmp_path, "20260618-120000-99999999")
    launch_record.write_launch_record(run_dir, pgid=9999999, mode="host")

    assert "previous build interrupted uncleanly" in _unclean_stop_output(tmp_path)


def test_check_unclean_stop_does_not_take_itself_for_the_old_front_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a container the new bakar can have the pid of the killed one."""
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (False, 9999999, False))
    run_dir = _make_run_dir(tmp_path, f"20260618-120000-{os.getpid()}")
    launch_record.write_pid(run_dir, 9999999)
    monkeypatch.setattr(run_records, "frontend_alive", lambda _rd: True)

    assert "previous build interrupted uncleanly" in _unclean_stop_output(tmp_path)


@pytest.mark.parametrize(
    ("marker", "on_nfs"),
    [(None, False), (f"{socket.gethostname()}\n", True)],
    ids=["no-marker-local-disk", "own-marker-shared"],
)
def test_check_unclean_stop_reports_a_run_that_is_this_hosts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marker: str | None, on_nfs: bool
) -> None:
    """A confirmed-local disk or this host's own marker is enough to report."""
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (False, 9999999, False))
    monkeypatch.setattr("bakar.mounts.is_path_on_nfs", lambda _path: on_nfs)
    run_dir = _interrupted_run(tmp_path)
    if marker is not None:
        (tmp_path / "build" / ".bakar-lock-host").write_text(marker, encoding="utf-8")

    assert "previous build interrupted uncleanly" in _unclean_stop_output(tmp_path)
    assert (run_dir / "unclean-stop-reported").exists()


# --- _graceful_wait (unbounded task-aware wait) ----------------------------


def _incrementing_clock() -> Any:
    """Return a clock callable that yields 0.0, 1.0, 2.0, ... on each call."""
    state = {"n": -1.0}

    def _clock() -> float:
        state["n"] += 1.0
        return state["n"]

    return _clock


def _liveness_from(statuses: list[str]) -> Any:
    """Return a liveness callable that yields ``statuses`` then repeats the last."""
    it = iter(statuses)
    last = {"v": statuses[-1]}

    def _liveness() -> str:
        try:
            last["v"] = next(it)
        except StopIteration:
            pass
        return last["v"]

    return _liveness


def test_graceful_wait_long_wait_never_auto_escalates() -> None:
    """A simulated >60s wait ends on liveness=false, not tasks==0, and never escalates.

    Liveness stays alive for 70 polls (elapsed well past the old 60s cap) with an
    empty running-task set the whole time; the loop must keep waiting until the
    final _DEAD and must not fire the escalate ladder.
    """
    poll_count = {"n": 0}

    def _liveness() -> str:
        poll_count["n"] += 1
        return build_stop._DEAD if poll_count["n"] > 70 else build_stop._ALIVE

    escalate_calls: list[int] = []
    out = Console(record=True, width=100)

    status = build_stop._graceful_wait(
        ctx=build_stop._WaitCtx(
            liveness=_liveness,
            escalate=lambda: escalate_calls.append(1),
            target_desc="PGID 4242",
            run_dir=None,
            console_out=out,
            sleep=lambda _s: None,
            clock=_incrementing_clock(),
            tasks_reader=lambda _rd: [],
            install_signal=False,
        )
    )

    assert status == "drained"
    assert escalate_calls == []
    assert poll_count["n"] == 71  # polled through all 70 alive iterations, ended on _DEAD


def test_graceful_wait_ends_on_liveness_not_tasks_zero() -> None:
    """With tasks==0 from the first poll, the wait still runs until liveness=false."""
    liveness = _liveness_from([build_stop._ALIVE, build_stop._ALIVE, build_stop._DEAD])
    seen: list[str] = []

    def _counting_liveness() -> str:
        v = liveness()
        seen.append(v)
        return v

    status = build_stop._graceful_wait(
        ctx=build_stop._WaitCtx(
            liveness=_counting_liveness,
            escalate=lambda: None,
            target_desc="PGID 1",
            run_dir=SimpleNamespace(),  # non-None so tasks_reader is consulted  # ty: ignore[invalid-argument-type]
            console_out=Console(record=True, width=100),
            sleep=lambda _s: None,
            clock=_incrementing_clock(),
            tasks_reader=lambda _rd: [],  # tasks==0 immediately
            install_signal=False,
        )
    )

    assert status == "drained"
    assert seen == [build_stop._ALIVE, build_stop._ALIVE, build_stop._DEAD]


def test_graceful_wait_frozen_running_set_flips_to_spinner() -> None:
    """A running set that stops changing flips the live rows to the spinner fallback."""
    from bakar.eventlog import RunningTask

    frozen = [RunningTask(recipe="busybox", task="do_compile", started_epoch=100.0)]
    out = Console(record=True, width=120)

    status = build_stop._graceful_wait(
        ctx=build_stop._WaitCtx(
            liveness=_liveness_from([build_stop._ALIVE, build_stop._ALIVE, build_stop._DEAD]),
            escalate=lambda: None,
            target_desc="PGID 4242",
            # SimpleNamespace stands in for Path | None.
            run_dir=SimpleNamespace(),  # ty: ignore[invalid-argument-type]
            console_out=out,
            sleep=lambda _s: None,
            clock=_incrementing_clock(),
            tasks_reader=lambda _rd: frozen,
            stale_after=1.0,
            hint_interval=0.0,
            install_signal=False,
        )
    )

    text = out.export_text()
    assert status == "drained"
    assert "busybox:do_compile" in text  # the first poll rendered a live row
    assert "press Ctrl-C to force" in text  # a later poll degraded to the spinner


def test_graceful_wait_keyboard_interrupt_runs_escalation() -> None:
    """A KeyboardInterrupt mid-wait (a Ctrl-C) fires the escalate ladder once."""
    escalate_calls: list[int] = []

    def _boom(_s: float) -> None:
        raise KeyboardInterrupt

    status = build_stop._graceful_wait(
        ctx=build_stop._WaitCtx(
            liveness=lambda: build_stop._ALIVE,
            escalate=lambda: escalate_calls.append(1),
            target_desc="PGID 4242",
            run_dir=None,
            console_out=Console(record=True, width=100),
            sleep=_boom,
            clock=_incrementing_clock(),
            tasks_reader=lambda _rd: [],
            install_signal=False,
        )
    )

    assert status == "escalated"
    assert escalate_calls == [1]


def test_graceful_wait_grace_seconds_auto_escalates_without_interrupt() -> None:
    """grace_seconds > 0 auto-fires the escalate ladder once elapsed reaches it.

    No KeyboardInterrupt is ever raised - the timeout alone must trigger the
    same escalation path a Ctrl-C would, so a non-interactive caller (a script
    or an agent driving `bakar stop` through a backgrounded shell) has a way
    out of the unbounded wait without needing to signal the process itself.
    """
    escalate_calls: list[int] = []

    status = build_stop._graceful_wait(
        ctx=build_stop._WaitCtx(
            liveness=lambda: build_stop._ALIVE,
            escalate=lambda: escalate_calls.append(1),
            target_desc="PGID 4242",
            run_dir=None,
            console_out=Console(record=True, width=100),
            sleep=lambda _s: None,
            clock=_incrementing_clock(),
            tasks_reader=lambda _rd: [],
            install_signal=False,
            grace_seconds=5,
        )
    )

    assert status == "escalated"
    assert escalate_calls == [1]


def test_graceful_wait_grace_seconds_zero_stays_unbounded() -> None:
    """grace_seconds=0 (the default) never auto-escalates, matching prior behavior."""
    poll_count = {"n": 0}

    def _liveness() -> str:
        poll_count["n"] += 1
        return build_stop._DEAD if poll_count["n"] > 10 else build_stop._ALIVE

    escalate_calls: list[int] = []

    status = build_stop._graceful_wait(
        ctx=build_stop._WaitCtx(
            liveness=_liveness,
            escalate=lambda: escalate_calls.append(1),
            target_desc="PGID 4242",
            run_dir=None,
            console_out=Console(record=True, width=100),
            sleep=lambda _s: None,
            clock=_incrementing_clock(),
            tasks_reader=lambda _rd: [],
            install_signal=False,
            grace_seconds=0,
        )
    )

    assert status == "drained"
    assert escalate_calls == []


# --- stop_running_proc regression (unchanged in-process semantics) ---------


def test_stop_running_proc_host_sends_single_nonblocking_sigint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It sends exactly one SIGINT to the wrapper PGID and does not block."""
    calls = _record_killpg(monkeypatch)

    proc = SimpleNamespace(pid=999)
    # SimpleNamespace stands in for Popen[Unknown].
    build_stop.stop_running_proc(proc)  # ty: ignore[invalid-argument-type]

    assert calls == [(999, signal.SIGINT)]


# --- _clean_stale_bitbake_files --------------------------------------------


def test_clean_stale_bitbake_files_removes_lock_and_sock(tmp_path: Path) -> None:
    """Removes bitbake.lock/bitbake.sock from TOPDIR, keeps the cookerdaemon log."""
    run_dir = _make_run_dir(tmp_path)
    topdir = run_dir.parent.parent  # <tmp>/build
    lock = topdir / "bitbake.lock"
    sock = topdir / "bitbake.sock"
    log = topdir / "bitbake-cookerdaemon.log"
    for path in (lock, sock, log):
        path.write_text("x")

    removed = lock_gate._clean_stale_bitbake_files(run_dir)

    assert not lock.exists()
    assert not sock.exists()
    assert log.exists()
    assert set(removed) == {lock, sock}


def test_clean_stale_bitbake_files_absent_is_noop(tmp_path: Path) -> None:
    """Absent lock/sock files: the helper is a no-op returning [] without raising."""
    run_dir = _make_run_dir(tmp_path)

    removed = lock_gate._clean_stale_bitbake_files(run_dir)

    assert removed == []


def test_clean_stale_bitbake_files_targets_topdir_not_run_dir(tmp_path: Path) -> None:
    """The helper removes files from run_dir.parent.parent, never from run_dir."""
    run_dir = _make_run_dir(tmp_path)
    topdir = run_dir.parent.parent
    (topdir / "bitbake.lock").write_text("x")
    run_dir_lock = run_dir / "bitbake.lock"
    run_dir_lock.write_text("x")

    removed = lock_gate._clean_stale_bitbake_files(run_dir)

    assert not (topdir / "bitbake.lock").exists()
    assert run_dir_lock.exists()  # a lock inside the run dir is untouched
    assert removed == [topdir / "bitbake.lock"]


# --- _report_stale_cleanup holder gate -------------------------------------


def test_report_stale_cleanup_skips_removal_when_held(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A live argv-scoped holder blocks lock/sock removal (never yank a live lock)."""
    run_dir = _make_run_dir(tmp_path)
    topdir = run_dir.parent.parent
    (topdir / "bitbake.lock").write_text("x")
    (topdir / "bitbake.sock").write_text("x")

    monkeypatch.setattr(
        proc_tree,
        "_collect_build_pids",
        lambda _td, _pgid, **_kw: proc_tree._ScopedProcs(cooker=frozenset({777}), all_pids=frozenset({777})),
    )

    removed = lock_gate._report_stale_cleanup(run_dir)

    assert removed == []
    assert (topdir / "bitbake.lock").exists()  # left in place - a holder is alive
    assert "still held by pid(s) [777]" in capsys.readouterr().err


def test_report_stale_cleanup_removes_when_unheld(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No holder -> lock/sock are removed and returned."""
    run_dir = _make_run_dir(tmp_path)
    topdir = run_dir.parent.parent
    (topdir / "bitbake.lock").write_text("x")
    (topdir / "bitbake.sock").write_text("x")

    monkeypatch.setattr(
        proc_tree,
        "_collect_build_pids",
        lambda _td, _pgid, **_kw: proc_tree._ScopedProcs(cooker=frozenset(), all_pids=frozenset()),
    )

    removed = lock_gate._report_stale_cleanup(run_dir)

    assert set(removed) == {topdir / "bitbake.lock", topdir / "bitbake.sock"}
    assert not (topdir / "bitbake.lock").exists()


# --- _verify_clean ---------------------------------------------------------


def test_verify_clean_reports_all_remaining(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every still-present target class becomes a reason string."""
    run_dir = _make_run_dir(tmp_path)
    topdir = run_dir.parent.parent
    (topdir / "bitbake.lock").write_text(f"{os.getpid()}\n")  # a live server pid
    (topdir / "bitbake.sock").write_text("x")

    monkeypatch.setattr(
        proc_tree,
        "_collect_build_pids",
        lambda _td, _pgid, **_kw: proc_tree._ScopedProcs(cooker=frozenset({321}), all_pids=frozenset({321})),
    )
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: True)
    monkeypatch.setattr(proc_tree, "_bitbake_server_pid_verified", lambda _pid, _topdir: True)

    reasons = lock_gate._verify_clean(run_dir, 4242)

    joined = " ".join(reasons)
    assert "cooker/worker still running (pids [321])" in joined
    assert "process group 4242 still alive" in joined
    assert "bitbake-server (from bitbake.lock) still alive" in joined
    assert "bitbake.lock still present" in joined
    assert "bitbake.sock still present" in joined


def test_verify_clean_empty_when_all_gone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fully-stopped build with no lock/sock verifies clean (no reasons)."""
    run_dir = _make_run_dir(tmp_path)

    monkeypatch.setattr(
        proc_tree,
        "_collect_build_pids",
        lambda _td, _pgid, **_kw: proc_tree._ScopedProcs(cooker=frozenset(), all_pids=frozenset()),
    )
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: False)

    assert lock_gate._verify_clean(run_dir, 4242) == []


def _fake_survivors(monkeypatch: pytest.MonkeyPatch, pids: set[int]) -> None:
    """Serve ``pids`` as the build's cooker set, so the kill, the final check and the new look agree."""

    def collect(_topdir: Path, _pgid: int | None, **_kw: Any) -> proc_tree._ScopedProcs:
        return proc_tree._ScopedProcs(cooker=frozenset(pids), all_pids=frozenset(pids))

    monkeypatch.setattr(proc_tree, "_collect_build_pids", collect)


def _stop_with_survivor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pids: set[int]) -> Path:
    """A live host run whose stop cannot reach the processes in ``pids``."""
    run_dir = _make_run_dir(tmp_path)
    launch_record.write_launch_record(run_dir, pgid=4242, mode="host")
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (True, 4242, True))
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: False)
    _fake_clock(monkeypatch)
    monkeypatch.setattr(build_stop, "_graceful_wait", lambda **_kw: "escalated")
    _fake_survivors(monkeypatch, pids)
    _record_killpg(monkeypatch)
    return run_dir


def _record_present(run_dir: Path) -> bool:
    return (run_dir / "build.pid").exists() and (run_dir / "build.meta.json").exists()


def test_stop_build_host_returns_false_when_verify_finds_survivor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If a cooker survives the escalation, stop_build reports incomplete (False)."""
    run_dir = _stop_with_survivor(tmp_path, monkeypatch, {99})

    assert build_stop.stop_build(tmp_path) is False
    assert _record_present(run_dir)


def test_stop_build_incomplete_keeps_record_for_a_second_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    survivors = {99}
    run_dir = _stop_with_survivor(tmp_path, monkeypatch, survivors)
    assert build_stop.stop_build(tmp_path) is False
    assert _record_present(run_dir)

    survivors.clear()
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (False, 4242, False))
    monkeypatch.setattr(launch_record, "_leader_matches", lambda _pgid, _leader: None)

    assert build_stop.stop_build(tmp_path) is True
    assert not (run_dir / "build.pid").exists()
    assert not (run_dir / "build.meta.json").exists()
    assert "cannot target build" not in capsys.readouterr().err


def test_stop_build_incomplete_keeps_record_only_while_a_process_lives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lock file alone is no reason to keep the record."""
    run_dir = _stop_with_survivor(tmp_path, monkeypatch, set())
    (run_dir.parent.parent / "bitbake.lock").write_text("x")
    monkeypatch.setattr(lock_gate, "_report_stale_cleanup", lambda *_a, **_k: [])

    assert build_stop.stop_build(tmp_path) is False
    assert not (run_dir / "build.pid").exists()


def test_stop_build_incomplete_keeps_record_when_interrupted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir = _stop_with_survivor(tmp_path, monkeypatch, {99})

    def interrupted(*_a: Any, **_k: Any) -> list[str]:
        raise KeyboardInterrupt

    monkeypatch.setattr(lock_gate, "_verify_clean", interrupted)

    with pytest.raises(KeyboardInterrupt):
        build_stop.stop_build(tmp_path)
    assert _record_present(run_dir)


def test_stop_run_reports_a_group_it_may_not_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_dir = _stop_with_survivor(tmp_path, monkeypatch, {99})

    def denied(_pgid: int, _sig: int) -> None:
        raise PermissionError

    monkeypatch.setattr(build_stop.os, "killpg", denied)

    assert build_stop.stop_run(run_dir) is False
    err = capsys.readouterr().err
    assert "could not signal process group 4242" in err
    assert "stop incomplete" in err
    assert _record_present(run_dir)


@pytest.mark.parametrize("requested", [True, False])
def test_stop_run_names_a_leaderless_group_and_keeps_its_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], requested: bool
) -> None:
    run_dir = _make_run_dir(tmp_path)
    launch_record.write_launch_record(run_dir, pgid=4242, mode="host")
    if requested:
        run_records.write_stop_request(run_dir, force=False)
    (run_dir.parent.parent / "bitbake.lock").write_text("x")
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (True, 4242, False))
    monkeypatch.setattr(launch_record, "_leader_matches", lambda _pgid, _leader: None)
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: True)
    _fake_survivors(monkeypatch, set())
    calls = _record_killpg(monkeypatch)

    assert build_stop.stop_run(run_dir) is False

    assert calls == []
    assert _record_present(run_dir)
    assert (run_dir.parent.parent / "bitbake.lock").exists()
    message = (
        "processes of process group 4242 may still be running; bakar does not signal a group whose "
        "leader has exited - list them with: pgrep -a -g 4242"
    )
    assert message in capsys.readouterr().err.replace("\n", "")


def _fake_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Drive ``time.monotonic`` from ``time.sleep``; returns the current time in a list."""
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(build_stop.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(build_stop.time, "sleep", sleep)
    return now


@pytest.mark.parametrize(("gone_after", "survives"), [(1.0, False), (60.0, True)])
def test_survives_stop_waits_for_a_server_that_is_shutting_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gone_after: float, survives: bool
) -> None:
    run_dir = _make_run_dir(tmp_path)
    run_records.write_stop_request(run_dir, force=False)
    now = _fake_clock(monkeypatch)
    monkeypatch.setattr(proc_tree, "_host_build_alive", lambda _pgid, _rd: now[0] < gone_after)

    assert build_stop.survives_stop(None, run_dir) is survives
    assert now[0] < 2.5


def test_survives_stop_is_false_without_a_stop_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir = _make_run_dir(tmp_path)
    monkeypatch.setattr(proc_tree, "_host_build_alive", lambda _pgid, _rd: pytest.fail("looked at processes"))

    assert build_stop.survives_stop(4242, run_dir) is False


def test_survives_stop_is_not_cancelled_by_an_interrupt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its callers decide about the launch record in their cleanup, which an interrupt would skip."""
    run_dir = _make_run_dir(tmp_path)
    run_records.write_stop_request(run_dir, force=False)
    looks = iter([True, True, False])
    monkeypatch.setattr(proc_tree, "_host_build_alive", lambda _pgid, _rd: next(looks))
    monkeypatch.setattr(build_stop.time, "sleep", _interrupt_self)

    assert build_stop.survives_stop(None, run_dir) is False


def test_stop_run_waits_for_a_killed_process_to_go_before_it_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = _make_run_dir(tmp_path)
    launch_record.write_launch_record(run_dir, pgid=4242, mode="host")
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (True, 4242, True))
    _no_build_processes(monkeypatch)
    now = _fake_clock(monkeypatch)
    # The kill's own grace is 5 s: the group is still there 1 s after the SIGKILL.
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: now[0] < 6.0)
    _record_killpg(monkeypatch)

    assert build_stop.stop_run(run_dir, force=True) is True

    assert now[0] < 7.5
    assert not (run_dir / "build.pid").exists()


def test_stop_run_interrupted_at_its_first_look_keeps_the_record_of_a_live_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = _make_run_dir(tmp_path)
    launch_record.write_launch_record(run_dir, pgid=4242, mode="host")

    def interrupted(_run_dir: Path) -> tuple[bool, int | None, bool]:
        raise KeyboardInterrupt

    monkeypatch.setattr(launch_record, "is_build_running", interrupted)
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: True)

    with pytest.raises(KeyboardInterrupt):
        build_stop.stop_run(run_dir)
    assert _record_present(run_dir)


def test_check_unclean_stop_passes_over_a_stopped_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir = _interrupted_run(tmp_path)
    run_records.write_stop_request(run_dir, force=False)

    assert _unclean_stop_output(tmp_path).strip() == ""
    assert (run_dir / "unclean-stop-reported").exists()

    # A later build's cooker in the same directory does not make the run count again.
    _fake_survivors(monkeypatch, {99})
    assert _unclean_stop_output(tmp_path).strip() == ""


def test_check_unclean_stop_reports_a_stopped_run_with_a_living_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = _interrupted_run(tmp_path)
    run_records.write_stop_request(run_dir, force=False)
    _fake_survivors(monkeypatch, {99})

    assert "previous build interrupted uncleanly" in _unclean_stop_output(tmp_path)


# --- lock-ownership gate -----------------------------------------------


def _cfg_with_build_dir(tmp_path: Path) -> tuple[BuildConfig, Path]:
    """An NXP BuildConfig whose TOPDIR (bsp_root/build_dir_name) exists on disk."""
    cfg = make_build_config(workspace=tmp_path)
    build_dir = cfg.bsp_root / cfg.build_dir_name
    build_dir.mkdir(parents=True, exist_ok=True)
    return cfg, build_dir


def test_lock_marker_path_uses_build_dir_name(tmp_path: Path) -> None:
    """lock_marker_path is rooted at bsp_root/build_dir_name, not a hardcoded 'build'."""
    cfg, build_dir = _cfg_with_build_dir(tmp_path)

    assert lock_gate.lock_marker_path(cfg) == build_dir / ".bakar-lock-host"


def test_read_marker_owner_none_when_absent(tmp_path: Path) -> None:
    """No marker file at all -> None (never a peer)."""
    cfg, _build_dir = _cfg_with_build_dir(tmp_path)

    assert lock_gate.read_marker_owner(cfg) is None


def test_read_marker_owner_none_when_empty(tmp_path: Path) -> None:
    """A whitespace-only marker (e.g. a truncated write) -> None."""
    cfg, build_dir = _cfg_with_build_dir(tmp_path)
    (build_dir / ".bakar-lock-host").write_text("   \n")

    assert lock_gate.read_marker_owner(cfg) is None


def test_read_marker_owner_none_when_torn_multiline(tmp_path: Path) -> None:
    """A torn/concurrent write leaving two hostnames on separate lines is garbled, never a peer."""
    cfg, build_dir = _cfg_with_build_dir(tmp_path)
    (build_dir / ".bakar-lock-host").write_text("hosta\nhostb\n")

    assert lock_gate.read_marker_owner(cfg) is None


def test_read_marker_owner_returns_stripped_hostname(tmp_path: Path) -> None:
    """A well-formed marker returns the stripped hostname."""
    cfg, build_dir = _cfg_with_build_dir(tmp_path)
    (build_dir / ".bakar-lock-host").write_text("  some-host  \n")

    assert lock_gate.read_marker_owner(cfg) == "some-host"


def test_lock_mutation_guard_peer_held(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A marker naming another host refuses as peer-held, regardless of lock/fs state."""
    cfg, build_dir = _cfg_with_build_dir(tmp_path)
    (build_dir / ".bakar-lock-host").write_text("peer-host\n")
    monkeypatch.setattr(lock_gate.socket, "gethostname", lambda: "this-host")

    refusal = lock_gate.lock_mutation_guard(cfg)

    assert refusal is not None
    assert refusal.reason == "peer-held"
    assert refusal.host == "peer-host"


def test_lock_mutation_guard_local_marker_is_safe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A marker naming this host is unconditionally safe (None), no fs/lock check needed."""
    cfg, build_dir = _cfg_with_build_dir(tmp_path)
    (build_dir / ".bakar-lock-host").write_text("this-host\n")
    monkeypatch.setattr(lock_gate.socket, "gethostname", lambda: "this-host")

    assert lock_gate.lock_mutation_guard(cfg) is None


def test_lock_mutation_guard_garbled_marker_never_classifies_as_peer_held(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """A garbled (torn multiline) marker must never classify as peer-held."""
    cfg, build_dir = _cfg_with_build_dir(tmp_path)
    (build_dir / ".bakar-lock-host").write_text("hosta\nhostb\n")
    monkeypatch.setattr(lock_gate.socket, "gethostname", lambda: "this-host")
    nfs_probe(False)

    refusal = lock_gate.lock_mutation_guard(cfg)

    assert refusal is None or refusal.reason != "peer-held"


def test_lock_mutation_guard_unattributable_lock_present_shared_fs(
    tmp_path: Path,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """No reliable owner + lock PRESENT + shared/unknown fs -> unattributable."""
    cfg, build_dir = _cfg_with_build_dir(tmp_path)
    (build_dir / "bitbake.lock").write_text("4242\n")
    nfs_probe(True)

    refusal = lock_gate.lock_mutation_guard(cfg)

    assert refusal is not None
    assert refusal.reason == "unattributable"


def test_lock_mutation_guard_shared_inaction_lock_absent_shared_fs(
    tmp_path: Path,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """No reliable owner + lock ABSENT + shared/unknown fs -> shared-inaction, not a bare None.

    A bare None here would let a caller run a blind unconditional unlink on the
    strength of an absence view that NFS negative-lookup caching can make stale
    for up to ~60s after a peer creates the lock.
    """
    cfg, _build_dir = _cfg_with_build_dir(tmp_path)
    nfs_probe(None)

    refusal = lock_gate.lock_mutation_guard(cfg)

    assert refusal is not None
    assert refusal.reason == "shared-inaction"


def test_lock_mutation_guard_none_when_confirmed_local(
    tmp_path: Path, nfs_probe: Callable[[bool | None], None]
) -> None:
    """No reliable owner but the filesystem is CONFIRMED local -> safe (None)."""
    cfg, build_dir = _cfg_with_build_dir(tmp_path)
    (build_dir / "bitbake.lock").write_text("4242\n")
    nfs_probe(False)

    assert lock_gate.lock_mutation_guard(cfg) is None


# Verbatim PC3 `/proc/mounts` autofs-only fixture line: an idle systemd automount
# trap with no NFS share mounted over it yet (see tests/test_mounts_stack.py,
# task 1.1, for the stacked autofs+nfs4 companion line and its provenance).
_PC3_AUTOFS_LINE = (
    "systemd-1 /home/tiamarin/yocto-cache/ccache autofs "
    "rw,relatime,fd=69,pgrp=1,timeout=600,minproto=5,maxproto=5,direct,pipe_ino=10747 0 0"
)
_PC3_CCACHE_MOUNTPOINT = "/home/tiamarin/yocto-cache/ccache"


def _patch_proc_mounts(monkeypatch: pytest.MonkeyPatch, content: str) -> None:
    """Patch ``Path.read_text`` so reads of ``/proc/mounts`` return ``content``."""
    real_read_text = Path.read_text

    def fake_read_text(self: Path, *args, **kwargs):
        if str(self) == "/proc/mounts":
            return content
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fake_read_text)


def _patch_resolve_maps_build_dir_to_pc3_mountpoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, build_dir: Path
) -> Path:
    """Make the bounded symlink resolution read ``build_dir`` (and any path
    under it) as living under the literal PC3 mountpoint text, without
    touching this developer's real ``~/yocto-cache`` directory (a real
    symlink on this dev machine - see the prior round's gotcha in this
    change's devspec log).

    ``is_path_on_nfs`` no longer ever calls ``.resolve()`` to find which
    mount-table entry covers a path - it forks a real ``realpath`` child
    instead (``bakar.bounded_probe._resolve_bounded``), bounded so a wedged automount
    ancestor cannot hang the caller (bug 1's fix: the prior lexical-only
    normalization silently dropped symlink resolution outright). A patch
    aimed at ``Path.resolve`` no longer reaches anything this classifier
    calls, so this fixture replaces the ``realpath`` binary on ``PATH``
    instead. Every invocation appends one line to the returned call-log file,
    so a caller can assert the bounded-resolution path was genuinely
    exercised rather than silently skipped.

    Every other operation in this test (``.exists()``, ``.write_text()``)
    still addresses the real ``tmp_path``-backed ``build_dir``, so the
    fixture's literal mountpoint string never has to exist on disk.
    """
    build_dir_str = str(build_dir)
    bin_dir = tmp_path / "realpath-stub-bin"
    bin_dir.mkdir(exist_ok=True)
    call_log = tmp_path / "realpath-calls.log"
    stub = bin_dir / "realpath"
    stub.write_text(
        "#!/bin/sh\n"
        f'echo call >> "{call_log}"\n'
        "shift\n"
        'p="$1"\n'
        'case "$p" in\n'
        f"  {build_dir_str})\n"
        f"    printf '%s\\n' '{_PC3_CCACHE_MOUNTPOINT}'\n"
        "    ;;\n"
        f"  {build_dir_str}/*)\n"
        f"    printf '%s\\n' \"{_PC3_CCACHE_MOUNTPOINT}${{p#{build_dir_str}/}}\"\n"
        "    ;;\n"
        "  *)\n"
        '    exec /usr/bin/realpath -- "$p"\n'
        "    ;;\n"
        "esac\n"
    )
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return call_log


def test_lock_mutation_guard_idle_autofs_only_is_unattributable_with_lock_present(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An idle automount trap (no NFS share mounted over it yet) must classify
    exactly like a confirmed-shared filesystem, not like confirmed-local.

    Regression guard for the spec requirement "an automounted build directory
    is never classified as confirmed local": ``is_path_on_nfs`` returns
    ``None`` for a bare autofs entry (task 1.1), and this guard's
    ``shared_or_unknown = nfs is not False`` must still fail closed on that
    ``None`` exactly as it does on ``True`` - no ownership marker, no live PID,
    lock present -> unattributable, lock left untouched.
    """
    cfg, build_dir = _cfg_with_build_dir(tmp_path)
    lock = build_dir / "bitbake.lock"
    lock.write_text("4242\n")
    _patch_proc_mounts(monkeypatch, f"{_PC3_AUTOFS_LINE}\n")
    call_log = _patch_resolve_maps_build_dir_to_pc3_mountpoint(monkeypatch, tmp_path, build_dir)

    refusal = lock_gate.lock_mutation_guard(cfg)

    assert refusal is not None
    assert refusal.reason == "unattributable"
    assert lock.exists()
    assert call_log.exists() and call_log.read_text().strip(), (
        "the bounded realpath resolution was never invoked - this test no longer exercises "
        "the real symlink-aware classification path"
    )


def test_stale_bitbake_files_includes_hashserve_sock() -> None:
    """The gate-owned stale-file set includes hashserve.sock (parity with kas_build._remove_all)."""
    assert "hashserve.sock" in lock_gate._STALE_BITBAKE_FILES


def test_import_bakar_diagnostics_no_import_cycle() -> None:
    """import bakar.diagnostics must succeed: build_stop must not import it at module level."""
    result = subprocess.run(
        [sys.executable, "-c", "import bakar.diagnostics"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_import_bakar_build_stop_no_import_cycle() -> None:
    """import bakar.build_stop must also succeed standalone."""
    result = subprocess.run(
        [sys.executable, "-c", "import bakar.build_stop"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


# --- bakar stop gates PID trust, not just files (task 3.1) -----------------


def _make_run_dir_for_cfg(cfg: BuildConfig, run_id: str = "20260618-120000") -> Path:
    """Create ``cfg.bsp_root/cfg.build_dir_name/runs/<run_id>`` and return it."""
    run_dir = cfg.bsp_root / cfg.build_dir_name / "runs" / run_id
    run_dir.mkdir(parents=True)
    return run_dir


def _record_kill_pid(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """Patch proc_tree._kill_pid to record (pid, sig) calls instead of signalling."""
    calls: list[tuple[int, int]] = []

    def fake_kill_pid(pid: int, sig: int) -> bool:
        calls.append((pid, sig))
        return True

    monkeypatch.setattr(proc_tree, "_kill_pid", fake_kill_pid)
    return calls


def _forbid_wait_and_escalate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if the graceful-wait/escalation ladder is ever reached.

    A peer-held/unattributable/shared-inaction refusal must return before
    ``stop_build`` gets anywhere near ``_graceful_wait``/``_escalate_host`` - if
    either fires, the gate did not actually short-circuit the stop.
    """

    def _fail_wait(**_kwargs: Any) -> str:
        pytest.fail("_graceful_wait must not be reached when the ownership gate refuses")

    def _fail_escalate(*_args: Any, **_kwargs: Any) -> list[object]:
        pytest.fail("_escalate_host must not be reached when the ownership gate refuses")

    monkeypatch.setattr(build_stop, "_graceful_wait", _fail_wait)
    monkeypatch.setattr(build_stop, "_escalate_host", _fail_escalate)


@pytest.mark.parametrize("reason", ["peer-held", "unattributable", "shared-inaction"])
def test_stop_build_sends_zero_signals_on_any_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reason: str,
) -> None:
    """Any hard-refusing guard verdict sends ZERO signals and touches nothing.

    The falsifier for this task is any SIGINT/SIGTERM/SIGKILL reaching
    ``_kill_pid``/``os.killpg`` when the marker names a peer, ownership is
    unattributable, or the lock reads absent on a shared/unverifiable
    filesystem (``shared-inaction``) - all three must refuse the whole stop
    before any signal is sent, and before the run-dir scan even starts.
    ``shared-inaction`` gets no special fall-through: the node-local scan
    that would otherwise run has no way to distinguish a genuinely idle
    workspace from a peer's live build hidden by NFS negative-lookup
    caching, so it refuses just as hard as the other two verdicts.
    """
    cfg = make_build_config(workspace=tmp_path)
    run_dir = _make_run_dir_for_cfg(cfg)
    launch_record.write_launch_record(run_dir, pgid=4242, mode="host")

    marker = tmp_path / "bakar-owner.marker"
    monkeypatch.setattr(
        lock_gate,
        "lock_mutation_guard",
        lambda _cfg: lock_gate.LockRefusal(
            # Parametrized str passed where a Literal is declared.
            reason=reason,  # ty: ignore[invalid-argument-type]
            host="peer-host" if reason == "peer-held" else None,
            marker=marker,
        ),
    )
    killpg_calls = _record_killpg(monkeypatch)
    kill_pid_calls = _record_kill_pid(monkeypatch)
    _forbid_wait_and_escalate(monkeypatch)

    result = build_stop.stop_build(cfg.bsp_root, cfg)

    assert result is False
    assert killpg_calls == []
    assert kill_pid_calls == []
    # The refusal must fire before any run-dir/pidfile bookkeeping runs.
    assert (run_dir / "build.pid").exists()
    assert (run_dir / "build.meta.json").exists()
    err = capsys.readouterr().err
    if reason == "shared-inaction":
        assert "by hand" not in err
    else:
        assert str(marker) in err
        assert "by hand" in err


def test_stop_refusal_names_marker_and_manual_clear(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Both stop_build and stop_run print the marker path and the by-hand clear.

    The peer-held text keeps its "run `bakar stop` there" guidance, a refusal
    without a marker prints no manual-clear sentence, and no signal is sent.
    """
    cfg = make_build_config(workspace=tmp_path)
    run_dir = _make_run_dir_for_cfg(cfg)
    launch_record.write_launch_record(run_dir, pgid=4242, mode="host")
    marker = tmp_path / "bakar-owner.marker"
    killpg_calls = _record_killpg(monkeypatch)
    kill_pid_calls = _record_kill_pid(monkeypatch)
    _forbid_wait_and_escalate(monkeypatch)

    def run_both() -> list[str]:
        outputs = []
        for call in (
            lambda: build_stop.stop_build(cfg.bsp_root, cfg),
            lambda: build_stop.stop_run(run_dir, cfg),
        ):
            assert call() is False
            outputs.append(capsys.readouterr().err)
        return outputs

    monkeypatch.setattr(
        lock_gate,
        "lock_mutation_guard",
        lambda _cfg: lock_gate.LockRefusal(reason="peer-held", host="peer-host", marker=marker),
    )
    for err in run_both():
        assert "build owned by peer-host; run `bakar stop` there" in err
        assert str(marker) in err
        assert "by hand" in err

    monkeypatch.setattr(
        lock_gate,
        "lock_mutation_guard",
        lambda _cfg: lock_gate.LockRefusal(reason="unattributable", marker=marker),
    )
    for err in run_both():
        assert "cannot confirm this node owns the build lock (unattributable)" in err
        assert str(marker) in err
        assert "by hand" in err

    monkeypatch.setattr(
        lock_gate,
        "lock_mutation_guard",
        lambda _cfg: lock_gate.LockRefusal(reason="unattributable"),
    )
    for err in run_both():
        assert "by hand" not in err

    assert killpg_calls == []
    assert kill_pid_calls == []


def test_stop_build_local_marker_stop_path_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A local (or None-guard) marker leaves today's stop path unchanged.

    Mirrors ``test_stop_build_sigint_then_clean_exit`` but drives the same
    scenario through the ``cfg``-aware call, confirming the guard passing
    (``None``) does not alter the SIGINT-then-clean-exit behavior.
    """
    cfg = make_build_config(workspace=tmp_path)
    run_dir = _make_run_dir_for_cfg(cfg)
    launch_record.write_launch_record(run_dir, pgid=4242, mode="host")

    monkeypatch.setattr(lock_gate, "lock_mutation_guard", lambda _cfg: None)
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (True, 4242, True))
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: False)
    monkeypatch.setattr(build_stop.time, "sleep", lambda _s: None)
    calls = _record_killpg(monkeypatch)

    assert build_stop.stop_build(cfg.bsp_root, cfg) is True

    assert calls == [(4242, signal.SIGINT)]
    assert not (run_dir / "build.pid").exists()


def test_stop_build_no_cfg_skips_gate_and_uses_hardcoded_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """cfg=None (the legacy call shape) skips the gate entirely - back-compat."""
    run_dir = _make_run_dir(tmp_path)
    launch_record.write_launch_record(run_dir, pgid=4242, mode="host")

    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (True, 4242, True))
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: False)
    monkeypatch.setattr(build_stop.time, "sleep", lambda _s: None)
    calls = _record_killpg(monkeypatch)

    assert build_stop.stop_build(tmp_path) is True

    assert calls == [(4242, signal.SIGINT)]


def test_stop_build_uses_build_dir_name_for_runs_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """stop_build scans ``bsp_root/cfg.build_dir_name/runs``, not a hardcoded 'build'.

    Uses the qcom family, whose ``build_dir_name`` is ``build-<distro>`` - the
    hardcoded ``"build"`` path would scan a nonexistent directory and report
    "no running build" even though a run dir exists.
    """
    cfg = make_build_config(bsp_family="qcom", distro="qcom-wayland", workspace=tmp_path)
    assert cfg.build_dir_name == "build-qcom-wayland"
    run_dir = _make_run_dir_for_cfg(cfg)
    launch_record.write_launch_record(run_dir, pgid=4242, mode="host")
    # Confirm the hardcoded legacy path does NOT exist, so a pass here can only
    # be explained by using cfg.build_dir_name.
    assert not (cfg.bsp_root / "build" / "runs").exists()

    monkeypatch.setattr(lock_gate, "lock_mutation_guard", lambda _cfg: None)
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (True, 4242, True))
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: False)
    monkeypatch.setattr(build_stop.time, "sleep", lambda _s: None)
    calls = _record_killpg(monkeypatch)

    assert build_stop.stop_build(cfg.bsp_root, cfg) is True

    assert calls == [(4242, signal.SIGINT)]


def test_report_stale_cleanup_leaves_files_on_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_report_stale_cleanup removes nothing when the ownership gate refuses.

    Even though the node-local argv holder-scan would see no holder (empty
    process set) - the argv scan alone cannot see a peer's processes on a
    shared TOPDIR, so the gate refusal must win.
    """
    cfg, build_dir = _cfg_with_build_dir(tmp_path)
    run_dir = build_dir / "runs" / "20260618-120000"
    run_dir.mkdir(parents=True)
    (build_dir / "bitbake.lock").write_text("4242\n")
    (build_dir / "bitbake.sock").write_text("")

    monkeypatch.setattr(
        lock_gate,
        "lock_mutation_guard",
        lambda _cfg: lock_gate.LockRefusal(reason="peer-held", host="peer-host"),
    )

    removed = lock_gate._report_stale_cleanup(run_dir, cfg)

    assert removed == []
    assert (build_dir / "bitbake.lock").exists()
    assert (build_dir / "bitbake.sock").exists()


def test_report_stale_cleanup_no_cfg_unchanged(tmp_path: Path) -> None:
    """cfg=None preserves the pre-guard node-local-only behavior."""
    run_dir = _make_run_dir(tmp_path)
    build_dir = run_dir.parent.parent
    (build_dir / "bitbake.lock").write_text("4242\n")

    removed = lock_gate._report_stale_cleanup(run_dir)

    assert removed == [build_dir / "bitbake.lock"]
    assert not (build_dir / "bitbake.lock").exists()


def test_verify_clean_excludes_gate_refused_files_and_skips_liveness_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gate-refused cleanup must not be reported as an incomplete stop.

    Correctly refusing to touch a peer's lock is the SUCCESSFUL outcome of
    ``bakar stop`` in that scenario - _verify_clean must exclude the
    gate-refused lock/socket files from its "still present" set and skip the
    server-liveness probe (a node-local PID read this node does not own).
    """
    cfg, build_dir = _cfg_with_build_dir(tmp_path)
    run_dir = build_dir / "runs" / "20260618-120000"
    run_dir.mkdir(parents=True)
    (build_dir / "bitbake.lock").write_text("4242\n")

    monkeypatch.setattr(
        lock_gate,
        "lock_mutation_guard",
        lambda _cfg: lock_gate.LockRefusal(reason="peer-held", host="peer-host"),
    )
    # If the liveness probe were NOT skipped, this would inject a failure reason.
    monkeypatch.setattr(proc_tree, "_bitbake_server_alive", lambda _rd: True)

    reasons = lock_gate._verify_clean(run_dir, None, cfg=cfg)

    assert reasons == []


def test_verify_clean_no_cfg_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """cfg=None preserves prior behavior: a live bitbake-server IS reported."""
    run_dir = _make_run_dir(tmp_path)
    build_dir = run_dir.parent.parent
    (build_dir / "bitbake.lock").write_text("4242\n")

    monkeypatch.setattr(proc_tree, "_bitbake_server_alive", lambda _rd: True)

    reasons = lock_gate._verify_clean(run_dir, None)

    assert any("bitbake-server" in r for r in reasons)


@pytest.mark.unit
def test_default_tasks_reader_is_incremental_and_matches_running_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default wait reader never normalizes the whole log, yet agrees with running_tasks."""
    from bakar import eventlog_normalize
    from tests.test_eventlog import _task_event

    path = tmp_path / "bitbake_eventlog.json"
    first = _task_event("bb.build.TaskStarted", "a-1.0-r0", "do_compile", started=100.0)
    path.write_text(first + "\n", encoding="utf-8")

    def _boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("full normalize called during a wait poll")

    monkeypatch.setattr(eventlog_normalize, "normalize", _boom)
    read = build_stop._incremental_reader()

    got = read(tmp_path)
    assert [(t.recipe, t.task) for t in got] == [("a-1.0-r0", "do_compile")]

    with path.open("a", encoding="utf-8") as fh:
        fh.write(_task_event("bb.build.TaskSucceeded", "a-1.0-r0", "do_compile") + "\n")
        fh.write(_task_event("bb.build.TaskStarted", "b-1.0-r0", "do_fetch", started=101.0) + "\n")
    got = read(tmp_path)
    monkeypatch.undo()
    assert got == eventlog_normalize.running_tasks(tmp_path)
    assert [t.recipe for t in got] == ["b-1.0-r0"]


# --- graceful host stop signals only verified, positive pids ---------------


def _graceful_host_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_text: str, *, verified: bool | None
) -> list[tuple[int, int]]:
    """Run a graceful host ``stop_run`` and return every ``os.kill`` (pid, sig) it issued.

    ``verified`` stubs ``_bitbake_server_pid_verified``; ``None`` leaves the real
    check in place.
    """
    run_dir = _make_run_dir(tmp_path)
    launch_record.write_launch_record(run_dir, pgid=4242, mode="host")
    (run_dir.parent.parent / "bitbake.lock").write_text(lock_text)
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (True, 4242, True))
    monkeypatch.setattr(build_stop, "_graceful_wait", lambda **_kw: "drained")
    monkeypatch.setattr(proc_tree, "_host_build_alive", lambda _pgid, _rd: False)
    monkeypatch.setattr(lock_gate, "_report_stale_cleanup", lambda *_a, **_k: [])
    monkeypatch.setattr(lock_gate, "_verify_clean", lambda *_a, **_k: [])
    _record_killpg(monkeypatch)
    if verified is not None:
        monkeypatch.setattr(proc_tree, "_bitbake_server_pid_verified", lambda _pid, _topdir: verified)
    kills: list[tuple[int, int]] = []
    monkeypatch.setattr(build_stop.os, "kill", lambda pid, sig: kills.append((pid, sig)))
    assert build_stop.stop_run(run_dir) is True
    return kills


@pytest.mark.parametrize("pid", [-1, 0])
def test_graceful_stop_with_non_positive_lock_pid_sends_no_signal_to_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pid: int
) -> None:
    kills = _graceful_host_stop(tmp_path, monkeypatch, f"{pid}\n", verified=True)
    assert kills == []


def test_graceful_stop_does_not_signal_an_unverified_lock_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kills = _graceful_host_stop(tmp_path, monkeypatch, "999999\n", verified=False)
    assert kills == []


def test_graceful_stop_signals_a_verified_lock_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kills = _graceful_host_stop(tmp_path, monkeypatch, "999999\n", verified=True)
    assert kills == [(999999, signal.SIGINT)]


def test_graceful_stop_verifies_the_lock_pid_against_this_builds_topdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[int, Path]] = []

    def record(pid: int, topdir: Path) -> bool:
        seen.append((pid, topdir))
        return False

    run_dir = _make_run_dir(tmp_path)
    launch_record.write_launch_record(run_dir, pgid=4242, mode="host")
    (run_dir.parent.parent / "bitbake.lock").write_text("777\n")
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (True, 4242, True))
    monkeypatch.setattr(build_stop, "_graceful_wait", lambda **_kw: "drained")
    monkeypatch.setattr(proc_tree, "_host_build_alive", lambda _pgid, _rd: False)
    monkeypatch.setattr(lock_gate, "_report_stale_cleanup", lambda *_a, **_k: [])
    monkeypatch.setattr(lock_gate, "_verify_clean", lambda *_a, **_k: [])
    _record_killpg(monkeypatch)
    monkeypatch.setattr(proc_tree, "_bitbake_server_pid_verified", record)
    monkeypatch.setattr(build_stop.os, "kill", lambda p, s: pytest.fail("signalled an unverified pid"))
    build_stop.stop_run(run_dir)
    assert seen == [(777, run_dir.parent.parent)]


def test_say_stop_refusal_shared_inaction_prints_no_manual_clear_hint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A shared-inaction refusal carries no delete-the-marker hint."""
    from bakar import lock_gate

    lock_gate._say_stop_refusal(lock_gate.LockRefusal(reason="shared-inaction", marker=tmp_path / "m"))
    captured = capsys.readouterr()
    assert "by hand" not in captured.out + captured.err


def test_spinner_hint_keeps_bracketed_target_description() -> None:
    buf = io.StringIO()
    out = Console(file=buf, force_terminal=False, width=200)
    build_stop._render_spinner(out, 40.0, "detached cooker", show_hint=True)
    assert buf.getvalue().strip().endswith("press Ctrl-C to force [detached cooker]")


# --- launch record leader kind ----------------------------------------------

_HASHSERV_ARGV = ("python3", "/x/bin/bitbake-hashserv", "--bind", "y")


def _fake_cmdline(monkeypatch: pytest.MonkeyPatch, pgid: int, raw: bytes | None) -> None:
    """Serve ``raw`` as ``/proc/<pgid>/cmdline``; ``None`` makes the read fail."""
    proc_cmdline = Path(f"/proc/{pgid}/cmdline")
    real_read_bytes = Path.read_bytes

    def fake_read_bytes(self: Path) -> bytes:
        if self != proc_cmdline:
            return real_read_bytes(self)
        if raw is None:
            raise FileNotFoundError(str(self))
        return raw

    monkeypatch.setattr(Path, "read_bytes", fake_read_bytes)


def _argv_bytes(argv: tuple[str, ...]) -> bytes:
    return b"".join(arg.encode() + b"\x00" for arg in argv)


@pytest.mark.parametrize(
    ("argv", "kas_ok", "bitbake_ok"),
    [
        (("python3", "/x/bin/kas", "build", "a.yml"), True, False),
        (("/x/bin/kas-container", "build", "a.yml"), True, False),
        (("/x/bin/bitbake", "img"), False, True),
        (("python3", "/x/bin/bitbake", "img"), False, True),
        (("bitbake", "img"), False, True),
        (("bash", "-c", "source setup-environment build && exec bitbake img"), False, True),
        (_HASHSERV_ARGV, False, False),
        (("python3", "/x/bin/bitbake-prserv", "--start"), False, False),
        (("python3", "/x/bin/bitbake-worker", "decafbad"), False, False),
        (("python3", "/x/bin/bitbake-server", "decafbad"), False, False),
        (("python3", "/x/bitbake/bin/other"), False, False),
        (("sleep", "60"), False, False),
        ((), False, False),
    ],
)
def test_is_build_running_picks_the_rule_by_the_recorded_leader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: tuple[str, ...], kas_ok: bool, bitbake_ok: bool
) -> None:
    _record_killpg(monkeypatch)
    _fake_cmdline(monkeypatch, 4242, _argv_bytes(argv))

    launch_record.write_launch_record(tmp_path, pgid=4242, mode="host")
    assert launch_record.is_build_running(tmp_path) == (True, 4242, kas_ok)

    launch_record.write_launch_record(tmp_path, pgid=4242, mode="host", leader="bitbake")
    assert launch_record.is_build_running(tmp_path) == (True, 4242, bitbake_ok)


def test_launch_record_round_trips_the_leader(tmp_path: Path) -> None:
    launch_record.write_launch_record(tmp_path, pgid=4242, mode="host", leader="bitbake")
    assert launch_record.read_launch_record(tmp_path).leader == "bitbake"
    launch_record.write_launch_record(tmp_path, pgid=4242, mode="host")
    assert launch_record.read_launch_record(tmp_path).leader == "kas"


@pytest.mark.parametrize("extra", [{}, {"leader": "make"}, {"leader": None}, {"leader": ["bitbake"]}])
def test_launch_record_without_a_known_leader_reads_as_kas(tmp_path: Path, extra: dict[str, Any]) -> None:
    (tmp_path / "build.meta.json").write_text(json.dumps({"pgid": 4242, "mode": "host", **extra}))
    assert launch_record.read_launch_record(tmp_path) == launch_record.LaunchRecord(
        pgid=4242, mode="host", leader="kas"
    )


class _FakeHost:
    """A made-up process group 4242 and cooker 777; records signals, sends none."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, cooker: bool, group: bool = True) -> None:
        self.cooker = cooker
        self.group = group
        self.group_signals: list[tuple[int, int]] = []
        self.pid_signals: list[tuple[int, int]] = []
        self.scanned_groups: list[int | None] = []
        monkeypatch.setattr(os, "killpg", self._killpg)
        monkeypatch.setattr(os, "kill", self._kill)
        monkeypatch.setattr(build_stop.time, "sleep", lambda _s: None)
        monkeypatch.setattr(proc_tree, "_collect_build_pids", self._collect)
        monkeypatch.setattr(proc_tree, "_bitbake_server_alive", lambda _rd: self.cooker)
        monkeypatch.setattr(proc_tree, "_bitbake_server_pid_verified", lambda _pid, _topdir: self.cooker)

    def _killpg(self, pgid: int, sig: int) -> None:
        if sig != 0:
            self.group_signals.append((pgid, sig))
        if not self.group:
            raise ProcessLookupError
        if sig != 0:
            self.group = False

    def _kill(self, pid: int, sig: int) -> None:
        if not self.cooker:
            raise ProcessLookupError
        if sig != 0:
            self.pid_signals.append((pid, sig))
            self.cooker = False

    def _collect(self, _topdir: Path, pgid: int | None) -> SimpleNamespace:
        self.scanned_groups.append(pgid)
        pids = frozenset({777}) if self.cooker else frozenset()
        return SimpleNamespace(cooker=pids, all_pids=pids)


def _drop_identity(run_dir: Path) -> None:
    """Make the launch record one that an older bakar wrote."""
    meta = json.loads((run_dir / "build.meta.json").read_text())
    del meta["boot_id"], meta["leader_start"]
    (run_dir / "build.meta.json").write_text(json.dumps(meta))


def _bitbake_run(tmp_path: Path) -> Path:
    """A run of an older bakar, whose record holds no identity: its cooker is known by command line."""
    run_dir = _make_run_dir(tmp_path)
    launch_record.write_launch_record(run_dir, pgid=4242, mode="host", leader="bitbake")
    _drop_identity(run_dir)
    (run_dir.parent.parent / "bitbake.lock").write_text("777\n")
    return run_dir


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("cooker", [False, True])
def test_stop_run_never_signals_a_group_recycled_by_a_hash_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cooker: bool, force: bool
) -> None:
    run_dir = _bitbake_run(tmp_path)
    _fake_cmdline(monkeypatch, 4242, _argv_bytes(_HASHSERV_ARGV))
    host = _FakeHost(monkeypatch, cooker=cooker)

    # The group stays alive throughout, so True also proves neither the wait
    # nor the final check looked at it.
    assert build_stop.stop_run(run_dir, force=force) is True

    assert host.group_signals == []
    assert 4242 not in host.scanned_groups
    assert host.pid_signals == ([(777, signal.SIGTERM if force else signal.SIGINT)] if cooker else [])
    assert not (run_dir / "build.pid").exists()


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("raw", [None, b""])
def test_stop_run_never_signals_a_leaderless_group_beside_a_cooker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raw: bytes | None,
    force: bool,
) -> None:
    """The cooker is stopped; the group is named and keeps the record."""
    run_dir = _bitbake_run(tmp_path)
    _fake_cmdline(monkeypatch, 4242, raw)
    host = _FakeHost(monkeypatch, cooker=True)
    _fake_clock(monkeypatch)

    assert build_stop.stop_run(run_dir, force=force) is False

    assert host.group_signals == []
    assert host.pid_signals == [(777, signal.SIGTERM if force else signal.SIGINT)]
    assert "process group 4242 still alive" in capsys.readouterr().err
    assert _record_present(run_dir)


def test_stop_run_waits_for_a_leaderless_group_that_ends_with_its_cooker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = _bitbake_run(tmp_path)
    _fake_cmdline(monkeypatch, 4242, None)
    host = _FakeHost(monkeypatch, cooker=True)
    now = _fake_clock(monkeypatch)
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: now[0] < 1.0)

    assert build_stop.stop_run(run_dir) is True

    assert host.group_signals == []
    assert not (run_dir / "build.pid").exists()


def test_stop_run_drops_a_record_of_another_boot_although_its_number_is_in_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = _bitbake_run(tmp_path)
    meta = json.loads((run_dir / "build.meta.json").read_text())
    (run_dir / "build.meta.json").write_text(json.dumps(meta | {"boot_id": "earlier", "leader_start": 1}))
    _fake_cmdline(monkeypatch, 4242, _argv_bytes(("bitbake", "img")))
    host = _FakeHost(monkeypatch, cooker=False)

    assert build_stop.stop_run(run_dir) is True

    assert host.group_signals == []
    assert not (run_dir / "build.pid").exists()


def test_stop_run_stops_the_cooker_when_the_group_is_gone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir = _bitbake_run(tmp_path)
    _fake_cmdline(monkeypatch, 4242, None)
    host = _FakeHost(monkeypatch, cooker=True, group=False)

    assert build_stop.stop_run(run_dir) is True

    assert host.pid_signals == [(777, signal.SIGINT)]


@pytest.mark.parametrize("write", ["pid", "record"])
def test_failed_launch_record_replace_keeps_the_old_files_and_no_temporary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write: str
) -> None:
    launch_record.write_launch_record(tmp_path, pgid=4242, mode="host")
    before = {p.name: p.read_text() for p in tmp_path.iterdir()}

    def failing_replace(*_args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", failing_replace)
    with pytest.raises(OSError, match="disk full"):
        if write == "pid":
            launch_record.write_pid(tmp_path, 5555)
        else:
            launch_record.write_launch_record(tmp_path, pgid=5555, mode="host")

    assert {p.name: p.read_text() for p in tmp_path.iterdir()} == before


@pytest.mark.parametrize(("started", "signalled"), [(0.0, True), (None, True), (4e9, False)])
def test_predates_stop_is_false_only_for_a_later_sessions_cooker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: float | None, signalled: bool
) -> None:
    run_dir = tmp_path / "build" / "runs" / "20260101-000000-1"
    run_dir.mkdir(parents=True)
    build_stop.launch_record.write_launch_record(run_dir, pgid=2**30, mode="host")
    assert build_stop.run_records.write_stop_request(run_dir)
    found = build_stop.proc_tree._ScopedProcs(cooker=frozenset({4242}), all_pids=frozenset({4242}))
    monkeypatch.setattr(build_stop.proc_tree, "_collect_build_pids", lambda *_a, **_k: found)
    monkeypatch.setattr(build_stop.proc_tree, "_proc_started", lambda *_a: started)

    assert build_stop.predates_stop(run_dir, build_stop.run_records.read_stop_request(run_dir) or {}) is signalled


@pytest.mark.parametrize(
    ("starts", "signalled"),
    [((0.0, 4e9), True), ((4e9, 0.0), True), ((4e9, 4e9), False), ((None, 4e9), False)],
)
def test_predates_stop_with_mixed_pids_is_true_when_any_server_is_older_than_the_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, starts: tuple[float | None, float], signalled: bool
) -> None:
    run_dir = tmp_path / "build" / "runs" / "20260101-000000-1"
    run_dir.mkdir(parents=True)
    build_stop.launch_record.write_launch_record(run_dir, pgid=2**30, mode="host")
    assert build_stop.run_records.write_stop_request(run_dir)
    started = dict(zip((4242, 4343), starts, strict=True))
    found = build_stop.proc_tree._ScopedProcs(cooker=frozenset(started), all_pids=frozenset(started))
    monkeypatch.setattr(build_stop.proc_tree, "_collect_build_pids", lambda *_a, **_k: found)
    monkeypatch.setattr(build_stop.proc_tree, "_proc_started", lambda pid, *_a: started[pid])

    assert build_stop.predates_stop(run_dir, build_stop.run_records.read_stop_request(run_dir) or {}) is signalled


def test_stop_run_predates_stop_refusal_signals_nothing_and_keeps_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nfs_probe: Callable[[bool | None], None]
) -> None:
    nfs_probe(False)
    run_dir = tmp_path / "build" / "runs" / "20260101-000000-1"
    run_dir.mkdir(parents=True)
    build_stop.launch_record.write_launch_record(run_dir, pgid=2**30, mode="host")
    _drop_identity(run_dir)
    assert build_stop.run_records.write_stop_request(run_dir)
    found = build_stop.proc_tree._ScopedProcs(cooker=frozenset({4242}), all_pids=frozenset({4242}))
    monkeypatch.setattr(build_stop.proc_tree, "_collect_build_pids", lambda *_a, **_k: found)
    monkeypatch.setattr(build_stop.proc_tree, "_proc_started", lambda *_a: 4e9)
    monkeypatch.setattr(build_stop, "_escalate_host", lambda *_a, **_k: pytest.fail("signalled"))

    assert build_stop.stop_run(run_dir, force=True) is False
    assert (run_dir / "build.pid").exists()


# --- a leaderless build is stopped by recorded identity --------------------


class _Procs:
    """Real processes that look like a kas leader or a bitbake server of one build directory."""

    def __init__(self) -> None:
        self.started: list[subprocess.Popen[bytes]] = []
        self.children: list[tuple[int, int]] = []

    def _start(self, script: str, *argv: str, argv0: str = "bash") -> subprocess.Popen[bytes]:
        proc = subprocess.Popen(
            [argv0, "-c", f"{script}echo $!; read -r _", *argv],
            executable=shutil.which("bash"),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            start_new_session=True,
        )
        self.started.append(proc)
        return proc

    def leader(self) -> subprocess.Popen[bytes]:
        proc = self._start("", "kas")
        assert proc.stdout is not None
        proc.stdout.readline()
        return proc

    def server(self, run_dir: Path) -> tuple[subprocess.Popen[bytes], tuple[int, int]]:
        """A server and the (pid, start ticks) of a task below it that ignores SIGINT."""
        lock = str(run_dir.parent.parent / "bitbake.lock")
        proc = self._start("sleep 600 & ", "/x/bin/bitbake-server", lock, argv0="/x/bin/bitbake-server")
        assert proc.stdout is not None
        pid = int(proc.stdout.readline())
        start = proc_tree.proc_start_ticks(pid)
        assert start is not None
        self.children.append((pid, start))
        return proc, (pid, start)

    def close(self) -> None:
        for proc in self.started:
            proc.kill()
            proc.wait()
            for stream in (proc.stdin, proc.stdout):
                assert stream is not None
                stream.close()
        for pid, start in self.children:
            build_stop._signal_identity(pid, start, signal.SIGKILL)


@pytest.fixture
def procs(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Procs]:
    monkeypatch.setattr(build_stop, "_STOP_TERM_SECONDS", 0.3)
    monkeypatch.setattr(build_stop, "_SURVIVOR_GRACE_SECONDS", 0.3)
    made = _Procs()
    yield made
    # The signal helper may be stubbed by the test.
    monkeypatch.undo()
    made.close()


def _lose_the_leader(run_dir: Path, procs: _Procs) -> None:
    """Record a leader and every server started so far, then end the leader."""
    leader = procs.leader()
    launch_record.write_launch_record(run_dir, pgid=leader.pid, mode="host")
    launch_record.record_servers(run_dir, scan=True)
    leader.kill()
    leader.wait()


@pytest.mark.parametrize("force", [False, True])
def test_identity_survivor_and_its_tasks_are_stopped(tmp_path: Path, procs: _Procs, force: bool) -> None:
    run_dir = _make_run_dir(tmp_path)
    server, task = procs.server(run_dir)
    _lose_the_leader(run_dir, procs)
    assert launch_record.live_procs(run_dir) == [server.pid]

    assert build_stop.stop_run(run_dir, force=force, grace_seconds=0.2) is True

    server.wait(timeout=5)
    assert not proc_tree.identity_alive(*task)
    assert not (run_dir / "build.pid").exists()


@pytest.mark.parametrize("requested", [False, True])
@pytest.mark.parametrize("force", [False, True])
def test_identity_unrecorded_cooker_is_named_not_signalled(
    tmp_path: Path, procs: _Procs, capsys: pytest.CaptureFixture[str], force: bool, requested: bool
) -> None:
    run_dir = _make_run_dir(tmp_path)
    _lose_the_leader(run_dir, procs)
    if requested:
        # A clock that stepped back makes the later server look older than the stop.
        (run_dir / run_records.STOP_REQUEST_FILENAME).write_text('{"requested_at": "2999-01-01T00:00:00+00:00"}')
    later, task = procs.server(run_dir)

    assert build_stop.stop_run(run_dir, force=force, grace_seconds=0.2) is False

    assert later.poll() is None
    assert proc_tree.identity_alive(*task)
    assert _record_present(run_dir)
    err = capsys.readouterr().err
    assert f"(pids [{later.pid}])" in err
    assert "to try again" not in err


def test_identity_stop_names_a_later_server_beside_the_survivor(
    tmp_path: Path, procs: _Procs, capsys: pytest.CaptureFixture[str]
) -> None:
    run_dir = _make_run_dir(tmp_path)
    survivor, _task = procs.server(run_dir)
    _lose_the_leader(run_dir, procs)
    later, later_task = procs.server(run_dir)

    assert build_stop.stop_run(run_dir, force=True) is False

    survivor.wait(timeout=5)
    assert later.poll() is None
    assert proc_tree.identity_alive(*later_task)
    err = capsys.readouterr().err
    assert f"(pids [{later.pid}]) run in this build directory" in err
    assert "to try again" not in err


def test_identity_reused_pid_is_not_signalled(tmp_path: Path, procs: _Procs) -> None:
    run_dir = _make_run_dir(tmp_path)
    server, _task = procs.server(run_dir)
    _lose_the_leader(run_dir, procs)
    meta = json.loads((run_dir / "build.meta.json").read_text())
    meta["procs"][0]["start"] -= 1
    (run_dir / "build.meta.json").write_text(json.dumps(meta))

    assert build_stop.stop_run(run_dir, force=True) is False
    assert build_stop._signal_identity(server.pid, meta["procs"][0]["start"], signal.SIGKILL) is False
    assert server.poll() is None


def test_identity_of_the_servers_is_recorded_before_the_first_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, procs: _Procs
) -> None:
    run_dir = _make_run_dir(tmp_path)
    leader = procs.leader()
    launch_record.write_launch_record(run_dir, pgid=leader.pid, mode="host")
    server, _task = procs.server(run_dir)
    seen: list[list[int]] = []
    real_killpg = os.killpg

    def killpg(pgid: int, sig: int) -> None:
        if sig != 0:
            seen.append(launch_record.live_procs(run_dir))
        real_killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", killpg)
    monkeypatch.setattr(build_stop, "_graceful_wait", lambda **_kw: "drained")

    build_stop.stop_run(run_dir)

    assert seen == [[server.pid]]


def test_identity_decides_an_escalation_after_the_leader_has_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, procs: _Procs
) -> None:
    """A cooker that starts during the wait, after the leader ended, is a later session's."""
    run_dir = _make_run_dir(tmp_path)
    leader = procs.leader()
    launch_record.write_launch_record(run_dir, pgid=leader.pid, mode="host")
    server, task = procs.server(run_dir)
    later: list[subprocess.Popen[bytes]] = []

    def wait(*, ctx: build_stop._WaitCtx) -> str:
        leader.wait(timeout=5)
        later.append(procs.server(run_dir)[0])
        ctx.escalate()
        return "escalated"

    monkeypatch.setattr(build_stop, "_graceful_wait", wait)

    assert build_stop.stop_run(run_dir) is False

    server.wait(timeout=5)
    assert not proc_tree.identity_alive(*task)
    assert later[0].poll() is None


def test_identity_survivor_left_by_a_stop_gets_the_exact_retry_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, procs: _Procs, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = make_build_config(workspace=tmp_path / "my ws", bsp_family="nxp")
    monkeypatch.setattr(lock_gate, "lock_mutation_guard", lambda _cfg: None)
    run_dir = _make_run_dir_for_cfg(cfg)
    server, _task = procs.server(run_dir)
    _lose_the_leader(run_dir, procs)
    monkeypatch.setattr(build_stop, "_signal_identity", lambda *_a: False)

    assert build_stop.stop_run(run_dir, cfg, force=True) is False

    assert server.poll() is None
    assert f"to try again: bakar stop --run {run_dir.name} -w '{cfg.workspace}'\n" in capsys.readouterr().err


def test_identity_picks_the_run_that_owns_the_survivor(tmp_path: Path, procs: _Procs) -> None:
    """A newer run whose record also stayed does not hide it."""
    older = _make_run_dir(tmp_path, "20260618-120000")
    server, _task = procs.server(older)
    _lose_the_leader(older, procs)
    newer = _make_run_dir(tmp_path, "20260618-130000")
    launch_record.write_launch_record(newer, pgid=2**30, mode="host")

    assert build_stop.stop_build(tmp_path, force=True) is True

    server.wait(timeout=5)
    assert not (older / "build.pid").exists()


@pytest.mark.parametrize("owner", ["later", "survivor"])
def test_identity_decides_whether_a_stopped_run_was_interrupted(tmp_path: Path, procs: _Procs, owner: str) -> None:
    run_dir = _make_run_dir(tmp_path, "20260618-120000-99999999")
    if owner == "survivor":
        procs.server(run_dir)
    _lose_the_leader(run_dir, procs)
    run_records.write_stop_request(run_dir, force=False)
    if owner == "later":
        procs.server(run_dir)

    reported = "previous build interrupted uncleanly" in _unclean_stop_output(tmp_path)

    assert reported is (owner == "survivor")
    assert (run_dir / "unclean-stop-reported").exists()


def test_identity_of_a_reused_group_number_is_no_living_process_of_a_stopped_run(tmp_path: Path, procs: _Procs) -> None:
    """The number now leads another kas group, so the command line alone would match."""
    run_dir = _make_run_dir(tmp_path, "20260618-120000-99999999")
    launch_record.write_launch_record(run_dir, pgid=procs.leader().pid, mode="host")
    meta = json.loads((run_dir / "build.meta.json").read_text())
    (run_dir / "build.meta.json").write_text(json.dumps(meta | {"leader_start": 1}))
    run_records.write_stop_request(run_dir, force=False)

    assert _unclean_stop_output(tmp_path).strip() == ""


@pytest.mark.parametrize("during", ["ladder", "reap"])
def test_capture_timeout_abort_ends_the_command_after_the_reap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during: str
) -> None:
    cfg = make_build_config(workspace=tmp_path)
    cfg.bsp_root.mkdir(parents=True, exist_ok=True)
    cfg.bitbake_bin_path.mkdir(parents=True, exist_ok=True)

    class Proc(_FakeCaptureProc):
        def wait(self, timeout: float | None = None) -> int:
            if during == "reap" and self.wait_timeouts:
                _interrupt_self()
            return super().wait(timeout)

    proc = Proc(rc=-9, timeouts=1)
    _stub_capture_launch(monkeypatch, proc)
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: True)
    calls = _record_killpg(monkeypatch)
    monkeypatch.setattr(build_stop.time, "sleep", _interrupt_self if during == "ladder" else lambda _s: None)
    # The real ladder, so that its own SIGINT protection is nested in the branch's.
    monkeypatch.setattr(build_stop, "escalate_process_tree", lambda _pid, _run_dir: build_stop._escalate_host(4242))
    before = signal.getsignal(signal.SIGINT)

    with RunLogger(runs_dir=cfg.runs_dir) as log:
        capture = ShellCapture(stdout_path=log.run_dir / "out.log", timeout=900.0, isolate_process_group=True)
        with pytest.raises(KeyboardInterrupt):
            run_shell_capture(_capture_ctx(cfg, log), "bitbake -g x", capture)
        events = log.events_path.read_text(encoding="utf-8")

    assert calls == [(4242, signal.SIGTERM), (4242, signal.SIGKILL)]
    assert proc.wait_timeouts == [900.0, 5.0]
    assert "no exit after" in events
    assert signal.getsignal(signal.SIGINT) is before
