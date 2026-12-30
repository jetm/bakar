"""Tests for the superseded-file counts ``import_directory`` reports, and that gc then reclaims them."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from bakar.feed import channel_root
from bakar.feed import retention as feed_retention
from bakar.feed.importer import ImportRequest, import_directory
from tests._feed_import_render import FakeRender
from tests._feed_import_src import build_source

if TYPE_CHECKING:
    from pathlib import Path

REPO = "target/imx93-ext"
NAMES5 = ("a", "b", "c", "d", "e")
NAMES2 = ("a", "b")


@pytest.fixture(autouse=True)
def render(monkeypatch: pytest.MonkeyPatch) -> FakeRender:
    fake = FakeRender()
    monkeypatch.setattr("bakar.feed.importer.feed.render_repo", fake)
    return fake


def _import(tmp_path: Path, names: tuple[str, ...], tag: str):
    return _import_source(tmp_path, build_source(tmp_path / tag, names).path, tag)


def _import_source(tmp_path: Path, source: Path, tag: str):
    return import_directory(
        ImportRequest(
            source_dir=source,
            release="r1",
            channel="dev",
            repo=REPO,
            feed_root=tmp_path / "feed",
            stage_root=tmp_path / "stage",
            scripts=tmp_path / "scripts",
            label=tag,
        )
    )


def _files(channel_dir: Path) -> set[Path]:
    return {p for p in channel_dir.rglob("*") if p.is_file()}


def test_counts_are_zero_after_first_import(tmp_path: Path) -> None:
    result = _import(tmp_path, NAMES5, "s1")
    assert (result.stale_metadata, result.orphan_pool) == (0, 0)


def test_smaller_reimport_reports_then_gc_removes_exactly_those(tmp_path: Path) -> None:
    _import(tmp_path, NAMES5, "s1")
    chan = channel_root(tmp_path / "feed", release="r1", channel="dev")
    before = _files(chan)

    src2 = build_source(tmp_path / "s2", NAMES2)
    result = _import_source(tmp_path, src2.path, "s2")

    assert result.stale_metadata > 0
    assert result.orphan_pool > 0
    # Import deletes nothing: everything that existed before still exists.
    assert before <= _files(chan)
    assert len(list((chan / "_pkgs").rglob("*.rpm"))) == len(NAMES5)

    # The same call sequence `bakar feed gc --confirm` uses.
    feed_root = tmp_path / "feed"
    plan = feed_retention.plan_retention(chan, feed_root=feed_root, keep=3)
    removed = feed_retention.apply_retention(plan, feed_root=feed_root, confirm=True)

    assert len(removed.removed_metadata) == result.stale_metadata
    assert len(removed.removed_pool) == result.orphan_pool
    assert not any(p.exists() for p in [*removed.removed_metadata, *removed.removed_pool])
    kept_shas = {p.stem for p in (chan / "_pkgs").rglob("*.rpm")}
    assert kept_shas == set(src2.rpms.values())
    assert (chan / REPO / "repodata" / "repomd.xml").is_file()
    assert removed.audit_clean
    assert feed_retention.audit_references(feed_root) == ([], [])
