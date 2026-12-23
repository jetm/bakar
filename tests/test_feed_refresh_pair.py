from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING

import pytest

from bakar import feed
from bakar.feed_refresh import RefreshFailedError, resolve_publish_pair
from tests._feed_world import World, make_world
from tests.test_feed_describe import Host

if TYPE_CHECKING:
    from pathlib import Path

CONFIGURED = "avocado-qemux86-64"
BUILT = "avocado-qemuarm64"


def test_equal_pair_has_no_warning() -> None:
    assert resolve_publish_pair("r1", "stable", "r1", "stable") == ("r1", "stable", ())


def test_different_channel_is_kept_with_warning() -> None:
    release, channel, warnings = resolve_publish_pair("r1", "stable", "r1", "dev")
    assert (release, channel) == ("r1", "dev")
    assert len(warnings) == 1
    assert "r1/stable" in warnings[0]
    assert "consumers must name this delta's path" in warnings[0]


def test_different_release_is_refused() -> None:
    with pytest.raises(RefreshFailedError) as exc:
        resolve_publish_pair("r1", "stable", "r2", "stable")
    msg = str(exc.value)
    assert "requested release r2 but the build declares r1/stable" in msg
    assert "separate per release" in msg
    assert "the previous delta is untouched" in msg


def test_nothing_requested_uses_declared() -> None:
    assert resolve_publish_pair("r1", "stable", None, None) == ("r1", "stable", ())


@pytest.mark.parametrize("value", ["", ".", "..", "../x", "a/b", "a\\b", "a\0b"])
@pytest.mark.parametrize("which", ["release", "channel"])
def test_requested_values_must_be_single_directory_names(which: str, value: str) -> None:
    release, channel = (value, None) if which == "release" else (None, value)
    with pytest.raises(RefreshFailedError, match=rf"requested {which} .* single directory name"):
        resolve_publish_pair(None, None, release, channel)


def test_nothing_declared_uses_requested_then_none() -> None:
    assert resolve_publish_pair(None, None, "r2", "dev") == ("r2", "dev", ())
    assert resolve_publish_pair(None, None, None, None) == (None, None, ())


# --- the machine whose test data decides the pair, and whose target the delta names --------------------------


def _testdata(deploy_root: Path, machine: str, codename: str, mtime: int) -> None:
    path = deploy_root / "images" / machine / f"image-{machine}.testdata.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"DISTRO_CODENAME": codename}))
    os.utime(path, (mtime, mtime))


def _two_targets(deploy: Path) -> None:
    repo_map = deploy / "avocado-repo.map"
    repo_map.write_text("repo=$releasever/target/qemux86-64\nrepo=$releasever/target/qemuarm64\n")
    os.utime(repo_map, (3_000_000, 3_000_000))


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    monkeypatch.delenv("KAS_MACHINE", raising=False)
    return make_world(tmp_path, monkeypatch)


@pytest.mark.parametrize("exported", [BUILT, None])
def test_refresh_reads_the_release_from_the_built_machine_not_newer_test_data(
    world: World, monkeypatch: pytest.MonkeyPatch, exported: str | None
) -> None:
    built, other = (BUILT, CONFIGURED) if exported else (CONFIGURED, BUILT)
    if exported:
        monkeypatch.setenv("KAS_MACHINE", exported)
    world.recipe("htop")
    # A codename the build reports but cannot name a pair sends the refresh to the image test data.
    world.codename = "unusable"
    _testdata(world.tmpdir / "deploy", built, "2027/stable", 1_000_000)
    _testdata(world.tmpdir / "deploy", other, "2026/edge", 2_000_000)

    try:
        world.run(requested_release="2027", requested_channel="stable")
    except RefreshFailedError as exc:
        pytest.fail(f"another machine's test data decided the release: {exc}")

    assert (feed.channel_root(world.req.delta_root, release="2027", channel="stable") / "recipe-map.json").is_file()


def test_refresh_targets_the_built_machine(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KAS_MACHINE", BUILT)
    world.recipe("htop")
    _two_targets(world.deploy)

    world.run()

    chan = feed.channel_root(world.req.delta_root, release="2026", channel="edge")
    (entry,) = json.loads((chan / "recipe-map.json").read_text())["entries"]
    assert entry["machine"] == "qemuarm64"


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


def _record_machine(host: Host, machine: str) -> None:
    events = host.run_dir / "events.jsonl"
    events.write_text(events.read_text().replace(f'"machine": "{CONFIGURED}"', f'"machine": "{machine}"'))


def test_describe_reads_the_release_from_the_recorded_machine(host: Host) -> None:
    _record_machine(host, BUILT)
    _testdata(host.deploy_root, BUILT, "2027/stable", 1_000_000)
    _testdata(host.deploy_root, CONFIGURED, "2028/edge", 4_000_000_000)

    doc = host.describe()

    assert (doc.release, doc.channel) == ("2027", "stable")


def test_describe_entries_target_the_recorded_machine(host: Host) -> None:
    _record_machine(host, BUILT)
    _two_targets(host.world.deploy)

    (entry,) = host.describe().entries

    assert entry.machine == "qemuarm64"
