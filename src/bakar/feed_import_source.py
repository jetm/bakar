"""Validate an rpm-md source directory for ``bakar feed import``.

This module reads only. :func:`read_listing` is the metadata half: it trusts
nothing in ``repodata/`` until the primary listing's checksum matches the index,
then returns the RPM file names the listing declares. Every expected failure is
an :class:`~bakar.feed_import_args.ImportRefused` naming the directory or RPM.
"""

from __future__ import annotations

import io
import stat
from dataclasses import dataclass
from typing import TYPE_CHECKING

from bakar import feed_mirror_meta
from bakar.feed_import_args import ImportRefused
from bakar.feed_mirror_paths import UnsafePathError, confine_metadata_href

if TYPE_CHECKING:
    from pathlib import Path

REPOMD_MAX_BYTES = 16 * 1024 * 1024
PRIMARY_MAX_BYTES = 64 * 1024 * 1024
_LISTING_CHECKSUM = "sha256"
_RPM_SUFFIX = ".rpm"
_FORBIDDEN_HREF_CHARS = ("/", "\\", "\x00", ":")


@dataclass(frozen=True, slots=True)
class ListedRpm:
    """One RPM the source's primary listing declares."""

    name: str
    sha256: str
    size: int


def _read_regular(path: Path, *, limit: int, what: str, source_dir: Path) -> bytes:
    """Read ``path``, refusing a symlink, a non-regular file or one over ``limit`` bytes."""
    try:
        info = path.lstat()
    except OSError as exc:
        raise ImportRefused(f"{source_dir}: cannot read {what}: {exc.strerror or exc}") from None
    if not stat.S_ISREG(info.st_mode):
        raise ImportRefused(f"{source_dir}: {what} is not a regular file")
    if info.st_size > limit:
        raise ImportRefused(f"{source_dir}: {what} is larger than {limit} bytes")
    try:
        with path.open("rb") as fh:
            data = fh.read(limit + 1)
    except OSError as exc:
        raise ImportRefused(f"{source_dir}: cannot read {what}: {exc.strerror or exc}") from None
    if len(data) > limit:
        raise ImportRefused(f"{source_dir}: {what} is larger than {limit} bytes")
    return data


def _check_href(href: str, *, source_dir: Path) -> None:
    if not href or href in (".", "..") or any(ch in href for ch in _FORBIDDEN_HREF_CHARS):
        raise ImportRefused(f"{source_dir}: package location {href!r} is not a bare file name")
    if not href.endswith(_RPM_SUFFIX):
        raise ImportRefused(f"{source_dir}: package location {href!r} does not end in {_RPM_SUFFIX}")


def _primary_entry(index: feed_mirror_meta.RepoIndex, source_dir: Path) -> feed_mirror_meta.MetadataFile:
    primaries = [entry for entry in index.files if entry.type == "primary"]
    if len(primaries) != 1:
        raise ImportRefused(f"{source_dir}: repomd.xml has {len(primaries)} primary entries, expected exactly one")
    return primaries[0]


def read_listing(source_dir: Path) -> tuple[ListedRpm, ...]:
    """Return the RPMs ``source_dir``'s verified primary listing declares, or raise."""
    repodata = source_dir / "repodata"
    repomd = _read_regular(
        repodata / "repomd.xml", limit=REPOMD_MAX_BYTES, what="repodata/repomd.xml", source_dir=source_dir
    )
    try:
        entry = _primary_entry(feed_mirror_meta.parse_repomd(repomd), source_dir)
        name = confine_metadata_href(entry.href)
        data = _read_regular(repodata / name, limit=PRIMARY_MAX_BYTES, what=f"repodata/{name}", source_dir=source_dir)
        hasher = feed_mirror_meta.new_hasher(entry.checksum_type)
        hasher.update(data)
        if hasher.hexdigest() != entry.checksum.lower():
            raise ImportRefused(f"{source_dir}: repodata/{name} does not match the checksum in repomd.xml")
        listed: list[ListedRpm] = []
        seen: set[str] = set()
        for package in feed_mirror_meta.iter_primary(io.BytesIO(data), href=name, open_size=entry.open_size):
            if package.base is not None:
                raise ImportRefused(f"{source_dir}: package {package.href!r} sets xml:base")
            _check_href(package.href, source_dir=source_dir)
            if package.checksum_type != _LISTING_CHECKSUM:
                raise ImportRefused(
                    f"{source_dir}: package {package.href!r} uses checksum type {package.checksum_type!r}, "
                    f"expected {_LISTING_CHECKSUM}"
                )
            if package.href in seen:
                raise ImportRefused(f"{source_dir}: package {package.href!r} is listed more than once")
            seen.add(package.href)
            listed.append(ListedRpm(name=package.href, sha256=package.checksum.lower(), size=package.size))
    except (feed_mirror_meta.MetadataError, UnsafePathError) as exc:
        raise ImportRefused(f"{source_dir}: {exc}") from None
    if not listed:
        raise ImportRefused(f"{source_dir}: the primary listing names no packages")
    return tuple(listed)
