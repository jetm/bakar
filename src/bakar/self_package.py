"""The running bakar as a package another machine can install, and the key that names it.

A remote dispatch installs this machine's bakar on the build host. The wheel is
packed here from the files the running process was started from, so it works the
same for a PyPI install and for an editable checkout, with the standard library
only (``wheel`` is not a runtime dependency).
"""

from __future__ import annotations

import base64
import hashlib
import io
import re
import sys
import zipfile
from dataclasses import dataclass, field
from email.parser import HeaderParser
from functools import cache
from importlib import metadata as importlib_metadata
from typing import TYPE_CHECKING

import bakar

if TYPE_CHECKING:
    from collections.abc import Iterable

# Fixed so that the same package always gives the same bytes.
_TIMESTAMP = (2000, 1, 1, 0, 0, 0)
_WHEEL = b"Wheel-Version: 1.0\nGenerator: bakar\nRoot-Is-Purelib: true\nTag: py3-none-any\n"

_REQUIREMENT_NAME = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


class SelfPackError(Exception):
    """The running bakar cannot be packed; the message is shown to the user as is."""


def copy_key(identity: str, python: str, pins: Iterable[str]) -> str:
    """Return the key of a bakar with this content id, Python minor version and ``name==version`` pins."""
    return hashlib.sha256("\n".join([identity, python, *sorted(pins)]).encode()).hexdigest()[:16]


@dataclass(frozen=True, slots=True, kw_only=True)
class SelfPackage:
    """One bakar: what it is called, what it runs with, and the content to pack."""

    label: str
    identity: str
    python: str
    pins: tuple[str, ...]
    dist_version: str
    files: tuple[tuple[str, bytes], ...] = field(repr=False)
    metadata: bytes = field(repr=False)
    entry_points: bytes = field(repr=False)

    @property
    def key(self) -> str:
        return copy_key(self.identity, self.python, self.pins)

    @property
    def wheel_name(self) -> str:
        return f"bakar-{self.dist_version}-py3-none-any.whl"

    def wheel(self) -> bytes:
        """Return the wheel; equal packages give equal bytes."""
        info = f"bakar-{self.dist_version}.dist-info"
        members = [
            *((f"bakar/{name}", content) for name, content in self.files),
            (f"{info}/METADATA", self.metadata),
            (f"{info}/entry_points.txt", self.entry_points),
            (f"{info}/WHEEL", _WHEEL),
        ]
        record = "".join(f"{name},sha256={_record_hash(content)},{len(content)}\n" for name, content in members)
        members.append((f"{info}/RECORD", f"{record}{info}/RECORD,,\n".encode()))

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for name, content in members:
                archive.writestr(zipfile.ZipInfo(name, _TIMESTAMP), content, zipfile.ZIP_DEFLATED)
        return buffer.getvalue()


@cache
def running() -> SelfPackage:
    """Return the bakar this process runs.

    The files are read once per process, so an edit made later cannot give a
    wheel that differs from its key.

    Raises:
        SelfPackError: bakar has no usable install metadata, or a file cannot be read.
    """
    try:
        return _read_running()
    except (OSError, UnicodeDecodeError) as exc:
        raise SelfPackError(f"cannot read the running bakar: {exc}") from exc


def _read_running() -> SelfPackage:
    try:
        dist = importlib_metadata.distribution("bakar")
    except importlib_metadata.PackageNotFoundError as exc:
        raise SelfPackError("the running bakar has no install metadata; install it with uv or pip") from exc
    metadata = dist.read_text("METADATA")
    entry_points = dist.read_text("entry_points.txt")
    if not metadata or not entry_points:
        missing = "entry_points.txt" if metadata else "METADATA"
        raise SelfPackError(f"the install metadata of the running bakar has no readable {missing}")

    files = bakar.package_files()
    identity = bakar.identity_of(files)
    return SelfPackage(
        label=f"bakar {bakar.__version__} ({identity})",
        identity=identity,
        python=f"{sys.version_info.major}.{sys.version_info.minor}",
        pins=_runtime_pins(dist),
        dist_version=_version("bakar", dist),
        files=tuple(files),
        metadata=metadata.encode(),
        entry_points=entry_points.encode(),
    )


def _runtime_pins(root: importlib_metadata.Distribution) -> tuple[str, ...]:
    """Return the sorted ``name==version`` of every installed package ``root`` needs at run time.

    Following the metadata, rather than listing the environment, leaves out the
    test and lint tools of a development checkout. A requirement that is not
    installed is one whose marker excludes this platform or Python.
    """
    versions: dict[str, str] = {}
    pending = [root]
    while pending:
        for requirement in pending.pop().requires or []:
            match = _REQUIREMENT_NAME.match(requirement)
            marker = requirement.partition(";")[2]
            if match is None or re.search(r"\bextra\b", marker):
                continue
            name = re.sub(r"[-_.]+", "-", match[1]).lower()
            if name in versions:
                continue
            try:
                dist = importlib_metadata.distribution(name)
            except importlib_metadata.PackageNotFoundError:
                continue
            versions[name] = _version(name, dist)
            pending.append(dist)
    return tuple(f"{name}=={version}" for name, version in sorted(versions.items()))


def _version(name: str, dist: importlib_metadata.Distribution) -> str:
    # Not ``dist.version``: without a metadata file it raises a different error on
    # Python 3.14 than on 3.15, and without a Version field it returns None.
    text = dist.read_text("METADATA") or dist.read_text("PKG-INFO") or ""
    version = HeaderParser().parsestr(text)["Version"]
    if not version:
        raise SelfPackError(f"the install metadata of {name} names no version")
    return version


def _record_hash(content: bytes) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode()
