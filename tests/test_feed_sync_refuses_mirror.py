"""``feed sync`` must not publish into a directory a mirror run created.

A mirror holds another publisher's metadata (possibly repodata only). Syncing a
local build into it would interleave two publishers' repositories under one
head, and a client could not tell which one a package came from.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from bakar import feed as feed_mod
from bakar.feed import mirror as feed_mirror
from tests._feed_compose_src import Pkg, snapshot_tree, write_repo
from tests._feed_sync_fakes import install, listed
from tests.test_feed_sync_safety import SDK, TARGET, World

pytestmark = pytest.mark.unit

EXT = "target/ma-ext"
FULL = '{"mode": "full"}'


@pytest.fixture
def tree(tmp_path: Path) -> dict[str, Path]:
    deploy = tmp_path / "deploy" / "rpm"
    deploy.mkdir(parents=True)
    (deploy / "avocado-repo.map").write_text("target/qemux86-64\n", encoding="utf-8")
    return {"deploy": deploy, "feed": tmp_path / "_feed", "stage": tmp_path / "_feed-stage"}


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    def stage(**_kw):
        seen.append("stage")
        return Path("/staged")

    monkeypatch.setattr(feed_mod, "stage_build", stage)
    monkeypatch.setattr(feed_mod, "render_repo", lambda **_kw: seen.append("render"))
    return seen


def _sync(tree: dict[str, Path]) -> dict[str, object]:
    return feed_mod.sync_paths(
        roots=feed_mod.FeedRoots(feed_root=tree["feed"], stage_root=tree["stage"]),
        publish=feed_mod.FeedPublish(
            deploy_dir=tree["deploy"],
            scripts=Path("/scripts"),
            release="dev",
            channel="local",
            snapshot="20260101T000000Z",
        ),
    )


def _mark(tree: dict[str, Path], repo: str = "target/qemux86-64") -> Path:
    marker = tree["feed"] / "dev" / "local" / repo / feed_mod.MIRROR_MARKER
    marker.parent.mkdir(parents=True)
    marker.write_text('{"source": "http://x/dev/local/target/qemux86-64"}\n', encoding="utf-8")
    return marker


def test_marker_constant_is_shared_with_the_mirror() -> None:
    assert feed_mirror._MARKER == feed_mod.MIRROR_MARKER == ".bakar-mirror.json"


def test_mirror_marker_blocks_sync(tree, calls) -> None:
    marker = _mark(tree)

    with pytest.raises(feed_mod.MirrorMarkerError) as exc:
        _sync(tree)

    assert str(marker.parent) in str(exc.value)
    assert calls == []
    assert not (tree["feed"] / "dev" / "local" / "snapshots-latest.json").exists()


def test_marker_in_an_undeclared_repo_also_blocks(tree, calls) -> None:
    _mark(tree, "sdk/other")

    with pytest.raises(feed_mod.MirrorMarkerError):
        _sync(tree)

    assert calls == []


def test_unmarked_feed_root_still_syncs(tree, calls) -> None:
    (tree["feed"] / "dev" / "local" / "target" / "qemux86-64").mkdir(parents=True)

    result = _sync(tree)

    assert calls[0] == "stage"
    assert result["snapshot"] == "20260101T000000Z"


def _mirrored(channel: Path, repo: str, body: str | bytes = FULL, *, index: bool = True) -> Path:
    """Put a marker holding ``body`` into ``repo``, beside an index unless ``index`` is off."""
    repo_dir = channel / repo
    (repo_dir / "repodata").mkdir(parents=True, exist_ok=True)
    if index:
        (repo_dir / "repodata" / "repomd.xml").write_text("<repomd/>", encoding="utf-8")
    (repo_dir / feed_mod.MIRROR_MARKER).write_bytes(body.encode() if isinstance(body, str) else body)
    return repo_dir


def _refused(tree: dict[str, Path], calls: list[str]) -> str:
    with pytest.raises(feed_mod.MirrorMarkerError) as exc:
        _sync(tree)
    assert calls == []
    return str(exc.value)


def test_a_complete_extension_mirror_is_accepted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = World(tmp_path, install(monkeypatch))
    build = world.build("ma", {SDK: ["tool"], TARGET: ["kernel"]})
    write_repo(world.channel, EXT, [Pkg(name="app")], pooled=True)
    (world.channel / EXT / feed_mod.MIRROR_MARKER).write_text(FULL, encoding="utf-8")
    before = snapshot_tree(world.channel / EXT)

    world.sync(build, "S1")

    assert snapshot_tree(world.channel / EXT) == before
    assert listed(world.channel / "snapshots" / "S1" / EXT) == ["app-1.0-r0.noarch.rpm"]


@pytest.mark.parametrize(
    "body",
    ['{"mode": "metadata-only"}', '{"source": "http://x"}', '{"mode":', '["full"]', b"\xff\xfe\x00"],
    ids=["metadata-only", "no mode", "cut short", "not an object", "not text"],
)
def test_an_extension_mirror_not_marked_full_blocks(tree, calls, body: str | bytes) -> None:
    repo = _mirrored(tree["feed"] / "dev" / "local", EXT, body)

    assert str(repo) in _refused(tree, calls)


def test_an_extension_mirror_without_an_index_blocks(tree, calls) -> None:
    repo = _mirrored(tree["feed"] / "dev" / "local", EXT, index=False)

    assert str(repo) in _refused(tree, calls)


@pytest.mark.parametrize("repo", ["sdk/all", "target/ma", "sdk/ma-ext", "ma-ext", "target/ma-ext/sub-ext"])
def test_a_complete_mirror_of_any_other_repository_blocks(tree, calls, repo: str) -> None:
    marked = _mirrored(tree["feed"] / "dev" / "local", repo)

    assert str(marked) in _refused(tree, calls)


def test_the_refusal_names_the_first_repository_that_is_not_tolerated(tree, calls) -> None:
    channel = tree["feed"] / "dev" / "local"
    tolerated = _mirrored(channel, EXT)
    refused = _mirrored(channel, "target/mz")

    message = _refused(tree, calls)

    assert str(refused) in message
    assert str(tolerated) not in message


def test_a_marker_that_is_a_link_blocks(tree, calls, tmp_path: Path) -> None:
    repo = _mirrored(tree["feed"] / "dev" / "local", EXT)
    elsewhere = tmp_path / "marker.json"
    (repo / feed_mod.MIRROR_MARKER).rename(elsewhere)
    (repo / feed_mod.MIRROR_MARKER).symlink_to(elsewhere)

    assert str(repo) in _refused(tree, calls)


@pytest.mark.parametrize("inside", ["", "repodata"], ids=["the repository", "its repodata"])
def test_an_extension_mirror_another_repository_links_to_blocks(tree, calls, inside: str) -> None:
    channel = tree["feed"] / "dev" / "local"
    repo = _mirrored(channel, EXT)
    (channel / "sdk").mkdir()
    (channel / "sdk" / "all").symlink_to(repo / inside)

    assert str(repo) in _refused(tree, calls)
