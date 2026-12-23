"""bakar clean-cache - prune stale sstate-cache and ccache entries by age.

With ``--full`` the command instead runs a total cold-reset of the sccache-dist
cluster and Yocto caches (ported from the former ``scripts/clean-all-cache.sh``):
it empties the shared sstate in place (NFS-safe), wipes each node's build dir, the
sccache client disk cache, and the local ccache dir, stops the client daemon, then
wipes and reinitialises the sccache-dist server on every cluster node. It refuses
to run while a bitbake build is live (the reset would abort it) unless ``--force``
is passed, and verifies distribution is back before returning.
"""

from __future__ import annotations

import errno
import os
import shutil
import stat
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

import bakar.commands._app as _state
from bakar.commands._app import app, console
from bakar.commands._helpers import _find_workspace_from_cwd
from bakar.commands._tree_removal import _print_leftover, _remove_tree_report, _sweep_dead_trash
from bakar.commands._workspace import _is_workspace_root
from bakar.config import shared_ccache_dir
from bakar.diagnostics import markup_safe
from bakar.fmt import neutralize
from bakar.fsremove import _with_residue, parallel_apply
from bakar.mounts import _mount_entry_in
from bakar.sccache_cluster import _parse_dist_status_servers as _parse_dist_status_servers  # re-exported for tests
from bakar.sccache_cluster import (
    _remote_reset_cmd,
    _reset_dist_server_cmd,
    _resolve_secondaries,
    _sccache_client_cache_dirs,
)
from bakar.ssh_host import require_ssh_host

if TYPE_CHECKING:
    from collections.abc import Callable


def _resolve_sstate_dir(override: Path | None) -> Path | None:
    """Return the effective SSTATE_DIR: CLI override > env var > user config."""
    if override is not None:
        return override
    env_val = os.environ.get("SSTATE_DIR")
    if env_val:
        return Path(env_val)
    cfg = _state._USER_CONFIG
    if cfg is not None and cfg.sstate_dir:
        return Path(cfg.sstate_dir)
    return None


def _resolve_ccache_dir(override: Path | None) -> Path | None:
    """Return the effective ccache dir: CLI override > config shared/explicit > workspace.

    Mirrors :attr:`bakar.config.BuildConfig.effective_ccache_dir`: an explicit
    ``build.ccache_dir`` or ``build.ccache_shared`` selects a shared location;
    otherwise the per-workspace ``<workspace>/ccache`` is used, found by walking
    up from CWD. Returns None when none of these resolve (not in a workspace and
    no shared cache configured), signalling the caller to skip ccache.
    """
    if override is not None:
        return override
    cfg = _state._USER_CONFIG
    shared = shared_ccache_dir(cfg.ccache_dir, ccache_shared=cfg.ccache_shared) if cfg is not None else None
    if shared is not None:
        return shared
    ws = _find_workspace_from_cwd()
    return ws / "ccache" if ws is not None else None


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


def _fmt_size(n_bytes: int) -> str:
    from bakar.fmt import fmt_bytes_iec

    return fmt_bytes_iec(n_bytes)


# bakar's daemon state directory at the top of SSTATE_DIR (hash and PR databases,
# pid and port files). Only the native ledger and revision records below it age out
# with the sstate objects they explain.
_DAEMON_STATE_DIR = ".bakar"
_AGING_STATE_SUBDIRS = ("native-sigdata", "native-provenance")


def _is_daemon_state_dir(path: Path, effective_dir: Path) -> bool:
    """True when *path* is the daemon state directory, also as a symlinked ``.bakar``'s target."""
    try:
        return path.samefile(effective_dir / _DAEMON_STATE_DIR)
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


def _prune_sstate(stale: list[Path], sstate_dir: Path, stat_attr: str, cutoff_ts: float) -> int:
    """Delete *stale*, print the result, and return how many files could not be deleted."""
    why = ""
    try:
        removed, freed, empty_dirs = _delete_stale(stale, sstate_dir)
    except OSError as exc:
        removed = freed = empty_dirs = 0
        why = f" ({exc})"
    console.print(f"[green]sstate: deleted[/] {removed:,} files ([bold]{_fmt_size(freed)}[/] freed)")
    if empty_dirs:
        console.print(f"sstate: removed {empty_dirs} empty directories")

    staging = _staging_dir(sstate_dir)
    try:
        staged = len(list(staging.iterdir()))
    except FileNotFoundError, NotADirectoryError:
        staged = 0
    except OSError as exc:
        staged = 1
        why = f" ({exc})"
    in_place = sum(_still_stale(f, stat_attr, cutoff_ts) for f in stale if f.parent != staging)
    for count, where in ((staged, staging), (in_place, sstate_dir)):
        if count:
            console.print(
                f"[red]sstate: could not delete[/] {count:,} file(s), left in {neutralize(where)}{neutralize(why)}",
                highlight=False,
                soft_wrap=True,
            )
    return staged + in_place


