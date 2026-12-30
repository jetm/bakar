"""Carry what a channel publishes into its next sync, without ever shortening it.

A repository is rendered from a staged tree, so a package that is not staged
disappears from the published list. The channel's own package lists are the
memory: each package a repository lists now is linked into the staged tree
beside the new build's, the renderer sees both, and the stage can be emptied.

``createrepo_c`` skips a link that points nowhere, prints nothing and exits 0.
So every rendered repository is read back and compared with what it must list.

Nothing here decides what is published or when; the caller orders these steps so
that the published lists stay whole.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from bakar.feed import layout as feed_layout
from bakar.feed.mirror_paths import UnsafePathError, validate_repo_path
from bakar.feed.selfcontained import SelfContainedError, write_repository
from bakar.feed_compose_source import ComposeError, PrimaryEntry, package_path, primary_entries

if TYPE_CHECKING:
    from collections.abc import Mapping

# Where links to already published packages go inside a staged repository. The
# renderer drops the location from the metadata, so the name reaches no client.
_CARRIED = "_carried"


class FeedMergeError(RuntimeError):
    """A sync that would lose published packages, or could not tell; the message is one line."""

    def __init__(self, message: str) -> None:
        # Some reasons quote text from metadata or the file system.
        super().__init__(" ".join(message.splitlines()))


@dataclass(frozen=True, slots=True)
class Published:
    """What a repository lists now: package file name to the file that holds it.

    ``exists`` says whether the repository has a readable index.
    """

    packages: Mapping[str, Path]
    exists: bool = False
    warning: str | None = None
    sizes: Mapping[str, int] = field(default_factory=dict)
    checksums: Mapping[str, str] = field(default_factory=dict)


def _present(path: Path) -> bool:
    """Whether ``path`` has a directory entry; any other doubt raises ``OSError``."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True


def _file_name(entry: PrimaryEntry) -> str:
    """Return the name a build gives this package's file."""
    name = f"{entry.name}-{entry.version}-{entry.release}.{entry.arch}.rpm"
    if "/" in name or "\0" in name:
        # A mirrored list is another publisher's text, and this becomes a file name.
        raise ComposeError(f"package {entry.name!r} has a name, version or release that is not a file name")
    return name


def _entries(repo_dir: Path, repo: str) -> dict[str, PrimaryEntry]:
    """Read a repository's list by file name; of two entries with one name the first counts."""
    entries: dict[str, PrimaryEntry] = {}
    for entry in primary_entries(repo_dir, repo):
        entries.setdefault(_file_name(entry), entry)
    return entries


def _announced_snapshot(channel_dir: Path, repo: str) -> Path | None:
    """Return ``repo`` in the newest snapshot a pointer announces and that holds it.

    Raises when a pointer cannot be read, because "none" would then be a guess.
    """
    try:
        machines = list((channel_dir / feed_layout.TARGET_DIR).iterdir())
    except FileNotFoundError:
        return None
    found: list[tuple[str, str]] = []
    for machine in machines:
        try:
            text = (machine / feed_layout.LATEST_POINTER).read_text(encoding="utf-8")
        except FileNotFoundError, NotADirectoryError:
            continue
        data = json.loads(text)
        snapshot = str(data["id"])
        if snapshot in {"", ".", ".."} or "/" in snapshot:
            raise ValueError(f"{machine / feed_layout.LATEST_POINTER} names no snapshot")
        held = channel_dir / feed_layout.SNAPSHOTS_DIR / snapshot / repo
        if _present(held / feed_layout.REPODATA_DIR / feed_layout.REPOMD):
            found.append((str(data.get("created", "")), snapshot))
    return channel_dir / feed_layout.SNAPSHOTS_DIR / max(found)[1] / repo if found else None


