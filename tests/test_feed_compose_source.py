"""``feed_compose_source.read_source``: a read-only reader of a source channel."""

from __future__ import annotations

import gzip
import os
import shutil
from typing import TYPE_CHECKING

import pytest

from bakar.feed_compose_source import ComposeError, package_path, parse_primary, primary_xml, read_source
from tests._feed_compose_src import Pkg, snapshot_tree, write_repo

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def _names(packages) -> list[tuple[str, str]]:
    return sorted((p.name, p.repo) for p in packages)


def test_pooled_and_flat_repositories_resolve(tmp_path: Path) -> None:
    write_repo(tmp_path, "sdk/all", [Pkg(name="alpha", epoch="2")], pooled=True)
    write_repo(tmp_path, "target/m1", [Pkg(name="beta")], pooled=False)
    result = read_source(tmp_path)
    assert _names(result) == [("alpha", "sdk/all"), ("beta", "target/m1")]
    alpha = next(p for p in result if p.name == "alpha")
    assert (alpha.epoch, alpha.version, alpha.release, alpha.arch) == ("2", "1.0", "r0", "noarch")
    assert alpha.path.parent.parent == tmp_path / "_pkgs"
    assert alpha.path.read_bytes() == b"alpha"
    beta = next(p for p in result if p.name == "beta")
    assert beta.path == tmp_path / "target/m1/Packages/beta-1.0-r0.noarch.rpm"


def test_ext_and_sdk_repositories_are_read(tmp_path: Path) -> None:
    for repo in ("sdk/all", "sdk/m1", "target/m1", "target/m1-ext"):
        write_repo(tmp_path, repo, [Pkg(name=repo.replace("/", "-"))])
    assert {p.repo for p in read_source(tmp_path, ["m1"])} == {"sdk/all", "sdk/m1", "target/m1", "target/m1-ext"}


def test_machines_filter(tmp_path: Path) -> None:
    for repo in ("sdk/all", "target/m1", "target/m1-ext", "target/m2", "sdk/m2"):
        write_repo(tmp_path, repo, [Pkg(name=repo.replace("/", "-"))])
    assert {p.repo for p in read_source(tmp_path, ["m1"])} == {"sdk/all", "target/m1", "target/m1-ext"}
    assert {p.repo for p in read_source(tmp_path)} == {"sdk/all", "target/m1", "target/m1-ext", "target/m2", "sdk/m2"}


def test_snapshots_and_hidden_directories_are_skipped(tmp_path: Path) -> None:
    write_repo(tmp_path, "target/m1", [Pkg(name="live")])
    write_repo(tmp_path, "snapshots/s1/target/m1", [Pkg(name="old", version="0.1")])
    write_repo(tmp_path, ".staging/target/m1", [Pkg(name="hidden")])
    assert _names(read_source(tmp_path)) == [("live", "target/m1")]


def test_gzip_and_plain_primary_parse(tmp_path: Path) -> None:
    write_repo(tmp_path, "sdk/all", [Pkg(name="zipped")], compress=True)
    write_repo(tmp_path, "target/m1", [Pkg(name="plain")], compress=False)
    assert _names(read_source(tmp_path)) == [("plain", "target/m1"), ("zipped", "sdk/all")]


def test_parse_primary_reads_nevra_checksum_and_location() -> None:
    xml = (
        b'<metadata xmlns="http://linux.duke.edu/metadata/common"><package type="rpm"><name>n</name>'
        b'<arch>x86_64</arch><version epoch="1" ver="2" rel="3"/><checksum type="sha256" pkgid="YES">abc</checksum>'
        b'<location href="a/b.rpm"/></package></metadata>'
    )
    (entry,) = parse_primary(xml)
    assert (entry.name, entry.epoch, entry.version, entry.release, entry.arch) == ("n", "1", "2", "3", "x86_64")
    assert (entry.checksum, entry.href, entry.base) == ("abc", "a/b.rpm", None)


