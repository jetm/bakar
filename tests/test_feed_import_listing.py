"""Tests for ``bakar.feed_import_source.read_listing``."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

from bakar.feed_import_args import ImportRefused
from bakar.feed_import_source import ListedRpm, read_listing
from tests._feed_import_src import build_source

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("zst", [False, True], ids=["gz", "zst"])
def test_valid_listing(tmp_path: Path, zst: bool) -> None:
    src = build_source(tmp_path, zst=zst)
    listing = read_listing(src.path)
    assert {r.name: r.sha256 for r in listing} == src.rpms
    assert all(isinstance(r, ListedRpm) and r.size > 0 for r in listing)


def test_missing_repodata(tmp_path: Path) -> None:
    (tmp_path / "source").mkdir()
    with pytest.raises(ImportRefused, match="source"):
        read_listing(tmp_path / "source")


def test_malformed_xml(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    (src.path / "repodata" / "repomd.xml").write_bytes(b"<repomd")
    with pytest.raises(ImportRefused, match="source"):
        read_listing(src.path)


def test_primary_checksum_mismatch(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    primary = next((src.path / "repodata").glob("*-primary.xml.gz"))
    primary.write_bytes(primary.read_bytes() + b"x")
    with pytest.raises(ImportRefused, match="checksum"):
        read_listing(src.path)


@pytest.mark.parametrize("href", ["sub/x.rpm", "../x.rpm", "http://h/x.rpm", "x.txt"])
def test_bad_href(tmp_path: Path, href: str) -> None:
    src = build_source(tmp_path, names=("ros-a",), hrefs={"ros-a": href})
    with pytest.raises(ImportRefused, match="location"):
        read_listing(src.path)


def test_xml_base(tmp_path: Path) -> None:
    src = build_source(tmp_path, xml_base="http://elsewhere/")
    with pytest.raises(ImportRefused, match="xml:base"):
        read_listing(src.path)


def test_sha512_checksum_type(tmp_path: Path) -> None:
    src = build_source(tmp_path, checksum_type="sha512")
    with pytest.raises(ImportRefused, match="sha512"):
        read_listing(src.path)


def test_duplicate_href(tmp_path: Path) -> None:
    src = build_source(tmp_path, names=("ros-a", "ros-b"), hrefs={"ros-b": "ros-a-1.0-r0.aarch64.rpm"})
    with pytest.raises(ImportRefused, match="more than once"):
        read_listing(src.path)


def test_empty_listing(tmp_path: Path) -> None:
    src = build_source(tmp_path, names=())
    with pytest.raises(ImportRefused, match="no packages"):
        read_listing(src.path)


def test_symlinked_repomd(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    repomd = src.path / "repodata" / "repomd.xml"
    real = tmp_path / "real-repomd.xml"
    real.write_bytes(repomd.read_bytes())
    repomd.unlink()
    os.symlink(real, repomd)
    with pytest.raises(ImportRefused, match="regular file"):
        read_listing(src.path)
