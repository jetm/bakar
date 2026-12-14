"""Console sinks in commands/changelog, drift and for_all survive markup-shaped text."""

from __future__ import annotations

import io
from typing import TYPE_CHECKING

import pytest
import typer
from rich.console import Console

from bakar.commands import changelog, drift, for_all
from bakar.release_workspace import ReleaseRoutingError

if TYPE_CHECKING:
    import subprocess
    from pathlib import Path

HOSTILE = "[/x] [build]"


def _capture() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(file=buf, width=200, force_terminal=False), buf


def test_changelog_lockfile_failure_prints_markup_shaped_text(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    con, buf = _capture()
    monkeypatch.setattr(changelog, "console", con)
    lock = tmp_path / "lock.yml"
    lock.write_text("x\n")
    calls = iter([None])

    def _parse(path: Path) -> dict[str, str]:
        if next(calls, "again") is None:
            return {}
        raise ValueError(HOSTILE)

    monkeypatch.setattr(changelog.pin_state, "parse_kas_lockfile", _parse)
    with pytest.raises(typer.Exit):
        changelog._read_pins_from_file(lock)
    assert HOSTILE in buf.getvalue()


def test_changelog_render_text_prints_markup_shaped_name_and_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    con, buf = _capture()
    monkeypatch.setattr(changelog, "console", con)
    monkeypatch.setattr(changelog, "_git_log_oneline", lambda *a, **k: [HOSTILE])
    monkeypatch.setattr(changelog.pin_state, "commit_distance", lambda *a, **k: 1)
    pins = {HOSTILE: "a" * 40}
    other = {HOSTILE: "b" * 40}
    changelog._render_text([HOSTILE], [HOSTILE], [HOSTILE], other, pins, lambda n: tmp_path)
    assert buf.getvalue().count(HOSTILE) == 4


def test_drift_meta_avocado_failure_prints_markup_shaped_text(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    con, buf = _capture()
    monkeypatch.setattr(drift, "console", con)

    def _boom(*a: object, **k: object) -> dict:
        raise ReleaseRoutingError(HOSTILE)

    monkeypatch.setattr(drift.kas_pins, "read_merged_config", _boom)
    with pytest.raises(typer.Exit):
        drift._meta_avocado_rows(tmp_path / "k.yml", tmp_path, tmp_path, False)
    assert HOSTILE in buf.getvalue()


def test_for_all_prints_markup_shaped_repo_name_and_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    con, buf = _capture()
    monkeypatch.setattr(for_all, "console", con)
    monkeypatch.setattr(for_all, "_resolve_workspace", lambda *a, **k: tmp_path)
    monkeypatch.setattr(for_all, "_normalize_dispatch", lambda k, m: ("nxp", None, k, m))
    monkeypatch.setattr(for_all, "resolve", lambda req: object())
    monkeypatch.setattr(for_all, "discover_source_repos", lambda cfg: [(HOSTILE, tmp_path)])
    monkeypatch.setattr(for_all, "_git_head", lambda p: "deadbeef")

    def _run(*a: object, **k: object) -> subprocess.CompletedProcess:
        raise OSError(HOSTILE)

    monkeypatch.setattr(for_all.subprocess, "run", _run)
    with pytest.raises(typer.Exit):
        for_all.for_all("true", None, None, None)
    assert buf.getvalue().count(HOSTILE) == 3
