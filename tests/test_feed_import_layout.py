"""Tests for the ``layout="self-contained"`` path of ``bakar.feed.importer.import_directory``."""

from __future__ import annotations

import json
import shutil
import subprocess
from typing import TYPE_CHECKING

import pytest

from bakar.feed import channel_root
from bakar.feed import selfcontained as feed_selfcontained
from bakar.feed.import_args import ImportRefused
from bakar.feed.import_guard import IMPORT_MARKER
from bakar.feed.importer import ImportRequest, import_directory
from tests._feed_import_render import FakeRender
from tests._feed_import_src import build_source

if TYPE_CHECKING:
    from pathlib import Path

REPO = "target/imx93-ext"


def _fake_createrepo(repo_dir: Path, pkglist: Path, timeout: float) -> None:
    (repo_dir / "repodata").mkdir()
    (repo_dir / "repodata" / "repomd.xml").write_text(pkglist.read_text())


def _failing_createrepo(repo_dir: Path, pkglist: Path, timeout: float) -> None:
    raise subprocess.CalledProcessError(1, ["createrepo_c"])


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(feed_selfcontained, "_run_createrepo", _fake_createrepo)
    monkeypatch.setattr("bakar.feed.importer.feed.render_repo", FakeRender())


def _request(tmp_path: Path, source: Path, **over) -> ImportRequest:
    fields = {
        "source_dir": source,
        "release": "r1",
        "channel": "dev",
        "repo": REPO,
        "feed_root": tmp_path / "feed",
        "stage_root": tmp_path / "stage",
        "scripts": tmp_path / "scripts",
        "label": "lbl",
        "layout": "self-contained",
    }
    fields.update(over)
    return ImportRequest(**fields)


def _chan(tmp_path: Path) -> Path:
    return channel_root(tmp_path / "feed", release="r1", channel="dev")


def _marker(tmp_path: Path) -> dict:
    return json.loads((_chan(tmp_path) / REPO / IMPORT_MARKER).read_text())


def _tree(root: Path) -> dict[str, bytes | None]:
    return {str(p.relative_to(root)): (p.read_bytes() if p.is_file() else None) for p in sorted(root.rglob("*"))}


def test_first_import(tmp_path, run) -> None:
    src = build_source(tmp_path / "s1", ("a", "b"))
    result = import_directory(_request(tmp_path, src.path))
    repo = _chan(tmp_path) / REPO
    assert sorted(p.name for p in repo.glob("*.rpm")) == sorted(src.rpms)
    assert (repo / "repodata").is_dir()
    assert not (_chan(tmp_path) / "_pkgs").exists()
    assert _marker(tmp_path)["layout"] == "self-contained"
    assert (result.packages, result.newly_pooled, result.layout) == (2, 0, "self-contained")


def test_existing_pool_unchanged(tmp_path, run) -> None:
    pool = _chan(tmp_path) / "_pkgs" / "ab"
    pool.mkdir(parents=True)
    (pool / "ab.rpm").write_bytes(b"x")
    before = _tree(_chan(tmp_path) / "_pkgs")
    import_directory(_request(tmp_path, build_source(tmp_path / "s1", ("a",)).path))
    assert _tree(_chan(tmp_path) / "_pkgs") == before


def test_failing_runner_keeps_previous(tmp_path, run, monkeypatch) -> None:
    import_directory(_request(tmp_path, build_source(tmp_path / "s1", ("a",)).path))
    repo = _chan(tmp_path) / REPO
    before = _tree(repo)
    monkeypatch.setattr(feed_selfcontained, "_run_createrepo", _failing_createrepo)
    with pytest.raises(ImportRefused, match="still serves its previous package set"):
        import_directory(_request(tmp_path, build_source(tmp_path / "s2", ("b",)).path, label="new"))
    assert _tree(repo) == before


