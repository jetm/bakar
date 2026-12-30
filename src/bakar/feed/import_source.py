"""Validate an rpm-md source directory for ``bakar feed import``.

This module reads only. :func:`read_listing` is the metadata half: it trusts
nothing in ``repodata/`` until the primary listing's checksum matches the index,
then returns the RPM file names the listing declares. Every expected failure is
an :class:`~bakar.feed_import_args.ImportRefused` naming the directory or RPM.
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from bakar.feed import mirror_meta as feed_mirror_meta
from bakar.feed.import_args import ImportRefused
from bakar.feed.layout import REPODATA_DIR, REPOMD
from bakar.feed.mirror_paths import UnsafePathError, confine_metadata_href

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

REPOMD_MAX_BYTES = 16 * 1024 * 1024
PRIMARY_MAX_BYTES = 64 * 1024 * 1024
_LISTING_CHECKSUM = "sha256"
_RPM_SUFFIX = ".rpm"
SUMS_NAME = "SHA256SUMS"
SUMS_MAX_BYTES = 1024 * 1024
_SUMS_LINE = re.compile(r"([0-9a-fA-F]{64}) [ *](.+)")
_COPY_CHUNK = 1024 * 1024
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
        raise ImportRefused(f"{source_dir}: {REPOMD} has {len(primaries)} primary entries, expected exactly one")
    return primaries[0]


def read_listing(source_dir: Path) -> tuple[ListedRpm, ...]:
    """Return the RPMs ``source_dir``'s verified primary listing declares, or raise."""
    repodata = source_dir / REPODATA_DIR
    repomd = _read_regular(
        repodata / REPOMD, limit=REPOMD_MAX_BYTES, what=f"{REPODATA_DIR}/{REPOMD}", source_dir=source_dir
    )
    try:
        entry = _primary_entry(feed_mirror_meta.parse_repomd(repomd), source_dir)
        name = confine_metadata_href(entry.href)
        data = _read_regular(
            repodata / name, limit=PRIMARY_MAX_BYTES, what=f"{REPODATA_DIR}/{name}", source_dir=source_dir
        )
        hasher = feed_mirror_meta.new_hasher(entry.checksum_type)
        hasher.update(data)
        if hasher.hexdigest() != entry.checksum.lower():
            raise ImportRefused(f"{source_dir}: {REPODATA_DIR}/{name} does not match the checksum in {REPOMD}")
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


def _is_rpm_name(name: str) -> bool:
    return name.lower().endswith(_RPM_SUFFIX)


def _scan_tree(source_dir: Path, listed: set[str]) -> None:
    """Refuse a symlinked ``.rpm`` anywhere, and any ``.rpm`` file that is not a listed top-level name."""
    for dirpath, dirnames, filenames in os.walk(source_dir, followlinks=False):
        here = Path(dirpath)
        for name in dirnames:
            if _is_rpm_name(name) and (here / name).is_symlink():
                raise ImportRefused(f"{source_dir}: {(here / name).relative_to(source_dir)} is a symbolic link")
        for name in filenames:
            if not _is_rpm_name(name):
                continue
            path = here / name
            rel = path.relative_to(source_dir)
            if path.is_symlink():
                raise ImportRefused(f"{source_dir}: {rel} is a symbolic link")
            if here != source_dir or name not in listed:
                raise ImportRefused(f"{source_dir}: {rel} is an rpm the package listing does not name")


def _check_listed_files(source_dir: Path, listing: Sequence[ListedRpm]) -> None:
    for rpm in listing:
        try:
            info = os.lstat(source_dir / rpm.name)
        except OSError as exc:
            raise ImportRefused(f"{source_dir}: cannot read {rpm.name}: {exc.strerror or exc}") from None
        if stat.S_ISLNK(info.st_mode):
            raise ImportRefused(f"{source_dir}: {rpm.name} is a symbolic link")
        if not stat.S_ISREG(info.st_mode):
            raise ImportRefused(f"{source_dir}: {rpm.name} is not a regular file")


def _check_sums(source_dir: Path, listing: Sequence[ListedRpm]) -> None:
    """Cross-check ``SHA256SUMS`` against the listed digests without hashing any file."""
    path = source_dir / SUMS_NAME
    if not os.path.lexists(path):
        return
    data = _read_regular(path, limit=SUMS_MAX_BYTES, what=SUMS_NAME, source_dir=source_dir)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ImportRefused(f"{source_dir}: {SUMS_NAME} is not valid UTF-8") from None
    by_name = {rpm.name: rpm for rpm in listing}
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        match = _SUMS_LINE.fullmatch(line)
        if match is None:
            raise ImportRefused(f"{source_dir}: {SUMS_NAME} line {number} is malformed: {line!r}")
        digest, name = match.group(1).lower(), match.group(2)
        rpm = by_name.get(name)
        if rpm is None:
            raise ImportRefused(f"{source_dir}: {SUMS_NAME} line {number} names {name!r}, which is not a listed rpm")
        if digest != rpm.sha256:
            raise ImportRefused(f"{source_dir}: {SUMS_NAME} digest for {name} differs from the package listing")


def scan_source(source_dir: Path, listing: Sequence[ListedRpm]) -> None:
    """Refuse a source tree holding unlisted or symlinked RPMs, or a ``SHA256SUMS`` that contradicts the listing."""
    _scan_tree(source_dir, {rpm.name for rpm in listing})
    _check_listed_files(source_dir, listing)
    _check_sums(source_dir, listing)


def _copy_hashed(source: Path, dest: Path, rpm: ListedRpm, source_dir: Path) -> None:
    """Copy one listed RPM to ``dest``, hashing the very bytes written, and refuse a digest mismatch."""
    try:
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise ImportRefused(f"{source_dir}: cannot read {rpm.name}: {exc.strerror or exc}") from None
    hasher = hashlib.sha256()
    try:
        with os.fdopen(fd, "rb") as src:
            info = os.fstat(src.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ImportRefused(f"{source_dir}: {rpm.name} is not a regular file")
            # Refused before the copy, so an oversized or endless file never fills the stage disk.
            if info.st_size != rpm.size:
                raise ImportRefused(f"{source_dir}: {rpm.name} is {info.st_size} bytes, the listing says {rpm.size}")
            with dest.open("wb") as out:
                while chunk := src.read(_COPY_CHUNK):
                    hasher.update(chunk)
                    out.write(chunk)
    except OSError as exc:
        raise ImportRefused(f"{source_dir}: cannot read {rpm.name}: {exc.strerror or exc}") from None
    if hasher.hexdigest() != rpm.sha256:
        raise ImportRefused(f"{source_dir}: {rpm.name} sha256 is {hasher.hexdigest()}, the listing says {rpm.sha256}")


@contextmanager
def stage_rpms(source_dir: Path, listing: Sequence[ListedRpm], stage_parent: Path) -> Generator[Path]:
    """Copy every listed RPM into a fresh staging directory, verified, and remove it on exit."""
    stage_parent.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(tempfile.mkdtemp(prefix="import-", dir=stage_parent))
    try:
        # devtool-debt: each RPM is copied once here and once into the pool. Ceiling: sets under about 1 GiB.
        # Upgrade trigger: a set larger than 1 GiB or a disk-full failure during an import.
        for rpm in listing:
            _copy_hashed(source_dir / rpm.name, stage_dir / rpm.name, rpm, source_dir)
        yield stage_dir
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)