# ---------------------------------------------------------------------------
# Full cold-reset (ports scripts/clean-all-cache.sh)
# ---------------------------------------------------------------------------

# Post-reset distribution verification: servers re-register with the scheduler a
# few seconds after ``systemctl restart``, so poll rather than probe once.
_DIST_VERIFY_RETRIES = 15
_DIST_VERIFY_INTERVAL = 2.0  # seconds between dist-status polls

# argv basenames that identify a live bitbake build process.
_BITBAKE_PROC_TOKENS = (b"bitbake", b"bitbake-worker", b"bitbake-server")


def _log(msg: str) -> None:
    """Print one cold-reset progress line, mirroring the script's ``log`` output."""
    console.print(f"cold-reset: {markup_safe(msg)}", highlight=False)


def _bitbake_build_running() -> tuple[bool, str | None]:
    """Return ``(running, evidence)`` if a bitbake build is live on this host.

    The ``--full`` cold-reset kills the sccache client daemon and restarts the
    sccache-dist server machine-wide; doing that mid-build SIGKILLs an in-flight
    compile and aborts the whole build. The build dir passed to ``--full`` does
    not bound the blast radius (the daemon/server ops are host-global and a build
    may run from any workspace), so the guard is a host-wide procfs scan for a
    live bitbake cooker/worker rather than a per-run-dir check. ``evidence`` is
    the matching cmdline, for the refusal message.
    """
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return (False, None)
    for proc in entries:
        if not proc.name.isdigit():
            continue
        try:
            cmdline = (proc / "cmdline").read_bytes()
        except OSError:
            continue
        for field in cmdline.split(b"\x00"):
            if field.rsplit(b"/", 1)[-1] in _BITBAKE_PROC_TOKENS:
                return (True, cmdline.replace(b"\x00", b" ").decode("utf-8", "replace").strip())
    return (False, None)


def _verify_distribution() -> None:
    """Confirm sccache-dist has a ready server after the reset, or warn.

    A cold reset restarts the server; verifying the scheduler sees it again
    before returning stops the command from reporting success while the cluster
    is still down. Non-fatal: re-registration can lag the poll window, so a
    failure is surfaced as a warning rather than a non-zero exit.
    """
    if shutil.which("sccache") is None:
        _log("sccache not on PATH; skipping distribution verification")
        return
    from bakar.probes import probe_cluster

    _log("verifying sccache-dist distribution is back ...")
    for attempt in range(_DIST_VERIFY_RETRIES):
        report = probe_cluster()
        cap = report.capacity
        if report.reachable and cap is not None and cap.num_servers >= 1:
            _log(f"distribution OK: {cap.num_servers} server(s), {cap.num_cpus} cpus")
            return
        if attempt < _DIST_VERIFY_RETRIES - 1:
            time.sleep(_DIST_VERIFY_INTERVAL)
    console.print(
        "[yellow]warning:[/] sccache-dist reported no ready server after the reset; "
        "distribution may be degraded - check `sccache --dist-status`."
    )


def _resolve_build_dirs(override: Path | None) -> list[Path]:
    """Resolve the per-node build dir(s) to wipe.

    Precedence: ``--build-dir`` override, then the ``BUILD_DIR`` env var, then
    every ``build-*`` directory under the workspace found by walking up from CWD.
    Returns [] when none resolve, signalling the caller to skip the build-dir step.
    """
    if override is not None:
        return [override]
    env_val = os.environ.get("BUILD_DIR")
    if env_val:
        return [Path(env_val)]
    ws = _find_workspace_from_cwd()
    if ws is None:
        return []
    return sorted(p for p in ws.glob("build-*") if p.is_dir())


