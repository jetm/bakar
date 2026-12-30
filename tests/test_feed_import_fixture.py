"""Self-test for the import source builder in ``tests._feed_import_src``."""

from __future__ import annotations

import gzip
import hashlib
from compression import zstd
from typing import TYPE_CHECKING

import pytest
from defusedxml import ElementTree as ET  # noqa: N817 - ET for ElementTree is the established convention

from bakar.feed import mirror_meta as feed_mirror_meta
from tests._feed_import_src import (
    SUMS_NAME,
    add_stray_rpm,
    build_source,
    corrupt_rpm,
    remove_rpm,
    symlink_rpm,
    write_sums,
)
from tests._feed_upstream import COMMON_NS

if TYPE_CHECKING:
    from pathlib import Path

    # Type-only, never executed at runtime: the parsing above goes through defusedxml.
    # nosemgrep: python.lang.security.use-defused-xml.use-defused-xml
    from xml.etree.ElementTree import Element

pytestmark = pytest.mark.unit

_COMMON = {"c": COMMON_NS}
_XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"


def _primary_root(repodata: Path) -> Element:
    index = feed_mirror_meta.parse_repomd((repodata / "repomd.xml").read_bytes())
    name = index.primary.href.rsplit("/", 1)[-1]
    raw = (repodata / name).read_bytes()
    body = zstd.decompress(raw) if name.endswith(".zst") else gzip.decompress(raw)
    return ET.fromstring(body)


def _location(pkg: Element) -> Element:
    found = pkg.find("c:location", _COMMON)
    assert found is not None
    return found


def _listed(root: Element) -> dict[str, str]:
    out = {}
    for pkg in root.findall("c:package", _COMMON):
        checksum = pkg.find("c:checksum", _COMMON)
        assert checksum is not None
        out[_location(pkg).get("href", "")] = checksum.text or ""
    return out


def test_repomd_parses_and_primary_lists_each_rpm(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    assert set(src.rpms) == {"ros-a-1.0-r0.aarch64.rpm", "ros-b-1.0-r0.aarch64.rpm"}
    assert _listed(_primary_root(src.path / "repodata")) == src.rpms
    for name, digest in src.rpms.items():
        assert hashlib.sha256((src.path / name).read_bytes()).hexdigest() == digest
    assert len(set(src.rpms.values())) == len(src.rpms)


def test_zst_variant_lists_same_packages(tmp_path: Path) -> None:
    gz = build_source(tmp_path / "gz")
    zs = build_source(tmp_path / "zs", zst=True)
    names = {p.name for p in (zs.path / "repodata").iterdir()}
    assert not [n for n in names if n.endswith(".xml.gz")]
    assert sum(n.endswith(".xml.zst") for n in names) == 3
    assert _listed(_primary_root(zs.path / "repodata")) == _listed(_primary_root(gz.path / "repodata"))


def test_xml_base_checksum_type_and_hrefs(tmp_path: Path) -> None:
    src = build_source(tmp_path, checksum_type="md5", xml_base="http://x.invalid/", hrefs={"ros-a": "../escape.rpm"})
    root = _primary_root(src.path / "repodata")
    pkgs = root.findall("c:package", _COMMON)
    assert {_location(p).get(_XML_BASE) for p in pkgs} == {"http://x.invalid/"}
    assert {c.get("type") for p in pkgs for c in p.findall("c:checksum", _COMMON)} == {"md5"}
    assert "../escape.rpm" in _listed(root)


def test_add_stray_rpm_is_unlisted(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    stray = add_stray_rpm(src, "sub/extra-1.0-r0.aarch64.rpm")
    assert stray.is_file()
    assert "extra-1.0-r0.aarch64.rpm" not in _listed(_primary_root(src.path / "repodata"))


def test_corrupt_rpm_keeps_size_changes_digest(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    name = "ros-a-1.0-r0.aarch64.rpm"
    before = (src.path / name).read_bytes()
    corrupt_rpm(src, name)
    after = (src.path / name).read_bytes()
    assert len(after) == len(before)
    assert after != before
    assert hashlib.sha256(after).hexdigest() != src.rpms[name]


def test_remove_rpm_leaves_it_listed(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    name = "ros-b-1.0-r0.aarch64.rpm"
    remove_rpm(src, name)
    assert not (src.path / name).exists()
    assert name in _listed(_primary_root(src.path / "repodata"))


def test_symlink_rpm_replaces_file(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    name = "ros-a-1.0-r0.aarch64.rpm"
    copy = symlink_rpm(src, name)
    link = src.path / name
    assert link.is_symlink()
    assert link.resolve() == copy.resolve()
    assert not copy.is_relative_to(src.path)
    assert hashlib.sha256(link.read_bytes()).hexdigest() == src.rpms[name]


@pytest.mark.parametrize("mode", ["good", "bad-digest", "unlisted", "omit-one", "malformed"])
def test_write_sums_modes(tmp_path: Path, mode: str) -> None:
    src = build_source(tmp_path)
    path = write_sums(src, mode)  # ty: ignore[invalid-argument-type]
    assert path == src.path / SUMS_NAME
    lines = path.read_text().splitlines()
    well_formed = {}
    for line in lines:
        digest, sep, name = line.partition("  ")
        if sep and len(digest) == 64:
            well_formed[name] = digest
    if mode == "good":
        assert well_formed == src.rpms
    elif mode == "bad-digest":
        assert set(well_formed) == set(src.rpms)
        assert sum(well_formed[n] != src.rpms[n] for n in src.rpms) == 1
    elif mode == "unlisted":
        assert set(well_formed) - set(src.rpms) == {"ghost-1.0-r0.aarch64.rpm"}
    elif mode == "omit-one":
        assert len(set(src.rpms) - set(well_formed)) == 1
    else:
        assert len(lines) > len(well_formed)


def test_write_sums_rejects_unknown_mode(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown sums mode"):
        write_sums(build_source(tmp_path), "nope")  # ty: ignore[invalid-argument-type]
