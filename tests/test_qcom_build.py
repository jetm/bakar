"""Tests for the QLI ``bitbake`` build step and its dispatch wiring.

``qcom_build.run`` sources the QLI ``setup-environment`` and runs ``bitbake``
in one bash subshell rooted at ``<ws>/qcom`` (the exported env does not survive
across processes). The ``subprocess.Popen`` is mocked at the module-qualified
path; assertions inspect the recorded bash command string, cwd, and env.

The dispatch tests drive ``_run_manifest_build`` directly with every
collaborator stubbed and assert that the qcom branch calls ``step_qcom_build``
and skips the kas path, while the nxp branch still runs the kas path.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
from rich.console import Console

from bakar import build_scope, build_stop, launch_record, lock_gate, run_records
from bakar.commands.build import _BuildCtx, _run_manifest_build
from bakar.config import (
    DEFAULT_QCOM_MANIFEST,
    DEFAULT_QCOM_REPO_BRANCH,
    DEFAULT_QCOM_REPO_URL,
    BuildConfig,
)
from bakar.observability import RunLogger
from bakar.steps import qcom_build as qcom_build_step

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

pytestmark = pytest.mark.unit

# Argument zero of a stand-in server: the program is what makes a process a bitbake server.
_SERVER = "/x/bin/bitbake-server"


def _qcom_cfg(workspace: Path) -> BuildConfig:
    """Minimal qcom BuildConfig pointing at a tmp_path workspace."""
    return BuildConfig(
        workspace=workspace,
        bsp_family="qcom",
        machine="exmp-q911",
        distro="qcom-wayland",
        image="qcom-multimedia-image",
        manifest=DEFAULT_QCOM_MANIFEST,
        repo_url=DEFAULT_QCOM_REPO_URL,
        repo_branch=DEFAULT_QCOM_REPO_BRANCH,
        # Scope off by default in these tests so wrap_build_command is a no-op
        # (no systemd-run probe, argv stays ``["bash", "-c", ...]``); the scoped
        # path is covered by test_qcom_build_wraps_in_systemd_scope.
        scope=False,
    )


class _FakePopen:
    """Stand-in for ``subprocess.Popen`` with an iterable ``stdout`` and ``wait``."""

    # Above the kernel's pid ceiling, so no real process or group can have it.
    pid = 2**31 - 1

    def __init__(self, argv: list[str], returncode: int, output_lines: Iterable[str], **kwargs: Any) -> None:
        self.args = argv
        self.kwargs = kwargs
        self._returncode = returncode
        self.stdout = iter(output_lines)

    def wait(self, timeout: float | None = None) -> int:
        return self._returncode


class _PopenRecorder:
    """Records the argv and kwargs of every ``subprocess.Popen`` call."""

    def __init__(self, returncode: int = 0, output_lines: Iterable[str] = ()) -> None:
        self.calls: list[tuple[list[str], dict]] = []
        self._rc = returncode
        self._lines = output_lines

    def __call__(self, argv: list[str], **kwargs: Any) -> _FakePopen:
        self.calls.append((argv, kwargs))
        return _FakePopen(argv, self._rc, self._lines, **kwargs)

    @property
    def bash_command(self) -> str:
        """The command string from the recorded ``["bash", "-c", <cmd>]`` argv."""
        return str(self.calls[0][0][2])

    @property
    def cwd(self) -> Any:
        return self.calls[0][1]["cwd"]

    @property
    def env(self) -> dict[str, str]:
        return self.calls[0][1]["env"]


class _FakeLogger(RunLogger):
    def __init__(self, run_dir: Path) -> None:
        self._run_dir = run_dir
        self.events: list[tuple[str, str, dict]] = []

    @property
    def run_dir(self) -> Path:
        return self._run_dir

    def step_start(self, step: str, **fields: Any) -> None:
        self.events.append(("step_start", step, fields))

    def step_ok(self, step: str, **fields: Any) -> None:
        self.events.append(("step_ok", step, fields))

    def step_fail(self, step: str, reason: str, **fields: Any) -> None:
        self.events.append(("step_fail", step, {"reason": reason, **fields}))

    def info(self, msg: str, **fields: Any) -> None:
        self.events.append(("info", msg, fields))

    def warn(self, msg: str, **fields: Any) -> None:
        self.events.append(("warn", msg, fields))


def _no_buildtools(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear every buildtools detection source so detect_buildtools is absent."""
    from types import SimpleNamespace

    monkeypatch.delenv("OECORE_NATIVE_SYSROOT", raising=False)
    monkeypatch.delenv("BAKAR_BUILDTOOLS_DIR", raising=False)
    monkeypatch.setattr(
        "bakar.buildtools.load_user_config",
        lambda: SimpleNamespace(buildtools_dir=None, buildtools_dirs={}),
    )


# ---------------------------------------------------------------------------
# qcom_build.run
# ---------------------------------------------------------------------------


