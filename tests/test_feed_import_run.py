"""Tests for ``bakar.feed.importer.import_directory`` with a stand-in renderer."""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING, Any

import pytest

from bakar.feed import channel_root
from bakar.feed import importer as feed_import
from bakar.feed.import_args import ImportRefused
from bakar.feed.import_guard import IMPORT_MARKER
from bakar.feed.importer import ImportRequest, import_directory
from tests._feed_import_render import FakeRender
from tests._feed_import_src import add_stray_rpm, build_source, corrupt_rpm

if TYPE_CHECKING:
    from pathlib import Path

REPO = "target/imx93-ext"
NAMES5 = ("a", "b", "c", "d", "e")


def _tree(root: Path) -> dict[str, bytes | None]:
    if not root.exists():
        return {}
    return {str(p.relative_to(root)): (p.read_bytes() if p.is_file() else None) for p in sorted(root.rglob("*"))}


@pytest.fixture
def render(monkeypatch: pytest.MonkeyPatch) -> FakeRender:
    fake = FakeRender()
    monkeypatch.setattr("bakar.feed.importer.feed.render_repo", fake)
    return fake


def _request(tmp_path: Path, source: Path, **over) -> ImportRequest:
    fields: dict[str, Any] = {
        "source_dir": source,
        "release": "r1",
        "channel": "dev",
        "repo": REPO,
        "feed_root": tmp_path / "feed",
        "stage_root": tmp_path / "stage",
        "scripts": tmp_path / "scripts",
        "label": "lbl",
    }
    fields.update(over)
    return ImportRequest(**fields)


def _pool(tmp_path: Path) -> list[Path]:
    return sorted((channel_root(tmp_path / "feed", release="r1", channel="dev") / "_pkgs").rglob("*.rpm"))


def test_first_import(tmp_path, render) -> None:
    src = build_source(tmp_path / "s1", NAMES5)
    result = import_directory(_request(tmp_path, src.path))
    chan = channel_root(tmp_path / "feed", release="r1", channel="dev")
    assert (result.packages, result.newly_pooled, result.label, result.repo) == (5, 5, "lbl", REPO)
    assert result.channel_dir == chan
    assert (result.stale_metadata, result.orphan_pool) == (0, 0)
    assert len(_pool(tmp_path)) == 5
    assert (chan / REPO / "repodata" / "repomd.xml").is_file()
    assert (chan / REPO / IMPORT_MARKER).is_file()
    assert not any((tmp_path / "stage").iterdir())


def test_identical_second_import_pools_nothing(tmp_path, render) -> None:
    src = build_source(tmp_path / "s1", NAMES5)
    import_directory(_request(tmp_path, src.path))
    assert import_directory(_request(tmp_path, src.path)).newly_pooled == 0
    assert len(_pool(tmp_path)) == 5


def test_marker_exists_when_render_runs(tmp_path, render) -> None:
    src = build_source(tmp_path / "s1", ("a",))
    seen: list[bool] = []
    render.before_render = lambda repo_dir: seen.append((repo_dir / IMPORT_MARKER).is_file())
    import_directory(_request(tmp_path, src.path))
    assert seen == [True]


def test_render_receives_only_the_staged_directory(tmp_path, render) -> None:
    src = build_source(tmp_path / "s1", ("a",))
    import_directory(_request(tmp_path, src.path))
    (call,) = render.calls
    assert call["subpath"] == REPO
    assert call["staged"].parent == tmp_path / "stage"


def test_refusals_leave_feed_root_untouched(tmp_path, render) -> None:
    good = build_source(tmp_path / "good", ("a",))
    stray = build_source(tmp_path / "stray", ("a",))
    add_stray_rpm(stray, "extra/x.rpm")
    corrupt = build_source(tmp_path / "corrupt", ("a",))
    corrupt_rpm(corrupt, "a-1.0-r0.aarch64.rpm")
    cases = [
        _request(tmp_path, good.path, repo="target/bad"),
        _request(tmp_path, good.path, label="bad label!"),
        _request(tmp_path, good.path, stage_root=tmp_path / "feed" / "stage"),
        _request(tmp_path, good.path, release="../.."),
        _request(tmp_path, good.path, channel=str(tmp_path / "elsewhere")),
        _request(tmp_path, stray.path),
        _request(tmp_path, corrupt.path),
    ]
    for case in cases:
        with pytest.raises(ImportRefused):
            import_directory(case)
        assert not (tmp_path / "feed").exists()
    assert render.calls == []


