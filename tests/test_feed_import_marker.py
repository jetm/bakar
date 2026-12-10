"""Tests for the feed import marker writer."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from bakar.feed_import_guard import IMPORT_MARKER, check_ownership, marker_text, read_layout, write_marker

if TYPE_CHECKING:
    from pathlib import Path

NOW = datetime(2026, 12, 9, 10, 11, 12, tzinfo=UTC)


def test_payload_keys_and_sorted_rpms(tmp_path: Path) -> None:
    path = write_marker(tmp_path / "r", label="lbl", rpms={"b.rpm": "bb", "a.rpm": "aa"}, now=NOW)
    text = path.read_text()
    assert text.endswith("\n")
    data = json.loads(text)
    assert list(data) == sorted(data) == ["imported", "kind", "label", "layout", "rpms"]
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


def test_layout_key_written_and_default_pooled(tmp_path: Path) -> None:
    pooled = write_marker(tmp_path / "a", label="x", rpms={}, now=NOW)
    sc = write_marker(tmp_path / "b", label="x", rpms={}, now=NOW, layout="self-contained")
    assert json.loads(pooled.read_text())["layout"] == "pooled"
    assert json.loads(sc.read_text())["layout"] == "self-contained"
    assert marker_text(label="x", rpms={}, now=NOW, layout="self-contained") == sc.read_text()
    assert read_layout(tmp_path / "b") == "self-contained"


@pytest.mark.parametrize(
    "text", ['{"kind": "import"}\n', "not json{", "[]", '{"layout": "weird"}\n', '{"layout": 3}\n']
)
def test_old_or_garbled_marker_reads_pooled(tmp_path: Path, text: str) -> None:
    (tmp_path / IMPORT_MARKER).write_text(text)
    assert read_layout(tmp_path) == "pooled"


def test_missing_marker_and_directory_marker_read_pooled(tmp_path: Path) -> None:
    assert read_layout(tmp_path / "nope") == "pooled"
    (tmp_path / IMPORT_MARKER).mkdir()
    assert read_layout(tmp_path) == "pooled"
