"""The stand-ins of ``tests/_feed_sync_fakes.py`` behave like the tools they replace."""

from __future__ import annotations

import hashlib
import subprocess
from typing import TYPE_CHECKING

import pytest

from bakar.feed import selfcontained as feed_selfcontained
from bakar.feed.compose_source import primary_entries
from tests import _feed_sync_fakes as fakes

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

_SUBPATH = "target/m1"


@pytest.fixture
def scripts(monkeypatch: pytest.MonkeyPatch) -> fakes.FakeScripts:
    return fakes.install(monkeypatch)


def _render(staged: Path, channel: Path, subpath: str = _SUBPATH) -> None:
    subprocess.run(
        [
            "/x/render-pool-local.py",
            "--staged",
            str(staged),
            "--channel-root",
            str(channel),
            "--subpath",
            subpath,
        ],
        check=True,
    )


def _pool_file(channel: Path, rpm: Path) -> Path:
    digest = hashlib.sha256(rpm.read_bytes()).hexdigest()
    return channel / "_pkgs" / digest[:2] / f"{digest}.rpm"


def _hrefs(repo: Path) -> list[str]:
    return [entry.href for entry in primary_entries(repo, repo.name)]


def _primaries(repo: Path) -> set[str]:
    return {p.name for p in (repo / "repodata").glob("*-primary.xml.gz")}


def test_stage_copies_mapped_directories_and_never_deletes(tmp_path: Path, scripts: fakes.FakeScripts) -> None:
    deploy, stage = tmp_path / "deploy", tmp_path / "stage"
    fakes.make_rpm(deploy / "noarch", "alpha")
    (deploy / "avocado-repo.map").write_text(
        "noarch=$releasever/target/m1\ngone=$releasever/sdk/all\nrepo=$releasever/target/m1\n"
    )
    target = stage / "2024/edge/target/m1"
    fakes.make_rpm(target, "older")
    (target / "alpha-1.0-r0.noarch.rpm").write_bytes(b"stale")
    argv = ["/x/repo-stage-rpms.sh", str(deploy), str(stage), "2024/edge"]

    subprocess.run(argv, check=True)

    assert sorted(p.name for p in target.iterdir()) == ["alpha-1.0-r0.noarch.rpm", "older-1.0-r0.noarch.rpm"]
    assert (target / "alpha-1.0-r0.noarch.rpm").read_bytes() != b"stale"
    assert not (stage / "2024/edge/sdk").exists()
    assert scripts.calls == [argv]


def test_render_pools_the_packages_and_writes_a_readable_listing(tmp_path: Path, scripts: fakes.FakeScripts) -> None:
    staged, channel = tmp_path / "staged", tmp_path / "channel"
    rpm = fakes.make_rpm(staged / "noarch", "alpha-tools", version="2.1", release="r3", arch="cortexa57")

    _render(staged, channel)

    assert fakes.listed(channel / _SUBPATH) == ["alpha-tools-2.1-r3.cortexa57.rpm"]
    pooled = _pool_file(channel, rpm)
    assert pooled.read_bytes() == rpm.read_bytes()
    (entry,) = _hrefs(channel / _SUBPATH)
    assert entry == f"../../_pkgs/{pooled.parent.name}/{pooled.name}"
    (primary,) = _primaries(channel / _SUBPATH)
    body = (channel / _SUBPATH / "repodata" / primary).read_bytes()
    assert primary == f"{hashlib.sha256(body).hexdigest()}-primary.xml.gz"


def test_second_render_keeps_the_first_primary_and_rewrites_repomd_in_place(
    tmp_path: Path, scripts: fakes.FakeScripts
) -> None:
    staged, channel = tmp_path / "staged", tmp_path / "channel"
    fakes.make_rpm(staged, "alpha")
    _render(staged, channel)
    first = _primaries(channel / _SUBPATH)
    inode = (channel / _SUBPATH / "repodata/repomd.xml").stat().st_ino

    fakes.make_rpm(staged, "beta")
    _render(staged, channel)

    assert first < _primaries(channel / _SUBPATH)
    assert (channel / _SUBPATH / "repodata/repomd.xml").stat().st_ino == inode
    assert fakes.listed(channel / _SUBPATH) == ["alpha-1.0-r0.noarch.rpm", "beta-1.0-r0.noarch.rpm"]


