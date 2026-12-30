"""Workspace-wide run discovery.

Finds the build runs under a workspace and decides which are live. It imports
``bakar.launch_record`` and ``bakar.lock_gate`` as modules, never by from-import,
so that patches of their names keep intercepting discovery at call time.

``bakar stop`` (and ``bakar ps``) needs to see every family root in a
workspace, not just the one CLI args happened to resolve. This module defines
its own literal root list directly - it does NOT import anything from
``bakar.commands.*`` - and resolves a per-root
:class:`~bakar.config.BuildConfig` directly via
:func:`bakar.config_resolve.resolve`, which lives beside the project's core
configuration module rather than in the CLI command layer.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from bakar import launch_record, lock_gate
from bakar.config import BSPSpec, ResolveRequest
from bakar.config_resolve import resolve

if TYPE_CHECKING:
    from pathlib import Path
    from typing import Literal

    from bakar.config import BuildConfig
    from bakar.user_config import UserConfig

_logger = logging.getLogger("bakar.run_discovery")


@dataclass(frozen=True)
class RunRoot:
    """One family/build root scanned for workspace-wide live-build discovery.

    ``bsp_root`` is the directory that holds ``build_dir``, whose ``runs``
    subdirectory is where the run directories live.
    ``resolve_workspace``/``resolve_family`` are the two :func:`bakar.config_resolve.resolve`
    inputs that reproduce it: the nxp/ti/qcom roots pass the top-level
    workspace with their own family (``resolve()`` computes ``bsp_root =
    workspace / bsp_family`` for those), while the plain ``build/runs`` root
    and every ``build-*`` root pass the root itself with
    ``bsp_family="bbsetup"``, whose :attr:`BuildConfig.bsp_root` is
    unconditionally its own ``workspace`` input - mirroring
    ``resolve_run_config`` in ``commands/_run_roots.py`` (not reused directly,
    because this module must not import ``bakar.commands.*``).

    A caller with just one already-known root - group 9's future host-mode
    correlation, scanning a topdir discovered via a ``/proc`` walk with no
    workspace in hand - builds a single ``RunRoot`` the same way instead of
    going through :func:`_workspace_roots`.
    """

    bsp_root: Path
    family: Literal["nxp", "ti", "qcom", "generic"]
    resolve_workspace: Path
    resolve_family: Literal["nxp", "ti", "qcom", "bbsetup"]
    build_dir: str = "build"

    @property
    def runs_dir(self) -> Path:
        """``bsp_root/build_dir/runs``.

        ``build_dir`` is ``build-<distro>`` for a qcom root and ``build``
        for every other, matching :attr:`BuildConfig.build_dir_name` for the
        configuration the root resolves to.
        """
        return self.bsp_root / self.build_dir / "runs"


@dataclass(frozen=True)
class SkippedRoot:
    """A candidate root excluded from discovery by the NFS lock-ownership gate."""

    root: RunRoot
    refusal: lock_gate.LockRefusal


@dataclass(frozen=True)
class RunCandidate:
    """One run directory discovered under a scanned root, with its root's config."""

    run_dir: Path
    root: RunRoot
    cfg: BuildConfig


@dataclass(frozen=True)
class RunScan:
    """Result of :func:`enumerate_workspace_runs`: what was found, and what was skipped."""

    candidates: list[RunCandidate]
    skipped: list[SkippedRoot]


def _qcom_root(qcom_dir: Path, build_dir: str) -> RunRoot:
    """The root for one ``<ws>/qcom/build-<distro>`` directory."""
    return RunRoot(
        bsp_root=qcom_dir,
        family="qcom",
        resolve_workspace=qcom_dir.parent,
        resolve_family="qcom",
        build_dir=build_dir,
    )


def _build_star_dirs(parent: Path) -> list[Path]:
    """Every ``parent/build-*`` directory, or nothing when ``parent`` is unreadable."""
    try:
        return sorted(p for p in parent.glob("build-*") if p.is_dir())
    except OSError:
        return []