def _refusal(channel_dir: Path, repo: str, reason: object) -> FeedMergeError:
    repo_dir = channel_dir / repo
    try:
        copy = _announced_snapshot(channel_dir, repo)
        holds = (
            _present(repo_dir / feed_layout.REPODATA_DIR / feed_layout.REPOMD)
            or next(repo_dir.rglob("*.rpm"), None) is not None
        )
    except OSError, ValueError, KeyError, TypeError:
        where = "bakar cannot tell which announced snapshot holds it"
    else:
        if copy:
            where = f"the newest announced snapshot that holds it is {copy}"
        elif holds:
            where = (
                f"no announced snapshot holds it, so {repo_dir} may be the only copy of its packages: "
                "fix the cause and do not delete it"
            )
        else:
            where = f"no announced snapshot holds it, so deleting {repo_dir} loses nothing that was announced"
    # A reader's reason opens with the repository, which the message has already named.
    cause = str(reason).removeprefix(f"repository {repo!r}: ")
    return FeedMergeError(
        f"cannot read what repository {repo!r} publishes at {repo_dir}: {cause}. Nothing was staged; {where}"
    )


def _held_by_a_snapshot(channel_dir: Path, repo: str) -> bool:
    """Whether a snapshot lists packages of ``repo``; an empty copy is nothing that could be lost."""
    # Not a glob: that skips a directory it cannot read, and the repository would pass for new.
    try:
        snapshots = list((channel_dir / feed_layout.SNAPSHOTS_DIR).iterdir())
    except FileNotFoundError:
        return False
    return any(
        _present(snapshot / repo / feed_layout.REPODATA_DIR / feed_layout.REPOMD) and _entries(snapshot / repo, repo)
        for snapshot in snapshots
    )


def _refuse_dead_links(channel_dir: Path, repo: str) -> None:
    """Refuse a link that points nowhere on the way to the list: it reads like "never published"."""
    path = channel_dir
    for part in (*repo.split("/"), feed_layout.REPODATA_DIR):
        path /= part
        if path.is_symlink():
            path.stat()


def recover_swap(repo_dir: Path) -> str | None:
    """Put back a repository that a killed ``write_repository`` left under ``.<name>.old``.

    Returns a warning when it did. ``.old`` without ``.new`` cannot be told from
    a directory deleted on purpose after a finished write, so it refuses.
    """
    old = repo_dir.parent / f".{repo_dir.name}.old"
    new = repo_dir.parent / f".{repo_dir.name}.new"
    try:
        if _present(repo_dir) or not _present(old):
            return None
        if _present(new):
            old.rename(repo_dir)
            return f"a write of {repo_dir} was killed half way; put the previous repository back"
    except OSError as exc:
        raise FeedMergeError(f"cannot recover the repository {repo_dir}: {exc}") from None
    raise FeedMergeError(f"{repo_dir} is missing and {old} is left over; rename {old} back or delete it")