def test_render_skips_a_dead_link_and_follows_a_live_one(tmp_path: Path, scripts: fakes.FakeScripts) -> None:
    staged, channel = tmp_path / "staged", tmp_path / "channel"
    staged.mkdir()
    real = fakes.make_rpm(tmp_path / "elsewhere", "alpha")
    (staged / real.name).symlink_to(real)
    (staged / "gone-1.0-r0.noarch.rpm").symlink_to(tmp_path / "nowhere")

    _render(staged, channel)

    assert fakes.listed(channel / _SUBPATH) == [real.name]
    assert not _pool_file(channel, real).is_symlink()


def test_render_refuses_a_missing_tree_and_ignores_one_without_packages(
    tmp_path: Path, scripts: fakes.FakeScripts
) -> None:
    channel = tmp_path / "channel"
    with pytest.raises(subprocess.CalledProcessError):
        _render(tmp_path / "missing", channel)
    (tmp_path / "empty").mkdir()
    _render(tmp_path / "empty", channel)
    assert not channel.exists()


def test_fail_on_fails_that_call_and_short_pool_leaves_a_short_new_file(
    tmp_path: Path, scripts: fakes.FakeScripts
) -> None:
    staged, channel = tmp_path / "staged", tmp_path / "channel"
    old = fakes.make_rpm(staged, "alpha")
    _render(staged, channel)
    new = fakes.make_rpm(staged, "beta", content=b"0123456789")
    seen: list[tuple[str, Path]] = []
    scripts.before_render = lambda subpath, tree: seen.append((subpath, tree))
    scripts.fail_on, scripts.short_pool = 2, True

    with pytest.raises(subprocess.CalledProcessError):
        _render(staged, channel)

    assert _pool_file(channel, new).read_bytes() == b"01234"
    assert _pool_file(channel, old).read_bytes() == old.read_bytes()
    assert seen == [(_SUBPATH, staged)]
    assert fakes.listed(channel / _SUBPATH) == [old.name]


def test_fail_on_without_short_pool_leaves_the_pool_alone(tmp_path: Path, scripts: fakes.FakeScripts) -> None:
    fakes.make_rpm(tmp_path / "staged", "alpha")
    scripts.fail_on = 1
    with pytest.raises(subprocess.CalledProcessError):
        _render(tmp_path / "staged", tmp_path / "channel")
    assert not (tmp_path / "channel").exists()


def test_createrepo_c_lists_the_files_below_the_directory(tmp_path: Path, scripts: fakes.FakeScripts) -> None:
    repo = tmp_path / "repo"
    fakes.make_rpm(repo / "noarch", "alpha")
    (repo / "gone-1.0-r0.noarch.rpm").symlink_to(tmp_path / "nowhere")

    subprocess.run(["createrepo_c", "--general-compress-type", "gz", str(repo)], check=True)

    assert _hrefs(repo) == ["noarch/alpha-1.0-r0.noarch.rpm"]


def test_install_replaces_the_popen_createrepo(tmp_path: Path, scripts: fakes.FakeScripts) -> None:
    source = fakes.make_rpm(tmp_path / "src", "alpha")
    fakes.make_rpm(tmp_path / "src", "unlisted")

    feed_selfcontained.write_repository(tmp_path / "repo", {source.name: source})

    assert fakes.listed(tmp_path / "repo") == [source.name]
    assert scripts.calls == []


def test_an_unknown_program_is_refused(scripts: fakes.FakeScripts) -> None:
    with pytest.raises(AssertionError):
        subprocess.run(["git", "status"], check=True)