def test_qcom_build_single_bash_invocation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One bash -c invocation sources setup-environment and runs bitbake <target>."""
    _no_buildtools(monkeypatch)
    cfg = _qcom_cfg(tmp_path)
    log = _FakeLogger(tmp_path)
    recorder = _PopenRecorder(returncode=0)
    monkeypatch.setattr(qcom_build_step.subprocess, "Popen", recorder)

    rc = qcom_build_step.run(cfg, log, target="qcom-multimedia-image")

    assert rc == 0
    assert len(recorder.calls) == 1, f"expected one Popen call, got {recorder.calls!r}"
    argv = recorder.calls[0][0]
    assert argv[0] == "bash" and argv[1] == "-c", f"not a bash -c invocation: {argv!r}"
    cmd = recorder.bash_command
    assert ". ./setup-environment" in cmd, f"setup-environment not sourced: {cmd!r}"
    assert "bitbake -w " in cmd, f"bitbake not invoked: {cmd!r}"
    assert cmd.endswith(" qcom-multimedia-image"), f"bitbake target missing: {cmd!r}"
    assert recorder.cwd == tmp_path / "qcom", f"wrong cwd: {recorder.cwd!r}"
    env = recorder.env
    assert env["MACHINE"] == "exmp-q911"
    assert env["DISTRO"] == "qcom-wayland"
    assert env["QCOM_SELECTED_BSP"] == "custom"
    assert env["EXTRALAYERS"] == "meta-qcom-qim-product-sdk meta-innodisk-iq"
    assert any(ev[0] == "step_ok" for ev in log.events), f"expected step_ok, got {log.events!r}"


def test_qcom_build_emits_monitor_artifacts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The build points bitbake's eventlog at the run dir and streams to kas.log.

    ``bakar monitor``/``log``/``triage`` read ``<run>/bitbake_eventlog.json`` and
    ``<run>/kas.log``; the direct-bitbake path must produce both, matching the
    kas path, or the monitor shows an empty build for a qcom run.
    """
    _no_buildtools(monkeypatch)
    cfg = _qcom_cfg(tmp_path)
    run_dir = tmp_path / "qcom" / "build-qcom-wayland" / "runs" / "20260101-000000"
    run_dir.mkdir(parents=True)
    log = _FakeLogger(run_dir)
    recorder = _PopenRecorder(returncode=0)
    monkeypatch.setattr(qcom_build_step.subprocess, "Popen", recorder)

    qcom_build_step.run(cfg, log, target="qcom-multimedia-image")
    assert f"bitbake -w {run_dir / 'bitbake_eventlog.json'} " in recorder.bash_command
    # A per-run path in the environment would change bitbake's configuration hash.
    assert "BB_DEFAULT_EVENTLOG" not in recorder.env
    assert "BB_DEFAULT_EVENTLOG" not in recorder.env.get("BB_ENV_PASSTHROUGH_ADDITIONS", "")
    # The stream target is kas.log (bakar's conventional build-log name), not
    # bitbake.log; _stream_build opens it for writing, so it must exist after run.
    assert (run_dir / "kas.log").exists(), "stream log must be kas.log"
    assert not (run_dir / "bitbake.log").exists(), "stream must not write bitbake.log"


def test_qcom_build_streams_to_stderr_not_stdout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The echoed build stream goes to stderr, leaving stdout empty.

    stdout is reserved for machine-readable payloads, and the kas families write
    no build output there. A qcom build that echoed to stdout would make
    ``bakar build > payload`` mean two different things depending on which BSP
    the workspace holds.
    """
    _no_buildtools(monkeypatch)
    cfg = _qcom_cfg(tmp_path)
    run_dir = tmp_path / "qcom" / "build-qcom-wayland" / "runs" / "20260101-000000"
    run_dir.mkdir(parents=True)
    log = _FakeLogger(run_dir)
    recorder = _PopenRecorder(returncode=0, output_lines=("NOTE: Executing Tasks\n",))
    monkeypatch.setattr(qcom_build_step.subprocess, "Popen", recorder)

    qcom_build_step.run(cfg, log, target="qcom-multimedia-image")

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "NOTE: Executing Tasks" in captured.err
    # The run log still mirrors the stream regardless of which console stream
    # the echo went to.
    assert "NOTE: Executing Tasks" in (run_dir / "kas.log").read_text(encoding="utf-8")


def test_qcom_build_sources_buildtools_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A BAKAR_BUILDTOOLS_DIR env script is sourced before setup-environment."""
    bt = tmp_path / "buildtools"
    bt.mkdir()
    env_script = bt / "environment-setup-foo"
    env_script.write_text("#!/bin/sh\n")

    monkeypatch.delenv("OECORE_NATIVE_SYSROOT", raising=False)
    monkeypatch.setenv("BAKAR_BUILDTOOLS_DIR", str(bt))

    cfg = _qcom_cfg(tmp_path)
    log = _FakeLogger(tmp_path)
    recorder = _PopenRecorder(returncode=0)
    monkeypatch.setattr(qcom_build_step.subprocess, "Popen", recorder)

    qcom_build_step.run(cfg, log, target="qcom-multimedia-image")

    cmd = recorder.bash_command
    assert str(env_script) in cmd, f"env script not sourced: {cmd!r}"
    assert cmd.index(str(env_script)) < cmd.index("setup-environment"), (
        f"buildtools env script must be sourced before setup-environment: {cmd!r}"
    )


