"""Tests for bakar.feed.compose: the overlay composition engine."""

from __future__ import annotations

import json
import subprocess
from typing import TYPE_CHECKING

import pytest

from bakar.feed import selfcontained as feed_selfcontained
from bakar.feed.compose import MARKER, ComposeRequest, compose
from bakar.feed.compose_source import ComposeError
from tests._feed_compose_src import Pkg, snapshot_tree, write_repo

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def _fake_run(repo_dir: Path, pkglist: Path, timeout: float) -> None:
    (repo_dir / "repodata").mkdir()
    (repo_dir / "repodata" / "repomd.xml").write_text("new")


@pytest.fixture(autouse=True)
def _patch_createrepo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(feed_selfcontained, "_run_createrepo", _fake_run)


def _channel(tmp_path: Path, name: str, *packages: Pkg, repo: str = "target/m1") -> Path:
    channel = tmp_path / name
    write_repo(channel, repo, packages)
    return channel


def _req(tmp_path: Path, name: str, *sources: Path) -> ComposeRequest:
    return ComposeRequest(name=name, sources=tuple(sources), overlay_root=tmp_path / "overlays")


def test_priority_by_name_keeps_all_versions_and_records_shadowed(tmp_path: Path) -> None:
    a = _channel(tmp_path, "a", Pkg(name="foo", version="1"), Pkg(name="foo", version="2"), Pkg(name="only-a"))
    b = _channel(tmp_path, "b", Pkg(name="foo", version="9", content=b"x"), Pkg(name="bar"))
    before = (snapshot_tree(a), snapshot_tree(b))
    result = compose(_req(tmp_path, "ov", a, b))
    files = sorted(p.name for p in result.overlay_dir.glob("*.rpm"))
    assert files == ["bar-1.0-r0.noarch.rpm", "foo-1-r0.noarch.rpm", "foo-2-r0.noarch.rpm", "only-a-1.0-r0.noarch.rpm"]
    assert result.packages == 4
    assert dict(result.taken_from) == {"foo": 0, "only-a": 0, "bar": 1}
    assert result.shadowed == (("foo", 0, (1,)),)
    marker = json.loads((result.overlay_dir / MARKER).read_text())
    assert marker["kind"] == "compose"
    assert marker["name"] == "ov"
    assert {p["file"]: p["source"] for p in marker["packages"]}["bar-1.0-r0.noarch.rpm"] == 1
    assert (snapshot_tree(a), snapshot_tree(b)) == before


def test_foreign_directory_refused(tmp_path: Path) -> None:
    a = _channel(tmp_path, "a", Pkg(name="foo"))
    foreign = tmp_path / "overlays" / "ov"
    foreign.mkdir(parents=True)
    (foreign / "keep.txt").write_text("mine")
    with pytest.raises(ComposeError, match=r"\.bakar-compose\.json"):
        compose(_req(tmp_path, "ov", a))
    assert (foreign / "keep.txt").read_text() == "mine"


def test_failing_createrepo_keeps_previous_overlay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    a = _channel(tmp_path, "a", Pkg(name="foo"))
    result = compose(_req(tmp_path, "ov", a))
    before = snapshot_tree(result.overlay_dir)

    def boom(repo_dir: Path, pkglist: Path, timeout: float) -> None:
        raise subprocess.CalledProcessError(1, ["createrepo_c"])

    monkeypatch.setattr(feed_selfcontained, "_run_createrepo", boom)
    b = _channel(tmp_path, "b", Pkg(name="other"))
    with pytest.raises(ComposeError, match="createrepo_c"):
        compose(_req(tmp_path, "ov", b))
    assert snapshot_tree(result.overlay_dir) == before
    assert not (result.overlay_dir.parent / ".ov.new").exists()


def test_stale_new_dir_is_removed_and_recompose_works(tmp_path: Path) -> None:
    a = _channel(tmp_path, "a", Pkg(name="foo"))
    root = tmp_path / "overlays"
    (root / ".ov.new").mkdir(parents=True)
    (root / ".ov.new" / "junk").write_text("x")
    result = compose(_req(tmp_path, "ov", a))
    compose(_req(tmp_path, "ov", a))
    assert not (root / ".ov.new").exists()
    assert (result.overlay_dir / MARKER).is_file()


def test_nested_paths_refused(tmp_path: Path) -> None:
    a = _channel(tmp_path, "a", Pkg(name="foo"))
    with pytest.raises(ComposeError, match="nested"):
        compose(ComposeRequest(name="ov", sources=(a,), overlay_root=a / "out"))
    with pytest.raises(ComposeError, match="nested"):
        compose(ComposeRequest(name="ov", sources=(a,), overlay_root=tmp_path))


def test_invalid_name_no_source_and_duplicates_refused(tmp_path: Path) -> None:
    a = _channel(tmp_path, "a", Pkg(name="foo"))
    with pytest.raises(ComposeError):
        compose(_req(tmp_path, "../x", a))
    with pytest.raises(ComposeError, match="no source"):
        compose(_req(tmp_path, "ov"))
    with pytest.raises(ComposeError, match="more than once"):
        compose(_req(tmp_path, "ov", a, a))