def _remove_child(child: Path) -> tuple[Path, BaseException] | None:
    """Remove one direct child of an emptied root; return ``(path, error)`` on residue.

    A directory goes through ``shutil.rmtree``, which walks by descriptor and
    refuses a symlink, so a symlink a peer swaps into a peer-writable sstate tree
    after listing cannot redirect the delete outside it. The path-based
    :func:`bakar.fsremove.parallel_rmtree` re-resolves names and would follow it.
    An entry already gone (another node emptied it first) is not residue.
    """
    try:
        st = child.lstat()
        if not stat.S_ISDIR(st.st_mode):
            child.unlink()
            return None
    except FileNotFoundError:
        return None
    except OSError as exc:
        return (child, exc)

    errors: list[tuple[Path, OSError]] = []

    def _onexc(func: object, p: str, exc: BaseException) -> None:
        if isinstance(exc, FileNotFoundError):
            return
        if isinstance(exc, OSError):
            errors.append((Path(p), exc.with_traceback(None)))

    shutil.rmtree(child, onexc=_onexc)
    if not errors:
        return None
    # A directory refused as non-empty only repeats the residue below it.
    causes = [e for e in errors if e[1].errno not in (errno.ENOTEMPTY, errno.EEXIST)] or errors
    first_path, first_err = causes[0]
    return (first_path, _with_residue(first_err, len(causes), errors))


def _empty_dir_in_place(path: Path) -> list[tuple[Path, BaseException]]:
    """Delete every child of *path* but keep *path* itself (NFS-safe).

    Removing and recreating an NFS-exported directory swaps its inode and breaks
    every client mount (the secondary sees ESTALE). Emptying its contents in place
    cools the shared cache for all nodes while preserving the export root. Creates
    *path* first when absent - bakar doctor needs it to exist.

    Returns ``(path, error)`` for each child that could not be fully removed, or
    the root itself when it cannot be created or listed; an empty list means
    *path* is now empty. Children are removed across the shared pool, each by
    :func:`_remove_child`.
    """
    try:
        path.mkdir(parents=True, exist_ok=True)
        children = list(path.iterdir())
    except OSError as exc:
        return [(path, exc)]
    results = parallel_apply(children, _remove_child, f"Emptying {neutralize(path.name)}/", show_eta=False)
    return [r for r in results if r is not None]


def _link_desc(c: Path) -> str:
    """``<path>``, or ``<link> -> <resolved target>`` when *c* is a symlink."""
    if c.is_symlink():
        return f"{c} -> {c.resolve()}"
    return str(c)


def _is_reset_workspace_root(path: Path) -> bool:
    """``_is_workspace_root``, plus a directory holding ``qcom/``.

    The qcom layout is recognised only by this deletion guard:
    ``_find_workspace_from_cwd`` selects a workspace, and a wider match there
    would change what every other command resolves to.
    """
    return _is_workspace_root(path) or (path / "qcom").is_dir()


def _reset_workspace_from_cwd() -> Path | None:
    """The nearest workspace root at or above the cwd, a ``qcom/`` one included."""
    cur = Path.cwd().resolve()
    return next((c for c in (cur, *cur.parents) if _is_reset_workspace_root(c)), None)


def _refused_wipe_target(target: Path, protected: list[Path]) -> str | None:
    """Why emptying *target* is refused, or None when it is a legitimate cache root.

    Refused: ``/``, the home directory or an ancestor of it, a workspace root,
    and any directory that equals or contains a protected path (the current
    workspace, a build dir). A target nested inside the workspace is not an
    ancestor and stays allowed. All paths must already be resolved.
    """
    if target == Path("/"):
        return "the filesystem root"
    try:
        home = Path.home().resolve()
    except RuntimeError, OSError:
        home = None
    if home is not None and target == home:
        return "the home directory"
    if home is not None and target in home.parents:
        return "an ancestor of the home directory"
    if _is_reset_workspace_root(target):
        return "a workspace root"
    for p in protected:
        if target == p:
            return "a build directory or the working directory"
        if target in p.parents:
            return f"an ancestor of the workspace {p}" if _is_reset_workspace_root(p) else f"an ancestor of {p}"
    return None


def _lacks_bitbake_conf(path: Path) -> bool:
    """True for an existing, non-empty directory that is not recognisably a build directory.

    A ``build-*`` name may hold its configuration directly or under ``build/``.
    Any other directory must hold it directly and no source tree: a poky
    checkout or a BSP root also has ``build/conf/bblayers.conf``.
    A directory that cannot be listed counts as non-empty, so it is refused.
    """
    if not path.is_dir():
        return False
    direct = (path / "conf" / "bblayers.conf").is_file()
    if path.resolve().name.startswith("build-"):
        if direct or (path / "build" / "conf" / "bblayers.conf").is_file():
            return False
    elif direct and not any((path / marker).exists() for marker in (".git", ".repo", "sources")):
        return False
    try:
        return any(path.iterdir())
    except OSError:
        return True


