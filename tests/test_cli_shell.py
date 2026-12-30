"""Tests for the ``bakar shell`` command.

``kas_shell.run_shell`` is patched to capture its arguments and return a chosen
exit code, so no kas process starts. The workspace is a tmp
dir with an ``nxp/`` subdirectory and the user config is a clean default, so
the real ``~/.config/bakar/config.toml`` is never read.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

import bakar.commands.shell  # noqa: F401 - registers the command on app
from bakar.cli import app
from bakar.user_config import UserConfig

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner as _CliRunner

pytestmark = pytest.mark.unit

_MANIFEST = "imx-6.6.52-2.2.0.xml"


@pytest.fixture(autouse=True)
def _clean_user_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bakar.commands._app._load_user_config_safe", UserConfig)


def _fake_run_shell(rc: int, calls: list[dict]):
    """Return a fake ``run_shell`` recording command and extra args."""

    def fake(ctx, args, command=None, *, take_lock_marker=False):
        calls.append(
            {
                "args": args,
                "command": command,
                "take_lock_marker": take_lock_marker,
            }
        )
        return rc

    return fake


def _invoke(runner: _CliRunner, workspace: Path, rc: int, *args: str):
    calls: list[dict] = []
    with patch("bakar.steps.kas_shell.run_shell", _fake_run_shell(rc, calls)):
        result = runner.invoke(
            app,
            ["shell", "--manifest", _MANIFEST, "--workspace", str(workspace), *args],
        )
    return result, calls


def test_exit_code_propagates_and_command_is_passed(runner: _CliRunner, nxp_workspace: Path) -> None:
    """``-c CMD`` reaches run_shell as ``command`` and the step's exit code 3 is the process exit code."""
    result, calls = _invoke(runner, nxp_workspace, 3, "-c", "bitbake-layers show-layers")

    assert result.exit_code == 3, result.output
    assert len(calls) == 1
    assert calls[0]["command"] == "bitbake-layers show-layers"
    assert calls[0]["args"] == []


def test_shell_with_a_command_takes_the_lock_marker(runner: _CliRunner, nxp_workspace: Path) -> None:
    """``-c CMD`` rewrites the build configuration, so it takes the gate and marker."""
    result, calls = _invoke(runner, nxp_workspace, 0, "-c", "true")

    assert result.exit_code == 0, result.output
    assert calls[0]["take_lock_marker"] is True


def test_interactive_shell_does_not_take_the_lock_marker(runner: _CliRunner, nxp_workspace: Path) -> None:
    """An interactive shell is unbounded, so it must not hold a marker."""
    result, calls = _invoke(runner, nxp_workspace, 0)

    assert result.exit_code == 0, result.output
    assert calls[0]["take_lock_marker"] is False


def test_long_command_option(runner: _CliRunner, nxp_workspace: Path) -> None:
    """``--command`` is the long spelling of ``-c``."""
    result, calls = _invoke(runner, nxp_workspace, 0, "--command", "env")

    assert result.exit_code == 0, result.output
    assert calls[0]["command"] == "env"


def test_no_command_means_interactive_shell(runner: _CliRunner, nxp_workspace: Path) -> None:
    """Without ``-c`` the step gets ``command=None`` (interactive shell)."""
    result, calls = _invoke(runner, nxp_workspace, 0)

    assert result.exit_code == 0, result.output
    assert calls[0]["command"] is None
    assert calls[0]["args"] == []


def test_extra_args_are_passed_through(runner: _CliRunner, nxp_workspace: Path) -> None:
    """Args after a positional kas YAML and ``--`` are handed to the step as the passthrough list."""
    kas_yaml = nxp_workspace / "kas.yml"
    kas_yaml.write_text("machine: qemux86-64\n")
    calls: list[dict] = []

    with patch("bakar.steps.kas_shell.run_shell", _fake_run_shell(0, calls)):
        result = runner.invoke(
            app,
            ["shell", str(kas_yaml), "-c", "true", "--workspace", str(nxp_workspace), "--", "--flag", "value"],
        )

    assert result.exit_code == 0, result.output
    assert calls[0]["command"] == "true"
    assert calls[0]["args"] == ["--flag", "value"]


def _run_end_exit_codes(workspace: Path) -> list[int]:
    codes: list[int] = []
    for events in workspace.rglob("events.jsonl"):
        for line in events.read_text().splitlines():
            rec = json.loads(line)
            if rec.get("event") == "run_end":
                codes.append(rec["exit_code"])
    return codes


def test_shell_command_records_its_exit_code_in_run_end(runner: _CliRunner, nxp_workspace: Path) -> None:
    """A failed ``-c`` command must not leave ``run_end exit_code=0`` for status and wait to trust."""
    result, _ = _invoke(runner, nxp_workspace, 3, "-c", "false")

    assert result.exit_code == 3, result.output
    assert _run_end_exit_codes(nxp_workspace) == [3]
