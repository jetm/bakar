"""Run a feed sync with the real meta-avocado scripts and real packages.

Skipped only when ``BAKAR_META_AVOCADO_SCRIPTS`` is unset. When it names a
scripts directory, a missing script, ``createrepo_c`` or ``rpmbuild`` fails the
tests, so a run that asked for them cannot pass with nothing run.

The stand-ins of ``tests/_feed_sync_fakes.py`` only imitate these tools. The
behaviour the merge rests on (``createrepo_c`` following a link to an already
published package, and dropping one that points nowhere) is checked here.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from bakar import feed
from bakar.feed import compose_source as feed_compose_source
from bakar.feed import merge as feed_merge
from bakar.feed import retention as feed_retention
from bakar.feed import selfcontained as feed_selfcontained

_SCRIPTS_VAR = "BAKAR_META_AVOCADO_SCRIPTS"
_RELEASE = "2026"
_CHANNEL = "lab"
_RPMBUILD_TIMEOUT = 20
# Read at import: the autouse home isolation removes ``BAKAR_*`` before each test.
_SCRIPTS = os.environ.get(_SCRIPTS_VAR)

# devtool-debt: CI has no rpmbuild, createrepo_c or meta-avocado checkout, so these tests skip there.
# Ceiling: the merge is checked against the real tools only where somebody sets
# BAKAR_META_AVOCADO_SCRIPTS; CI runs the stand-ins alone.
# Upgrade trigger: the CI image gains the two tools and a meta-avocado checkout.
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(_SCRIPTS is None, reason=f"{_SCRIPTS_VAR} is not set"),
]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _entries(repo_dir: Path) -> list[feed_compose_source.PrimaryEntry]:
    return feed_compose_source.primary_entries(repo_dir, repo_dir.name)


def _names(repo_dir: Path) -> list[str]:
    return sorted(e.name for e in _entries(repo_dir))


def _tree(root: Path, *, skip: tuple[str, ...] = ()) -> dict[str, str]:
    """Digest of every file below ``root``, without the top-level directories in ``skip``."""
    return {
        str(p.relative_to(root)): _sha256(p)
        for p in sorted(root.rglob("*"))
        if p.is_file() and p.relative_to(root).parts[0] not in skip
    }


@dataclass
class _Lab:
    """A scratch feed, the builds published into it and every package made for it."""

    top: Path
    scripts: Path
    rpmbuild: str
    built: set[str] = field(default_factory=set)

    @property
    def channel(self) -> Path:
        return self.top / "feed" / _RELEASE / _CHANNEL

    @property
    def stage(self) -> Path:
        return self.top / "feed-stage"

    def deploy_dir(self, machine: str) -> Path:
        return self.top / f"deploy-{machine}"

    def rpm(self, name: str, dest: Path, *, version: str = "1.0", summary: str = "t") -> Path:
        """Build a tiny real package into ``dest``, replacing a file of the same name."""
        work = self.top / "rpmbuild"
        work.mkdir(exist_ok=True)
        spec = work / f"{name}.spec"
        spec.write_text(
            f"Name: {name}\nVersion: {version}\nRelease: r0\nSummary: {summary}\nLicense: MIT\n"
            "BuildArch: noarch\n%description\nt\n%files\n"
        )
        command = [self.rpmbuild, "-bb", "--quiet"]
        for macro, value in (("_topdir", work), ("_tmppath", work), ("_rpmdir", work / "out")):
            command += ["--define", f"{macro} {value}"]
        log = work / "rpmbuild.log"
        with log.open("wb") as sink:
            proc = subprocess.run(
                [*command, str(spec)],
                stdout=sink,
                stderr=subprocess.STDOUT,
                timeout=_RPMBUILD_TIMEOUT,
                start_new_session=True,
                check=False,
            )
        assert proc.returncode == 0, log.read_text(errors="replace")
        built = work / "out" / "noarch" / f"{name}-{version}-r0.noarch.rpm"
        dest.mkdir(parents=True, exist_ok=True)
        landed = built.replace(dest / built.name)
        self.built.add(_sha256(landed))
        return landed

    def deploy(self, machine: str) -> None:
        """Write a finished build of ``machine``: one package for each of its three repositories."""
        root = self.deploy_dir(machine)
        self.rpm(f"sdk-tool-{machine}", root / "all_avocadosdk")
        self.rpm(f"app-{machine}", root / "noarch")
        self.rpm(f"sdkm-{machine}", root / "sdk_noarch")
        (root / "avocado-repo.map").write_text(
            "all_avocadosdk=$releasever/sdk/all\n"
            f"noarch=$releasever/target/{machine}/noarch\n"
            f"sdk_noarch=$releasever/sdk/{machine}/noarch\n"
            f"repo=$releasever/sdk/all\nrepo=$releasever/target/{machine}\nrepo=$releasever/sdk/{machine}\n"
            f"repo=$releasever/target/{machine}-ext\n"
        )

    def sync(self, machine: str, snapshot: str) -> dict[str, Any]:
        return feed.sync_paths(
            roots=feed.FeedRoots(feed_root=self.top / "feed", stage_root=self.stage),
            publish=feed.FeedPublish(
                deploy_dir=self.deploy_dir(machine),
                scripts=self.scripts,
                release=_RELEASE,
                channel=_CHANNEL,
                snapshot=snapshot,
            ),
        )

    def assert_sound(self) -> None:
        """The pool holds each package once, under its own digest, and no reference dangles."""
        pooled = list((self.channel / "_pkgs").rglob("*.rpm"))
        assert sorted(_sha256(p) for p in pooled) == sorted(self.built)
        assert [p for p in pooled if p.stem != _sha256(p)] == []
        dangling, unreadable = feed_retention.audit_references(self.top / "feed")
        assert dangling == []
        assert unreadable == []


@pytest.fixture
def lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Lab:
    scripts = Path(_SCRIPTS or "")
    for name in ("repo-stage-rpms.sh", "render-pool-local.py"):
        if not os.access(scripts / name, os.X_OK):
            pytest.fail(f"{_SCRIPTS_VAR} is set but {scripts / name} is missing or not executable")
    tools = {name: shutil.which(name) for name in ("createrepo_c", "rpmbuild")}
    missing = [name for name, path in tools.items() if path is None]
    if missing:
        pytest.fail(f"{_SCRIPTS_VAR} is set but not on the search path: {', '.join(missing)}")
    # The render script and createrepo_c work below TMPDIR.
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()
    monkeypatch.setenv("TMPDIR", str(tmpdir))
    made = _Lab(top=tmp_path, scripts=scripts.resolve(), rpmbuild=str(tools["rpmbuild"]))
    made.deploy("ma")
    return made


def test_a_second_machine_keeps_the_first(lab: _Lab) -> None:
    chan = lab.channel
    lab.deploy("mb")

    lab.sync("ma", "20260101T000000Z")

    assert _names(chan / "sdk/all") == ["sdk-tool-ma"]
    assert _names(chan / "target/ma-ext") == []
    assert _names(chan / "snapshots/20260101T000000Z/target/ma-ext") == []
    assert lab.stage.is_dir()
    assert not (lab.stage / _RELEASE / _CHANNEL).exists()
    (carried_before,) = _entries(chan / "sdk/all")

    lab.sync("mb", "20260102T000000Z")

    assert _names(chan / "sdk/all") == ["sdk-tool-ma", "sdk-tool-mb"]
    assert _names(chan / "snapshots/20260102T000000Z/sdk/all") == ["sdk-tool-ma", "sdk-tool-mb"]
    (carried,) = [e for e in _entries(chan / "sdk/all") if e.name == "sdk-tool-ma"]
    assert (carried.checksum, carried.href) == (carried_before.checksum, carried_before.href)
    assert _names(chan / "target/mb-ext") == []
    assert not (lab.stage / _RELEASE / _CHANNEL).exists()
    lab.assert_sound()


def test_a_rebuild_replaces_and_a_moved_version_is_added(lab: _Lab) -> None:
    noarch = lab.deploy_dir("ma") / "noarch"
    lab.sync("ma", "20260101T000000Z")
    (first,) = _entries(lab.channel / "target/ma")

    lab.rpm("app-ma", noarch, summary="rebuilt")
    lab.sync("ma", "20260102T000000Z")

    (rebuilt,) = _entries(lab.channel / "target/ma")
    assert rebuilt.version == first.version
    assert rebuilt.checksum != first.checksum

    (noarch / "app-ma-1.0-r0.noarch.rpm").unlink()
    lab.rpm("app-ma", noarch, version="2.0")
    lab.sync("ma", "20260103T000000Z")

    listed = sorted((e.version, e.checksum) for e in _entries(lab.channel / "target/ma"))
    assert [version for version, _ in listed] == ["1.0", "2.0"]
    assert listed[0][1] == rebuilt.checksum
    lab.assert_sound()


def test_a_snapshot_holds_a_filled_extension_and_a_repository_not_built(lab: _Lab) -> None:
    chan = lab.channel
    lab.sync("ma", "20260101T000000Z")
    extra = lab.rpm("ext-pkg", lab.top / "extsrc")
    feed_selfcontained.write_repository(chan / "target/ma-ext", {extra.name: extra})
    ext_before = _tree(chan / "target/ma-ext")
    sdk_before = _tree(chan / "sdk/ma")
    shutil.rmtree(lab.deploy_dir("ma") / "sdk_noarch")

    result = lab.sync("ma", "20260102T000000Z")

    snap = chan / "snapshots/20260102T000000Z"
    assert _names(snap / "target/ma-ext") == ["ext-pkg"]
    (entry,) = _entries(snap / "target/ma-ext")
    assert (snap / "target/ma-ext" / entry.href).resolve().is_file()
    assert _tree(chan / "target/ma-ext") == ext_before
    assert _names(snap / "sdk/ma") == ["sdkm-ma"]
    assert result["unstaged"] == []
    assert _tree(chan / "sdk/ma") == sdk_before
    lab.assert_sound()


@pytest.mark.parametrize("where", ["snapshot", "published"])
def test_a_link_to_nowhere_fails_the_sync_and_shortens_no_list(
    lab: _Lab, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    chan = lab.channel
    lab.deploy("mb")
    lab.sync("ma", "20260101T000000Z")
    lab.sync("mb", "20260102T000000Z")
    lab.rpm("sdk-new-mb", lab.deploy_dir("mb") / "all_avocadosdk")
    # A failed sync may add to the pool and to its own snapshot.
    before = _tree(chan, skip=("snapshots", "_pkgs"))
    real_render = feed.render_repo
    broken: list[str] = []

    def render(*, scripts: Path, staged: Path, channel_root: Path, subpath: str, timeout: float | None = None) -> None:
        if subpath.startswith("snapshots/") == (where == "snapshot") and subpath.endswith("sdk/all"):
            link = next(p for p in sorted(staged.rglob("*.rpm")) if p.is_symlink())
            link.unlink()
            link.symlink_to(lab.top / "nowhere" / "gone.rpm")
            broken.append(link.name)
        real_render(scripts=scripts, staged=staged, channel_root=channel_root, subpath=subpath, timeout=timeout)

    with monkeypatch.context() as patch:
        patch.setattr(feed, "render_repo", render)
        with pytest.raises(feed_merge.FeedMergeError, match="missing: sdk-tool-ma"):
            lab.sync("mb", "20260103T000000Z")

    assert broken == ["sdk-tool-ma-1.0-r0.noarch.rpm"]
    # Every index, package list and pointer outside the snapshots is as it was.
    assert _tree(chan, skip=("snapshots", "_pkgs")) == before

    lab.sync("mb", "20260104T000000Z")

    assert _names(chan / "sdk/all") == ["sdk-new-mb", "sdk-tool-ma", "sdk-tool-mb"]
    lab.assert_sound()


def test_a_kill_before_the_index_rename_leaves_the_old_list(lab: _Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    chan = lab.channel
    lab.deploy("mb")
    lab.sync("ma", "20260101T000000Z")
    lab.sync("mb", "20260102T000000Z")
    lab.rpm("sdk-new-ma", lab.deploy_dir("ma") / "all_avocadosdk")
    repo = chan / "sdk/all"
    index = repo / "repodata" / "repomd.xml"
    index_before = index.read_bytes()
    files_before = set((repo / "repodata").iterdir())
    pointer = chan / "target/ma/snapshots-latest.json"
    pointer_before = pointer.read_bytes()
    real_replace = Path.replace

    def replace(self: Path, target: Path) -> Path:
        if self.name == "repomd.xml" and ".next-sdk" in self.parts:
            raise OSError("killed")
        return real_replace(self, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", replace)
        with pytest.raises(feed_merge.FeedMergeError, match="killed"):
            lab.sync("ma", "20260103T000000Z")

    # The new metadata files had moved in, so the failure is between them and the index.
    assert set((repo / "repodata").iterdir()) > files_before
    assert index.read_bytes() == index_before
    assert pointer.read_bytes() == pointer_before
    assert _names(repo) == ["sdk-tool-ma", "sdk-tool-mb"]
    assert [e.href for e in _entries(repo) if not (repo / e.href).resolve().is_file()] == []

    lab.sync("ma", "20260104T000000Z")

    assert _names(repo) == ["sdk-new-ma", "sdk-tool-ma", "sdk-tool-mb"]
    assert list(chan.glob(".next-*")) == []
    lab.assert_sound()


def test_an_unreadable_list_refuses_before_any_write(lab: _Lab) -> None:
    lab.sync("ma", "20260101T000000Z")
    (lab.channel / "sdk/all/repodata/repomd.xml").write_bytes(b"<repomd")
    marker = lab.stage / _RELEASE / _CHANNEL / "keep"
    marker.mkdir(parents=True)
    before = _tree(lab.top / "feed")

    with pytest.raises(feed_merge.FeedMergeError, match="cannot read what repository 'sdk/all' publishes"):
        lab.sync("ma", "20260102T000000Z")

    assert _tree(lab.top / "feed") == before
    assert marker.is_dir()
