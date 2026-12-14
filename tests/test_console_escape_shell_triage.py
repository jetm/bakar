"""Console sinks in commands/shell, triage and feed survive markup-shaped text."""

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
import typer
from rich.console import Console

from bakar.commands import feed, shell, triage
from bakar.diagnostics import CheckResult, Severity, Status

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

HOSTILE = "[/x] [build]"


def _capture() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(file=buf, width=200, force_terminal=False), buf


def test_run_prints_markup_shaped_qemu_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    con, buf = _capture()
    monkeypatch.setattr(shell, "console", con)
    monkeypatch.setattr(shell, "_dispatch_from_yaml", lambda y: ("generic", None))
    monkeypatch.setattr(shell, "_resolve_workspace", lambda *a, **k: tmp_path)
    cfg = SimpleNamespace(is_meta_avocado=True, runs_dir=tmp_path / "runs")
    monkeypatch.setattr(shell, "resolve", lambda req: cfg)

    def boom(*a: object, **k: object) -> int:
        raise RuntimeError(HOSTILE)

    monkeypatch.setattr(shell.step_run, "run_qemu", boom)
    with pytest.raises(typer.Exit) as excinfo:
        shell.run("m.yml", swtpm=False, workspace=None)
    assert excinfo.value.exit_code == 1
    assert HOSTILE in buf.getvalue()


def test_triage_structured_failure_prints_markup_shaped_log_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    con, buf = _capture()
    monkeypatch.setattr(triage, "console", con)
    log_path = tmp_path / "[x] [build]"
    log = SimpleNamespace(state="read", path=log_path, tail=[], suggestions=[HOSTILE])
    monkeypatch.setattr(triage, "read_failure_log", lambda *a, **k: log)
    triage._print_structured_failures([{"recipe": "r", "task": "t", "logfile": str(log_path)}], tmp_path)
    out = buf.getvalue()
    assert "[x] [build] (tail):" in out
    assert f"- {HOSTILE}" in out


def test_feed_preflight_prints_markup_shaped_result(monkeypatch: pytest.MonkeyPatch) -> None:
    con, buf = _capture()
    monkeypatch.setattr(feed, "console", con)
    result = CheckResult(HOSTILE, Severity.BLOCK, Status.FAIL, HOSTILE, HOSTILE)
    monkeypatch.setattr(feed.feed_preflight, "blocking", lambda results: [result])
    assert feed._report_preflight([result]) is True
    out = buf.getvalue()
    assert HOSTILE in out
    assert "[block]" in out.lower() or "block" in out.lower()