def test_qcom_build_keep_going_adds_k(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """keep_going=True passes -k to bitbake."""
    _no_buildtools(monkeypatch)
    cfg = _qcom_cfg(tmp_path)
    log = _FakeLogger(tmp_path)
    recorder = _PopenRecorder(returncode=0)
    monkeypatch.setattr(qcom_build_step.subprocess, "Popen", recorder)

    qcom_build_step.run(cfg, log, target="qcom-multimedia-image", keep_going=True)

    assert recorder.bash_command.endswith(" -k qcom-multimedia-image")


def test_qcom_build_dry_run_skips_bitbake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """dry_run=True never invokes bitbake and returns 0."""
    _no_buildtools(monkeypatch)
    cfg = _qcom_cfg(tmp_path)
    log = _FakeLogger(tmp_path)
    recorder = _PopenRecorder(returncode=0)
    monkeypatch.setattr(qcom_build_step.subprocess, "Popen", recorder)

    rc = qcom_build_step.run(cfg, log, target="qcom-multimedia-image", dry_run=True)

    assert rc == 0
    assert len(recorder.calls) == 0, f"dry-run must not invoke Popen: {recorder.calls!r}"


def test_qcom_build_returns_nonzero_rc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-zero bitbake exit code is returned, not raised, and step_fail is logged."""
    _no_buildtools(monkeypatch)
    cfg = _qcom_cfg(tmp_path)
    log = _FakeLogger(tmp_path)
    recorder = _PopenRecorder(returncode=2)
    monkeypatch.setattr(qcom_build_step.subprocess, "Popen", recorder)

    rc = qcom_build_step.run(cfg, log, target="qcom-multimedia-image")

    assert rc == 2
    assert any(ev[0] == "step_fail" for ev in log.events), f"expected step_fail, got {log.events!r}"


def test_qcom_build_wraps_in_systemd_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With scoping enabled and systemd-run available, the build is wrapped in a scope."""
    _no_buildtools(monkeypatch)
    monkeypatch.setattr("bakar.build_scope.systemd_run_available", lambda: True)
    # Stub the pre-launch scope reset and idle-scope reclaim (their own
    # subprocess.run calls would otherwise hit the global Popen recorder below -
    # subprocess.run drives Popen as a context manager); both behaviors are
    # covered in test_build_scope.
    monkeypatch.setattr("bakar.build_scope._reset_stale_scope", lambda _unit: None)
    # No scope present, so the launch takes the config-derived name unchanged.
    monkeypatch.setattr("bakar.build_scope._settle_scope", lambda _unit, **_kw: build_scope.SCOPE_ABSENT)
    cfg = replace(_qcom_cfg(tmp_path), scope=True)
    log = _FakeLogger(tmp_path)
    recorder = _PopenRecorder(returncode=0)
    monkeypatch.setattr(qcom_build_step.subprocess, "Popen", recorder)

    qcom_build_step.run(cfg, log, target="qcom-multimedia-image")

    argv = recorder.calls[0][0]
    assert argv[0] == "systemd-run", f"build not wrapped in a systemd scope: {argv!r}"
    assert "bash" in argv and "-c" in argv, f"bash invocation missing from scoped argv: {argv!r}"
    assert any(tok.endswith(" qcom-multimedia-image") for tok in argv), f"bitbake target missing: {argv!r}"


# ---------------------------------------------------------------------------
# qcom_build.run - lock gate and ownership marker
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _local_filesystem(monkeypatch: pytest.MonkeyPatch) -> None:
    """Report every path as local: the NFS probe shells out, and these tests replace ``Popen``."""
    monkeypatch.setattr("bakar.mounts.is_path_on_nfs", lambda _path: False)


def test_qcom_marker_path_is_the_distro_build_directory(tmp_path: Path) -> None:
    """The marker sits in ``build-<distro>`` beside the ``bitbake.lock`` bitbake creates."""
    cfg = _qcom_cfg(tmp_path)

    marker = lock_gate.lock_marker_path(cfg)

    build_dir = tmp_path / cfg.workspace_subdir / "build-qcom-wayland"
    assert marker.parent == build_dir
    assert marker.parent == cfg.bsp_root / cfg.build_dir_name


def test_qcom_build_writes_the_marker_around_the_stream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The marker exists, naming this host, while bitbake streams, and is gone afterwards."""
    import socket

    _no_buildtools(monkeypatch)
    cfg = _qcom_cfg(tmp_path)
    log = _FakeLogger(tmp_path)
    marker = lock_gate.lock_marker_path(cfg)
    seen: list[str | None] = []

    def fake_stream(argv: list[str], *, cwd: Path, env: dict[str, str], log_path: Path) -> int:
        seen.append(marker.read_text().strip() if marker.exists() else None)
        return 0

    monkeypatch.setattr(qcom_build_step, "_stream_build", fake_stream)

    rc = qcom_build_step.run(cfg, log, target="qcom-multimedia-image")

    assert rc == 0
    assert seen == [socket.gethostname()]
    assert not marker.exists()


def test_qcom_build_refuses_on_a_peer_held_lock_without_starting_bitbake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A foreign-host marker refuses the run with step_fail and never starts bitbake."""
    _no_buildtools(monkeypatch)
    cfg = _qcom_cfg(tmp_path)
    log = _FakeLogger(tmp_path)
    marker = lock_gate.lock_marker_path(cfg)
    marker.parent.mkdir(parents=True)
    marker.write_text("some-peer-node\n")
    recorder = _PopenRecorder(returncode=0)
    monkeypatch.setattr(qcom_build_step.subprocess, "Popen", recorder)

    rc = qcom_build_step.run(cfg, log, target="qcom-multimedia-image")

    assert rc == 1
    assert recorder.calls == [], "bitbake must not start while a peer holds the marker"
    fails = [ev for ev in log.events if ev[0] == "step_fail"]
    assert len(fails) == 1
    assert fails[0][1] == "qcom_build"
    assert "some-peer-node" in fails[0][2]["reason"]
    assert fails[0][2]["target"] == "qcom-multimedia-image"
    assert marker.read_text().strip() == "some-peer-node"


def test_qcom_build_refuses_when_the_marker_claim_finds_a_peer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A peer that appears after the gate passed still stops the launch via the marker claim."""
    _no_buildtools(monkeypatch)
    cfg = _qcom_cfg(tmp_path)
    log = _FakeLogger(tmp_path)
    marker = lock_gate.lock_marker_path(cfg)
    marker.parent.mkdir(parents=True)
    marker.write_text("late-peer\n")
    monkeypatch.setattr(qcom_build_step, "clear_stale_bitbake_locks", lambda _cfg: lock_gate.LockClearOutcome([]))
    recorder = _PopenRecorder(returncode=0)
    monkeypatch.setattr(qcom_build_step.subprocess, "Popen", recorder)

    rc = qcom_build_step.run(cfg, log, target="qcom-multimedia-image")

    assert rc == 1
    assert recorder.calls == []
    assert any(ev[0] == "step_fail" and "late-peer" in ev[2]["reason"] for ev in log.events)


def test_qcom_build_dry_run_takes_no_gate_or_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A dry run neither consults the lock gate nor touches the marker."""
    _no_buildtools(monkeypatch)
    cfg = _qcom_cfg(tmp_path)
    log = _FakeLogger(tmp_path)
    gate = MagicMock()
    monkeypatch.setattr(qcom_build_step, "clear_stale_bitbake_locks", gate)
    monkeypatch.setattr(qcom_build_step, "lock_owner_marker", gate)

    rc = qcom_build_step.run(cfg, log, target="qcom-multimedia-image", dry_run=True)

    assert rc == 0
    gate.assert_not_called()
    assert not lock_gate.lock_marker_path(cfg).exists()


# ---------------------------------------------------------------------------
# qcom_build.run - warning about an interrupted run
# ---------------------------------------------------------------------------


def test_qcom_build_warns_about_an_interrupted_run_but_not_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The next start names the interrupted run once; its own run is never named."""
    _no_buildtools(monkeypatch)
    cfg = _qcom_cfg(tmp_path)
    interrupted = cfg.runs_dir / "20260618-120000"
    interrupted.mkdir(parents=True)
    launch_record.write_pid(interrupted, _FakePopen.pid)
    own = cfg.runs_dir / "20260618-130000"
    own.mkdir()
    log = _FakeLogger(own)
    log.render_console = Console(record=True, width=300)
    monkeypatch.setattr(qcom_build_step.subprocess, "Popen", _PopenRecorder(returncode=0))

    assert qcom_build_step.run(cfg, log, target="qcom-multimedia-image", dry_run=True) == 0
    assert log.render_console.export_text().strip() == ""

    assert qcom_build_step.run(cfg, log, target="qcom-multimedia-image") == 0
    first = log.render_console.export_text()
    assert first.count("previous build interrupted uncleanly") == 1
    assert "build-qcom-wayland/runs/20260618-120000" in first
    assert "20260618-130000" not in first

    assert qcom_build_step.run(cfg, log, target="qcom-multimedia-image") == 0
    assert log.render_console.export_text().strip() == ""


# ---------------------------------------------------------------------------
# qcom_build.run - launch record, interrupt and abandoned stream
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "stream",
    [
        pytest.param(lambda: [OSError("disk full")], id="write-error"),
        pytest.param(lambda: [KeyboardInterrupt(), KeyboardInterrupt(), KeyboardInterrupt()], id="third-ctrl-c"),
    ],
)
def test_qcom_build_ends_the_group_when_the_stream_is_abandoned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stream: Callable[[], list[BaseException]]
) -> None:
    """Leaving early must not leave a build running that ``bakar stop`` has no record of."""
    _no_buildtools(monkeypatch)
    items = stream()
    monkeypatch.setattr(qcom_build_step.subprocess, "Popen", _PopenRecorder(output_lines=_ScriptedLines(*items)))
    monkeypatch.setattr(build_stop, "stop_running_proc", lambda _proc: None)
    ended: list[tuple[int, Path, bool, bool]] = []

    def fake_escalate(leader_pid: int, run_dir: Path) -> list:
        # A further Ctrl-C must not be able to cancel the kill.
        ignored = isinstance(signal.getsignal(signal.SIGINT), build_stop.IgnoredSigint)
        ended.append((leader_pid, run_dir, (tmp_path / "build.pid").exists(), ignored))
        return []

    monkeypatch.setattr(build_stop, "escalate_process_tree", fake_escalate)
    handler = signal.getsignal(signal.SIGINT)

    with pytest.raises(type(items[-1])):
        qcom_build_step.run(_qcom_cfg(tmp_path), _FakeLogger(tmp_path), target="qcom-multimedia-image")

    assert ended == [(_FakePopen.pid, tmp_path, True, True)]
    assert signal.getsignal(signal.SIGINT) is handler
    assert not (tmp_path / "build.pid").exists()


def test_qcom_build_keeps_the_record_of_a_build_that_survives_the_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_buildtools(monkeypatch)
    recorder = _PopenRecorder(output_lines=_ScriptedLines(OSError("disk full")))
    monkeypatch.setattr(qcom_build_step.subprocess, "Popen", recorder)
    monkeypatch.setattr(build_stop, "escalate_process_tree", lambda _pid, _run_dir: [])
    monkeypatch.setattr(qcom_build_step.proc_tree, "_host_build_alive", lambda _pid, _run_dir: True)
    monkeypatch.setattr(qcom_build_step, "_SURVIVOR_SECONDS", 0.0)

    with pytest.raises(OSError, match="disk full"):
        qcom_build_step.run(_qcom_cfg(tmp_path), _FakeLogger(tmp_path), target="qcom-multimedia-image")

    assert (tmp_path / "build.pid").exists()


@pytest.fixture
def spawn() -> Iterator[Callable[..., subprocess.Popen[bytes]]]:
    """Start idle group leaders that show the given extra argv; kill them at the end.

    ``program`` is argument zero, the name the process runs as; the binary is always bash.
    """
    procs: list[subprocess.Popen[bytes]] = []

    def _spawn(*argv: str, program: str = "bash") -> subprocess.Popen[bytes]:
        proc = subprocess.Popen(
            [program, "-c", "read -r _", *argv],
            executable=shutil.which("bash"),
            stdin=subprocess.PIPE,
            start_new_session=True,
        )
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


def _abandon_build(
    build_dir: Path, monkeypatch: pytest.MonkeyPatch, leader: subprocess.Popen[bytes], lines: Iterable[str]
) -> Path:
    """Run a build led by ``leader`` whose stream breaks and whose kill ends only the leader."""
    _no_buildtools(monkeypatch)
    run_dir = build_dir / "runs" / "20260618-120000"
    run_dir.mkdir(parents=True)

    class _LedPopen(_FakePopen):
        pid = leader.pid

    def end_leader(_pid: int, _run_dir: Path) -> list:
        leader.kill()
        leader.wait()
        return []

    monkeypatch.setattr(qcom_build_step.subprocess, "Popen", lambda argv, **kw: _LedPopen(argv, 0, lines, **kw))
    monkeypatch.setattr(build_stop, "escalate_process_tree", end_leader)
    monkeypatch.setattr(qcom_build_step, "_SURVIVOR_SECONDS", 0.0)
    with pytest.raises(OSError, match="disk full"):
        qcom_build_step.run(_qcom_cfg(build_dir), _FakeLogger(run_dir), target="qcom-multimedia-image")
    return run_dir


@pytest.mark.parametrize("lock_names_it", [True, False])
def test_qcom_survivor_identity_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawn, *, lock_names_it: bool
) -> None:
    """A server that outlives the kill is in the record, and no stop request is invented for it."""
    lock = tmp_path / "bitbake.lock"
    leader, server = spawn(), spawn(str(lock), program=_SERVER)
    lock.write_text(f"{server.pid}\n" if lock_names_it else "")

    run_dir = _abandon_build(tmp_path, monkeypatch, leader, _ScriptedLines(OSError("disk full")))

    assert launch_record.live_procs(run_dir) == [server.pid]
    assert run_records.read_stop_request(run_dir) is None


def test_qcom_survivor_identity_is_recorded_while_streaming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawn
) -> None:
    """The server is recorded as soon as the lock names it, not only when the build is killed."""
    lock = tmp_path / "bitbake.lock"
    leader, server = spawn(), spawn(str(lock), program=_SERVER)
    seen: list[list[int]] = []

    def lines() -> Iterator[str]:
        run_dir = tmp_path / "runs" / "20260618-120000"
        yield "NOTE: Starting bitbake server...\n"
        seen.append(launch_record.live_procs(run_dir))
        lock.write_text(f"{server.pid}\n")
        yield "Loading cache...done.\n"
        seen.append(launch_record.live_procs(run_dir))
        raise OSError("disk full")

    _abandon_build(tmp_path, monkeypatch, leader, lines())

    assert seen == [[], [server.pid]]


def test_qcom_survivor_identity_skips_a_later_sessions_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawn
) -> None:
    """Once the leader is dead, a server on the same lock may be another session's."""
    lock = tmp_path / "bitbake.lock"
    leader, server = spawn(), spawn(str(lock), program=_SERVER)

    def lines() -> Iterator[str]:
        leader.kill()
        os.waitid(os.P_PID, leader.pid, os.WEXITED | os.WNOWAIT)
        lock.write_text(f"{server.pid}\n")
        yield "late output\n"
        raise OSError("disk full")

    run_dir = _abandon_build(tmp_path, monkeypatch, leader, lines())

    assert (run_dir / "build.meta.json").exists()
    assert launch_record.live_procs(run_dir) == []


def test_qcom_survivor_identity_needs_a_server_command_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawn
) -> None:
    """A stale lock can name a pid that now belongs to any process."""
    lock = tmp_path / "bitbake.lock"
    leader, reader = spawn(), spawn("tail", str(lock))
    lock.write_text(f"{reader.pid}\n")
    seen: list[launch_record.LaunchRecord] = []

    def lines() -> Iterator[str]:
        yield "NOTE: one\n"
        seen.append(launch_record.read_launch_record(tmp_path / "runs" / "20260618-120000"))
        raise OSError("disk full")

    _abandon_build(tmp_path, monkeypatch, leader, lines())

    assert [(record.pgid, record.procs) for record in seen] == [(leader.pid, {})]


