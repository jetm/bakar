"""Tests for the feed import marker writer."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from bakar.feed_import_guard import IMPORT_MARKER, check_ownership, write_marker

if TYPE_CHECKING:
    from pathlib import Path

NOW = datetime(2026, 12, 9, 10, 11, 12, tzinfo=UTC)


def test_payload_keys_and_sorted_rpms(tmp_path: Path) -> None:
    path = write_marker(tmp_path / "r", label="lbl", rpms={"b.rpm": "bb", "a.rpm": "aa"}, now=NOW)
    text = path.read_text()
    assert text.endswith("\n")
    data = json.loads(text)
    assert list(data) == sorted(data) == ["imported", "kind", "label", "rpms"]
    assert data["kind"] == "import"
    assert data["label"] == "lbl"
    assert data["rpms"] == [{"file": "a.rpm", "sha256": "aa"}, {"file": "b.rpm", "sha256": "bb"}]


def test_timestamp_format(tmp_path: Path) -> None:
    path = write_marker(tmp_path, label="x", rpms={}, now=NOW)
    assert json.loads(path.read_text())["imported"] == "2026-12-09T10:11:12Z"


def test_no_temp_file_after_success(tmp_path: Path) -> None:
    write_marker(tmp_path / "r", label="x", rpms={"a": "1"}, now=NOW)
    assert [p.name for p in (tmp_path / "r").iterdir()] == [IMPORT_MARKER]


def test_failed_replace_keeps_previous_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write_marker(tmp_path, label="old", rpms={}, now=NOW)
    before = path.read_text()

    def boom(src: object, dst: object) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="replace failed"):
        write_marker(tmp_path, label="new", rpms={}, now=NOW)
    assert path.read_text() == before
    assert [p.name for p in tmp_path.iterdir()] == [IMPORT_MARKER]


def test_rewrite_replaces_marker(tmp_path: Path) -> None:
    write_marker(tmp_path, label="old", rpms={"a": "1"}, now=NOW)
    path = write_marker(tmp_path, label="new", rpms={}, now=NOW)
    data = json.loads(path.read_text())
    assert data["label"] == "new"
    assert data["rpms"] == []


def test_check_ownership_passes_after_write(tmp_path: Path) -> None:
    repo = tmp_path / "chan" / "target"
    (repo / "repodata").mkdir(parents=True)
    (repo / "repodata" / "repomd.xml").write_text("<repomd/>")
    write_marker(repo, label="x", rpms={}, now=NOW)
    check_ownership(tmp_path / "chan", "target")


def test_no_source_path_in_text(tmp_path: Path) -> None:
    path = write_marker(tmp_path, label="x", rpms={"a.rpm": "1"}, now=NOW)
    assert "/some/where" not in path.read_text()
