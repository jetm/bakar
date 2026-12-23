"""Tests for staging, head-and-snapshot rendering, and the latest pointer.

The ordering assertions are the point of this file. ``snapshots-latest.json`` is
what ``avocado-cli`` reads to auto-pin a runtime, so a pointer written before its
snapshot has finished rendering names a snapshot that is missing repositories -
and a client that pins it gets a feed it cannot resolve from. The interrupted-sync
test is therefore the load-bearing one: it asserts the pointer is absent rather
than asserting a happy path.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from bakar.feed import (
    FeedPublish,
    render_repo,
    snapshot_id,
    stage_build,
    sync,
)
from tests._feed_sync_fakes import install, listed, make_rpm
from tests.conftest import make_build_config

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

# The arch lines are what the staging call copies; the ``repo=`` lines are what
# sync renders.
_MAP = (
    "all_avocadosdk=$releasever/sdk/all\n"
    "core2_64=$releasever/target/qemux86-64/core2_64\n"
    "repo=$releasever/sdk/all\n"
    "repo=$releasever/target/qemux86-64\n"
)
_SDK_RPMS = ["toolchain-1.0-r0.noarch.rpm"]
_TARGET_RPMS = ["busybox-1.0-r0.core2_64.rpm"]


def _deploy(tmp_path: Path, repo_map: str = _MAP) -> Path:
    """Write a minimal RPM deploy dir: an ``avocado-repo.map`` and one package per arch."""
    deploy = tmp_path / "build" / "tmp" / "deploy" / "rpm"
    make_rpm(deploy / "all_avocadosdk", "toolchain")
    make_rpm(deploy / "core2_64", "busybox", arch="core2_64")
    (deploy / "avocado-repo.map").write_text(repo_map)
    return deploy


def _scripts(tmp_path: Path) -> Path:
    """Create a ``meta-avocado/scripts`` dir holding both driven scripts."""
    scripts = tmp_path / "meta-avocado" / "scripts"
    scripts.mkdir(parents=True)
    for name in ("repo-stage-rpms.sh", "render-pool-local.py"):
        (scripts / name).write_text("#!/bin/sh\nexit 0\n")
        (scripts / name).chmod(0o755)
    return scripts


def _subpaths(calls: list[list[str]]) -> list[str]:
    """The repository every render call is for; a published one is rendered beside its place first."""
    return [argv[argv.index("--subpath") + 1].removeprefix(".next-") for argv in calls if "--subpath" in argv]


def test_snapshot_id_is_a_utc_stamp() -> None:
    """The default snapshot id is a sortable UTC stamp."""
    fixed = datetime(2026, 8, 22, 9, 5, 1, tzinfo=UTC)

    assert snapshot_id(now=fixed) == "20260822T090501Z"


def test_stage_build_passes_release_and_channel_as_the_releasever(tmp_path, monkeypatch) -> None:
    """Staging receives ``<release>/<channel>`` so the map's prefix expands.

    The script expands ``$releasever`` inside each map value, so the staged tree
    already carries the release and channel prefix. Passing only the release
    would stage into a tree the renderer is never pointed at.
    """
    fake = install(monkeypatch)
    deploy, scripts = _deploy(tmp_path), _scripts(tmp_path)

    staged = stage_build(
        deploy_dir=deploy,
        stage_root=tmp_path / "_feed-stage",
        scripts=scripts,
        release="2026",
        channel="edge",
    )

    assert fake.calls[0][1:] == [str(deploy), str(tmp_path / "_feed-stage"), "2026/edge"]
    assert staged == tmp_path / "_feed-stage" / "2026" / "edge"
    assert (staged / "sdk" / "all" / _SDK_RPMS[0]).is_file()


def test_render_repo_passes_the_three_required_flags(tmp_path, monkeypatch) -> None:
    """The renderer is driven by ``--staged``, ``--channel-root`` and ``--subpath``."""
    fake = install(monkeypatch)
    scripts = _scripts(tmp_path)
    staged = stage_build(
        deploy_dir=_deploy(tmp_path),
        stage_root=tmp_path / "_feed-stage",
        scripts=scripts,
        release="2026",
        channel="edge",
    )
    subtree = staged / "target" / "qemux86-64"
    channel = tmp_path / "feed" / "2026" / "edge"

    render_repo(scripts=scripts, staged=subtree, channel_root=channel, subpath="target/qemux86-64")

    argv = fake.calls[-1]
    assert argv[argv.index("--staged") + 1] == str(subtree)
    assert argv[argv.index("--channel-root") + 1] == str(channel)
    assert argv[argv.index("--subpath") + 1] == "target/qemux86-64"
    assert listed(channel / "target" / "qemux86-64") == _TARGET_RPMS


def test_the_stubbed_staging_call_creates_what_is_rendered(tmp_path, monkeypatch) -> None:
    """No staged directory exists before the sync, and every repository lists its packages."""
    fake = install(monkeypatch)
    deploy, scripts = _deploy(tmp_path), _scripts(tmp_path)
    cfg = make_build_config(workspace=tmp_path, feed_dir=str(tmp_path / "feed"))
    assert not (tmp_path / "feed-stage").exists()
    staged: list[bool] = []
    fake.before_render = lambda _subpath, directory: staged.append(directory.is_dir())

    sync(cfg, publish=FeedPublish(deploy_dir=deploy, scripts=scripts, release="2026", channel="edge", snapshot="SNAP"))

    assert staged == [True] * 4
    channel = tmp_path / "feed" / "2026" / "edge"
    for base in (channel, channel / "snapshots" / "SNAP"):
        assert listed(base / "sdk" / "all") == _SDK_RPMS
        assert listed(base / "target" / "qemux86-64") == _TARGET_RPMS


def test_sync_renders_every_repo_root_head_and_snapshot(tmp_path, monkeypatch) -> None:
    """Each declared root renders twice: the mutable head and the snapshot."""
    fake = install(monkeypatch)
    deploy, scripts = _deploy(tmp_path), _scripts(tmp_path)
    cfg = make_build_config(workspace=tmp_path, feed_dir=str(tmp_path / "feed"))

    sync(cfg, publish=FeedPublish(deploy_dir=deploy, scripts=scripts, release="2026", channel="edge", snapshot="SNAP"))

    expected = ["sdk/all", "snapshots/SNAP/sdk/all", "snapshots/SNAP/target/qemux86-64", "target/qemux86-64"]
    assert sorted(_subpaths(fake.calls)) == expected
    channel = tmp_path / "feed" / "2026" / "edge"
    assert all(listed(channel / subpath) for subpath in expected)


def test_sync_snapshot_subpath_is_deeper_by_exactly_the_snapshot_prefix(tmp_path, monkeypatch) -> None:
    """A snapshot subpath is the head subpath under ``snapshots/<id>/``.

    The renderer derives its pool reference from subpath depth, so this is the
    whole mechanism by which a snapshot references the same pool as the head
    without the script needing to know snapshots exist.
    """
    fake = install(monkeypatch)
    deploy, scripts = _deploy(tmp_path), _scripts(tmp_path)
    cfg = make_build_config(workspace=tmp_path, feed_dir=str(tmp_path / "feed"))

    sync(cfg, publish=FeedPublish(deploy_dir=deploy, scripts=scripts, release="2026", channel="edge", snapshot="SNAP"))

    heads = sorted(s for s in _subpaths(fake.calls) if not s.startswith("snapshots/"))
    snaps = sorted(s for s in _subpaths(fake.calls) if s.startswith("snapshots/"))
    assert heads == ["sdk/all", "target/qemux86-64"]
    assert snaps == [f"snapshots/SNAP/{h}" for h in heads]
    channel = tmp_path / "feed" / "2026" / "edge"
    assert all(listed(channel / subpath) for subpath in heads + snaps)


def test_sync_writes_the_latest_pointer_after_every_render(tmp_path, monkeypatch) -> None:
    """The pointer exists once the sync completes, naming the minted snapshot."""
    install(monkeypatch)
    deploy, scripts = _deploy(tmp_path), _scripts(tmp_path)
    cfg = make_build_config(workspace=tmp_path, feed_dir=str(tmp_path / "feed"))

    sync(cfg, publish=FeedPublish(deploy_dir=deploy, scripts=scripts, release="2026", channel="edge", snapshot="SNAP"))

    channel = tmp_path / "feed" / "2026" / "edge"
    assert listed(channel / "snapshots" / "SNAP" / "target" / "qemux86-64") == _TARGET_RPMS
    pointer = channel / "target" / "qemux86-64" / "snapshots-latest.json"
    body = json.loads(pointer.read_text())
    assert body["id"] == "SNAP"
    assert body["created"].endswith("Z")


def test_sync_interrupted_mid_render_leaves_no_pointer(tmp_path, monkeypatch) -> None:
    """A sync that dies before the last render must not announce the snapshot.

    This is the ordering guarantee. The pointer is what a client pins against,
    so announcing a snapshot whose repositories are still missing hands out a
    pin that cannot resolve. Absent is the correct state; partial is not.
    """
    fake = install(monkeypatch)
    # 1 stage call + 4 render calls; fail the last render.
    fake.fail_on = 5
    deploy, scripts = _deploy(tmp_path), _scripts(tmp_path)
    cfg = make_build_config(workspace=tmp_path, feed_dir=str(tmp_path / "feed"))

    with pytest.raises(subprocess.CalledProcessError):
        sync(
            cfg,
            publish=FeedPublish(deploy_dir=deploy, scripts=scripts, release="2026", channel="edge", snapshot="SNAP"),
        )

    channel = tmp_path / "feed" / "2026" / "edge"
    assert len(_subpaths(fake.calls)) == 4
    assert listed(channel / "sdk" / "all") == _SDK_RPMS
    pointer = channel / "target" / "qemux86-64" / "snapshots-latest.json"
    assert not pointer.exists()


def test_sync_interrupted_leaves_a_prior_pointer_untouched(tmp_path, monkeypatch) -> None:
    """A failed sync leaves the previously announced snapshot in place.

    Rewriting the pointer first and the snapshot second would strand a client on
    a snapshot that never finished, and lose the last one that did.
    """
    channel = tmp_path / "feed" / "2026" / "edge"
    (channel / "target" / "qemux86-64").mkdir(parents=True)
    pointer = channel / "target" / "qemux86-64" / "snapshots-latest.json"
    pointer.write_text(json.dumps({"id": "OLD", "created": "2026-08-01T00:00:00Z"}))

    fake = install(monkeypatch)
    fake.fail_on = 5
    deploy, scripts = _deploy(tmp_path), _scripts(tmp_path)
    cfg = make_build_config(workspace=tmp_path, feed_dir=str(tmp_path / "feed"))

    with pytest.raises(subprocess.CalledProcessError):
        sync(
            cfg,
            publish=FeedPublish(deploy_dir=deploy, scripts=scripts, release="2026", channel="edge", snapshot="SNAP"),
        )

    assert len(_subpaths(fake.calls)) == 4
    assert listed(channel / "sdk" / "all") == _SDK_RPMS
    assert json.loads(pointer.read_text())["id"] == "OLD"


def test_sync_stages_before_it_renders(tmp_path, monkeypatch) -> None:
    """Staging is the first call; a render over an unstaged tree finds nothing."""
    fake = install(monkeypatch)
    deploy, scripts = _deploy(tmp_path), _scripts(tmp_path)
    cfg = make_build_config(workspace=tmp_path, feed_dir=str(tmp_path / "feed"))

    sync(cfg, publish=FeedPublish(deploy_dir=deploy, scripts=scripts, release="2026", channel="edge", snapshot="SNAP"))

    assert fake.calls[0][0].endswith("repo-stage-rpms.sh")
    assert all("--subpath" not in c for c in fake.calls[:1])
    assert listed(tmp_path / "feed" / "2026" / "edge" / "target" / "qemux86-64") == _TARGET_RPMS


def test_sync_skips_a_repo_root_that_was_never_staged(tmp_path, monkeypatch) -> None:
    """A declared repo with no staged tree is skipped, not rendered.

    A build's map declares every repo root the machine COULD publish, but a root
    whose arch source directories are all absent from that build stages nothing.
    The renderer tolerates an empty staged directory and hard-exits on a missing
    one, so rendering it fails the whole sync over a repo the build simply did
    not produce. Observed on the real imx93 tree, whose map declares
    ``sdk/imx93-frdm`` while its only contributing arch dir does not exist.
    """
    fake = install(monkeypatch)
    deploy = _deploy(tmp_path, _MAP + "absent_arch=$releasever/sdk/never-staged\nrepo=$releasever/sdk/never-staged\n")
    scripts = _scripts(tmp_path)
    cfg = make_build_config(workspace=tmp_path, feed_dir=str(tmp_path / "feed"))

    publish = FeedPublish(deploy_dir=deploy, scripts=scripts, release="2026", channel="edge", snapshot="SNAP")
    result = sync(cfg, publish=publish)

    assert listed(tmp_path / "feed" / "2026" / "edge" / "sdk" / "all") == _SDK_RPMS
    assert "sdk/never-staged" not in _subpaths(fake.calls)
    assert "snapshots/SNAP/sdk/never-staged" not in _subpaths(fake.calls)
    assert result["unstaged"] == ["sdk/never-staged"]


def test_sync_still_writes_the_pointer_when_a_repo_was_unstaged(tmp_path, monkeypatch) -> None:
    """An unstaged repo is not a failure, so the snapshot is still announced.

    Treating it as one would make a machine that legitimately publishes fewer
    repos than its map declares unable to sync at all.
    """
    install(monkeypatch)
    deploy = _deploy(tmp_path, _MAP + "repo=$releasever/sdk/never-staged\n")
    scripts = _scripts(tmp_path)
    cfg = make_build_config(workspace=tmp_path, feed_dir=str(tmp_path / "feed"))

    sync(cfg, publish=FeedPublish(deploy_dir=deploy, scripts=scripts, release="2026", channel="edge", snapshot="SNAP"))

    channel = tmp_path / "feed" / "2026" / "edge"
    assert listed(channel / "target" / "qemux86-64") == _TARGET_RPMS
    assert (channel / "target" / "qemux86-64" / "snapshots-latest.json").is_file()


def test_a_sync_that_rendered_no_machine_repo_writes_no_pointer(tmp_path, monkeypatch) -> None:
    """The pointer is per machine, so with no machine there is nothing to pin.

    A build publishing only release-global repositories (sdk/all) has no
    ``target/<machine>`` for avocado-cli to look under, and inventing a
    channel-root pointer would put one where nothing reads it.
    """
    install(monkeypatch)
    deploy = _deploy(tmp_path, "all_avocadosdk=$releasever/sdk/all\nrepo=$releasever/sdk/all\n")
    scripts = _scripts(tmp_path)
    cfg = make_build_config(workspace=tmp_path, feed_dir=str(tmp_path / "feed"))

    publish = FeedPublish(deploy_dir=deploy, scripts=scripts, release="2026", channel="edge", snapshot="SNAP")
    result = sync(cfg, publish=publish)

    assert listed(tmp_path / "feed" / "2026" / "edge" / "sdk" / "all") == _SDK_RPMS
    assert result["machines"] == []
    assert result["pointers"] == []
    assert not list((tmp_path / "feed" / "2026" / "edge").rglob("snapshots-latest.json"))


def test_an_extension_repo_is_not_treated_as_a_machine(tmp_path, monkeypatch) -> None:
    """``target/<m>-ext`` belongs TO a machine and is not one.

    Reading it as a machine would publish a pointer at ``target/<m>-ext/`` that
    no client ever reads.
    """
    install(monkeypatch)
    deploy = _deploy(
        tmp_path,
        _MAP + "core2_64_ext=$releasever/target/qemux86-64-ext/core2_64\nrepo=$releasever/target/qemux86-64-ext\n",
    )
    make_rpm(deploy / "core2_64_ext", "extension", arch="core2_64")
    scripts = _scripts(tmp_path)
    cfg = make_build_config(workspace=tmp_path, feed_dir=str(tmp_path / "feed"))

    publish = FeedPublish(deploy_dir=deploy, scripts=scripts, release="2026", channel="edge", snapshot="SNAP")
    result = sync(cfg, publish=publish)

    assert result["machines"] == ["qemux86-64"]
    channel = tmp_path / "feed" / "2026" / "edge"
    assert listed(channel / "target" / "qemux86-64") == _TARGET_RPMS
    assert (channel / "target" / "qemux86-64" / "snapshots-latest.json").is_file()
    assert not (channel / "target" / "qemux86-64-ext" / "snapshots-latest.json").exists()


def test_the_pointer_lands_where_avocado_cli_reads_it(tmp_path, monkeypatch) -> None:
    """Pins against avocado-cli's own URL contract, not against our layout.

    ``utils/snapshot.rs:86`` composes
    ``{release}/{channel}/target/<machine>/snapshots-latest.json``. A pointer at
    the channel root is not a near-miss: a 404 there makes avocado-cli fall back
    to tracking the live head and record NO pin, so snapshot pinning silently
    does nothing instead of failing.
    """
    install(monkeypatch)
    deploy, scripts = _deploy(tmp_path), _scripts(tmp_path)
    cfg = make_build_config(workspace=tmp_path, feed_dir=str(tmp_path / "feed"))

    sync(cfg, publish=FeedPublish(deploy_dir=deploy, scripts=scripts, release="2026", channel="edge", snapshot="SNAP"))

    channel = tmp_path / "feed" / "2026" / "edge"
    assert listed(channel / "target" / "qemux86-64") == _TARGET_RPMS
    assert (channel / "target" / "qemux86-64" / "snapshots-latest.json").is_file()
    assert not (channel / "snapshots-latest.json").exists(), "a channel-root pointer is read by nothing"


def test_sync_points_each_render_at_that_repos_staged_subtree(tmp_path, monkeypatch) -> None:
    """A repo renders from its own staged subtree, not from the stage root.

    Handing the renderer the whole stage root would make every repository
    contain every other repository's packages.
    """
    fake = install(monkeypatch)
    deploy, scripts = _deploy(tmp_path), _scripts(tmp_path)
    cfg = make_build_config(workspace=tmp_path, feed_dir=str(tmp_path / "feed"))

    sync(cfg, publish=FeedPublish(deploy_dir=deploy, scripts=scripts, release="2026", channel="edge", snapshot="SNAP"))

    staged_base = tmp_path / "feed-stage" / "2026" / "edge"
    renders = [argv for argv in fake.calls if "--subpath" in argv]
    assert len(renders) == 4
    for argv in renders:
        subpath = argv[argv.index("--subpath") + 1].removeprefix("snapshots/SNAP/").removeprefix(".next-")
        assert argv[argv.index("--staged") + 1] == str(staged_base / subpath)
    channel = tmp_path / "feed" / "2026" / "edge"
    assert listed(channel / "sdk" / "all") == _SDK_RPMS
    assert listed(channel / "target" / "qemux86-64") == _TARGET_RPMS
