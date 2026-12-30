"""Read the packages of a source channel for ``bakar feed compose``.

Read-only by construction: this module opens files for reading and walks
directories, and never writes, locks, creates, chmods or removes anything. It
never follows a symlink: a symlinked repository, metadata file, package
directory or package is an error, not something to skip, because a link can
point anywhere and the caller will copy or link what this returns.

A source package's location comes from the source's own metadata, so it is
confined by ``feed_mirror_paths.confine_package_href`` (the pooled
``../../_pkgs/...`` form is the only way out of a repository directory) and then
checked file by file under the channel.
"""

from __future__ import annotations

import io
import os
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from defusedxml import DefusedXmlException
from defusedxml import ElementTree as ET  # noqa: N817 - ET for ElementTree is the established convention

from bakar.feed import layout as feed_layout
from bakar.feed_mirror_meta import (
    DEFAULT_OPEN_SIZE_CAP,
    MetadataError,
    _decompressor,
    parse_repomd,
)
from bakar.feed_mirror_paths import UnsafePathError, confine_metadata_href, confine_package_href

if TYPE_CHECKING:
    from collections.abc import Iterable

    # Type-only, never executed at runtime: parsing goes through defusedxml above,
    # which does not re-export the Element class the parsed elements are instances of.
    # nosemgrep: python.lang.security.use-defused-xml.use-defused-xml
    from xml.etree.ElementTree import Element

_COMMON_NS = "http://linux.duke.edu/metadata/common"
_RPM_NS = "http://linux.duke.edu/metadata/rpm"
_XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"
_PACKAGE_TAG = f"{{{_COMMON_NS}}}package"
_METADATA_TAG = f"{{{_COMMON_NS}}}metadata"


class ComposeError(Exception):
    """A source channel that cannot be read safely, naming the package or repository at fault."""


@dataclass(frozen=True, slots=True)
class PrimaryEntry:
    """One ``<package>`` of a primary listing, as the listing declares it."""

    name: str
    epoch: str
    version: str
    release: str
    arch: str
    checksum: str
    href: str
    base: str | None
    size: int | None = None


@dataclass(frozen=True, slots=True)
class SourcePackage:
    """A package of a source repository, with the file that holds it."""

    name: str
    epoch: str
    version: str
    release: str
    arch: str
    checksum: str
    path: Path
    repo: str


def _text(package: Element, tag: str) -> str:
    return (package.findtext(f"{{{_COMMON_NS}}}{tag}") or "").strip()


def _entry(package: Element, index: int) -> PrimaryEntry:
    name = _text(package, "name")
    label = f"package {name or f'#{index}'!r}"
    version = package.find(f"{{{_COMMON_NS}}}version")
    checksum = package.find(f"{{{_COMMON_NS}}}checksum")
    location = package.find(f"{{{_COMMON_NS}}}location")
    digest = (checksum.text or "").strip() if checksum is not None else ""
    href = location.get("href", "") if location is not None else ""
    ver = version.get("ver", "") if version is not None else ""
    rel = version.get("rel", "") if version is not None else ""
    arch = _text(package, "arch")
    for what, value in (("name", name), ("arch", arch), ("version", ver), ("release", rel)):
        if not value:
            raise ComposeError(f"{label} has no {what}")
    if not digest:
        raise ComposeError(f"{label} has no checksum")
    if not href:
        raise ComposeError(f"{label} has no location href")
    size = package.find(f"{{{_COMMON_NS}}}size")
    declared = size.get("package", "") if size is not None else ""
    return PrimaryEntry(
        size=int(declared) if declared.isascii() and declared.isdigit() else None,
        name=name,
        epoch=(version.get("epoch", "0") if version is not None else "0") or "0",
        version=ver,
        release=rel,
        arch=arch,
        checksum=digest,
        href=href,
        base=location.get(_XML_BASE) if location is not None else None,
    )


