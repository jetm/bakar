"""Unit tests for bakar.hashserv pure helpers and is_running predicate.

Covers the deterministic port derivation, the workspace-pinned binary
lookup (which explicitly must NOT fall through to host PATH), and the
PID-file + cmdline-based liveness probe in ``is_running``. The cmdline
check is what guards against PID recycling - a stale PID file pointing
at a now-unrelated process must not look "running" to the rest of the
pipeline.
"""

from __future__ import annotations

import contextlib
import errno
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

import bakar.mounts as mounts_module
from bakar import bounded_probe, central_service
from bakar.hashserv import _find_binary, _workspace_port, ensure_running, is_running

if TYPE_CHECKING:
    from collections.abc import Generator
    from types import ModuleType

pytestmark = pytest.mark.unit

# Captured before the autouse fixture below replaces it, for the test that needs the real bind test.
_real_bind_conflict = central_service.bind_conflict


@pytest.fixture(autouse=True)
def _no_port_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep daemon-start tests independent of live port state.

    Tests that run the start past the binary lookup use a real derived port or
    the cluster bind host (10.42.0.1), which cannot be bound on the test machine.
    """
    monkeypatch.setattr(central_service, "bind_conflict", lambda *_args, **_kwargs: None)


def _write_stub_realpath_wedged(tmp_path: Path) -> Path:
    """Executable ``realpath`` stub that never exits - mirrors
    ``tests/test_mounts_probe.py``'s helper of the same name."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "realpath"
    stub.write_text("#!/bin/sh\nsleep 60\n")
    stub.chmod(0o755)
    return bin_dir


def test_workspace_port_does_not_hang_on_wedged_resolution(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A wedged ``realpath`` on PATH must not make ``_workspace_port`` hang.

    Regression test: this used to call ``state_key.resolve()``, which shells
    out to ``realpath`` and could hang on a wedged NFS automount even after
    ``bounded_probe._resolve_bounded`` made the classifier itself hang-safe. It now
    uses ``bounded_probe._lexical_normalize``, which touches no filesystem, so a
    wedged ``realpath`` stub cannot affect it.
    """
    bin_dir = _write_stub_realpath_wedged(tmp_path)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    state_key = tmp_path / "sstate"

    start = time.monotonic()
    port = _workspace_port(state_key)
    elapsed = time.monotonic() - start

    assert elapsed < 2.0
    assert 49152 <= port < 65535


def test_workspace_port_is_deterministic(tmp_path: Path) -> None:
    """Same workspace path must always derive the same port."""
    assert _workspace_port(tmp_path) == _workspace_port(tmp_path)


def test_workspace_port_in_ephemeral_range(tmp_path: Path) -> None:
    """Derived port must fall in the IANA ephemeral range (49152-65534)."""
    port = _workspace_port(tmp_path)
    assert 49152 <= port < 65535


def test_workspace_port_differs_across_paths(tmp_path: Path) -> None:
    """Two distinct workspace paths should generally yield different ports.

    Collision probability is ~1-in-16383; two adjacent tmp_path siblings
    are independent SHA-256 inputs so a collision here would be a real
    bug, not just bad luck.
    """
    workspace_a = tmp_path / "wsA"
    workspace_b = tmp_path / "wsB"
    workspace_a.mkdir()
    workspace_b.mkdir()
    assert _workspace_port(workspace_a) != _workspace_port(workspace_b)


def test_find_binary_workspace_hit(tmp_path: Path) -> None:
    """When the workspace binary exists, its path is returned."""
    binary_path = tmp_path / "sources" / "poky" / "bitbake" / "bin" / "bitbake-hashserv"
    binary_path.parent.mkdir(parents=True)
    binary_path.write_text("#!/bin/sh\n")
    binary_path.chmod(0o755)

    result = _find_binary(tmp_path)

    assert result == binary_path


def test_find_binary_returns_none_when_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the workspace binary is absent, return None - never PATH.

    Booby-trap ``shutil.which`` so any host-PATH fallback raises; the
    spec pins the workspace path and a PATH-mismatch daemon would speak
    a different protocol than the workspace bitbake.
    """

    def _explode(*_args: Any, **_kwargs: Any) -> None:
        msg = "shutil.which must not be consulted - hashserv is workspace-pinned"
        raise AssertionError(msg)

    monkeypatch.setattr(shutil, "which", _explode)

    result = _find_binary(tmp_path)

    assert result is None


def _write_pid_file(workspace: Path, pid: int) -> Path:
    """Helper: write ``<workspace>/.bakar/hashserv.pid`` with ``pid``."""
    state_dir = workspace / ".bakar"
    state_dir.mkdir(parents=True, exist_ok=True)
    pid_file = state_dir / "hashserv.pid"
    pid_file.write_text(f"{pid}\n")
    return pid_file


def test_is_running_pid_file_absent(tmp_path: Path) -> None:
    """No PID file under .bakar/ - the daemon cannot be running."""
    assert is_running(tmp_path) is False


def test_is_running_pid_dead(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PID file exists, but the PID itself is gone (ProcessLookupError)."""
    _write_pid_file(tmp_path, 999999)

    def _kill_raises(_pid: int, _sig: int) -> None:
        raise ProcessLookupError

    monkeypatch.setattr(os, "kill", _kill_raises)

    assert is_running(tmp_path) is False


def test_is_running_pid_recycled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PID is alive but its cmdline does not mention bitbake-hashserv.

    Simulates the post-reboot scenario where the recorded PID has been
    handed to an unrelated process (here, a shell). Without the cmdline
    guard, ``is_running`` would mistakenly report True.
    """
    _write_pid_file(tmp_path, 12345)

    monkeypatch.setattr(os, "kill", lambda _pid, _sig: None)

    real_read_bytes = Path.read_bytes

    def _fake_read_bytes(self: Path) -> bytes:
        if str(self).startswith("/proc/"):
            # NUL-separated argv for a shell process - no bitbake-hashserv.
            return b"/bin/bash\x00-l\x00"
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _fake_read_bytes)

    assert is_running(tmp_path) is False


def test_is_running_pid_alive_correct_cmdline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PID alive AND its cmdline contains bitbake-hashserv - True."""
    _write_pid_file(tmp_path, 12345)

    monkeypatch.setattr(os, "kill", lambda _pid, _sig: None)

    real_read_bytes = Path.read_bytes

    def _fake_read_bytes(self: Path) -> bytes:
        if str(self).startswith("/proc/"):
            return (
                b"/usr/bin/python3\x00"
                b"/workspace/sources/poky/bitbake/bin/bitbake-hashserv\x00"
                b"--bind\x00ws://localhost:50000\x00"
            )
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _fake_read_bytes)

    assert is_running(tmp_path) is True


@pytest.mark.parametrize("pid", [1099511627776, 0, -1])
def test_is_running_invalid_pid_is_false(tmp_path: Path, pid: int) -> None:
    """An out-of-range, zero or negative PID file reads as not running, without raising."""
    _write_pid_file(tmp_path, pid)

    assert is_running(tmp_path) is False


@pytest.mark.parametrize("pid", [1099511627776, 0, -1])
def test_invalid_pid_signals_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pid: int) -> None:
    """No signal is sent for a PID that names no single process (0 and -1 reach whole groups)."""
    _write_pid_file(tmp_path, pid)
    sent: list[int] = []
    monkeypatch.setattr(os, "kill", lambda p, _sig: sent.append(p))

    assert is_running(tmp_path) is False
    assert sent == []


def test_ensure_running_oversized_pid_does_not_raise(tmp_path: Path) -> None:
    """An oversized PID file must not abort ensure_running (it used to raise OverflowError)."""
    _write_pid_file(tmp_path, 1099511627776)

    assert ensure_running(tmp_path, binary_root=tmp_path) is None


class _FakeProc:
    """Stand-in for ``subprocess.Popen`` with deterministic poll/stderr behavior.

    Drives ``ensure_running``'s probe loop and abort path without spawning
    a real process. ``poll_returns`` is an iterable of values returned by
    successive ``poll()`` calls; the last value sticks once consumed.
    """

    def __init__(
        self,
        pid: int = 12345,
        poll_returns: list[int | None] | None = None,
        stderr_bytes: bytes = b"",
    ) -> None:
        self.pid = pid
        self._poll_returns = list(poll_returns) if poll_returns is not None else [None]
        self._poll_calls = 0

        class _Reader:
            def __init__(self, data: bytes) -> None:
                self._data = data
                self.read_calls = 0

            def read(self) -> bytes:
                self.read_calls += 1
                return self._data

        self.stderr = _Reader(stderr_bytes)

    def poll(self) -> int | None:
        if self._poll_calls < len(self._poll_returns):
            value = self._poll_returns[self._poll_calls]
        else:
            value = self._poll_returns[-1]
        self._poll_calls += 1
        return value


class _FakeSocket:
    """Stand-in for the socket returned by ``socket.create_connection``."""

    def __init__(self) -> None:
        self.close_calls = 0

    def close(self) -> None:
        self.close_calls += 1


def _create_workspace_binary(workspace: Path) -> Path:
    """Touch a fake bitbake-hashserv under the workspace and return its path."""
    binary = workspace / "sources" / "poky" / "bitbake" / "bin" / "bitbake-hashserv"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    return binary


def test_ensure_running_returns_none_when_binary_missing(tmp_path: Path) -> None:
    """No workspace binary - return None and write no state files."""
    from bakar.hashserv import ensure_running

    assert ensure_running(tmp_path, binary_root=tmp_path) is None
    state_dir = tmp_path / ".bakar"
    if state_dir.exists():
        assert not (state_dir / "hashserv.pid").exists()
        assert not (state_dir / "hashserv.port").exists()


def test_ensure_running_returns_existing_when_alive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Daemon already running - return the recorded URL without spawning."""
    from bakar import hashserv as hashserv_mod

    state_dir = tmp_path / ".bakar"
    state_dir.mkdir(parents=True)
    (state_dir / "hashserv.port").write_text("54321\n")

    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: True)
    # network_state_reason's is_path_on_nfs classification now spawns a real
    # `realpath` child (bug 1's bounded, symlink-following resolution) -
    # stub it so the global subprocess.Popen patch below, meant only to
    # guard the hashserv daemon spawn itself, is not also asked to stand in
    # for that unrelated subprocess call.
    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: False)

    def _popen_explodes(*_args: Any, **_kwargs: Any) -> None:
        msg = "subprocess.Popen must not be called when daemon is already running"
        raise AssertionError(msg)

    monkeypatch.setattr(hashserv_mod.subprocess, "Popen", _popen_explodes)

    assert hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path) == "ws://localhost:54321"


