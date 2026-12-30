"""A feed sync that fails, or is repeated, never shortens a list a client reads.

Each failure below is followed by a retry, because a rule that keeps the list
whole at the failure but loses packages on the next attempt keeps nothing.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from bakar import feed
from bakar.feed import merge as feed_merge
from bakar.feed.compose_source import primary_entries
from bakar.feed.merge import FeedMergeError
from tests._feed_compose_src import snapshot_tree
from tests._feed_sync_fakes import FakeScripts, install, listed, make_rpm

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

pytestmark = pytest.mark.unit

SDK = "sdk/all"
TARGET = "target/ma"
OLD_SDK = "tool-old-1.0-r0.noarch.rpm"
NEW_SDK = "tool-new-1.0-r0.noarch.rpm"
KERNEL = "kernel-1.0-r0.noarch.rpm"


@dataclass
class World:
    """One feed, its stage and the stand-ins a sync drives."""

    base: Path
    fake: FakeScripts

    @property
    def feed(self) -> Path:
        return self.base / "feed"

    @property
    def stage(self) -> Path:
        return self.base / "feed-stage"

    @property
    def channel(self) -> Path:
        return self.feed / "2026" / "lab"

    def build(self, name: str, repos: Mapping[str, Sequence[str]], *, absent: Sequence[str] = ()) -> Path:
        """Write a finished build: ``repos`` maps a repository to its packages, ``absent`` ones are only declared."""
        deploy = self.base / name / "rpm"
        lines = []
        for repo, packages in repos.items():
            arch = repo.replace("/", "_")
            (deploy / arch).mkdir(parents=True)
            for package in packages:
                make_rpm(deploy / arch, package)
            lines.append(f"{arch}=$releasever/{repo}")
        lines += [f"repo=$releasever/{repo}" for repo in (*repos, *absent)]
        (deploy / "avocado-repo.map").write_text("\n".join(lines) + "\n")
        return deploy

    def sync(
        self, deploy: Path, snapshot: str, *, release: str = "2026", channel: str = "lab", accumulate: bool = True
    ) -> dict[str, Any]:
        return feed.sync_paths(
            roots=feed.FeedRoots(feed_root=self.feed, stage_root=self.stage),
            publish=feed.FeedPublish(
                deploy_dir=deploy,
                scripts=self.base / "scripts",
                release=release,
                channel=channel,
                snapshot=snapshot,
                accumulate=accumulate,
            ),
        )

    def subpaths(self) -> list[str]:
        return [argv[argv.index("--subpath") + 1] for argv in self.fake.calls if "--subpath" in argv]

    def announced(self) -> str:
        return json.loads((self.channel / TARGET / "snapshots-latest.json").read_text())["id"]

    def pooled(self, repo: str, filename: str) -> Path:
        """The file ``repo`` lists under ``filename``; a repository listing it twice fails here."""
        name, version, _ = filename.rsplit("-", 2)
        (entry,) = [e for e in primary_entries(self.channel / repo, repo) if (e.name, e.version) == (name, version)]
        return (self.channel / repo / entry.href).resolve()

    def live(self) -> dict[str, tuple[str, bytes | str]]:
        """Everything a client reads that a sync may only replace: no snapshots, no pool."""
        tree = snapshot_tree(self.channel)
        return {path: entry for path, entry in tree.items() if path.split("/")[0] not in {"snapshots", "_pkgs"}}


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return World(tmp_path, install(monkeypatch))


@pytest.fixture
def second(world: World) -> Path:
    """The next build for a channel that lists an older one."""
    world.sync(world.build("first", {SDK: ["tool-old"], TARGET: ["kernel"]}), "S1")
    return world.build("second", {SDK: ["tool-new"], TARGET: ["kernel"]})


def _assert_complete(world: World, snapshot: str) -> None:
    """The channel and ``snapshot`` list the old and the new build, and the pointer names it."""
    for base in (world.channel, world.channel / "snapshots" / snapshot):
        assert listed(base / SDK) == [NEW_SDK, OLD_SDK]
        assert listed(base / TARGET) == [KERNEL]
    for repo, name in ((SDK, OLD_SDK), (SDK, NEW_SDK), (TARGET, KERNEL)):
        assert world.pooled(repo, name).read_bytes() == name.encode()
    assert world.announced() == snapshot
    assert not list(world.channel.glob(".next-*"))
    assert not (world.stage / "2026" / "lab").exists()


def _drop_carried_at(world: World, subpath: str) -> None:
    """Make the links to published packages point nowhere right before ``subpath`` is rendered."""

    def drop(rendering: str, staged: Path) -> None:
        if rendering != subpath:
            return
        links = list((staged / "_carried").iterdir())
        assert links
        for link in links:
            link.unlink()
            link.symlink_to("/nonexistent/package.rpm")

    world.fake.before_render = drop


def test_every_snapshot_render_comes_before_the_first_published_one(world: World, second: Path) -> None:
    world.fake.calls.clear()

    world.sync(second, "S2")

    assert world.subpaths() == [f"snapshots/S2/{SDK}", f"snapshots/S2/{TARGET}", f".next-{SDK}", f".next-{TARGET}"]
    _assert_complete(world, "S2")


@pytest.mark.parametrize("damage", ["list", "package"])
def test_an_unreadable_channel_is_refused_before_anything_changes(world: World, second: Path, damage: str) -> None:
    make_rpm(world.stage / "2026" / "lab" / SDK, "leftover")
    broken = world.pooled(SDK, OLD_SDK) if damage == "package" else next((world.channel / SDK).rglob("*primary*"))
    content = broken.read_bytes()
    if damage == "package":
        broken.unlink()
    else:
        broken.write_bytes(b"not a listing")
    before = snapshot_tree(world.feed), snapshot_tree(world.stage)
    world.fake.calls.clear()

    with pytest.raises(FeedMergeError, match=SDK):
        world.sync(second, "S2")

    assert (snapshot_tree(world.feed), snapshot_tree(world.stage)) == before
    assert world.fake.calls == []
    broken.write_bytes(content)
    world.sync(second, "S2")
    _assert_complete(world, "S2")


@pytest.mark.parametrize("subpath", [f"snapshots/S2/{SDK}", f".next-{SDK}"])
def test_a_package_dropped_from_a_render_never_reaches_the_channel(world: World, second: Path, subpath: str) -> None:
    before = world.live()
    _drop_carried_at(world, subpath)

    with pytest.raises(FeedMergeError, match=OLD_SDK):
        world.sync(second, "S2")

    assert world.live() == before
    world.fake.before_render = None
    world.sync(second, "S2")
    _assert_complete(world, "S2")


def test_a_short_last_snapshot_repository_changes_no_published_one(world: World, second: Path) -> None:
    """Every snapshot repository is checked before the first published one changes, not only its own."""
    before = world.live()
    # Not in this build, so the kernel is carried.
    (second / "target_ma" / KERNEL).unlink()
    _drop_carried_at(world, f"snapshots/S2/{TARGET}")

    with pytest.raises(FeedMergeError, match=KERNEL):
        world.sync(second, "S2")

    assert world.live() == before
    world.fake.before_render = None
    world.sync(second, "S2")
    _assert_complete(world, "S2")


@pytest.mark.parametrize("step", [1, 2, 3, 4, 5])
def test_a_failing_script_leaves_each_list_old_or_new(world: World, second: Path, step: int) -> None:
    """Steps: stage, two snapshot renders, two published ones."""
    before = world.live()
    world.fake.fail_on = len(world.fake.calls) + step

    with pytest.raises(subprocess.CalledProcessError):
        world.sync(second, "S2")

    if step < 5:
        assert world.live() == before
    else:
        assert listed(world.channel / SDK) == [NEW_SDK, OLD_SDK]
    assert listed(world.channel / TARGET) == [KERNEL]
    assert world.announced() == "S1"
    world.fake.fail_on = None
    world.sync(second, "S2")
    _assert_complete(world, "S2")


def test_a_failure_between_the_moved_files_and_the_index_keeps_the_old_list(
    world: World, second: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = (world.channel / SDK / "repodata" / "repomd.xml").read_bytes()
    replace = Path.replace

    def failing(self: Path, target: Path) -> Path:
        if self.name == "repomd.xml":
            raise OSError(28, "No space left on device")
        return replace(self, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", failing)
        with pytest.raises(FeedMergeError, match="No space left"):
            world.sync(second, "S2")

    assert (world.channel / SDK / "repodata" / "repomd.xml").read_bytes() == index
    assert listed(world.channel / SDK) == [OLD_SDK]
    assert world.announced() == "S1"
    world.sync(second, "S2")
    _assert_complete(world, "S2")


def test_a_failed_first_publish_is_repeated(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    deploy = world.build("first", {SDK: ["tool-old", "tool-new"], TARGET: ["kernel"]})
    rename = Path.rename

    def failing(self: Path, target: Path) -> Path:
        # A new repository is moved from its side directory as a whole.
        if self.parent.name.startswith(".next-"):
            raise OSError(5, "Input/output error")
        return rename(self, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", failing)
        with pytest.raises(FeedMergeError, match="Input/output error"):
            world.sync(deploy, "S1")

    assert not list(world.channel.rglob("snapshots-latest.json"))
    assert not (world.channel / SDK / "repodata").exists()
    world.sync(deploy, "S1")
    _assert_complete(world, "S1")


def test_half_a_pool_file_is_not_published_by_a_retry(world: World, second: Path) -> None:
    before = world.live()
    world.fake.fail_on = len(world.fake.calls) + 2
    world.fake.short_pool = True

    with pytest.raises(subprocess.CalledProcessError):
        world.sync(second, "S2")

    digest = hashlib.sha256(NEW_SDK.encode()).hexdigest()
    pooled = world.channel / "_pkgs" / digest[:2] / f"{digest}.rpm"
    assert pooled.read_bytes() == NEW_SDK.encode()[: len(NEW_SDK) // 2]
    assert world.live() == before
    world.fake.fail_on = None
    world.sync(second, "S2")
    _assert_complete(world, "S2")
    assert world.pooled(SDK, NEW_SDK) == pooled


def test_a_side_directory_of_a_killed_sync_is_removed(world: World, second: Path) -> None:
    """Of any repository: this build does not declare the one that was left."""
    left = world.channel / ".next-target" / "mb" / "repodata"
    left.mkdir(parents=True)
    (left / "repomd.xml").write_text("half")
    seen: list[bool] = []
    world.fake.before_render = lambda _subpath, _staged: seen.append(left.exists())

    world.sync(second, "S2")

    assert seen == [False] * 4
    _assert_complete(world, "S2")


def test_a_rebuilt_package_of_the_same_version_replaces_the_listed_one(world: World, second: Path) -> None:
    make_rpm(second / "sdk_all", "tool-old", content=b"rebuilt")

    world.sync(second, "S2")

    assert listed(world.channel / SDK) == [NEW_SDK, OLD_SDK]
    assert world.pooled(SDK, OLD_SDK).read_bytes() == b"rebuilt"
    assert world.pooled(f"snapshots/S1/{SDK}", OLD_SDK).read_bytes() == OLD_SDK.encode()


def test_a_moved_version_is_listed_beside_the_old_one(world: World, second: Path) -> None:
    make_rpm(second / "sdk_all", "tool-old", version="2.0")

    world.sync(second, "S2")

    expected = [NEW_SDK, OLD_SDK, "tool-old-2.0-r0.noarch.rpm"]
    assert listed(world.channel / SDK) == expected
    assert listed(world.channel / "snapshots" / "S2" / SDK) == expected


def test_a_package_of_a_stopped_sync_is_not_published_by_the_next_one(world: World, second: Path) -> None:
    stopped = world.build("stopped", {SDK: ["never-published"], TARGET: ["kernel"]})
    world.fake.fail_on = len(world.fake.calls) + 2
    with pytest.raises(subprocess.CalledProcessError):
        world.sync(stopped, "SX")
    world.fake.fail_on = None
    assert list(world.stage.rglob("never-published-*.rpm"))

    world.sync(second, "S2")

    _assert_complete(world, "S2")


@pytest.mark.parametrize("name", ["..", "", "a/b"])
@pytest.mark.parametrize("field", ["release", "channel"])
def test_a_name_that_is_not_one_directory_is_refused(world: World, field: str, name: str) -> None:
    deploy = world.build("first", {SDK: ["tool-old"]})
    make_rpm(world.stage / "2026" / "lab" / SDK, "leftover")
    before = snapshot_tree(world.base)
    release, channel = (name, "lab") if field == "release" else ("2026", name)

    with pytest.raises(FeedMergeError, match=field):
        world.sync(deploy, "S1", release=release, channel=channel)

    assert snapshot_tree(world.base) == before
    assert world.fake.calls == []


def test_a_stage_that_is_a_link_is_refused_and_not_followed(world: World, second: Path) -> None:
    elsewhere = world.base / "elsewhere"
    make_rpm(elsewhere, "precious")
    (world.stage / "2026").mkdir(parents=True, exist_ok=True)
    (world.stage / "2026" / "lab").symlink_to(elsewhere)
    before = snapshot_tree(world.base)

    with pytest.raises(FeedMergeError, match="leads outside"):
        world.sync(second, "S2")

    assert snapshot_tree(world.base) == before


def test_a_stage_that_cannot_be_emptied_afterwards_is_a_warning(
    world: World, second: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_stage = feed_merge.empty_stage

    def failing(stage_root: Path, release: str, channel: str) -> None:
        if world.announced() == "S2":
            raise FeedMergeError("cannot empty the stage directory")
        empty_stage(stage_root, release, channel)

    with monkeypatch.context() as patch:
        patch.setattr(feed_merge, "empty_stage", failing)
        result = world.sync(second, "S2")

    assert result["warnings"] == ["cannot empty the stage directory"]
    assert world.announced() == "S2"
    assert (world.stage / "2026" / "lab").is_dir()
    assert world.sync(second, "S3")["warnings"] == []
    _assert_complete(world, "S3")


def test_a_repository_that_was_not_built_is_in_the_snapshot_and_keeps_its_files(world: World) -> None:
    world.sync(world.build("first", {SDK: ["tool-old"], TARGET: ["kernel"], "sdk/ma": []}), "S1")
    before = {repo: snapshot_tree(world.channel / repo / "repodata") for repo in (TARGET, "sdk/ma")}
    deploy = world.build("sdk-only", {SDK: ["tool-new"]}, absent=[TARGET, "sdk/ma", "sdk/never"])

    result = world.sync(deploy, "S2")

    snapshot = world.channel / "snapshots" / "S2"
    assert listed(snapshot / SDK) == [NEW_SDK, OLD_SDK]
    assert listed(snapshot / TARGET) == [KERNEL]
    assert listed(snapshot / "sdk/ma") == []
    assert not (snapshot / "sdk/never").exists()
    assert {repo: snapshot_tree(world.channel / repo / "repodata") for repo in before} == before
    assert result["repos"] == [SDK, TARGET, "sdk/ma"]
    assert result["unstaged"] == ["sdk/never"]
    assert result["machines"] == ["ma"]
    assert world.announced() == "S2"


def test_a_staged_repository_without_packages_gets_an_index_once(world: World) -> None:
    deploy = world.build("first", {SDK: ["tool-old"], TARGET: []})
    result = world.sync(deploy, "S1")

    assert result["repos"] == [SDK, TARGET]
    assert listed(world.channel / TARGET) == []
    assert listed(world.channel / "snapshots" / "S1" / TARGET) == []
    assert world.announced() == "S1"

    index = world.channel / TARGET / "repodata" / "repomd.xml"
    before = index.stat()
    world.sync(deploy, "S2")

    assert (index.stat().st_ino, index.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert listed(world.channel / "snapshots" / "S2" / TARGET) == []
    assert not list(world.channel.glob(".next-*"))


def test_a_first_empty_index_keeps_the_pointer_beside_it(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """An older bakar announced a machine whose repository had no package, and wrote no index for it."""
    pointer = world.channel / TARGET / "snapshots-latest.json"
    pointer.parent.mkdir(parents=True)
    pointer.write_text('{"id": "OLD"}')
    deploy = world.build("first", {TARGET: []})

    def interrupted(*_args: object) -> list[Path]:
        raise OSError("interrupted")

    monkeypatch.setattr(feed.feed_sbom, "publish_sbom", interrupted)
    with pytest.raises(OSError, match="interrupted"):
        world.sync(deploy, "S1")

    assert listed(world.channel / TARGET) == []
    assert world.announced() == "OLD"


def test_a_repository_put_back_after_a_killed_write_is_reported(world: World, second: Path) -> None:
    repo = world.channel / SDK
    repo.rename(repo.parent / ".all.old")
    (repo.parent / ".all.new").mkdir()

    result = world.sync(second, "S2")

    (warning,) = result["warnings"]
    assert "put the previous repository back" in warning
    _assert_complete(world, "S2")


def test_without_accumulate_only_the_staged_packages_are_listed_and_the_stage_stays(world: World, second: Path) -> None:
    world.fake.calls.clear()

    result = world.sync(second, "S2", accumulate=False)

    assert world.subpaths() == [SDK, f"snapshots/S2/{SDK}", TARGET, f"snapshots/S2/{TARGET}"]
    assert listed(world.channel / SDK) == [NEW_SDK]
    assert (world.stage / "2026" / "lab" / SDK / NEW_SDK).is_file()
    assert result["warnings"] == []
