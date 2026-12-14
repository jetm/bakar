"""Console sinks in commands/_workspace, bitbake and graph survive markup-shaped text."""

from __future__ import annotations

import io
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
import typer
from rich.console import Console

import bakar.commands.bitbake  # noqa: F401 - registers the commands on app
from bakar.cli import app
from bakar.commands import _workspace, graph

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner as _CliRunner

pytestmark = pytest.mark.unit

HOSTILE = "[/x] [build]"


def _capture() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(file=buf, width=200, force_terminal=False), buf


def test_dispatch_bsp_unknown_manifest_prints_markup_shaped_name(monkeypatch: pytest.MonkeyPatch) -> None:
    con, buf = _capture()
    monkeypatch.setattr("bakar.commands.console", con)
    with pytest.raises(typer.Exit) as exc:
        _workspace._dispatch_bsp(f"{HOSTILE}.xml")
    assert exc.value.exit_code == 2
    assert HOSTILE in buf.getvalue()


def test_dispatch_bsp_generic_family_prints_markup_shaped_name(monkeypatch: pytest.MonkeyPatch) -> None:
    con, buf = _capture()
    monkeypatch.setattr("bakar.commands.console", con)
    monkeypatch.setattr(_workspace, "detect_bsp_family", lambda *a, **k: "generic")
    with pytest.raises(typer.Exit) as exc:
        _workspace._dispatch_bsp(f"{HOSTILE}.xml")
    assert exc.value.exit_code == 2
    assert HOSTILE in buf.getvalue()


def test_graph_text_report_prints_markup_shaped_names(monkeypatch: pytest.MonkeyPatch) -> None:
    con, buf = _capture()
    monkeypatch.setattr(graph, "console", con)
    insights = {
        "package_count": 1,
        "longest_chain": [HOSTILE, "b"],
        "cycle": [HOSTILE, "b"],
        "critical": [(HOSTILE, 3)],
        "blast_radius": 1,
    }
    graph._print_text_report("busybox", insights, [(HOSTILE, 2)])
    assert buf.getvalue().count(HOSTILE) == 4


def test_listtasks_failure_prints_markup_shaped_output(runner: _CliRunner, nxp_workspace: Path) -> None:
    def fake_capture(ctx, command, capture):
        capture.stdout_path.parent.mkdir(parents=True, exist_ok=True)
        capture.stdout_path.write_text(HOSTILE)
        return 7

    with patch("bakar.commands.bitbake.run_shell_capture", fake_capture):
        result = runner.invoke(
            app,
            [
                "bitbake",
                "busybox",
                "-c",
                "listtasks",
                "--manifest",
                "imx-6.6.52-2.2.0.xml",
                "--workspace",
                str(nxp_workspace),
            ],
        )
    assert result.exit_code == 7, result.output
    assert HOSTILE in result.stderr
