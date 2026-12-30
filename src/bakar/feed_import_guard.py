"""Ownership guard for ``bakar feed import``.

An import writes into a channel directory only when every repository in it was
created by an import, so it never interleaves with a synced or mirrored tree.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from bakar.feed import layout as feed_layout
from bakar.feed_import_args import ImportRefused

if TYPE_CHECKING:
    from collections.abc import Mapping

IMPORT_MARKER = feed_layout.IMPORT_MARKER


def _find_repositories(channel_dir: Path) -> list[Path]:
    """Return every repository under ``channel_dir`` without following symlinks."""
    repos: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(channel_dir):
        dirnames[:] = [d for d in dirnames if d != feed_layout.POOL_DIR]
        here = Path(dirpath)
        if here.name == feed_layout.REPODATA_DIR and feed_layout.REPOMD in filenames:
            repos.append(here.parent)
        elif feed_layout.LATEST_POINTER in filenames:
            repos.append(here)
    return repos


def check_ownership(channel_dir: Path, repo: str) -> None:
    """Refuse a channel that holds a repository this import did not create.

    Read-only. A missing ``channel_dir`` passes. Every repository other than
    ``channel_dir/<repo>`` must carry :data:`IMPORT_MARKER`; the target, when it
    already holds metadata or a snapshot pointer, must carry it and must not
    carry the mirror marker.
    """
    if not channel_dir.exists():
        return
    target = channel_dir / repo
    for found in _find_repositories(channel_dir):
        if found == target:
            continue
        if (found / IMPORT_MARKER).is_file():
            continue
        if (found / feed_layout.MIRROR_MARKER).is_file():
            origin = "created by `bakar feed mirror`"
        else:
            origin = "populated by `bakar feed sync`"
        raise ImportRefused(
            f"{found} holds feed metadata an import did not create, so the channel was not created by an import "
            f"(it was {origin}); choose another channel or remove {found}"
        )

    # Before the metadata test: an interrupted `feed mirror` leaves a marker and no metadata.
    if (target / feed_layout.MIRROR_MARKER).is_file():
        raise ImportRefused(
            f"repository {repo!r} was created by `bakar feed mirror`; choose another channel or remove {target}"
        )
    has_metadata = (target / feed_layout.REPODATA_DIR / feed_layout.REPOMD).is_file() or (
        target / feed_layout.LATEST_POINTER
    ).is_file()
    if has_metadata and not (target / IMPORT_MARKER).is_file():
        raise ImportRefused(
            f"repository {repo!r} has feed metadata an import did not create; choose another channel or remove {target}"
        )


def marker_text(*, label: str, rpms: Mapping[str, str], now: datetime | None = None, layout: str = "pooled") -> str:
    """Return the text :func:`write_marker` writes.

    ``rpms`` maps file name to sha256. The payload carries only the label, the
    layout, the UTC import time and the sorted file list, never a source path.
    """
    stamp = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {
        "kind": "import",
        "label": label,
        "layout": layout,
        "imported": stamp,
        "rpms": [{"file": name, "sha256": rpms[name]} for name in sorted(rpms)],
    }
    return json.dumps(payload, sort_keys=True) + "\n"


def write_marker(
    repo_dir: Path, *, label: str, rpms: Mapping[str, str], now: datetime | None = None, layout: str = "pooled"
) -> Path:
    """Write :data:`IMPORT_MARKER` into ``repo_dir`` atomically and return its path."""
    text = marker_text(label=label, rpms=rpms, now=now, layout=layout)
    repo_dir.mkdir(parents=True, exist_ok=True)
    dest = repo_dir / IMPORT_MARKER
    part = dest.with_name(dest.name + ".part")
    try:
        part.write_text(text)
        os.replace(part, dest)
    finally:
        part.unlink(missing_ok=True)
    return dest


def read_layout(repo_dir: Path) -> str:
    """Return the layout recorded in ``repo_dir``'s import marker; never raises.

    A missing, unreadable, garbled, keyless or other-valued marker reads as ``pooled``.
    """
    try:
        data = json.loads((repo_dir / IMPORT_MARKER).read_text())
        layout = data.get("layout") if isinstance(data, dict) else None
    except OSError, ValueError:
        return "pooled"
    return layout if layout in ("pooled", "self-contained") else "pooled"


def check_layout(repo_dir: Path, requested: str, repo: str) -> None:
    """Refuse a pooled import into a repository recorded as self-contained. Read-only."""
    if requested == "pooled" and read_layout(repo_dir) == "self-contained":
        raise ImportRefused(
            f"repository {repo!r} is self-contained; import it with --layout self-contained, or remove {repo_dir} first"
        )
