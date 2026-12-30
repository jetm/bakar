"""Run one ``bakar feed import``: validate, stage, then render a single repository.

Everything that can fail runs before the first directory is created under the
feed root, so a refused import leaves the feed untouched.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from bakar import feed
from bakar.feed import layout as feed_layout
from bakar.feed import retention as feed_retention
from bakar.feed import selfcontained as feed_selfcontained
from bakar.feed.import_args import (
    DEFAULT_LAYOUT,
    ImportRefused,
    resolve_label,
    validate_layout,
    validate_repo,
    validate_segment,
)
from bakar.feed.import_guard import IMPORT_MARKER, check_layout, check_ownership, marker_text, write_marker
from bakar.feed.import_source import read_listing, scan_source, stage_rpms

_GC_KEEP = 3  # the --keep default of `bakar feed gc`
_RENDER_TIMEOUT_S = 1800


@dataclass(frozen=True, slots=True, kw_only=True)
class ImportRequest:
    """Inputs of one import."""

    source_dir: Path
    release: str
    channel: str
    repo: str
    feed_root: Path
    stage_root: Path
    scripts: Path
    label: str | None = None
    layout: str = DEFAULT_LAYOUT


@dataclass(frozen=True, slots=True, kw_only=True)
class ImportResult:
    """What one import published."""

    feed_root: Path
    channel_dir: Path
    repo: str
    label: str
    packages: int
    newly_pooled: int
    stale_metadata: int = 0
    orphan_pool: int = 0
    layout: str = DEFAULT_LAYOUT


def _is_inside(path: Path, parent: Path) -> bool:
    resolved = path.resolve()
    root = parent.resolve()
    return resolved == root or root in resolved.parents


def check_arguments(request: ImportRequest) -> tuple[str, str, Path]:
    """Validate everything about ``request`` that needs no filesystem state, and return it resolved.

    Returns ``(repo, label, channel_dir)``. It writes nothing, so the command runs it before taking
    the feed lock: a mistyped option is refused without creating the feed root or its lock file.
    """
    validate_layout(request.layout)
    repo = validate_repo(request.repo)
    label = resolve_label(request.source_dir, request.label)
    if _is_inside(request.stage_root, request.feed_root):
        raise ImportRefused(f"stage root {request.stage_root} is inside the feed root {request.feed_root}")
    release = validate_segment(request.release, what="release")
    channel = validate_segment(request.channel, what="channel")
    return repo, label, feed.channel_root(request.feed_root, release=release, channel=channel)


def import_directory(request: ImportRequest) -> ImportResult:
    """Import ``request.source_dir`` into ``<channel>/<repo>`` and return what was published.

    The caller holds the feed lock; this function does not take it.
    """
    repo, label, channel_dir = check_arguments(request)
    check_ownership(channel_dir, repo)
    check_layout(channel_dir / repo, request.layout, repo)
    listing = read_listing(request.source_dir)
    scan_source(request.source_dir, listing)

    with stage_rpms(request.source_dir, listing, stage_parent=request.stage_root) as staged:
        repo_dir = channel_dir / repo
        marked = {rpm.name: rpm.sha256 for rpm in listing}
        if request.layout == "self-contained":
            # The marker lands with the new directory, so a failed conversion keeps the previous marker.
            try:
                feed_selfcontained.write_repository(
                    repo_dir,
                    {rpm.name: staged / rpm.name for rpm in listing},
                    files={IMPORT_MARKER: marker_text(label=label, rpms=marked, layout=request.layout)},
                )
            except feed_selfcontained.SelfContainedError as exc:
                raise ImportRefused(f"{exc}; repository {repo!r} still serves its previous package set") from None
            return _result(request, repo, label, channel_dir, (len(listing), 0))
        newly_pooled = len({rpm.sha256 for rpm in listing if not _pooled(channel_dir, rpm.sha256)})
        repo_dir.mkdir(parents=True, exist_ok=True)
        # The marker lands first so an interruption never leaves metadata without one.
        write_marker(repo_dir, label=label, rpms=marked, layout=request.layout)
        try:
            # devtool-debt: a fixed ceiling on the render, so a hung script cannot hold the feed lock for ever.
            # Ceiling: sets that render in minutes (the three real sets took seconds). Upgrade trigger: a set
            # whose render legitimately takes over 30 minutes. A timeout kills the script only; a createrepo_c
            # it started finishes writing into the script's own temporary directory.
            feed.render_repo(
                scripts=request.scripts,
                staged=staged,
                channel_root=channel_dir,
                subpath=repo,
                timeout=_RENDER_TIMEOUT_S,
            )
        except subprocess.CalledProcessError as exc:
            raise ImportRefused(
                f"{Path(str(exc.cmd[0])).name} exited with status {exc.returncode}; "
                f"repository {repo!r} still serves its previous package set"
            ) from None
        except subprocess.TimeoutExpired as exc:
            raise ImportRefused(
                f"{Path(str(exc.cmd[0])).name} timed out after {_RENDER_TIMEOUT_S} seconds; "
                f"repository {repo!r} still serves its previous package set"
            ) from None
    return _result(request, repo, label, channel_dir, (len(listing), newly_pooled))


def _result(request: ImportRequest, repo: str, label: str, channel_dir: Path, counts: tuple[int, int]) -> ImportResult:
    # Report only: the default retention window `bakar feed gc` uses. Nothing is removed here.
    plan = feed_retention.plan_retention(channel_dir, feed_root=request.feed_root, keep=_GC_KEEP)
    return ImportResult(
        feed_root=request.feed_root,
        channel_dir=channel_dir,
        repo=repo,
        label=label,
        packages=counts[0],
        newly_pooled=counts[1],
        stale_metadata=len(plan.stale_metadata),
        orphan_pool=len(plan.orphan_pool),
        layout=request.layout,
    )


def _pooled(channel_dir: Path, sha256: str) -> bool:
    return (channel_dir / feed_layout.POOL_DIR / sha256[:2] / f"{sha256}.rpm").exists()