def test_ensure_running_starts_process_and_probe_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fresh spawn, TCP probe succeeds: write PID + port files, return URL."""
    from bakar import hashserv as hashserv_mod

    _create_workspace_binary(tmp_path)
    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: False)
    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: False)

    fake_proc = _FakeProc(pid=12345, poll_returns=[None])
    captured_popen_args: dict[str, Any] = {}

    def _fake_popen(args: list[str], **kwargs: Any) -> _FakeProc:
        captured_popen_args["args"] = args
        captured_popen_args["kwargs"] = kwargs
        return fake_proc

    monkeypatch.setattr(hashserv_mod.subprocess, "Popen", _fake_popen)

    def _fake_create_connection(_addr: tuple[str, int], timeout: float) -> _FakeSocket:
        del timeout
        return _FakeSocket()

    monkeypatch.setattr(central_service.socket, "create_connection", _fake_create_connection)

    expected_port = hashserv_mod._workspace_port(tmp_path)
    url = hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path)

    assert url == f"ws://localhost:{expected_port}"
    pid_file = tmp_path / ".bakar" / "hashserv.pid"
    port_file = tmp_path / ".bakar" / "hashserv.port"
    assert pid_file.read_text().strip() == "12345"
    assert port_file.read_text().strip() == str(expected_port)

    popen_args = captured_popen_args["args"]
    assert isinstance(popen_args, list)
    assert "--bind" in popen_args
    assert f"ws://localhost:{expected_port}" in popen_args
    assert "--database" in popen_args


def test_ensure_running_binds_to_cluster_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """bind_host routes the daemon bind, the probe target, and the URL to the cluster IP."""
    from bakar import hashserv as hashserv_mod

    _create_workspace_binary(tmp_path)
    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: False)
    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: False)

    fake_proc = _FakeProc(pid=222, poll_returns=[None])
    captured: dict[str, Any] = {}

    def _fake_popen(args: list[str], **kwargs: Any) -> _FakeProc:
        captured["args"] = args
        return fake_proc

    monkeypatch.setattr(hashserv_mod.subprocess, "Popen", _fake_popen)

    def _fake_create_connection(addr: tuple[str, int], timeout: float) -> _FakeSocket:
        del timeout
        captured["probe_addr"] = addr
        return _FakeSocket()

    monkeypatch.setattr(central_service.socket, "create_connection", _fake_create_connection)

    expected_port = hashserv_mod._workspace_port(tmp_path)
    url = hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path, bind_host="10.42.0.1")

    assert url == f"ws://10.42.0.1:{expected_port}"
    popen_args = captured["args"]
    assert isinstance(popen_args, list)
    assert f"ws://10.42.0.1:{expected_port}" in popen_args
    # a specific (non-0.0.0.0) bind host is also the probe target
    assert captured["probe_addr"] == ("10.42.0.1", expected_port)


@pytest.mark.parametrize(
    ("bind_host", "exported", "expected"),
    [
        ("localhost", None, None),
        ("localhost", "@all", None),
        ("10.0.0.1", None, "@read,@report"),
        ("10.0.0.1", "@read", "@read"),
    ],
)
def test_ensure_running_limits_anonymous_rights_on_a_reachable_bind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bind_host: str,
    exported: str | None,
    expected: str | None,
) -> None:
    """A reachable daemon gets read and report only; localhost inherits the environment as it is."""
    from bakar import hashserv as hashserv_mod

    _create_workspace_binary(tmp_path)
    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: False)
    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: False)
    if exported is None:
        monkeypatch.delenv("HASHSERVER_ANON_PERMS", raising=False)
    else:
        monkeypatch.setenv("HASHSERVER_ANON_PERMS", exported)

    captured: dict[str, Any] = {}

    def _fake_popen(_args: list[str], **kwargs: Any) -> _FakeProc:
        captured.update(kwargs)
        return _FakeProc(pid=222, poll_returns=[None])

    monkeypatch.setattr(hashserv_mod.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(central_service.socket, "create_connection", lambda *_a, **_k: _FakeSocket())

    assert hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path, bind_host=bind_host) is not None

    if expected is None:
        assert captured["env"] is None
    else:
        assert captured["env"] == {**os.environ, "HASHSERVER_ANON_PERMS": expected}


def test_ensure_running_wildcard_bind_probes_loopback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 0.0.0.0 bind is probed on loopback, so the daemon is reported listening."""
    from bakar import hashserv as hashserv_mod

    _create_workspace_binary(tmp_path)
    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: False)
    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: False)
    monkeypatch.setattr(hashserv_mod.subprocess, "Popen", lambda *_a, **_k: _FakeProc(pid=7, poll_returns=[None]))

    probed: list[tuple[str, int]] = []

    def _fake_create_connection(addr: tuple[str, int], timeout: float) -> _FakeSocket:
        del timeout
        probed.append(addr)
        return _FakeSocket()

    monkeypatch.setattr(central_service.socket, "create_connection", _fake_create_connection)

    port = hashserv_mod._workspace_port(tmp_path)
    assert hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path, bind_host="0.0.0.0") == f"ws://0.0.0.0:{port}"
    assert probed == [("127.0.0.1", port)]


