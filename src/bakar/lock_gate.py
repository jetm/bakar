"""The shared bitbake lock-ownership gate.

On a shared NFS TOPDIR (see ``tmpdir-local-override``), every node-local
liveness probe below (os.kill/os.killpg/argv scan) is meaningless against a
PID owned by a different fleet node: two nodes can each build a distinct
TOPDIR from one shared checkout, so a peer's live ``bitbake.lock`` must
never be read, deleted, or have its PID signalled by another node. The
primitives here are the single shared gate every lock mutator (this
module's stale-file cleanup, the doctor preflight, the stress-parse wipe)
and every lock acquirer (``run_build``, ``run_shell_live``,
``run_shell_capture``) consults before touching the lock/socket files or a
PID read from them.
"""

from __future__ import annotations

import contextlib
import socket
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING

from rich.console import Console

from bakar import mounts, proc_tree

if TYPE_CHECKING:
    from pathlib import Path
    from typing import Literal

    from bakar.config import BuildConfig

# Stale bitbake artifacts left in the build TOPDIR by a forced/killed cooker.
# A stale ``bitbake.lock`` blocks the next build ("Cannot lock ... bitbake.lock").
# ``bitbake-cookerdaemon.log`` is a diagnostic log (like kas.log) and is kept.
_STALE_BITBAKE_FILES = ("bitbake.lock", "bitbake.sock", "hashserve.sock")

_LOCK_MARKER_FILENAME = ".bakar-lock-host"

# Module-level Rich console for the out-of-process ``bakar stop`` wait view.
# lock_gate sits below the commands tier, so it cannot import the shared
# console from ``commands._app``; it owns its own.
#
# stderr for the same reason ``commands/_app.py`` uses it, and that module
# carries the full rationale: stdout is reserved for machine-readable payloads,
# so everything a human reads goes here. Stop narration is diagnostics by
# definition, so it never belongs on stdout.
console = Console(stderr=True, emoji=False)


def _say(message: str) -> None:
    """Print one line of stop narration to the diagnostic stream.

    Every plain-text line this module emits goes through here rather than
    through a bare ``print``, so the stream choice above is made once instead of
    at thirty-odd call sites. Rich output keeps using ``console``; this is for
    the lines that must NOT be re-interpreted as markup - a signalled process's
    cmdline can contain ``[`` and would be eaten by ``console.print``.

    Best effort: a reader that went away (a ``tee`` killed by the same Ctrl-C)
    must not abort the kill that this narrates.
    """
    with contextlib.suppress(OSError):
        print(message, file=sys.stderr)


@dataclass(frozen=True)
class LockRefusal:
    """Why a lock mutator/acquirer refused to touch the build's lock state.

    ``reason`` is one of four verdicts:

    - ``"peer-held"`` - the ownership marker names another fleet node.
    - ``"held-locally"`` - this node owns the marker (or is the sole
      candidate on a confirmed-local filesystem) but a live cooker is using
      the lock. Not produced by :func:`lock_mutation_guard` itself (which has
      no activity probe); reserved for callers that layer an activity check
      on top, e.g. ``clear_stale_bitbake_locks``.
    - ``"unattributable"`` - no reliable owner (marker absent or garbled) and
      ``bitbake.lock`` is present on a shared or unverifiable filesystem.
    - ``"shared-inaction"`` - no reliable owner and the lock reads absent on
      a shared or unverifiable filesystem. NFS negative-lookup caching can
      report a peer's freshly-created lock as absent for up to ~60s, so a
      bare "safe" verdict here would let a caller run a blind unconditional
      unlink on the strength of that stale absence view.
    """

    reason: Literal["peer-held", "held-locally", "unattributable", "shared-inaction"]
    host: str | None = None
    pid: int | None = None
    detail: str = ""
    marker: Path | None = None


def manual_clear_hint(marker: Path) -> str:
    """One sentence telling the user how to clear a marker by hand.

    NFS attribute caching can leave a marker (and its ``bitbake.lock``) that
    no node will clear on its own; the user is the only party who knows
    whether a build still runs anywhere.
    """
    return f"If no build runs on any node, delete the marker {marker} and the bitbake.lock beside it by hand."


def _say_stop_refusal(refusal: LockRefusal) -> None:
    """Print why a stop was refused, plus the manual-clear hint when a marker is known."""
    if refusal.reason == "peer-held":
        # _say prints plain text to stderr, never through Rich markup
        # rendering, so the host name needs no escaping here.
        host = refusal.host if refusal.host else "another host"
        message = f"build owned by {host}; run `bakar stop` there"
    else:
        message = (
            f"cannot confirm this node owns the build lock ({refusal.reason}); "
            "refusing to send any signal - resolve ownership manually"
        )
    if refusal.marker is not None and refusal.reason in ("peer-held", "unattributable"):
        message = f"{message}. {manual_clear_hint(refusal.marker)}"
    _say(message)


