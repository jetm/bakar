"""Damaged, moved or foreign parts of a channel must neither shorten a list nor block every later sync."""

from __future__ import annotations

import errno
import hashlib
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from bakar.feed import merge as feed_merge
from bakar.feed.merge import FeedMergeError
from tests._feed_sync_fakes import listed, make_rpm
from tests.test_feed_sync_safety import KERNEL, NEW_SDK, OLD_SDK, SDK, TARGET, World, second, world

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["second", "world"]

pytestmark = pytest.mark.unit


def test_a_shortened_published_package_is_not_listed_again(world: World, second: Path) -> None:
    pooled = world.pooled(SDK, OLD_SDK)
    pooled.write_bytes(pooled.read_bytes()[:3])
    before = world.live()

    with pytest.raises(FeedMergeError, match="damaged"):
        world.sync(second, "S2")

    assert world.live() == before


def test_lost_metadata_of_an_announced_repository_is_refused(world: World, second: Path) -> None:
    shutil.rmtree(world.channel / TARGET / "repodata")

    with pytest.raises(FeedMergeError, match="its metadata is gone"):
        world.sync(second, "S2")


def test_a_reset_by_deleting_the_repository_still_works(world: World, second: Path) -> None:
    shutil.rmtree(world.channel / SDK)

    world.sync(second, "S2")

    assert listed(world.channel / SDK) == [NEW_SDK]


def test_a_repository_with_packages_is_never_called_safe_to_delete(world: World, second: Path) -> None:
    shutil.rmtree(world.channel / "snapshots")
    world.pooled(SDK, OLD_SDK).unlink()

    with pytest.raises(FeedMergeError, match="do not delete it"):
        world.sync(second, "S2")


def test_a_channel_link_that_points_nowhere_is_refused(tmp_path: Path) -> None:
    (tmp_path / "lab").symlink_to(tmp_path / "unmounted")

    with pytest.raises(FeedMergeError, match="cannot follow the link"):
        feed_merge.read_published(tmp_path / "lab", SDK)


def _other_disk(monkeypatch: pytest.MonkeyPatch, inside: Path) -> None:
    """Make every rename from outside ``inside`` into it fail the way another file system does."""
    for method in ("rename", "replace"):
        real: Callable[[Path, Path], Path] = getattr(Path, method)

        def crossing(self: Path, target: Path, real: Callable[[Path, Path], Path] = real) -> Path:
            if Path(target).is_relative_to(inside) and not self.is_relative_to(inside):
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real(self, target)

        monkeypatch.setattr(Path, method, crossing)


