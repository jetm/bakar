"""``bakar.feed.merge``: read what a repository publishes, link it into a stage, check a render, move it into place."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from bakar.feed import index as feed_index
from bakar.feed import merge as feed_merge
from bakar.feed import selfcontained as feed_selfcontained
from bakar.feed.compose_source import primary_entries
from bakar.feed.merge import FeedMergeError, Published
from tests._feed_compose_src import Pkg, snapshot_tree, write_repo
from tests._feed_sync_fakes import fake_createrepo, listed

REPO = "sdk/all"
ALPHA = Pkg(name="alpha", content=b"alpha-content")
BETA = Pkg(name="beta", version="2.0", content=b"beta-content-longer")


@pytest.fixture
def channel(tmp_path: Path) -> Path:
    path = tmp_path / "feed" / "2026" / "lab"
    path.mkdir(parents=True)
    return path


def _announce(channel: Path, machine: str, snapshot: str, created: str = "2026-01-01T00:00:00Z") -> None:
    target = channel / "target" / machine
    target.mkdir(parents=True, exist_ok=True)
    (target / "snapshots-latest.json").write_text(json.dumps({"id": snapshot, "created": created}))


def _refusal_of(channel: Path, repo: str = REPO) -> str:
    before = snapshot_tree(channel)
    with pytest.raises(FeedMergeError) as info:
        feed_merge.read_published(channel, repo)
    assert snapshot_tree(channel) == before
    message = str(info.value)
    assert "\n" not in message
    return message


# read_published


def test_published_packages_are_returned_with_absolute_pool_paths(channel: Path) -> None:
    write_repo(channel, REPO, [ALPHA, BETA])

    published = feed_merge.read_published(channel, REPO)

    assert set(published.packages) == {ALPHA.filename, BETA.filename}
    assert all(path.is_absolute() for path in published.packages.values())
    assert published.packages[ALPHA.filename].read_bytes() == ALPHA.content
    assert published.exists
    assert published.warning is None


def test_a_relative_channel_still_gives_absolute_paths(channel: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_repo(channel, REPO, [ALPHA])
    monkeypatch.chdir(channel.parent)

    published = feed_merge.read_published(Path(channel.name), REPO)

    assert published.packages[ALPHA.filename].is_absolute()


def test_an_index_without_packages_exists(channel: Path) -> None:
    write_repo(channel, REPO, [])

    assert feed_merge.read_published(channel, REPO) == Published({}, exists=True)


@pytest.mark.parametrize("prepare", ["no channel", "no repository", "empty directory"])
def test_nothing_was_published_without_repodata(channel: Path, prepare: str) -> None:
    if prepare == "no channel":
        channel.rmdir()
    elif prepare == "empty directory":
        (channel / REPO).mkdir(parents=True)

    assert feed_merge.read_published(channel, REPO) == Published({})


def test_of_two_entries_with_one_file_name_the_first_counts(channel: Path) -> None:
    first = Pkg(name="alpha", content=b"first")
    second = Pkg(name="alpha", content=b"second")
    write_repo(channel, REPO, [first, second])

    published = feed_merge.read_published(channel, REPO)

    assert published.packages[first.filename].read_bytes() == b"first"


@pytest.mark.parametrize("repo", ["", "/abs", "../x", "sdk//all", "snapshots/x"])
def test_an_unsafe_repository_path_refuses(channel: Path, repo: str) -> None:
    with pytest.raises(FeedMergeError):
        feed_merge.read_published(channel, repo)


@pytest.mark.parametrize("damage", ["truncated index", "no primary", "missing package", "linked index"])
def test_an_unreadable_list_refuses(channel: Path, tmp_path: Path, damage: str) -> None:
    repo_dir = write_repo(channel, REPO, [ALPHA])
    index = repo_dir / "repodata" / "repomd.xml"
    match damage:
        case "truncated index":
            index.write_bytes(index.read_bytes()[:10])
        case "no primary":
            (repo_dir / "repodata" / "primary.xml.gz").unlink()
        case "missing package":
            next((channel / "_pkgs").rglob("*.rpm")).unlink()
        case "linked index":
            index.rename(tmp_path / "repomd.xml")
            index.symlink_to(tmp_path / "repomd.xml")

    message = _refusal_of(channel)

    assert REPO in message
    assert "Nothing was staged" in message


@pytest.mark.parametrize("name", ["a/b", "a&#0;b"])
def test_a_name_that_is_not_a_file_name_refuses(channel: Path, name: str) -> None:
    write_repo(channel, REPO, [Pkg(name=name, href="Packages/x.rpm")])

    assert "Nothing was staged" in _refusal_of(channel)


def test_a_file_where_a_directory_belongs_refuses(channel: Path) -> None:
    (channel / "sdk").write_text("not a directory")

    assert "Nothing was staged" in _refusal_of(channel)


@pytest.mark.parametrize("link", ["sdk", "sdk/all", "sdk/all/repodata"])
def test_a_link_that_points_nowhere_refuses(channel: Path, tmp_path: Path, link: str) -> None:
    (channel / link).parent.mkdir(parents=True, exist_ok=True)
    (channel / link).symlink_to(tmp_path / "gone")

    assert "Nothing was staged" in _refusal_of(channel)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")
@pytest.mark.parametrize("locked", ["sdk/all", "snapshots"])
def test_no_permission_refuses(channel: Path, locked: str) -> None:
    (channel / REPO / "repodata").mkdir(parents=True)
    (channel / "snapshots").mkdir()
    (channel / locked).chmod(0)
    try:
        with pytest.raises(FeedMergeError, match="Nothing was staged"):
            feed_merge.read_published(channel, REPO)
    finally:
        (channel / locked).chmod(0o755)


def test_missing_index_without_any_snapshot_is_a_new_repository_with_a_warning(channel: Path) -> None:
    (channel / REPO / "repodata").mkdir(parents=True)
    write_repo(channel / "snapshots" / "s1", "sdk/other", [ALPHA])

    published = feed_merge.read_published(channel, REPO)

    assert not published.packages
    assert not published.exists
    assert published.warning is not None
    assert "first sync never finished" in published.warning


def test_missing_index_that_an_unannounced_snapshot_holds_refuses(channel: Path) -> None:
    (channel / REPO / "repodata").mkdir(parents=True)
    write_repo(channel / "snapshots" / "s-short", REPO, [ALPHA])

    message = _refusal_of(channel)

    assert "s-short" not in message
    assert "no announced snapshot" in message
    assert "loses nothing that was announced" in message


def test_a_refusal_names_the_newest_announced_snapshot_that_holds_the_repository(channel: Path) -> None:
    (channel / REPO / "repodata").mkdir(parents=True)
    for snapshot in ("s-old", "s-new", "s-unannounced"):
        write_repo(channel / "snapshots" / snapshot, REPO, [ALPHA])
    write_repo(channel / "snapshots" / "s-newest-without-it", "sdk/other", [BETA])
    _announce(channel, "ma", "s-old", "2026-01-01T00:00:00Z")
    _announce(channel, "mb", "s-new", "2026-02-01T00:00:00Z")
    _announce(channel, "mc", "s-newest-without-it", "2026-03-01T00:00:00Z")

    message = _refusal_of(channel)

    assert str(channel / "snapshots" / "s-new" / REPO) in message
    assert "s-unannounced" not in message
    assert "s-old" not in message


def test_an_unreadable_pointer_makes_no_promise_about_deleting(channel: Path) -> None:
    (channel / REPO / "repodata").mkdir(parents=True)
    write_repo(channel / "snapshots" / "s1", REPO, [ALPHA])
    _announce(channel, "ma", "s1")
    (channel / "target" / "ma" / "snapshots-latest.json").write_text("{")

    message = _refusal_of(channel)

    assert "loses nothing" not in message
    assert "cannot tell" in message


def test_read_published_recovers_a_swap_that_was_killed(channel: Path) -> None:
    repo_dir = write_repo(channel, REPO, [ALPHA])
    repo_dir.rename(repo_dir.with_name(".all.old"))
    repo_dir.with_name(".all.new").mkdir()

    published = feed_merge.read_published(channel, REPO)

    assert set(published.packages) == {ALPHA.filename}
    assert published.warning is not None


def test_read_published_refuses_a_lone_old_directory(channel: Path) -> None:
    repo_dir = write_repo(channel, REPO, [ALPHA])
    repo_dir.rename(repo_dir.with_name(".all.old"))

    message = _refusal_of(channel)

    assert ".all.old" in message
    assert "Nothing was staged" in message


# recover_swap


@pytest.mark.parametrize(
    "present",
    [(), ("all",), ("all", ".all.old"), ("all", ".all.old", ".all.new"), (".all.new",)],
)
def test_recover_swap_leaves_other_states_alone(tmp_path: Path, present: tuple[str, ...]) -> None:
    for name in present:
        (tmp_path / name).mkdir()
    before = snapshot_tree(tmp_path)

    assert feed_merge.recover_swap(tmp_path / "all") is None
    assert snapshot_tree(tmp_path) == before


def test_recover_swap_renames_old_back_when_both_temporaries_are_there(tmp_path: Path) -> None:
    (tmp_path / ".all.old").mkdir()
    (tmp_path / ".all.old" / "kept").write_text("x")
    (tmp_path / ".all.new").mkdir()

    warning = feed_merge.recover_swap(tmp_path / "all")

    assert warning is not None
    assert (tmp_path / "all" / "kept").read_text() == "x"
    assert not (tmp_path / ".all.old").exists()


def test_recover_swap_refuses_old_without_new(tmp_path: Path) -> None:
    (tmp_path / ".all.old").mkdir()
    before = snapshot_tree(tmp_path)

    with pytest.raises(FeedMergeError, match=r"rename .* back or delete"):
        feed_merge.recover_swap(tmp_path / "all")
    assert snapshot_tree(tmp_path) == before


# side_path, clear_side, derive_targets


def test_side_path_has_the_depth_of_the_repository() -> None:
    assert feed_merge.side_path(REPO) == ".next-sdk/all"


def test_clear_side_removes_only_side_directories(channel: Path, tmp_path: Path) -> None:
    for name in (".next-sdk/all", ".next-target/ma", "sdk/.next-kept", ".other"):
        (channel / name).mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_text("x")
    (channel / ".next-link").symlink_to(outside)

    feed_merge.clear_side(channel)

    assert sorted(p.name for p in channel.iterdir()) == [".other", "sdk"]
    assert (channel / "sdk" / ".next-kept").is_dir()
    assert (outside / "file").read_text() == "x"


def test_clear_side_accepts_a_missing_channel(tmp_path: Path) -> None:
    feed_merge.clear_side(tmp_path / "absent")


def test_clear_side_reports_a_failed_removal(channel: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (channel / ".next-sdk").mkdir()

    def fail(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(shutil, "rmtree", fail)

    with pytest.raises(FeedMergeError):
        feed_merge.clear_side(channel)


def test_derive_targets_skips_names_that_start_with_a_dot(channel: Path) -> None:
    for machine in ("ma", ".ma-ext.new", ".ma-ext.old"):
        write_repo(channel, f"target/{machine}", [])

    assert list(feed_index.derive_targets(channel)) == ["ma"]


# publish


def _two_lists(channel: Path) -> None:
    write_repo(channel, REPO, [ALPHA])
    write_repo(channel, ".next-sdk/all", [ALPHA, BETA], compress=False)


def _names(channel: Path) -> list[str]:
    return listed(channel / REPO)


def test_publish_moves_a_first_repository_into_place(channel: Path) -> None:
    write_repo(channel, ".next-sdk/all", [ALPHA])

    feed_merge.publish(channel, REPO)

    assert _names(channel) == [ALPHA.filename]


def test_publish_replaces_the_index_and_keeps_the_old_files(channel: Path) -> None:
    _two_lists(channel)
    (channel / REPO / "kept-file").write_text("x")

    feed_merge.publish(channel, REPO)

    assert _names(channel) == [ALPHA.filename, BETA.filename]
    assert (channel / REPO / "repodata" / "primary.xml.gz").is_file()
    assert (channel / REPO / "kept-file").is_file()


@pytest.mark.parametrize("failing", ["primary.xml", "repomd.xml"])
def test_a_failure_inside_publish_keeps_the_old_list(
    channel: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    _two_lists(channel)
    real = Path.replace

    def replace(self: Path, target: Path) -> Path:
        if self.name == failing:
            raise OSError(28, "No space left on device")
        return real(self, target)

    monkeypatch.setattr(Path, "replace", replace)

    with pytest.raises(FeedMergeError):
        feed_merge.publish(channel, REPO)
    assert _names(channel) == [ALPHA.filename]


def test_publish_without_a_rendered_index_changes_nothing(channel: Path) -> None:
    _two_lists(channel)
    (channel / ".next-sdk/all" / "repodata" / "repomd.xml").unlink()
    before = snapshot_tree(channel)

    with pytest.raises(FeedMergeError):
        feed_merge.publish(channel, REPO)
    assert snapshot_tree(channel) == before


# empty_stage


@pytest.fixture
def stage(tmp_path: Path) -> Path:
    root = tmp_path / "stage"
    for name in ("2026/lab/sdk/all", "2026/other"):
        (root / name).mkdir(parents=True)
        (root / name / "a.rpm").write_text("x")
    return root


def test_empty_stage_removes_exactly_the_channel(stage: Path) -> None:
    feed_merge.empty_stage(stage, "2026", "lab")

    assert not (stage / "2026" / "lab").exists()
    assert (stage / "2026" / "other" / "a.rpm").is_file()


def test_empty_stage_accepts_a_missing_directory(stage: Path) -> None:
    feed_merge.empty_stage(stage, "2026", "absent")
    feed_merge.empty_stage(stage / "nowhere", "2026", "lab")


def test_empty_stage_follows_a_linked_stage_root(stage: Path, tmp_path: Path) -> None:
    (tmp_path / "alias").symlink_to(stage)

    feed_merge.empty_stage(tmp_path / "alias", "2026", "lab")

    assert not (stage / "2026" / "lab").exists()


@pytest.mark.parametrize("linked", ["2026", "2026/lab"])
def test_empty_stage_removes_nothing_behind_a_link(stage: Path, tmp_path: Path, linked: str) -> None:
    outside = tmp_path / "outside"
    (stage / linked).rename(outside)
    (stage / linked).symlink_to(outside)
    before = snapshot_tree(tmp_path)

    with pytest.raises(FeedMergeError):
        feed_merge.empty_stage(stage, "2026", "lab")
    assert snapshot_tree(tmp_path) == before


@pytest.mark.parametrize(
    ("release", "channel_name"),
    [("2026", ""), ("2026", "."), ("2026", ".."), ("..", "lab"), ("", "2026"), ("2026", "a/b")],
)
def test_empty_stage_refuses_a_name_that_is_not_one_directory(stage: Path, release: str, channel_name: str) -> None:
    before = snapshot_tree(stage)

    with pytest.raises(FeedMergeError):
        feed_merge.empty_stage(stage, release, channel_name)
    assert snapshot_tree(stage) == before


def test_empty_stage_reports_a_failed_removal(stage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(shutil, "rmtree", fail)

    with pytest.raises(FeedMergeError):
        feed_merge.empty_stage(stage, "2026", "lab")


# carry_over


def test_carry_over_links_only_what_the_build_did_not_stage(channel: Path, tmp_path: Path) -> None:
    write_repo(channel, REPO, [ALPHA, BETA])
    published = feed_merge.read_published(channel, REPO).packages
    staged = tmp_path / "staged"
    built = staged / "noarch" / ALPHA.filename
    built.parent.mkdir(parents=True)
    built.write_bytes(b"rebuilt")

    result = feed_merge.carry_over(published, staged)

    carried = staged / "_carried" / BETA.filename
    assert result == {ALPHA.filename: built, BETA.filename: carried}
    assert carried.readlink() == published[BETA.filename]
    assert carried.readlink().is_absolute()
    assert built.read_bytes() == b"rebuilt"


def test_carry_over_creates_the_staged_directory(channel: Path, tmp_path: Path) -> None:
    write_repo(channel, REPO, [ALPHA])
    staged = tmp_path / "stage" / "sdk" / "all"

    result = feed_merge.carry_over(feed_merge.read_published(channel, REPO).packages, staged)

    assert result[ALPHA.filename].read_bytes() == ALPHA.content


def test_carry_over_reports_a_link_that_cannot_be_made(channel: Path, tmp_path: Path) -> None:
    write_repo(channel, REPO, [ALPHA])
    staged = tmp_path / "staged"
    staged.write_text("a file")

    with pytest.raises(FeedMergeError):
        feed_merge.carry_over(feed_merge.read_published(channel, REPO).packages, staged)


# check_rendered


@pytest.fixture
def staged(tmp_path: Path) -> dict[str, Path]:
    directory = tmp_path / "staged"
    directory.mkdir()
    out = {}
    for pkg in (ALPHA, BETA):
        out[pkg.filename] = directory / pkg.filename
        out[pkg.filename].write_bytes(pkg.content)
    return out


def test_check_rendered_passes_a_complete_repository(channel: Path, staged: dict[str, Path]) -> None:
    write_repo(channel, REPO, [ALPHA, BETA])
    before = snapshot_tree(channel)

    feed_merge.check_rendered(channel, REPO, staged)

    assert snapshot_tree(channel) == before


def test_check_rendered_reads_nothing_when_nothing_is_expected(channel: Path) -> None:
    feed_merge.check_rendered(channel, "absent", {})


def test_check_rendered_fails_on_an_unreadable_repository(channel: Path, staged: dict[str, Path]) -> None:
    with pytest.raises(FeedMergeError):
        feed_merge.check_rendered(channel, REPO, staged)


def test_check_rendered_names_three_missing_files_and_both_counts(channel: Path, tmp_path: Path) -> None:
    write_repo(channel, REPO, [ALPHA])
    (tmp_path / ALPHA.filename).write_bytes(ALPHA.content)
    missing = [Pkg(name=f"gone{i}").filename for i in range(4)]
    expected = {name: tmp_path / name for name in [ALPHA.filename, *missing]}

    with pytest.raises(FeedMergeError) as info:
        feed_merge.check_rendered(channel, REPO, expected)

    message = str(info.value)
    assert "1 of 5" in message
    assert all(name in message for name in missing[:3])
    assert missing[3] not in message


def test_a_dangling_link_does_not_pass(channel: Path, tmp_path: Path) -> None:
    staged_dir = tmp_path / "staged"
    expected = feed_merge.carry_over({BETA.filename: tmp_path / "gone.rpm"}, staged_dir)
    write_repo(channel, REPO, [ALPHA])

    with pytest.raises(FeedMergeError):
        feed_merge.check_rendered(channel, REPO, expected)


def test_a_listed_package_behind_a_dangling_link_does_not_pass(channel: Path, tmp_path: Path) -> None:
    expected = feed_merge.carry_over({ALPHA.filename: tmp_path / "gone.rpm"}, tmp_path / "staged")
    write_repo(channel, REPO, [ALPHA])

    with pytest.raises(FeedMergeError):
        feed_merge.check_rendered(channel, REPO, expected)


def test_a_listed_package_without_a_pool_file_does_not_pass(channel: Path, staged: dict[str, Path]) -> None:
    write_repo(channel, REPO, [ALPHA, Pkg(name="beta", version="2.0", content=BETA.content, store=False)])

    with pytest.raises(FeedMergeError):
        feed_merge.check_rendered(channel, REPO, staged)


def _pool_file(channel: Path, name: str) -> Path:
    return next((channel / "_pkgs").rglob(name))


def test_a_short_pool_file_is_replaced_by_the_staged_file(channel: Path, staged: dict[str, Path]) -> None:
    write_repo(channel, REPO, [ALPHA, BETA])
    short = _pool_file(channel, BETA.filename)
    short.write_bytes(BETA.content[:4])
    staged[BETA.filename].chmod(0o644)

    feed_merge.check_rendered(channel, REPO, staged)

    assert short.read_bytes() == BETA.content
    assert short.stat().st_mode & 0o777 == 0o644
    assert list(short.parent.iterdir()) == [short]


def test_a_failed_repair_leaves_no_temporary_file(
    channel: Path, staged: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    write_repo(channel, REPO, [ALPHA, BETA])
    short = _pool_file(channel, BETA.filename)
    short.write_bytes(BETA.content[:4])

    def fail(*_args: object, **_kwargs: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(shutil, "copy2", fail)

    with pytest.raises(FeedMergeError):
        feed_merge.check_rendered(channel, REPO, staged)
    assert list(short.parent.iterdir()) == [short]


# create_empty_repository


def test_create_empty_repository_replaces_the_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(feed_selfcontained, "_run_createrepo", fake_createrepo)
    repo_dir = tmp_path / "ma-ext"
    repo_dir.mkdir()
    (repo_dir / "stale").write_text("x")

    feed_merge.create_empty_repository(repo_dir)

    assert primary_entries(repo_dir, "ma-ext") == []
    assert [p.name for p in repo_dir.iterdir()] == ["repodata"]


def test_create_empty_repository_reports_a_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: object) -> None:
        raise OSError(2, "No such file or directory: 'createrepo_c'")

    monkeypatch.setattr(feed_selfcontained, "_run_createrepo", fail)

    with pytest.raises(FeedMergeError):
        feed_merge.create_empty_repository(tmp_path / "ma-ext")