def test_foreign_channel_refused_and_unchanged(tmp_path, render) -> None:
    chan = channel_root(tmp_path / "feed", release="r1", channel="dev")
    foreign = chan / "target/other"
    (foreign / "repodata").mkdir(parents=True)
    (foreign / "repodata" / "repomd.xml").write_text("<x/>")
    before = _tree(tmp_path / "feed")
    src = build_source(tmp_path / "s1", ("a",))
    with pytest.raises(ImportRefused):
        import_directory(_request(tmp_path, src.path))
    assert _tree(tmp_path / "feed") == before


def test_render_failure_names_script_and_keeps_previous_metadata(tmp_path, render, monkeypatch) -> None:
    first = build_source(tmp_path / "s1", ("a",))
    import_directory(_request(tmp_path, first.path))
    chan = channel_root(tmp_path / "feed", release="r1", channel="dev")
    repomd = chan / REPO / "repodata" / "repomd.xml"
    before = repomd.read_bytes()

    def boom(**_kw: object) -> None:
        raise subprocess.CalledProcessError(3, ["/x/render-repo.sh", "--staged"])

    monkeypatch.setattr(feed_import.feed, "render_repo", boom)
    second = build_source(tmp_path / "s2", ("b",))
    with pytest.raises(ImportRefused, match=r"render-repo\.sh.*3.*previous package set"):
        import_directory(_request(tmp_path, second.path))
    assert repomd.read_bytes() == before
    assert not any((tmp_path / "stage").iterdir())


def test_render_timeout_is_refused_and_the_render_is_given_a_bound(tmp_path, render, monkeypatch) -> None:
    src = build_source(tmp_path / "s1", ("a",))
    import_directory(_request(tmp_path, src.path))
    assert render.calls[0]["timeout"] == feed_import._RENDER_TIMEOUT_S

    def hang(**_kw: object) -> None:
        raise subprocess.TimeoutExpired(["/x/render-repo.sh"], feed_import._RENDER_TIMEOUT_S)

    monkeypatch.setattr(feed_import.feed, "render_repo", hang)
    second = build_source(tmp_path / "s2", ("b",))
    with pytest.raises(ImportRefused, match=r"render-repo\.sh timed out after \d+ seconds.*previous package set"):
        import_directory(_request(tmp_path, second.path))
    assert not any((tmp_path / "stage").iterdir())


def test_check_arguments_writes_nothing_and_matches_the_run(tmp_path) -> None:
    src = build_source(tmp_path / "s1", ("a",))
    repo, label, channel_dir = feed_import.check_arguments(_request(tmp_path, src.path))
    assert (repo, label) == (REPO, "lbl")
    assert channel_dir == channel_root(tmp_path / "feed", release="r1", channel="dev")
    assert not (tmp_path / "feed").exists()
    assert not (tmp_path / "stage").exists()
    for bad in ({"repo": "target/bad"}, {"release": "../.."}, {"stage_root": tmp_path / "feed" / "stage"}):
        with pytest.raises(ImportRefused):
            feed_import.check_arguments(_request(tmp_path, src.path, **bad))


def test_three_sources_three_repos(tmp_path, render) -> None:
    sources = [
        ("target/a-ext", ("a1", "a2", "a3", "a4")),
        ("target/b-ext", ("b1", "b2", "b3", "b4")),
        ("target/c-ext", ("c1", "c2", "c3")),
    ]
    chan = channel_root(tmp_path / "feed", release="r1", channel="dev")
    for i, (repo, names) in enumerate(sources):
        others = {r: _tree(chan / r) for r, _ in sources[:i]}
        src = build_source(tmp_path / f"s{i}", names)
        import_directory(_request(tmp_path, src.path, repo=repo, label=f"l{i}"))
        assert {r: _tree(chan / r) for r in others} == others
    assert len(_pool(tmp_path)) == 11


def test_import_touches_only_its_repo_and_pool(tmp_path, render) -> None:
    chan = channel_root(tmp_path / "feed", release="r1", channel="dev")
    sibling = chan / "target/other-ext"
    sibling.mkdir(parents=True)
    (sibling / IMPORT_MARKER).write_text("{}")
    (sibling / "targets.json").write_text("{}")
    (sibling / "snapshots-latest.json").write_text("{}")
    before = _tree(tmp_path / "feed")
    src = build_source(tmp_path / "s1", ("a",))
    import_directory(_request(tmp_path, src.path))
    after = _tree(tmp_path / "feed")
    changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
    assert all(k.startswith(("r1/dev/_pkgs", f"r1/dev/{REPO}")) for k in changed)
    assert not any(k.endswith(("targets.json", "snapshots-latest.json")) for k in changed)
