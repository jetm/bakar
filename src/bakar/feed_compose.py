"""Compose several source channels into one overlay repository for ``bakar feed compose``.

Sources are only read (``feed_compose_source.read_source``); the overlay is built
by ``feed_selfcontained.write_repository``, which hard-links (or copies) the
selected RPMs into a fresh directory and swaps it in. Nothing is written, locked
or removed inside a source. A package name is taken from exactly one source: the
first one, in request order, that provides it, with every version it holds.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from bakar.feed import layout as feed_layout
from bakar.feed_compose_source import ComposeError, SourcePackage, read_source
from bakar.feed_import_args import ImportRefused, validate_segment
from bakar.feed_selfcontained import SelfContainedError, write_repository

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

MARKER = feed_layout.COMPOSE_MARKER


@dataclass(frozen=True, slots=True)
class ComposeRequest:
    """What to compose: the overlay ``name`` under ``overlay_root`` from ``sources`` in priority order."""

    name: str
    sources: tuple[Path, ...]
    overlay_root: Path
    machines: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ComposeResult:
    """The written overlay, its package count, and which source supplied or lost each name."""

    overlay_dir: Path
    packages: int
    taken_from: Mapping[str, int]
    shadowed: tuple[tuple[str, int, tuple[int, ...]], ...]


def _inside(inner: Path, outer: Path) -> bool:
    return inner == outer or outer in inner.parents


def _validate(request: ComposeRequest) -> list[Path]:
    try:
        validate_segment(request.name, what="overlay name")
    except ImportRefused as exc:
        raise ComposeError(str(exc)) from exc
    if not request.sources:
        raise ComposeError("no source given; name at least one source channel")
    resolved = [source.resolve() for source in request.sources]
    root = request.overlay_root.resolve()
    for i, source in enumerate(resolved):
        if source in resolved[:i]:
            raise ComposeError(f"source {request.sources[i]} is given more than once")
        if _inside(source, root) or _inside(root, source):
            raise ComposeError(f"source {request.sources[i]} and overlay root {request.overlay_root} are nested")
    return resolved


def check_request(request: ComposeRequest) -> None:
    """Refuse an invalid name, source list or nesting; writes nothing.

    A caller runs this before taking the overlay lock, because the lock creates
    the overlay root, and a refused request must not create a directory inside a
    source the root is nested in.
    """
    _validate(request)


def _check_owner(overlay: Path) -> None:
    if overlay.is_symlink() or (overlay.exists() and not (overlay.is_dir() and (overlay / MARKER).is_file())):
        raise ComposeError(f"{overlay} exists and has no {MARKER} marker; it is not a bakar compose overlay")


def _select(per_source: list[list[SourcePackage]]) -> tuple[dict[str, int], list[tuple[str, int, tuple[int, ...]]]]:
    taken: dict[str, int] = {}
    ignored: dict[str, list[int]] = {}
    for index, packages in enumerate(per_source):
        for name in dict.fromkeys(p.name for p in packages):
            if name in taken:
                ignored.setdefault(name, []).append(index)
            else:
                taken[name] = index
    shadowed = [(name, taken[name], tuple(ignored[name])) for name in taken if name in ignored]
    return taken, shadowed


def _files(per_source: list[list[SourcePackage]], taken: Mapping[str, int]) -> dict[str, SourcePackage]:
    files: dict[str, SourcePackage] = {}
    for index, packages in enumerate(per_source):
        for pkg in packages:
            if taken[pkg.name] != index:
                continue
            clash = files.get(pkg.path.name)
            if clash is not None and clash.checksum != pkg.checksum:
                raise ComposeError(
                    f"file {pkg.path.name} is provided with different content by "
                    f"{clash.path} and {pkg.path} (package {pkg.name})"
                )
            files.setdefault(pkg.path.name, pkg)
    return files


def compose(request: ComposeRequest) -> ComposeResult:
    """Build ``overlay_root/<name>`` from ``request.sources``; raise ``ComposeError`` and leave it intact on failure."""
    resolved = _validate(request)
    overlay = request.overlay_root / request.name
    _check_owner(overlay)
    per_source = [read_source(source, request.machines) for source in resolved]
    taken, shadowed = _select(per_source)
    files = _files(per_source, taken)
    marker = {
        "kind": "compose",
        "name": request.name,
        "created": datetime.now(UTC).isoformat(),
        "sources": [str(source) for source in resolved],
        "packages": [{"file": name, "source": taken[pkg.name]} for name, pkg in files.items()],
    }
    try:
        request.overlay_root.mkdir(parents=True, exist_ok=True)
        write_repository(
            overlay,
            {name: pkg.path for name, pkg in files.items()},
            files={MARKER: json.dumps(marker, indent=2) + "\n"},
        )
    except SelfContainedError as exc:
        raise ComposeError(str(exc)) from exc
    return ComposeResult(overlay_dir=overlay, packages=len(files), taken_from=taken, shadowed=tuple(shadowed))