def test_a_repository_on_another_disk_is_published(world: World, second: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _other_disk(monkeypatch, world.channel / TARGET)

    world.sync(second, "S2")

    assert listed(world.channel / TARGET) == [KERNEL]
    assert world.announced() == "S2"
    assert not list((world.channel / TARGET).rglob("*.part"))


def test_a_linked_pool_is_synced(world: World, second: Path, tmp_path: Path) -> None:
    pool = world.channel / "_pkgs"
    elsewhere = tmp_path / "larger-disk"
    pool.rename(elsewhere)
    pool.symlink_to(elsewhere)

    world.sync(second, "S2")

    assert listed(world.channel / SDK) == [NEW_SDK, OLD_SDK]


def test_a_half_written_extension_does_not_block_later_syncs(world: World, second: Path) -> None:
    ext = world.channel / "target" / "ma-ext"
    shutil.rmtree(ext)
    (ext / "repodata").mkdir(parents=True)
    (ext / "repodata" / "leftover.xml.gz").write_bytes(b"half")

    first = world.sync(second, "S2")
    again = world.sync(second, "S3")

    assert any("no index" in w for w in [*first["warnings"], *again["warnings"]])
    assert world.announced() == "S3"


def test_an_extension_that_cannot_be_created_is_only_a_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def failing(repo_dir: Path) -> None:
        raise FeedMergeError(f"cannot create the empty repository {repo_dir}: denied")

    monkeypatch.setattr(feed_merge, "create_empty_repository", failing)

    warning = feed_merge.ensure_extension(tmp_path / "target" / "mb-ext")

    assert warning is not None
    assert "denied" in warning


def test_an_emptied_extension_directory_does_not_block_the_next_sync(world: World) -> None:
    deploy = world.build("first", {"sdk/all": ["tool"], "target/ma": ["kernel"]})
    world.sync(deploy, "S1")
    shutil.rmtree(world.channel / "target" / "ma-ext" / "repodata")

    world.sync(deploy, "S2")

    assert world.announced() == "S2"
    assert listed(world.channel / "target" / "ma-ext") == []
    assert feed_merge.read_published(world.channel, "target/ma-ext").exists


def test_a_first_publish_onto_another_disk_arrives_whole(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    deploy = world.build("first", {SDK: ["tool"], TARGET: ["kernel"]})
    (world.channel / TARGET).mkdir(parents=True)
    _other_disk(monkeypatch, world.channel / TARGET)

    world.sync(deploy, "S1")

    assert listed(world.channel / TARGET) == [KERNEL]
    assert not list((world.channel / TARGET).rglob("*.part"))


def test_two_files_of_one_name_leave_the_pool_sound(world: World) -> None:
    deploy = world.build("first", {SDK: ["tool"], TARGET: ["kernel"]})
    arch = deploy / SDK.replace("/", "_")
    twins = [
        make_rpm(arch / "a", "twin", content=b"the first of the two"),
        make_rpm(arch / "b", "twin", content=b"the second"),
    ]

    world.sync(deploy, "S1")
    # Which twin a sync compares with the listed one depends on directory order, so try both.
    for staged in twins:
        feed_merge.check_rendered(world.channel, SDK, {staged.name: staged})

    pooled = list((world.channel / "_pkgs").rglob("*.rpm"))
    assert [p for p in pooled if p.stem != hashlib.sha256(p.read_bytes()).hexdigest()] == []


def test_a_damaged_package_of_unchanged_size_is_not_listed_again(world: World, second: Path) -> None:
    pooled = world.pooled(SDK, OLD_SDK)
    pooled.write_bytes(pooled.read_bytes()[::-1])
    before = world.live()

    with pytest.raises(FeedMergeError, match="damaged"):
        world.sync(second, "S2")

    assert world.live() == before


def test_a_first_publish_that_fails_on_another_disk_is_repeated(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    deploy = world.build("first", {SDK: ["tool"], TARGET: ["kernel"]})
    (world.channel / TARGET).mkdir(parents=True)
    _other_disk(monkeypatch, world.channel / TARGET)

    copy = shutil.copy2

    with monkeypatch.context() as patch:

        def full(source: Path, destination: Path, **options: bool) -> object:
            # Only the copy across the disks fails; the stand-ins copy files too.
            if Path(destination).is_relative_to(world.channel / TARGET):
                raise OSError(errno.ENOSPC, "No space left on device")
            return copy(source, destination, **options)

        patch.setattr(shutil, "copy2", full)
        with pytest.raises(FeedMergeError, match="No space left"):
            world.sync(deploy, "S1")

    world.sync(deploy, "S1")

    assert listed(world.channel / TARGET) == [KERNEL]


def test_an_emptied_machine_directory_is_not_taken_for_a_new_one(world: World, second: Path, tmp_path: Path) -> None:
    # An unmounted disk leaves an empty directory, and the pointer that announced the list went with it.
    (world.channel / TARGET).rename(tmp_path / "moved-away")
    (world.channel / TARGET).mkdir()

    with pytest.raises(FeedMergeError, match="its metadata is gone"):
        world.sync(second, "S2")


def test_a_build_repairs_a_damaged_package_of_unchanged_size(world: World) -> None:
    deploy = world.build("first", {SDK: ["tool"], TARGET: ["kernel"]})
    world.sync(deploy, "S1")
    pooled = world.pooled(SDK, "tool-1.0-r0.noarch.rpm")
    good = pooled.read_bytes()
    pooled.write_bytes(good[::-1])

    world.sync(deploy, "S2")

    assert pooled.read_bytes() == good