def test_identical_duplicate_collapses_and_clash_raises(tmp_path: Path) -> None:
    write_repo(tmp_path, "sdk/all", [Pkg(name="dup", content=b"same")])
    write_repo(tmp_path, "target/m1", [Pkg(name="dup", content=b"same")])
    assert len(read_source(tmp_path)) == 1
    write_repo(tmp_path, "target/m2", [Pkg(name="dup", content=b"other")])
    with pytest.raises(ComposeError, match=r"dup-1\.0-r0\.noarch.*different checksums"):
        read_source(tmp_path)


def test_missing_package_file_raises_naming_package(tmp_path: Path) -> None:
    write_repo(tmp_path, "target/m1", [Pkg(name="ghost", store=False)])
    with pytest.raises(ComposeError, match=r"ghost.*target/m1.*missing"):
        read_source(tmp_path)


def test_unreadable_package_file_raises(tmp_path: Path) -> None:
    write_repo(tmp_path, "target/m1", [Pkg(name="locked")])
    (rpm,) = (tmp_path / "_pkgs").rglob("*.rpm")
    rpm.chmod(0)
    try:
        with pytest.raises(ComposeError, match=r"locked.*unreadable"):
            read_source(tmp_path)
    finally:
        rpm.chmod(0o644)


def test_symlinked_package_raises(tmp_path: Path) -> None:
    write_repo(tmp_path, "target/m1", [Pkg(name="linked")])
    (rpm,) = (tmp_path / "_pkgs").rglob("*.rpm")
    real = tmp_path / "real.bin"
    real.write_bytes(b"x")
    rpm.unlink()
    rpm.symlink_to(real)
    with pytest.raises(ComposeError, match=r"linked.*symlink"):
        read_source(tmp_path)