class _Gone:
    """A stderr whose reader has exited, as with a ``tee`` killed by Ctrl-C."""

    def write(self, _text: str) -> int:
        raise BrokenPipeError

    def flush(self) -> None:
        raise BrokenPipeError


def test_qcom_build_drains_the_build_when_stderr_is_gone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Losing the echo must not end the build: kas.log keeps it and BitBake finishes."""
    _no_buildtools(monkeypatch)
    recorder = _PopenRecorder(output_lines=["NOTE: one\n", "NOTE: two\n"])
    monkeypatch.setattr(qcom_build_step.subprocess, "Popen", recorder)
    ended: list[int] = []
    monkeypatch.setattr(build_stop, "escalate_process_tree", lambda pid, _run_dir: ended.append(pid))

    with monkeypatch.context() as patched:
        patched.setattr(qcom_build_step.sys, "stderr", _Gone())
        rc = qcom_build_step.run(_qcom_cfg(tmp_path), _FakeLogger(tmp_path), target="qcom-multimedia-image")

    assert rc == 0
    assert ended == []
    assert (tmp_path / "kas.log").read_text(encoding="utf-8") == "NOTE: one\nNOTE: two\n"


def test_qcom_build_ends_an_abandoned_build_when_stderr_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_buildtools(monkeypatch)
    recorder = _PopenRecorder(output_lines=_ScriptedLines(OSError("disk full")))
    monkeypatch.setattr(qcom_build_step.subprocess, "Popen", recorder)
    ended: list[int] = []
    monkeypatch.setattr(build_stop, "escalate_process_tree", lambda pid, _run_dir: ended.append(pid))

    with monkeypatch.context() as patched:
        patched.setattr(qcom_build_step.sys, "stderr", _Gone())
        with pytest.raises(OSError, match="disk full"):
            qcom_build_step.run(_qcom_cfg(tmp_path), _FakeLogger(tmp_path), target="qcom-multimedia-image")

    assert ended == [_FakePopen.pid]


@pytest.mark.parametrize("returncode", [0, 2])
def test_qcom_build_records_the_launch_only_while_streaming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, returncode: int
) -> None:
    """The record names the child's own group while it streams and is gone after success and failure."""
    _no_buildtools(monkeypatch)
    seen: list[launch_record.LaunchRecord] = []

    def lines() -> Iterator[str]:
        seen.append(launch_record.read_launch_record(tmp_path))
        yield "NOTE: Executing Tasks\n"

    recorder = _PopenRecorder(returncode=returncode, output_lines=lines())
    monkeypatch.setattr(qcom_build_step.subprocess, "Popen", recorder)

    rc = qcom_build_step.run(_qcom_cfg(tmp_path), _FakeLogger(tmp_path), target="qcom-multimedia-image")

    assert rc == returncode
    assert seen == [launch_record.LaunchRecord(pgid=_FakePopen.pid, mode="host", leader="bitbake")]
    assert recorder.calls[0][1]["start_new_session"] is True
    assert not (tmp_path / "build.pid").exists()
    assert not (tmp_path / "build.meta.json").exists()


