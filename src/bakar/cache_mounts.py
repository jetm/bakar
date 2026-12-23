"""Readiness of the effective cache directories, and how a problem is worded.

Combines the bounded statfs and symlink probes with the mount table and fstab
into one status per cache directory. The ``cache-mounts`` doctor check and the
build launch gate both read it, so the two report the same text.
``bakar.mounts`` must not import this module.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from bakar import bounded_probe, mounts

if TYPE_CHECKING:
    from collections.abc import Sequence


@dataclass(frozen=True)
class CacheMountStatus:
    """The readiness assessment for one effective cache directory.

    ``fstype``, ``mountpoint`` and ``source`` come from the ``/proc/mounts``
    entry covering ``path`` (all ``None`` when no entry covers it, or the
    mount table could not be read). ``declared_nfs``/``fstab_source`` come
    from the ``/etc/fstab`` entry covering ``path`` (``fstab_source`` is
    ``None`` when ``declared_nfs`` is False). ``detail`` carries the probe
    child's stripped stderr for ``error``/``missing`` states, and is empty
    otherwise. ``critical`` mirrors the ``critical`` flag the caller passed
    into :func:`assess_cache_mounts` for this target (sstate/downloads are
    critical, a ccache dir is not). It no longer gates :attr:`blocking` - the
    cache-mount-readiness spec's "any effective cache directory" wording
    carries no criticality carve-out, so every unusable target blocks
    uniformly - but it is still stored, since :func:`check_shared_cache_mounts`
    (the separate, older cluster shared-mount validator) and existing tests
    read it directly. Defaults to ``True`` so a caller that builds one without
    specifying it - existing tests among them - keeps the historical default.
    """

    label: str
    path: Path
    state: bounded_probe.CacheMountState
    fstype: str | None
    mountpoint: str | None
    source: str | None
    declared_nfs: bool
    fstab_source: str | None
    detail: str
    critical: bool = True

    @property
    def _has_problem(self) -> bool:
        """True when this status is a hard problem.

        Covers: the probe failing outright (``unresponsive``/``error``); a
        directory fstab declares NFS that does not even exist yet
        (``missing`` and ``declared_nfs``); or a directory fstab declares NFS
        that resolved ready but to a non-NFS filesystem (the "automount unit
        dead, bare local directory exposed" case from design.md). A
        ``missing`` directory that fstab does NOT declare NFS is not a
        problem - it may simply not have been created yet.
        """
        if self.state in ("unresponsive", "error"):
            return True
        if self.state == "missing":
            return self.declared_nfs
        if self.state == "ready":
            return self.declared_nfs and self.fstype not in mounts._FS_NFS
        return False

    @property
    def blocking(self) -> bool:
        """True when this status should fail a cache-mount-readiness check.

        Every target with a problem blocks, regardless of ``critical`` - the
        cache-mount-readiness spec's "The cache-mounts doctor check reports
        every cache directory and blocks on unusable shares" requirement
        states unconditionally that the check "SHALL return FAIL at BLOCK
        severity when any effective cache directory is unresponsive or fails
        to mount", with no carve-out for a non-critical (ccache) target.
        """
        return self._has_problem


CACHE_MOUNT_REMEDIATION_HINT = (
    "check the NFS server and this node's link; a client that stays wedged after the "
    "server returns needs its mounts force-unmounted or a reboot"
)


def cache_mount_server(status: CacheMountStatus) -> str:
    """Host part of a status's fstab or mount source, or ``"server unknown"``.

    Prefers the ``/etc/fstab`` declaration over the live ``/proc/mounts``
    source: for the "declared NFS but resolved to a local filesystem" case,
    the mount table's source is a local device (e.g. ``/dev/sda1``), which
    names no server at all - the actionable host is the one fstab declares.
    Splitting on ``":/"`` strips the export path, leaving just the host.
    """
    src = status.fstab_source or status.source
    if src is None:
        return "server unknown"
    return src.split(":/", 1)[0]


def cache_mount_state_detail(status: CacheMountStatus) -> str:
    """Per-state explanation for a blocking :class:`CacheMountStatus`."""
    if status.state == "unresponsive":
        return f"did not answer within {int(bounded_probe.CACHE_PROBE_DEADLINE_S)}s"
    if status.state == "error":
        return status.detail
    if status.state == "missing":
        return status.detail or "declared NFS in /etc/fstab but does not exist yet"
    # state == "ready": declared NFS but resolved to a non-NFS filesystem.
    return f"declared NFS in /etc/fstab but resolves to {status.fstype}"


def cache_mount_blocking_detail(statuses: list[CacheMountStatus]) -> str | None:
    """Comma-joined description of every blocking status, or ``None`` if none block."""
    parts = [
        f"{s.label} {s.path} ({cache_mount_server(s)}): {cache_mount_state_detail(s)}" for s in statuses if s.blocking
    ]
    return ", ".join(parts) if parts else None


def assess_cache_mounts(
    targets: Sequence[tuple[str, Path, bool]],
    *,
    deadline_s: float = bounded_probe.CACHE_PROBE_DEADLINE_S,
) -> list[CacheMountStatus]:
    """Probe and classify every ``(label, path, critical)`` cache target.

    Probes all paths concurrently (see :func:`probe_statfs`), and separately
    resolves all paths concurrently (see :func:`_resolve_bounded`) - one batch
    call each, rather than one bounded child per target per lookup. The two
    batches are themselves started concurrently, on separate threads, rather
    than one after the other: each batch owns its own bounded ``deadline_s``
    poll loop already, so running them back-to-back would double the
    worst-case wall-clock cost of this function to two full deadlines when
    both a statfs probe and a symlink resolution are wedged at once. Starting
    ``_resolve_bounded`` on a helper thread while ``probe_statfs`` runs
    synchronously on this one means both sets of child processes are alive
    and being polled for nearly all of the call, so the total cost stays
    bounded by roughly one ``deadline_s`` (plus thread-join overhead) rather
    than two. Threading, not a second process pool, because the two batches
    already do all of their own actual waiting via non-blocking ``poll()`` in
    a subprocess, never inside the GIL - a helper thread only needs to host
    that same non-blocking loop concurrently with this one's.

    Then reads ``/proc/mounts`` and ``/etc/fstab`` exactly once each, a single
    snapshot every target is classified against rather than a table re-read
    per target. An unreadable fstab means no path is treated as NFS-declared;
    an unreadable mount table leaves every ``fstype``/``mountpoint``/``source``
    ``None`` rather than failing the whole assessment. ``critical`` IS stored
    on :class:`CacheMountStatus` (its own ``critical`` field), read directly by
    :func:`check_shared_cache_mounts` and by tests, though it no longer gates
    :attr:`CacheMountStatus.blocking`.

    The ``/proc/mounts``/``/etc/fstab`` lookup runs for every target,
    including one whose probe reported ``unresponsive`` or ``error``: the
    resolution batch already ran to its own deadline before this loop starts,
    so there is no additional hang risk left to defend against by skipping
    them. Running the lookup unconditionally also means a status for an
    unresponsive/errored target still names the mount source or fstab entry
    when one exists, rather than reporting "server unknown" for a share whose
    server is in fact known.

    A target whose symlink resolution itself timed out (:func:`_resolve_bounded`
    returned ``None`` - the child never came back) is reported as
    ``unresponsive`` regardless of what ``probe_statfs`` found for it: the
    resolution hang is its own distinct failure mode (a wedged automount
    ancestor a plain ``stat -f`` on the unresolved path did not happen to
    touch), and it must fail closed exactly like every other probe problem
    rather than silently falling back to an unresolved comparison target.
    """
    paths = [path for _label, path, _critical in targets]

    # See the docstring above: start the resolution batch on a helper thread
    # so its child processes are spawned and polled concurrently with the
    # probe batch's, rather than only after the probe batch's full poll loop
    # has already returned.
    resolved: dict[Path, Path | None] = {}
    resolve_error: BaseException | None = None

    def _run_resolve() -> None:
        nonlocal resolve_error
        try:
            resolved.update(bounded_probe._resolve_bounded(paths, deadline_s=deadline_s))
        except BaseException as exc:  # noqa: BLE001 - re-raised on this thread below
            resolve_error = exc

    resolve_thread = threading.Thread(target=_run_resolve, name="cache-mount-resolve-bounded")
    resolve_thread.start()
    try:
        probe_results = bounded_probe.probe_statfs(paths, deadline_s=deadline_s)
    finally:
        resolve_thread.join()
    if resolve_error is not None:
        raise resolve_error

    try:
        mounts_raw: str | None = Path("/proc/mounts").read_text()
    except OSError:
        mounts_raw = None

    try:
        fstab_raw: str | None = Path("/etc/fstab").read_text()
    except OSError:
        fstab_raw = None

    statuses: list[CacheMountStatus] = []
    for label, path, critical in targets:
        state, detail = probe_results[path]
        target = resolved[path]

        if target is None:
            # The bounded resolution child for this path never returned -
            # treat it as a probe failure of its own, same as a wedged
            # `stat -f`, rather than trusting an unresolved lexical
            # comparison target for a mount-table lookup on a
            # lock-deletion-adjacent classification.
            state = "unresponsive"
            detail = detail or f"symlink resolution did not finish within {deadline_s:g}s"
            mount_entry = None
            fstab_entry = None
        else:
            mount_entry = mounts._mount_entry_for_target(mounts_raw, target) if mounts_raw is not None else None
            fstab_entry = mounts._fstab_nfs_entry_for_target(fstab_raw, target) if fstab_raw is not None else None

        source = mount_entry[0] if mount_entry is not None else None
        mountpoint = mount_entry[1] if mount_entry is not None else None
        fstype = mount_entry[2] if mount_entry is not None else None

        declared_nfs = fstab_entry is not None
        fstab_source = fstab_entry[0] if fstab_entry is not None else None

        statuses.append(
            CacheMountStatus(
                label=label,
                path=path,
                state=state,
                fstype=fstype,
                mountpoint=mountpoint,
                source=source,
                declared_nfs=declared_nfs,
                fstab_source=fstab_source,
                detail=detail,
                critical=critical,
            )
        )
    return statuses