@dataclass
class LockClearOutcome:
    """Result of a stale-lock clearing attempt: what was removed, if anything.

    ``refusal`` is ``None`` when the clear proceeded (``removed`` may still be
    empty - nothing was stale). A non-``None`` ``refusal`` means nothing was
    touched: ``removed`` is always ``[]`` in that case.
    """

    removed: list[Path]
    refusal: LockRefusal | None = None
    note: str = ""


def marker_path(build_dir: Path) -> Path:
    """Path to the ownership marker of the TOPDIR ``build_dir``."""
    return build_dir / _LOCK_MARKER_FILENAME


def lock_marker_path(cfg: BuildConfig) -> Path:
    """Path to the ownership marker for ``cfg``'s TOPDIR.

    Lives at ``bsp_root/build_dir_name/.bakar-lock-host`` - the resolved
    TOPDIR, not a hardcoded ``"build"`` (qcom's BUILDDIR is
    ``build-<distro>``; see :attr:`BuildConfig.build_dir_name`).
    """
    return marker_path(cfg.bsp_root / cfg.build_dir_name)


def read_marker(cfg: BuildConfig) -> tuple[Literal["absent", "unreadable", "empty", "garbled", "owner"], str | None]:
    """Classify the ownership marker once: ``(state, owner)``.

    The torn/garbled rules live here so every reader decides from the same
    classification. ``owner`` is the hostname only when ``state`` is
    ``"owner"``; every other state carries ``None``, and none of them may ever
    be treated as a peer:

    - ``absent`` - no marker file.
    - ``unreadable`` - ``OSError`` reading it.
    - ``empty`` - blank content, possibly a peer's mid-write on a filesystem
      with weak visibility.
    - ``garbled`` - an interrupted write left embedded control bytes or more
      than one line of content; a partial write from this node's own crash
      must not read as a peer lock.
    """
    return _classify_marker(lock_marker_path(cfg))


def marker_names_another_host(build_dir: Path) -> bool:
    """Whether ``build_dir``'s ownership marker names a host other than this one.

    Takes a directory because a build start also looks at build directories
    other than its own, for which it has no ``BuildConfig``.
    """
    owner = _classify_marker(marker_path(build_dir))[1]
    return owner is not None and owner != socket.gethostname()


def ownership_unknown(build_dir: Path) -> bool:
    """Whether no marker names an owner and ``build_dir`` may be on shared storage.

    Another host can then own the build. An undetermined file system
    (``None``) counts as shared.
    """
    state = _classify_marker(build_dir / _LOCK_MARKER_FILENAME)[0]
    return state != "owner" and mounts.is_path_on_nfs(build_dir) is not False


def _classify_marker(path: Path) -> tuple[Literal["absent", "unreadable", "empty", "garbled", "owner"], str | None]:
    """:func:`read_marker` for the marker file at ``path``."""
    try:
        raw_bytes = path.read_bytes()
    except FileNotFoundError:
        return "absent", None
    except OSError:
        return "unreadable", None
    try:
        raw = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        # Bytes no hostname can be made of: never a peer's name.
        return "garbled", None
    owner = raw.strip()
    if not owner:
        return "empty", None
    if "\n" in owner or "\x00" in owner or not owner.isprintable():
        return "garbled", None
    return "owner", owner


def read_marker_owner(cfg: BuildConfig) -> str | None:
    """Read the hostname recorded in the ownership marker, or ``None``.

    ``None`` covers every state :func:`read_marker` does not classify as
    ``"owner"``: absent, empty, unreadable or garbled.
    """
    return read_marker(cfg)[1]


def lock_mutation_guard(cfg: BuildConfig) -> LockRefusal | None:
    """Return why ``cfg``'s lock/socket state must not be touched, or ``None``.

    ``None`` means the mutation (or the signal, for ``bakar stop``) is safe.
    Four verdicts, evaluated in order:

    1. The marker names a host other than this one -> ``"peer-held"``.
    2. The marker names this host -> ``None`` (this node owns the lock
       unconditionally, regardless of filesystem or lock-file state).
    3. The marker is absent/garbled, ``bitbake.lock`` is PRESENT, and the
       TOPDIR is on a shared or unverifiable filesystem -> ``"unattributable"``.
    4. The marker is absent/garbled, ``bitbake.lock`` is ABSENT, and the
       TOPDIR is on a shared or unverifiable filesystem -> ``"shared-inaction"``.
    5. Otherwise (marker absent/garbled but the filesystem is CONFIRMED
       local) -> ``None``.

    Calls ``mounts.is_path_on_nfs`` through the module, never a from-import, so a
    test patching ``bakar.mounts.is_path_on_nfs`` is seen at call time instead of
    leaving this guard reading the real ``/proc/mounts``.
    """
    marker = lock_marker_path(cfg)
    owner = read_marker_owner(cfg)
    if owner is not None:
        if owner != socket.gethostname():
            return LockRefusal(reason="peer-held", host=owner, detail=f"lock marker names {owner}", marker=marker)
        return None

    build_dir = cfg.bsp_root / cfg.build_dir_name
    nfs = mounts.is_path_on_nfs(build_dir)
    shared_or_unknown = nfs is not False  # True (nfs) or None (unverifiable) both fail closed
    if not shared_or_unknown:
        return None
    if (build_dir / "bitbake.lock").exists():
        return LockRefusal(
            reason="unattributable",
            detail="lock present, no reliable owner, shared/unverifiable filesystem",
            marker=marker,
        )
    return LockRefusal(
        reason="shared-inaction",
        detail="lock absent, no reliable owner, shared/unverifiable filesystem",
        marker=marker,
    )


