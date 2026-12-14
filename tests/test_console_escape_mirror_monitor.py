"""Console sinks in commands/mirror, monitor and override survive markup-shaped text."""

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import patch

from rich.console import Console

from bakar.cli import app
from bakar.commands import monitor as monitor_cmd
from bakar.output_mode import OutputMode

if TYPE_CHECKING:
    from pathlib import Path

    import pytest
    from typer.testing import CliRunner

HOSTILE = "[/x] [build]"


def _capture() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(file=buf, width=200, force_terminal=False), buf


def test_mirror_clone_failure_prints_markup_shaped_stderr(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    con, buf = _capture()
    monkeypatch.setattr("bakar.commands.mirror.console", con)
    monkeypatch.chdir(tmp_path)

    def fake_run(argv, *args, **kwargs):
        return SimpleNamespace(returncode=1, stdout="", stderr=HOSTILE)

    with patch("bakar.commands.mirror.subprocess.run", fake_run):
        result = runner.invoke(app, ["mirror", "https://example.org/r.git", "--output-dir", str(tmp_path)])
    assert result.exit_code == 1
    assert HOSTILE in buf.getvalue()


def test_monitor_error_prints_markup_shaped_message(monkeypatch: pytest.MonkeyPatch) -> None:
    con, buf = _capture()
    monkeypatch.setattr(monitor_cmd, "console", con)
    monitor_cmd._monitor_error(HOSTILE, OutputMode.RICH)
    assert HOSTILE in buf.getvalue()


def test_override_failure_prints_markup_shaped_error(
    runner: CliRunner, fake_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    con, buf = _capture()
    monkeypatch.setattr("bakar.commands.override.console", con)
    monkeypatch.chdir(fake_workspace)
    monkeypatch.delenv("BAKAR_BITBAKE_OVERRIDE", raising=False)
    with patch("bakar.commands.override.step_override.apply", side_effect=RuntimeError(HOSTILE)):
        result = runner.invoke(app, ["bitbake-override", "--apply"])
    assert result.exit_code == 2
    assert HOSTILE in buf.getvalue()


def test_override_revert_prints_markup_shaped_detail(
    runner: CliRunner, fake_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    con, buf = _capture()
    monkeypatch.setattr("bakar.commands.override.console", con)
    monkeypatch.chdir(fake_workspace)
    with (
        patch("bakar.commands.override.step_override.revert"),
        patch("bakar.commands.override.step_override.status", return_value=SimpleNamespace(detail=HOSTILE)),
    ):
        result = runner.invoke(app, ["bitbake-override", "--revert"])
    assert result.exit_code == 0
    assert HOSTILE in buf.getvalue()
