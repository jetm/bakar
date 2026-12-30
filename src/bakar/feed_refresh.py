"""Lock, guards and publishing for a delta feed refresh.

A refresh wipes and rewrites the delta channel directory, so it must not run
beside another refresh, beside a build that is writing the same workspace, over a
mirrored repository, or with a stage root that is really the synced feed. Every
refusal here raises before the caller writes anything; the lock file, a sibling
of the synced feed root, is the only file created ahead of them.

:func:`publish_delta` is the shared tail of a local and a remote refresh: it
renders the delta beside the served one and swaps it in last.
"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast

from bakar import feed, feed_delta, feed_filter, feed_lock, feed_preflight, run_discovery

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

    from bakar.config import BuildConfig
    from bakar.diagnostics import CheckResult
    from bakar.user_config import UserConfig


LOCK_SUFFIX = "-delta.lock"
# Where :func:`_swap_in` puts the served tree while the new one takes its place, on
# a filesystem that cannot exchange the two.
_ASIDE_PREFIX = ".bakar-aside-"
# A tree on its way out; see :func:`_discard`.
_DISCARD_PREFIX = ".bakar-discard-"
# An empty file beside a previous tree that a failed swap left in the unfinished one.
_KEEP_PREFIX = ".bakar-keep-"
# `renameat2` arguments, from <fcntl.h> and <linux/fs.h>.
_AT_FDCWD = -100
_RENAME_EXCHANGE = 2
_NO_EXCHANGE = (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP, errno.EPERM)
# What is left of a name such as ".old" or "..old": `with_name` refuses these.
_NOT_A_CHANNEL = ("", ".", "..")
# Lock files this process holds, resolved; see :func:`refresh_lock`.
_held_locks: set[Path] = set()


class RefreshRefusedError(RuntimeError):
    """A refresh guard refused; the message names the cause and the way out."""


def lock_path(feed_dir: Path) -> Path:
    """The refresh lock for ``feed_dir``: a sibling file, so the synced root is never written."""
    return feed_dir.parent / f"{feed_dir.name}{LOCK_SUFFIX}"


@contextmanager
def refresh_lock(feed_dir: Path) -> Generator[None]:
    """Hold an exclusive non-blocking POSIX lock on the sibling :func:`lock_path` of ``feed_dir``.

    The lock cannot exist before its file does, so the file is opened (created
    when absent) and locked in one step, and nothing else is written first. It
    sits beside the synced feed root rather than inside it: the refresh must not
    write into that root, and the file would otherwise be served with the feed.
    A second holder is refused rather than queued: the second refresh would wipe
    the delta the first is still building.

    It is ``fcntl.lockf`` and not ``flock`` so that it excludes a refresh on
    another host over NFS; :mod:`bakar.feed_lock` has the reasoning. A POSIX
    lock belongs to the process: a second ``lockf`` here would succeed, and
    closing any descriptor of the file drops the lock. A path this process
    already holds is therefore refused before the file is opened, and closing
    the file is what releases the lock.
    """
    path = lock_path(feed_dir)
    key = path.resolve()
    refusal = f"another refresh holds {path}; wait for it to finish, then retry"
    if key in _held_locks:
        raise RefreshRefusedError(refusal)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as fh:
        try:
            fcntl.lockf(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EACCES):
                raise
            raise RefreshRefusedError(refusal) from exc
        _held_locks.add(key)
        try:
            yield
        finally:
            _held_locks.discard(key)


def check_stage_root(delta_stage_root: Path, *, feed_root: Path, sync_stage_root: Path) -> None:
    """Refuse a delta stage root that resolves to what ``feed sync`` publishes or stages.

    The refresh wipes its stage root. Resolved, so a symlink onto the synced
    feed does not slip past a string comparison.
    """
    resolved = delta_stage_root.resolve()
    if resolved == feed_root.resolve():
        raise RefreshRefusedError(
            f"the delta stage root {delta_stage_root} resolves to the synced feed root {feed_root}; "
            "a refresh would wipe the published packages"
        )
    if resolved == sync_stage_root.resolve():
        raise RefreshRefusedError(
            f"the delta stage root {delta_stage_root} resolves to the synced stage root {sync_stage_root}; "
            "a refresh would wipe the stage of a running `feed sync`"
        )


def check_no_mirror_markers(channel_dir: Path) -> None:
    """Refuse when any sub-repository under the delta channel directory is a mirror."""
    if not channel_dir.is_dir():
        return
    marked = sorted(p.parent for p in channel_dir.rglob(feed.MIRROR_MARKER))
    if marked:
        raise RefreshRefusedError(
            f"{marked[0]} carries {feed.MIRROR_MARKER}, so `bakar feed mirror` created it; "
            "a refresh would replace another publisher's metadata. Choose another feed root "
            "or remove the mirrored repository"
        )


def check_no_live_build(workspace: Path, *, user_config: UserConfig | None = None) -> None:
    """Refuse while a build is running in the workspace.

    A running build rewrites the deploy tree the refresh stages from.
    """
    live = run_discovery.live_workspace_runs(workspace, user_config=user_config)
    if live:
        names = ", ".join(c.run_dir.name for c in live)
        raise RefreshRefusedError(
            f"a build is running in {workspace} ({names}); wait for it or `bakar stop` it, then retry"
        )


def check_guards(  # noqa: PLR0913
    *,
    workspace: Path,
    feed_root: Path,
    sync_stage_root: Path,
    delta_stage_root: Path,
    release: str,
    channel: str,
    user_config: UserConfig | None = None,
) -> None:
    """Run every refusal check, cheapest and least stateful first. Writes nothing."""
    check_stage_root(delta_stage_root, feed_root=feed_root, sync_stage_root=sync_stage_root)
    check_no_live_build(workspace, user_config=user_config)
    check_no_mirror_markers(feed.channel_root(delta_stage_root, release=release, channel=channel))


def preflight_results(
    *,
    scripts: Path | None,
    deploy_dir: Path | None,
    roots: feed.FeedRoots | None,
    release: str,
    channel: str,
) -> list[CheckResult]:
    """Preflight that works before a first build.

    ``deploy_dir=None`` skips the build-output checks, since the refresh builds
    first and a deploy tree does not exist yet. Pass the deploy directory after
    the build to run ``check_build_output`` and the freshness checks. A missing
    scripts checkout is reported in both phases.
    """
    results = feed_preflight.preflight(
        roots=roots,
        build=feed_preflight.PreflightBuild(deploy_dir=deploy_dir, scripts=scripts, release=release, channel=channel),
    )
    if scripts is None and deploy_dir is None:
        results.extend(feed_preflight.check_scripts(None))
    return results


class RefreshFailedError(RuntimeError):
    """The refresh could not complete; the message says what was missing and what was left untouched."""


class _TreeKeptError(RefreshFailedError):
    """A previous tree is still inside an unfinished ``.new`` tree, which must not be wiped."""


@dataclass(frozen=True, kw_only=True, slots=True)
class RefreshRequest:
    """One refresh: what to build, where the delta lands, and what it was built against.

    ``delta_root`` is the feed root the delta is published into and ``work_root``
    is the stage root the publish unions into; both are wiped (their
    ``release/channel`` directory only) before the new delta is written.
    ``feed_root`` and ``sync_stage_root`` are the ordinary sync's roots, named so
    the guards can refuse a delta root that aliases them. ``base_*`` describe the
    published feed the delta was built against and come from the caller.
    """

    cfg: BuildConfig
    kas_yaml: Path
    recipes: tuple[str, ...]
    feed_root: Path
    sync_stage_root: Path
    delta_root: Path
    work_root: Path
    release: str = feed.DEFAULT_RELEASE
    channel: str = feed.DEFAULT_CHANNEL
    base_release: str = feed.DEFAULT_RELEASE
    base_channel: str = feed.DEFAULT_CHANNEL
    base_snapshot_id: str | None = None
    snapshot: bool = False
    user_config: UserConfig | None = None


@dataclass(frozen=True, slots=True)
class RefreshResult:
    channel_dir: Path
    run_id: str
    recipes: tuple[str, ...]
    sync: dict[str, object]
    entries: list[feed_delta.RecipeEntry]
    warnings: tuple[str, ...] = ()
    # The pair the delta was published under; a remote refresh takes it from the build.
    release: str | None = None
    channel: str | None = None
    notes: tuple[str, ...] = ()


def check_typed_pair(requested_release: str | None, requested_channel: str | None) -> None:
    """Refuse a typed release or channel that is not one directory name.

    Both become directory names under the delta root, and the remote path applies
    the same rule. Callers run it before building, because a malformed value is
    knowable without the build.
    """
    for what, value in (("release", requested_release), ("channel", requested_channel)):
        if value is not None and not feed.is_directory_name(value):
            raise RefreshFailedError(f"requested {what} {value!r} is not a single directory name; nothing was built")


def resolve_publish_pair(
    declared_release: str | None,
    declared_channel: str | None,
    requested_release: str | None,
    requested_channel: str | None,
) -> tuple[str | None, str | None, tuple[str, ...]]:
    """Pick the (release, channel) a delta is published under, plus any warnings.

    A requested release that differs from a declared one is refused: repository
    metadata stays separate per release. A requested channel that differs from a
    declared one is kept with a warning, since consumers must name the delta path.
    """
    check_typed_pair(requested_release, requested_channel)
    declared = f"{declared_release or '-'}/{declared_channel or '-'}"
    if requested_release is not None and declared_release and requested_release != declared_release:
        raise RefreshFailedError(
            f"requested release {requested_release} but the build declares {declared}; "
            "repository metadata stays separate per release; the previous delta is untouched"
        )
    warnings: tuple[str, ...] = ()
    if requested_channel is not None and declared_channel and requested_channel != declared_channel:
        warnings = (
            f"requested channel {requested_channel} but the build declares {declared}; "
            "consumers must name this delta's path",
        )
    release = requested_release if requested_release is not None else declared_release
    channel = requested_channel if requested_channel is not None else declared_channel
    return release or None, channel or None, warnings


def _createrepo(repo: Path) -> None:
    """Write gzip-compressed ``repodata/`` for the RPMs under ``repo``, hrefs relative to ``repo``."""
    subprocess.run(["createrepo_c", "--general-compress-type", "gz", str(repo)], check=True)


def make_repos_self_contained(channel_dir: Path, stage_channel: Path, sync: dict[str, object]) -> list[str]:
    """Replace the pooled repositories ``feed.sync`` rendered with self-contained ones.

    ``render-pool-local`` writes ``repodata/`` whose ``location_href`` points at
    ``../../_pkgs/<aa>/<sha>.rpm``, outside the repository directory. A consumer
    that mounts one repository directory on its own (avocado-cli mounts a path
    feed at ``/run/avocado-feeds/paths/<name>``) cannot follow that. Each
    rendered repository (and each snapshot copy of it) therefore gets its staged
    RPMs hardlinked in under ``<arch>/`` (copied across filesystems), fresh
    ``createrepo_c`` metadata with hrefs relative to the repository directory, and
    the channel's ``_pkgs`` pool is dropped. The ordinary ``feed sync`` is not
    routed through here and keeps the pooled layout.

    A repository the build staged no RPMs for (the ``sdk`` repository of a
    target-only recipe) is removed rather than left as an empty one, and is
    left out of the returned list of repositories that now exist.
    """
    snapshot = sync.get("snapshot")
    kept_roots: list[str] = []
    for root in (str(r) for r in cast("list[object]", sync.get("repos", []))):
        staged = stage_channel / root
        rpms = sorted(staged.rglob("*.rpm")) if staged.is_dir() else []
        subpaths = [root] if not snapshot else [root, f"snapshots/{snapshot}/{root}"]
        for sub in subpaths:
            repo = channel_dir / sub
            if not rpms:
                _wipe(repo)
                _prune_empty_parents(repo.parent, channel_dir)
                continue
            _wipe(repo / "repodata")
            for rpm in rpms:
                dest = repo / rpm.relative_to(staged)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.unlink(missing_ok=True)
                feed_filter.link_or_copy(rpm, dest)
            _createrepo(repo)
        if rpms:
            kept_roots.append(root)
    _wipe(channel_dir / "_pkgs")
    return kept_roots


def _prune_empty_parents(path: Path, stop: Path) -> None:
    """Remove ``path`` and its parents up to, not including, ``stop`` while each is empty."""
    while path != stop and stop in path.parents:
        try:
            path.rmdir()
        except OSError:
            return
        path = path.parent


def _wipe(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


def _sibling(path: Path, suffix: str) -> Path:
    return path.with_name(path.name + suffix)


def _aside_of(final: Path) -> Path:
    return final.with_name(_ASIDE_PREFIX + final.name)


def _discard(tree: Path) -> None:
    """Remove the channel tree ``tree`` under a name that no refresh puts back.

    Renamed first, so that a removal cut short never leaves half a tree at the
    served path or at an aside path, from where the next refresh would restore it.
    """
    doomed = tree.with_name(_DISCARD_PREFIX + tree.name.removeprefix(_ASIDE_PREFIX))
    _wipe(doomed)
    if tree.exists(follow_symlinks=False):
        tree.rename(doomed)
        _wipe(doomed)


def _exchange(first: Path, second: Path) -> bool:
    """Swap two existing paths in one step; False when the system or the filesystem cannot."""
    try:
        renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError:
        return False
    renameat2.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    renameat2.restype = ctypes.c_int
    if renameat2(_AT_FDCWD, os.fsencode(first), _AT_FDCWD, os.fsencode(second), _RENAME_EXCHANGE) == 0:
        return True
    code = ctypes.get_errno()
    if code in _NO_EXCHANGE:
        return False
    raise OSError(code, os.strerror(code), str(first), None, str(second))


def _swap_in(new: Path, final: Path) -> Path | None:
    """Move ``new`` to ``final``. Returns where any existing ``final`` went: ``new`` itself, or its aside path."""
    final.parent.mkdir(parents=True, exist_ok=True)
    aside = None
    if final.exists():
        if _exchange(new, final):
            return new
        aside = _aside_of(final)
        _discard(aside)
        final.rename(aside)
    try:
        new.rename(final)
    except OSError:
        if aside is not None:
            aside.rename(final)
        raise
    return aside


def _put_back(new: Path, final: Path, old: Path | None) -> None:
    """Undo one :func:`_swap_in` that returned ``old``.

    An exchange that cannot be undone leaves the old tree at its aside path, because
    :func:`publish_delta` wipes the tree that holds ``new``. When the old tree cannot
    be moved there either, it stays at ``new``, marked, and :class:`_TreeKeptError`
    tells the caller not to wipe it.
    """
    if old != new:
        try:
            _discard(final)
            if old is not None:
                old.rename(final)
        except OSError as exc:
            if old is None:
                raise
            raise RefreshFailedError(f"{final} could not be put back ({exc}); the previous tree is at {old}") from exc
        return
    try:
        if _exchange(new, final):
            return
        cause = None
    except OSError as exc:
        cause = exc
    failed = f"the swap failed and {final} could not be put back; it holds the new tree, and the previous one is at"
    aside = _aside_of(final)
    try:
        _discard(aside)
        new.rename(aside)
    except OSError as exc:
        raise _TreeKeptError(f"{failed} {new}; {_mark_kept(new)}") from exc
    raise RefreshFailedError(f"{failed} {aside}") from cause


def _mark_kept(tree: Path) -> str:
    """Mark ``tree`` for :func:`_refuse_over_kept_tree`; return what the user must know about it."""
    try:
        tree.with_name(_KEEP_PREFIX + tree.name).touch()
    except OSError as exc:
        return f"move it away now, because it could not be marked ({exc}) and the next refresh deletes it"
    return "no refresh runs until it is moved away or removed"


@contextmanager
def _sigint_held() -> Generator[list[int]]:
    """Record Ctrl-C instead of raising it; yield the list of the ones that came.

    A handler, not a signal mask: a mask covers one thread, and the kernel would
    hand Ctrl-C to another. When the block ends normally, a recorded Ctrl-C is
    raised again. Outside the main thread no handler can be set, and an ignored
    Ctrl-C stays ignored.
    """
    held: list[int] = []
    if threading.current_thread() is not threading.main_thread() or signal.getsignal(signal.SIGINT) is signal.SIG_IGN:
        yield held
        return
    previous = signal.signal(signal.SIGINT, lambda number, _frame: held.append(number))
    try:
        yield held
    except BaseException:
        signal.signal(signal.SIGINT, previous)
        raise
    signal.signal(signal.SIGINT, previous)
    if held:
        signal.raise_signal(signal.SIGINT)


def _swap_all(pairs: list[tuple[Path, Path]]) -> None:
    """Swap every ``(new, final)`` pair into place, or restore every old directory and re-raise.

    A Ctrl-C that comes once every pair is swapped is raised after the old trees are removed.
    """
    done: list[tuple[Path, Path, Path | None]] = []
    # An interrupt between a swap and its record, or during the rollback, would
    # leave a pair swapped, and the caller then wipes the tree holding the old files.
    with _sigint_held() as interrupted:
        try:
            for new, final in pairs:
                done.append((new, final, _swap_in(new, final)))
            if interrupted:
                raise KeyboardInterrupt
        except BaseException as exc:
            stuck: list[OSError | RefreshFailedError] = []
            for new, final, old in reversed(done):
                try:
                    _put_back(new, final, old)
                except (OSError, RefreshFailedError) as failure:
                    stuck.append(failure)
            if stuck:
                kept = any(isinstance(failure, _TreeKeptError) for failure in stuck)
                error = _TreeKeptError if kept else RefreshFailedError
                raise error(f"{str(exc) or type(exc).__name__}; {'; '.join(map(str, stuck))}") from exc
            raise
        for new, final, old in done:
            if old is None:
                continue
            if old == new:
                _wipe(old)
            # Also what an earlier exchange that could not be undone left here. The new
            # trees are in place, so a tree that will not go is no failure of the refresh.
            with suppress(OSError):
                _discard(_aside_of(final))


def _marked_channels(root: Path, prefix: str) -> list[tuple[Path, Path]]:
    """``(path, channel path)`` of every ``<prefix><channel>`` entry in a release directory below ``root``."""
    pattern = feed.channel_root(Path(), release="*", channel=f"{prefix}*")
    return [
        (path, path.with_name(path.name.removeprefix(prefix)))
        for path in sorted(root.glob(str(pattern)))
        if path.name.removeprefix(prefix) not in _NOT_A_CHANNEL
    ]


def _set_aside_trees(root: Path) -> list[tuple[Path, Path]]:
    """``(aside, final)`` of every set-aside channel tree below ``root`` whose own place is empty.

    Only :func:`_swap_in`'s own name counts: a channel or a hand-made copy that
    merely looks old is left alone.
    """
    pairs = _marked_channels(root, _ASIDE_PREFIX)
    return [(aside, final) for aside, final in pairs if aside.is_dir() and not final.exists(follow_symlinks=False)]


def _refuse_over_kept_tree(roots: tuple[Path, ...]) -> None:
    """Refuse while an unfinished tree of ``roots`` holds a delta that :func:`_put_back` had to leave there."""
    for root in roots:
        for marker, kept in _marked_channels(_sibling(root, ".new"), _KEEP_PREFIX):
            if kept.exists(follow_symlinks=False):
                raise RefreshFailedError(
                    f"{kept} is the previous tree of {root}, which a failed swap could not put back, and a refresh "
                    f"would delete it; move it away or remove it, then retry (marked by {marker})"
                )


def _restore_interrupted_swap(req: RefreshRequest) -> None:
    """Put back every tree that a refresh killed inside :func:`_swap_in` left set aside.

    The interrupted refresh may have published under another release and channel,
    and this one's pair is unknown before its build, so every pair is searched.
    The search is repeated under the swap's own locks, because another writer may
    have filled the place while this one waited.
    """
    roots = (req.delta_root, req.work_root)
    _refuse_over_kept_tree(roots)
    try:
        if not any(_set_aside_trees(root) for root in roots):
            return
        with feed_lock.feed_lock(req.delta_root), feed_lock.feed_lock(req.work_root):
            for root in roots:
                for aside, final in _set_aside_trees(root):
                    aside.rename(final)
    except (feed_lock.FeedLockTimeout, ValueError, OSError) as exc:
        raise RefreshFailedError(f"could not put back the delta an interrupted refresh set aside: {exc}") from exc


def publish_delta(  # noqa: PLR0913
    req: RefreshRequest,
    *,
    deploy: Path,
    scripts: Path,
    own_names: frozenset[str],
    rpms: dict[str, list[str]],
    entries: list[feed_delta.RecipeEntry],
    recipes: tuple[str, ...],
    run_id: str,
    source: Mapping[str, object] | None = None,
) -> tuple[dict[str, object], Path]:
    """Publish the entries as the delta and swap it in; return the sync dict and the channel directory.

    Shared by the local refresh and a refresh from another host, so both publish
    through the same filtered view, ``feed.sync``, self-contained repositories,
    ``delta.json`` and swap. Every failure leaves the previous delta in place, or
    names where it is. A Ctrl-C once both trees are in place waits for the cleanup,
    says that the delta is published, and is then raised.
    ``source`` is the remote-refresh record for ``delta.json``; a local refresh
    passes none.
    """
    _restore_interrupted_swap(req)
    channel_dir = feed.channel_root(req.delta_root, release=req.release, channel=req.channel)
    stage_dir = feed.channel_root(req.work_root, release=req.release, channel=req.channel)
    new_delta, new_stage = _sibling(req.delta_root, ".new"), _sibling(req.work_root, ".new")
    kept = {f for n in own_names for f in rpms.get(n, [])}
    for fresh in (new_delta, new_stage):
        _wipe(fresh)
        # `_wipe` ignores errors, and whatever it left would be rendered into the new delta.
        if fresh.exists(follow_symlinks=False):
            raise RefreshFailedError(
                f"could not remove {fresh}, which an earlier refresh left unfinished; remove it, then retry; "
                "the previous delta is untouched"
            )
    try:
        view = Path(tempfile.mkdtemp(prefix="feed-view-", dir=deploy.parent))
    except OSError as exc:
        raise RefreshFailedError(
            f"could not create a scratch directory: {exc}; the previous delta is untouched"
        ) from exc
    scratches = (view, new_delta, new_stage)
    try:
        try:
            view_dir = feed_filter.build_filtered_view(deploy, view, own_names, recipes=recipes)
        except FileNotFoundError as exc:
            raise RefreshFailedError(f"{exc}; the previous delta is untouched") from exc
        for linked in view_dir.glob("*/*.rpm"):
            if linked.name not in kept:
                linked.unlink()
        sync = feed.sync(
            req.cfg,
            publish=feed.FeedPublish(
                deploy_dir=view_dir,
                scripts=scripts,
                release=req.release,
                channel=req.channel,
                head_only=not req.snapshot,
                # A delta lists only its own packages, and
                # `make_repos_self_contained` reads the stage after the sync.
                accumulate=False,
            ),
            feed_root=new_delta,
            stage_root=new_stage,
        )
        new_channel = feed.channel_root(new_delta, release=req.release, channel=req.channel)
        new_channel.mkdir(parents=True, exist_ok=True)
        sync = {
            **sync,
            "repos": make_repos_self_contained(
                new_channel,
                feed.channel_root(new_stage, release=req.release, channel=req.channel),
                sync,
            ),
        }
        feed_delta.write_recipe_map(new_channel, entries)
        feed_delta.write_delta(
            new_channel,
            base_release=req.base_release,
            base_channel=req.base_channel,
            built_recipes=list(recipes),
            bakar_run_id=run_id,
            delta_path=str(channel_dir),
            snapshot_id=req.base_snapshot_id,
            source=source,
        )
        new_stage_channel = feed.channel_root(new_stage, release=req.release, channel=req.channel)
        new_stage_channel.mkdir(parents=True, exist_ok=True)
        # A `bakar feed mirror` aimed at these roots writes no marker until its last
        # phase, so the marker check alone can miss one that is still downloading.
        # Take the lock the mirror holds for its whole run, then look again; the
        # check stays as defence in depth for a mirror that finished meanwhile.
        try:
            with feed_lock.feed_lock(req.delta_root), feed_lock.feed_lock(req.work_root):
                check_no_mirror_markers(channel_dir)
                check_no_mirror_markers(stage_dir)
                with _sigint_held() as interrupted:
                    _swap_all([(new_channel, channel_dir), (new_stage_channel, stage_dir)])
                    for scratch in scratches:
                        _wipe(scratch)
                    if interrupted:
                        print(
                            f"interrupted, but the delta was already published at {channel_dir}; "
                            "nothing that follows the publish was run",
                            file=sys.stderr,
                            flush=True,
                        )
        except (feed_lock.FeedLockTimeout, ValueError) as exc:
            raise RefreshFailedError(f"{exc}; the previous delta is untouched") from exc
        except _TreeKeptError:
            scratches = (view,)
            raise
    finally:
        for scratch in scratches:
            _wipe(scratch)
    return sync, channel_dir
