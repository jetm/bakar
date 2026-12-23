"""Console sinks in commands/getvar, init and insights survive markup-shaped text."""

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
import typer
from rich.console import Console

from bakar.commands import getvar, init, insights

if TYPE_CHECKING:
    from pathlib import Path

HOSTILE = "[/x] [build]"


def _capture() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(file=buf, width=200, force_terminal=False), buf


def test_getvar_peer_lock_reason_with_markup(monkeypatch: pytest.MonkeyPatch) -> None:
    con, buf = _capture()
    monkeypatch.setattr(getvar, "console", con)
    target = SimpleNamespace(cfg=SimpleNamespace(), overlay_source=None, extra_overlays=[])
    machines: list[str | None] = []

    def resolve(*_args: object, machine: str | None = None) -> SimpleNamespace:
        machines.append(machine)
        return target

    monkeypatch.setattr(getvar, "resolve_query_target", resolve)
    monkeypatch.setattr(getvar, "cache_mount_refusal", lambda cfg: None)

    def held(cfg: object) -> None:
        raise getvar.LockHeldByPeerError(HOSTILE)

    monkeypatch.setattr(getvar, "clear_stale_bitbake_locks", held)
    monkeypatch.setattr(getvar, "peer_lock_reason", lambda exc: HOSTILE)
    ctx = cast(
        "Any",
        SimpleNamespace(var="X", flag=None, history=False, kas_yaml=None, manifest=None, workspace=None, machine="m1"),
    )
    with pytest.raises(typer.Exit):
        getvar._getvar_impl(ctx)
    assert machines == ["m1"]
    assert HOSTILE in buf.getvalue()


def test_init_unknown_family_with_markup(monkeypatch: pytest.MonkeyPatch) -> None:
    con, buf = _capture()
    monkeypatch.setattr(init, "console", con)
    with pytest.raises(typer.Exit):
        init._family_settings(HOSTILE, None, None, None, None, None)
    assert HOSTILE in buf.getvalue()


def test_init_exists_error_with_markup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    con, buf = _capture()
    monkeypatch.setattr(init, "console", con)

    def boom(*a: object, **k: object) -> None:
        raise FileExistsError(HOSTILE)

    monkeypatch.setattr(init, "_scaffold_workspace", boom)
    with pytest.raises(typer.Exit):
        init._init_non_interactive("generic", tmp_path, None, None, None, None, None)
    assert HOSTILE in buf.getvalue()


def test_insights_render_sstate_message_with_markup(monkeypatch: pytest.MonkeyPatch) -> None:
    con, buf = _capture()
    monkeypatch.setattr(insights, "console", con)
    insights._render_sstate(SimpleNamespace(message=HOSTILE, recipes=[]))
    assert HOSTILE in buf.getvalue()


def test_insights_render_timing_regime_note_with_markup(monkeypatch: pytest.MonkeyPatch) -> None:
    con, buf = _capture()
    monkeypatch.setattr(insights, "console", con)
    report = SimpleNamespace(regime=SimpleNamespace(note=HOSTILE), top_slowest=[])
    try:
        insights._render_timing(report)
    except AttributeError:
        pass
    assert HOSTILE in buf.getvalue()


def test_insights_render_disk_message_and_warning_with_markup(monkeypatch: pytest.MonkeyPatch) -> None:
    con, buf = _capture()
    monkeypatch.setattr(insights, "console", con)
    report = SimpleNamespace(message=HOSTILE, growth_bytes=None, warning=HOSTILE, full_events=[])
    insights._render_disk(report)
    assert buf.getvalue().count(HOSTILE) == 2
