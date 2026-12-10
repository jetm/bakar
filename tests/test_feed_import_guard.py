"""Tests for the feed import ownership guard."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from bakar.feed import MIRROR_MARKER
from bakar.feed_import_args import ImportRefused
from bakar.feed_import_guard import IMPORT_MARKER, check_layout, check_ownership, write_marker

if TYPE_CHECKING:
    from pathlib import Path

TARGET = "target/jetson-agx-thor"


def _repo(channel: Path, rel: str, marker: str | None = None) -> Path:
    repo = channel / rel
    (repo / "repodata").mkdir(parents=True, exist_ok=True)
    (repo / "repodata" / "repomd.xml").write_text("<repomd/>")
    if marker:
        (repo / marker).write_text("{}")
    return repo


def test_missing_channel_passes(tmp_path: Path) -> None:
    check_ownership(tmp_path / "absent", TARGET)
    assert not (tmp_path / "absent").exists()


def test_empty_channel_passes(tmp_path: Path) -> None:
    check_ownership(tmp_path, TARGET)


def test_sync_style_repository_refused(tmp_path: Path) -> None:
    _repo(tmp_path, TARGET)
    with pytest.raises(ImportRefused, match=r"jetson-agx-thor.*bakar feed sync"):
        check_ownership(tmp_path, "target/other")


def test_snapshot_tree_refused(tmp_path: Path) -> None:
    _repo(tmp_path, "snapshots/2026/target/x")
    with pytest.raises(ImportRefused, match="not created by an import"):
        check_ownership(tmp_path, TARGET)


def test_mirror_marked_repository_refused_with_mirror_wording(tmp_path: Path) -> None:
    _repo(tmp_path, "target/other", MIRROR_MARKER)
    with pytest.raises(ImportRefused, match="bakar feed mirror"):
        check_ownership(tmp_path, TARGET)


def test_target_with_metadata_and_no_marker_refused(tmp_path: Path) -> None:
    _repo(tmp_path, TARGET)
    with pytest.raises(ImportRefused, match="choose another channel or remove"):
        check_ownership(tmp_path, TARGET)


def test_target_with_mirror_marker_refused(tmp_path: Path) -> None:
    repo = _repo(tmp_path, TARGET, IMPORT_MARKER)
    (repo / MIRROR_MARKER).write_text("{}")
    with pytest.raises(ImportRefused, match="bakar feed mirror"):
        check_ownership(tmp_path, TARGET)


def test_target_with_only_a_mirror_marker_is_refused(tmp_path: Path) -> None:
    # An interrupted `feed mirror` leaves its marker and no metadata.
    repo = tmp_path / TARGET
    repo.mkdir(parents=True)
    (repo / MIRROR_MARKER).write_text("{}")
    with pytest.raises(ImportRefused, match="bakar feed mirror"):
        check_ownership(tmp_path, TARGET)


def test_import_marked_target_and_siblings_pass(tmp_path: Path) -> None:
    _repo(tmp_path, TARGET, IMPORT_MARKER)
    _repo(tmp_path, "target/other", IMPORT_MARKER)
    before = sorted(p for p in tmp_path.rglob("*"))
    check_ownership(tmp_path, TARGET)
    assert sorted(tmp_path.rglob("*")) == before


def test_repository_under_pkgs_is_ignored(tmp_path: Path) -> None:
    _repo(tmp_path, TARGET, IMPORT_MARKER)
    _repo(tmp_path, "_pkgs/stray")
    check_ownership(tmp_path, TARGET)


def test_snapshot_pointer_without_marker_refused(tmp_path: Path) -> None:
    stray = tmp_path / "target" / "other"
    stray.mkdir(parents=True)
    (stray / "snapshots-latest.json").write_text("{}")
    with pytest.raises(ImportRefused, match="other"):
        check_ownership(tmp_path, TARGET)


def test_target_with_only_pointer_and_no_marker_refused(tmp_path: Path) -> None:
    target = tmp_path / TARGET
    target.mkdir(parents=True)
    (target / "snapshots-latest.json").write_text("{}")
    with pytest.raises(ImportRefused):
        check_ownership(tmp_path, TARGET)


def test_check_layout_pooled_over_self_contained_refused(tmp_path: Path) -> None:
    write_marker(tmp_path, label="x", rpms={}, layout="self-contained")
    with pytest.raises(ImportRefused, match="is self-contained; import it with --layout self-contained"):
        check_layout(tmp_path, "pooled", "r")


@pytest.mark.parametrize(
    ("recorded", "requested"),
    [("self-contained", "self-contained"), ("pooled", "pooled"), ("pooled", "self-contained")],
)
def test_check_layout_other_pairs_pass(tmp_path: Path, recorded: str, requested: str) -> None:
    write_marker(tmp_path, label="x", rpms={}, layout=recorded)
    check_layout(tmp_path, requested, "r")


def test_check_layout_unmarked_passes(tmp_path: Path) -> None:
    check_layout(tmp_path, "pooled", "r")
