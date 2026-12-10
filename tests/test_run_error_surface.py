"""The real ``RunLogger`` writer and the readers agree on a run that ended on an exception."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
import typer
from typer.testing import CliRunner

import bakar.commands.status as status_cmd
from bakar.commands._app import app
from bakar.observability import RunLogger
from tests.test_failure_reason_parity import _isolated_home, env  # noqa: F401

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

OLDER = "20261019-110000-4242"
NEWER = "20261019-120000-4242"
ERROR_LINE = "ERROR: Nothing PROVIDES 'does-not-exist'"
REFUSAL = (
    "1 repository blocks this build:\n"
    "  meta-x (/p): carries kas patches that the reuse policy would leave unapplied\n"
    "bakar sync leaves these alone, so fix them by hand: meta-x"
)


@pytest.fixture
def runs(env: Path) -> Path:  # noqa: F811
    """An older step_fail run and a newer run refused before kas, both written by the real logger."""
    runs_dir = env / "nxp" / "build" / "runs"
    with pytest.raises(typer.Exit), RunLogger(runs_dir, run_id=OLDER) as log:
        log.step_start("kas_build")
        log.step_fail("kas_build", reason="exit_code=2", error=ERROR_LINE, exit_code=2)
        raise typer.Exit(code=2)
    with pytest.raises(RuntimeError), RunLogger(runs_dir, run_id=NEWER) as log:
        log.step_start("kas_build")
        raise RuntimeError(REFUSAL)
    return runs_dir


def _console(runs: Path, run_id: str) -> str:
    return (runs / run_id / "console.log").read_text()


def _triage(*args: str) -> dict[str, object]:
    result = CliRunner().invoke(app, ["triage", *args, "--json"])
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def test_console_log_holds_the_error_only_for_the_exception_run(runs: Path) -> None:
    newer = _console(runs, NEWER)
    assert "run_error" in newer
    assert f"RuntimeError: {REFUSAL}" in newer
    assert "run_error" not in _console(runs, OLDER)


def test_status_names_the_exception_and_the_step_fail(runs: Path) -> None:
    newer = status_cmd.compute_status(NEWER)
    assert newer is not None
    assert newer.state == "failed"
    assert newer.failure is not None
    assert newer.failure["step"] == "RuntimeError"
    assert newer.failure["error"] == REFUSAL

    older = status_cmd.compute_status(OLDER)
    assert older is not None
    assert older.failure is not None
    assert older.failure["step"] == "kas_build"
    assert older.failure["error"] == ERROR_LINE


def test_triage_agrees_with_status_per_run(runs: Path) -> None:
    newer = _triage(NEWER)
    status = status_cmd.compute_status(NEWER)
    assert status is not None
    assert status.failure is not None
    assert newer["failing_step"] == "RuntimeError"
    assert newer["fail_reason"] == status.failure["error"]

    older = _triage(OLDER)
    assert older["failing_step"] == "kas_build"
    assert older["fail_reason"] == ERROR_LINE


def test_bare_triage_selects_the_newer_run(runs: Path) -> None:
    doc = _triage()
    assert doc["failing_step"] == "RuntimeError"
    assert doc["fail_reason"] == REFUSAL


def test_log_console_shows_the_run_error_section(runs: Path, env: Path) -> None:  # noqa: F811
    result = CliRunner().invoke(
        app, ["log", "--workspace", str(env), "--run", NEWER, "--which", "console", "--no-follow"]
    )
    assert result.exit_code == 0, result.output
    assert "run_error" in result.stdout
    assert "RuntimeError: 1 repository blocks this build:" in result.stdout
