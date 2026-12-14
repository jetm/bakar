"""Console sinks in commands/ps, show and stop survive markup-shaped text."""

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from rich.console import Console
from typer.testing import CliRunner

import bakar.commands.show as show_module
from bakar.cli import app
from bakar.commands import ps, stop

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

HOSTILE = "[/x] [build]"


def _capture() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(file=buf, width=300, force_terminal=False), buf


def test_ps_row_prints_markup_shaped_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    con, buf = _capture()
    monkeypatch.setattr(ps, "console", con)
    row = ps._Row(run_id=HOSTILE, mode="host", family=HOSTILE, machine=HOSTILE, elapsed_seconds=5.0)
    monkeypatch.setattr(ps, "_collect_rows", lambda: [row])
    result = CliRunner().invoke(app, ["ps"])
    assert result.exit_code == 0, result.output
    assert buf.getvalue().count(HOSTILE) == 3


def test_stop_confirm_row_prints_markup_shaped_fields(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    con, buf = _capture()
    monkeypatch.setattr(stop, "console", con)
    monkeypatch.setattr(stop, "_is_tty", lambda: False)
    run_dir = tmp_path / "[build] [x]"
    candidate = cast(
        "Any",
        SimpleNamespace(
            run_dir=run_dir,
            root=SimpleNamespace(family=HOSTILE),
            cfg=SimpleNamespace(machine=HOSTILE),
        ),
    )
    assert stop._confirm_host_wide(candidate) is False
    assert "[build] [x]" in buf.getvalue()
    assert buf.getvalue().count(HOSTILE) == 2


def test_show_sources_print_markup_shaped_names(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    con, buf = _capture()
    monkeypatch.setattr(show_module, "console", con)
    (tmp_path / ".bakar.toml").write_text("")
    (tmp_path / "nxp").mkdir()
    monkeypatch.setattr(show_module, "collect_layer_hashes", lambda cfg: [])
    monkeypatch.setattr(show_module, "discover_source_repos", lambda cfg: [(HOSTILE, tmp_path / HOSTILE)])
    monkeypatch.setattr("bakar.commands._overlays._tuning_extra_overlays", lambda cfg: [])
    result = CliRunner().invoke(app, ["show", "--workspace", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert buf.getvalue().count(HOSTILE) == 2
