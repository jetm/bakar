"""A failed ``repo`` call is reported as an error line, not a traceback."""

from __future__ import annotations

import json
import subprocess
import sys
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from bakar.cli import main
from bakar.steps.repo import RepoSyncError
from tests.test_cli_sync import _state_needing_sync

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def test_failed_repo_sync_reports_error_and_records_step_fail(
    fake_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(fake_workspace)
    monkeypatch.setattr(sys, "argv", ["bakar", "sync", "--manifest", "imx-6.6.52-2.2.2.xml"])
    state = _state_needing_sync("nxp")
    monkeypatch.setattr("bakar.commands.sync.detect", lambda cfg: state)

    def _boom(argv: list[str], **kwargs: Any) -> None:
        raise subprocess.CalledProcessError(1, argv)

    with (
        patch("bakar.commands._doctor_gate.run_all", return_value=[]),
        patch("bakar.steps.repo.subprocess.run", side_effect=_boom),
    ):
        rc = main()

    err = capsys.readouterr().err
    assert rc == 1
    assert "Error: repo " in err
    assert "exited 1" in err
    assert "Traceback" not in err

    events = [
        json.loads(line) for path in fake_workspace.rglob("events.jsonl") for line in path.read_text().splitlines()
    ]
    fails = [e for e in events if e.get("event") == "step_fail" and e.get("step") == "repo_sync"]
    assert fails, events
    assert fails[0]["returncode"] == 1


def test_failed_repo_init_masks_url_password_everywhere(
    fake_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret = "hunter2-sentinel"
    url = f"https://u:{secret}@h/manifest.git"
    monkeypatch.chdir(fake_workspace)
    monkeypatch.setenv("BAKAR_REPO_URL", url)
    monkeypatch.setattr(sys, "argv", ["bakar", "sync", "--manifest", "imx-6.6.52-2.2.2.xml"])
    state = _state_needing_sync("nxp")
    monkeypatch.setattr("bakar.commands.sync.detect", lambda cfg: state)

    ran: list[list[str]] = []

    def _boom(argv: list[str], **kwargs: Any) -> None:
        ran.append(argv)
        raise subprocess.CalledProcessError(1, argv)

    errors: list[RepoSyncError] = []
    real_init = RepoSyncError.__init__

    def _record(self: RepoSyncError, cmd: list[str], returncode: int) -> None:
        real_init(self, cmd, returncode)
        errors.append(self)

    monkeypatch.setattr(RepoSyncError, "__init__", _record)

    with (
        patch("bakar.commands._doctor_gate.run_all", return_value=[]),
        patch("bakar.steps.repo.subprocess.run", side_effect=_boom),
    ):
        rc = main()

    out, err = capsys.readouterr()
    assert rc == 1
    # repo itself still gets the real URL.
    assert ran[0][:2] == ["repo", "init"]
    assert url in ran[0]

    assert secret not in out + err
    assert "https://***@h/manifest.git" in err
    assert secret not in " ".join(errors[0].cmd)
    # The CalledProcessError holds the real argv; a traceback must not print it.
    assert errors[0].__cause__ is None
    assert errors[0].__suppress_context__

    for name in ("events.jsonl", "console.log"):
        paths = list(fake_workspace.rglob(name))
        assert paths, name
        for path in paths:
            assert secret not in path.read_text(), path