@pytest.mark.parametrize(
    ("stop_requested", "alive", "kept"),
    [
        pytest.param(True, True, True, id="stop-and-cooker-lives"),
        pytest.param(False, True, False, id="no-stop-request"),
        pytest.param(True, False, False, id="stop-and-nothing-alive"),
    ],
)
def test_qcom_build_finished_survives_stop_decides_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, stop_requested: bool, alive: bool, kept: bool
) -> None:
    """A stop can end bitbake's client and leave the cooker; ``bakar stop`` needs the record to reach it."""
    _no_buildtools(monkeypatch)

    def lines() -> Iterator[str]:
        if stop_requested:
            assert run_records.write_stop_request(tmp_path, force=False)
        yield "NOTE: Executing Tasks\n"

    monkeypatch.setattr(qcom_build_step.subprocess, "Popen", _PopenRecorder(output_lines=lines()))
    looked: list[int | None] = []

    def fake_alive(pgid: int | None, _run_dir: Path) -> bool:
        looked.append(pgid)
        return alive

    monkeypatch.setattr(qcom_build_step.proc_tree, "_host_build_alive", fake_alive)
    monkeypatch.setattr(build_stop, "_SURVIVOR_GRACE_SECONDS", 0.0)

    qcom_build_step.run(_qcom_cfg(tmp_path), _FakeLogger(tmp_path), target="qcom-multimedia-image")

    assert set(looked) <= {_FakePopen.pid}
    assert (tmp_path / "build.pid").exists() is kept
    assert (tmp_path / "build.meta.json").exists() is kept