def parse_primary(xml: bytes) -> list[PrimaryEntry]:
    """Parse an uncompressed primary listing into its packages, in listing order."""
    entries: list[PrimaryEntry] = []
    last = None
    try:
        for _event, element in ET.iterparse(io.BytesIO(xml), events=("end",)):
            last = element
            if element.tag == _PACKAGE_TAG:
                entries.append(_entry(element, len(entries) + 1))
                element.clear()
    except (ET.ParseError, DefusedXmlException) as exc:
        raise ComposeError(f"primary listing is not well-formed or declares forbidden XML: {exc}") from None
    if last is None or last.tag != _METADATA_TAG:
        raise ComposeError(f"primary listing root element is not metadata in {_COMMON_NS}")
    return entries


def _is_link(path: Path) -> bool:
    return path.is_symlink()


def _read_file(path: Path, *, label: str) -> bytes:
    """Read ``path`` without following a symlink; ``label`` names it in errors."""
    try:
        # O_NONBLOCK keeps a FIFO from blocking the open forever; the regular-file check below then refuses it.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ComposeError(f"{label}: cannot read {path}: {exc.strerror or exc}") from None
    with os.fdopen(fd, "rb") as fh:
        try:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise ComposeError(f"{label}: {path} is not a regular file")
            os.set_blocking(fh.fileno(), True)  # O_NONBLOCK was only for the open; a read must not return short
            return fh.read()
        except OSError as exc:
            raise ComposeError(f"{label}: cannot read {path}: {exc.strerror or exc}") from None


def _find_repositories(channel_dir: Path, wanted: frozenset[str] | None = None) -> list[Path]:
    """Return every repository directory under ``channel_dir``, sorted, never following links.

    A directory that cannot be listed and a symlinked directory are errors, not
    gaps: ``os.walk`` would skip either without a word, and every repository
    below it would vanish from the source, letting a lower-priority source or
    the public feed supply those names instead. With ``wanted`` the walk is
    pruned to those repositories (and the directories leading to them) before
    either check, so a directory the compose never reads cannot abort it.
    """

    def unreadable(exc: OSError) -> None:
        raise ComposeError(f"cannot list {exc.filename}: {exc.strerror or exc}")

    def in_scope(rel: str) -> bool:
        if wanted is None:
            return True
        return any(rel == w or w.startswith(rel + "/") or rel.startswith(w + "/") for w in wanted)

    repos: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(channel_dir, onerror=unreadable):
        here = Path(dirpath)
        kept: list[str] = []
        for name in sorted(dirnames):
            if name in (feed_layout.POOL_DIR, feed_layout.SNAPSHOTS_DIR) or name.startswith("."):
                continue
            child = here / name
            if not in_scope(child.relative_to(channel_dir).as_posix()):
                continue
            if _is_link(child):
                raise ComposeError(f"{child} is a symlink; refusing to follow it")
            kept.append(name)
        dirnames[:] = kept
        if here.name == feed_layout.REPODATA_DIR and feed_layout.REPOMD in filenames:
            repos.append(here.parent)
    return sorted(repos)


def _wanted(machines: Iterable[str]) -> frozenset[str]:
    wanted = {feed_layout.SDK_ALL_REPO}
    for machine in machines:
        target = f"{feed_layout.TARGET_DIR}/{machine}"
        wanted.update((f"{feed_layout.SDK_DIR}/{machine}", target, f"{target}{feed_layout.EXT_SUFFIX}"))
    return frozenset(wanted)


def primary_xml(repo_dir: Path, repo: str) -> bytes:
    """Return one repository's decompressed primary listing, no larger than its declared open size.

    A symlinked ``repodata`` or metadata file is refused. ``repo_dir`` itself is
    the caller's to vouch for.
    """
    repodata = repo_dir / feed_layout.REPODATA_DIR
    if _is_link(repodata):
        raise ComposeError(f"repository {repo!r}: {repodata} is a symlink")
    try:
        index = parse_repomd(_read_file(repodata / feed_layout.REPOMD, label=f"repository {repo!r}"))
        meta = index.primary
        name = confine_metadata_href(meta.href)
    except (MetadataError, UnsafePathError) as exc:
        raise ComposeError(f"repository {repo!r}: unreadable metadata: {exc}") from None
    raw = _read_file(repodata / name, label=f"repository {repo!r}")
    limit = DEFAULT_OPEN_SIZE_CAP if meta.open_size is None else min(meta.open_size, DEFAULT_OPEN_SIZE_CAP)
    try:
        stream = _decompressor(io.BytesIO(raw), meta.href)
        try:
            xml = stream.read(limit + 1)
        finally:
            stream.close()
    except (MetadataError, OSError, EOFError, ValueError) as exc:
        raise ComposeError(f"repository {repo!r}: cannot read primary listing {meta.href}: {exc}") from None
    except Exception as exc:  # noqa: BLE001 - codec-specific errors (zlib, lzma, zstd) are not one family
        raise ComposeError(f"repository {repo!r}: cannot decompress primary listing {meta.href}: {exc}") from None
    if len(xml) > limit:
        raise ComposeError(f"repository {repo!r}: primary listing {meta.href} exceeds {limit} bytes decompressed")
    return xml