def _sstate_setting() -> str:
    """Name of the setting ``_resolve_sstate_dir`` reads when no flag is given."""
    return "SSTATE_DIR" if os.environ.get("SSTATE_DIR") else "sstate_dir"


def _build_dir_setting(override: Path | None) -> str:
    """Name of the source ``_resolve_build_dirs`` takes its directories from."""
    if override is not None:
        return "--build-dir"
    return "BUILD_DIR" if os.environ.get("BUILD_DIR") else "build directory"


def _full_reset_refusal(
    *, sstate: tuple[str, Path], build: tuple[str, list[Path]], ccache: tuple[str, Path | None]
) -> str | None:
    """``<setting> <path> is <reason>`` for the first unsafe directory, or None.

    Each argument pairs the setting's name with what it resolved to. A ccache
    root that is a symlink is left to :func:`_wipe_local_dir`, which refuses it
    at its own step after the others ran.
    """
    build_setting, build_dirs = build
    ws = _reset_workspace_from_cwd()
    workspace = [ws] if ws is not None else []
    cache_protected = [*workspace, *(b.resolve() for b in build_dirs)]

    checks = [(*sstate, cache_protected)]
    ccache_setting, ccache_dir = ccache
    if ccache_dir is not None and not ccache_dir.is_symlink():
        checks.append((ccache_setting, ccache_dir, cache_protected))
    checks.extend((build_setting, b, workspace) for b in build_dirs)
    for setting, path, protected in checks:
        reason = _refused_wipe_target(path.resolve(), protected)
        if reason is not None:
            return f"{setting} {_link_desc(path)} is {reason}"

    if build_setting == "BUILD_DIR":
        for b in build_dirs:
            if _lacks_bitbake_conf(b):
                return (
                    f"{build_setting} {_link_desc(b)} is not empty and is not a BitBake build directory "
                    "(name it with --build-dir to remove it anyway)"
                )
    return None


def _wipe_local_dir(c: Path, extra_protected: list[Path] | None = None) -> int:
    """Wipe a local cache dir; return the leftover count.

    A symlinked root is resolved and its target emptied in place, keeping the
    link: removing only the link would report the cache removed while every
    cached object in the target stays warm. A target that
    :func:`_refused_wipe_target` rejects is refused and counted as a leftover,
    so a cache link cannot be pointed at the workspace.
    """
    if not c.is_symlink():
        return 0 if _remove_tree_report(c, f"Removing {neutralize(c.name)}/") else 1
    target = c.resolve()
    if not target.is_dir():
        _log(f"{neutralize(c)} is a symlink that does not reach a directory; nothing to wipe")
        return 0
    protected = [p.resolve() for p in (extra_protected or [])]
    ws = _find_workspace_from_cwd()
    if ws is not None:
        protected.append(ws.resolve())
        protected.extend(b.resolve() for b in ws.glob("build-*") if b.is_dir())
    reset_ws = _reset_workspace_from_cwd()
    if reset_ws is not None:
        protected.append(reset_ws)
    reason = _refused_wipe_target(target, protected)
    if reason is not None:
        shown_link, shown_target, shown_why = neutralize(c), neutralize(target), neutralize(reason)
        console.print(
            f"[red]refusing to empty[/] {shown_link} -> {shown_target}: the target is {shown_why}",
            highlight=False,
        )
        return 1
    leftover = _empty_dir_in_place(target)
    for path, err in leftover:
        _print_leftover(target, path, err)
    if not leftover:
        shown_target, shown_link = neutralize(target), neutralize(c)
        console.print(f"[green]emptied[/] {shown_target} (via symlink {shown_link})", highlight=False)
    return len(leftover)


