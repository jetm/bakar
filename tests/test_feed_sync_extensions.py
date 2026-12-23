"""A sync puts the extension repository into its snapshot and creates the missing ones.

The published extension repository belongs to ``avocado ext package`` and
``feed import``: a sync reads it, renders a copy of it into the snapshot, and
writes to it only when there is nothing there at all.
"""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING

import pytest

from bakar.feed_compose_source import primary_entries
from bakar.feed_merge import FeedMergeError
from tests._feed_compose_src import Pkg, snapshot_tree, write_repo
from tests._feed_sync_fakes import install, listed
from tests.test_feed_sync_safety import SDK, TARGET, World, _drop_carried_at

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

EXT = "target/ma-ext"
OTHER = "target/mb"
OTHER_EXT = "target/mb-ext"
APP = "app-1.0-r0.noarch.rpm"
MORE = "more-1.0-r0.noarch.rpm"


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return World(tmp_path, install(monkeypatch))


@pytest.fixture
def build(world: World) -> Path:
    return world.build("ma", {SDK: ["tool"], TARGET: ["kernel"]})


@pytest.fixture
def with_other(world: World) -> World:
    """A channel that already holds a second machine, ``mb``."""
    world.sync(world.build("mb", {SDK: ["tool"], OTHER: ["kernel-mb"]}), "S0")
    return world


def _extension(world: World, repo: str = EXT, *names: str, pooled: bool = True) -> Path:
    """Replace ``repo`` by a repository that lists ``names``, as its owner would."""
    shutil.rmtree(world.channel / repo, ignore_errors=True)
    return write_repo(world.channel, repo, [Pkg(name=n) for n in names or ("app",)], pooled=pooled)


def _snapshot(world: World, snapshot: str, repo: str = EXT) -> Path:
    return world.channel / "snapshots" / snapshot / repo


def _assert_package_files(repo_dir: Path) -> None:
    """Every location ``repo_dir`` lists holds the bytes of that package."""
    for entry in primary_entries(repo_dir, repo_dir.name):
        assert (repo_dir / entry.href).read_bytes() == entry.name.encode()


def _half_written(world: World, repo: str, *, new: bool) -> Path:
    """Leave ``repo`` as a killed self-contained write does: missing, its content under ``.old``."""
    repo_dir = _extension(world, repo, pooled=False)
    old = repo_dir.parent / f".{repo_dir.name}.old"
    repo_dir.rename(old)
    if new:
        (repo_dir.parent / f".{repo_dir.name}.new").mkdir()
    return old


def test_a_missing_extension_repository_is_created_empty(world: World, build: Path) -> None:
    result = world.sync(build, "S1")

    assert listed(world.channel / EXT) == []
    assert listed(_snapshot(world, "S1")) == []
    assert result["warnings"] == []


def test_an_existing_empty_repository_goes_into_the_next_snapshot(world: World, build: Path) -> None:
    world.sync(build, "S1")
    head = snapshot_tree(world.channel / EXT)

    world.sync(build, "S2")

    assert snapshot_tree(world.channel / EXT) == head
    assert listed(_snapshot(world, "S2")) == []


def test_an_empty_directory_gets_an_empty_repository(world: World, build: Path) -> None:
    (world.channel / EXT).mkdir(parents=True)

    world.sync(build, "S1")

    assert listed(world.channel / EXT) == []


@pytest.mark.parametrize("pooled", [True, False], ids=["pooled", "self-contained"])
def test_a_filled_repository_is_copied_into_the_snapshot_and_not_touched(
    world: World, build: Path, *, pooled: bool
) -> None:
    head = snapshot_tree(_extension(world, EXT, "app", "more", pooled=pooled))

    world.sync(build, "S1")

    assert snapshot_tree(world.channel / EXT) == head
    assert listed(_snapshot(world, "S1")) == [APP, MORE]
    _assert_package_files(_snapshot(world, "S1"))


def test_a_package_added_between_two_syncs_shows_in_the_next_snapshot_only(world: World, build: Path) -> None:
    _extension(world, EXT, "app")
    world.sync(build, "S1")
    _extension(world, EXT, "app", "more")

    world.sync(build, "S2")

    assert listed(_snapshot(world, "S1")) == [APP]
    assert listed(_snapshot(world, "S2")) == [APP, MORE]


def test_a_short_extension_snapshot_stops_the_sync_before_anything_is_published(world: World, build: Path) -> None:
    _extension(world)
    world.sync(build, "S1")
    before = world.live()
    _drop_carried_at(world, f"snapshots/S2/{EXT}")

    with pytest.raises(FeedMergeError, match=APP):
        world.sync(build, "S2")

    assert world.live() == before
    assert world.announced() == "S1"


def test_files_without_an_index_are_left_alone_with_a_warning(world: World, build: Path) -> None:
    (world.channel / EXT).mkdir(parents=True)
    (world.channel / EXT / APP).write_bytes(b"app")
    before = snapshot_tree(world.channel / EXT)

    result = world.sync(build, "S1")

    assert snapshot_tree(world.channel / EXT) == before
    assert listed(_snapshot(world, "S1")) == []
    (warning,) = result["warnings"]
    assert "no index" in warning
    assert str(world.channel / EXT) in warning


