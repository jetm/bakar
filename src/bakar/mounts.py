"""Mount-table primitives: reading ``/proc/mounts`` and judging NFS options.

The cluster answers three questions about a path's backing filesystem - which
mount entry covers it, whether that entry is NFS, and whether the mount's
options bound how long a stale view can survive - plus the ``/proc/locks``
delegation count that shares the same NFS subject. All of it reads only
``pathlib.Path``, its own constants and the bounded symlink resolver in
``bakar.bounded_probe``, so it sits below the diagnostics checks and the
build-stop lock guard that consume it rather than inside either.
"""

from __future__ import annotations

import re
from pathlib import Path

from bakar import bounded_probe

# The NFS subset of _FS_BLOCK. Only these are fatal for the build TMPDIR
# (bitbake's sanity check aborts on TMPDIR over NFS); the rest break only the
# source-layer workspace root.
_FS_NFS: frozenset[str] = frozenset({"nfs", "nfs4"})


# Octal escapes ``/proc/mounts`` and ``/etc/fstab`` use for whitespace and
# backslash in path fields (so a space-containing mountpoint still splits
# cleanly on whitespace when the line is tokenized). A single combined regex
# substitution decodes all four in one pass - decoding them one at a time
# with sequential ``str.replace`` calls would risk one escape's *output*
# (e.g. a literal backslash from ``\134``) being mis-read as the start of a
# later escape during a subsequent pass.
_MOUNT_FIELD_ESCAPES: dict[str, str] = {"040": " ", "011": "\t", "012": "\n", "134": "\\"}
_MOUNT_FIELD_ESCAPE_RE = re.compile(r"\\(040|011|012|134)")


def _decode_mount_field(field: str) -> str:
    """Decode ``/proc/mounts``/``/etc/fstab`` octal path escapes in ``field``.

    Without this, a mountpoint or source whose real path contains a space is
    written by the kernel/fstab as e.g. ``/mnt/yocto\\040cache``, which never
    textually matches a resolved target path built from the real (unescaped)
    directory name - the entry silently fails to cover it and lookup falls
    through to a shorter, wrong-fstype parent mount.
    """
    return _MOUNT_FIELD_ESCAPE_RE.sub(lambda m: _MOUNT_FIELD_ESCAPES[m.group(1)], field)


def _mount_entry_for_target(mounts_raw: str, target: Path) -> tuple[str, str, str, str] | None:
    """Longest-prefix ``/proc/mounts`` entry covering an ALREADY-resolved ``target``.

    Returns ``(source, mountpoint, fstype, opts)`` or None when no mountpoint
    covers the path. Sorting by mountpoint length descending makes the most
    specific (longest) prefix win, which resolves bind/overlay mounts to the
    real backing filesystem. When multiple entries share that longest
    mountpoint (a filesystem mounted over an existing trap at the same path -
    e.g. an nfs4 share mounted over its systemd ``autofs`` mountpoint), the
    entry listed LAST in the table wins: ``/proc/mounts`` lists mounts in the
    order the kernel applied them, so the last-listed entry at a given
    mountpoint is the one the kernel currently resolves that path through.

    Pure comparison logic, no I/O: callers that already have a resolved
    target (:func:`_mount_entry_in`'s single-path path, or
    :func:`~bakar.cache_mounts.assess_cache_mounts`'s batch-resolved targets) call
    this directly to avoid re-resolving.
    """
    entries: list[tuple[str, str, str, str]] = []
    for line in mounts_raw.splitlines():
        fields = line.split()
        if len(fields) < 4:
            continue
        source = _decode_mount_field(fields[0])
        mountpoint = _decode_mount_field(fields[1])
        entries.append((source, mountpoint, fields[2], fields[3]))
    # Reverse before the stable sort so entries tied on mountpoint length keep
    # their reversed relative order - the last-listed of a tied group then
    # sorts first, and the loop below returns the first match it finds.
    entries.reverse()
    entries.sort(key=lambda e: len(e[1]), reverse=True)

    for source, mountpoint, fstype, opts in entries:
        try:
            mp = Path(mountpoint)
        except TypeError, ValueError:
            continue
        if target == mp or target.is_relative_to(mp):
            return (source, mountpoint, fstype, opts)
    return None


def _mount_entry_in(mounts_raw: str, path: Path) -> tuple[str, str, str, str] | None:
    """Longest-prefix ``/proc/mounts`` entry covering ``path``.

    Shared by :func:`is_path_on_nfs` (the lock-deletion gate) and
    :func:`~bakar.diagnostics.check_workspace_filesystem` (fstype only).

    ``path`` is resolved with :func:`~bakar.bounded_probe._resolve_bounded` - a bounded,
    symlink-following child process, not a synchronous ``Path.resolve()`` -
    so a symlinked build directory whose target lives on NFS is classified
    correctly, while a child that hangs past the deadline still leaves this
    function returning ``None`` (undetermined) rather than blocking. See
    :func:`~bakar.bounded_probe._resolve_bounded` for why every call pays the fork rather than
    trying a cheap symlink pre-check first.
    """
    target = bounded_probe._resolve_one_bounded(path, deadline_s=bounded_probe.CACHE_PROBE_DEADLINE_S)
    if target is None:
        return None
    return _mount_entry_for_target(mounts_raw, target)