def _run_full_reset(
    sstate_override: Path | None,
    build_dir_override: Path | None,
    ccache_override: Path | None,
    yes: bool,
    dry_run: bool,
    force: bool,
) -> None:
    """Total cold-reset of the sccache-dist cluster and Yocto caches.

    Faithful port of scripts/clean-all-cache.sh, extended to also wipe the local
    ccache dir. Resolves the shared sstate dir, the per-node build dir(s), and the
    ccache dir, refuses an unsafe one with exit 2 (dry run included, see
    :func:`_full_reset_refusal`), then builds one ordered list of (description,
    thunk) actions covering every step. ``dry_run`` prints each action's
    description without calling any thunk; a real run calls each thunk in order.
    Sharing one list between the two modes keeps the printed plan and the actual
    execution from drifting apart. Resolving the secondary build servers requires
    a live ``sccache --dist-status`` call, so that resolution is itself deferred
    into its own thunk - a ``--dry-run`` must never trigger it.
    """
    # An empty value, usually an unset shell variable, parses as "." and would
    # make the current directory the one to delete, here and on every secondary.
    for flag, override in (
        ("--sstate-dir", sstate_override),
        ("--build-dir", build_dir_override),
        ("--ccache-dir", ccache_override),
    ):
        if override == Path():
            console.print(
                f"[red]refusing --full:[/] {flag} is empty or '.'; name the directory; nothing was removed",
                highlight=False,
                soft_wrap=True,
            )
            raise typer.Exit(code=2)
    sstate = _resolve_sstate_dir(sstate_override)
    if sstate is None:
        console.print(
            "[red]SSTATE_DIR not set.[/] Export it as an env var or add "
            "'sstate_dir = \"/path\"' under \\[build] in ~/.config/bakar/config.toml"
        )
        raise typer.Exit(code=2)
    # A secondary node would resolve a relative path against its own login directory.
    build_dirs = [b.absolute() for b in _resolve_build_dirs(build_dir_override)]
    ccache = _resolve_ccache_dir(ccache_override)
    refusal = _full_reset_refusal(
        sstate=("--sstate-dir" if sstate_override is not None else _sstate_setting(), sstate),
        build=(_build_dir_setting(build_dir_override), build_dirs),
        ccache=("--ccache-dir" if ccache_override is not None else "ccache_dir", ccache),
    )
    if refusal is not None:
        console.print(f"[red]refusing --full:[/] {neutralize(refusal)}; nothing was removed", highlight=False)
        raise typer.Exit(code=2)
    reset_cmd = _reset_dist_server_cmd()
    cache_dirs = _sccache_client_cache_dirs()
    # The bitbake-prserv binary lives under the workspace root (sources/poky/bitbake,
    # sources/bitbake, or a sibling bitbake/ - see hashserv._find_binary), not inside a
    # build-* dir, so a workspace-root binary_root is required for the nxp/ti cluster
    # layout this reset targets; build_dirs[0]/cwd is a last-resort fallback only.
    binary_root = _find_workspace_from_cwd() or (build_dirs[0] if build_dirs else Path.cwd())
    user_cfg = _state._USER_CONFIG
    bind_host = (user_cfg.cluster_bind_host if user_cfg is not None else None) or "localhost"

    def _stop_daemons() -> int:
        # Lazy import to avoid any future import cycle if hashserv/prserv grow deps.
        from bakar import hashserv, prserv

        _log("stopping hashserv/prserv daemons (if running) ...")
        hashserv.stop(sstate)
        prserv.stop(sstate, binary_root=binary_root, bind_host=bind_host)
        return 0

    def _empty_sstate() -> int:
        _log("emptying shared sstate in place (can take a while on a large cache) ...")
        leftover = _empty_dir_in_place(sstate)
        for path, err in leftover:
            _print_leftover(sstate, path, err)
        if not leftover:
            _log("shared sstate emptied")
        return len(leftover)

    def _wipe_build_dir(b: Path) -> int:
        _sweep_dead_trash(b.parent)
        _log(f"wiping local build dir {b} ...")
        return 0 if _remove_tree_report(b, f"Removing {b.name}/") else 1

    def _wipe_cache_dir(c: Path) -> int:
        _log(f"wiping sccache client disk cache {neutralize(c)} ...")
        return _wipe_local_dir(c, [*build_dirs, binary_root])

    def _wipe_ccache_dir(c: Path) -> int:
        # --full is a cold reset: age-based ccache eviction is not enough, the
        # local ccache dir is wiped whole so the next build starts empty.
        _log(f"wiping local ccache dir {neutralize(c)} ...")
        return _wipe_local_dir(c, [*build_dirs, binary_root])

    def _stop_client_daemon() -> int:
        _log("stopping the sccache client daemon (if running) ...")
        try:
            subprocess.run(["pkill", "-f", "^/usr/bin/sccache$"], check=False)
        except FileNotFoundError:
            pass
        return 0

    def _reset_pc1() -> int:
        _log("resetting sccache-dist server on PC1 (local) ...")
        rc = subprocess.run(["bash", "-c", reset_cmd], check=False).returncode
        if rc != 0:
            console.print(f"[red]PC1 sccache-dist server reset failed[/] (exit {rc})", highlight=False)
            return 1
        _log("PC1 sccache-dist server reset + restarted")
        return 0

    def _reset_secondaries() -> int:
        secondaries = _resolve_secondaries()
        if not secondaries:
            _log("no secondary build servers detected; reset PC1 only.")
            return 0
        failed = 0
        for node in secondaries:
            try:
                require_ssh_host(node, what="secondary node")
            except ValueError as exc:
                _log(neutralize(str(exc)))
                failed += 1
                continue
            _log(f"resetting {neutralize(node)}: local build dir + sccache-dist server ...")
            rc = subprocess.run(
                ["ssh", "-t", "-o", "ConnectTimeout=15", "--", node, _remote_reset_cmd(build_dirs, reset_cmd)],
                check=False,
            ).returncode
            if rc != 0:
                console.print(f"[red]reset of {neutralize(node)} failed[/] (ssh exit {rc})", highlight=False)
                failed += 1
                continue
            _log(f"{neutralize(node)} reset complete")
        return failed

    actions: list[tuple[str, Callable[[], int]]] = [
        ("stop hashserv/prserv daemons (if running)", _stop_daemons),
        (f"empty in place (keep root): {sstate}", _empty_sstate),
    ]
    actions.extend((f"rm -rf (local): {b}", lambda b=b: _wipe_build_dir(b)) for b in build_dirs)
    actions.extend((f"rm -rf (local): {_link_desc(c)}", lambda c=c: _wipe_cache_dir(c)) for c in cache_dirs)
    if ccache is not None:
        actions.append((f"rm -rf (local ccache): {_link_desc(ccache)}", lambda c=ccache: _wipe_ccache_dir(c)))
    actions.append(("pkill -f '^/usr/bin/sccache$'", _stop_client_daemon))
    actions.append((f"PC1 (local): {reset_cmd}", _reset_pc1))
    removed_there = " ".join(str(b) for b in build_dirs)
    actions.append(
        (
            f"on each secondary build server: rm -rf {removed_there}, then reset sccache-dist "
            "(servers resolved via sccache --dist-status at run time)",
            _reset_secondaries,
        )
    )

    _log("cold-reset starting")
    _log(f"shared SSTATE_DIR  = {sstate}")
    if build_dirs:
        _log("per-node build dir(s) = " + ", ".join(str(b) for b in build_dirs))
    else:
        _log("per-node build dir(s) = <none resolved; build-dir wipe skipped>")
    if ccache is not None:
        _log(f"local ccache dir   = {ccache}")
    else:
        _log("local ccache dir   = <none resolved; ccache wipe skipped>")

    def _print_plan() -> None:
        for desc, _thunk in actions:
            console.print(f"  {neutralize(desc)}", highlight=False)

    if dry_run:
        console.print()
        console.print("[bold]Dry run - no changes made.[/] Plan:", highlight=False)
        _print_plan()
        return

    if not force:
        running, evidence = _bitbake_build_running()
        if running:
            console.print(
                "[red]Refusing --full: a bitbake build is running.[/] The cold-reset "
                "restarts the sccache-dist server and would abort it.\n"
                f"[dim]{evidence}[/]\n"
                "Stop the build (`bakar stop`) and retry, or pass --force to override."
            )
            raise typer.Exit(code=1)

    if not yes:
        console.print()
        console.print("[bold]Plan:[/]", highlight=False)
        _print_plan()
        confirmed = typer.confirm("Proceed with the cold reset?")
        if not confirmed:
            console.print("Aborted.")
            raise typer.Exit

    leftovers = 0
    for desc, thunk in actions:
        # One failing step must not skip the rest of the reset.
        try:
            leftovers += thunk()
        except OSError as exc:
            shown_step, shown_exc = neutralize(desc), neutralize(exc)
            console.print(f"[red]cold-reset step failed[/] ({shown_step}): {shown_exc}", highlight=False)
            leftovers += 1

    _verify_distribution()
    if leftovers:
        console.print(f"[red]cold-reset finished with {leftovers} leftover(s); see above[/]", highlight=False)
        raise typer.Exit(code=1)
    _log("cold-reset complete")