def test_an_unreadable_extension_repository_refuses_before_anything_changes(world: World, build: Path) -> None:
    world.sync(build, "S1")
    (_extension(world) / "repodata" / "repomd.xml").write_text("<rep")
    before = snapshot_tree(world.base)
    world.fake.calls.clear()

    with pytest.raises(FeedMergeError, match="target/ma-ext") as refused:
        world.sync(build, "S2")

    assert snapshot_tree(world.base) == before
    assert world.fake.calls == []
    # The repository is named once by the refusal, not again by the reason inside it.
    assert str(refused.value).count("repository 'target/ma-ext'") == 1


def test_another_machine_without_one_gets_it(with_other: World, build: Path) -> None:
    shutil.rmtree(with_other.channel / OTHER_EXT)

    with_other.sync(build, "S1")

    assert listed(with_other.channel / OTHER_EXT) == []
    assert not _snapshot(with_other, "S1", OTHER_EXT).exists()


def test_another_machines_filled_repository_is_not_touched(with_other: World, build: Path) -> None:
    head = snapshot_tree(_extension(with_other, OTHER_EXT))

    result = with_other.sync(build, "S1")

    assert snapshot_tree(with_other.channel / OTHER_EXT) == head
    assert result["warnings"] == []


@pytest.mark.parametrize("kind", ["files without an index", "a file"])
def test_another_machines_broken_repository_is_a_warning(with_other: World, build: Path, kind: str) -> None:
    path = with_other.channel / OTHER_EXT
    shutil.rmtree(path)
    if kind == "a file":
        path.write_text("not a directory")
    else:
        path.mkdir()
        (path / APP).write_bytes(b"app")
    before = snapshot_tree(with_other.channel / "target")

    result = with_other.sync(build, "S1")

    after = snapshot_tree(with_other.channel / "target")
    assert {k: v for k, v in after.items() if k.startswith("mb-ext")} == {
        k: v for k, v in before.items() if k.startswith("mb-ext")
    }
    (warning,) = result["warnings"]
    assert str(path) in warning
    assert with_other.announced() == "S1"


def test_a_link_that_points_nowhere_is_a_warning(with_other: World, build: Path) -> None:
    path = with_other.channel / OTHER_EXT
    shutil.rmtree(path)
    path.symlink_to("/nonexistent/ext")

    result = with_other.sync(build, "S1")

    assert path.is_symlink()
    (warning,) = result["warnings"]
    assert str(path) in warning


def test_a_killed_write_of_the_synced_machines_repository_is_recovered(world: World, build: Path) -> None:
    old = _half_written(world, EXT, new=True)

    result = world.sync(build, "S1")

    assert listed(world.channel / EXT) == [APP]
    assert listed(_snapshot(world, "S1")) == [APP]
    assert not old.exists()
    assert any("killed" in w for w in result["warnings"])


def test_a_killed_write_of_another_machines_repository_is_recovered(with_other: World, build: Path) -> None:
    shutil.rmtree(with_other.channel / OTHER_EXT)
    old = _half_written(with_other, OTHER_EXT, new=True)

    result = with_other.sync(build, "S1")

    assert listed(with_other.channel / OTHER_EXT) == [APP]
    assert not old.exists()
    assert any("killed" in w for w in result["warnings"])


def test_a_lone_old_copy_of_the_synced_machines_repository_refuses(world: World, build: Path) -> None:
    old = _half_written(world, EXT, new=False)
    before = snapshot_tree(world.base)

    with pytest.raises(FeedMergeError, match=r"\.ma-ext\.old"):
        world.sync(build, "S1")

    assert snapshot_tree(world.base) == before
    assert old.is_dir()


def test_a_lone_old_copy_of_another_machines_repository_is_kept(with_other: World, build: Path) -> None:
    shutil.rmtree(with_other.channel / OTHER_EXT)
    old = _half_written(with_other, OTHER_EXT, new=False)
    before = snapshot_tree(old)

    result = with_other.sync(build, "S1")

    assert snapshot_tree(old) == before
    assert not (with_other.channel / OTHER_EXT).exists()
    (warning,) = result["warnings"]
    assert str(old) in warning


@pytest.mark.parametrize("new", [True, False], ids=["with .new", "without .new"])
def test_an_old_copy_beside_an_empty_directory_is_not_deleted(with_other: World, build: Path, *, new: bool) -> None:
    shutil.rmtree(with_other.channel / OTHER_EXT)
    old = _half_written(with_other, OTHER_EXT, new=new)
    (with_other.channel / OTHER_EXT).mkdir()
    before = snapshot_tree(old)

    result = with_other.sync(build, "S1")

    assert snapshot_tree(old) == before
    assert list((with_other.channel / OTHER_EXT).iterdir()) == []
    (warning,) = result["warnings"]
    assert str(old) in warning


def test_a_delta_gets_no_extension_repository(world: World, build: Path) -> None:
    world.sync(build, "S1", accumulate=False)

    assert not list(world.channel.rglob("*-ext"))
