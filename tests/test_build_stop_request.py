"""stop_run records a stop request only where a signal to a live build follows."""

from __future__ import annotations

import errno
import signal
from pathlib import Path

import pytest

from bakar import build_stop, launch_record, lock_gate, proc_tree, run_records
from tests.test_build_stop import _drop_identity, _make_run_dir

pytestmark = pytest.mark.unit


def _host_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, live: bool = True) -> Path:
    run_dir = _make_run_dir(tmp_path)
    launch_record.write_launch_record(run_dir, pgid=4242, mode="host")
    monkeypatch.setattr(launch_record, "is_build_running", lambda _rd: (live, 4242 if live else None, live))
    monkeypatch.setattr(proc_tree, "_pgid_alive", lambda _pgid: False)
    monkeypatch.setattr(build_stop.time, "sleep", lambda _s: None)
    return run_dir


def _watch_killpg(monkeypatch: pytest.MonkeyPatch, run_dir: Path) -> list[tuple[int, int, dict | None]]:
    """Patch os.killpg; record each call with the stop record as seen at that moment."""
    calls: list[tuple[int, int, dict | None]] = []

    def fake_killpg(pgid: int, sig: int) -> None:
        calls.append((pgid, sig, run_records.read_stop_request(run_dir)))

    monkeypatch.setattr(build_stop.os, "killpg", fake_killpg)
    return calls


def test_live_host_run_has_record_at_first_killpg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir = _host_run(tmp_path, monkeypatch)
    calls = _watch_killpg(monkeypatch, run_dir)

    assert build_stop.stop_run(run_dir) is True

    assert calls[0][1] == signal.SIGINT
    record = calls[0][2]
    assert record is not None
    assert record["force"] is False


def test_force_records_force_and_still_escalates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir = _host_run(tmp_path, monkeypatch)
    calls = _watch_killpg(monkeypatch, run_dir)

    assert build_stop.stop_run(run_dir, force=True) is True

    assert calls
    assert calls[0][1] == signal.SIGTERM
    assert calls[0][2] is not None
    assert calls[0][2]["force"] is True


def test_no_live_build_leaves_no_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir = _host_run(tmp_path, monkeypatch, live=False)
    calls = _watch_killpg(monkeypatch, run_dir)

    assert build_stop.stop_run(run_dir) is True

    assert calls == []
    assert run_records.read_stop_request(run_dir) is None
    assert not (run_dir / run_records.STOP_REQUEST_FILENAME).exists()


def test_gone_wrapper_with_lingering_cooker_leaves_no_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The run already recorded how it ended; cleaning up its cooker must not relabel it as stopped."""
    run_dir = _host_run(tmp_path, monkeypatch, live=False)
    # Without identities the cooker is still stopped by its command line.
    _drop_identity(run_dir)
    escalated: list[bool] = []
    monkeypatch.setattr(proc_tree, "_collect_build_pids", lambda _topdir, _extra: type("P", (), {"cooker": [123]})())
    monkeypatch.setattr(proc_tree, "_bitbake_server_alive", lambda _rd: False)
    monkeypatch.setattr(build_stop, "_escalate_host", lambda _pgid, _rd: escalated.append(True))
    monkeypatch.setattr(lock_gate, "_report_stale_cleanup", lambda _rd, _cfg: False)
    monkeypatch.setattr(lock_gate, "_verify_clean", lambda *_a, **_kw: [])

    assert build_stop.stop_run(run_dir, force=True) is True

    assert escalated == [True]
    assert run_records.read_stop_request(run_dir) is None


def test_lock_guard_refusal_leaves_no_record_and_no_signal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir = _host_run(tmp_path, monkeypatch)
    calls = _watch_killpg(monkeypatch, run_dir)
    monkeypatch.setattr(lock_gate, "lock_mutation_guard", lambda _cfg: object())
    monkeypatch.setattr(lock_gate, "_say_stop_refusal", lambda _refusal: None)

    # Value comes from a helper typed `object`; BuildConfig | None is declared.
    assert build_stop.stop_run(run_dir, cfg=object()) is False  # ty: ignore[invalid-argument-type]

    assert calls == []
    assert run_records.read_stop_request(run_dir) is None


def test_failed_write_does_not_change_result_or_skip_signal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir = _host_run(tmp_path, monkeypatch)
    calls = _watch_killpg(monkeypatch, run_dir)
    monkeypatch.setattr(build_stop, "write_stop_request", lambda _rd, *, force=False: False)

    assert build_stop.stop_run(run_dir) is True

    assert [(p, s) for p, s, _ in calls] == [(4242, signal.SIGINT)]
    assert run_records.read_stop_request(run_dir) is None


@pytest.mark.parametrize("live", [True, False])
def test_read_only_run_dir_stop_reports_the_kept_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *, live: bool
) -> None:
    run_dir = _host_run(tmp_path, monkeypatch, live=live)
    calls = _watch_killpg(monkeypatch, run_dir)

    run_dir.chmod(0o500)
    try:
        assert build_stop.stop_run(run_dir) is True
    finally:
        run_dir.chmod(0o700)

    assert bool(calls) is live
    assert (run_dir / "build.pid").exists()
    assert "could not remove the launch record" in capsys.readouterr().err


def test_read_only_file_system_stop_request_returns_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A read-only mount fails the unlink of a temp file that was never made with EROFS, not ENOENT."""

    def read_only(path: Path, *_a: object, **_kw: object) -> None:
        raise OSError(errno.EROFS, "Read-only file system", str(path))

    monkeypatch.setattr(Path, "write_text", read_only)
    monkeypatch.setattr(Path, "unlink", read_only)

    assert run_records.write_stop_request(tmp_path) is False