@dataclass(frozen=True, kw_only=True)
class _CleanCacheCtx:
    """CLI flags for one ``clean-cache`` invocation."""

    older_than: int
    sstate_dir: Path | None
    ccache_dir: Path | None
    build_dir: Path | None
    full: bool
    sstate: bool
    ccache: bool
    yes: bool
    dry_run: bool
    force: bool


@app.command(name="clean-cache")
def clean_cache(
    older_than: Annotated[
        int,
        typer.Option("--older-than", help="Age threshold in days (default: 30)", min=1),
    ] = 30,
    sstate_dir: Annotated[
        str | None,
        typer.Option("--sstate-dir", help="Override SSTATE_DIR path", metavar="PATH"),
    ] = None,
    ccache_dir: Annotated[
        Path | None,
        typer.Option("--ccache-dir", help="Override the ccache directory"),
    ] = None,
    build_dir: Annotated[
        Path | None,
        typer.Option("--build-dir", help="Override the per-node build dir wiped by --full"),
    ] = None,
    full: Annotated[
        bool,
        typer.Option(
            "--full",
            help="Total cold-reset of the sccache-dist cluster and caches (ignores --older-than)",
        ),
    ] = False,
    sstate: Annotated[
        bool,
        typer.Option("--sstate/--no-sstate", help="Prune the sstate cache (default: on)"),
    ] = True,
    ccache: Annotated[
        bool,
        typer.Option("--ccache/--no-ccache", help="Evict the ccache (default: on)"),
    ] = True,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Skip confirmation prompt (for scripting)"),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", "-n", help="Scan and report without deleting or prompting"),
    ] = False,
    force: Annotated[
        bool,
        typer.Option("--force", help="With --full, reset even when a bitbake build is running"),
    ] = False,
) -> None:
    """Prune sstate and ccache entries older than N days.

    sstate is pruned by removing files older than the threshold (atime only on
    strictatime mounts, mtime on relatime/noatime mounts where atime is not a
    reliable last-read signal). ccache is pruned with
    `ccache --evict-older-than Nd` - ccache keeps its own index, so age-based
    eviction must go through ccache itself. Restrict to one cache with
    --no-sstate / --no-ccache.

    SSTATE_DIR is resolved from --sstate-dir, then the SSTATE_DIR env var, then
    ~/.config/bakar/config.toml. The ccache directory is resolved from
    --ccache-dir, then build.ccache_shared / build.ccache_dir, then the current
    workspace's per-workspace cache.

    --full instead runs a total cold-reset of the sccache-dist cluster and
    caches: it empties the shared sstate in place, wipes each node's build dir,
    the sccache client cache, and the local ccache dir (resolved as above),
    stops the client daemon, and resets the sccache-dist server on every cluster
    node. --full ignores the age-based prune options (--older-than / --sstate /
    --ccache). It refuses when a bitbake build is running (the reset would abort
    it) unless --force is given, and verifies the sccache-dist server is serving
    again before returning.
    """
    # Checked as typed: ``Path("")`` is ``Path(".")``. --full has its own refusal.
    if sstate_dir == "" and not full:
        console.print(
            "[red]refusing to prune:[/] --sstate-dir is empty; name the directory; nothing was removed",
            highlight=False,
            soft_wrap=True,
        )
        raise typer.Exit(code=2)
    _clean_cache_impl(
        _CleanCacheCtx(
            older_than=older_than,
            sstate_dir=None if sstate_dir is None else Path(sstate_dir),
            ccache_dir=ccache_dir,
            build_dir=build_dir,
            full=full,
            sstate=sstate,
            ccache=ccache,
            yes=yes,
            dry_run=dry_run,
            force=force,
        )
    )


