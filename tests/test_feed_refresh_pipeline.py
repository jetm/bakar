"""Refresh pipeline: build, filtered publish, delta replacement and the manifests."""

from __future__ import annotations

import contextlib
import ctypes
import dataclasses
import errno
import json
import os
import re
import shutil
import signal
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from bakar import feed, layers
from bakar.commands import _feed_refresh as refresh
from bakar.commands.bitbake import RecipeFiles
from bakar.feed import delta as feed_delta
from bakar.feed import refresh as feed_refresh
from bakar.feed import refresh_recipes as feed_refresh_recipes
from tests._feed_world import HASH, World, make_world
from tests._feed_world import make_rpm as _make_rpm

if TYPE_CHECKING:
    from collections.abc import Generator

pytestmark = pytest.mark.unit


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return make_world(tmp_path, monkeypatch)


def _delta_rpms(w: World) -> list[str]:
    chan = feed.channel_root(w.req.delta_root, release="2026", channel="edge")
    return sorted(p.name for p in chan.rglob("*.rpm"))


def _with(w: World, **over: Any) -> feed_refresh.RefreshRequest:
    import dataclasses

    return dataclasses.replace(w.req, **over)


def test_second_refresh_leaves_no_stale_packages(world: World) -> None:
    world.recipe("htop")
    world.recipe("nano")
    world.run(_with(world, recipes=("htop", "nano")))
    assert _delta_rpms(world) == ["htop-1.0-r0.1.core2_64.rpm", "nano-1.0-r0.1.core2_64.rpm"]

    world.run(_with(world, recipes=("htop",)))

    assert _delta_rpms(world) == ["htop-1.0-r0.1.core2_64.rpm"]


def test_only_named_recipes_are_staged(world: World) -> None:
    world.recipe("htop")
    _make_rpm(world.deploy, "core2_64", "bash", mtime=2_000_000)

    world.run()

    assert world.view_files == ["core2_64/htop-1.0-r0.1.core2_64.rpm"]
    assert world.build_calls == [["avocado-distro"]]
    assert world.feed_selections[0].names == ("htop",)  # ty: ignore[missing-attribute]


def test_renamed_package_is_selected_by_its_rpm_name(world: World) -> None:
    world.recipe("glibc", {"glibc": "libc6", "glibc-dev": "libc6-dev"})

    world.run(_with(world, recipes=("glibc",)))

    assert _delta_rpms(world) == ["libc6-1.0-r0.1.core2_64.rpm", "libc6-dev-1.0-r0.1.core2_64.rpm"]


def test_no_recipe_builds_nothing(world: World) -> None:
    with pytest.raises(feed_refresh.RefreshFailedError, match="at least one recipe"):
        world.run(_with(world, recipes=()))
    assert world.build_calls == []


def test_unknown_recipe_fails_before_build_and_names_it(world: World) -> None:
    world.recipe("htop")
    with pytest.raises(feed_refresh.RefreshFailedError, match="nosuch"):
        refresh.run_refresh(
            _with(world, recipes=("htop", "nosuch")),
            builder=world.builder,
        )
    assert world.build_calls == []
    assert not world.req.delta_root.exists()


def test_find_recipes_matches_exact_and_versioned_names(tmp_path: Path) -> None:
    rdir = tmp_path / "ws" / "layers" / "meta-oe" / "recipes-support" / "htop"
    rdir.mkdir(parents=True)
    (rdir / "htop_3.5.0.bb").write_text("")
    (tmp_path / "ws" / "layers" / "meta-oe" / "recipes-support" / "nano.bb").write_text("")
    cfg = SimpleNamespace(workspace=tmp_path / "ws", bsp_root=tmp_path / "ws")
    # SimpleNamespace stands in for BuildConfig.
    assert feed_refresh_recipes.find_recipes(cfg, "htop")  # ty: ignore[invalid-argument-type]
    assert feed_refresh_recipes.find_recipes(cfg, "nano")  # ty: ignore[invalid-argument-type]
    assert feed_refresh_recipes.find_recipes(cfg, "ht") == []  # ty: ignore[invalid-argument-type]
    assert feed_refresh_recipes.find_recipes(cfg, "bash") == []  # ty: ignore[invalid-argument-type]


def test_failed_build_keeps_previous_delta(world: World) -> None:
    world.recipe("htop")
    world.run()
    before = _delta_rpms(world)
    world.build_exit = 2
    with pytest.raises(feed_refresh.RefreshFailedError, match="build failed"):
        world.run()
    assert _delta_rpms(world) == before


def test_guard_refusal_happens_before_build(world: World) -> None:
    world.recipe("htop")
    with pytest.raises(feed_refresh.RefreshRefusedError, match="synced feed root"):
        world.run(_with(world, delta_root=world.feed_root))
    assert world.build_calls == []


def test_default_publish_is_head_only_and_snapshot_option_mints(world: World) -> None:
    world.recipe("htop")
    assert world.run().sync["snapshot"] is None
    assert world.head_only is True
    result = world.run(_with(world, snapshot=True))
    assert result.sync["snapshot"] == "snap-x"
    assert world.head_only is False


def test_manifests_record_entry_and_base(world: World) -> None:
    world.recipe("htop")
    world.stamp("htop")

    result = world.run()

    chan = result.channel_dir
    delta = json.loads((chan / feed_delta.DELTA_NAME).read_text())
    assert delta["base"] == {"release": "2026", "channel": "edge", "snapshot_id": "snap-1"}
    assert delta["built_recipes"] == ["htop"]
    assert delta["bakar_run_id"] == "run-1"
    assert delta["delta_path"] == str(chan)
    (entry,) = json.loads((chan / feed_delta.RECIPE_MAP_NAME).read_text())["entries"]
    assert entry["recipe"] == "htop"
    assert entry["packages"] == ["htop"]
    assert (entry["pv"], entry["pr"], entry["epoch"]) == ("1.0", "r0.1", 0)
    assert (entry["layer"], entry["layer_commit"]) == ("meta-oe", "abc123def456")
    assert entry["machine"] == "qemux86-64"
    assert entry["release"] == "2026"
    assert entry["task_hash"] == HASH


def test_unreadable_task_hash_is_null(world: World) -> None:
    world.recipe("htop")
    (entry,) = world.run().entries
    assert entry.task_hash is None


def test_missing_packages_for_a_recipe_refuses_and_keeps_delta(world: World) -> None:
    world.recipe("htop")
    world.run()
    before = _delta_rpms(world)
    ghost_dir = world.workspace / "sources" / "meta-oe" / "recipes" / "ghost"
    ghost_dir.mkdir(parents=True)
    (ghost_dir / "ghost_1.0.bb").write_text("")
    with pytest.raises(feed_refresh.RefreshFailedError, match="no packages for ghost"):
        world.run(_with(world, recipes=("htop", "ghost")))
    assert _delta_rpms(world) == before


def test_stale_map_against_preexisting_packages_refuses_before_wipe(world: World) -> None:
    world.recipe("htop")
    world.run()
    before = _delta_rpms(world)
    # A package from an earlier build is newer than the map.
    _make_rpm(world.deploy, "core2_64", "older-build", mtime=4_000_000)
    with pytest.raises(feed_refresh.RefreshFailedError, match=r"avocado-repo\.map"):
        world.run()
    assert _delta_rpms(world) == before


def test_non_utf8_repo_map_is_a_refresh_failure(world: World) -> None:
    world.recipe("htop")
    world.run()
    before = _delta_files(world)
    (world.deploy / "avocado-repo.map").write_bytes(b"core2_64 \xff\n")
    with pytest.raises(feed_refresh.RefreshFailedError, match=r"avocado-repo\.map") as info:
        world.run()
    assert "previous delta is untouched" in str(info.value)
    assert _delta_files(world) == before


def test_map_older_than_own_packages_is_not_stale(world: World) -> None:
    """Spike 1.2: a leaf build never rewrites the map, so it predates the recipe's own rpms."""
    world.recipe("htop")
    os.utime(world.deploy / "avocado-repo.map", (1_000_000, 1_000_000))
    world.run()
    assert _delta_rpms(world) == ["htop-1.0-r0.1.core2_64.rpm"]


def test_lock_is_released_after_a_refresh(world: World) -> None:
    world.recipe("htop")
    world.run()
    world.run()


def test_build_guard_and_reads_use_one_workspace_for_a_meta_avocado_cfg(world: World) -> None:
    """bsp_root is ``<ws>/build-<stem>``; the build, the guard and the reads must not use it as the workspace."""
    world.recipe("htop")

    world.run()

    assert world.cfg.bsp_root != world.workspace
    assert world.build_workspaces == [world.workspace]
    assert set(world.guard_workspaces) == {world.workspace}
    # The delta was read from the cfg's own tmpdir, the one that build wrote.
    assert _delta_rpms(world) == ["htop-1.0-r0.1.core2_64.rpm"]


