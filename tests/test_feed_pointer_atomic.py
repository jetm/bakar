"""write_latest_pointer replaces the pointer atomically, keeping the ordinary file mode."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from bakar import feed

if TYPE_CHECKING:
    from pathlib import Path

_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def _pointer(root: Path) -> Path:
    return root / "target" / "m1" / "snapshots-latest.json"


def test_interrupted_write_keeps_previous_pointer_and_leaves_no_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    feed.write_latest_pointer(tmp_path, "old", machines=["m1"], now=_NOW)
    pointer = _pointer(tmp_path)
    before = pointer.read_text()

    def boom(*_a: object, **_k: object) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="replace failed"):
        feed.write_latest_pointer(tmp_path, "new", machines=["m1"], now=_NOW)

    assert pointer.read_text() == before
    assert sorted(p.name for p in pointer.parent.iterdir()) == [pointer.name]


def test_success_content_and_mode_match_plain_write(tmp_path: Path) -> None:
    (written,) = feed.write_latest_pointer(tmp_path / "a", "snap", machines=["m1"], now=_NOW)
    plain = tmp_path / "plain.json"
    plain.write_text(written.read_text())

    assert written.read_text() == '{"id": "snap", "created": "2026-01-02T03:04:05Z"}\n'
    assert written.stat().st_mode == plain.stat().st_mode
