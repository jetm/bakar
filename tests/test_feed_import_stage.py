"""Tests for ``bakar.feed_import_source.stage_rpms``."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from bakar.feed_import_args import ImportRefused
from bakar.feed_import_source import read_listing, stage_rpms
from tests._feed_import_src import build_source, corrupt_rpm, symlink_rpm

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def test_staged_bytes_equal_source(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    with stage_rpms(src.path, read_listing(src.path), tmp_path / "stage") as stage:
        assert {p.name for p in stage.iterdir()} == set(src.rpms)
        for name in src.rpms:
            assert (stage / name).read_bytes() == (src.path / name).read_bytes()
            assert not (stage / name).is_symlink()
            assert (stage / name).stat().st_nlink == 1


def test_stage_parent_created_when_absent(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    parent = tmp_path / "a" / "b"
    with stage_rpms(src.path, read_listing(src.path), parent) as stage:
        assert stage.parent == parent


def test_digest_mismatch_refused_and_cleaned(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    listing = read_listing(src.path)
    name = next(iter(src.rpms))
    corrupt_rpm(src, name)
    parent = tmp_path / "stage"
    with pytest.raises(ImportRefused) as err, stage_rpms(src.path, listing, parent):
        pytest.fail("must raise before yielding")
    assert name in str(err.value)
    assert src.rpms[name] in str(err.value)
    assert list(parent.iterdir()) == []


def test_size_mismatch_refused_before_anything_is_copied(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    listing = read_listing(src.path)
    name = next(iter(src.rpms))
    target = src.path / name
    target.write_bytes(target.read_bytes() + b"padding")
    parent = tmp_path / "stage"
    with pytest.raises(ImportRefused) as err, stage_rpms(src.path, listing, parent):
        pytest.fail("must raise before yielding")
    assert name in str(err.value)
    assert "bytes, the listing says" in str(err.value)
    assert list(parent.iterdir()) == []


def test_symlink_replaced_after_listing_refused(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    listing = read_listing(src.path)
    symlink_rpm(src, next(iter(src.rpms)))
    parent = tmp_path / "stage"
    with pytest.raises(ImportRefused), stage_rpms(src.path, listing, parent):
        pytest.fail("must raise before yielding")
    assert list(parent.iterdir()) == []


def test_stage_removed_after_normal_exit(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    with stage_rpms(src.path, read_listing(src.path), tmp_path / "stage") as stage:
        assert stage.is_dir()
    assert not stage.exists()


def test_stage_removed_after_body_exception(tmp_path: Path) -> None:
    src = build_source(tmp_path)
    holder: list[Path] = []
    with pytest.raises(RuntimeError), stage_rpms(src.path, read_listing(src.path), tmp_path / "stage") as stage:
        holder.append(stage)
        raise RuntimeError("boom")
    assert not holder[0].exists()