def test_ensure_running_closes_stderr_handle_when_spawn_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Popen failure must not leak the startup stderr file handle."""
    from bakar import hashserv as hashserv_mod

    _create_workspace_binary(tmp_path)
    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: False)
    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: False)

    seen: dict[str, Any] = {}

    def _failing_popen(*_args: Any, **kwargs: Any) -> None:
        seen["stderr"] = kwargs["stderr"]
        raise OSError

    monkeypatch.setattr(hashserv_mod.subprocess, "Popen", _failing_popen)

    with pytest.raises(OSError):
        hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path)
    handle = seen["stderr"]
    assert hasattr(handle, "closed")
    assert handle.closed
    assert (tmp_path / ".bakar" / "hashserv.stderr").exists()


def test_workspace_port_byte_identical_to_legacy_derivation(tmp_path: Path) -> None:
    """The unsalted shared derivation matches the pre-refactor sha256 formula."""
    from hashlib import sha256

    digest = sha256(str(bounded_probe._lexical_normalize(tmp_path)).encode()).hexdigest()
    assert _workspace_port(tmp_path) == 49152 + int(digest[:8], 16) % 16383


def test_ensure_running_aborts_when_probe_times_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Probe never succeeds - no PID/port files, stderr captured, None returned."""
    import signal as signal_mod

    from bakar import hashserv as hashserv_mod

    _create_workspace_binary(tmp_path)
    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: False)
    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: False)

    fake_proc = _FakeProc(pid=12345, poll_returns=[None], stderr_bytes=b"timeout text")
    monkeypatch.setattr(
        hashserv_mod.subprocess,
        "Popen",
        lambda *_args, **_kwargs: fake_proc,
    )

    def _refuse(*_args: Any, **_kwargs: Any) -> None:
        raise ConnectionRefusedError

    monkeypatch.setattr(central_service.socket, "create_connection", _refuse)
    monkeypatch.setattr(hashserv_mod.time, "sleep", lambda _s: None)

    # Drive monotonic forward fast so the deadline trips after a few probes.
    fake_clock = {"now": 0.0}

    def _fake_monotonic() -> float:
        current = fake_clock["now"]
        fake_clock["now"] += 1.0
        return current

    monkeypatch.setattr(hashserv_mod.time, "monotonic", _fake_monotonic)

    sigterm_targets: list[int] = []

    def _fake_kill(pid: int, sig: int) -> None:
        if sig == signal_mod.SIGTERM:
            sigterm_targets.append(pid)

    monkeypatch.setattr(hashserv_mod.os, "kill", _fake_kill)

    result = hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path)

    assert result is None
    assert not (tmp_path / ".bakar" / "hashserv.pid").exists()
    assert not (tmp_path / ".bakar" / "hashserv.port").exists()
    # stderr goes directly to the file at spawn time (not via PIPE drain).
    stderr_file = tmp_path / ".bakar" / "hashserv.stderr"
    assert stderr_file.exists()
    assert sigterm_targets == [12345]


def _forbid_popen(hashserv_mod: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("Popen must not be called")

    monkeypatch.setattr(hashserv_mod.subprocess, "Popen", _boom)


def test_ensure_running_refuses_when_port_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reported bind conflict returns None, spawns nothing, records the reason."""
    from bakar import hashserv as hashserv_mod

    _create_workspace_binary(tmp_path)
    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: False)
    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: False)
    port = _workspace_port(tmp_path)
    monkeypatch.setattr(
        central_service,
        "bind_conflict",
        lambda _h, p: f"localhost:{p} cannot be bound: address already in use",
    )
    _forbid_popen(hashserv_mod, monkeypatch)

    assert hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path) is None

    assert not (tmp_path / ".bakar" / "hashserv.pid").exists()
    assert not (tmp_path / ".bakar" / "hashserv.port").exists()
    text = (tmp_path / ".bakar" / "hashserv.stderr").read_text()
    assert f"{port} cannot be bound" in text
    assert "bitbake-hashserv was not started" in text


@pytest.mark.parametrize("fail_at", ["write", "close"])
def test_ensure_running_refusal_survives_a_failing_reason_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fail_at: str,
) -> None:
    """A full disk while recording the reason must not raise out of the refusal.

    A buffered write usually succeeds and the ENOSPC arrives when the handle is
    closed, so the failure is injected at either point.
    """
    from bakar import hashserv as hashserv_mod

    class _Handle:
        def write(self, _data: bytes) -> None:
            if fail_at == "write":
                raise OSError(errno.ENOSPC, "No space left on device")

    @contextlib.contextmanager
    def _target(*_args: Any, **_kwargs: Any) -> Generator[_Handle]:
        yield _Handle()
        if fail_at == "close":
            raise OSError(errno.ENOSPC, "No space left on device")

    _create_workspace_binary(tmp_path)
    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: False)
    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: False)
    monkeypatch.setattr(central_service, "bind_conflict", lambda _h, p: f"localhost:{p} cannot be bound")
    monkeypatch.setattr(hashserv_mod.daemon_log, "stderr_target", _target)
    _forbid_popen(hashserv_mod, monkeypatch)

    assert hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path) is None


def test_ensure_running_binary_lookup_precedes_bind_test(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no binary synced the start returns None before any bind test runs."""
    from bakar import hashserv as hashserv_mod

    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: False)
    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: False)

    def _boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("bind_conflict must not be called before the binary lookup")

    monkeypatch.setattr(central_service, "bind_conflict", _boom)

    assert hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path) is None


