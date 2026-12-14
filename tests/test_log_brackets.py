"""Bracketed words survive the run-log handler (markup on) for build_ui and qcom_common."""

from __future__ import annotations

import io
from typing import TYPE_CHECKING

import pytest
from rich.console import Console

from bakar.buildtools import BuildtoolsToolchain
from bakar.eventlog import _EventStub
from bakar.observability import RunLogger
from bakar.steps import qcom_common
from bakar.steps.build_ui import _EVT_PARSE_COMPLETED, _EVT_PARSE_PROGRESS, BuildUIState

if TYPE_CHECKING:
    from pathlib import Path


def _logger(tmp_path: Path) -> tuple[RunLogger, io.StringIO]:
    buf = io.StringIO()
    return RunLogger(tmp_path, render_console=Console(file=buf, width=300, force_terminal=False)), buf


def _parse_note(cached: int, parsed: int) -> str:
    ui = BuildUIState()
    prog = _EventStub()
    prog.current = 1
    prog.total = 10
    ui.process_event(_EVT_PARSE_PROGRESS, prog)
    done = _EventStub()
    done.cached = cached
    done.parsed = parsed
    ui.process_event(_EVT_PARSE_COMPLETED, done)
    note = ui.take_pending_log()
    assert note is not None
    return note


@pytest.mark.unit
@pytest.mark.parametrize(
    ("cached", "parsed", "token"),
    [
        (100, 0, "[all from cache]"),
        (0, 5, "[5 fresh, cache empty]"),
        (90, 10, "[90% cached, 10 fresh]"),
    ],
)
def test_parse_cache_note_survives_log_handler(tmp_path: Path, cached: int, parsed: int, token: str) -> None:
    note = _parse_note(cached, parsed)
    log, buf = _logger(tmp_path)
    with log:
        log.info(note)
    assert token in buf.getvalue()
    assert "parsing recipes complete" in buf.getvalue()


@pytest.mark.unit
def test_buildtools_detail_survives_log_handler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    detail = "set [build] buildtools_dir or [/x] BAKAR_BUILDTOOLS_DIR"
    monkeypatch.setattr(
        qcom_common, "detect_buildtools", lambda release_key=None: BuildtoolsToolchain(present=False, detail=detail)
    )
    log, buf = _logger(tmp_path)
    with log:
        assert qcom_common.qcom_buildtools_prefix(log) == ""
    out = buf.getvalue()
    assert "[build]" in out
    assert "[/x]" in out
