"""Console sinks in commands/_tree_removal, _post_build and _query_on survive markup-shaped text."""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
from rich.console import Console

from bakar.commands import _post_build, _query_on, _tree_removal
from bakar.diagnostics import CheckResult, Severity, Status
from bakar.steps.kas_lock import GateVerdict

if TYPE_CHECKING:
    from bakar.config import BuildConfig

HOSTILE = "[/x] [build]"


def _capture() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(file=buf, width=200, force_terminal=False), buf


def test_gate_refusal_prints_markup_shaped_label(monkeypatch: pytest.MonkeyPatch) -> None:
    con, buf = _capture()
    monkeypatch.setattr("bakar.commands.console", con)
    verdict = GateVerdict(kind="peer-held", label=HOSTILE, refusal=f" {HOSTILE}")
    _tree_removal._print_gate_refusal(verdict, "remove")
    assert HOSTILE in buf.getvalue()


def test_post_build_feed_preflight_prints_markup_shaped_result(monkeypatch: pytest.MonkeyPatch) -> None:
    con, buf = _capture()
    monkeypatch.setattr(_post_build, "console", con)
    result = CheckResult(HOSTILE, Severity.BLOCK, Status.FAIL, HOSTILE, HOSTILE)
    monkeypatch.setattr(_post_build.feed_ops, "default_release_channel", lambda cfg, r, c: ("rel", "chan", False))
    monkeypatch.setattr(_post_build.feed_ops, "preflight_results", lambda *a, **k: [result])
    monkeypatch.setattr(_post_build.feed_preflight, "blocking", lambda results: True)
    cfg = cast("BuildConfig", SimpleNamespace(kas_yaml=Path("x.yml")))
    with pytest.raises(_post_build.typer.Exit):
        _post_build._resolve_feed_request(cfg, feed=True, dry_run=False, release=None, channel=None)
    assert buf.getvalue().count(HOSTILE) == 3


def test_query_on_refusal_prints_markup_shaped_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    con, buf = _capture()
    monkeypatch.setattr(_query_on, "console", con)
    kas = tmp_path / "plain.yml"
    kas.write_text("header: {version: 1}\n")
    rc = _query_on.run_delivered_query("host", kas, [str(kas)], name=HOSTILE)
    assert rc == 2
    assert HOSTILE in buf.getvalue()