def _clean_cache_impl(ctx: _CleanCacheCtx) -> None:
    """Body of ``clean-cache``, kept in this module so bare-name patches reach it."""
    if ctx.full:
        console.print(
            "[yellow]--full:[/] total cold-reset; the age-based prune options "
            "(--older-than / --sstate / --ccache) are ignored.",
        )
        _run_full_reset(
            sstate_override=ctx.sstate_dir,
            build_dir_override=ctx.build_dir,
            ccache_override=ctx.ccache_dir,
            yes=ctx.yes,
            dry_run=ctx.dry_run,
            force=ctx.force,
        )
        return

    if not ctx.sstate and not ctx.ccache:
        console.print("[yellow]Nothing to do[/] (both --no-sstate and --no-ccache).")
        raise typer.Exit

    # --- plan sstate ---
    sstate_ok = False
    sstate_effective: Path | None = None
    stale: list[Path] = []
    sstate_total = 0
    stat_attr = "st_mtime"
    cutoff_ts = time.time() - ctx.older_than * 86_400
    if ctx.sstate:
        sstate_effective = _resolve_sstate_dir(ctx.sstate_dir)
        if sstate_effective is None:
            console.print(
                "[red]SSTATE_DIR not set.[/] Export it as an env var or add "
                "'sstate_dir = \"/path\"' under \\[build] in ~/.config/bakar/config.toml"
            )
        elif not sstate_effective.is_dir():
            console.print(f"[red]SSTATE_DIR does not exist:[/] {sstate_effective}")
        else:
            ws = _reset_workspace_from_cwd()
            reason = _refused_wipe_target(sstate_effective.resolve(), [ws] if ws is not None else [])
            if reason is not None:
                refusal = f"SSTATE_DIR {_link_desc(sstate_effective)} is {reason}"
                console.print(
                    f"[red]refusing to prune:[/] {neutralize(refusal)}; nothing was removed",
                    highlight=False,
                    soft_wrap=True,
                )
                raise typer.Exit(code=2)
            use_atime = _atime_tracked(sstate_effective)
            console.print(f"SSTATE_DIR : {sstate_effective}")
            if use_atime:
                time_label = "atime (last read)"
            else:
                console.print(
                    "[yellow]Warning:[/] this filesystem is mounted relatime or noatime, "
                    "so access times are not a reliable last-read signal (a backup or indexer "
                    "pass resets them). Falling back to [bold]mtime[/].\n"
                    "bitbake from OE-core 5.0 (scarthgap) on refreshes a file's mtime whenever it reuses it, so "
                    "there mtime is the last use. On older releases mtime is the creation date, and a file past "
                    "the threshold is removed even if reused recently."
                )
                time_label = "mtime (last use on OE-core 5.0+, creation date before)"
            console.print(f"Time basis : {time_label}")
            console.print(f"Threshold  : {ctx.older_than} days")
            stat_attr = "st_atime" if use_atime else "st_mtime"
            stale, sstate_total = _scan_stale_files(sstate_effective, stat_attr, cutoff_ts)
            if stale:
                console.print(
                    f"sstate     : [bold]{len(stale):,}[/] files older than {ctx.older_than} days, "
                    f"totalling [bold]{_fmt_size(sstate_total)}[/]"
                )
            else:
                console.print(f"[green]sstate: Nothing to remove.[/] No files older than {ctx.older_than} days.")
            sstate_ok = True

    # --- plan ccache ---
    ccache_ok = False
    ccache_effective: Path | None = None
    ccache_before: int | None = None
    if ctx.ccache:
        ccache_effective = _resolve_ccache_dir(ctx.ccache_dir)
        if ccache_effective is None:
            console.print(
                "[yellow]ccache:[/] no cache directory (not in a workspace and no "
                "\\[build] ccache_shared / ccache_dir set); skipping. Pass --ccache-dir to target one."
            )
        elif not ccache_effective.is_dir():
            console.print(f"[yellow]ccache:[/] {ccache_effective} absent; skipping.")
        elif shutil.which("ccache") is None:
            console.print("[yellow]ccache:[/] binary not on PATH; skipping.")
        else:
            ccache_before = _ccache_size_kib(ccache_effective)
            size_note = f" ({_fmt_size(ccache_before * 1024)})" if ccache_before is not None else ""
            console.print(f"ccache     : {ccache_effective}{size_note}")
            ccache_ok = True

    if not sstate_ok and not ccache_ok:
        raise typer.Exit(code=2)

    if ctx.dry_run:
        console.print()
        console.print(f"Dry run - no changes made (would evict ccache entries older than {ctx.older_than} days).")
        return

    actions: list[str] = []
    if sstate_ok and stale:
        actions.append(f"delete {len(stale):,} sstate files ({_fmt_size(sstate_total)})")
    if ccache_ok:
        actions.append(f"evict ccache entries older than {ctx.older_than} days")
    if not actions:
        return

    console.print()
    if not ctx.yes:
        confirmed = typer.confirm("Proceed to " + " and ".join(actions) + "?")
        if not confirmed:
            console.print("Aborted.")
            raise typer.Exit

    failed = False
    if sstate_ok and stale and sstate_effective is not None:
        failed = _prune_sstate(stale, sstate_effective, stat_attr, cutoff_ts) > 0

    if ccache_ok and ccache_effective is not None:
        evict_error = _ccache_evict(ccache_effective, ctx.older_than)
        if evict_error is None:
            after = _ccache_size_kib(ccache_effective)
            if ccache_before is not None and after is not None:
                freed_str = _fmt_size(max(0, ccache_before - after) * 1024)
                console.print(
                    f"[green]ccache: evicted[/] entries older than {ctx.older_than} days ([bold]{freed_str}[/] freed)"
                )
            else:
                console.print(f"[green]ccache: evicted[/] entries older than {ctx.older_than} days")
        else:
            console.print(
                f"[red]ccache: eviction failed:[/] {neutralize(evict_error)}", highlight=False, soft_wrap=True
            )
            failed = True

    if failed:
        raise typer.Exit(code=1)