def _workspace_roots(workspace: Path) -> list[RunRoot]:
    """The family/build roots scanned for ``workspace``.

    ``<workspace>/nxp``, ``<workspace>/ti``, ``<workspace>`` itself (plain
    ``build/runs``), every ``<workspace>/build-*`` (meta-avocado/generic
    fanout), and one per ``<workspace>/qcom/build-*`` (one per distro). Does
    not cover preset-fanout archival subdirectories or any other TOPDIR name -
    out of scope per design.md's Non-Goals. This list is this module's own
    literal (Assumption A5): it is defined directly here, never imported from
    ``bakar.commands.*``.
    """
    roots = [
        RunRoot(bsp_root=workspace / "nxp", family="nxp", resolve_workspace=workspace, resolve_family="nxp"),
        RunRoot(bsp_root=workspace / "ti", family="ti", resolve_workspace=workspace, resolve_family="ti"),
        RunRoot(bsp_root=workspace, family="generic", resolve_workspace=workspace, resolve_family="bbsetup"),
    ]
    roots.extend(
        RunRoot(bsp_root=p, family="generic", resolve_workspace=p, resolve_family="bbsetup")
        for p in _build_star_dirs(workspace)
    )
    qcom_dir = workspace / "qcom"
    roots.extend(_qcom_root(qcom_dir, p.name) for p in _build_star_dirs(qcom_dir))
    return roots


def workspace_topdirs(workspace: Path) -> list[Path]:
    """The TOPDIR of every root :func:`_workspace_roots` scans for ``workspace``.

    A TOPDIR holds ``runs`` and the ownership marker. The nxp, ti and plain
    ``build`` entries are listed whether or not they exist on disk.
    """
    return [root.runs_dir.parent for root in _workspace_roots(workspace)]


def enumerate_workspace_runs(path: Path, *, user_config: UserConfig | None = None) -> RunScan:
    """Enumerate every candidate run directory across accessible roots.

    ``path`` is either a full workspace (scanned for the
    :func:`_workspace_roots` family/build roots) or a bare runs directory -
    e.g. ``<topdir>/build/runs``, the shape a host-mode ``/proc`` scan
    discovers without ever resolving a workspace. bakar always names this
    directory literally ``"runs"`` (:attr:`BuildConfig.runs_dir`), so a
    ``path`` whose final component is ``"runs"`` is treated as one
    pre-resolved root instead of being probed for ``nxp``/``ti``/``build``/
    ``build-*``/``qcom`` subdirectories.

    For each candidate root, :func:`bakar.config_resolve.resolve` is called directly
    - only the workspace path is a required input; ``workspace_config`` (the
    per-workspace ``.bakar.toml`` tier) is auto-loaded by ``resolve()``
    itself from each root's own ``resolve_workspace``, with no action needed
    here. ``user_config`` (the ``~/.config/bakar/config.toml`` tier) is NOT
    auto-loaded - pass it explicitly via this function's own ``user_config``
    parameter when the caller has one (e.g. from the CLI layer's
    ``_state._USER_CONFIG``), or every root resolves as if that tier were
    empty, silently diverging from a caller that resolves the same
    workspace with it supplied. A root whose family directory does not exist
    on disk contributes nothing and is never resolved. A root whose
    resolution raises (e.g. a malformed ``.bakar.toml``) is excluded from
    the result entirely - the same isolation a malformed launch record gets
    in :func:`live_workspace_runs` below - so one broken root cannot crash
    the whole scan.

    The resolved config gates two things: the NFS lock-ownership check runs
    BEFORE anything under the root is read - a root the gate refuses is
    excluded from ``candidates`` and reported in :attr:`RunScan.skipped` with
    the refusal reason, never silently treated as "nothing running there" -
    and it supplies every run discovered under that root with its
    family/machine metadata, since that is a property of the root, not of
    the individual run.
    """
    if path.name == "runs":
        bsp_root = path.parent.parent
        # Mirror _workspace_roots' own per-root convention: an nxp/ti root is
        # identified by its directory name and resolved against its PARENT
        # workspace with the matching family, exactly as _workspace_roots
        # builds `workspace / "nxp"` and `workspace / "ti"`. A qcom topdir is
        # `qcom/build-<distro>`, so both names identify it. Anything else
        # (a bare `build/runs` root, or a `build-*` fanout root) falls back
        # to the generic/bbsetup resolution the previous unconditional
        # assignment always used - a host-mode /proc scan has no workspace
        # in hand, so the directory name is the only signal available here.
        if bsp_root.name == "qcom" and path.parent.name.startswith("build-"):
            roots = [_qcom_root(bsp_root, path.parent.name)]
        elif bsp_root.name in ("nxp", "ti"):
            roots = [
                RunRoot(
                    bsp_root=bsp_root,
                    family=bsp_root.name,
                    resolve_workspace=bsp_root.parent,
                    resolve_family=bsp_root.name,
                )
            ]
        else:
            roots = [RunRoot(bsp_root=bsp_root, family="generic", resolve_workspace=bsp_root, resolve_family="bbsetup")]
    else:
        roots = _workspace_roots(path)

    candidates: list[RunCandidate] = []
    skipped: list[SkippedRoot] = []
    for root in roots:
        if not root.bsp_root.is_dir():
            continue
        # The distro of a qcom build is encoded in its directory name, and the
        # default would name another distro's build directory.
        spec = None
        if root.resolve_family == "qcom":
            spec = BSPSpec(distro=root.build_dir.removeprefix("build-") or None)
        try:
            cfg = resolve(
                ResolveRequest(
                    workspace=root.resolve_workspace,
                    bsp_family=root.resolve_family,
                    spec=spec,
                    user_config=user_config,
                )
            )
        except Exception as exc:  # noqa: BLE001 - one broken root's config must not crash the scan
            # Not recorded in `skipped`: that list is reserved for the NFS
            # lock-ownership gate's own refusal reasons (SkippedRoot.refusal
            # is typed as LockRefusal), and a config-resolution failure - a
            # malformed .bakar.toml, for instance - is a different failure
            # class. Logged instead so the drop is traceable rather than
            # fully silent.
            _logger.warning("skipping root %s: config resolution failed: %s", root.bsp_root, exc)
            continue
        refusal = lock_gate.lock_mutation_guard(cfg)
        if refusal is not None:
            skipped.append(SkippedRoot(root=root, refusal=refusal))
            continue
        try:
            run_dirs = sorted(root.runs_dir.iterdir())
        except OSError:
            continue
        candidates.extend(RunCandidate(run_dir=d, root=root, cfg=cfg) for d in run_dirs if d.is_dir())

    return RunScan(candidates=candidates, skipped=skipped)


