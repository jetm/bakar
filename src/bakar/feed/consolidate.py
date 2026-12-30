"""Read the release and channel a build declares, and check a pair to publish under.

Both come from the build's declared ``DISTRO_CODENAME`` and from nowhere else.
The repository map carries a ``$releasever`` placeholder that the renderer
substitutes, so a tree's release cannot be recovered from it, and a release
guessed from a directory name files packages where no target will resolve them.
A tree that declares nothing reads as None - the caller decides what to do with
an unknown, which is a decision and not a default. Local builds commonly declare
``dev/local``.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

# Bitbake writes the resolved value of many variables here, which makes it the
# one place a finished tree still states the release it was built for.
_TESTDATA_GLOB = "images/*/*.testdata.json"

_CODENAME_KEY = "DISTRO_CODENAME"


def _read_testdata(deploy_root: Path, machine: str | None) -> dict[str, str]:
    """Return the built machine's newest readable testdata mapping, else the newest, else an empty one.

    A tree built for several machines or images keeps their older files, so the
    files under ``images/<machine>/`` come first. Within that group, and among
    the rest, the order is newest first by the modification time of the file a
    symlink points to, ties broken by name. One that cannot be stat'ed or read
    is skipped. ``machine`` is None when the caller does not know it.
    """
    dated: list[tuple[int, Path]] = []
    for candidate in sorted(deploy_root.glob(_TESTDATA_GLOB)):
        try:
            dated.append((candidate.stat().st_mtime_ns, candidate))
        except OSError:
            continue
    # The sort is stable, so equal keys keep the name order above.
    for _, candidate in sorted(dated, key=lambda entry: (entry[1].parent.name == machine, entry[0]), reverse=True):
        try:
            loaded = json.loads(candidate.read_text())
        except OSError, ValueError:
            continue
        if isinstance(loaded, dict):
            return loaded
    return {}


def _split_codename(codename: str | None) -> tuple[str | None, str | None]:
    """Split ``release/channel``, returning (None, None) when unusable.

    A codename without a separator is not half an answer - it names a release
    with no channel, and inventing ``edge`` for it would be the guess this
    module exists to avoid.
    """
    if not codename or "/" not in codename:
        return None, None
    release, channel = codename.split("/", 1)
    return (release or None), (channel or None)


def declared_release_channel(deploy_root: Path, machine: str | None = None) -> tuple[str | None, str | None]:
    """Return the ``(release, channel)`` a build's testdata declares, or ``(None, None)``.

    The single reader for the build's ``DISTRO_CODENAME``: the sync default and
    the preflight cross-check both call it, so a default taken from here can
    never be a pair the check then refuses. A missing or unparseable testdata
    file, a codename that is not a string, one with no ``/``, and one whose
    parts are not each a single plain path component all come back as
    ``(None, None)`` - the caller falls back to the constants rather than guess.
    The pair becomes ``feed_root/release/channel``, so ``2026/../../x`` or
    ``2026//srv/x`` would otherwise render, index and gc outside the feed.
    Local reads only.
    """
    return release_channel_of(_read_testdata(deploy_root, machine).get(_CODENAME_KEY))


def release_channel_of(codename: object) -> tuple[str | None, str | None]:
    """Return the ``(release, channel)`` a ``DISTRO_CODENAME`` value names, or ``(None, None)``.

    A value that is not a string, has a missing part, or has a part that is not
    a single plain path component (``.``, ``..``, or one holding ``/`` or ``\\``)
    gives ``(None, None)``: the pair becomes ``feed_root/release/channel``.
    """
    if not isinstance(codename, str):
        return None, None
    release, channel = _split_codename(codename)
    if release is None or channel is None:
        return None, None
    for part in (release, channel):
        if part in {".", ".."} or "/" in part or "\\" in part:
            return None, None
    return release, channel


def publish_pair_refusal(
    declared_release: str | None,
    declared_channel: str | None,
    typed_release: str | None,
    typed_channel: str | None,
) -> str | None:
    """Return why a delta cannot be published under this pair, or ``None`` when it can.

    The one rule shared by the local and the ``--from`` refresh. A typed release
    that differs from a declared one is refused: repository metadata stays
    separate per release. A half the build does not declare must be typed, and
    each missing half is named. A differing typed channel is not refused.
    """
    if typed_release is not None and declared_release and typed_release != declared_release:
        declared = f"{declared_release}/{declared_channel or '-'}"
        return (
            f"requested release {typed_release} but the build declares {declared}; "
            "repository metadata stays separate per release"
        )
    release = typed_release if typed_release is not None else declared_release
    channel = typed_channel if typed_channel is not None else declared_channel
    if not release and not channel:
        return "the build declares no release and channel; request one with --release and --channel"
    for kind, value in (("release", release), ("channel", channel)):
        if not value:
            return f"the build declares no {kind}; request one with --{kind}"
    return None
