"""Age-based pruning for ``bakar clean-cache``: the sstate scan and delete, and ccache eviction."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from bakar.fsremove import parallel_apply
from bakar.mounts import _mount_entry_in
from bakar.sstate_seed import SEED_ROOT_NAME


def _atime_tracked(path: Path) -> bool:
    """Return True only if the filesystem containing *path* records reliable atimes.

    Resolves the covering mount via :func:`bakar.mounts._mount_entry_in`, the
    shared longest-prefix walk every mount-table consumer uses (see
    ``docstring`` there for the tie-break on an automount host, where an
    ``autofs`` trap and the share it resolves to can share one mountpoint -
    the shared walk keeps the last-listed, currently-live entry, never the
    trap). Returns False when the covering mount uses ``noatime`` (atime
    never updated) or ``relatime`` (atime updated at most once per 24h and
    trivially clobbered by any full-tree read - a backup, du, or file indexer
    resets every file's atime at once). Returns True otherwise (e.g.
    ``strictatime``). Only strict atime is a dependable last-read signal for
    age-based eviction. Also returns False when ``/proc/mounts`` is unreadable
    or no entry covers *path*.
    """
    try:
        mounts_text = Path("/proc/mounts").read_text(encoding="utf-8")
    except OSError:
        return False
    entry = _mount_entry_in(mounts_text, path)
    if entry is None:
        return False
    _source, _mountpoint, _fstype, opts_str = entry
    opts = opts_str.split(",")
    return "noatime" not in opts and "relatime" not in opts


# bakar's daemon state directory at the top of SSTATE_DIR (hash and PR databases,
# pid and port files). Only the native ledger and revision records below it age out
# with the sstate objects they explain.
_DAEMON_STATE_DIR = ".bakar"
_AGING_STATE_SUBDIRS = ("native-sigdata", "native-provenance")


def _is_daemon_state_dir(path: Path, effective_dir: Path) -> bool:
    """True when *path* is the daemon state directory, also as a symlinked ``.bakar``'s target."""
    state_dir = effective_dir / _DAEMON_STATE_DIR
    # By name first: a failing stat must not leave the databases unprotected.
    if path == state_dir:
        return True
    try:
        return path.samefile(state_dir)
    except OSError:
        return False


def _is_seed_dir(path: Path, effective_dir: Path) -> bool:
    """True when *path* is the native sstate seed root, also as a symlinked seed root's target."""
    seed_dir = effective_dir / SEED_ROOT_NAME
    if path == seed_dir:
        return True
    try:
        return path.samefile(seed_dir)
    except OSError:
        return False


def _scan_stale_files(effective_dir: Path, stat_attr: str, cutoff_ts: float) -> tuple[list[Path], int]:
    """Return (stale_files, total_stale_bytes) for entries older than cutoff_ts.

    Uses stat_attr ('st_atime' or 'st_mtime') for the age comparison.
    """
    stale: list[Path] = []
    total = 0
    for root, dirs, files in effective_dir.walk():
        if _is_daemon_state_dir(root, effective_dir):
            dirs[:] = [d for d in dirs if d in _AGING_STATE_SUBDIRS]
            continue
        # A seed keeps the dates of the tree it was copied from and no build touches it,
        # so age says nothing; its marker vouches for every object, so all of it stays.
        if _is_seed_dir(root, effective_dir):
            dirs.clear()
            continue
        for name in files:
            f = root / name
            if not f.is_file(follow_symlinks=False):
                continue
            try:
                st = f.stat()
                ts = getattr(st, stat_attr)
            except OSError:
                continue
            if ts < cutoff_ts:
                stale.append(f)
                total += st.st_size
    return stale, total


def _ccache_size_kib(ccache_dir: Path) -> int | None:
    """Current cache size in KiB via ``ccache --print-stats``, or None on failure."""
    try:
        out = subprocess.run(
            ["ccache", "--print-stats"],
            capture_output=True,
            text=True,
            timeout=10,
            env={**os.environ, "CCACHE_DIR": str(ccache_dir)},
            check=False,
        )
    except FileNotFoundError, subprocess.TimeoutExpired:
        return None
    if out.returncode != 0:
        return None
    for line in out.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "cache_size_kibibyte":
            try:
                return int(parts[1])
            except ValueError:
                return None
    return None


# Seconds one ``ccache --evict-older-than`` pass may take.
_CCACHE_EVICT_TIMEOUT = 120