def test_ensure_running_aborts_when_daemon_dies_after_probe_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe answered while the spawned daemon has already exited records no daemon."""
    from bakar import hashserv as hashserv_mod

    _create_workspace_binary(tmp_path)
    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: False)
    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: False)
    # First poll (loop top): alive. Second poll (after the probe answered): exited.
    fake_proc = _FakeProc(pid=12345, poll_returns=[None, 1])
    monkeypatch.setattr(hashserv_mod.subprocess, "Popen", lambda *_a, **_k: fake_proc)
    monkeypatch.setattr(central_service.socket, "create_connection", lambda *_a, **_k: _FakeSocket())

    assert hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path) is None
    assert not (tmp_path / ".bakar" / "hashserv.pid").exists()
    assert not (tmp_path / ".bakar" / "hashserv.port").exists()


def test_ensure_running_refuses_a_real_foreign_listener(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real listener on the derived port is refused, not reported as the daemon."""
    from bakar import hashserv as hashserv_mod

    _create_workspace_binary(tmp_path)
    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: False)
    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: False)
    monkeypatch.setattr(central_service, "bind_conflict", _real_bind_conflict)
    _forbid_popen(hashserv_mod, monkeypatch)

    foreign = socket.socket()
    state_key = None
    for i in range(64):
        key = tmp_path / f"ws{i}"
        try:
            foreign.bind(("127.0.0.1", _workspace_port(key)))
        except OSError:
            continue
        foreign.listen()
        state_key = key
        break
    with foreign:
        if state_key is None:
            pytest.skip("no derived port could be taken for a listener")
        assert hashserv_mod.ensure_running(state_key, binary_root=tmp_path) is None
        port = foreign.getsockname()[1]

    assert not (state_key / ".bakar" / "hashserv.pid").exists()
    assert not (state_key / ".bakar" / "hashserv.port").exists()
    assert str(port) in (state_key / ".bakar" / "hashserv.stderr").read_text()


@pytest.mark.parametrize("bind_host", ["localhost", "10.42.0.1"])
def test_ensure_running_checks_bind_once_with_derived_port(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bind_host: str,
) -> None:
    """A free port calls bind_conflict exactly once with (bind_host, derived port)."""
    from bakar import hashserv as hashserv_mod

    _create_workspace_binary(tmp_path)
    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: False)
    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: False)
    calls: list[tuple[str, int]] = []

    def _record(host: str, port: int) -> None:
        calls.append((host, port))

    monkeypatch.setattr(central_service, "bind_conflict", _record)
    monkeypatch.setattr(
        hashserv_mod.subprocess,
        "Popen",
        lambda *_a, **_k: _FakeProc(pid=1, poll_returns=[0], stderr_bytes=b""),
    )

    hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path, bind_host=bind_host)

    assert calls == [(bind_host, _workspace_port(tmp_path))]


def test_ensure_running_skips_bind_test_when_already_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live recorded daemon returns its URL without any bind test."""
    from bakar import hashserv as hashserv_mod

    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: True)
    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: False)
    monkeypatch.setattr(hashserv_mod, "_read_port", lambda _root: 50000)

    def _boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("bind_conflict must not be called")

    monkeypatch.setattr(central_service, "bind_conflict", _boom)

    assert hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path) == "ws://localhost:50000"


def test_ensure_running_nfs_refusal_precedes_bind_test(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The NFS refusal raises before bind_conflict is consulted."""
    from bakar import hashserv as hashserv_mod
    from bakar.hashserv import NetworkStateDirError

    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: True)

    def _boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("bind_conflict must not be called")

    monkeypatch.setattr(central_service, "bind_conflict", _boom)

    with pytest.raises(NetworkStateDirError):
        hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path)


def test_ensure_running_handles_immediate_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Daemon exits before any probe - capture stderr, return None, no PID file."""
    from bakar import hashserv as hashserv_mod

    _create_workspace_binary(tmp_path)
    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: False)
    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: False)

    fake_proc = _FakeProc(pid=12345, poll_returns=[1], stderr_bytes=b"db locked")
    monkeypatch.setattr(
        hashserv_mod.subprocess,
        "Popen",
        lambda *_args, **_kwargs: fake_proc,
    )

    def _should_not_probe(*_args: Any, **_kwargs: Any) -> None:
        msg = "socket probe must not run when proc.poll() reports immediate exit"
        raise AssertionError(msg)

    monkeypatch.setattr(central_service.socket, "create_connection", _should_not_probe)

    result = hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path)

    assert result is None
    assert not (tmp_path / ".bakar" / "hashserv.pid").exists()
    assert not (tmp_path / ".bakar" / "hashserv.port").exists()
    # stderr now goes directly to the file at spawn time (not via PIPE), so the
    # file exists but is empty in tests (the mock process doesn't write to it).
    stderr_file = tmp_path / ".bakar" / "hashserv.stderr"
    assert stderr_file.exists()


def test_stop_no_pid_file_returns_false(tmp_path: Path) -> None:
    """No PID file under .bakar/ - stop is a no-op and returns False."""
    from bakar.hashserv import stop

    assert stop(tmp_path) is False


def test_stop_signals_alive_pid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live daemon dies on SIGTERM; PID + port files removed, DB stays."""
    import signal as signal_mod

    from bakar import hashserv as hashserv_mod

    state_dir = tmp_path / ".bakar"
    state_dir.mkdir(parents=True)
    pid_file = state_dir / "hashserv.pid"
    pid_file.write_text("12345\n")
    port_file = state_dir / "hashserv.port"
    port_file.write_text("50000\n")
    db_file = state_dir / "hashserv.db"
    db_file.write_bytes(b"sqlite-cache-content")

    signals_sent: list[tuple[int, int]] = []

    def _fake_kill(pid: int, sig: int) -> None:
        signals_sent.append((pid, sig))

    monkeypatch.setattr(hashserv_mod.os, "kill", _fake_kill)

    # Daemon is alive when stop() first checks (the PID-identity gate), then
    # "dies" on the poll after SIGTERM.
    is_running_calls = {"n": 0}

    def _fake_is_running(_root: Path) -> bool:
        is_running_calls["n"] += 1
        return is_running_calls["n"] == 1

    monkeypatch.setattr(hashserv_mod, "is_running", _fake_is_running)
    monkeypatch.setattr(hashserv_mod.time, "sleep", lambda _s: None)

    assert hashserv_mod.stop(tmp_path) is True
    assert (12345, signal_mod.SIGTERM) in signals_sent
    assert not any(sig == signal_mod.SIGKILL for _pid, sig in signals_sent)
    assert not pid_file.exists()
    assert not port_file.exists()
    assert db_file.exists()
    assert db_file.read_bytes() == b"sqlite-cache-content"


def test_stop_preserves_db_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SQLite database survives stop() so cache accumulates across cycles."""
    from bakar import hashserv as hashserv_mod

    state_dir = tmp_path / ".bakar"
    state_dir.mkdir(parents=True)
    (state_dir / "hashserv.pid").write_text("12345\n")
    (state_dir / "hashserv.port").write_text("50000\n")
    db_file = state_dir / "hashserv.db"
    db_payload = b"\x00\x01\x02SQLite cache bytes - must survive stop()"
    db_file.write_bytes(db_payload)

    monkeypatch.setattr(hashserv_mod.os, "kill", lambda _pid, _sig: None)
    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: False)
    monkeypatch.setattr(hashserv_mod.time, "sleep", lambda _s: None)

    result = hashserv_mod.stop(tmp_path)

    assert result is True
    assert db_file.exists()
    assert db_file.read_bytes() == db_payload


def test_stop_force_kills_after_grace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When SIGTERM grace lapses with the daemon still alive, SIGKILL fires."""
    import signal as signal_mod

    from bakar import hashserv as hashserv_mod

    state_dir = tmp_path / ".bakar"
    state_dir.mkdir(parents=True)
    (state_dir / "hashserv.pid").write_text("12345\n")
    (state_dir / "hashserv.port").write_text("50000\n")

    signals_sent: list[int] = []

    def _fake_kill(_pid: int, sig: int) -> None:
        signals_sent.append(sig)

    monkeypatch.setattr(hashserv_mod.os, "kill", _fake_kill)
    # Daemon never dies, so the grace polls all see True and SIGKILL fires.
    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: True)
    monkeypatch.setattr(hashserv_mod, "_pid_alive", lambda _pid: True)
    # Without this the test would block for _TERM_GRACE_SECONDS (5s) of real
    # sleep before the SIGKILL fallback triggers.
    monkeypatch.setattr(hashserv_mod.time, "sleep", lambda _s: None)

    # Drive monotonic forward fast so the grace deadline trips immediately.
    fake_clock = {"now": 0.0}

    def _fake_monotonic() -> float:
        current = fake_clock["now"]
        fake_clock["now"] += 1.0
        return current

    monkeypatch.setattr(hashserv_mod.time, "monotonic", _fake_monotonic)

    result = hashserv_mod.stop(tmp_path)

    assert result is True
    assert signal_mod.SIGTERM in signals_sent
    assert signal_mod.SIGKILL in signals_sent
    # SIGTERM must precede SIGKILL - the graceful-then-force ordering matters.
    assert signals_sent.index(signal_mod.SIGTERM) < signals_sent.index(signal_mod.SIGKILL)