def read_published(channel_dir: Path, repo: str) -> Published:
    """Return the packages ``repo`` lists now; none when it was never published.

    Any doubt refuses: reading "nothing" from a list that does hold packages
    would publish a list without them.
    """
    try:
        validate_repo_path(repo, origin="repo map")
    except UnsafePathError as exc:
        raise FeedMergeError(str(exc)) from None
    # Before ``resolve``, which turns a link that points nowhere into a plain missing path.
    for path in (channel_dir.parent, channel_dir):
        try:
            if path.is_symlink():
                path.stat()
        except OSError as exc:
            raise FeedMergeError(f"cannot follow the link {path}: {exc.strerror or exc}. Nothing was staged") from None
    channel_dir = channel_dir.resolve()
    repo_dir = channel_dir / repo
    try:
        recovered = recover_swap(repo_dir)
    except FeedMergeError as exc:
        raise FeedMergeError(f"{exc}. Nothing was staged") from None
    try:
        _refuse_dead_links(channel_dir, repo)
        if not _present(repo_dir / feed_layout.REPODATA_DIR / feed_layout.REPOMD):
            if not _present(repo_dir / feed_layout.REPODATA_DIR):
                # A reset deletes the repository's directory. One left without metadata was emptied
                # or its disk is not there, unless a publish across disks stopped while filling it.
                # An empty snapshot copy, which every sync writes for an extension repository, holds
                # nothing to lose.
                stopped = _present(repo_dir / f".{feed_layout.REPODATA_DIR}.part")
                if _present(repo_dir) and not stopped and _held_by_a_snapshot(channel_dir, repo):
                    raise FeedMergeError(
                        f"cannot read what repository {repo!r} publishes at {repo_dir}: its metadata is gone "
                        "and a snapshot lists its packages. Nothing was staged; mount its disk or restore it, "
                        "or delete the directory to publish only new builds"
                    )
                return Published({}, warning=recovered)
            if _held_by_a_snapshot(channel_dir, repo):
                raise _refusal(channel_dir, repo, "it has metadata but no index, and a snapshot holds a copy")
            unfinished = f"{repo_dir} has metadata but no index, so its first sync never finished"
            return Published({}, warning="; ".join(filter(None, (recovered, unfinished))))
        entries = _entries(repo_dir, repo)
        packages = {name: package_path(channel_dir, entry, repo, linked_pool=True) for name, entry in entries.items()}
    except (OSError, ComposeError, ValueError, KeyError, TypeError) as exc:  # the last three: a damaged pointer
        raise _refusal(channel_dir, repo, exc) from None
    sizes = {name: entry.size for name, entry in entries.items() if entry.size is not None}
    checksums = {name: entry.checksum for name, entry in entries.items()}
    return Published(packages, exists=True, warning=recovered, sizes=sizes, checksums=checksums)


def side_path(repo: str) -> str:
    """Return where ``repo`` is rendered before it is published: same depth, so the same pool locations."""
    return f"{feed_layout.SIDE_PREFIX}{repo}"


def clear_side(channel_dir: Path) -> None:
    """Remove every side directory of the channel, of any repository.

    One left by a killed sync names files that may be gone and keeps ``gc`` from
    reclaiming the pool.
    """
    try:
        for entry in channel_dir.iterdir():
            if not entry.name.startswith(feed_layout.SIDE_PREFIX):
                continue
            if entry.is_symlink():
                entry.unlink()
            elif entry.is_dir():
                shutil.rmtree(entry)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise FeedMergeError(f"cannot remove a side directory below {channel_dir}: {exc}") from None


def _move(source: Path, destination: Path) -> None:
    """Move the file ``source`` to ``destination``, copying first when they are on different file systems."""
    try:
        source.replace(destination)
    except OSError as exc:
        # A repository may be a link to, or a mount from, another disk than the channel.
        if exc.errno != errno.EXDEV:
            raise
    else:
        return
    temporary = destination.with_name(f".{destination.name}.part")
    shutil.copy2(source, temporary)
    temporary.replace(destination)


def _move_metadata(source: Path, destination: Path) -> None:
    """Move the files of ``source`` into ``destination``, the index last."""
    # The other names carry their content hash, so nothing the old index names is overwritten.
    for entry in source.iterdir():
        if entry.name != feed_layout.REPOMD:
            _move(entry, destination / entry.name)
    _move(source / feed_layout.REPOMD, destination / feed_layout.REPOMD)


def publish(channel_dir: Path, repo: str) -> None:
    """Move the checked metadata at ``side_path(repo)`` to ``repo``; readers see the old list or the new one."""
    new = channel_dir / side_path(repo) / feed_layout.REPODATA_DIR
    live = channel_dir / repo / feed_layout.REPODATA_DIR
    try:
        if not (new / feed_layout.REPOMD).is_file():
            raise FeedMergeError(f"cannot publish {live.parent}: {new} has no index")
        if _present(live):
            _move_metadata(new, live)
            return
        if not _present(live.parent):
            # A new repository arrives whole, so a failed first publish leaves no directory behind.
            live.parent.parent.mkdir(parents=True, exist_ok=True)
            new.parent.rename(live.parent)
            return
        try:
            new.rename(live)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
        else:
            return
        # On another disk the directory is filled beside its place: half of one there
        # would read as damage and refuse every later sync.
        filled = live.with_name(f".{feed_layout.REPODATA_DIR}.part")
        filled.mkdir(exist_ok=True)
        _move_metadata(new, filled)
        filled.rename(live)
    except OSError as exc:
        raise FeedMergeError(f"cannot publish {live.parent}: {exc}") from None