class _ScriptedLines:
    """Output whose reader raises each exception item and can then read on, as a real pipe can."""

    def __init__(self, *items: str | BaseException) -> None:
        self._items = iter(items)

    def __iter__(self) -> Iterator[str]:
        return self

    def __next__(self) -> str:
        item = next(self._items)
        if isinstance(item, BaseException):
            raise item
        return item


def test_qcom_build_removes_the_launch_record_when_the_stream_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record written at launch does not outlive a stream that breaks."""
    _no_buildtools(monkeypatch)
    recorder = _PopenRecorder(output_lines=_ScriptedLines(OSError("stream broke")))
    monkeypatch.setattr(qcom_build_step.subprocess, "Popen", recorder)
    removed: list[bool] = []
    real_remove = launch_record.remove_pid

    def recording_remove(run_dir: Path) -> None:
        removed.append((run_dir / "build.pid").exists())
        real_remove(run_dir)

    monkeypatch.setattr(launch_record, "remove_pid", recording_remove)

    with pytest.raises(OSError, match="stream broke"):
        qcom_build_step.run(_qcom_cfg(tmp_path), _FakeLogger(tmp_path), target="qcom-multimedia-image")

    assert removed == [True]
    assert not (tmp_path / "build.pid").exists()
    assert not (tmp_path / "build.meta.json").exists()


@pytest.mark.parametrize("group_gone", [False, True])
@pytest.mark.parametrize("interrupts", [1, 2])
def test_qcom_build_interrupt_signals_the_child_and_drains_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupts: int, *, group_gone: bool
) -> None:
    """Every Ctrl-C is forwarded once, and BitBake's shutdown output and exit code still arrive."""
    _no_buildtools(monkeypatch)
    lines = _ScriptedLines("NOTE: before\n", *[KeyboardInterrupt() for _ in range(interrupts)], "NOTE: shutting down\n")
    monkeypatch.setattr(qcom_build_step.subprocess, "Popen", _PopenRecorder(returncode=130, output_lines=lines))
    stopped: list[int] = []

    def fake_stop(proc: _FakePopen) -> None:
        stopped.append(proc.pid)
        if group_gone:
            raise ProcessLookupError

    monkeypatch.setattr(build_stop, "stop_running_proc", fake_stop)

    try:
        rc = qcom_build_step.run(_qcom_cfg(tmp_path), _FakeLogger(tmp_path), target="qcom-multimedia-image")
    except KeyboardInterrupt:
        pytest.fail("the interrupt escaped the stream")

    assert rc == 130
    assert stopped == [_FakePopen.pid] * interrupts
    assert (tmp_path / "kas.log").read_text(encoding="utf-8") == "NOTE: before\nNOTE: shutting down\n"
    assert not (tmp_path / "build.pid").exists()