def test_stop_handles_already_dead_pid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recorded PID is already dead - state files still cleaned, returns True."""
    from bakar import hashserv as hashserv_mod

    state_dir = tmp_path / ".bakar"
    state_dir.mkdir(parents=True)
    pid_file = state_dir / "hashserv.pid"
    pid_file.write_text("12345\n")
    port_file = state_dir / "hashserv.port"
    port_file.write_text("50000\n")
    db_file = state_dir / "hashserv.db"
    db_file.write_bytes(b"cache")

    def _kill_raises(_pid: int, _sig: int) -> None:
        raise ProcessLookupError

    monkeypatch.setattr(hashserv_mod.os, "kill", _kill_raises)
    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: False)
    monkeypatch.setattr(hashserv_mod.time, "sleep", lambda _s: None)

    result = hashserv_mod.stop(tmp_path)

    assert result is True
    assert not pid_file.exists()
    assert not port_file.exists()
    assert db_file.exists()


def test_stop_pid_recycled_no_signal_sent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recorded PID is alive but reassigned to an unrelated process (recycled).

    ``stop()`` must gate the SIGTERM on the same cmdline-identity check
    ``is_running`` already performs, not a bare liveness probe - a process
    that answers to the PID but does not name ``bitbake-hashserv`` must
    never be signaled.
    """
    import signal as signal_mod

    from bakar import hashserv as hashserv_mod

    state_dir = tmp_path / ".bakar"
    state_dir.mkdir(parents=True)
    pid_file = state_dir / "hashserv.pid"
    pid_file.write_text("12345\n")
    port_file = state_dir / "hashserv.port"
    port_file.write_text("50000\n")
    db_file = state_dir / "hashserv.db"
    db_file.write_bytes(b"cache")

    signals_sent: list[int] = []

    def _fake_kill(_pid: int, sig: int) -> None:
        if sig == 0:
            return  # is_running's own liveness probe - the PID exists.
        signals_sent.append(sig)

    monkeypatch.setattr(hashserv_mod.os, "kill", _fake_kill)

    real_read_bytes = Path.read_bytes

    def _fake_read_bytes(self: Path) -> bytes:
        if str(self).startswith("/proc/"):
            # PID recycled onto an unrelated process - no bitbake-hashserv.
            return b"/bin/bash\x00-l\x00"
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _fake_read_bytes)

    result = hashserv_mod.stop(tmp_path)

    assert result is True
    assert signals_sent == []
    assert signal_mod.SIGTERM not in signals_sent
    assert signal_mod.SIGKILL not in signals_sent
    assert not pid_file.exists()
    assert not port_file.exists()
    assert db_file.exists()