def _ccache_evict(ccache_dir: Path, days: int) -> str | None:
    """Run ``ccache --evict-older-than <days>d``; return None on success, else why it failed.

    ccache maintains its own index, manifests, and stats, so age-based pruning
    must go through ccache itself - deleting files by hand corrupts that state.
    """
    try:
        out = subprocess.run(
            ["ccache", "--evict-older-than", f"{days}d"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_CCACHE_EVICT_TIMEOUT,
            env={**os.environ, "CCACHE_DIR": str(ccache_dir)},
            check=False,
        )
    except FileNotFoundError:
        return "ccache not found"
    except subprocess.TimeoutExpired:
        return f"timed out after {_CCACHE_EVICT_TIMEOUT} s"
    if out.returncode == 0:
        return None
    lines = out.stderr.strip().splitlines()
    return f"ccache exited {out.returncode}" + (f": {lines[-1]}" if lines else "")


def _delete_stale(stale: list[Path], effective_dir: Path) -> tuple[int, int, int]:
    """Delete *stale* files and prune emptied directories. Returns (removed, freed, empty_dirs)."""
    removed, freed = _stage_and_delete(stale, effective_dir)

    # Only consider parents of files that were actually removed; files skipped by
    # _stage_and_delete (OSError) keep their parent dirs occupied.
    candidate_dirs: set[Path] = {f.parent for f in stale if not f.exists()}

    # Remove directories that became empty after deletion, deepest first.
    # Use a work-list so successfully removed parents are also visited.
    empty_dirs = 0
    pending = sorted(candidate_dirs, key=lambda p: len(p.parts), reverse=True)
    while pending:
        d = pending.pop(0)
        if d == effective_dir or d == effective_dir.parent or _is_daemon_state_dir(d, effective_dir):
            continue
        try:
            d.rmdir()
            empty_dirs += 1
            pending.append(d.parent)
            pending.sort(key=lambda p: len(p.parts), reverse=True)
        except OSError:
            pass
    return removed, freed, empty_dirs


def _staging_dir(effective_dir: Path) -> Path:
    """This process's staging directory, a direct child of the sstate root."""
    return effective_dir / f".bakar-gc-{os.getpid()}"


def _stage_and_delete(stale_files: list[Path], effective_dir: Path) -> tuple[int, int]:
    """Move *stale_files* into a staging dir inside *effective_dir*, then delete them in parallel.

    Creates ``effective_dir / ".bakar-gc-<pid>"`` as a direct child of the sstate root so
    ``os.rename`` stays on one device (atomic).  Each file is renamed under a monotonic integer
    name to avoid basename collisions, which makes the cache namespace consistent before any
    bytes are freed.  Both the rename pass and the unlink pass run across a thread pool
    (:data:`bakar.fsremove.GC_WORKERS`) with a progress bar; ``os.rename``/``os.unlink`` release the GIL, so
    the pool parallelizes real disk work.  Files that fail to move/delete (``OSError``) are
    skipped, not fatal.

    Returns ``(removed, freed)`` where *removed* is the count of staged files no longer on disk
    and *freed* is the sum of pre-move ``st_size`` values for those files. Raises ``OSError``
    when the staging directory cannot be created.
    """
    staging = _staging_dir(effective_dir)
    staging.mkdir(parents=False, exist_ok=True)

    def _stage(arg: tuple[int, Path]) -> tuple[Path, int] | None:
        i, f = arg
        dest = staging / str(i)
        try:
            sz = f.stat().st_size
            os.rename(f, dest)
        except OSError:
            return None
        else:
            return dest, sz

    moved = [r for r in parallel_apply(list(enumerate(stale_files)), _stage, "Staging stale files") if r is not None]

    def _unlink(dest: Path) -> None:
        try:
            os.unlink(dest)
        except OSError:
            pass

    parallel_apply([dest for dest, _ in moved], _unlink, "Freeing disk space")

    try:
        staging.rmdir()
    except OSError:
        shutil.rmtree(staging, ignore_errors=True)
    gone = [sz for dest, sz in moved if not os.path.lexists(dest)]
    return len(gone), sum(gone)


def _still_stale(f: Path, stat_attr: str, cutoff_ts: float) -> bool:
    """True when *f* is still on disk and still older than *cutoff_ts*.

    A file another process removed or wrote anew is not a leftover.
    """
    try:
        return getattr(f.lstat(), stat_attr) < cutoff_ts
    except FileNotFoundError, NotADirectoryError:
        return False
    except OSError:
        return True
