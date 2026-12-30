"""A self-contained repository survives ``bakar feed gc``: no pool, so nothing to reclaim or dangle."""

from __future__ import annotations

import shutil
import subprocess
from typing import TYPE_CHECKING

import pytest

from bakar.feed import channel_root
from bakar.feed import retention as feed_retention
from bakar.feed.importer import ImportRequest, import_directory

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        shutil.which("createrepo_c") is None or shutil.which("rpmbuild") is None,
        reason="needs createrepo_c and rpmbuild: createrepo_c rejects a payload that is not a real RPM",
    ),
]

_REPO = "target/imx93-ext"
_KEEP = 3


def _build_source(root: Path, names: tuple[str, ...]) -> tuple[Path, list[str]]:
    """A source directory of real noarch RPMs indexed by real ``createrepo_c`` (sha256 checksums)."""
    source = root / "source"
    source.mkdir(parents=True)
    for name in names:
        spec = root / f"{name}.spec"
        spec.write_text(
            f"Name: {name}\nVersion: 1.0\nRelease: r0\nSummary: t\nLicense: MIT\nBuildArch: noarch\n"
            "%description\nt\n%install\nmkdir -p %{buildroot}/usr/share\necho hi > %{buildroot}/usr/share/x.txt\n"
            "%files\n/usr/share/x.txt\n"
        )
        subprocess.run(
            ["rpmbuild", "-bb", "--define", f"_topdir {root}/top", "--define", f"_rpmdir {root}/out", str(spec)],
            check=True,
            capture_output=True,
        )
    for rpm in (root / "out").rglob("*.rpm"):
        shutil.copy2(rpm, source / rpm.name)
    subprocess.run(["createrepo_c", "--checksum", "sha256", str(source)], check=True, capture_output=True)
    names_out = sorted(p.name for p in source.glob("*.rpm"))
    assert len(names_out) == len(names)
    return source, names_out


def _import(tmp_path: Path) -> tuple[Path, Path, list[str]]:
    source, names = _build_source(tmp_path / "s1", ("gca", "gcb"))
    feed_root = tmp_path / "feed"
    import_directory(
        ImportRequest(
            source_dir=source,
            release="r1",
            channel="dev",
            repo=_REPO,
            feed_root=feed_root,
            stage_root=tmp_path / "stage",
            scripts=tmp_path / "scripts",
            label="lbl",
            layout="self-contained",
        )
    )
    return feed_root, channel_root(feed_root, release="r1", channel="dev"), names


def test_gc_plans_no_pool_removal_and_audit_is_clean(tmp_path: Path) -> None:
    feed_root, channel, names = _import(tmp_path)
    repo_dir = channel / _REPO
    assert all((repo_dir / name).is_file() for name in names)

    plan = feed_retention.plan_retention(channel, feed_root=feed_root, keep=_KEEP)
    assert plan.orphan_pool == []
    assert plan.unreadable_primaries == []

    dangling, unreadable = feed_retention.audit_references(feed_root)
    assert dangling == []
    assert unreadable == []


def test_every_rpm_survives_apply_retention(tmp_path: Path) -> None:
    feed_root, channel, names = _import(tmp_path)
    repo_dir = channel / _REPO

    plan = feed_retention.plan_retention(channel, feed_root=feed_root, keep=_KEEP)
    result = feed_retention.apply_retention(plan, feed_root=feed_root, confirm=True)

    assert result.removed_pool == []
    assert result.audit_clean
    assert all((repo_dir / name).is_file() for name in names)
