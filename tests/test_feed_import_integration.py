"""Run ``bakar feed import`` against real rpm-md sets and the real render script.

Skipped unless all of these hold:

* ``createrepo_c`` is on the search path;
* ``BAKAR_META_AVOCADO_SCRIPTS`` names a meta-avocado scripts directory (the one
  holding ``render-pool-local.py``);
* ``BAKAR_IMPORT_RPM_SETS`` names a directory holding one subdirectory per
  target, each with RPMs and rpm-md metadata.

The sets are private and must never be committed: neither their RPMs nor their
names belong in the tree.
"""

from __future__ import annotations

import gzip
import hashlib
import http.server
import os
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import pytest
from defusedxml import ElementTree as ET  # noqa: N817 - ET for ElementTree is the established convention

from bakar import feed
from bakar.feed import index as feed_index
from bakar.feed import mirror_meta as feed_mirror_meta
from bakar.feed import retention as feed_retention
from bakar.feed.importer import ImportRequest, ImportResult, import_directory

pytestmark = [pytest.mark.integration]

_RELEASE = "2026"
_CHANNEL = "private"
_COMMON_NS = "{http://linux.duke.edu/metadata/common}"
_DNF_TIMEOUT = 300


@dataclass(frozen=True, slots=True)
class _Imported:
    channel_dir: Path
    sets: dict[str, Path]
    first: dict[str, ImportResult]
    second: dict[str, ImportResult]


def _rpm_digests(directory: Path) -> set[str]:
    """sha256 of every RPM in ``directory``; the pooled repository names RPMs by digest, not by file name."""
    return {hashlib.sha256(p.read_bytes()).hexdigest() for p in directory.glob("*.rpm")}


def _primary_path(repo_dir: Path) -> Path:
    body = (repo_dir / "repodata" / "repomd.xml").read_bytes()
    return repo_dir / feed_mirror_meta.parse_repomd(body).primary.href


def _primary_entries(repo_dir: Path) -> list[feed_mirror_meta.PackageEntry]:
    index = feed_mirror_meta.parse_repomd((repo_dir / "repodata" / "repomd.xml").read_bytes())
    primary = index.primary
    with (repo_dir / primary.href).open("rb") as stream:
        return list(feed_mirror_meta.iter_primary(stream, href=primary.href, open_size=primary.open_size))


def _primary_packages(repo_dir: Path) -> set[tuple[str, str]]:
    """(name, arch) pairs of a repository's primary listing."""
    with gzip.open(_primary_path(repo_dir)) as stream:
        root = ET.parse(stream).getroot()
    return {
        (pkg.findtext(f"{_COMMON_NS}name") or "", pkg.findtext(f"{_COMMON_NS}arch") or "")
        for pkg in root.iter(f"{_COMMON_NS}package")
    }


# devtool-debt: these tests skip when createrepo_c, dnf5 or the private RPM sets are absent.
# Ceiling: none of the six tests runs in an environment without the private sets,
# so the real import path is unchecked there.
# Upgrade trigger: a fixture-built RPM set that needs no private data lands.
@pytest.fixture(scope="module")
def imported(tmp_path_factory: pytest.TempPathFactory) -> _Imported:
    if shutil.which("createrepo_c") is None:
        pytest.skip("createrepo_c is not on the search path")
    scripts_env = os.environ.get("BAKAR_META_AVOCADO_SCRIPTS")
    sets_env = os.environ.get("BAKAR_IMPORT_RPM_SETS")
    if not scripts_env:
        pytest.skip("BAKAR_META_AVOCADO_SCRIPTS is not set")
    if not sets_env:
        pytest.skip("BAKAR_IMPORT_RPM_SETS is not set")
    scripts = Path(scripts_env)
    sets_root = Path(sets_env)
    if not scripts.is_dir():
        pytest.skip("BAKAR_META_AVOCADO_SCRIPTS is not a directory")
    if not sets_root.is_dir():
        pytest.skip("BAKAR_IMPORT_RPM_SETS is not a directory")
    sets = {p.name: p for p in sorted(sets_root.iterdir()) if p.is_dir()}
    if not sets:
        pytest.skip("BAKAR_IMPORT_RPM_SETS holds no subdirectory")

    base = tmp_path_factory.mktemp("feed-import")
    feed_root = base / "feed"
    stage_root = base / "stage"
    stage_root.mkdir()

    def run(name: str, source: Path) -> ImportResult:
        return import_directory(
            ImportRequest(
                source_dir=source,
                release=_RELEASE,
                channel=_CHANNEL,
                repo=f"target/{name}-ext",
                feed_root=feed_root,
                stage_root=stage_root,
                scripts=scripts,
            )
        )

    first = {name: run(name, source) for name, source in sets.items()}
    second = {name: run(name, source) for name, source in sets.items()}
    channel_dir = feed.channel_root(feed_root, release=_RELEASE, channel=_CHANNEL)
    return _Imported(channel_dir=channel_dir, sets=sets, first=first, second=second)