def test_find_recipes_follows_a_symlinked_layer_and_skips_tmp(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    real = tmp_path / "elsewhere" / "meta-avocado"
    (real / "recipes-x" / "foo").mkdir(parents=True)
    (real / "recipes-x" / "foo" / "foo_1.0.bb").write_text("")
    (ws / "sources").mkdir(parents=True)
    (ws / "sources" / "meta-avocado").symlink_to(real)
    build = ws / "build-qemux86-64"
    (build / "tmp" / "work").mkdir(parents=True)
    (build / "tmp" / "work" / "inside-tmp.bb").write_text("")
    cfg = SimpleNamespace(workspace=ws, bsp_root=build)

    # SimpleNamespace stands in for BuildConfig.
    found = feed_refresh_recipes.find_recipes(cfg, "foo")[0]  # ty: ignore[invalid-argument-type]

    assert found.layer == "meta-avocado"
    assert found.path.name == "foo_1.0.bb"
    # SimpleNamespace stands in for BuildConfig.
    assert feed_refresh_recipes.find_recipes(cfg, "inside-tmp") == []  # ty: ignore[invalid-argument-type]


def test_layer_and_srcrev_come_from_the_recipe_file_not_pkgdata(world: World) -> None:
    world.recipe("htop", version="3.5.0+git0+0123abcd")
    (entry,) = world.run().entries
    assert (entry.layer, entry.layer_commit) == ("meta-oe", "abc123def456")
    assert entry.srcrev == "0123abcd"


def test_srcrev_is_none_for_a_release_version(world: World) -> None:
    world.recipe("htop")
    (entry,) = world.run().entries
    assert entry.srcrev is None


def test_layer_commit_is_null_when_git_and_the_collector_cannot_answer(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.recipe("htop")
    monkeypatch.setattr(layers, "collect_layer_hashes", lambda _cfg: [])
    (entry,) = world.run().entries
    assert (entry.layer, entry.layer_commit) == ("meta-oe", None)
    (written,) = json.loads(
        (
            feed.channel_root(world.req.delta_root, release="2026", channel="edge") / feed_delta.RECIPE_MAP_NAME
        ).read_text()
    )["entries"]
    assert (written["layer"], written["layer_commit"]) == ("meta-oe", None)


def _delta_files(w: World) -> dict[str, bytes]:
    chan = feed.channel_root(w.req.delta_root, release="2026", channel="edge")
    return {str(p.relative_to(chan)): p.read_bytes() for p in sorted(chan.rglob("*")) if p.is_file()}


def test_failed_publish_keeps_the_previous_delta_whole(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    world.recipe("htop")
    world.run()
    before = _delta_files(world)
    assert feed_delta.DELTA_NAME in before

    def boom(*_a: Any, **_k: Any) -> dict:
        raise subprocess.CalledProcessError(1, "repo-stage-rpms.sh")

    monkeypatch.setattr(refresh.feed, "sync", boom)
    with pytest.raises(subprocess.CalledProcessError):
        world.run()

    assert _delta_files(world) == before
    assert not list(world.tmp.glob("delta*.new")), "the half-built sibling is removed"


def test_published_but_unrecordable_refresh_never_replaces_the_delta(world: World) -> None:
    """Two packages of one recipe at different versions: refused before the delta is touched."""
    world.recipe("htop", {"htop": "htop", "htop-doc": "htop-doc"})
    world.run()
    before = _delta_files(world)
    # htop-doc moves on, htop does not: the recipe's files now disagree.
    _make_rpm(world.deploy, "core2_64", "htop-doc", version="2.0", mtime=2_000_000)

    with pytest.raises(feed_refresh.RefreshFailedError, match="disagree"):
        world.run()

    assert _delta_files(world) == before


def test_pr_bump_publishes_only_the_newest_build_of_a_package(world: World) -> None:
    world.recipe("htop")
    _make_rpm(world.deploy, "core2_64", "htop", release="r1.1", mtime=2_000_000)
    _make_rpm(world.deploy, "core2_64", "htop", release="r0.9", mtime=2_000_000)

    result = world.run()

    assert world.view_files == ["core2_64/htop-1.0-r1.1.core2_64.rpm"]
    assert _delta_rpms(world) == ["htop-1.0-r1.1.core2_64.rpm"]
    (entry,) = result.entries
    assert (entry.pv, entry.pr) == ("1.0", "r1.1")


def test_release_comparison_is_numeric_per_segment(world: World) -> None:
    world.recipe("htop")
    _make_rpm(world.deploy, "core2_64", "htop", release="r10.1", mtime=2_000_000)

    world.run()

    assert _delta_rpms(world) == ["htop-1.0-r10.1.core2_64.rpm"]


def test_dependency_rebuilt_in_this_run_does_not_make_the_map_stale(world: World) -> None:
    """A runtime dependency rebuilt by this build is newer than the map; it was not stale before."""
    world.recipe("htop")
    # () -> Path is passed where () -> None is declared.
    world.during_build.append(lambda: _make_rpm(world.deploy, "core2_64", "libncurses", mtime=4_000_000))  # ty: ignore[invalid-argument-type]

    world.run()

    assert _delta_rpms(world) == ["htop-1.0-r0.1.core2_64.rpm"]


def test_dependency_rewritten_in_this_run_is_not_counted_either(world: World) -> None:
    world.recipe("htop")
    _make_rpm(world.deploy, "core2_64", "libncurses", mtime=1_000_000)
    # () -> Path is passed where () -> None is declared.
    world.during_build.append(lambda: _make_rpm(world.deploy, "core2_64", "libncurses", mtime=4_000_000))  # ty: ignore[invalid-argument-type]

    world.run()

    assert _delta_rpms(world) == ["htop-1.0-r0.1.core2_64.rpm"]


def _git(repo: Path, *args: str) -> str:
    import subprocess

    done = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def _real_shape_workspace(tmp_path: Path) -> SimpleNamespace:
    """Layers are siblings of the build directory and named by ``${TOPDIR}/../../`` tokens."""
    ws = tmp_path / "peridio-wrynose"
    build = ws / "build-qemux86-64-wrynose" / "build"
    (build / "conf").mkdir(parents=True)
    oe = ws / "meta-openembedded"
    (oe / "meta-oe" / "recipes-support" / "htop").mkdir(parents=True)
    (oe / "meta-oe" / "recipes-support" / "htop" / "htop_3.5.0.bb").write_text("")
    (oe / "meta-oe" / "tmp" / "work").mkdir(parents=True)
    (oe / "meta-oe" / "tmp" / "work" / "stray.bb").write_text("")
    avocado = ws / ".bakar" / "worktrees" / "wrynose" / "meta-avocado"
    (avocado / "meta-avocado" / "recipes-x" / "foo").mkdir(parents=True)
    (avocado / "meta-avocado" / "recipes-x" / "foo" / "foo.bb").write_text("")
    for repo in (oe, avocado):
        _git(repo, "init", "-q")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "x")
    (ws / "meta-atmel").mkdir()  # a layer with no recipes
    (build / "conf" / "bblayers.conf").write_text(
        'BBLAYERS ?= " \\\n'
        "    ${TOPDIR}/../../meta-atmel \\\n"
        "    ${TOPDIR}/../../.bakar/worktrees/wrynose/meta-avocado/meta-avocado \\\n"
        "    ${TOPDIR}/../../meta-openembedded/meta-oe \\\n"
        '    ${TOPDIR}/../../meta-gone \\\n"\n'
    )
    return SimpleNamespace(
        workspace=ws,
        bsp_root=ws / "build-qemux86-64-wrynose",
        bblayers_conf=build / "conf" / "bblayers.conf",
    )


def test_find_recipes_reads_layers_from_bblayers_conf(tmp_path: Path) -> None:
    cfg = _real_shape_workspace(tmp_path)

    # SimpleNamespace stands in for BuildConfig.
    found = feed_refresh_recipes.find_recipes(cfg, "htop")[0]  # ty: ignore[invalid-argument-type]
    assert found.layer == "meta-oe"  # the layer directory; the map records the repository
    assert found.path == cfg.workspace.resolve() / "meta-openembedded/meta-oe/recipes-support/htop/htop_3.5.0.bb"
    assert found.repo_path == (cfg.workspace / "meta-openembedded").resolve()
    # SimpleNamespace stands in for BuildConfig.
    foo = feed_refresh_recipes.find_recipes(cfg, "foo")[0]  # ty: ignore[invalid-argument-type]
    assert foo.layer == "meta-avocado"
    assert foo.repo_path.name == "meta-avocado"
    assert foo.repo_path.parent.name == "wrynose"
    # SimpleNamespace stands in for BuildConfig.
    assert feed_refresh_recipes.find_recipes(cfg, "stray") == []  # ty: ignore[invalid-argument-type]
    assert feed_refresh_recipes.find_recipes(cfg, "bash") == []  # ty: ignore[invalid-argument-type]


def test_layer_commit_is_the_layer_repository_head(tmp_path: Path) -> None:
    cfg = _real_shape_workspace(tmp_path)
    # SimpleNamespace stands in for BuildConfig.
    found = feed_refresh_recipes.find_recipes(cfg, "htop")[0]  # ty: ignore[invalid-argument-type]

    commit = refresh._layer_commit(found, [])

    assert commit == _git(cfg.workspace / "meta-openembedded", "rev-parse", "--short", "HEAD")
    assert commit != ""


def test_unknown_recipe_with_no_bblayers_conf_names_the_unbuilt_directory(world: World) -> None:
    world.cfg.bblayers_conf = world.workspace / "build-x" / "build" / "conf" / "bblayers.conf"

    with pytest.raises(
        feed_refresh.RefreshFailedError, match=r"bblayers\.conf does not exist.*BAKAR_WORKTREE_BUILD_DIR"
    ):
        refresh.run_refresh(world.req, builder=world.builder, locate_recipe=lambda _c, _r: [])

    assert world.build_calls == []


def test_delta_repositories_are_self_contained_after_a_refresh(world: World) -> None:
    world.recipe("htop")

    result = world.run()

    repo = result.channel_dir / "target" / "qemux86-64"
    assert not (result.channel_dir / "_pkgs").exists(), "no pool outside the repository directories"
    assert not (repo / "repodata" / "pooled-primary.xml.gz").exists(), "the pooled metadata is replaced"
    # Rendered in the fresh sibling, then swapped into place.
    assert [c.relative_to(world.req.delta_root.with_name("delta.new")) for c in world.createrepo_calls] == [
        repo.relative_to(world.req.delta_root)
    ]
    primary = (repo / "repodata" / "primary.xml").read_text()
    hrefs = re.findall(r'href="([^"]+)"', primary)
    assert hrefs == ["core2_64/htop-1.0-r0.1.core2_64.rpm"]
    for href in hrefs:
        assert (repo / href).is_file()
        assert ".." not in href


def test_snapshot_publish_makes_the_snapshot_copy_self_contained_too(world: World) -> None:
    world.recipe("htop")

    result = world.run(_with(world, snapshot=True))

    snap = result.channel_dir / "snapshots" / "snap-x" / "target" / "qemux86-64"
    assert (snap / "core2_64" / "htop-1.0-r0.1.core2_64.rpm").is_file()
    assert any(c.parts[-4:] == ("snapshots", "snap-x", "target", "qemux86-64") for c in world.createrepo_calls)


@pytest.mark.skipif(
    shutil.which("createrepo_c") is None or shutil.which("rpmbuild") is None,
    reason="needs createrepo_c and rpmbuild to build a real repository",
)
def test_real_createrepo_hrefs_resolve_inside_the_repository_directory(tmp_path: Path) -> None:
    import gzip
    import subprocess

    spec = tmp_path / "htop.spec"
    spec.write_text(
        "Name: htop\nVersion: 3.5.0\nRelease: r0.1\nSummary: t\nLicense: MIT\nBuildArch: noarch\n"
        "%description\nt\n%install\nmkdir -p %{buildroot}/usr/share\necho hi > %{buildroot}/usr/share/htop.txt\n"
        "%files\n/usr/share/htop.txt\n"
    )
    subprocess.run(
        ["rpmbuild", "-bb", "--define", f"_topdir {tmp_path}/top", "--define", f"_rpmdir {tmp_path}/out", str(spec)],
        check=True,
        capture_output=True,
    )
    stage = tmp_path / "stage" / "2026" / "edge"
    (stage / "target" / "m" / "noarch").mkdir(parents=True)
    shutil.copy2(next((tmp_path / "out").rglob("*.rpm")), stage / "target" / "m" / "noarch")
    chan = tmp_path / "delta" / "2026" / "edge"
    (chan / "_pkgs").mkdir(parents=True)

    feed_refresh.make_repos_self_contained(chan, stage, {"snapshot": None, "repos": ["target/m"]})

    repo = chan / "target" / "m"
    (primary,) = (repo / "repodata").glob("*primary.xml.gz")
    hrefs = re.findall(r'<location href="([^"]+)"', gzip.decompress(primary.read_bytes()).decode())
    assert hrefs == ["noarch/htop-3.5.0-r0.1.noarch.rpm"]
    assert all((repo / h).resolve().is_relative_to(repo.resolve()) and (repo / h).is_file() for h in hrefs)
    assert not (chan / "_pkgs").exists()


def test_recipe_map_machine_is_the_target_slug_of_the_published_directory(world: World) -> None:
    world.recipe("htop")
    assert world.cfg.machine == "avocado-qemux86-64"

    result = world.run()

    (entry,) = json.loads((result.channel_dir / feed_delta.RECIPE_MAP_NAME).read_text())["entries"]
    target_dirs = [p.name for p in (result.channel_dir / "target").iterdir() if p.is_dir()]
    assert target_dirs == ["qemux86-64"]
    assert entry["machine"] == target_dirs[0]


@pytest.mark.parametrize(
    ("machine", "repos", "expected"),
    [
        ("avocado-qemux86-64", ["target/qemux86-64"], "qemux86-64"),
        ("avocado-qemux86-64", ["target/raspberrypi5", "target/qemux86-64"], "qemux86-64"),
        ("qemux86-64", ["target/qemux86-64"], "qemux86-64"),
        ("avocado-qemux86-64", [], "avocado-qemux86-64"),
    ],
)
def test_target_slug_comes_from_the_repo_map(tmp_path: Path, machine: str, repos: list[str], expected: str) -> None:
    deploy = tmp_path / "rpm"
    deploy.mkdir()
    (deploy / "avocado-repo.map").write_text("".join(f"repo=$releasever/{r}\n" for r in repos))
    assert feed_refresh_recipes.target_slug(machine, deploy) == expected
    assert feed_refresh_recipes.target_slug(machine, tmp_path / "no-map") == machine


def test_entry_layer_is_the_layer_repository_name_not_the_layer_directory(world: World) -> None:
    world.recipe("htop")
    repo = world.workspace / "meta-openembedded"
    loc = feed_refresh_recipes.RecipeLocation(path=repo / "meta-oe" / "htop_1.0.bb", layer="meta-oe", repo_path=repo)

    (entry,) = refresh.run_refresh(
        world.req,
        builder=world.builder,
        locate_recipe=lambda _c, _r: [loc],
    ).entries

    assert loc.layer == "meta-oe"
    assert entry.layer == "meta-openembedded"


def _mirror_marker_during_build(w: World, root: Path) -> None:
    chan = feed.channel_root(root, release="2026", channel="edge") / "target" / "qemux86-64"

    def plant() -> None:
        chan.mkdir(parents=True, exist_ok=True)
        (chan / feed.MIRROR_MARKER).write_text("{}")

    w.during_build.append(plant)


@pytest.mark.parametrize("which", ["delta_root", "work_root"])
def test_mirror_aimed_at_the_channel_during_the_build_is_not_wiped(world: World, which: str) -> None:
    world.recipe("htop")
    _mirror_marker_during_build(world, getattr(world.req, which))

    with pytest.raises(feed_refresh.RefreshRefusedError, match="mirror"):
        world.run()

    marker = (
        feed.channel_root(getattr(world.req, which), release="2026", channel="edge")
        / "target"
        / "qemux86-64"
        / feed.MIRROR_MARKER
    )
    assert marker.is_file()


def test_target_only_recipe_leaves_no_sdk_directory(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.recipe("htop")
    real_sync = refresh.feed.sync

    def sync_with_sdk(cfg: object, **kw: Any) -> dict:
        # Heterogeneous dict splatted into a typed call.
        result = real_sync(cfg, **kw)  # ty: ignore[invalid-argument-type]
        chan = Path(str(result["channel_root"]))
        (chan / "sdk" / "qemux86-64" / "repodata").mkdir(parents=True)
        (chan / "sdk" / "qemux86-64" / "repodata" / "pooled-primary.xml.gz").write_bytes(b"pooled")
        return {**result, "repos": [*cast("list[str]", result["repos"]), "sdk/qemux86-64"]}

    monkeypatch.setattr(refresh.feed, "sync", sync_with_sdk)

    result = world.run()

    assert not (result.channel_dir / "sdk").exists()
    assert result.sync["repos"] == ["target/qemux86-64"]
    assert (result.channel_dir / "target" / "qemux86-64" / "core2_64" / "htop-1.0-r0.1.core2_64.rpm").is_file()


def _two_layer_loc(world: World) -> list[feed_refresh_recipes.RecipeLocation]:
    out = []
    for name in ("meta-first", "meta-second"):
        repo = world.workspace / name
        (repo / "recipes").mkdir(parents=True, exist_ok=True)
        out.append(
            feed_refresh_recipes.RecipeLocation(path=repo / "recipes" / "htop_1.0.bb", layer=name, repo_path=repo)
        )
    return out


def test_recipe_in_several_layers_records_the_first_and_warns_naming_all(world: World) -> None:
    world.recipe("htop")
    locs = _two_layer_loc(world)

    result = refresh.run_refresh(
        world.req,
        builder=world.builder,
        locate_recipe=lambda _c, _r: locs,
        resolve_provider=lambda *_: None,
    )

    (entry,) = result.entries
    assert entry.layer == "meta-first"
    (warning,) = result.warnings
    assert "htop" in warning
    assert "meta-first" in warning
    assert "meta-second" in warning


def test_recipe_in_several_layers_writes_a_null_layer_commit(world: World) -> None:
    # pkgdata carries no recipe path (PKGDATA_VARS has no FILE_DIRNAME), so the
    # providing layer cannot be told apart and no commit is guessed.
    world.recipe("htop")
    locs = _two_layer_loc(world)

    result = refresh.run_refresh(
        world.req,
        builder=world.builder,
        locate_recipe=lambda _c, _r: locs,
        resolve_provider=lambda *_: None,
    )

    (entry,) = result.entries
    assert (entry.layer, entry.layer_commit) == ("meta-first", None)
    assert "layer_commit" in result.warnings[0]


def test_layers_of_one_repository_share_its_known_commit(world: World) -> None:
    world.recipe("htop")
    repo = world.workspace / "meta-oe"
    (repo / "recipes").mkdir(parents=True, exist_ok=True)
    locs = [
        feed_refresh_recipes.RecipeLocation(path=repo / "recipes" / "htop_1.0.bb", layer=name, repo_path=repo)
        for name in ("meta-oe", "meta-python")
    ]

    result = refresh.run_refresh(
        world.req,
        builder=world.builder,
        locate_recipe=lambda _c, _r: locs,
        resolve_provider=lambda *_: None,
    )

    (entry,) = result.entries
    assert (entry.layer, entry.layer_commit) == ("meta-oe", "abc123def456")
    (warning,) = result.warnings
    assert "meta-oe" in warning
    assert "meta-python" in warning


def test_warning_names_the_repository_it_writes(world: World) -> None:
    world.recipe("htop")
    repo = world.workspace / "meta-openembedded"
    other = world.workspace / "meta-other"
    for r in (repo, other):
        (r / "recipes").mkdir(parents=True, exist_ok=True)
    locs = [
        feed_refresh_recipes.RecipeLocation(path=repo / "recipes" / "htop_1.0.bb", layer="meta-oe", repo_path=repo),
        feed_refresh_recipes.RecipeLocation(
            path=other / "recipes" / "htop_1.0.bb", layer="meta-other", repo_path=other
        ),
    ]

    result = refresh.run_refresh(
        world.req,
        builder=world.builder,
        locate_recipe=lambda _c, _r: locs,
        resolve_provider=lambda *_: None,
    )

    assert "recorded meta-openembedded" in result.warnings[0]


@pytest.mark.parametrize("bad", ["soon", "-1", "nan"])
def test_malformed_lock_timeout_refuses_before_the_build(
    world: World, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    world.recipe("htop")
    monkeypatch.setenv("BAKAR_FEED_LOCK_TIMEOUT", bad)

    with pytest.raises(feed_refresh.RefreshFailedError, match=r"BAKAR_FEED_LOCK_TIMEOUT.*nothing was built"):
        world.run()

    assert world.build_calls == []


def test_recipe_in_one_layer_has_no_warning(world: World) -> None:
    world.recipe("htop")
    assert world.run().warnings == ()


def test_unreadable_pkgdata_refuses_and_keeps_the_previous_delta(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.recipe("htop")
    world.run()
    before = _delta_files(world)

    def deny(_path: Path) -> dict[str, str]:
        raise PermissionError("denied")

    monkeypatch.setattr(feed_refresh_recipes, "_read_pkgdata", deny)

    with pytest.raises(feed_refresh.RefreshFailedError, match="previous delta is untouched"):
        world.run()

    assert _delta_files(world) == before


def test_scratch_directory_failure_refuses_and_keeps_the_previous_delta(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.recipe("htop")
    world.run()
    before = _delta_files(world)
    assert before

    def full_disk(**_kw: Any) -> str:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(feed_refresh.tempfile, "mkdtemp", full_disk)

    with pytest.raises(feed_refresh.RefreshFailedError, match="previous delta is untouched"):
        world.run()

    assert _delta_files(world) == before


_HOLDER = (
    "import fcntl, os, sys\n"
    "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT)\n"
    "fcntl.lockf(fd, fcntl.LOCK_EX)\n"
    "print('locked', flush=True)\n"
    "sys.stdin.read()\n"
)


@pytest.mark.parametrize("which", ["delta_root", "work_root"])
def test_refresh_does_not_swap_while_a_mirror_holds_the_root_lock(
    world: World, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    import subprocess
    import sys

    world.recipe("htop")
    world.run()
    before = _delta_files(world)
    monkeypatch.setenv("BAKAR_FEED_LOCK_TIMEOUT", "0")
    root: Path = getattr(world.req, which)
    holders: list[subprocess.Popen[str]] = []

    def hold() -> None:
        proc = subprocess.Popen(
            [sys.executable, "-c", _HOLDER, str(root / ".bakar-feed.lock")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        holders.append(proc)
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "locked"

    world.during_build.append(hold)
    try:
        with pytest.raises(feed_refresh.RefreshFailedError, match="locked by another bakar process"):
            world.run()
    finally:
        for proc in holders:
            assert proc.stdin is not None
            proc.stdin.close()
            proc.wait(timeout=10)

    assert _delta_files(world) == before


def test_locate_runs_once_per_recipe(world: World) -> None:
    world.recipe("htop")
    calls: list[str] = []
    locs = _two_layer_loc(world)[:1]

    def locate(_cfg: object, recipe: str) -> list[feed_refresh_recipes.RecipeLocation]:
        calls.append(recipe)
        return locs

    refresh.run_refresh(world.req, builder=world.builder, locate_recipe=locate)

    assert calls == ["htop"]


def _provider_locs(
    world: World, names: tuple[str, ...] = ("meta-first", "meta-oe")
) -> list[feed_refresh_recipes.RecipeLocation]:
    out = []
    for name in names:
        repo = world.workspace / name
        (repo / "recipes").mkdir(parents=True, exist_ok=True)
        out.append(
            feed_refresh_recipes.RecipeLocation(path=repo / "recipes" / "htop_1.0.bb", layer=name, repo_path=repo)
        )
    return out


def test_provider_resolved_to_the_second_layer_records_its_repository_and_commit(world: World) -> None:
    world.recipe("htop")
    locs = _provider_locs(world)
    seen: list[tuple[object, ...]] = []

    def resolver(cfg: object, kas_yaml: object, recipes: list[str]) -> dict[str, Path | None]:
        seen.append((cfg, kas_yaml, tuple(recipes)))
        return {"htop": locs[1].repo_path / "recipes" / "htop_1.0.bb"}

    result = refresh.run_refresh(
        world.req,
        builder=world.builder,
        locate_recipe=lambda _c, _r: locs,
        resolve_provider=resolver,
    )

    (entry,) = result.entries
    assert (entry.layer, entry.layer_commit) == ("meta-oe", "abc123def456")
    assert seen == [(world.cfg, world.req.kas_yaml, ("htop",))]
    (warning,) = result.warnings
    assert "meta-first" in warning
    assert "meta-oe" in warning


def test_provider_resolved_through_a_symlinked_repository_still_matches(world: World, tmp_path: Path) -> None:
    world.recipe("htop")
    locs = _provider_locs(world)
    link = tmp_path / "link-to-meta-oe"
    link.symlink_to(locs[1].repo_path)
    locs[1] = feed_refresh_recipes.RecipeLocation(path=locs[1].path, layer="meta-oe", repo_path=link)
    real_file = locs[1].repo_path.resolve() / "recipes" / "htop_1.0.bb"

    result = refresh.run_refresh(
        world.req,
        builder=world.builder,
        locate_recipe=lambda _c, _r: locs,
        resolve_provider=lambda *_: {"htop": real_file},
    )

    assert result.entries[0].layer == "link-to-meta-oe"


def test_provider_none_falls_back_to_the_first_layer_and_says_why(world: World) -> None:
    world.recipe("htop")
    locs = _provider_locs(world)

    result = refresh.run_refresh(
        world.req,
        builder=world.builder,
        locate_recipe=lambda _c, _r: locs,
        resolve_provider=lambda *_: None,
    )

    (entry,) = result.entries
    assert (entry.layer, entry.layer_commit) == ("meta-first", None)
    (warning,) = result.warnings
    assert "span several repositories" in warning
    assert "bitbake could not answer which layer built it" in warning


@pytest.mark.parametrize("answer", [{}, {"htop": None}, {"htop": Path("/nowhere/else/htop_1.0.bb")}])
def test_provider_empty_or_unmatched_answer_keeps_todays_fallback(world: World, answer: dict) -> None:
    world.recipe("htop")
    locs = _provider_locs(world)

    result = refresh.run_refresh(
        world.req,
        builder=world.builder,
        locate_recipe=lambda _c, _r: locs,
        resolve_provider=lambda *_: answer,
    )

    (entry,) = result.entries
    assert (entry.layer, entry.layer_commit) == ("meta-first", None)


def test_provider_raising_falls_back_with_a_warning_and_the_refresh_succeeds(world: World) -> None:
    world.recipe("htop")
    locs = _provider_locs(world)

    def boom(*_a: Any) -> dict:
        raise RuntimeError("kas shell exploded")

    result = refresh.run_refresh(
        world.req,
        builder=world.builder,
        locate_recipe=lambda _c, _r: locs,
        resolve_provider=boom,
    )

    (entry,) = result.entries
    assert (entry.layer, entry.layer_commit) == ("meta-first", None)
    assert any("kas shell exploded" in w for w in result.warnings)
    assert result.channel_dir.is_dir()


def test_provider_single_layer_recipe_never_calls_the_resolver(world: World) -> None:
    world.recipe("htop")
    locs = _provider_locs(world, ("meta-oe",))
    calls: list[object] = []

    result = refresh.run_refresh(
        world.req,
        builder=world.builder,
        locate_recipe=lambda _c, _r: locs,
        resolve_provider=lambda *a: calls.append(a) or {},
    )

    assert calls == []
    assert result.warnings == ()


def test_provider_is_asked_once_for_only_the_ambiguous_recipes(world: World) -> None:
    world.recipe("htop")
    world.recipe("nano")
    req = feed_refresh.RefreshRequest(
        # Heterogeneous dict splatted into a typed call.
        **{  # ty: ignore[invalid-argument-type]
            **{f.name: getattr(world.req, f.name) for f in refresh.dataclasses.fields(world.req)},
            "recipes": ("htop", "nano"),
        }
    )
    two = _provider_locs(world)
    one = _provider_locs(world, ("meta-oe",))
    calls: list[tuple[str, ...]] = []

    def resolver(_c: object, _k: object, recipes: list[str]) -> dict:
        calls.append(tuple(recipes))
        return {}

    refresh.run_refresh(
        req,
        builder=world.builder,
        locate_recipe=lambda _c, r: two if r == "htop" else one,
        resolve_provider=resolver,
    )

    assert calls == [("htop",)]


def test_provider_same_repository_candidates_keep_the_known_commit(world: World) -> None:
    world.recipe("htop")
    repo = world.workspace / "meta-oe"
    (repo / "recipes").mkdir(parents=True, exist_ok=True)
    locs = [
        feed_refresh_recipes.RecipeLocation(path=repo / "recipes" / "htop_1.0.bb", layer=name, repo_path=repo)
        for name in ("meta-oe", "meta-python")
    ]

    result = refresh.run_refresh(
        world.req,
        builder=world.builder,
        locate_recipe=lambda _c, _r: locs,
        resolve_provider=lambda *_: None,
    )

    (entry,) = result.entries
    assert (entry.layer, entry.layer_commit) == ("meta-oe", "abc123def456")
    (warning,) = result.warnings
    assert "share one repository" in warning
    assert "bitbake was not asked" in warning
    assert "could not answer" not in warning


def test_same_repository_layers_do_not_trigger_the_bitbake_query(world: World) -> None:
    world.recipe("htop")
    locs = _provider_locs(world)
    repo = locs[0].repo_path
    same_repo = [dataclasses.replace(loc, repo_path=repo) for loc in locs]
    calls: list[list[str]] = []

    def resolver(_c: object, _k: object, recipes: list[str]) -> dict:
        calls.append(recipes)
        return {}

    refresh.run_refresh(
        world.req,
        builder=world.builder,
        locate_recipe=lambda _c, _r: same_repo,
        resolve_provider=resolver,
    )

    assert calls == []


def test_layers_spanning_repositories_trigger_the_bitbake_query(world: World) -> None:
    world.recipe("htop")
    locs = _provider_locs(world)
    calls: list[list[str]] = []

    def resolver(_c: object, _k: object, recipes: list[str]) -> dict:
        calls.append(recipes)
        return {}

    refresh.run_refresh(world.req, builder=world.builder, locate_recipe=lambda _c, _r: locs, resolve_provider=resolver)

    assert calls == [["htop"]]


def test_unresolved_provider_warning_names_the_lookup_run(world: World) -> None:
    world.recipe("htop")
    locs = _provider_locs(world)
    answer = RecipeFiles()
    answer.run_id = "20261112T010203-42"

    result = refresh.run_refresh(
        world.req,
        builder=world.builder,
        locate_recipe=lambda _c, _r: locs,
        resolve_provider=lambda *_: answer,
    )

    (warning,) = result.warnings
    assert "bitbake could not answer" in warning
    assert warning.endswith(
        "; see recipe-files.err in the recipe_files run 20261112T010203-42 (bakar log --run 20261112T010203-42)"
    )


def test_provider_shared_repository_with_unknown_commit_does_not_blame_ambiguity(world: World) -> None:
    world.recipe("htop")
    repo = world.workspace / "meta-unhashed"
    (repo / "recipes").mkdir(parents=True, exist_ok=True)
    locs = [
        feed_refresh_recipes.RecipeLocation(path=repo / "recipes" / "htop_1.0.bb", layer=name, repo_path=repo)
        for name in ("meta-a", "meta-b")
    ]

    result = refresh.run_refresh(
        world.req,
        builder=world.builder,
        locate_recipe=lambda _c, _r: locs,
        resolve_provider=lambda *_: None,
    )

    (entry,) = result.entries
    assert entry.layer_commit is None
    (warning,) = result.warnings
    assert "could not be determined" in warning
    assert "told apart" not in warning
    assert "could not say" not in warning


def test_provider_resolved_repository_without_a_known_commit_does_not_claim_ambiguity(world: World) -> None:
    world.recipe("htop")
    locs = _provider_locs(world, ("meta-first", "meta-unhashed"))

    result = refresh.run_refresh(
        world.req,
        builder=world.builder,
        locate_recipe=lambda _c, _r: locs,
        resolve_provider=lambda *_: {"htop": locs[1].path},
    )

    (entry,) = result.entries
    assert (entry.layer, entry.layer_commit) == ("meta-unhashed", None)
    (warning,) = result.warnings
    assert "could not be determined" in warning
    assert "meta-unhashed" in warning
    assert "could not say which built it" not in warning


def test_provider_of_prefers_the_innermost_of_nested_repositories(tmp_path: Path) -> None:
    outer, inner = tmp_path / "outer", tmp_path / "outer" / "nested"
    recipe = inner / "recipes" / "htop_1.0.bb"
    recipe.parent.mkdir(parents=True)
    outer_loc = feed_refresh_recipes.RecipeLocation(path=outer / "x.bb", layer="meta-outer", repo_path=outer)
    inner_loc = feed_refresh_recipes.RecipeLocation(path=recipe, layer="meta-inner", repo_path=inner)

    assert refresh._provider_of(recipe.resolve(), [outer_loc, inner_loc]) is inner_loc
    assert refresh._provider_of(recipe.resolve(), [inner_loc, outer_loc]) is inner_loc


@pytest.mark.parametrize("answer", [{}, {"htop": Path("/nowhere/else/htop_1.0.bb")}])
def test_unresolved_provider_warning_points_at_the_run_log(world: World, answer: dict) -> None:
    world.recipe("htop")
    locs = _provider_locs(world)

    result = refresh.run_refresh(
        world.req,
        builder=world.builder,
        locate_recipe=lambda _c, _r: locs,
        resolve_provider=lambda *_: answer,
    )

    (warning,) = result.warnings
    assert "bitbake could not answer" in warning
    assert "the build's run log" not in warning
    assert "; see " not in warning


def test_resolved_provider_warning_has_no_run_log_hint(world: World) -> None:
    world.recipe("htop")
    locs = _provider_locs(world)

    result = refresh.run_refresh(
        world.req,
        builder=world.builder,
        locate_recipe=lambda _c, _r: locs,
        resolve_provider=lambda *_: {"htop": locs[1].repo_path / "recipes" / "htop_1.0.bb"},
    )

    (warning,) = result.warnings
    assert "bakar log" not in warning


SDK_RPMS = [
    "nativesdk-stone-2.6.0.git-r0.0.x86_64_avocadosdk.rpm",
    "nativesdk-stone-dbg-2.6.0.git-r0.0.x86_64_avocadosdk.rpm",
    "nativesdk-stone-dev-2.6.0.git-r0.0.x86_64_avocadosdk.rpm",
]


def test_recipe_built_only_as_nativesdk_publishes_the_nativesdk_packages(world: World) -> None:
    packages = world.nativesdk_recipe("stone")
    result = world.run(_with(world, recipes=("stone",)))
    (entry,) = result.entries
    assert entry.recipe == "stone"
    assert entry.packages == packages == ["nativesdk-stone", "nativesdk-stone-dev", "nativesdk-stone-dbg"]
    assert (entry.pv, entry.pr, entry.epoch) == ("2.6.0.git", "r0.0", 0)
    assert _delta_rpms(world) == SDK_RPMS
    recipe_map = json.loads(
        (feed.channel_root(world.req.delta_root, release="2026", channel="edge") / "recipe-map.json").read_text()
    )
    assert [e["recipe"] for e in recipe_map["entries"]] == ["stone"]
    assert recipe_map["entries"][0]["packages"] == packages
    delta = json.loads(
        (feed.channel_root(world.req.delta_root, release="2026", channel="edge") / "delta.json").read_text()
    )
    assert delta["built_recipes"] == ["stone"]


def test_nativesdk_only_recipe_takes_its_task_hash_from_the_nativesdk_stamps(world: World) -> None:
    world.nativesdk_recipe("stone")
    stamp_dir = world.tmpdir / "stamps" / "x86_64-nativesdk" / "nativesdk-stone"
    stamp_dir.mkdir(parents=True)
    (stamp_dir / f"2.6.0.git.do_package_write_rpm.{HASH}").write_text("")
    (entry,) = world.run(_with(world, recipes=("stone",))).entries
    assert entry.task_hash == HASH


def test_recipe_with_target_pkgdata_ignores_a_nativesdk_variant(world: World) -> None:
    world.recipe("stone")
    world.nativesdk_recipe("stone")
    (entry,) = world.run(_with(world, recipes=("stone",))).entries
    assert entry.packages == ["stone"]
    assert _delta_rpms(world) == ["stone-1.0-r0.1.core2_64.rpm"]


def test_recipe_with_neither_target_nor_nativesdk_pkgdata_still_refuses(world: World) -> None:
    ghost_dir = world.workspace / "sources" / "meta-oe" / "recipes" / "ghost"
    ghost_dir.mkdir(parents=True)
    (ghost_dir / "ghost_1.0.bb").write_text("")
    world.nativesdk_recipe("stone")
    with pytest.raises(feed_refresh.RefreshFailedError, match="no packages for ghost"):
        world.run(_with(world, recipes=("stone", "ghost")))


MC_OOT = "mc:jetson-l4t:nvidia-kernel-oot"
L4T_RPM = "kernel-module-oot-l4t-6.8.12-r0.1.core2_64.rpm"
PRIMARY_RPM = "kernel-module-oot-618-6.18.2-r0.1.core2_64.rpm"


def _two_kernels(w: World) -> Path:
    """``nvidia-kernel-oot`` built for the primary kernel and, under another package name, in jetson-l4t."""
    w.recipe("nvidia-kernel-oot", {"nvidia-kernel-oot": "kernel-module-oot-618"}, version="6.18.2")
    return w.mc_recipe("jetson-l4t", "nvidia-kernel-oot", {"nvidia-kernel-oot": "kernel-module-oot-l4t"})


def _published(w: World, name: str) -> dict[str, Any]:
    return json.loads((feed.channel_root(w.req.delta_root, release="2026", channel="edge") / name).read_text())


def test_multiconfig_recipe_publishes_the_packages_of_its_own_tmpdir(world: World) -> None:
    _two_kernels(world)
    (entry,) = world.run(_with(world, recipes=(MC_OOT,))).entries
    assert entry.packages == ["kernel-module-oot-l4t"]
    assert _delta_rpms(world) == [L4T_RPM]
    assert world.build_calls == [["avocado-distro"]]


def test_multiconfig_recipe_records_the_bare_recipe_name_and_the_requested_target(world: World) -> None:
    _two_kernels(world)
    world.run(_with(world, recipes=(MC_OOT,)))
    assert [e["recipe"] for e in _published(world, "recipe-map.json")["entries"]] == ["nvidia-kernel-oot"]
    assert _published(world, "delta.json")["built_recipes"] == [MC_OOT]


def test_plain_recipe_name_still_resolves_from_the_primary_tmpdir(world: World) -> None:
    _two_kernels(world)
    (entry,) = world.run(_with(world, recipes=("nvidia-kernel-oot",))).entries
    assert entry.packages == ["kernel-module-oot-618"]
    assert _delta_rpms(world) == [PRIMARY_RPM]


def test_multiconfig_recipe_takes_its_task_hash_from_the_multiconfig_stamps(world: World) -> None:
    mc_tmpdir = _two_kernels(world)
    stamp_dir = mc_tmpdir / "stamps" / "jetson" / "nvidia-kernel-oot"
    stamp_dir.mkdir(parents=True)
    (stamp_dir / f"6.8.12.do_package_write_rpm.{HASH}").write_text("")
    (entry,) = world.run(_with(world, recipes=(MC_OOT,))).entries
    assert entry.task_hash == HASH


def test_multiconfig_without_a_tmpdir_is_refused_naming_it_and_the_path(world: World) -> None:
    world.recipe("nvidia-kernel-oot")
    missing = world.tmpdir.parent / "tmp-jetson-l4t" / "pkgdata"
    with pytest.raises(feed_refresh.RefreshFailedError) as exc:
        world.run(_with(world, recipes=(MC_OOT,)))
    assert f"multiconfig jetson-l4t has no package data at {missing}" in str(exc.value)
    assert not feed.channel_root(world.req.delta_root, release="2026", channel="edge").exists()


def test_multiconfig_without_pkgdata_for_the_recipe_is_refused_naming_it_and_the_path(world: World) -> None:
    world.recipe("nvidia-kernel-oot")
    mc_tmpdir = world.mc_recipe("jetson-l4t", "avocado-shm", {"avocado-shm": "avocado-shm"})
    with pytest.raises(feed_refresh.RefreshFailedError) as exc:
        world.run(_with(world, recipes=(MC_OOT,)))
    assert f"multiconfig jetson-l4t has no package data for nvidia-kernel-oot under {mc_tmpdir / 'pkgdata'}" in str(
        exc.value
    )


@pytest.mark.parametrize("recipe", ["mc:jetson-l4t", "mc::nvidia-kernel-oot", "mc:jetson-l4t:"])
def test_malformed_multiconfig_recipe_is_refused_before_the_build(world: World, recipe: str) -> None:
    with pytest.raises(
        feed_refresh.RefreshFailedError, match=f"recipe {recipe} is not of the form mc:<multiconfig>:<recipe>"
    ):
        world.run(_with(world, recipes=(recipe,)))
    assert world.build_calls == []


# Every kernel multiconfig publishes these unversioned package names; only the version tells the kernels apart.
KERNEL_PKGS = {p: p for p in ("kernel", "kernel-dev", "kernel-dbg", "kernel-vmlinux")}
MC_L4T = "mc:jetson-l4t:linux-l4t"
L4T_MODULE = "kernel-module-i2c-dev-6.8.12-l4t"


def _shared_kernel_names(w: World) -> None:
    """A stock 6.18 kernel in the primary multiconfig and an L4T 6.8.12 one in jetson-l4t, same package names."""
    w.recipe("linux-stock", KERNEL_PKGS, version="6.18.52+git0+2184786cc3")
    w.mc_recipe(
        "jetson-l4t",
        "linux-l4t",
        {**KERNEL_PKGS, L4T_MODULE: L4T_MODULE, "kernel-devicetree-6.8.12-l4t": "kernel-devicetree-6.8.12-l4t"},
        version="6.8.12",
        release="r1.0",
    )
    # As on the real build: one package of the L4T kernel produced no RPM at all.
    (w.deploy / "core2_64" / "kernel-devicetree-6.8.12-l4t-6.8.12-r1.0.core2_64.rpm").unlink()


def test_multiconfig_recipe_takes_its_own_version_of_package_names_another_kernel_shares(world: World) -> None:
    _shared_kernel_names(world)
    (entry,) = world.run(_with(world, recipes=(MC_L4T,))).entries
    assert (entry.pv, entry.pr) == ("6.8.12", "r1.0")
    assert _delta_rpms(world) == sorted(f"{p}-6.8.12-r1.0.core2_64.rpm" for p in (*KERNEL_PKGS, L4T_MODULE))


def test_primary_kernel_recipe_still_takes_its_own_newer_version(world: World) -> None:
    _shared_kernel_names(world)
    (entry,) = world.run(_with(world, recipes=("linux-stock",))).entries
    assert (entry.pv, entry.pr) == ("6.18.52+git0+2184786cc3", "r0.1")
    assert _delta_rpms(world) == sorted(f"{p}-6.18.52+git0+2184786cc3-r0.1.core2_64.rpm" for p in KERNEL_PKGS)


def test_plain_recipe_still_takes_the_newest_file_of_a_shared_name(world: World) -> None:
    # A plain name does not read pkgdata versions: an older own build loses to a newer same-named file, as before.
    world.recipe("linux-old", KERNEL_PKGS, version="6.8.12")
    for pkg in KERNEL_PKGS:
        _make_rpm(world.deploy, "core2_64", pkg, version="6.18.52", mtime=2_000_000)
    (entry,) = world.run(_with(world, recipes=("linux-old",))).entries
    assert entry.pv == "6.18.52"


def test_multiconfig_recipe_without_its_version_of_a_package_is_refused_naming_it(world: World) -> None:
    _shared_kernel_names(world)
    (world.deploy / "core2_64" / "kernel-6.8.12-r1.0.core2_64.rpm").unlink()
    with pytest.raises(feed_refresh.RefreshFailedError) as exc:
        world.run(_with(world, recipes=(MC_L4T,)))
    assert (
        "package kernel of mc:jetson-l4t:linux-l4t has no RPM at version-release 6.8.12-r1.0; "
        "found kernel-6.18.52+git0+2184786cc3-r0.1.core2_64.rpm"
    ) in str(exc.value)
    assert not feed.channel_root(world.req.delta_root, release="2026", channel="edge").exists()


def test_two_recipes_claiming_different_files_of_one_package_name_are_refused(world: World) -> None:
    _shared_kernel_names(world)
    with pytest.raises(
        feed_refresh.RefreshFailedError,
        match="package kernel is claimed by both linux-stock and mc:jetson-l4t:linux-l4t",
    ):
        world.run(_with(world, recipes=("linux-stock", MC_L4T)))


def _declare(w: World, codename: str) -> None:
    path = w.deploy.parent / "images" / "m" / "x.testdata.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"DISTRO_CODENAME": codename}))


def test_builder_gets_the_feed_target_and_a_refusal_publishes_nothing(world: World) -> None:
    world.recipe("htop")
    world.refusal = "avocado-distro waits on different entries than requested"

    with pytest.raises(feed_refresh.RefreshFailedError, match=r"different entries.*previous delta is untouched"):
        world.run()

    assert world.build_calls == [["avocado-distro"]]
    assert not world.req.delta_root.exists()


def test_probe_codename_is_used_without_testdata(world: World) -> None:
    world.recipe("htop")
    world.codename = "2027/stable"

    result = world.run()

    assert (result.release, result.channel) == ("2027", "stable")
    assert result.notes == ("the build's DISTRO_CODENAME is 2027/stable",)
    assert result.channel_dir == feed.channel_root(world.req.delta_root, release="2027", channel="stable")


def test_probe_codename_wins_over_stale_testdata(world: World) -> None:
    world.recipe("htop")
    _declare(world, "2025/stable")
    world.codename = "2027/stable"

    assert world.run().release == "2027"


def test_an_unusable_codename_is_refused_before_bitbake_without_reading_testdata(world: World) -> None:
    # parse_probe reports an unusable DISTRO_CODENAME as None, so None is what reaches pair_check.
    world.recipe("htop")
    _declare(world, "2025/stable")
    world.codename = None

    with pytest.raises(feed_refresh.RefreshFailedError, match=r"--release and --channel.*previous delta is untouched"):
        world.run()

    assert world.bitbake_runs == 0
    assert not world.req.delta_root.exists()


@pytest.mark.parametrize(
    ("typed", "missing"),
    [({"requested_release": "2027"}, "--channel"), ({"requested_channel": "stable"}, "--release")],
)
def test_one_typed_option_is_not_enough_for_an_unusable_codename(
    world: World, typed: dict[str, str], missing: str
) -> None:
    world.recipe("htop")
    _declare(world, "2025/other")  # leftover test data must not fill the missing half
    world.codename = None

    with pytest.raises(
        feed_refresh.RefreshFailedError, match=rf"request one with {missing}.*previous delta is untouched"
    ):
        world.run(**typed)  # ty: ignore[invalid-argument-type]

    assert world.bitbake_runs == 0
    assert not world.req.delta_root.exists()


def test_both_typed_options_satisfy_an_unusable_codename(world: World) -> None:
    world.recipe("htop")
    world.codename = None

    result = world.run(requested_release="2027", requested_channel="stable")

    assert (result.release, result.channel) == ("2027", "stable")


def test_the_post_build_backstop_refuses_when_a_builder_skips_pair_check(world: World) -> None:
    # build_targets always calls pair_check; the backstop covers a builder that does not.
    world.recipe("htop")

    def skipping_builder(targets: list[str], **kw: Any) -> Any:
        return SimpleNamespace(exit_code=0, run_id="run-1", codename=None, refusal=None)

    with pytest.raises(
        feed_refresh.RefreshFailedError, match=r"request one with --channel.*previous delta is untouched"
    ):
        refresh.run_refresh(world.req, builder=skipping_builder, requested_release="2027")

    assert not world.req.delta_root.exists()


def test_stale_testdata_does_not_block_a_build_for_a_newer_release(world: World) -> None:
    # A narrowed build never rebuilds images, so testdata may be left from an older full build
    # of another release; the fresh probe codename decides, after the build.
    world.recipe("htop")
    _declare(world, "2025/stable")
    world.codename = "2026/edge"

    result = world.run(requested_release="2026")

    assert world.build_calls
    assert (result.release, result.channel) == ("2026", "edge")


@pytest.mark.parametrize(("release", "channel"), [("a/b", None), (None, ".."), ("", None)])
def test_a_malformed_typed_pair_is_refused_before_the_build(
    world: World, release: str | None, channel: str | None
) -> None:
    world.recipe("htop")

    with pytest.raises(feed_refresh.RefreshFailedError, match="single directory name; nothing was built"):
        world.run(requested_release=release, requested_channel=channel)

    assert world.build_calls == []


def test_typed_release_differing_from_the_probe_codename_is_refused_before_bitbake(world: World) -> None:
    world.recipe("htop")
    world.codename = "2027/stable"

    with pytest.raises(feed_refresh.RefreshFailedError, match="requested release 2026"):
        world.run(requested_release="2026")

    assert world.build_calls == [["avocado-distro"]]
    assert world.bitbake_runs == 0
    assert not world.req.delta_root.exists()


def test_typed_channel_publishes_with_a_warning_and_a_matching_delta_path(world: World) -> None:
    world.recipe("htop")
    world.codename = "2027/stable"

    result = world.run(requested_channel="beta")

    assert (result.release, result.channel) == ("2027", "beta")
    assert any("consumers must name" in w for w in result.warnings)
    # The note credits the codename only with what it supplied, and says the typed channel replaced its own.
    assert result.notes == ("the build's DISTRO_CODENAME is 2027/stable; the typed channel replaces its channel",)
    chan = feed.channel_root(world.req.delta_root, release="2027", channel="beta")
    assert result.channel_dir == chan
    delta = json.loads((chan / "delta.json").read_text())
    assert delta["delta_path"] == str(chan)


@pytest.mark.parametrize("which", ["delta_root", "work_root"])
def test_changed_pair_reruns_the_mirror_guard(world: World, which: str) -> None:
    world.recipe("htop")
    world.codename = "2027/stable"
    root = getattr(world.req, which)
    chan = feed.channel_root(root, release="2027", channel="stable") / "target" / "qemux86-64"
    chan.mkdir(parents=True)
    (chan / feed.MIRROR_MARKER).write_text("{}")

    with pytest.raises(feed_refresh.RefreshFailedError, match="mirror"):
        world.run()

    # The pair_check path refuses before bitbake starts, so a refused guard costs no build.
    assert world.bitbake_runs == 0
    assert "sync" not in world.events
    assert (chan / feed.MIRROR_MARKER).is_file()


def test_pair_check_does_not_run_the_live_build_guard(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.recipe("htop")
    world.codename = "2027/stable"
    calls: list[str] = []
    real = feed_refresh.check_no_live_build
    monkeypatch.setattr(feed_refresh, "check_no_live_build", lambda *a, **k: (calls.append("live"), real(*a, **k))[1])

    world.during_build.append(lambda: calls.append("build"))
    world.run()

    # The guard runs before the build (once per root) and never from the pair check, which is inside it.
    assert calls[:3] == ["live", "live", "build"]


def _tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _interrupt_swap(root: Path, release: str = "2026", channel: str = "edge") -> tuple[Path, dict[str, bytes]]:
    """Leave the published 2026/edge tree of ``root`` set aside, as a kill inside ``_swap_in`` does.

    Returns the path that is now missing and the files it held.
    """
    published = feed.channel_root(root, release="2026", channel="edge")
    files = _tree(published)
    assert files
    final = feed.channel_root(root, release=release, channel=channel)
    final.parent.mkdir(parents=True, exist_ok=True)
    published.rename(final.with_name(f".bakar-aside-{channel}"))
    return final, files


def _publish(w: World, result: feed_refresh.RefreshResult) -> None:
    """Call ``publish_delta`` alone, as a refresh from another host does."""
    feed_refresh.publish_delta(
        w.req,
        deploy=w.deploy,
        scripts=w.tmp / "scripts",
        own_names=frozenset({"htop"}),
        rpms=feed_refresh_recipes.rpm_files(w.deploy),
        entries=result.entries,
        recipes=("htop",),
        run_id="run-2",
    )


def _sync_fails(*_a: Any, **_k: Any) -> dict:
    raise RuntimeError("sync failed")


@pytest.mark.parametrize(("release", "channel"), [("2026", "edge"), ("2025", "stable")])
def test_interrupted_swap_is_repaired_before_a_build_that_fails(world: World, release: str, channel: str) -> None:
    world.recipe("htop")
    world.run()
    delta, delta_files = _interrupt_swap(world.req.delta_root, release, channel)
    stage, stage_files = _interrupt_swap(world.req.work_root, release, channel)
    during: list[bool] = []
    world.during_build.append(lambda: during.append(delta.is_dir() and stage.is_dir()))
    world.build_exit = 2

    with pytest.raises(feed_refresh.RefreshFailedError, match="build failed"):
        world.run()

    assert during == [True]
    assert _tree(delta) == delta_files
    assert _tree(stage) == stage_files
    assert not list(world.tmp.glob("delta*/*/.bakar-aside-*"))


def test_a_directory_merely_named_old_is_left_alone(world: World) -> None:
    world.recipe("htop")
    world.run()
    mine = world.req.delta_root / "2025" / "stable.old"
    mine.mkdir(parents=True)
    (mine / "keep").write_text("keep")

    world.run()

    assert _tree(mine) == {"keep": b"keep"}
    assert not (world.req.delta_root / "2025" / "stable").exists()


def test_an_old_named_delta_with_no_channel_is_reported_not_moved(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """A released bakar set a delta aside as ``<channel>.old``; only a person can tell it from a copy."""
    world.recipe("htop")
    world.run()
    final = feed.channel_root(world.req.delta_root, release="2026", channel="edge")
    old = final.with_name("edge.old")
    final.rename(old)
    files = _tree(old)
    # An entry with no name before the suffix must not fail the refresh.
    (old.parent / ".old").mkdir()
    (old.parent / "..old").mkdir()
    (old.parent / ".bakar-aside-.").mkdir()
    world.build_exit = 2
    capsys.readouterr()

    with pytest.raises(feed_refresh.RefreshFailedError, match="build failed"):
        world.run()

    captured = capsys.readouterr()
    said = "".join((captured.out + captured.err).split())
    assert f"mv-T{old}{final}".replace(" ", "") in said
    assert _tree(old) == files
    assert not final.exists()


def test_set_aside_copy_never_replaces_a_delta_in_place(world: World) -> None:
    world.recipe("htop")
    world.run()
    before = _delta_files(world)
    aside = world.req.delta_root / "2026" / ".bakar-aside-edge"
    aside.mkdir()
    (aside / "older").write_text("older")
    world.build_exit = 2

    with pytest.raises(feed_refresh.RefreshFailedError, match="build failed"):
        world.run()

    assert _delta_files(world) == before
    assert _tree(aside) == {"older": b"older"}


def test_repair_looks_again_once_it_holds_the_locks(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A writer that finishes while the repair waits for the lock keeps its delta."""
    world.recipe("htop")
    world.run()
    delta, _files = _interrupt_swap(world.req.delta_root)
    real_lock = refresh.feed_lock.feed_lock
    locked: list[Path] = []

    @contextlib.contextmanager
    def other_writer_first(root: Path) -> Generator[None]:
        with real_lock(root):
            locked.append(root)
            if not delta.exists():
                delta.mkdir()
                (delta / "newer").write_text("newer")
            yield

    monkeypatch.setattr(refresh.feed_lock, "feed_lock", other_writer_first)
    world.build_exit = 2

    with pytest.raises(feed_refresh.RefreshFailedError, match="build failed"):
        world.run()

    assert locked == [world.req.delta_root, world.req.work_root]
    assert _tree(delta) == {"newer": b"newer"}


def test_publish_alone_repairs_an_interrupted_swap_before_it_stages(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.recipe("htop")
    result = world.run()
    delta, files = _interrupt_swap(world.req.delta_root)
    monkeypatch.setattr(refresh.feed, "sync", _sync_fails)

    with pytest.raises(RuntimeError, match="sync failed"):
        _publish(world, result)

    assert _tree(delta) == files


@pytest.mark.parametrize("which", ["delta_root", "work_root"])
def test_repair_fails_before_the_build_while_a_feed_lock_is_held(
    world: World, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    import subprocess
    import sys

    world.recipe("htop")
    world.run()
    delta, files = _interrupt_swap(world.req.delta_root)
    world.build_calls.clear()
    monkeypatch.setenv("BAKAR_FEED_LOCK_TIMEOUT", "0")
    root: Path = getattr(world.req, which)
    # Leaving the block closes stdin, which ends the holder, and waits for it.
    with subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(root / ".bakar-feed.lock")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as holder:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "locked"
        with pytest.raises(feed_refresh.RefreshFailedError, match="locked by another bakar process"):
            world.run()

    assert world.build_calls == []
    assert not delta.exists()
    assert _tree(delta.with_name(".bakar-aside-edge")) == files


@pytest.mark.parametrize("error", [ValueError("bad timeout"), OSError(30, "Read-only file system")])
def test_repair_error_is_a_refresh_failure(world: World, monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    world.recipe("htop")
    result = world.run()
    _interrupt_swap(world.req.delta_root)

    def refuse(_root: Path) -> None:
        raise error

    monkeypatch.setattr(refresh.feed_lock, "feed_lock", refuse)

    with pytest.raises(feed_refresh.RefreshFailedError, match=re.escape(str(error))):
        _publish(world, result)


def _swap_pairs(tmp_path: Path) -> list[tuple[Path, Path]]:
    """Two ``(new, final)`` pairs laid out as a refresh has them, each tree holding one file ``f``."""
    pairs = []
    for name in ("delta", "stage"):
        new, final = tmp_path / f"{name}.new" / "2026" / "edge", tmp_path / name / "2026" / "edge"
        for tree, text in ((new, "new"), (final, "old")):
            tree.mkdir(parents=True)
            (tree / "f").write_text(f"{name} {text}")
        pairs.append((new, final))
    return pairs


def _no_exchange(_first: Path, _second: Path) -> bool:
    return False


def test_atomic_swap_never_moves_the_served_path_away(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pairs = _swap_pairs(tmp_path)
    real_rename = Path.rename
    renamed: list[Path] = []

    def record(self: Path, target: Path) -> Path:
        renamed.append(self)
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", record)
    new, final = pairs[0]

    old = feed_refresh._swap_in(new, final)

    assert old == new
    assert _tree(new) == {"f": b"delta old"}
    assert _tree(final) == {"f": b"delta new"}

    feed_refresh._swap_all(pairs[1:])

    assert _tree(pairs[1][1]) == {"f": b"stage new"}
    assert not pairs[1][0].exists()
    assert renamed == []


@pytest.mark.parametrize("supported", [True, False])
def test_atomic_swap_failing_second_pair_restores_both_trees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, supported: bool
) -> None:
    pairs = _swap_pairs(tmp_path)
    shutil.rmtree(pairs[1][0])
    if not supported:
        monkeypatch.setattr(feed_refresh, "_exchange", _no_exchange)

    with pytest.raises(FileNotFoundError):
        feed_refresh._swap_all(pairs)

    assert _tree(pairs[0][1]) == {"f": b"delta old"}
    assert _tree(pairs[1][1]) == {"f": b"stage old"}
    assert not list(tmp_path.rglob(".bakar-aside-*"))


@pytest.mark.parametrize("supported", [True, False])
def test_atomic_swap_interrupt_during_the_swap_restores_both_trees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, supported: bool
) -> None:
    pairs = _swap_pairs(tmp_path)
    real_swap_in = feed_refresh._swap_in
    if not supported:
        monkeypatch.setattr(feed_refresh, "_exchange", _no_exchange)

    def interrupted(new: Path, final: Path) -> Path | None:
        old = real_swap_in(new, final)
        signal.raise_signal(signal.SIGINT)
        return old

    monkeypatch.setattr(feed_refresh, "_swap_in", interrupted)

    with pytest.raises(KeyboardInterrupt):
        feed_refresh._swap_all(pairs)

    assert _tree(pairs[0][1]) == {"f": b"delta old"}
    assert _tree(pairs[1][1]) == {"f": b"stage old"}


def test_atomic_swap_interrupt_during_the_rollback_still_restores_both_trees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pairs = _swap_pairs(tmp_path)
    shutil.rmtree(pairs[1][0])
    real_put_back = feed_refresh._put_back

    def interrupted(new: Path, final: Path, old: Path | None) -> None:
        signal.raise_signal(signal.SIGINT)
        real_put_back(new, final, old)

    monkeypatch.setattr(feed_refresh, "_put_back", interrupted)

    with pytest.raises(FileNotFoundError):
        feed_refresh._swap_all(pairs)

    assert _tree(pairs[0][1]) == {"f": b"delta old"}
    assert _tree(pairs[1][1]) == {"f": b"stage old"}


def test_atomic_swap_unsupported_falls_back_and_leaves_nothing(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.recipe("htop")
    world.run()
    before = _delta_files(world)
    asked: list[Path] = []

    def unsupported(_first: Path, second: Path) -> bool:
        asked.append(second)
        return False

    monkeypatch.setattr(feed_refresh, "_exchange", unsupported)

    world.run()

    assert asked == [feed.channel_root(r, release="2026", channel="edge") for r in _roots(world)]
    assert _delta_files(world).keys() == before.keys()
    assert not list(world.tmp.rglob(".bakar-aside-*"))
    assert not any(root.with_name(f"{root.name}.new").exists() for root in _roots(world))


def _roots(w: World) -> tuple[Path, Path]:
    return w.req.delta_root, w.req.work_root


@pytest.mark.parametrize("raises", [True, False])
def test_atomic_swap_that_cannot_be_undone_keeps_the_old_tree_and_names_it(
    world: World, monkeypatch: pytest.MonkeyPatch, *, raises: bool
) -> None:
    world.recipe("htop")
    world.run()
    delta = feed.channel_root(world.req.delta_root, release="2026", channel="edge")
    (delta / "previous").write_text("previous")
    files = _tree(delta)
    aside = delta.with_name(".bakar-aside-edge")
    aside.mkdir()
    (aside / "stale").write_text("stale")
    real = feed_refresh._exchange
    calls: list[Path] = []

    def only_the_first(first: Path, second: Path) -> bool:
        calls.append(second)
        if len(calls) == 1:
            return real(first, second)
        # The second pair must fail; the exchange back may fail or be refused as unsupported.
        if len(calls) == 2 or raises:
            raise OSError(5, "Input/output error")
        return False

    with monkeypatch.context() as patch:
        patch.setattr(feed_refresh, "_exchange", only_the_first)
        with pytest.raises(feed_refresh.RefreshFailedError, match=re.escape(str(aside))):
            world.run()

    assert len(calls) == 3
    assert _tree(aside) == files
    assert delta.is_dir()
    assert "previous" not in _tree(delta)

    world.run()

    assert not aside.exists()


@pytest.mark.parametrize("marker_fails", [False, True])
def test_swap_keeps_old_delta_when_every_rename_fails(
    world: World, monkeypatch: pytest.MonkeyPatch, *, marker_fails: bool
) -> None:
    world.recipe("htop")
    world.run()
    delta = feed.channel_root(world.req.delta_root, release="2026", channel="edge")
    (delta / "previous").write_text("previous")
    files = _tree(delta)
    kept = feed.channel_root(world.tmp / f"{world.req.delta_root.name}.new", release="2026", channel="edge")
    real_exchange, real_rename = feed_refresh._exchange, Path.rename
    calls: list[Path] = []

    def only_the_first(first: Path, second: Path) -> bool:
        calls.append(second)
        if len(calls) == 1:
            return real_exchange(first, second)
        raise OSError(5, "Input/output error")

    def rename(self: Path, target: Path) -> Path:
        if self == kept:
            raise OSError(5, "Input/output error")
        return real_rename(self, target)

    def touch(self: Path, *_a: Any, **_k: Any) -> None:
        raise OSError(30, "Read-only file system")

    with monkeypatch.context() as patch:
        patch.setattr(feed_refresh, "_exchange", only_the_first)
        patch.setattr(Path, "rename", rename)
        if marker_fails:
            patch.setattr(Path, "touch", touch)
        with pytest.raises(feed_refresh.RefreshFailedError, match=re.escape(str(kept))) as caught:
            world.run()

    assert _tree(kept) == files
    assert ("next refresh deletes it" in str(caught.value)) is marker_fails
    if marker_fails:
        return

    world.build_calls.clear()
    with pytest.raises(feed_refresh.RefreshFailedError, match=re.escape(str(kept))):
        world.run()
    assert world.build_calls == []
    assert _tree(kept) == files

    kept.rename(world.tmp / "rescued")
    world.run()

    assert not kept.parent.exists()
    assert "previous" not in _tree(delta)


class _Killed(BaseException):
    """Stands for a kill: nothing after it runs."""


def _kill_during_removal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Die inside the first removal of a tree, with one of its files gone."""
    real_wipe = feed_refresh._wipe

    def wipe(path: Path) -> None:
        if not path.exists():
            return real_wipe(path)
        next(p for p in sorted(path.rglob("*")) if p.is_file()).unlink()
        raise _Killed

    monkeypatch.setattr(feed_refresh, "_wipe", wipe)


def test_swap_killed_while_removing_the_set_aside_tree_leaves_nothing_to_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pairs = _swap_pairs(tmp_path)
    monkeypatch.setattr(feed_refresh, "_exchange", _no_exchange)
    _kill_during_removal(monkeypatch)

    with pytest.raises(_Killed):
        feed_refresh._swap_all(pairs[:1])

    final = pairs[0][1]
    assert _tree(final) == {"f": b"delta new"}
    assert not final.with_name(".bakar-aside-edge").exists()
    shutil.rmtree(final)
    assert feed_refresh._set_aside_trees(tmp_path / "delta") == []


def test_swap_killed_while_rolling_back_keeps_old_delta_restorable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pairs = _swap_pairs(tmp_path)
    shutil.rmtree(pairs[1][0])
    monkeypatch.setattr(feed_refresh, "_exchange", _no_exchange)
    _kill_during_removal(monkeypatch)

    with pytest.raises(_Killed):
        feed_refresh._swap_all(pairs)

    final = pairs[0][1]
    aside = final.with_name(".bakar-aside-edge")
    assert feed_refresh._set_aside_trees(tmp_path / "delta") == [(aside, final)]
    assert _tree(aside) == {"f": b"delta old"}


def test_swap_rollback_that_cannot_move_the_new_tree_names_the_old_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pairs = _swap_pairs(tmp_path)
    shutil.rmtree(pairs[1][0])
    monkeypatch.setattr(feed_refresh, "_exchange", _no_exchange)
    aside = pairs[0][1].with_name(".bakar-aside-edge")

    def refuse(_tree: Path) -> None:
        raise OSError(5, "Input/output error")

    real_discard = feed_refresh._discard
    monkeypatch.setattr(feed_refresh, "_discard", lambda t: refuse(t) if t == pairs[0][1] else real_discard(t))

    with pytest.raises(feed_refresh.RefreshFailedError, match=re.escape(str(aside))):
        feed_refresh._swap_all(pairs)

    assert _tree(aside) == {"f": b"delta old"}


@pytest.mark.parametrize("supported", [True, False])
def test_interrupt_after_every_swap_finishes_cleanup_and_says_the_delta_is_published(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *, supported: bool
) -> None:
    world.recipe("htop")
    world.recipe("nano")
    world.run()
    if not supported:
        monkeypatch.setattr(feed_refresh, "_exchange", _no_exchange)
    delta = feed.channel_root(world.req.delta_root, release="2026", channel="edge")
    real_swap_all, real_wipe = feed_refresh._swap_all, feed_refresh._wipe
    swapping: list[bool] = []

    def swap_all(pairs: list[tuple[Path, Path]]) -> None:
        swapping.append(True)
        real_swap_all(pairs)

    def wipe(path: Path) -> None:
        # Every removal, those after `_swap_all` included, gets a Ctrl-C.
        if swapping and path.exists() and "nano" in str(_delta_rpms(world)):
            signal.raise_signal(signal.SIGINT)
        real_wipe(path)

    monkeypatch.setattr(feed_refresh, "_swap_all", swap_all)
    monkeypatch.setattr(feed_refresh, "_wipe", wipe)
    capsys.readouterr()

    with pytest.raises(KeyboardInterrupt):
        world.run(_with(world, recipes=("nano",)))

    assert f"already published at {delta}" in capsys.readouterr().err
    assert _delta_rpms(world) == ["nano-1.0-r0.1.core2_64.rpm"]
    assert not list(world.tmp.rglob(".bakar-*-edge"))
    assert not any(root.with_name(f"{root.name}.new").exists() for root in _roots(world))
    assert not list(world.deploy.parent.glob("feed-view-*"))


@pytest.mark.parametrize("code", [errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP, errno.EPERM, errno.EIO, None])
def test_atomic_swap_exchange_reports_only_an_unsupported_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int | None
) -> None:
    """``None`` stands for a C library without the symbol."""

    def renameat2(*_args: object) -> int:
        assert code is not None
        ctypes.set_errno(code)
        return -1

    libc = SimpleNamespace() if code is None else SimpleNamespace(renameat2=renameat2)
    monkeypatch.setattr(ctypes, "CDLL", lambda *_a, **_k: libc)

    if code == errno.EIO:
        with pytest.raises(OSError, match=re.escape(str(tmp_path / "a"))) as caught:
            feed_refresh._exchange(tmp_path / "a", tmp_path / "b")
        assert caught.value.errno == errno.EIO
    else:
        assert feed_refresh._exchange(tmp_path / "a", tmp_path / "b") is False


def test_leftover_package_of_an_unfinished_tree_is_not_published(world: World) -> None:
    world.recipe("htop")
    for root in (world.req.delta_root, world.req.work_root):
        fresh = feed.channel_root(root.with_name(f"{root.name}.new"), release="2026", channel="edge")
        _make_rpm(fresh / "target" / "qemux86-64", "core2_64", "leftover")

    world.run()

    assert _delta_rpms(world) == ["htop-1.0-r0.1.core2_64.rpm"]
    assert not list(world.req.work_root.rglob("leftover*"))


@pytest.mark.parametrize("which", ["delta_root", "work_root"])
def test_surviving_unfinished_tree_fails_naming_it(world: World, which: str) -> None:
    world.recipe("htop")
    world.run()
    before = _delta_files(world)
    world.events.clear()
    root: Path = getattr(world.req, which)
    leftover = root.with_name(f"{root.name}.new")
    elsewhere = world.tmp / "elsewhere"
    elsewhere.mkdir()
    # rmtree refuses a symlink, so this one survives the wipe for any user, root included.
    leftover.symlink_to(elsewhere)

    with pytest.raises(feed_refresh.RefreshFailedError, match=re.escape(str(leftover))):
        world.run()

    assert "sync" not in world.events
    assert _delta_files(world) == before
    assert not list(world.deploy.parent.glob("feed-view-*"))
