"""``bakar report`` through the run registry outside a workspace, and ``report --on``."""

from __future__ import annotations

import json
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
from tests.conftest import SAMPLE_EVENTS_JSONL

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
    (run / "events.jsonl").write_text(SAMPLE_EVENTS_JSONL)
    assert detach_records.append_registration(UNIT, run_id, run, 1)
    return run


def test_registered_run_resolves_outside_any_workspace(_env: Path) -> None:
    _registered_run(_env)
    result = runner.invoke(app, ["report", RUN_ID, "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["run_id"] == RUN_ID


def test_unregistered_run_outside_a_workspace_exits_1(_env: Path) -> None:
    result = runner.invoke(app, ["report", "20261019-999999-1", "--json"])
    assert result.exit_code == 1
    assert "only registered runs" in result.output


def _proc(code: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=code, stdout=out, stderr=err)


@pytest.fixture
def capture(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    monkeypatch.setattr(_remote_query, "_preflight", lambda host, *, transport_exit: HOST_OWN)
    mock = MagicMock(return_value=_proc(0, '{"run_id": "r"}\n'))
    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", mock)
    return mock


def test_on_mirrors_stdout_and_forwards_options(capture: MagicMock) -> None:
    result = runner.invoke(app, ["report", "r", "--json", "--show-sstate", "--on", "pc2"])
    assert result.exit_code == 0
    assert result.stdout == '{"run_id": "r"}\n'
    host, script = capture.call_args.args
    assert host == "pc2"
    assert script == "bakar report --json --show-sstate -- r\n"


def test_on_unregistered_run_exits_1_naming_the_host(capture: MagicMock) -> None:
    capture.return_value = _proc(
        1,
        "",
        "bakar report: run r is not in the run registry; only registered runs (started with --detach) are reachable\n",
    )
    result = runner.invoke(app, ["report", "r", "--on", "pc2"])
    assert result.exit_code == 1
    assert "bakar report: pc2 has no registered run r" in result.output


def test_on_other_exit_1_is_not_called_unregistered(capture: MagicMock) -> None:
    capture.return_value = _proc(1, "", "no events for this run\n")
    result = runner.invoke(app, ["report", "r", "--on", "pc2"])
    assert result.exit_code == 1
    assert "no events for this run" in result.output
    assert "no registered run" not in result.output


def test_on_without_run_id_exits_2(capture: MagicMock) -> None:
    result = runner.invoke(app, ["report", "--on", "pc2"])
    assert result.exit_code == 2
    assert "run id" in result.output
    capture.assert_not_called()


def test_on_refuses_manifest_and_workspace_before_ssh(capture: MagicMock, tmp_path: Path) -> None:
    for extra in (["-f", "x.yml"], ["-w", str(tmp_path)]):
        result = runner.invoke(app, ["report", "r", "--on", "pc2", *extra])
        assert result.exit_code == 2
    capture.assert_not_called()


def test_on_unreachable_host_exits_2(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", MagicMock(return_value=_proc(255, "", "ssh: no host")))
    monkeypatch.setattr(rd, "check_versions", lambda version, *, assume_yes: True)
    result = runner.invoke(app, ["report", "r", "--on", "no-such-host.invalid"])
    assert result.exit_code == 2
