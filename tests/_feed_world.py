"""A fake host build tree for the feed refresh tests.

This is a test helper module, not a test module: it holds no test functions.
Import what a test needs directly::

    from tests._feed_world import HASH, World, make_rpm

``World`` builds a tmpdir with deploy, pkgdata and stamps, a ``RefreshRequest``
and call records. ``make_world`` wires the monkeypatches for a refresh run.
"""

from __future__ import annotations

import os
import shutil
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from bakar import feed, layers, run_discovery
from bakar.commands import _feed_refresh as refresh
from bakar.feed import refresh as feed_refresh

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    import pytest

HASH = "a" * 64


def make_rpm(  # noqa: PLR0913
    deploy: Path,
    arch: str,
    name: str,
    version: str = "1.0",
    release: str = "r0.1",
    mtime: float = 0,
) -> Path:
    path = deploy / arch / f"{name}-{version}-{release}.{arch}.rpm"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"rpm")
    if mtime:
        os.utime(path, (mtime, mtime))
    return path


class World:
    """A fake workspace: tmpdir with deploy/pkgdata/stamps, a delta root, and call records."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.head_only: bool | None = None
        self.view_files: list[str] = []
        self.createrepo_calls: list[Path] = []
        self.tmpdir = tmp_path / "tmpdir"
        self.deploy = self.tmpdir / "deploy" / "rpm"
        self.deploy.mkdir(parents=True)
        (self.deploy / "avocado-repo.map").write_text(
            "repo=$releasever/target/qemux86-64\ncore2_64=$releasever/target/qemux86-64/core2_64\n"
        )
        # meta-avocado shape: bsp_root is a build-<stem> directory INSIDE the workspace.
        self.workspace = tmp_path / "ws"
        self.cfg = SimpleNamespace(
            workspace=self.workspace,
            bsp_root=self.workspace / "build-qemux86-64",
            resolved_tmpdir=self.tmpdir,
            machine="avocado-qemux86-64",  # MACHINE / pkg arch, not the target slug
        )
        self.feed_root = tmp_path / "feed"
        self.req = feed_refresh.RefreshRequest(
            # SimpleNamespace stands in for BuildConfig.
            cfg=self.cfg,  # ty: ignore[invalid-argument-type]
            kas_yaml=tmp_path / "ws" / "meta-avocado" / "kas" / "m.yml",
            recipes=("htop",),
            feed_root=self.feed_root,
            sync_stage_root=tmp_path / "feed-stage",
            delta_root=tmp_path / "delta",
            work_root=tmp_path / "delta-work",
            release="2026",
            channel="edge",
            base_release="2025",
            base_channel="stable",
            base_snapshot_id="snap-1",
        )
        self.build_calls: list[list[str]] = []
        self.bitbake_runs = 0
        self.build_workspaces: list[object] = []
        self.guard_workspaces: list[object] = []
        self.build_exit = 0
        self.codename: str | None = None
        self.refusal: str | None = None
        self.feed_selections: list[object] = []
        self.events: list[str] = []
        self.during_build: list[Callable[[], None]] = []

    def recipe(
        self, name: str, packages: dict[str, str] | None = None, *, layer: str = "meta-oe", version: str = "1.0"
    ) -> None:
        """Create pkgdata (``packages`` maps pkg -> rpm name), a recipe file and one rpm per package.

        The pkgdata recipe file carries ``PACKAGES`` only, as oe-core writes it:
        the layer cannot come from pkgdata, so it is found from the recipe file.
        """
        packages = packages or {name: name}
        recipe_dir = self.workspace / "sources" / layer / "recipes" / name
        recipe_dir.mkdir(parents=True, exist_ok=True)
        (recipe_dir / f"{name}_1.0.bb").write_text("")
        arch_dir = self.tmpdir / "pkgdata" / "avocado-qemux86-64"
        (arch_dir / "runtime").mkdir(parents=True, exist_ok=True)
        (arch_dir / name).write_text(f"PACKAGES: {' '.join(packages)}\n")
        for pkg, rpm_name in packages.items():
            (arch_dir / "runtime" / pkg).write_text(f"PKG:{pkg}: {rpm_name}\nPKGE: 0\n")
            make_rpm(self.deploy, "core2_64", rpm_name, version=version, mtime=2_000_000)
        os.utime(self.deploy / "avocado-repo.map", (3_000_000, 3_000_000))

    def nativesdk_recipe(self, name: str, *, layer: str = "meta-oe", version: str = "2.6.0.git") -> list[str]:
        """Build only ``nativesdk-<name>`` of a BBCLASSEXTEND recipe; return its RPM names.

        The recipe file is ``<name>_1.0.bb`` (no ``nativesdk-`` file exists), the
        pkgdata sits under ``nativesdk-<name>`` and the RPMs land in the
        ``x86_64_avocadosdk`` arch directory, as for a recipe whose target form
        was never built.
        """
        recipe_dir = self.workspace / "sources" / layer / "recipes" / name
        recipe_dir.mkdir(parents=True, exist_ok=True)
        (recipe_dir / f"{name}_1.0.bb").write_text("")
        sdk = f"nativesdk-{name}"
        packages = [sdk, f"{sdk}-dev", f"{sdk}-dbg"]
        arch_dir = self.tmpdir / "pkgdata" / "x86_64-nativesdk"
        (arch_dir / "runtime").mkdir(parents=True, exist_ok=True)
        (arch_dir / sdk).write_text(f"PACKAGES: {' '.join(packages)}\n")
        for pkg in packages:
            (arch_dir / "runtime" / pkg).write_text(f"PKG:{pkg}: {pkg}\nPKGE: 0\n")
            make_rpm(self.deploy, "x86_64_avocadosdk", pkg, version=version, release="r0.0", mtime=2_000_000)
        os.utime(self.deploy / "avocado-repo.map", (3_000_000, 3_000_000))
        return packages

    def mc_recipe(
        self, mc: str, name: str, packages: dict[str, str], *, version: str = "6.8.12", release: str = "r0.1"
    ) -> Path:
        """Build ``name`` in multiconfig ``mc``; return that multiconfig's tmpdir.

        As a multiconfig with ``TMPDIR = "${TOPDIR}/tmp-<mc>"`` writes it: the
        pkgdata sits in ``tmp-<mc>`` beside the primary tmpdir, and the RPMs are
        in the shared primary deploy tree. Each runtime file carries ``PKGV`` and
        ``PKGR``, as oe-core's ``emit_pkgdata`` writes them. The recipe file is
        created only when missing, so the same recipe can also be built in the
        primary multiconfig.
        """
        recipe_dir = self.workspace / "sources" / "meta-oe" / "recipes" / name
        recipe_dir.mkdir(parents=True, exist_ok=True)
        (recipe_dir / f"{name}_1.0.bb").touch()
        mc_tmpdir = self.tmpdir.parent / f"tmp-{mc}"
        arch_dir = mc_tmpdir / "pkgdata" / "avocado-jetson"
        (arch_dir / "runtime").mkdir(parents=True, exist_ok=True)
        (arch_dir / name).write_text(f"PACKAGES: {' '.join(packages)}\n")
        for pkg, rpm_name in packages.items():
            (arch_dir / "runtime" / pkg).write_text(
                f"PN: {name}\nPKGV: {version}\nPKGR: {release}\nPKG:{pkg}: {rpm_name}\nPKGE: 0\n"
            )
            make_rpm(self.deploy, "core2_64", rpm_name, version=version, release=release, mtime=2_000_000)
        os.utime(self.deploy / "avocado-repo.map", (3_000_000, 3_000_000))
        return mc_tmpdir

    def stamp(self, recipe: str, pv: str = "1.0") -> None:
        d = self.tmpdir / "stamps" / "core2-64" / recipe
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{pv}.do_package_write_rpm.{HASH}").write_text("")

    def builder(self, targets: list[str], **kw: Any) -> Any:
        self.events.append("build")
        self.build_calls.append(list(targets))
        self.build_workspaces.append(kw.get("workspace"))
        for hook in self.during_build:
            hook()
        self.feed_selections.append(kw.get("feed_selection"))
        pair_check = kw.get("pair_check")
        if pair_check is not None and self.refusal is None:
            pair_refusal = pair_check(self.codename)
            if pair_refusal is not None:
                return SimpleNamespace(exit_code=1, run_id="run-1", codename=None, refusal=pair_refusal)
        self.bitbake_runs += 1
        return SimpleNamespace(exit_code=self.build_exit, run_id="run-1", codename=self.codename, refusal=self.refusal)

    def run(self, req: feed_refresh.RefreshRequest | None = None, **kw: Any) -> feed_refresh.RefreshResult:
        return refresh.run_refresh(req or self.req, builder=self.builder, **kw)


def make_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    """A ``World`` with the live-run check, scripts dir, layer hashes, sync and createrepo faked."""
    w = World(tmp_path)
    w.codename = "2026/edge"

    def fake_live(path: Path, **_k: Any) -> list:
        w.guard_workspaces.append(path)
        return []

    monkeypatch.setattr(run_discovery, "live_workspace_runs", fake_live)
    monkeypatch.setattr(refresh.feed_ops, "scripts_dir", lambda _y: tmp_path / "scripts")
    monkeypatch.setattr(
        layers,
        "collect_layer_hashes",
        lambda _cfg: [layers.LayerHash(repo="meta-oe", short_hash="abc123def456", branch="")],
    )

    def fake_sync(_cfg: object, *, publish: feed.FeedPublish, feed_root: Path, stage_root: Path, **_kw: Any) -> dict:
        w.events.append("sync")
        w.head_only = publish.head_only
        w.view_files = sorted(str(p.relative_to(publish.deploy_dir)) for p in publish.deploy_dir.rglob("*.rpm"))
        chan = feed.channel_root(feed_root, release=publish.release, channel=publish.channel)
        staged = feed.channel_root(stage_root, release=publish.release, channel=publish.channel)
        # Like the real sync: RPMs are staged per repo root, the delta gets the
        # pooled shape (repodata only, RPMs in _pkgs), and publishing is additive.
        for rpm in publish.deploy_dir.rglob("*.rpm"):
            dest = staged / "target" / "qemux86-64" / rpm.parent.name / rpm.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(rpm, dest)
            pooled = chan / "_pkgs" / "09" / f"{rpm.name}.sha"
            pooled.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(rpm, pooled.with_suffix(".rpm"))
        (chan / "target" / "qemux86-64" / "repodata").mkdir(parents=True, exist_ok=True)
        (chan / "target" / "qemux86-64" / "repodata" / "pooled-primary.xml.gz").write_bytes(b"pooled")
        return {
            "snapshot": None if publish.head_only else "snap-x",
            "channel_root": chan,
            "repos": ["target/qemux86-64"],
        }

    def fake_createrepo(repo: Path) -> None:
        """Stand-in for createrepo_c: a primary with the package count and hrefs relative to ``repo``."""
        w.createrepo_calls.append(repo)
        rpms = sorted(repo.rglob("*.rpm"))
        pkgs = "".join(f'<package type="rpm"><location href="{p.relative_to(repo)}"/></package>' for p in rpms)
        (repo / "repodata").mkdir(exist_ok=True)
        (repo / "repodata" / "primary.xml").write_text(f'<metadata packages="{len(rpms)}">{pkgs}</metadata>')

    monkeypatch.setattr(refresh.feed, "sync", fake_sync)
    monkeypatch.setattr(feed_refresh, "_createrepo", fake_createrepo)
    return w
