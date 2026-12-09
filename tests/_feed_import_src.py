"""A synthetic rpm-md source directory, and mutators that damage it, for import tests.

This is a test helper module, not a test module: it holds no test functions.
:func:`build_source` writes ``<name>-1.0-r0.aarch64.rpm`` payloads (non-RPM
bytes, one distinct body per name) next to a ``repodata/`` that lists them; the
mutators then break one thing each so a test can assert the import refuses it.

The metadata reuses :class:`tests._feed_upstream.Package` and its writer for the
plain gzip case. ``xml:base`` locations and zstd-compressed metadata are not
something that writer can express, so those are rendered here from the same
XML builders.
"""

from __future__ import annotations

import gzip
import hashlib
import os
from compression import zstd
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from tests._feed_upstream import (
    FILELISTS_NS,
    OTHER_NS,
    Package,
    _atomic_write,
    _companion_xml,
    _MetaFile,
    _primary_xml,
    _repomd_xml,
    _sha256,
    _write_repodata,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

SUMS_NAME = "SHA256SUMS"
_REVISION = 1000
_PAD_REPEAT = 41

SumsMode = Literal["good", "bad-digest", "unlisted", "omit-one", "malformed"]


@dataclass(frozen=True, slots=True)
class Source:
    """A source directory: ``rpms`` maps each rpm file name to its sha256 hex."""

    path: Path
    rpms: dict[str, str]


def _payload(name: str) -> bytes:
    # Deterministic and distinct per name; deliberately not an RPM.
    return f"not an rpm: {name}\n".encode() + hashlib.sha256(name.encode()).digest() * _PAD_REPEAT


def _write_custom_repodata(repodata: Path, packages: Sequence[Package], *, zst: bool, xml_base: str | None) -> None:
    primary = _primary_xml(packages)
    if xml_base is not None:
        primary = primary.replace(b"<location href=", f'<location xml:base="{xml_base}" href='.encode())
    bodies = (
        ("primary", primary),
        ("filelists", _companion_xml(packages, root="filelists", namespace=FILELISTS_NS)),
        ("other", _companion_xml(packages, root="otherdata", namespace=OTHER_NS)),
    )
    ext = "xml.zst" if zst else "xml.gz"
    files = []
    for kind, body in bodies:
        compressed = zstd.compress(body) if zst else gzip.compress(body, mtime=0)
        name = f"{_sha256(compressed)}-{kind}.{ext}"
        _atomic_write(repodata / name, compressed)
        files.append(_MetaFile(kind, name, compressed, body))
    _atomic_write(repodata / "repomd.xml", _repomd_xml(files, revision=_REVISION, open_size=None))


def build_source(  # noqa: PLR0913 - the task fixes this keyword surface
    root: Path,
    names: Sequence[str] = ("ros-a", "ros-b"),
    *,
    checksum_type: str = "sha256",
    hrefs: Mapping[str, str] | None = None,
    xml_base: str | None = None,
    zst: bool = False,
) -> Source:
    """Write a source directory under ``root`` and return it.

    ``hrefs`` maps a name to the href its primary declares instead of the bare
    file name. ``checksum_type`` is the declared package checksum type (the
    digest itself is always sha256). ``xml_base`` is stamped on every location.
    ``zst`` stores the metadata as ``*.xml.zst`` instead of gzip.
    """
    path = root / "source"
    path.mkdir(parents=True)
    rpms: dict[str, str] = {}
    packages = []
    for name in names:
        file_name = f"{name}-1.0-r0.aarch64.rpm"
        data = _payload(name)
        (path / file_name).write_bytes(data)
        digest = _sha256(data)
        rpms[file_name] = digest
        href = (hrefs or {}).get(name, file_name)
        packages.append(
            Package(
                name=name,
                sha256=digest,
                size=len(data),
                pool=file_name,
                href=href,
                checksum_type=checksum_type,
            )
        )
    repodata = path / "repodata"
    if zst or xml_base is not None:
        _write_custom_repodata(repodata, packages, zst=zst, xml_base=xml_base)
    else:
        _write_repodata(repodata, packages, revision=_REVISION, open_size=None)
    return Source(path=path, rpms=rpms)


def add_stray_rpm(src: Source, relpath: str) -> Path:
    """Add an rpm the metadata does not list, at ``relpath`` under the source."""
    target = src.path / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(_payload(f"stray:{relpath}"))
    return target


def corrupt_rpm(src: Source, name: str) -> None:
    """Flip every byte of rpm ``name``: same size, different digest."""
    target = src.path / name
    target.write_bytes(bytes(byte ^ 0xFF for byte in target.read_bytes()))


def remove_rpm(src: Source, name: str) -> None:
    """Delete rpm ``name`` while the metadata still lists it."""
    (src.path / name).unlink()


def symlink_rpm(src: Source, name: str) -> Path:
    """Replace rpm ``name`` with a symlink to an identical copy outside the source."""
    target = src.path / name
    copy = src.path.parent / "elsewhere" / name
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.write_bytes(target.read_bytes())
    target.unlink()
    os.symlink(copy, target)
    return copy


def write_sums(src: Source, mode: SumsMode) -> Path:
    """Write ``SHA256SUMS`` in sha256sum text format, damaged as ``mode`` says.

    ``good``: every rpm, correct digest. ``bad-digest``: the first rpm's digest
    is wrong. ``unlisted``: an extra line names a file the source lacks.
    ``omit-one``: the first rpm has no line. ``malformed``: a line is not
    ``<digest>  <name>``.
    """
    entries = list(src.rpms.items())
    lines: list[str]
    if mode == "good":
        lines = [f"{digest}  {name}" for name, digest in entries]
    elif mode == "bad-digest":
        lines = [f"{'0' * 64 if i == 0 else digest}  {name}" for i, (name, digest) in enumerate(entries)]
    elif mode == "unlisted":
        lines = [f"{digest}  {name}" for name, digest in entries]
        lines.append(f"{'1' * 64}  ghost-1.0-r0.aarch64.rpm")
    elif mode == "omit-one":
        lines = [f"{digest}  {name}" for name, digest in entries[1:]]
    elif mode == "malformed":
        lines = [f"{digest}  {name}" for name, digest in entries]
        lines.append("this is not a digest line")
    else:
        raise ValueError(f"unknown sums mode: {mode}")
    path = src.path / SUMS_NAME
    path.write_text("\n".join(lines) + "\n")
    return path