def test_pool_holds_every_rpm(imported: _Imported) -> None:
    # Byte-identical RPMs share one pool entry, so the expectation is distinct content.
    expected = {
        hashlib.sha256(rpm.read_bytes()).hexdigest()
        for source in imported.sets.values()
        for rpm in source.glob("*.rpm")
    }
    pooled = {p.stem for p in (imported.channel_dir / "_pkgs").glob("*/*.rpm")}
    assert expected
    assert pooled == expected


def test_each_repository_lists_exactly_its_own_rpms(imported: _Imported) -> None:
    for name, source in imported.sets.items():
        repo_dir = imported.channel_dir / "target" / f"{name}-ext"
        listed = {entry.checksum for entry in _primary_entries(repo_dir)}
        assert listed == _rpm_digests(source), name
        assert all(PurePosixPath(entry.href).name == f"{entry.checksum}.rpm" for entry in _primary_entries(repo_dir))


def test_repeat_import_pools_nothing_new(imported: _Imported) -> None:
    for name, result in imported.second.items():
        assert result.newly_pooled == 0, name
        assert result.packages == imported.first[name].packages, name
        repo_dir = imported.channel_dir / "target" / f"{name}-ext"
        listed = {entry.checksum for entry in _primary_entries(repo_dir)}
        assert listed == _rpm_digests(imported.sets[name]), name


def test_no_dangling_reference(imported: _Imported) -> None:
    dangling, unreadable = feed_retention.audit_references(imported.channel_dir)
    assert dangling == []
    assert unreadable == []


def test_targets_index_is_empty(imported: _Imported) -> None:
    path = feed_index.write_targets_index(imported.channel_dir)
    assert path.read_text().strip() == "{}"


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return


def test_dnf5_lists_the_same_packages(imported: _Imported, tmp_path: Path, request: pytest.FixtureRequest) -> None:
    dnf5 = shutil.which("dnf5")
    if dnf5 is None:
        pytest.skip("dnf5 is not on the search path")

    def handler(*args: object, **kwargs: object) -> _QuietHandler:
        return _QuietHandler(*args, directory=str(imported.channel_dir), **kwargs)  # ty: ignore[invalid-argument-type]

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def stop() -> None:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)

    request.addfinalizer(stop)
    port = server.server_address[1]

    for name in imported.sets:
        repo_id = f"imp-{abs(hash(name)) % 10**8}"
        url = f"http://127.0.0.1:{port}/target/{name}-ext"
        out = tmp_path / f"{repo_id}.out"
        root = tmp_path / f"root-{repo_id}"
        root.mkdir()
        cmd = [
            dnf5,
            f"--installroot={root}",
            f"--releasever={_RELEASE}",
            "--forcearch=aarch64",
            f"--repofrompath={repo_id},{url}",
            f"--setopt={repo_id}.gpgcheck=0",
            "--disablerepo=*",
            f"--enablerepo={repo_id}",
            "repoquery",
            "--queryformat",
            "pkg:%{name}\\n",
        ]
        with out.open("wb") as sink:
            proc = subprocess.Popen(cmd, stdout=sink, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                proc.wait(timeout=_DNF_TIMEOUT)
            except subprocess.TimeoutExpired:
                # The child leads its own session, so its pgid is its pid; confirm before signalling.
                if os.getpgid(proc.pid) == proc.pid:
                    os.killpg(proc.pid, 15)
                proc.wait(timeout=30)
                pytest.fail(f"dnf5 repoquery timed out for {name}")
        assert proc.returncode == 0, out.read_text()
        # dnf5 prints progress lines on the same stream; only the prefixed lines are package names.
        got = {line.removeprefix("pkg:").strip() for line in out.read_text().splitlines() if line.startswith("pkg:")}
        repo_dir = imported.channel_dir / "target" / f"{name}-ext"
        want = {pkg for pkg, arch in _primary_packages(repo_dir) if arch in {"aarch64", "noarch"}}
        assert got == want, name