def empty_stage(stage_root: Path, release: str, channel: str) -> None:
    """Remove ``<stage_root>/<release>/<channel>``, and nothing that a link leads to."""
    for name in (release, channel):
        # An empty or "." part vanishes from the joined path and would widen what is removed.
        if name in {"", ".", ".."} or "/" in name or "\0" in name:
            raise FeedMergeError(f"{name!r} is not a single directory name; the stage was not touched")
    target = stage_root / release / channel
    try:
        if target.resolve() != stage_root.resolve() / release / channel:
            raise FeedMergeError(f"{target} leads outside the stage directory; remove that link, then retry")
        shutil.rmtree(target)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise FeedMergeError(f"cannot empty the stage directory {target}: {exc}") from None


def carry_over(
    published: Mapping[str, Path], staged: Path, sizes: Mapping[str, int] | None = None
) -> Mapping[str, Path]:
    """Link each published package the build did not stage into ``staged``.

    Returns every file name there with its staged path. A published file that
    is not the size its list declares in ``sizes`` is refused: rendering it
    again would give the damaged bytes a checksum that verifies.
    """
    links = staged / _CARRIED
    try:
        files = {rpm.name: rpm for rpm in staged.rglob("*.rpm")}
        for name, source in published.items():
            if name not in files:
                listed = (sizes or {}).get(name)
                if listed is not None and (held := source.stat().st_size) != listed:
                    raise FeedMergeError(
                        f"the published package file {source} holds {held} bytes and the channel lists {listed} "
                        f"for {name}, so it is damaged; restore it, or build that package again and sync"
                    )
                links.mkdir(parents=True, exist_ok=True)
                files[name] = links / name
                files[name].symlink_to(source.absolute())
    except OSError as exc:
        raise FeedMergeError(f"cannot link the published packages into {links}: {exc}") from None
    return files


def _repair(pooled: Path, staged: Path) -> None:
    """Replace ``pooled`` by a copy of ``staged``, with one rename."""
    fd, name = tempfile.mkstemp(dir=pooled.parent, prefix=f".{pooled.name}.", suffix=".part")
    os.close(fd)
    temporary = Path(name)
    try:
        # copy2 takes the mode too: mkstemp's 0600 would hide the file from the web server.
        shutil.copy2(staged, temporary)
        temporary.replace(pooled)
    finally:
        temporary.unlink(missing_ok=True)


def _pooled_path(channel_dir: Path, entry: PrimaryEntry, subpath: str) -> Path:
    """Return the pool file ``entry`` of the repository at ``subpath`` names, also for a repository in a snapshot."""
    top, _, rest = subpath.partition("/")
    if top == feed_layout.SNAPSHOTS_DIR:
        # package_path accepts no path below snapshots/. Two levels up, the same
        # repository in the channel names the same pool file with two fewer "../".
        if not entry.href.startswith("../../"):
            raise ComposeError(f"package {entry.name!r} in repository {subpath!r} is not in the channel's pool")
        entry = replace(entry, href=entry.href.removeprefix("../../"))
        subpath = rest.partition("/")[2]
    return package_path(channel_dir, entry, subpath, linked_pool=True)


