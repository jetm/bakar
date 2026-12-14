"""Tests for the docstring census helper ``tests/_rst_census.py``."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location("_rst_census", Path(__file__).with_name("_rst_census.py"))
assert _SPEC is not None and _SPEC.loader is not None
census = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(census)

_MODULE = '''
import typer

app = typer.Typer()


@app.command()
def marked() -> None:
    """Run it.

    Uses ``double`` backticks and **bold** text.
    """


@app.callback()
def cb() -> None:
    """Plain `single` backticks only."""


def helper() -> None:
    """Not a command: ``ignored``."""
'''

_CLEAN = '''
import typer

app = typer.Typer()


@app.command()
def clean() -> None:
    """Plain `single` backticks only."""
'''


def test_normalise_collapses_markup_and_whitespace() -> None:
    assert census.normalise("a  ``b``\n **c**   d") == "a `b` c d"


def test_check_flags_owned_docstring_markup(tmp_path: Path) -> None:
    bad = tmp_path / "bad.py"
    bad.write_text(_MODULE)
    assert census.docstring_lines(bad) == [
        "    Uses ``double`` backticks and **bold** text.",
    ]
    assert census.main(["check", str(bad)]) == 1


def test_check_passes_on_clean_module(tmp_path: Path) -> None:
    ok = tmp_path / "ok.py"
    ok.write_text(_CLEAN)
    assert census.main(["check", str(ok)]) == 0


def test_snapshot_refuses_existing_directory(tmp_path: Path) -> None:
    assert census.main(["snapshot", str(tmp_path)]) == 2


@pytest.fixture
def fake_screens(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    shots = {"bakar": "Usage: bakar\n  Run ``it`` now.\n", "bakar_x": "Usage: bakar x\n  <name>\n"}
    monkeypatch.setattr(census, "screens", lambda env=None: dict(shots))
    return shots


def test_compare_passes_when_only_markup_differs(tmp_path: Path, fake_screens: dict[str, str]) -> None:
    base = tmp_path / "snap"
    base.mkdir()
    (base / "bakar.txt").write_text("Usage: bakar\n  Run `it`    now.\n")
    (base / "bakar_x.txt").write_text(fake_screens["bakar_x"])
    assert census.main(["compare", str(base)]) == 0


def test_compare_fails_when_a_word_is_lost(tmp_path: Path, fake_screens: dict[str, str]) -> None:
    base = tmp_path / "snap"
    base.mkdir()
    (base / "bakar.txt").write_text(fake_screens["bakar"])
    (base / "bakar_x.txt").write_text("Usage: bakar x\n  <name> extra\n")
    assert census.main(["compare", str(base)]) == 1


def test_compare_fails_when_snapshot_missing(tmp_path: Path, fake_screens: dict[str, str]) -> None:
    base = tmp_path / "snap"
    base.mkdir()
    (base / "bakar.txt").write_text(fake_screens["bakar"])
    assert census.main(["compare", str(base)]) == 1