def test_failing_runner_keeps_pooled_repository(tmp_path, run, monkeypatch) -> None:
    import_directory(_request(tmp_path, build_source(tmp_path / "s1", ("a",)).path, layout="pooled"))
    repo = _chan(tmp_path) / REPO
    before = _tree(repo)
    monkeypatch.setattr(feed_selfcontained, "_run_createrepo", _failing_createrepo)
    with pytest.raises(ImportRefused, match="still serves its previous package set"):
        import_directory(_request(tmp_path, build_source(tmp_path / "s2", ("b",)).path))
    assert _tree(repo) == before
    assert _marker(tmp_path)["layout"] == "pooled"


def test_second_import_drops_old_rpms(tmp_path, run) -> None:
    import_directory(_request(tmp_path, build_source(tmp_path / "s1", ("a",)).path))
    second = build_source(tmp_path / "s2", ("b",))
    import_directory(_request(tmp_path, second.path))
    names = sorted(p.name for p in (_chan(tmp_path) / REPO).glob("*.rpm"))
    assert names == sorted(second.rpms)


def test_pooled_over_self_contained_refused(tmp_path, run) -> None:
    import_directory(_request(tmp_path, build_source(tmp_path / "s1", ("a",)).path))
    before = _tree(tmp_path / "feed")
    with pytest.raises(ImportRefused, match="self-contained"):
        import_directory(_request(tmp_path, build_source(tmp_path / "s2", ("b",)).path, layout="pooled"))
    assert _tree(tmp_path / "feed") == before


def test_self_contained_converts_pooled(tmp_path, run) -> None:
    import_directory(_request(tmp_path, build_source(tmp_path / "s1", ("a",)).path, layout="pooled"))
    pool = _tree(_chan(tmp_path) / "_pkgs")
    assert pool
    src = build_source(tmp_path / "s2", ("b",))
    import_directory(_request(tmp_path, src.path))
    assert _tree(_chan(tmp_path) / "_pkgs") == pool
    assert sorted(p.name for p in (_chan(tmp_path) / REPO).glob("*.rpm")) == sorted(src.rpms)
    assert _marker(tmp_path)["layout"] == "self-contained"


_NEEDS_TOOLS = pytest.mark.skipif(
    shutil.which("createrepo_c") is None or shutil.which("rpmbuild") is None,
    reason="createrepo_c and rpmbuild are required to index real RPMs and neither is installed",
)


def _real_source(root: Path, name: str) -> Path:
    """A source directory holding one real noarch RPM indexed by the real ``createrepo_c``."""
    top = root / "rpmbuild"
    spec = root / f"{name}.spec"
    root.mkdir(parents=True)
    spec.write_text(
        f"Name: {name}\nVersion: 1.0\nRelease: 1\nSummary: s\nLicense: MIT\nBuildArch: noarch\n%description\nd\n"
        "%install\nmkdir -p %{buildroot}/usr/share\necho x > %{buildroot}/usr/share/f\n%files\n/usr/share/f\n"
    )
    subprocess.run(["rpmbuild", "-bb", "--define", f"_topdir {top}", str(spec)], check=True, capture_output=True)
    source = root / "source"
    source.mkdir()
    for rpm in top.rglob("*.rpm"):
        shutil.copy(rpm, source)
    subprocess.run(["createrepo_c", "--general-compress-type", "gz", str(source)], check=True, capture_output=True)
    return source


@_NEEDS_TOOLS
def test_conversion_reports_orphaned_pool_entries(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("bakar.feed.importer.feed.render_repo", FakeRender())
    import_directory(_request(tmp_path, _real_source(tmp_path / "s1", "pa"), layout="pooled"))
    pooled = len(list((_chan(tmp_path) / "_pkgs").rglob("*.rpm")))
    assert pooled == 1
    result = import_directory(_request(tmp_path, _real_source(tmp_path / "s2", "pb")))
    assert result.layout == "self-contained"
    assert result.orphan_pool == pooled