def is_path_on_nfs(path: Path) -> bool | None:
    """Tri-state: is ``path`` backed by an nfs/nfs4 mount?

    Returns:
        ``True`` - the longest-prefix ``/proc/mounts`` entry covering ``path``
        (last-listed among any sharing that mountpoint) names an nfs/nfs4
        filesystem.

        ``False`` - a covering entry exists and names some other filesystem
        that is not ``autofs``, so the path is CONFIRMED local to this node.

        ``None`` - the filesystem could not be determined: ``/proc/mounts`` is
        unreadable, no entry covers the path, the covering entry is a systemd
        ``autofs`` trap, or the bounded symlink-resolution child never
        returned (a wedged automount ancestor). An autofs mountpoint is a
        placeholder the kernel resolves through to whatever gets auto-mounted
        on first access (frequently NFS on this fleet); it names no real
        filesystem, so it cannot confirm the path is local.

    ``None`` is deliberately distinct from ``False``, and callers MUST treat it
    as shared (fail closed). This helper backs a deletion guard for
    ``bitbake.lock``, not an advisory: a caller that read an undetermined path
    as local would run a node-local PID probe against a PID number owned by a
    peer fleet node and unlink that peer's live lock mid-build.

    To stub the mount table under this function, patch
    ``bakar.mounts._mount_entry_in`` - NOT ``bakar.diagnostics._mount_entry_in``.
    The name is re-exported there for the checks that still read it, so a patch
    aimed at that path resolves, takes no effect here, and leaves this function
    reading the developer's real ``/proc/mounts``. Both lived in ``diagnostics``
    before the split, when either spelling worked.

    ``path`` is resolved through :func:`_mount_entry_in`'s bounded,
    symlink-following child process - this function backs the lock-ownership
    gate's classification (``nfs-safe-lock-clearing`` spec: "never classify
    such a directory as confirmed local"), and a symlinked build directory
    whose target lives on NFS must still classify as NFS, which a purely
    lexical (non-symlink-following) comparison cannot do. A resolution child
    that hangs past its deadline surfaces here as ``None`` (undetermined)
    rather than hanging the gate itself - strictly better than any of the
    three documented answers going missing entirely.
    """
    try:
        mounts_raw = Path("/proc/mounts").read_text()
    except OSError:
        return None
    entry = _mount_entry_in(mounts_raw, path)
    if entry is None:
        return None
    fstype = entry[2]
    if fstype == "autofs":
        return None
    return fstype in _FS_NFS


# Active NFS delegations on the build device before a local build is judged
# harmful. A handful is normal churn from a peer that just read a few files;
# tens of thousands means the export has handed out read delegations across the
# whole tree, and every conflicting local open pays a recall.
_NFS_DELEG_WARN_THRESHOLD = 500


def _deleg_counts(locks_raw: str, device: tuple[int, int]) -> tuple[int, int]:
    """Return ``(on_device, total)`` NFS delegation counts from ``/proc/locks`` text.

    ``/proc/locks`` renders a delegation as ``N: DELEG ACTIVE READ <pid>
    <major>:<minor>:<inode> ...`` with the device numbers in HEX (``103:02`` is
    259:2). Lines that do not parse are skipped rather than aborting the count -
    the file is a best-effort diagnostic, not a contract.
    """
    on_device = total = 0
    for line in locks_raw.splitlines():
        fields = line.split()
        if len(fields) < 6 or "DELEG" not in fields:
            continue
        total += 1
        parts = fields[5].split(":")
        if len(parts) < 3:
            continue
        try:
            if (int(parts[0], 16), int(parts[1], 16)) == device:
                on_device += 1
        except ValueError:
            continue
    return on_device, total


def _fstab_nfs_entry_for_target(fstab_text: str, target: Path) -> tuple[str, str] | None:
    """Longest-prefix ``/etc/fstab`` NFS entry covering an ALREADY-resolved ``target``.

    Picks the fstab entry with the longest mountpoint covering ``target``
    component-wise across EVERY filesystem type, then returns its
    ``(source, mountpoint)`` only when that entry is ``nfs`` or ``nfs4``. The
    fstype test comes after selection, as in :func:`_mount_entry_for_target`:
    a local mount nested under an NFS share makes the paths beneath it local,
    so the shorter NFS entry must not be reported for them. Blank lines and
    lines whose first non-space character is ``#`` are skipped, matching
    fstab's own comment syntax. Returns ``None`` when no entry covers
    ``target`` or the longest covering entry is not NFS.

    Pure comparison logic, no I/O - see :func:`_mount_entry_for_target`.
    """
    best: tuple[str, str, str] | None = None
    best_len = -1
    for line in fstab_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        fields = line.split()
        if len(fields) < 3:
            continue
        source, mountpoint, fstype = _decode_mount_field(fields[0]), _decode_mount_field(fields[1]), fields[2]
        try:
            mp = Path(mountpoint)
        except TypeError, ValueError:
            continue
        if target != mp and not target.is_relative_to(mp):
            continue
        if len(mountpoint) > best_len:
            best = (source, mountpoint, fstype)
            best_len = len(mountpoint)
    if best is None or best[2] not in _FS_NFS:
        return None
    return (best[0], best[1])
