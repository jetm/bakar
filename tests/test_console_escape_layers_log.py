"""Console sinks in commands/layers, log and presets survive markup-shaped text."""

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
import typer
from rich.console import Console

from bakar.commands import layers, log, presets

if TYPE_CHECKING:
    from pathlib import Path

HOSTILE = "[/x] [build]"
# A path component cannot hold "/", so directory names use a slash-free tag.
HOSTILE_DIR = "[build] [bold]"


def _capture() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(file=buf, width=200, force_terminal=False), buf


def test_failed_capture_prints_markup_shaped_command(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    con, buf = _capture()
    monkeypatch.setattr(layers, "console", con)
    layers._echo_failed_capture(HOSTILE, 3, tmp_path / "missing.txt")
    assert HOSTILE in buf.getvalue()


def test_log_missing_file_prints_markup_shaped_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    con, buf = _capture()
    monkeypatch.setattr(log, "console", con)
    run_dir = tmp_path / HOSTILE_DIR
    run_dir.mkdir()
    with pytest.raises(typer.Exit):
        log._follow_run_dir(run_dir, "console")
    assert HOSTILE_DIR in buf.getvalue()


def test_log_follow_banner_prints_markup_shaped_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    con, buf = _capture()
    monkeypatch.setattr(log, "console", con)
    run_dir = tmp_path / HOSTILE_DIR
    run_dir.mkdir()
    (run_dir / log._LOG_FILES["console"]).write_text("x\n")

    def stop(target: Path, history_lines: int) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(log, "_tail_follow", stop)
    with pytest.raises(typer.Exit):
        log._follow_run_dir(run_dir, "console")
    assert HOSTILE_DIR in buf.getvalue()


def test_presets_list_prints_markup_shaped_name(monkeypatch: pytest.MonkeyPatch) -> None:
    con, buf = _capture()
    monkeypatch.setattr(presets, "console", con)
    entry = SimpleNamespace(name=HOSTILE, family=HOSTILE)
    monkeypatch.setattr(presets, "load_presets", lambda: [entry])
    presets.list_presets()
    assert HOSTILE in buf.getvalue()
