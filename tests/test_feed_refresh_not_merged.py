"""A delta refresh is not merged: it lists its own packages and gets no extension repository.

``publish_delta`` runs the real ``feed.sync`` here; only the programs it starts
are stand-ins.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from bakar import feed
from bakar.feed import refresh as feed_refresh
from tests._feed_sync_fakes import install, listed, make_rpm

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

ROOT = "target/ma"
RECIPE_A = {"alpha": ["alpha-1.0-r0.noarch.rpm"]}
RECIPE_B = {"beta": ["beta-1.0-r0.noarch.rpm"], "beta-dev": ["beta-dev-1.0-r0.noarch.rpm"]}


def _publish(req: feed_refresh.RefreshRequest, deploy: Path, rpms: dict[str, list[str]], recipe: str) -> dict:
    sync, channel_dir = feed_refresh.publish_delta(
        req,
        deploy=deploy,
        scripts=req.feed_root.parent / "scripts",
        own_names=frozenset(rpms),
        rpms=rpms,
        entries=[],
        recipes=(recipe,),
        run_id=f"run-{recipe}",
    )
    assert channel_dir == feed.channel_root(req.delta_root, release=req.release, channel=req.channel)
    return sync


def _lists(channel_dir: Path) -> dict[str, list[str]]:
    """Every repository below ``channel_dir`` with the packages it lists."""
    repos = (p.parent.parent for p in channel_dir.rglob("repodata/repomd.xml"))
    return {repo.relative_to(channel_dir).as_posix(): listed(repo) for repo in repos}


@pytest.mark.parametrize("snapshot", [False, True], ids=["head-only", "snapshot"])
def test_a_second_delta_lists_only_its_own_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, snapshot: bool
) -> None:
    install(monkeypatch)
    deploy = tmp_path / "tmpdir" / "deploy" / "rpm"
    for names in (*RECIPE_A, *RECIPE_B):
        make_rpm(deploy / "noarch", names)
    (deploy / "avocado-repo.map").write_text(f"repo=$releasever/{ROOT}\nnoarch=$releasever/{ROOT}\n")
    req = feed_refresh.RefreshRequest(
        # The sync is given both roots, so it reads nothing from the configuration.
        cfg=SimpleNamespace(),  # ty: ignore[invalid-argument-type]
        kas_yaml=tmp_path / "m.yml",
        recipes=("alpha",),
        feed_root=tmp_path / "feed",
        sync_stage_root=tmp_path / "feed-stage",
        delta_root=tmp_path / "delta",
        work_root=tmp_path / "delta-work",
        snapshot=snapshot,
    )

    _publish(req, deploy, RECIPE_A, "alpha")
    sync = _publish(req, deploy, RECIPE_B, "beta")

    own = sorted(f for files in RECIPE_B.values() for f in files)
    expected = {ROOT: own}
    if snapshot:
        expected[f"snapshots/{sync['snapshot']}/{ROOT}"] = own
    else:
        assert sync["snapshot"] is None
    assert _lists(feed.channel_root(req.delta_root, release=req.release, channel=req.channel)) == expected
    assert [p for p in tmp_path.rglob("*-ext") if p.is_dir()] == []