# ---------------------------------------------------------------------------
# _run_manifest_build dispatch
# ---------------------------------------------------------------------------


def _synced_state() -> MagicMock:
    """A workspace state that skips both sync and setup-env."""
    state = MagicMock()
    state.needs_repo_sync = False
    state.needs_setup_env = False
    return state


def _dispatch_cfg(tmp_path: Path) -> MagicMock:
    cfg = MagicMock()
    cfg.machine = "exmp-q911"
    cfg.image = "qcom-multimedia-image"
    cfg.bsp_root = tmp_path
    return cfg


def _dispatch_ctx(family: str) -> _BuildCtx:
    return _BuildCtx(
        overlay_source=MagicMock(name="overlay_source"),
        extra_overlays=[],
        bsp=MagicMock(name="bsp"),
        family=family,
        effective_show_layers=False,
        dry_run=False,
        keep_going=False,
        skip_sync=False,
    )


def _run_dispatch(family: str, tmp_path: Path) -> MagicMock:
    """Drive ``_run_manifest_build`` for a family with every collaborator stubbed."""
    parent = MagicMock()
    parent.run_build.return_value = 0
    parent.qcom_run.return_value = 0

    cfg = _dispatch_cfg(tmp_path)
    log = MagicMock()

    with (
        patch("bakar.commands._doctor_gate._run_doctor_gate", parent.run_doctor_gate),
        patch("bakar.commands._build_flavors.detect", return_value=_synced_state()),
        patch("bakar.commands.build.step_override.apply", parent.step_override_apply),
        patch("bakar.steps.kas_yaml.regenerate_yaml", parent.regenerate_yaml),
        patch("bakar.commands.build.step_kas.run_build", parent.run_build),
        patch("bakar.commands.build.step_qcom_build.run", parent.qcom_run),
        patch("bakar.commands._build_flavors._tuning_extra_overlays", return_value=[]),
        patch("bakar.commands._doctor_gate._print_layer_hashes", parent.print_layer_hashes),
        patch("bakar.commands.build.console", parent.console),
        patch("bakar.commands._build_flavors.console", parent.console),
    ):
        _run_manifest_build(cfg, log, _dispatch_ctx(family))

    return parent