def _clean_stale_bitbake_files(run_dir: Path) -> list[Path]:
    """Remove stale bitbake lock/socket files from the build TOPDIR.

    The TOPDIR is ``run_dir.parent.parent`` - the directory that CONTAINS the
    ``runs/`` dir (a resolved run dir is ``<TOPDIR>/runs/<timestamp>/``). A
    forced or killed bitbake leaves ``bitbake.lock`` and ``bitbake.sock``
    behind; a stale ``bitbake.lock`` makes the next build fail with
    "Cannot lock ... bitbake.lock". Call ONLY after the build is confirmed no
    longer running, so these files are guaranteed stale (never a live lock).
    ``bitbake-cookerdaemon.log`` is a diagnostic log and is left in place.

    Never raises: a missing or unremovable file is skipped (OSError). Returns
    the paths actually removed.
    """
    topdir = run_dir.parent.parent
    removed: list[Path] = []
    for name in _STALE_BITBAKE_FILES:
        path = topdir / name
        try:
            path.unlink()
        except OSError:
            continue
        removed.append(path)
    return removed


def _report_stale_cleanup(run_dir: Path, cfg: BuildConfig | None = None) -> list[Path]:
    """Remove stale bitbake lock/socket - only when nothing holds them - and log.

    ``cfg`` gates the removal on the shared ownership marker BEFORE the
    node-local argv holder-check: the argv scan alone cannot see a peer
    node's processes on a shared TOPDIR, so a refusal here must win over an
    empty (falsely-clear) local scan. ``cfg=None`` (no ``BuildConfig``
    available) skips the gate and preserves prior node-local-only behavior.

    A live process whose argv references this build's ``bitbake.lock`` /
    ``bitbake.sock`` is a holder; removing the lock out from under a running
    cooker would corrupt an in-flight build, so removal is gated on the
    argv-scan being empty. Returns the paths actually removed ([] when a holder
    is present, ownership is refused, or nothing was stale)."""
    if cfg is not None:
        refusal = lock_mutation_guard(cfg)
        if refusal is not None:
            # _say prints plain text to stderr, never through Rich markup
            # rendering, so the host name needs no escaping here.
            detail = f" ({refusal.host})" if refusal.host else ""
            _say(f"leaving bitbake.lock/bitbake.sock in place: ownership refused - {refusal.reason}{detail}")
            return []
    topdir = run_dir.parent.parent
    holders = proc_tree._collect_build_pids(topdir, None).cooker
    if holders:
        _say(f"leaving bitbake.lock/bitbake.sock in place: still held by pid(s) {sorted(holders)}")
        return []
    removed = _clean_stale_bitbake_files(run_dir)
    if removed:
        _say(f"removed stale bitbake files: {', '.join(p.name for p in removed)}")
    return removed


def _verify_clean(
    run_dir: Path,
    pgid: int | None,
    *,
    cfg: BuildConfig | None = None,
) -> list[str]:
    """Return reasons the build is NOT fully stopped ([] means verified clean).

    Confirms every target class named in the escalation is gone: the argv-scoped
    cooker/workers, the wrapper process group, bitbake-server's detached PID,
    and the stale ``bitbake.lock``
    / ``bitbake.sock``. ``bakar stop`` reports success only when this is empty.

    ``cfg`` makes this refusal-aware: when the shared ownership gate refuses
    (peer-held/unattributable/shared-inaction), the stale lock/socket files
    that ``_report_stale_cleanup`` correctly left untouched are NOT reported
    as "still present" (that refusal is itself a successful stop, not a
    failure), and the ``bitbake-server`` liveness probe - a node-local PID
    read from a lock this node does not own - is skipped entirely, since this
    node cannot know whether that PID even belongs to bitbake."""
    topdir = run_dir.parent.parent
    reasons: list[str] = []
    # stop_build already refuses before the run-dir scan on any guard verdict,
    # so this re-check only ever sees a refusal in the narrow TOCTOU window
    # where ownership changes between stop_build's initial check and this
    # later call (see design.md's Non-Goals). Not dead code.
    refusal = lock_mutation_guard(cfg) if cfg is not None else None
    cooker = proc_tree._collect_build_pids(topdir, pgid).cooker
    if cooker:
        reasons.append(f"bitbake cooker/worker still running (pids {sorted(cooker)})")
    if pgid is not None and pgid > 0 and proc_tree._pgid_alive(pgid):
        reasons.append(f"build process group {pgid} still alive")
    if refusal is None and proc_tree._bitbake_server_alive(run_dir):
        reasons.append("bitbake-server (from bitbake.lock) still alive")
    if refusal is None:
        reasons.extend(f"{name} still present in {topdir}" for name in _STALE_BITBAKE_FILES if (topdir / name).exists())
    return reasons