def test_stop_permission_error_does_not_raise(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PermissionError from os.kill (PID recycled to another user) is caught,
    not propagated - at both the SIGTERM and the SIGKILL escalation."""
    from bakar import hashserv as hashserv_mod

    state_dir = tmp_path / ".bakar"
    state_dir.mkdir(parents=True)
    pid_file = state_dir / "hashserv.pid"
    pid_file.write_text("12345\n")
    port_file = state_dir / "hashserv.port"
    port_file.write_text("50000\n")

    def _fake_kill(_pid: int, _sig: int) -> None:
        raise PermissionError

    monkeypatch.setattr(hashserv_mod.os, "kill", _fake_kill)
    # Daemon appears alive throughout the gate check and both grace loops, so
    # stop() drives all the way to the SIGKILL escalation and back out.
    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: True)
    monkeypatch.setattr(hashserv_mod.time, "sleep", lambda _s: None)

    fake_clock = {"now": 0.0}

    def _fake_monotonic() -> float:
        current = fake_clock["now"]
        fake_clock["now"] += 1.0
        return current

    monkeypatch.setattr(hashserv_mod.time, "monotonic", _fake_monotonic)

    result = hashserv_mod.stop(tmp_path)

    assert result is True
    assert not pid_file.exists()
    assert not port_file.exists()


def test_ensure_running_keys_state_to_state_key_not_binary_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The DB/port/PID live under state_key while the binary is found under
    binary_root - the two can be different directories (sstate vs workspace)."""
    from bakar import hashserv as hashserv_mod

    binary_root = tmp_path / "workspace"
    state_key = tmp_path / "sstate"
    binary_root.mkdir()
    state_key.mkdir()
    _create_workspace_binary(binary_root)

    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: False)
    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: False)

    fake_proc = _FakeProc(pid=4242, poll_returns=[None])
    captured: dict[str, Any] = {}

    def _fake_popen(args: list[str], **kwargs: Any) -> _FakeProc:
        captured["args"] = args
        return fake_proc

    monkeypatch.setattr(hashserv_mod.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(
        central_service.socket,
        "create_connection",
        lambda _addr, timeout: _FakeSocket(),
    )

    expected_port = hashserv_mod._workspace_port(state_key)
    url = hashserv_mod.ensure_running(state_key, binary_root=binary_root)

    assert url == f"ws://localhost:{expected_port}"
    # State files land under state_key, not binary_root.
    assert (state_key / ".bakar" / "hashserv.pid").read_text().strip() == "4242"
    assert (state_key / ".bakar" / "hashserv.port").read_text().strip() == str(expected_port)
    assert not (binary_root / ".bakar" / "hashserv.pid").exists()
    # The spawned binary is the one under binary_root, and the DB is under state_key.
    popen_args = captured["args"]
    assert isinstance(popen_args, list)
    assert str(binary_root / "sources" / "poky" / "bitbake" / "bin" / "bitbake-hashserv") in popen_args
    assert str(state_key / ".bakar" / "hashserv.db") in popen_args


def test_ensure_running_returns_none_when_binary_root_missing_binary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No binary under binary_root - return None even if state_key exists."""
    from bakar import hashserv as hashserv_mod

    state_key = tmp_path / "sstate"
    state_key.mkdir()
    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: False)

    assert hashserv_mod.ensure_running(state_key, binary_root=tmp_path / "workspace") is None


def test_binary_available_checks_binary_root(tmp_path: Path) -> None:
    """binary_available probes the binary_root, independent of any state key."""
    from bakar.hashserv import binary_available

    binary_root = tmp_path / "workspace"
    binary_root.mkdir()
    assert binary_available(binary_root) is False

    _create_workspace_binary(binary_root)
    assert binary_available(binary_root) is True


def _write_state(state_key: Path, pid: str | None, port: str | None) -> None:
    state = state_key / ".bakar"
    state.mkdir(parents=True, exist_ok=True)
    if pid is not None:
        (state / "hashserv.pid").write_text(pid)
    if port is not None:
        (state / "hashserv.port").write_text(port)


def test_read_state_returns_pid_and_port(tmp_path: Path) -> None:
    from bakar.hashserv import read_state

    _write_state(tmp_path, "123\n", "45678\n")
    assert read_state(tmp_path) == (123, 45678)


@pytest.mark.parametrize(
    ("pid", "port"),
    [(None, "45678"), ("123", None), (None, None), ("abc", "45678"), ("123", "notaport"), ("", "")],
)
def test_read_state_none_when_either_file_bad(tmp_path: Path, pid: str | None, port: str | None) -> None:
    from bakar.hashserv import read_state

    _write_state(tmp_path, pid, port)
    assert read_state(tmp_path) is None


@pytest.mark.parametrize("port", ["0", "-1", "65536", "70000", "99999999999"])
def test_read_state_none_when_port_out_of_range(tmp_path: Path, port: str) -> None:
    from bakar.hashserv import read_state

    _write_state(tmp_path, "123\n", f"{port}\n")
    assert read_state(tmp_path) is None


@pytest.mark.parametrize("port", ["1", "65535"])
def test_read_state_accepts_the_port_range_boundaries(tmp_path: Path, port: str) -> None:
    from bakar.hashserv import read_state

    _write_state(tmp_path, "123\n", f"{port}\n")
    assert read_state(tmp_path) == (123, int(port))


def test_ensure_running_recovers_port_when_recorded_port_out_of_range(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bakar.hashserv as hs

    _write_state(tmp_path, "123\n", "70000\n")
    monkeypatch.setattr(hs, "network_state_reason", lambda *a, **k: None)
    monkeypatch.setattr(hs, "is_running", lambda _key: True)
    url = hs.ensure_running(tmp_path, binary_root=tmp_path, bind_host="127.0.0.1")
    port = hs._workspace_port(tmp_path)
    assert url == f"ws://127.0.0.1:{port}"
    assert (tmp_path / ".bakar" / "hashserv.port").read_text().strip() == str(port)


def test_bound_url_uses_bind_host_else_localhost() -> None:
    from bakar.hashserv import bound_url

    assert bound_url(5000, "10.0.0.2") == "ws://10.0.0.2:5000"
    assert bound_url(5000, None) == "ws://localhost:5000"
    assert bound_url(5000) == "ws://localhost:5000"


# --- adoption of a live daemon that has no PID file ---------------------------------


def _adoption_setup(  # noqa: PLR0913
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    argv_bind: str | None,
    answers: bool = True,
    db_exists: bool = True,
    alive: bool = True,
    pid: int = 4242,
    bind_host_calls: list[tuple[str, int]] | None = None,
) -> ModuleType:
    from bakar import hashserv as hashserv_mod

    state_dir = tmp_path / ".bakar"
    state_dir.mkdir(parents=True)
    if db_exists:
        (state_dir / "hashserv.db").write_text("")
    argv = ("python3", "/ws/bitbake-hashserv")
    if argv_bind is not None:
        argv += ("--bind", argv_bind)
    argv += ("--database", str(state_dir / "hashserv.db"))
    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: False)
    monkeypatch.setattr(hashserv_mod, "_pid_alive", lambda _pid: alive)
    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: False)
    monkeypatch.setattr(
        central_service,
        "find_owned_daemons",
        lambda _tool, _db: [central_service.OwnedDaemon(pid=pid, argv=argv)],
    )

    def _wait(host: str, port: int, _deadline: float) -> bool:
        if bind_host_calls is not None:
            bind_host_calls.append((host, port))
        return answers

    monkeypatch.setattr(central_service, "wait_listening", _wait)
    _forbid_popen(hashserv_mod, monkeypatch)
    return hashserv_mod


def test_ensure_running_adopts_live_daemon_without_pid_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An answering orphan is adopted: no spawn, port file then PID file with its own values."""
    calls: list[tuple[str, int]] = []
    hashserv_mod = _adoption_setup(tmp_path, monkeypatch, argv_bind="ws://localhost:51111", bind_host_calls=calls)
    order: list[str] = []
    real_write = hashserv_mod.atomic_write_text

    def _spy(path: Path, text: str) -> None:
        order.append(path.name)
        real_write(path, text)

    monkeypatch.setattr(hashserv_mod, "atomic_write_text", _spy)

    assert hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path) == "ws://localhost:51111"

    assert calls == [("localhost", 51111)]
    assert order == ["hashserv.port", "hashserv.pid"]
    assert (tmp_path / ".bakar" / "hashserv.port").read_text() == "51111\n"
    assert (tmp_path / ".bakar" / "hashserv.pid").read_text() == "4242\n"


def test_ensure_running_adopted_port_differs_from_derived(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The port comes from the process's argument, not from the derived port."""
    derived = _workspace_port(tmp_path)
    named = derived + 1 if derived < 65535 else derived - 1
    hashserv_mod = _adoption_setup(tmp_path, monkeypatch, argv_bind=f"ws://localhost:{named}")

    assert hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path) == f"ws://localhost:{named}"
    assert (tmp_path / ".bakar" / "hashserv.port").read_text() == f"{named}\n"


def test_ensure_running_adopts_still_starting_daemon_without_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """wait_listening True (daemon still binding) adopts; the absent binary is irrelevant."""
    hashserv_mod = _adoption_setup(tmp_path, monkeypatch, argv_bind="ws://localhost:51112")
    assert not (tmp_path / "bitbake-hashserv").exists()

    assert hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path) == "ws://localhost:51112"


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"argv_bind": "ws://localhost:51113", "answers": False}, "it does not answer on ws://localhost:51113"),
        ({"argv_bind": "ws://localhost:51113", "db_exists": False}, "its database file is gone"),
        ({"argv_bind": None}, "its --bind names no ws:// port"),
        ({"argv_bind": "localhost:51113"}, "its --bind names no ws:// port"),
        ({"argv_bind": "ws://localhost:notaport"}, "its --bind names no ws:// port"),
        ({"argv_bind": "ws://localhost:70000"}, "its --bind names no ws:// port"),
    ],
)
def test_ensure_running_refuses_unadoptable_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kwargs: dict[str, object], reason: str
) -> None:
    """A found daemon that cannot be adopted: None, no state files, log names pid, reason, stop verb."""
    # Heterogeneous dict splatted into a typed call.
    hashserv_mod = _adoption_setup(tmp_path, monkeypatch, **kwargs)  # ty: ignore[invalid-argument-type]

    assert hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path) is None

    assert not (tmp_path / ".bakar" / "hashserv.pid").exists()
    assert not (tmp_path / ".bakar" / "hashserv.port").exists()
    text = (tmp_path / ".bakar" / "hashserv.stderr").read_text()
    assert "bitbake-hashserv pid 4242 already serves" in text
    assert reason in text
    assert "run 'bakar hashserv stop'" in text


