"""Two machines' packages both stay in the release-global ``sdk/all``.

The renderer publishes exactly the staged tree it is handed. If a sync staged
only its own build, the second machine's render of ``sdk/all`` would REPLACE the
first machine's, and the shared toolchain repository would quietly shrink to
whatever was synced last. Nothing errors, dnf still resolves, the feed still
serves.

The channel's own list is what carries the first machine's packages into the
second sync. The stage is emptied by every sync, so the union must hold with the
stage in any state: as the sync left it, deleted, or filled by an older bakar.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from bakar.feed import FeedPublish, resolve_stage_root, sync
from bakar.feed_compose_source import primary_entries
from tests._feed_sync_fakes import install, listed, make_rpm
from tests.conftest import make_build_config

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

# Each machine declares the release-global toolchain repo plus its own target.
# all_avocadosdk is the arch key that stages into sdk/all, which is the
# repository the union property is about.
_MAP = (
    "all_avocadosdk=$releasever/sdk/all\n"
    "board=$releasever/target/{machine}/board\n"
    "repo=$releasever/sdk/all\n"
    "repo=$releasever/target/{machine}\n"
)
_MACHINES = ("qemux86-64", "imx93-frdm")


def _toolchain(machine: str) -> str:
    return f"toolchain-{machine}-1.0-r0.noarch.rpm"


def _deploy(tmp_path: Path, machine: str) -> Path:
    """A deploy dir for ``machine`` declaring sdk/all and its own target."""
    deploy = tmp_path / f"build-{machine}" / "tmp" / "deploy" / "rpm"
    make_rpm(deploy / "all_avocadosdk", f"toolchain-{machine}")
    make_rpm(deploy / "board", f"kernel-{machine}")
    (deploy / "avocado-repo.map").write_text(_MAP.format(machine=machine))
    return deploy


def _scripts(tmp_path: Path) -> Path:
    scripts = tmp_path / "meta-avocado" / "scripts"
    scripts.mkdir(parents=True)
    for name in ("repo-stage-rpms.sh", "render-pool-local.py"):
        (scripts / name).write_text("#!/bin/sh\nexit 0\n")
        (scripts / name).chmod(0o755)
    return scripts


def _stage_root(tmp_path: Path) -> Path:
    return resolve_stage_root(make_build_config(workspace=tmp_path, feed_dir=str(tmp_path / "feed")))


def _sync_machine(tmp_path: Path, scripts: Path, machine: str) -> None:
    """Sync ``machine`` with a config whose ``machine`` field is that machine.

    Varying the field, not just the deploy directory, matters: roots derived per
    machine would look shared if every config carried the same one.
    """
    cfg = make_build_config(
        workspace=tmp_path,
        feed_dir=str(tmp_path / "feed"),
        machine=machine,
    )
    sync(
        cfg,
        publish=FeedPublish(
            deploy_dir=_deploy(tmp_path, machine),
            scripts=scripts,
            release="2026",
            channel="edge",
            snapshot=f"SNAP-{machine}",
        ),
    )


def _assert_union(tmp_path: Path, prefix: str = "") -> None:
    """``sdk/all`` below ``prefix`` lists both machines' packages, and each one is there to download."""
    channel = tmp_path / "feed" / "2026" / "edge"
    subpath = f"{prefix}sdk/all"
    assert listed(channel / subpath) == sorted(_toolchain(m) for m in _MACHINES)
    for entry in primary_entries(channel / subpath, subpath):
        assert (channel / subpath / entry.href).resolve().is_file()


@pytest.mark.parametrize("stage", ["kept", "deleted"])
def test_two_machines_packages_both_stay_in_sdk_all(tmp_path, monkeypatch, stage: str) -> None:
    """The published list and the new snapshot hold both, whatever happened to the stage in between."""
    install(monkeypatch)
    scripts = _scripts(tmp_path)
    first, second = _MACHINES
    stage_root = _stage_root(tmp_path)

    _sync_machine(tmp_path, scripts, first)
    if stage == "deleted":
        # The sync left only the release directory in it.
        (stage_root / "2026").rmdir()
        stage_root.rmdir()
    assert stage_root.exists() is (stage == "kept")
    _sync_machine(tmp_path, scripts, second)

    _assert_union(tmp_path)
    _assert_union(tmp_path, f"snapshots/SNAP-{second}/")


def test_a_package_an_older_bakar_left_in_the_stage_is_not_published(tmp_path, monkeypatch) -> None:
    """Only the channel's list counts; what was merely staged was never announced."""
    install(monkeypatch)
    make_rpm(_stage_root(tmp_path) / "2026" / "edge" / "sdk" / "all", "stray")
    scripts = _scripts(tmp_path)

    for machine in _MACHINES:
        _sync_machine(tmp_path, scripts, machine)

    _assert_union(tmp_path)


def test_a_sync_empties_its_own_stage_and_no_other(tmp_path, monkeypatch) -> None:
    """Another channel of the release and the same channel of another release keep theirs."""
    install(monkeypatch)
    stage_root = _stage_root(tmp_path)
    others = [make_rpm(stage_root / pair / "sdk" / "all", "other") for pair in ("2026/lab", "2024/edge")]

    _sync_machine(tmp_path, _scripts(tmp_path), _MACHINES[0])

    assert not (stage_root / "2026" / "edge").exists()
    assert all(rpm.is_file() for rpm in others)


def test_a_second_machine_does_not_retarget_the_first_machines_repo(tmp_path, monkeypatch) -> None:
    """Each machine still renders its own target repo, at its own subpath.

    The union applies to the release-global repository. A machine's own target
    repository is private to it, and collapsing those onto one subpath would be
    the opposite failure - one machine's packages served as another's.
    """
    fake = install(monkeypatch)
    scripts = _scripts(tmp_path)

    for machine in _MACHINES:
        _sync_machine(tmp_path, scripts, machine)

    rendered = [
        argv[argv.index("--subpath") + 1].removeprefix(".next-")
        for argv in fake.calls
        if "--subpath" in argv and not argv[argv.index("--subpath") + 1].startswith("snapshots/")
    ]
    assert sorted(rendered) == ["sdk/all", "sdk/all", "target/imx93-frdm", "target/qemux86-64"]
    target = tmp_path / "feed" / "2026" / "edge" / "target"
    for machine in _MACHINES:
        assert listed(target / machine) == [f"kernel-{machine}-1.0-r0.noarch.rpm"]