def test_manifest_qcom_branch_calls_qcom_build_and_skips_kas(tmp_path: Path) -> None:
    """The qcom family runs step_qcom_build and skips override/regen/run_build."""
    parent = _run_dispatch("qcom", tmp_path)

    parent.qcom_run.assert_called_once()
    parent.step_override_apply.assert_not_called()
    parent.regenerate_yaml.assert_not_called()
    parent.run_build.assert_not_called()


def test_manifest_nxp_branch_still_runs_kas(tmp_path: Path) -> None:
    """The nxp family still runs the kas path and never calls step_qcom_build."""
    parent = _run_dispatch("nxp", tmp_path)

    parent.run_build.assert_called_once()
    parent.step_override_apply.assert_called_once()
    parent.regenerate_yaml.assert_called_once()
    parent.qcom_run.assert_not_called()


def test_qcom_build_unexpected_oserror_records_step_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_buildtools(monkeypatch)
    cfg = _qcom_cfg(tmp_path)
    log = _FakeLogger(tmp_path)

    def boom(_cfg: object) -> None:
        raise OSError(5, "EIO")

    monkeypatch.setattr(qcom_build_step, "clear_stale_bitbake_locks", boom)
    with pytest.raises(OSError, match="EIO"):
        qcom_build_step.run(cfg, log, target="qcom-multimedia-image")
    fails = [ev for ev in log.events if ev[0] == "step_fail"]
    assert len(fails) == 1
    assert fails[0][2]["exit_code"] == 1
    assert not lock_gate.lock_marker_path(cfg).exists()


def test_qcom_build_unexpected_oserror_text_is_escaped_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from rich.text import Text

    _no_buildtools(monkeypatch)
    cfg = _qcom_cfg(tmp_path)
    log = _FakeLogger(tmp_path)

    def boom(_cfg: object) -> None:
        raise OSError("bad [/x]")

    monkeypatch.setattr(qcom_build_step, "clear_stale_bitbake_locks", boom)
    with pytest.raises(OSError, match="bad"):
        qcom_build_step.run(cfg, log, target="qcom-multimedia-image")
    reason = next(ev for ev in log.events if ev[0] == "step_fail")[2]["reason"]
    assert Text.from_markup(reason).plain == "unexpected OSError: bad [/x]"


def test_qcom_build_warns_about_a_live_run_in_its_own_build_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller names ``build-<distro>``; without that the live run is passed over."""
    _no_buildtools(monkeypatch)
    cfg = _qcom_cfg(tmp_path)
    live = cfg.runs_dir / "20260618-120000"
    live.mkdir(parents=True)
    launch_record.write_pid(live, _FakePopen.pid)
    own = cfg.runs_dir / "20260618-130000"
    own.mkdir()
    log = _FakeLogger(own)
    log.render_console = Console(record=True, width=300)
    monkeypatch.setattr(launch_record, "is_build_running", lambda rd: (rd == live, 4242, rd == live))
    monkeypatch.setattr(qcom_build_step.subprocess, "Popen", _PopenRecorder(returncode=0))

    assert qcom_build_step.run(cfg, log, target="qcom-multimedia-image") == 0

    assert "already running" in log.render_console.export_text()