def test_ensure_running_cluster_bind_host_with_daemon_elsewhere_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A daemon bound to the loopback name is not adopted for a cluster bind host; nothing is probed."""
    calls: list[tuple[str, int]] = []
    hashserv_mod = _adoption_setup(tmp_path, monkeypatch, argv_bind="ws://localhost:51114", bind_host_calls=calls)

    assert hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path, bind_host="10.42.0.1") is None

    assert calls == []
    assert not (tmp_path / ".bakar" / "hashserv.pid").exists()
    assert not (tmp_path / ".bakar" / "hashserv.port").exists()
    assert "it is bound to ws://localhost:51114, not 10.42.0.1" in (tmp_path / ".bakar" / "hashserv.stderr").read_text()


def test_ensure_running_adopts_when_argv_host_matches_cluster_bind_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A daemon bound to the requested cluster host is adopted and probed there."""
    calls: list[tuple[str, int]] = []
    hashserv_mod = _adoption_setup(tmp_path, monkeypatch, argv_bind="ws://10.42.0.1:51117", bind_host_calls=calls)

    assert hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path, bind_host="10.42.0.1") == "ws://10.42.0.1:51117"
    assert calls == [("10.42.0.1", 51117)]


@pytest.mark.parametrize(
    ("bound", "requested", "serves"),
    [
        ("0.0.0.0", "localhost", True),
        ("0.0.0.0", "10.42.0.1", True),
        ("127.0.0.1", "localhost", True),
        ("localhost", "127.0.0.1", True),
        ("localhost", "10.42.0.1", False),
        ("10.42.0.1", "localhost", False),
        ("localhost", "0.0.0.0", False),
    ],
)
def test_serves_covers_wildcard_and_loopback_binds(bound: str, requested: str, serves: bool) -> None:
    from bakar import hashserv as hashserv_mod

    assert hashserv_mod._serves(bound, requested) is serves


def test_ensure_running_refuses_daemon_that_exits_while_probed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A daemon dead after the probe answered is not adopted and no state file is written."""
    hashserv_mod = _adoption_setup(tmp_path, monkeypatch, argv_bind="ws://localhost:51118", alive=False)

    assert hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path) is None

    assert not (tmp_path / ".bakar" / "hashserv.pid").exists()
    assert not (tmp_path / ".bakar" / "hashserv.port").exists()
    assert "it exited while being probed" in (tmp_path / ".bakar" / "hashserv.stderr").read_text()


def test_ensure_running_refusal_keeps_the_live_daemons_stderr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The refusal is appended to hashserv.stderr, never replacing what the daemon wrote."""
    hashserv_mod = _adoption_setup(tmp_path, monkeypatch, argv_bind="ws://localhost:51119", answers=False)
    stderr = tmp_path / ".bakar" / "hashserv.stderr"
    stderr.write_bytes(b"daemon output\n")

    assert hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path) is None

    assert stderr.read_text().startswith("daemon output\nbakar: bitbake-hashserv pid 4242")


def test_ensure_running_refusal_names_lowest_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With several unadoptable processes the first (lowest pid) is named."""
    hashserv_mod = _adoption_setup(tmp_path, monkeypatch, argv_bind="ws://localhost:51115", answers=False, pid=100)
    db = tmp_path / ".bakar" / "hashserv.db"
    two = [
        central_service.OwnedDaemon(pid=100, argv=("bitbake-hashserv", "--bind", "ws://localhost:51115", str(db))),
        central_service.OwnedDaemon(pid=200, argv=("bitbake-hashserv", "--bind", "ws://localhost:51116", str(db))),
    ]
    monkeypatch.setattr(central_service, "find_owned_daemons", lambda _t, _d: two)

    assert hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path) is None
    assert "pid 100 already serves" in (tmp_path / ".bakar" / "hashserv.stderr").read_text()


def test_ensure_running_nothing_found_keeps_spawn_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No process found and no binary: the unchanged silent None, nothing written."""
    from bakar import hashserv as hashserv_mod

    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: False)
    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: False)
    monkeypatch.setattr(central_service, "find_owned_daemons", lambda _t, _d: [])

    assert hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path) is None
    assert not (tmp_path / ".bakar" / "hashserv.stderr").exists()


def test_ensure_running_skips_scan_when_already_running(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """is_running True returns before the process table is scanned."""
    from bakar import hashserv as hashserv_mod

    (tmp_path / ".bakar").mkdir()
    (tmp_path / ".bakar" / "hashserv.port").write_text("54321\n")
    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: True)
    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: False)

    def _boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("find_owned_daemons must not be called")

    monkeypatch.setattr(central_service, "find_owned_daemons", _boom)

    assert hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path) == "ws://localhost:54321"


def test_ensure_running_network_state_refusal_precedes_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The network-state refusal raises before any process scan."""
    from bakar import hashserv as hashserv_mod

    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: True)

    def _boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("find_owned_daemons must not be called")

    monkeypatch.setattr(central_service, "find_owned_daemons", _boom)

    with pytest.raises(hashserv_mod.NetworkStateDirError):
        hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path)


# --- stop reaches live daemons that have no usable PID file ------------------


@contextlib.contextmanager
def _orphan_daemons(state_dir: Path, ports: list[int]) -> Generator[list[subprocess.Popen[bytes]]]:
    """Start real ``bitbake-hashserv`` stand-ins serving ``state_dir``'s database, with no state files."""
    state_dir.mkdir(parents=True, exist_ok=True)
    db = state_dir / "hashserv.db"
    db.write_bytes(b"sqlite")
    script = state_dir.parent / "bitbake-hashserv"
    script.write_text("import time\ntime.sleep(60)\n")
    procs = [
        subprocess.Popen(
            [sys.executable, str(script), "--database", str(db), "--bind", f"ws://localhost:{port}"],
            start_new_session=True,
        )
        for port in ports
    ]
    try:
        deadline = time.monotonic() + 10
        while len(central_service.find_owned_daemons("bitbake-hashserv", db)) < len(procs):
            assert time.monotonic() < deadline, "stand-in daemons never showed their command line"
            time.sleep(0.05)
        yield procs
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=10)


def test_stop_stops_orphan_without_pid_file(tmp_path: Path) -> None:
    """A live daemon with no PID file is stopped and leaves no state file behind."""
    from bakar import hashserv as hashserv_mod

    state_dir = tmp_path / ".bakar"
    with _orphan_daemons(state_dir, [51201]) as (proc,):
        assert hashserv_mod.stop(tmp_path) is True
        assert proc.wait(timeout=10) == -signal.SIGTERM
    assert not (state_dir / "hashserv.pid").exists()
    assert not (state_dir / "hashserv.port").exists()
    assert (state_dir / "hashserv.db").exists()


def test_stop_stops_orphan_whose_state_dir_was_removed(tmp_path: Path) -> None:
    """A live daemon whose whole state dir is gone is still stopped, not a FileNotFoundError."""
    from bakar import hashserv as hashserv_mod

    state_dir = tmp_path / ".bakar"
    with _orphan_daemons(state_dir, [51206]) as (proc,):
        shutil.rmtree(state_dir)
        assert hashserv_mod.stop(tmp_path) is True
        assert proc.wait(timeout=10) == -signal.SIGTERM
    assert not (state_dir / "hashserv.pid").exists()


def test_stop_stops_every_orphan_on_one_database(tmp_path: Path) -> None:
    """Two live daemons on one database are both stopped."""
    from bakar import hashserv as hashserv_mod

    state_dir = tmp_path / ".bakar"
    with _orphan_daemons(state_dir, [51202, 51203]) as procs:
        assert hashserv_mod.stop(tmp_path) is True
        for proc in procs:
            assert proc.wait(timeout=10) == -signal.SIGTERM
    assert not (state_dir / "hashserv.pid").exists()
    assert not (state_dir / "hashserv.port").exists()


