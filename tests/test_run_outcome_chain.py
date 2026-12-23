"""The run-outcome chain: one real ``RunLogger`` run reads the same through status, wait, report, triage and log."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, NamedTuple

import pytest
import typer
from typer.testing import CliRunner

from bakar.commands._app import app
from bakar.observability import RunLogger
from tests.test_failure_reason_parity import _isolated_home, env  # noqa: F401

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

pytestmark = pytest.mark.unit

RUN_ID = "20261019-120000-4242"


def _success(log: RunLogger) -> None:
    log.step_start("kas_build")
    log.step_ok("kas_build")


def _success_without_build_step(log: RunLogger) -> None:
    log.step_start("bitbake")
    log.step_ok("bitbake")


def _failed(log: RunLogger) -> None:
    log.step_start("kas_build")
    log.step_fail("kas_build", reason="exit_code=2", exit_code=2)
    raise typer.Exit(code=2)


def _step_failed(log: RunLogger) -> None:
    log.step_start("kas_build")
    log.step_fail("kas_build", reason="exit_code=7", exit_code=7)
    log.exit_status = 7


class Expect(NamedTuple):
    state: str
    code: int
    wait_exit: int
    report_status: str
    step: str | None
    last_event: str


CASES = [
    pytest.param(_success, Expect("succeeded", 0, 0, "success", None, "run_end"), id="success"),
    pytest.param(
        _success_without_build_step,
        Expect("succeeded", 0, 0, "success", None, "run_end"),
        id="success-without-build-step",
    ),
    pytest.param(_failed, Expect("failed", 2, 1, "failure", "kas_build", "run_error"), id="failed"),
    pytest.param(_step_failed, Expect("failed", 7, 1, "failure", "kas_build", "run_end"), id="step-failed"),
]


def _json(args: list[str]) -> dict[str, Any]:
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


@pytest.mark.parametrize(("writer", "expect"), CASES)
def test_readers_agree_on_the_run_outcome(
    env: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    writer: Callable[[RunLogger], None],
    expect: Expect,
) -> None:
    # A failed status prints an agent hint line when CLAUDECODE is set.
    monkeypatch.delenv("CLAUDECODE", raising=False)
    runs_dir = env / "nxp" / "build" / "runs"
    try:
        with RunLogger(runs_dir, run_id=RUN_ID) as log:
            writer(log)
    except typer.Exit:
        pass

    status = _json(["status", "--json"])
    assert status["state"] == expect.state
    assert status["exit_code"] == expect.code

    assert CliRunner().invoke(app, ["wait"]).exit_code == expect.wait_exit

    assert _json(["report", "--json"])["status"] == expect.report_status

    assert _json(["triage", "--json"])["failing_step"] == expect.step

    events = CliRunner().invoke(app, ["log", "--which", "events", "--no-follow"])
    assert events.exit_code == 0, events.output
    records = [json.loads(line) for line in events.output.splitlines() if line.startswith("{")]
    assert records[-1]["event"] == expect.last_event
    assert records[-1]["exit_code"] == expect.code