def _digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def check_rendered(
    channel_dir: Path,
    subpath: str,
    expected: Mapping[str, Path],
    published: Mapping[str, str] | None = None,
    verified: set[Path] | None = None,
) -> None:
    """Fail unless the repository at ``subpath`` lists every file of ``expected``, then repair damaged pool files.

    The renderer copies to the final name and skips a file that exists, so a
    killed or full-disk render, or damage since, would be published again.
    A carried package must also list the checksum ``published`` had for it:
    the renderer hashes whatever the file holds now. ``verified`` collects the
    pool files read, so that one sync reads each once.
    """
    if not expected:
        # The renderer writes nothing for a staged tree without packages.
        return
    where = channel_dir / subpath
    try:
        listed = _entries(where, subpath)
    except ComposeError as exc:
        raise FeedMergeError(f"cannot read {where} back after rendering it: {exc}") from None
    missing = sorted(expected.keys() - listed.keys())
    if missing:
        raise FeedMergeError(
            f"{where} lists {len(expected) - len(missing)} of {len(expected)} expected packages after rendering; "
            f"missing: {', '.join(missing[:3])}{', ...' if len(missing) > 3 else ''}"
        )
    for name, staged in expected.items():
        before = (published or {}).get(name)
        now = listed[name].checksum
        # Another length is another kind of checksum, which says nothing about the bytes.
        if staged.parent.name == _CARRIED and before is not None and len(before) == len(now) and before != now:
            raise FeedMergeError(
                f"the published package file for {name} no longer has the checksum the channel lists, "
                f"so it is damaged; {where} was not published. Restore it, or build that package again and sync"
            )
    try:
        for name, staged in expected.items():
            pooled = _pooled_path(channel_dir, listed[name], subpath)
            checksum = listed[name].checksum
            # A carried package is its own pool file, so only its size is looked at here. The
            # renderer skipped a file that was there for a built one, so that one is read.
            if pooled in (verified or ()) or (
                staged.parent.name == _CARRIED and pooled.stat().st_size == staged.stat().st_size
            ):
                continue
            # A mismatch against the staged file itself may be another staged file of the same name.
            if _digest(pooled) != checksum:
                if _digest(staged) != checksum:
                    raise FeedMergeError(f"{pooled} is damaged and no staged file of {name} can replace it")
                _repair(pooled, staged)
            if verified is not None:
                verified.add(pooled)
    except (OSError, ComposeError) as exc:
        raise FeedMergeError(f"cannot check the package files of {where}: {exc}") from None


def create_empty_repository(repo_dir: Path) -> None:
    """Write a repository that lists nothing, replacing what ``repo_dir`` holds."""
    try:
        write_repository(repo_dir, {})
    except (SelfContainedError, OSError) as exc:
        raise FeedMergeError(f"cannot create the empty repository {repo_dir}: {exc}") from None


def ensure_extension(repo_dir: Path) -> str | None:
    """Create an extension repository where ``repo_dir`` is missing or empty; return a warning, if any.

    Anything else stays as it is, because its content belongs to another writer.
    """
    try:
        # First: ``write_repository`` would rename a leftover ``.old`` back itself and then delete it.
        recovered = recover_swap(repo_dir)
    except FeedMergeError as exc:
        return str(exc)
    old = repo_dir.parent / f".{repo_dir.name}.old"
    try:
        try:
            held = any(repo_dir.iterdir())
        except FileNotFoundError:
            held = False
        if held:
            if (repo_dir / feed_layout.REPODATA_DIR / feed_layout.REPOMD).is_file():
                return recovered
            left = f"{repo_dir} holds files but no index, so clients cannot read it; run createrepo_c on it"
        elif _present(old):
            left = f"{repo_dir} is empty and {old} is left over; rename {old} back or delete it"
        elif repo_dir.is_symlink():
            left = f"{repo_dir} is a link to no packages; remove it, then sync again"
        else:
            create_empty_repository(repo_dir)
            return recovered
    except FeedMergeError as exc:
        # This may be another machine's repository; it must not stop the sync that was asked for.
        left = str(exc)
    except OSError as exc:
        left = f"cannot read the extension repository {repo_dir}: {exc}"
    return "; ".join(filter(None, (recovered, left)))
