"""Tests for ``bakar.feed_import_source.scan_source``."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

from bakar.feed_import_args import ImportRefused
from bakar.feed_import_source import read_listing, scan_source
from tests._feed_import_src import (
    SUMS_NAME,
    Source,
    add_stray_rpm,
    build_source,
    remove_rpm,
    symlink_rpm,
    write_sums,
)

if TYPE_CHECKING:
    from pathlib import Path

    from tests._feed_import_src import SumsMode

pytestmark = pytest.mark.unit


def _scan(src: Source) -> None:
    scan_source(src.path, read_listing(src.path))


def _first(src: Source) -> str:
    return next(iter(src.rpms))


def test_clean_source_passes(tmp_path: Path) -> None:
    _scan(build_source(tmp_path))


@pytest.mark.parametrize("relpath", ["stray-1.0-r0.aarch64.rpm", "sub/dir/stray.rpm", "UPPER.RPM", "sub/UPPER.RPM"])
def test_stray_rpm_refused(tmp_path: Path, relpath: str) -> None:
    src = build_source(tmp_path)
    add_stray_rpm(src, relpath)
    with pytest.raises(ImportRefused, match=relpath.rsplit("/", maxsplit=1)[-1]):
        _scan(src)


def test_listed_name_in_subdirectory_refused(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    add_stray_rpm(src, f"sub/{_first(src)}")
    with pytest.raises(ImportRefused, match="sub"):
        _scan(src)


def test_symlinked_listed_rpm_refused(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    symlink_rpm(src, _first(src))
    with pytest.raises(ImportRefused, match="symbolic link"):
        _scan(src)


def test_symlinked_rpm_in_subdirectory_refused(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    (src.path / "sub").mkdir()
    os.symlink(src.path / _first(src), src.path / "sub" / "link.rpm")
    with pytest.raises(ImportRefused, match=r"link\.rpm"):
        _scan(src)


def test_missing_listed_rpm_refused(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    name = _first(src)
    remove_rpm(src, name)
    with pytest.raises(ImportRefused, match=name):
        _scan(src)


def test_directory_named_like_listed_rpm_refused(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    name = _first(src)
    (src.path / name).unlink()
    (src.path / name).mkdir()
    with pytest.raises(ImportRefused, match="not a regular file"):
        _scan(src)


def test_sums_good_passes(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    write_sums(src, "good")
    _scan(src)


def test_sums_omit_one_passes(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    write_sums(src, "omit-one")
    _scan(src)


def test_sums_binary_mode_passes(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    (src.path / SUMS_NAME).write_text("".join(f"{d} *{n}\n" for n, d in src.rpms.items()) + "\n")
    _scan(src)


@pytest.mark.parametrize(
    ("mode", "match"),
    [("bad-digest", "differs"), ("unlisted", "ghost"), ("malformed", "malformed")],
)
def test_sums_bad_modes_refused(tmp_path: Path, mode: SumsMode, match: str) -> None:
    src = build_source(tmp_path)
    write_sums(src, mode)
    with pytest.raises(ImportRefused, match=match):
        _scan(src)


def test_sums_symlink_refused(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    real = write_sums(src, "good")
    moved = tmp_path / "elsewhere-sums"
    real.rename(moved)
    os.symlink(moved, src.path / SUMS_NAME)
    with pytest.raises(ImportRefused, match=SUMS_NAME):
        _scan(src)


def test_sums_oversize_refused(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    (src.path / SUMS_NAME).write_bytes(b"\n" * (1024 * 1024 + 1))
    with pytest.raises(ImportRefused, match="larger"):
        _scan(src)