def primary_entries(repo_dir: Path, repo: str) -> list[PrimaryEntry]:
    """Read one repository's primary listing, refusing a symlinked or unreadable one."""
    xml = primary_xml(repo_dir, repo)
    try:
        return parse_primary(xml)
    except ComposeError as exc:
        raise ComposeError(f"repository {repo!r}: {exc}") from None


def package_path(channel_dir: Path, entry: PrimaryEntry, repo: str, *, linked_pool: bool = False) -> Path:
    """Return the regular file ``entry`` names, never through a link.

    The file is confined to its repository or the channel's pool. ``linked_pool``
    accepts a channel whose pool directory itself is a link, say to a larger disk.
    """
    label = f"package {entry.name!r} in repository {repo!r}"
    try:
        relative = confine_package_href(entry.href, repo=repo, base=entry.base)
    except UnsafePathError as exc:
        raise ComposeError(f"{label}: {exc}") from None
    current = channel_dir
    for part in relative.parts:
        current = current / part
        if _is_link(current) and not (linked_pool and current == channel_dir / feed_layout.POOL_DIR):
            raise ComposeError(f"{label}: {current} is a symlink; refusing to follow it")
    try:
        mode = current.lstat().st_mode
    except OSError as exc:
        raise ComposeError(f"{label}: file {current} is missing or unreadable: {exc.strerror or exc}") from None
    if not stat.S_ISREG(mode):
        raise ComposeError(f"{label}: {current} is not a regular file")
    try:
        fd = os.open(current, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise ComposeError(f"{label}: file {current} is unreadable: {exc.strerror or exc}") from None
    os.close(fd)
    return current


def read_source(channel_dir: Path, machines: Iterable[str] = ()) -> list[SourcePackage]:
    """Return the packages of every (or each selected machine's) repository under ``channel_dir``.

    With ``machines`` non-empty only ``sdk/all``, ``sdk/<m>``, ``target/<m>`` and
    ``target/<m>-ext`` are read; otherwise every repository is, so a channel that
    mixes machines fails on a same-version checksum clash instead of blending.
    ``snapshots/`` is never read: its old versions must not enter the overlay.
    """
    wanted = _wanted(machines) if (machines := tuple(machines)) else None
    found: dict[tuple[str, str, str, str, str], SourcePackage] = {}
    repos = 0
    for repo_dir in _find_repositories(channel_dir, wanted):
        repo = PurePosixPath(*repo_dir.relative_to(channel_dir).parts).as_posix()
        if repo == ".":
            raise ComposeError(f"{channel_dir} holds repository metadata at its root; expected repositories below it")
        if wanted is not None and repo not in wanted:
            continue
        repos += 1
        for entry in primary_entries(repo_dir, repo):
            path = package_path(channel_dir, entry, repo)
            key = (entry.name, entry.epoch, entry.version, entry.release, entry.arch)
            package = SourcePackage(
                name=entry.name,
                epoch=entry.epoch,
                version=entry.version,
                release=entry.release,
                arch=entry.arch,
                checksum=entry.checksum,
                path=path,
                repo=repo,
            )
            previous = found.get(key)
            if previous is None:
                found[key] = package
            elif previous.checksum != package.checksum:
                raise ComposeError(
                    f"package {entry.name}-{entry.version}-{entry.release}.{entry.arch} has different checksums in "
                    f"repositories {previous.repo!r} and {repo!r}"
                )
    if repos == 0:
        raise ComposeError(f"no repository found under {channel_dir}")
    return list(found.values())
