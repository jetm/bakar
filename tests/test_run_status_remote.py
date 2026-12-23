"""``bakar status --on`` and ``bakar wait --on``: remote query over ``bash -s``."""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from bakar.cli import app
from bakar.commands import _remote_query
from bakar.steps import dispatch_ssh
from bakar.steps import remote_dispatch as rd
from bakar.steps.host_copy_script import HOST_OWN

if TYPE_CHECKING:
    from pathlib import Path

runner = CliRunner()


def _proc(code: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=code, stdout=out, stderr=err)


@pytest.fixture
def capture(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    monkeypatch.setattr(_remote_query, "_preflight", lambda host, *, transport_exit: HOST_OWN)
    mock = MagicMock(return_value=_proc(0, '{"state": "succeeded"}\n'))
    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", mock)
    return mock


def test_status_mirrors_stdout_and_exit(capture: MagicMock) -> None:
    capture.return_value = _proc(2, '{"state": "x"}\n', "remote warning\n")
    result = runner.invoke(app, ["status", "run1", "--json", "--on", "pc2"])
    assert result.exit_code == 2
    assert result.stdout == '{"state": "x"}\n'
    host, script = capture.call_args.args
    assert host == "pc2"
    assert script == "bakar status --json -- run1\n"
    assert capture.call_args.kwargs["timeout"] == 30.0


def test_wait_mirrors_exit_and_bounds_capture(capture: MagicMock) -> None:
    capture.return_value = _proc(124, '{"state": "running"}\n')
    result = runner.invoke(app, ["wait", "u1", "--timeout", "540", "--interval", "5", "--json", "--on", "pc2"])
    assert result.exit_code == 124
    assert result.stdout == '{"state": "running"}\n'
    assert capture.call_args.args[1] == "bakar wait --timeout 540.0 --interval 5.0 --json -- u1\n"
    assert capture.call_args.kwargs["timeout"] == 600.0


def test_unbounded_wait_has_no_capture_timeout(capture: MagicMock) -> None:
    runner.invoke(app, ["wait", "u1", "--on", "pc2"])
    assert capture.call_args.kwargs["timeout"] is None


def test_transport_failure_exit_codes(capture: MagicMock) -> None:
    capture.return_value = _proc(255, "", "unreachable")
    status = runner.invoke(app, ["status", "run1", "--on", "pc2"])
    wait = runner.invoke(app, ["wait", "run1", "--on", "pc2"])
    assert status.exit_code == 2
    assert wait.exit_code == 3
    assert "255" in status.output
    assert "255" in wait.output


def test_handle_arrives_quoted(capture: MagicMock) -> None:
    handle = "$(touch /tmp/pwned)"
    runner.invoke(app, ["status", handle, "--on", "pc2"])
    script = capture.call_args.args[1]
    assert script == "bakar status -- '$(touch /tmp/pwned)'\n"


@pytest.mark.parametrize("cmd", ["status", "wait"])
def test_dash_handle_cannot_become_a_remote_flag(capture: MagicMock, cmd: str) -> None:
    runner.invoke(app, [cmd, "--on", "pc2", "--", "--json"])
    assert capture.call_args.args[1].endswith(" -- --json\n")


def test_hyphen_host_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mock = MagicMock()
    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", mock)
    monkeypatch.setattr(rd, "preflight_remote", mock)
    for cmd in ("status", "wait"):
        result = runner.invoke(app, [cmd, "run1", "--on", "-oProxyCommand=x"])
        assert result.exit_code == 2
    mock.assert_not_called()


@pytest.mark.parametrize("cmd", ["status", "wait"])
def test_whitespace_host_refused_without_a_traceback(monkeypatch: pytest.MonkeyPatch, cmd: str) -> None:
    mock = MagicMock()
    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", mock)
    monkeypatch.setattr(rd, "preflight_remote", mock)
    result = runner.invoke(app, [cmd, "run1", "--on", "a b"])
    assert result.exit_code == 2
    assert not isinstance(result.exception, ValueError)
    assert "must not contain whitespace" in result.output
    mock.assert_not_called()


def test_workspace_with_on_is_refused_before_ssh(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mock = MagicMock()
    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", mock)
    monkeypatch.setattr(rd, "preflight_remote", mock)
    for cmd in ("status", "wait"):
        result = runner.invoke(app, [cmd, "run1", "--on", "pc2", "-w", str(tmp_path)])
        assert result.exit_code == 2
        assert "--workspace" in result.output
        assert "--on" in result.output
    mock.assert_not_called()


def _probe_then(monkeypatch: pytest.MonkeyPatch, probe: subprocess.CompletedProcess[str]) -> MagicMock:
    """Every ssh call is the preflight probe's answer; a status call would show in call_count."""
    mock = MagicMock(return_value=probe)
    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", mock)
    monkeypatch.setattr(rd, "check_versions", lambda version, *, assume_yes: True)
    return mock


def test_unreachable_host_is_a_transport_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    mock = _probe_then(monkeypatch, _proc(255, "", "ssh: Could not resolve hostname"))
    status = runner.invoke(app, ["status", "run1", "--on", "no-such-host.invalid"])
    assert status.exit_code == 2
    assert "ssh exit status 255" in status.output
    wait = runner.invoke(app, ["wait", "run1", "--on", "no-such-host.invalid"])
    assert wait.exit_code == 3
    assert "ssh exit status 255" in wait.output
    # One probe per command and no status or wait call after either failure.
    assert mock.call_count == 2
    assert all("--version" in call.args[1] for call in mock.call_args_list)


@pytest.mark.parametrize("probe", [_proc(127), _proc(1, "", "boom")])
def test_missing_bakar_is_a_refusal_for_both_commands(
    monkeypatch: pytest.MonkeyPatch, probe: subprocess.CompletedProcess[str]
) -> None:
    mock = _probe_then(monkeypatch, probe)
    for cmd in ("status", "wait"):
        result = runner.invoke(app, [cmd, "run1", "--on", "pc2"])
        assert result.exit_code == 2
        assert "update the host's own bakar" in result.output
    assert mock.call_count == 2


def test_version_mismatch_is_a_refusal_for_both_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    mock = _probe_then(monkeypatch, _proc(0, "bakar 9.9.9 (aaaaaaaaaaaa)\n"))
    monkeypatch.setattr(rd, "_local_bakar_version", lambda: "bakar 0.39.0 (bbbbbbbbbbbb)")
    for cmd in ("status", "wait"):
        result = runner.invoke(app, [cmd, "run1", "--on", "pc2"])
        assert result.exit_code == 2
        assert "version mismatch" in result.output
        assert "--yes" not in result.output
    assert mock.call_count == 2


@pytest.mark.parametrize("cmd", ["status", "wait"])
def test_hash_only_mismatch_warns_and_continues(monkeypatch: pytest.MonkeyPatch, cmd: str) -> None:
    probe = _proc(0, "bakar 0.39.0 (aaaaaaaaaaaa)\n")
    query = _proc(0, '{"state": "succeeded"}\n')
    mock = MagicMock(side_effect=[probe, query])
    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", mock)
    monkeypatch.setattr(rd, "_local_bakar_version", lambda: "bakar 0.39.0 (bbbbbbbbbbbb)")
    result = runner.invoke(app, [cmd, "run1", "--json", "--on", "pc2"])
    assert result.exit_code == 0
    assert "same version, different build" in result.output
    assert "--yes" not in result.output
    assert mock.call_count == 2


def _wait_with(capture: MagicMock, proc: subprocess.CompletedProcess[str], *args: str):
    capture.return_value = proc
    return runner.invoke(app, ["wait", "r", "--on", "pc2", *args])


@pytest.mark.parametrize(
    "proc",
    [
        _proc(1, "", "Traceback (most recent call last):\nValueError: boom\n"),
        _proc(1, "Traceback (most recent call last):\n", ""),
        _proc(0, "", ""),
        _proc(1, "[1, 2]\n", ""),
        _proc(1, '{"no_state": 1}\n', ""),
        _proc(1, '{"state": "running"}\n', ""),
    ],
)
def test_wait_unusable_remote_is_unknown_not_failed(capture: MagicMock, proc: subprocess.CompletedProcess[str]) -> None:
    result = _wait_with(capture, proc, "--json")
    assert result.exit_code == 3
    assert "no parseable status record" in result.output
    assert result.stdout == ""


def test_wait_traceback_reason_reaches_stderr(capture: MagicMock) -> None:
    result = _wait_with(capture, _proc(1, "", "Traceback boom\n"))
    assert result.exit_code == 3
    assert "Traceback boom" in result.output


def test_wait_valid_failed_record_still_exits_1(capture: MagicMock) -> None:
    result = _wait_with(capture, _proc(1, '{"state": "failed", "exit_code": 2}\n'), "--json")
    assert result.exit_code == 1
    assert result.stdout == '{"state": "failed", "exit_code": 2}\n'


def test_wait_without_json_asks_remote_for_a_record_but_keeps_stdout_quiet(capture: MagicMock) -> None:
    result = _wait_with(capture, _proc(0, '{"state": "succeeded"}\n'))
    assert result.exit_code == 0
    assert result.stdout == ""
    assert "--json" in capture.call_args.args[1]


def test_wait_unresolved_handle_passes_through(capture: MagicMock) -> None:
    result = _wait_with(capture, _proc(2, "", "No run found for r\n"))
    assert result.exit_code == 2


def test_null_host_is_filled_from_on(capture: MagicMock) -> None:
    capture.return_value = _proc(0, '{"run_id": "r", "host": null, "state": "succeeded"}\n')
    for cmd in ("status", "wait"):
        result = runner.invoke(app, [cmd, "r", "--json", "--on", "pc2"])
        assert result.stdout == '{"run_id": "r", "host": "pc2", "state": "succeeded"}\n'


def test_remote_host_already_set_is_kept(capture: MagicMock) -> None:
    out = '{"host": "other", "state": "running"}\n'
    capture.return_value = _proc(0, out)
    result = runner.invoke(app, ["status", "r", "--json", "--on", "pc2"])
    assert result.stdout == out


@pytest.mark.parametrize("out", ["not json\n", "[1, 2]\n", '{"state": "x"}\n'])
def test_other_stdout_is_mirrored_unchanged(capture: MagicMock, out: str) -> None:
    capture.return_value = _proc(0, out)
    result = runner.invoke(app, ["status", "r", "--json", "--on", "pc2"])
    assert result.stdout == out


def test_host_not_filled_without_json(capture: MagicMock) -> None:
    out = '{"host": null}\n'
    capture.return_value = _proc(0, out)
    assert runner.invoke(app, ["status", "r", "--on", "pc2"]).stdout == out


def test_typed_global_flags_precede_the_subcommand(capture: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.argv", ["bakar", "--mold", "status", "run1", "--on", "pc2"])
    runner.invoke(app, ["status", "run1", "--json", "--on", "pc2"])
    assert capture.call_args.args[1] == "bakar --mold status --json -- run1\n"


def test_no_global_flags_when_none_typed(capture: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.argv", ["bakar", "status", "run1", "--on", "pc2"])
    runner.invoke(app, ["status", "run1", "--json", "--on", "pc2"])
    assert capture.call_args.args[1] == "bakar status --json -- run1\n"


def test_capture_timeout_names_the_bound_and_keeps_transport_exit(capture: MagicMock) -> None:
    timed_out = dispatch_ssh.CaptureTimedOut([], 255, stdout="", stderr="could not reach pc2: no response within 30s")
    timed_out.timeout = 30.0
    capture.return_value = timed_out
    result = runner.invoke(app, ["status", "run1", "--on", "pc2"])
    assert result.exit_code == 2
    assert "did not finish within 30s" in result.output
    assert "could not reach" not in result.output


_FAILED = '{"state": "failed", "run_id": "R", "failure": {"recipe": "x", "task": "do_compile", "step": null}}\n'


def test_wait_failed_remote_hints_after_remote_stderr_once(capture: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    result = _wait_with(capture, _proc(1, _FAILED, "remote note\n"), "--json")
    assert result.exit_code == 1
    assert result.stdout == _FAILED
    hint = "bakar triage R --on pc2 --json"
    assert result.stderr.count(hint) == 1
    assert result.stderr.index("remote note") < result.stderr.index(hint)
    assert capture.call_count == 1


def test_wait_stopped_remote_prints_the_stopped_line(capture: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    rec = '{"state": "failed", "run_id": "R", "failure": {"step": "stopped"}}\n'
    result = _wait_with(capture, _proc(1, rec))
    assert result.exit_code == 1
    assert "stopped on purpose" in result.stderr
    assert "bakar triage" not in result.stderr


def test_wait_failed_remote_prints_no_hint_outside_agent_mode(
    capture: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CLAUDECODE", raising=False)
    result = _wait_with(capture, _proc(1, _FAILED))
    assert result.exit_code == 1
    assert "hint:" not in result.stderr


def test_wait_crash_prints_no_hint(capture: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    result = _wait_with(capture, _proc(1, "", "Traceback boom\n"))
    assert result.exit_code == 3
    assert "hint:" not in result.stderr


def test_status_json_on_failed_remote_hints_after_stdout_once(
    capture: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    capture.return_value = _proc(0, _FAILED, "remote note\n")
    result = runner.invoke(app, ["status", "R", "--json", "--on", "pc3"])
    assert result.exit_code == 0
    assert result.stdout == _FAILED
    hint = "bakar triage R --on pc3 --json"
    assert result.stderr.count(hint) == 1
    assert result.stderr.index("remote note") < result.stderr.index(hint)


def test_status_on_without_json_prints_no_hint(capture: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    capture.return_value = _proc(0, "R failed\n")
    result = runner.invoke(app, ["status", "R", "--on", "pc3"])
    assert result.exit_code == 0
    assert result.stdout == "R failed\n"
    assert "hint:" not in result.stderr


def test_status_json_on_succeeded_remote_prints_no_hint(capture: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    result = runner.invoke(app, ["status", "R", "--json", "--on", "pc3"])
    assert result.exit_code == 0
    assert "hint:" not in result.stderr


def test_on_record_skipped_when_refused_or_not_json(capture: MagicMock) -> None:
    seen: list[dict[str, object]] = []

    def call(options: list[str]) -> int:
        return _remote_query.run_on_host(
            "pc2", "status", options, "r", capture_timeout=1, transport_exit=3, on_record=seen.append
        )

    capture.return_value = _proc(2, '{"state": "failed"}\n')
    assert call(["--json"]) == 2
    capture.return_value = _proc(1, '{"state": "failed"}\n')
    assert call([]) == 1
    assert seen == []
    assert call(["--json"]) == 1
    assert seen == [{"state": "failed"}]


def test_on_record_failure_keeps_the_remote_exit_status(capture: MagicMock, capsys: pytest.CaptureFixture[str]) -> None:
    def boom(_record: dict[str, object]) -> None:
        raise RuntimeError("boom")

    capture.return_value = _proc(0, '{"state": "failed"}\n')
    code = _remote_query.run_on_host(
        "pc2", "status", ["--json"], "r", capture_timeout=1, transport_exit=3, on_record=boom
    )
    assert code == 0
    assert "next-step hint skipped: RuntimeError: boom" in capsys.readouterr().err
