"""Console sinks in commands/shell, triage and feed survive markup-shaped text."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
import typer
from rich.console import Console

from bakar.commands import shell, triage
from bakar.commands.feed import _common as feed_common
from bakar.diagnostics import CheckResult, Severity, Status
from bakar.triage import TriageReport, analyse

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
    monkeypatch.setattr(feed_common, "console", con)
    result = CheckResult(HOSTILE, Severity.BLOCK, Status.FAIL, HOSTILE, HOSTILE)
    monkeypatch.setattr(feed_common.feed_preflight, "blocking", lambda results: [result])
    assert feed_common._report_preflight([result]) is True
    out = buf.getvalue()
    assert HOSTILE in out
    assert "[block]" in out.lower() or "block" in out.lower()


def _narrow_triage_console(monkeypatch: pytest.MonkeyPatch) -> io.StringIO:
    buf = io.StringIO()
    monkeypatch.setattr(triage, "console", Console(file=buf, width=30, force_terminal=False))
    return buf


def test_triage_excerpt_report_prints_markup_shaped_text_unwrapped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    buf = _narrow_triage_console(monkeypatch)
    run_dir = tmp_path / "[x] [build]"
    recipe_log = tmp_path / "a directory name longer than the console" / "[build]"
    suggestion = f"linux-imx do_compile: {HOSTILE} undefined reference to a very long symbol name"
    report = TriageReport(
        run_dir=run_dir,
        failing_step=None,
        fail_reason=None,
        kas_log_tail=[],
        recipe_log=recipe_log,
        recipe_log_tail=["x"],
        suggestions=[suggestion],
        recipe_errors=[],
        excluded_post_build_failure=f"graph_capture failed: {HOSTILE}",
    )
    monkeypatch.setattr(triage, "_resolve_triage_dirs", lambda *a: ([], tmp_path, "", tmp_path))
    monkeypatch.setattr(triage, "_select_run", lambda *a, **k: (run_dir, "generic"))
    monkeypatch.setattr(triage, "analyse", lambda *a, **k: report)

    triage.triage()

    out = buf.getvalue()
    assert f"triage {run_dir.name}" in out
    assert f"graph_capture failed: {HOSTILE}" in out
    assert f"log: {recipe_log}" in out
    assert f"{recipe_log.name} (tail):" in out
    assert f"- {suggestion}" in out


def test_triage_excerpt_structured_failure_keeps_long_path_unwrapped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    buf = _narrow_triage_console(monkeypatch)
    log_path = tmp_path / "a directory name longer than the console" / "log.do_compile"
    suggestion = f"{HOSTILE} a suggestion longer than the console is wide"
    log = SimpleNamespace(state="read", path=log_path, tail=[], suggestions=[suggestion])
    monkeypatch.setattr(triage, "read_failure_log", lambda *a, **k: log)

    triage._print_structured_failures([{"recipe": "r", "task": "t"}], tmp_path)

    out = buf.getvalue()
    assert f"task log: {log_path}" in out
    assert f"- {suggestion}" in out


def test_triage_excerpt_missing_run_prints_markup_shaped_id(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    buf = _narrow_triage_console(monkeypatch)
    label = f"{tmp_path}/{HOSTILE}/build/runs"
    monkeypatch.setattr(triage, "_registered_run_dir", lambda run_id: None)
    monkeypatch.setattr(triage, "_resolve_triage_dirs", lambda *a: ([], tmp_path, label, tmp_path))

    with pytest.raises(typer.Exit):
        triage.triage(HOSTILE)

    assert f"Run {HOSTILE} not found under {label}" in buf.getvalue()


def test_triage_excerpt_excluded_note_names_the_cause(tmp_path: Path) -> None:
    cause = "kas dump failed: repository meta-x has no commit"
    record = {"event": "step_fail", "step": "graph_capture", "reason": "kas-config", "error": cause}
    (tmp_path / "events.jsonl").write_text(json.dumps(record) + "\n")

    report = analyse(tmp_path, tmp_path)

    assert report.excluded_post_build_failure == f"graph_capture failed: {cause}"
