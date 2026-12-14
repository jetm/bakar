"""Console sinks in commands/prefetch, sched_triage and setup survive markup-shaped text."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from rich.console import Console

import bakar.commands.prefetch as prefetch_cmd
import bakar.commands.sched_triage as triage_cmd
from bakar.cli import app
from bakar.commands import setup as setup_cmd
from bakar.user_config import UserConfig

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from typer.testing import CliRunner as _CliRunner

pytestmark = pytest.mark.unit

HOSTILE = "[/x] [build]"


def _capture() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(file=buf, width=200, force_terminal=False), buf


def test_prefetch_bbsetup_config_error_prints_markup_shaped_text(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "config-upstream.json").write_text(
        json.dumps({"version": "1.0", "bitbake-config": {}, "data": {}}), encoding="utf-8"
    )
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "init-build-env").write_text("", encoding="utf-8")
    monkeypatch.setattr("bakar.commands._app._load_user_config_safe", UserConfig)

    def boom(*_a: object, **_k: object) -> None:
        raise ValueError(HOSTILE)

    monkeypatch.setattr(prefetch_cmd, "write_bbsetup_yaml", boom)
    result = runner.invoke(app, ["prefetch", "--workspace", str(tmp_path), "-m", "qemux86-64"])
    assert result.exit_code == 2, result.output
    assert HOSTILE in result.output


def test_sched_triage_prints_markup_shaped_fallback_reason(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("bakar.commands._app._load_user_config_safe", UserConfig)
    monkeypatch.delenv("SCCACHE_ERROR_LOG", raising=False)
    monkeypatch.setattr(triage_cmd, "_journal_lines", lambda unit, since: [])
    real = triage_cmd.parse_client_log

    def parse(lines: Iterable[str]) -> object:
        stats = real(lines)
        stats.fallback_reasons[HOSTILE] = 1
        return stats

    monkeypatch.setattr(triage_cmd, "parse_client_log", parse)
    log = tmp_path / "client.log"
    log.write_text("[conftest.o]: Compiling locally (not eligible for distributed compilation)\n")
    result = runner.invoke(app, ["sched-triage", "--client-log", str(log)])
    assert result.exit_code == 0, result.output
    assert f"1x {HOSTILE}" in result.output


def test_setup_advisory_prints_markup_shaped_text(monkeypatch: pytest.MonkeyPatch) -> None:
    con, buf = _capture()
    monkeypatch.setattr(setup_cmd, "console", con)
    plan = cast("Any", SimpleNamespace(actions=[], advisories=[HOSTILE]))
    setup_cmd._print_plan(plan)
    assert HOSTILE in buf.getvalue()