def test_symlinked_repository_raises(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    write_repo(elsewhere, "r", [Pkg(name="out")])
    channel = tmp_path / "channel"
    (channel / "target").mkdir(parents=True)
    write_repo(channel, "sdk/all", [Pkg(name="in")])
    (channel / "target" / "m1").symlink_to(elsewhere / "r")
    with pytest.raises(ComposeError, match="symlink"):
        read_source(channel)


def test_symlinked_repodata_raises_instead_of_being_skipped(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    write_repo(elsewhere, "r", [Pkg(name="out")])
    channel = tmp_path / "channel"
    write_repo(channel, "sdk/all", [Pkg(name="in")])
    (channel / "target" / "m1").mkdir(parents=True)
    (channel / "target" / "m1" / "repodata").symlink_to(elsewhere / "r" / "repodata")
    with pytest.raises(ComposeError, match=r"repodata.*symlink"):
        read_source(channel)


def test_packages_differing_only_in_epoch_are_distinct(tmp_path: Path) -> None:
    write_repo(tmp_path, "target/m1", [Pkg(name="e", epoch="1", content=b"one")])
    write_repo(tmp_path, "target/m2", [Pkg(name="e", epoch="0", content=b"zero")])
    assert sorted(p.epoch for p in read_source(tmp_path)) == ["0", "1"]


@pytest.mark.parametrize(
    ("href", "base"),
    [
        ("/etc/passwd.rpm", None),
        ("http://evil.example/x.rpm", None),
        ("x.rpm", "http://evil.example/"),
        ("../../../outside.rpm", None),
        ("../../../../outside.rpm", None),
        ("../../other/x.rpm", None),
        ("../../snapshots/s1/x.rpm", None),
    ],
)
def test_hostile_location_raises_naming_package(tmp_path: Path, href: str, base: str | None) -> None:
    write_repo(tmp_path, "target/m1", [Pkg(name="evil", href=href, base=base)])
    with pytest.raises(ComposeError, match=r"evil"):
        read_source(tmp_path)


def test_unreadable_metadata_raises(tmp_path: Path) -> None:
    repo = write_repo(tmp_path, "target/m1", [Pkg(name="a")])
    (repo / "repodata" / "repomd.xml").write_text("<not-xml", encoding="utf-8")
    with pytest.raises(ComposeError, match=r"target/m1.*metadata"):
        read_source(tmp_path)


def test_corrupt_primary_raises(tmp_path: Path) -> None:
    repo = write_repo(tmp_path, "target/m1", [Pkg(name="a")])
    (repo / "repodata" / "primary.xml.gz").write_bytes(b"not gzip")
    with pytest.raises(ComposeError, match="target/m1"):
        read_source(tmp_path)


def test_no_repository_raises(tmp_path: Path) -> None:
    with pytest.raises(ComposeError, match="no repository"):
        read_source(tmp_path)
    write_repo(tmp_path, "target/m1", [Pkg(name="a")])
    with pytest.raises(ComposeError, match="no repository"):
        read_source(tmp_path, ["other"])


@pytest.mark.skipif(os.geteuid() == 0, reason="root can list any directory")
def test_unlistable_directory_raises_instead_of_dropping_its_repositories(tmp_path: Path) -> None:
    write_repo(tmp_path, "sdk/all", [Pkg(name="a")])
    write_repo(tmp_path, "target/m1", [Pkg(name="b")])
    locked = tmp_path / "target" / "m1"
    locked.chmod(0)
    try:
        with pytest.raises(ComposeError, match=r"cannot list .*m1"):
            read_source(tmp_path)
    finally:
        locked.chmod(0o755)


def test_symlinked_intermediate_directory_raises_instead_of_dropping_its_repositories(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    write_repo(elsewhere, "m1", [Pkg(name="out")])
    channel = tmp_path / "channel"
    write_repo(channel, "sdk/all", [Pkg(name="in")])
    (channel / "target").symlink_to(elsewhere)
    with pytest.raises(ComposeError, match="symlink"):
        read_source(channel)


def _channel_with_symlinked_machine(tmp_path: Path, linked: str) -> Path:
    elsewhere = tmp_path / "elsewhere"
    write_repo(elsewhere, "r", [Pkg(name="out")])
    channel = tmp_path / "channel"
    write_repo(channel, "sdk/all", [Pkg(name="in")])
    write_repo(channel, "target/m1", [Pkg(name="one")])
    write_repo(channel, "target/m2", [Pkg(name="two")])
    shutil.rmtree(channel / "target" / linked)
    (channel / "target" / linked).symlink_to(elsewhere / "r")
    return channel


def test_targeted_compose_ignores_a_symlink_outside_its_machines(tmp_path: Path) -> None:
    channel = _channel_with_symlinked_machine(tmp_path, "m2")
    assert {p.name for p in read_source(channel, ["m1"])} == {"in", "one"}


def test_targeted_compose_still_refuses_a_symlink_on_its_own_machine(tmp_path: Path) -> None:
    channel = _channel_with_symlinked_machine(tmp_path, "m1")
    with pytest.raises(ComposeError, match="symlink"):
        read_source(channel, ["m1"])


def test_untargeted_compose_refuses_any_symlinked_directory(tmp_path: Path) -> None:
    channel = _channel_with_symlinked_machine(tmp_path, "m2")
    with pytest.raises(ComposeError, match="symlink"):
        read_source(channel)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can list any directory")
def test_targeted_compose_ignores_an_unlistable_directory_outside_its_machines(tmp_path: Path) -> None:
    write_repo(tmp_path, "sdk/all", [Pkg(name="a")])
    write_repo(tmp_path, "target/m1", [Pkg(name="b")])
    write_repo(tmp_path, "target/m2", [Pkg(name="c")])
    locked = tmp_path / "target" / "m2"
    locked.chmod(0)
    try:
        assert {p.name for p in read_source(tmp_path, ["m1"])} == {"a", "b"}
    finally:
        locked.chmod(0o755)


_COMMON = "http://linux.duke.edu/metadata/common"
_REPO = "http://linux.duke.edu/metadata/repo"


def test_entity_declaring_primary_is_a_compose_error(tmp_path: Path) -> None:
    repo = write_repo(tmp_path, "target/m1", [Pkg(name="a")])
    hostile = f'<?xml version="1.0"?><!DOCTYPE metadata [<!ENTITY e "boom">]><metadata xmlns="{_COMMON}"/>'
    (repo / "repodata" / "primary.xml.gz").write_bytes(gzip.compress(hostile.encode()))
    with pytest.raises(ComposeError, match=r"target/m1.*forbidden XML"):
        read_source(tmp_path)


def test_entity_declaring_repomd_is_a_compose_error(tmp_path: Path) -> None:
    repo = write_repo(tmp_path, "target/m1", [Pkg(name="a")])
    hostile = f'<?xml version="1.0"?><!DOCTYPE repomd [<!ENTITY e "boom">]><repomd xmlns="{_REPO}"/>'
    (repo / "repodata" / "repomd.xml").write_text(hostile, encoding="utf-8")
    with pytest.raises(ComposeError, match=r"target/m1.*metadata"):
        read_source(tmp_path)


def test_a_fifo_for_metadata_is_refused_without_blocking(tmp_path: Path) -> None:
    repo = write_repo(tmp_path, "target/m1", [Pkg(name="a")])
    repomd = repo / "repodata" / "repomd.xml"
    repomd.unlink()
    os.mkfifo(repomd)
    with pytest.raises(ComposeError, match="not a regular file"):
        read_source(tmp_path)


def test_source_tree_is_unchanged(tmp_path: Path) -> None:
    write_repo(tmp_path, "sdk/all", [Pkg(name="a")])
    write_repo(tmp_path, "target/m1", [Pkg(name="b")], pooled=False)
    write_repo(tmp_path, "snapshots/s1/target/m1", [Pkg(name="old")])
    before = snapshot_tree(tmp_path)
    read_source(tmp_path)
    read_source(tmp_path, ["m1"])
    assert snapshot_tree(tmp_path) == before


@pytest.mark.parametrize("compress", [True, False])
def test_primary_xml_returns_the_decompressed_listing(tmp_path: Path, *, compress: bool) -> None:
    repo = write_repo(tmp_path, "target/m1", [Pkg(name="a")], compress=compress)
    xml = primary_xml(repo, "target/m1")
    assert [e.name for e in parse_primary(xml)] == ["a"]


def test_primary_xml_refuses_more_bytes_than_the_declared_open_size(tmp_path: Path) -> None:
    repo = write_repo(tmp_path, "target/m1", [Pkg(name="a")])
    listing = repo / "repodata" / "primary.xml.gz"
    declared = len(gzip.decompress(listing.read_bytes()))
    listing.write_bytes(gzip.compress(gzip.decompress(listing.read_bytes()) + b" "))
    with pytest.raises(ComposeError, match=rf"target/m1.*exceeds {declared} bytes"):
        primary_xml(repo, "target/m1")


@pytest.mark.parametrize("part", ["repodata", "repodata/repomd.xml", "repodata/primary.xml.gz"])
def test_primary_xml_never_follows_a_link(tmp_path: Path, part: str) -> None:
    repo = write_repo(tmp_path, "target/m1", [Pkg(name="a")])
    path = repo / part
    real = path.rename(tmp_path / "moved")
    path.symlink_to(real)
    with pytest.raises(ComposeError, match=r"target/m1"):
        primary_xml(repo, "target/m1")


@pytest.mark.parametrize("pooled", [True, False])
def test_package_path_returns_the_file_an_entry_names(tmp_path: Path, *, pooled: bool) -> None:
    repo = write_repo(tmp_path, "target/m1", [Pkg(name="a")], pooled=pooled)
    (entry,) = parse_primary(primary_xml(repo, "target/m1"))
    path = package_path(tmp_path, entry, "target/m1")
    assert path.read_bytes() == b"a"
    assert path.is_relative_to(tmp_path / "_pkgs" if pooled else repo)
