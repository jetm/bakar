"""Console sinks in commands/changelog, diff, drift and for_all survive markup-shaped text."""

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
import typer
from rich.console import Console

from bakar.commands import changelog, drift, for_all
from bakar.commands import diff as diff_cmd
from bakar.manifest_diff import LayerDiff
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

    def _parse(path: Path) -> dict[str, str]:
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


# Longer than the console below, so a wrapped value would not be found whole.
LONG_HOSTILE = f"{HOSTILE} {'segment-' * 12}end"


def _narrow() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(file=buf, width=40, force_terminal=False), buf


def test_drift_format_value_is_printed_verbatim(monkeypatch: pytest.MonkeyPatch) -> None:
    con, buf = _narrow()
    monkeypatch.setattr(drift, "console", con)
    with pytest.raises(typer.Exit) as exc:
        drift.drift(None, None, None, False, LONG_HOSTILE, False, None)
    assert exc.value.exit_code == 2
    assert f"'{LONG_HOSTILE}'" in buf.getvalue()


@pytest.mark.parametrize("family", ["nxp", "ti"])
def test_drift_missing_manifest_path_is_printed_verbatim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, family: str
) -> None:
    con, buf = _narrow()
    monkeypatch.setattr(drift, "console", con)
    path = tmp_path / LONG_HOSTILE
    with pytest.raises(typer.Exit) as exc:
        drift._refuse_missing_manifest(family, path)
    assert exc.value.exit_code == 2
    assert str(path) in buf.getvalue()


def test_diff_layer_path_is_printed_verbatim(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    con, buf = _narrow()
    monkeypatch.setattr(diff_cmd, "console", con)
    monkeypatch.setattr(diff_cmd, "_dispatch_bsp", lambda m: ("nxp", None))
    monkeypatch.setattr(diff_cmd, "_resolve_workspace", lambda *a, **k: tmp_path)
    monkeypatch.setattr(diff_cmd, "resolve_global_config", lambda req: SimpleNamespace(bsp_root=tmp_path))
    row = LayerDiff(layer=LONG_HOSTILE, old_sha="a" * 40, new_sha="b" * 40, commit_count=1)
    monkeypatch.setattr(diff_cmd, "diff_manifests", lambda *a, **k: [row])
    with pytest.raises(typer.Exit):
        diff_cmd.diff(tmp_path / "old.xml", tmp_path / "new.xml")
    assert f"{LONG_HOSTILE}  aaaaaaaa  bbbbbbbb  +1  changed" in buf.getvalue()