def is_candidate_live(candidate: RunCandidate) -> bool:
    """Report whether ``candidate`` is a currently live build.

    The launch record parses as ``mode="host"`` and
    :func:`launch_record.is_build_running` confirms a live, cmdline-verified PGID.
    Any other recorded mode (including one naming a removed mode) is not live.
    Extracted from :func:`live_workspace_runs` so a caller in another module
    can evaluate a single candidate's liveness without going through the whole
    enumerate-and-filter pipeline.
    """
    record = launch_record.read_launch_record(candidate.run_dir)
    if record.mode == "host":
        alive, _pgid, cmdline_ok = launch_record.is_build_running(candidate.run_dir)
        return alive and cmdline_ok
    return False


def live_workspace_runs(path: Path, *, user_config: UserConfig | None = None) -> list[RunCandidate]:
    """Live-only filter over :func:`enumerate_workspace_runs`'s candidates.

    A candidate is live when its launch record parses as ``mode="host"`` and
    :func:`launch_record.is_build_running` confirms a live, cmdline-verified PGID.

    A candidate whose launch record is malformed or unreadable is excluded
    rather than raising: :func:`launch_record.read_launch_record` already degrades
    gracefully for that case (see its own docstring), so it never produces
    an entry this loop would need to special-case.

    ``user_config`` forwards verbatim to :func:`enumerate_workspace_runs` -
    see its own docstring for why this must be passed explicitly rather than
    relying on an auto-load.
    """
    return [
        candidate
        for candidate in enumerate_workspace_runs(path, user_config=user_config).candidates
        if is_candidate_live(candidate)
    ]


def correlate_host_discoveries(
    discovered: dict[Path, frozenset[int]], *, user_config: UserConfig | None = None
) -> list[RunCandidate]:
    """Correlate group 7's ``/proc``-walk discoveries to live run directories.

    ``discovered`` is :func:`proc_tree._discover_host_cookers`'s return value: a topdir
    (the directory containing ``runs/``) mapped to the cooker PID(s) matched
    there. For each topdir, this scans ``topdir / "runs"`` via
    :func:`live_workspace_runs` - the same per-run enumeration/filter group 2
    already exposes for a bare runs-directory path, not a second reader of
    the launch-record format.

    A topdir whose ``runs/`` has no live candidate underneath it - a
    launch-record write race, or a cooker started outside the normal build
    entry point - is silently dropped: :func:`live_workspace_runs` already
    returns ``[]`` for that case, so no candidate is reported and none is
    fabricated.

    ``user_config`` forwards verbatim to :func:`live_workspace_runs` (and
    from there to :func:`enumerate_workspace_runs`) - see its docstring for
    why an omitted value resolves every root as if that config tier were
    empty.
    """
    candidates: list[RunCandidate] = []
    for topdir in discovered:
        candidates.extend(live_workspace_runs(topdir / "runs", user_config=user_config))
    return candidates