def test_stop_stale_pid_file_with_live_orphan_stops_orphan(tmp_path: Path) -> None:
    """A PID file naming a dead process does not hide a live daemon."""
    from bakar import hashserv as hashserv_mod

    state_dir = tmp_path / ".bakar"
    with _orphan_daemons(state_dir, [51204]) as (proc,):
        (state_dir / "hashserv.pid").write_text("999999999\n")
        (state_dir / "hashserv.port").write_text("51204\n")
        assert hashserv_mod.stop(tmp_path) is True
        assert proc.wait(timeout=10) == -signal.SIGTERM
    assert not (state_dir / "hashserv.pid").exists()
    assert not (state_dir / "hashserv.port").exists()


def test_stop_stops_orphan_when_state_files_cannot_be_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failing PID/port write (full or read-only state dir) never keeps the orphan from being signalled."""
    from bakar import hashserv as hashserv_mod

    state_dir = tmp_path / ".bakar"

    def _enospc(_path: Path, _text: str) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    with _orphan_daemons(state_dir, [51207]) as (proc,):
        monkeypatch.setattr(hashserv_mod, "atomic_write_text", _enospc)
        assert hashserv_mod.stop(tmp_path) is True
        assert proc.wait(timeout=10) == -signal.SIGTERM
    assert not (state_dir / "hashserv.pid").exists()


def test_stop_nothing_alive_and_no_pid_file_returns_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No recorded PID and no matching process keeps the no-op result."""
    from bakar import hashserv as hashserv_mod

    monkeypatch.setattr(central_service, "find_owned_daemons", lambda *_a, **_k: [])

    assert hashserv_mod.stop(tmp_path) is False


def test_stop_nothing_alive_with_stale_pid_removes_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A stale PID/port pair with no live process is removed and reported as stopped."""
    from bakar import hashserv as hashserv_mod

    state_dir = tmp_path / ".bakar"
    state_dir.mkdir()
    (state_dir / "hashserv.pid").write_text("999999999\n")
    (state_dir / "hashserv.port").write_text("51205\n")
    monkeypatch.setattr(central_service, "find_owned_daemons", lambda *_a, **_k: [])

    assert hashserv_mod.stop(tmp_path) is True
    assert not (state_dir / "hashserv.pid").exists()
    assert not (state_dir / "hashserv.port").exists()


def test_stop_recorded_live_daemon_never_scans(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A recorded live daemon is stopped without consulting the process table."""
    from bakar import hashserv as hashserv_mod

    state_dir = tmp_path / ".bakar"
    state_dir.mkdir()
    (state_dir / "hashserv.pid").write_text("12345\n")
    sent: list[tuple[int, int]] = []
    alive = {"n": 0}

    def _boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("find_owned_daemons must not be called")

    def _fake_is_running(_root: Path) -> bool:
        alive["n"] += 1
        return alive["n"] == 1

    monkeypatch.setattr(central_service, "find_owned_daemons", _boom)
    monkeypatch.setattr(hashserv_mod, "is_running", _fake_is_running)
    monkeypatch.setattr(hashserv_mod, "_pid_alive", lambda _pid: False)
    monkeypatch.setattr(hashserv_mod.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(hashserv_mod.time, "sleep", lambda _s: None)

    assert hashserv_mod.stop(tmp_path) is True
    assert sent == [(12345, signal.SIGTERM)]


# --- a recorded daemon bound to another address, and whole state files ---------------


@pytest.mark.parametrize("bind_host", ["10.0.0.1", "localhost"])
def test_ensure_running_reports_a_recorded_daemon_only_on_its_bound_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bind_host: str
) -> None:
    """A recorded daemon bound to localhost is reused there and refused, untouched, elsewhere."""
    from bakar import hashserv as hashserv_mod

    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: False)
    state_dir = tmp_path / ".bakar"
    with _orphan_daemons(state_dir, [51208]) as (proc,):
        _forbid_popen(hashserv_mod, monkeypatch)  # after the stand-in, which needs Popen
        _write_state(tmp_path, f"{proc.pid}\n", "51208\n")
        (state_dir / "hashserv.stderr").write_text("daemon output\n")

        url = hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path, bind_host=bind_host)

        assert proc.poll() is None
    assert (state_dir / "hashserv.pid").read_text() == f"{proc.pid}\n"
    assert (state_dir / "hashserv.port").read_text() == "51208\n"
    log = (state_dir / "hashserv.stderr").read_text()
    if bind_host == "localhost":
        assert url == "ws://localhost:51208"
        assert log == "daemon output\n"
    else:
        assert url is None
        assert log.startswith("daemon output\n")
        assert log.count("\n") == 2
        for part in (f"pid {proc.pid} ", "localhost", "10.0.0.1", "run 'bakar hashserv stop'"):
            assert part in log


def test_ensure_running_reuses_a_daemon_whose_cmdline_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bakar import hashserv as hashserv_mod

    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: False)
    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: True)
    _forbid_popen(hashserv_mod, monkeypatch)
    # Above the kernel's pid_max, so /proc/<pid>/cmdline cannot be read.
    _write_state(tmp_path, "999999999\n", "51209\n")

    url = hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path, bind_host="10.0.0.1")

    assert url == "ws://10.0.0.1:51209"


@pytest.mark.parametrize("answers", [True, False])
def test_ensure_running_probes_a_wildcard_daemon_on_the_requested_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answers: bool
) -> None:
    from bakar import central_service
    from bakar import hashserv as hashserv_mod

    monkeypatch.setattr(mounts_module, "is_path_on_nfs", lambda _p: False)
    monkeypatch.setattr(hashserv_mod, "is_running", lambda _root: True)
    monkeypatch.setattr(hashserv_mod, "_recorded_bind_host", lambda _root: "0.0.0.0")
    probed: list[tuple[str, int]] = []

    def fake_wait(host: str, port: int, _deadline: float) -> bool:
        probed.append((host, port))
        return answers

    monkeypatch.setattr(central_service, "wait_listening", fake_wait)
    _forbid_popen(hashserv_mod, monkeypatch)
    _write_state(tmp_path, "999999999\n", "51212\n")

    url = hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path, bind_host="10.0.0.1")

    assert probed == [("10.0.0.1", 51212)]
    assert url == ("ws://10.0.0.1:51212" if answers else None)
    if not answers:
        assert "does not answer on ws://10.0.0.1:51212" in (tmp_path / ".bakar" / "hashserv.stderr").read_text()


def test_failed_port_file_replace_keeps_the_old_file_and_no_temporary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hashserv_mod = _adoption_setup(tmp_path, monkeypatch, argv_bind="ws://localhost:51111")
    state_dir = tmp_path / ".bakar"
    (state_dir / "hashserv.port").write_text("50000\n")

    def _fail(*_a: Any, **_k: Any) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "replace", _fail)

    with pytest.raises(OSError, match="No space left"):
        hashserv_mod.ensure_running(tmp_path, binary_root=tmp_path)

    assert (state_dir / "hashserv.port").read_text() == "50000\n"
    assert sorted(p.name for p in state_dir.iterdir()) == ["hashserv.db", "hashserv.port"]
