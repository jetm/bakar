"""``bakar insights`` for a run registered by a detached unit, and ``insights --on``."""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from bakar import detach_records
from bakar.cli import app
from bakar.commands import _remote_query
from bakar.steps import dispatch_ssh
from bakar.steps import remote_dispatch as rd
from bakar.steps.host_copy_script import HOST_OWN

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

runner = CliRunner()

UNIT = "bakar-detach-20261019-120000-abc123"
RUN_ID = "20261019-120001-4242"


@pytest.fixture(autouse=True)
def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Runtime dir for registrations, an empty HOME, and a cwd outside any workspace."""
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)
    return tmp_path


def _registered_run(root: Path, run_id: str = RUN_ID) -> Path:
    run = root / "elsewhere" / "build" / "runs" / run_id
    run.mkdir(parents=True)
    assert detach_records.append_registration(UNIT, run_id, run, 1)
    return run


def test_registered_run_resolves_outside_any_workspace(_env: Path) -> None:
    _registered_run(_env)
    result = runner.invoke(app, ["insights", RUN_ID, "--sstate"])
    assert result.exit_code == 0, result.output
    assert f"insights {RUN_ID}" in result.output
    assert "Not inside a BSP workspace" not in result.output


def test_unregistered_run_exits_1_naming_the_host_and_the_registry(_env: Path) -> None:
    result = runner.invoke(app, ["insights", "20261019-999999-1"])
    assert result.exit_code == 1
    assert "not found on" in result.output
    assert "--detach" in result.output


def test_no_run_id_outside_a_workspace_is_unchanged(_env: Path) -> None:
    _registered_run(_env)
    result = runner.invoke(app, ["insights"])
    assert result.exit_code == 2
    assert "Not inside a BSP workspace" in result.output


def _proc(code: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=code, stdout=out, stderr=err)


@pytest.fixture
def capture(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    monkeypatch.setattr(_remote_query, "_preflight", lambda host, *, transport_exit: HOST_OWN)
    mock = MagicMock(return_value=_proc(0, "insights out\n"))
    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", mock)
    return mock


def test_on_mirrors_stdout_and_exit_status(capture: MagicMock) -> None:
    capture.return_value = _proc(
        1, "remote text\n", "Run r not found on pc2: only registered runs\n(started with --detach) are reachable\n"
    )
    result = runner.invoke(app, ["insights", "r", "--on", "pc2"])
    assert result.exit_code == 1
    assert result.stdout == "remote text\n"
    assert "bakar insights: pc2 has no registered run r" in result.output
    host, script = capture.call_args.args
    assert host == "pc2"
    assert script == "bakar insights -- r\n"


def test_on_other_exit_1_is_not_called_unregistered(capture: MagicMock) -> None:
    capture.return_value = _proc(1, "", "no data for this run\n")
    result = runner.invoke(app, ["insights", "r", "--on", "pc2"])
    assert result.exit_code == 1
    assert "no data for this run" in result.output
    assert "no registered run" not in result.output


def test_on_forwards_every_option(capture: MagicMock) -> None:
    result = runner.invoke(
        app,
        [
            "insights",
            "r",
            "--sstate",
            "--timing",
            "--pressure",
            "--disk",
            "--natives",
            "--top",
            "3",
            "--growth-threshold",
            "5GB",
            "--on",
            "pc2",
        ],
    )
    assert result.exit_code == 0, result.output
    assert capture.call_args.args[1] == (
        "bakar insights --sstate --timing --pressure --disk --natives --top 3 --growth-threshold 5GB -- r\n"
    )


def test_on_never_reads_a_local_run(_env: Path, capture: MagicMock) -> None:
    _registered_run(_env)
    result = runner.invoke(app, ["insights", RUN_ID, "--on", "pc2"])
    assert result.exit_code == 0, result.output
    assert result.stdout == "insights out\n"
    assert capture.call_args.args[1] == f"bakar insights -- {RUN_ID}\n"


def test_on_quotes_the_run_id(capture: MagicMock) -> None:
    runner.invoke(app, ["insights", "$(touch /tmp/pwned)", "--on", "pc2"])
    assert capture.call_args.args[1] == "bakar insights -- '$(touch /tmp/pwned)'\n"


def test_on_without_run_id_exits_2_before_ssh(monkeypatch: pytest.MonkeyPatch) -> None:
    mock = MagicMock()
    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", mock)
    monkeypatch.setattr(rd, "preflight_remote", mock)
    result = runner.invoke(app, ["insights", "--on", "pc2"])
    assert result.exit_code == 2
    assert "run ID" in result.output
    mock.assert_not_called()


def test_on_with_workspace_is_refused_before_ssh(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mock = MagicMock()
    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", mock)
    monkeypatch.setattr(rd, "preflight_remote", mock)
    result = runner.invoke(app, ["insights", "r", "--on", "pc2", "-w", str(tmp_path)])
    assert result.exit_code == 2
    assert "--workspace" in result.output
    mock.assert_not_called()


def test_on_with_manifest_is_refused_before_ssh(monkeypatch: pytest.MonkeyPatch) -> None:
    mock = MagicMock()
    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", mock)
    monkeypatch.setattr(rd, "preflight_remote", mock)
    result = runner.invoke(app, ["insights", "r", "--on", "pc2", "-f", "m.yml"])
    assert result.exit_code == 2
    assert "--manifest" in result.output
    mock.assert_not_called()


def test_on_unreachable_host_exits_2_naming_255(monkeypatch: pytest.MonkeyPatch) -> None:
    mock = MagicMock(return_value=_proc(255, "", "ssh: Could not resolve hostname"))
    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", mock)
    monkeypatch.setattr(rd, "check_versions", lambda version, *, assume_yes: True)
    result = runner.invoke(app, ["insights", "r", "--on", "no-such-host.invalid"])
    assert result.exit_code == 2
    assert "ssh exit status 255" in result.output
