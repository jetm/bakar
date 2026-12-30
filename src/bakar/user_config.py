from __future__ import annotations

import os
import tomllib
import warnings
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import tomli_w

from bakar import release_workspace, running_from_dispatch_copy

# Bumped whenever a forward migration is added below. A config.toml without a
# config_version field is treated as version 0 and migrated to this version.
CURRENT_CONFIG_VERSION = 4

_STR_FIELDS = {
    "nxp_machine",
    "nxp_distro",
    "nxp_image",
    "nxp_manifest",
    "nxp_repo_url",
    "ti_machine",
    "ti_distro",
    "ti_image",
    "ti_manifest",
    "dl_dir",
    "sstate_dir",
    "sstate_mirrors",
    "sstate_mirror_url",
    "dl_mirror_url",
    "dl_mirror_paths",
    "cache_push_target",
    "scheduler",
    "ccache_dir",
    "feed_dir",
    "buildtools_dir",
    "sccache_scheduler_url",
    "cluster_bind_host",
    "mold_mode",
    "mold_extra_excluded_pn",
    "workspaces_template",
    "dispatch_worktree_root",
    "dispatch_layer_repo_dir",
    "build_worktree_build_dir",
}
_BOOL_FIELDS = {
    "show_doctor_report",
    "show_hashes",
    "show_sstate_summary",
    "hashserv",
    "ccache_shared",
    "feed_shared",
    "psi_autocalibrate",
    "sccache_dist",
    "mold",
    "uninative",
    "cluster",
    "ccache",
    "rm_work",
    "show_baseline_drift",
    "stop_on_error",
    "scope",
    "journal",
    "capture_graph",
}
_INT_FIELDS: set[str] = {
    "stall_abort_secs",
    "stop_grace_seconds",
    "host_inotify_instances",
    "host_inotify_watches",
    "host_swappiness_max",
    "nproc",
    "parallel_make",
    "bb_number_threads",
    "scope_oom_score_adjust",
    "scope_cpu_weight",
    "scope_io_weight",
    "journal_interval",
    "dispatch_snapshot_untracked_cap_mb",
}
# Path templates and the placeholders each may use, keyed by field. Anything else
# in braces is a typo that would otherwise surface only as a KeyError at dispatch.
_TEMPLATE_PLACEHOLDERS: dict[str, tuple[str, frozenset[str]]] = {
    "workspaces_template": ("workspaces.template", frozenset({"release"})),
    "build_worktree_build_dir": ("build.worktree_build_dir", frozenset({"stem", "worktree"})),
}
# The three [build] parallelism knobs; all require a strictly positive value.
_PARALLELISM_FIELDS = {"nproc", "parallel_make", "bb_number_threads"}
_PSI_FIELDS = {"pressure_max_cpu", "pressure_max_io", "pressure_max_memory"}
# systemd scope MemoryHigh/MemoryMax fractions of physical RAM; must be in [0, 1] (0 disables).
_SCOPE_FRACTION_FIELDS = {"scope_memory_high", "scope_memory_max"}
# systemd scope weights (CPUWeight/IOWeight); 0 disables, else 1..10000.
_SCOPE_WEIGHT_FIELDS = {"scope_cpu_weight", "scope_io_weight"}
# The four [host] threshold fields; all require a strictly positive value.
_HOST_FIELDS = {
    "host_inotify_instances",
    "host_inotify_watches",
    "host_swappiness_max",
    "host_mem_min_gb",
}


@dataclass
class UserConfig:
    # [defaults.nxp]
    nxp_machine: str | None = None
    nxp_distro: str | None = None
    nxp_image: str | None = None
    nxp_manifest: str | None = None
    nxp_repo_url: str | None = None
    # [defaults.ti]
    ti_machine: str | None = None
    ti_distro: str | None = None
    ti_image: str | None = None
    ti_manifest: str | None = None
    # [build]
    show_doctor_report: bool = True
    dl_dir: str | None = None
    sstate_dir: str | None = None
    sstate_mirrors: str | None = None
    sstate_mirror_url: str | None = None
    dl_mirror_url: str | None = None
    dl_mirror_paths: str | None = None
    cache_push_target: str | None = None
    scheduler: str | None = None
    sccache_dist: bool = False
    sccache_scheduler_url: str | None = None
    # mold linker enable toggle (default off). When set the tuning stack adds the
    # meta-bakar-mold layer and inherits mold.bbclass; resolve()'s accelerator
    # tier (CLI --mold > BAKAR_MOLD env > this config value > default) reads it.
    mold: bool = False
    # Persisted mold policy (list/global/baseline/baseline-global). None means
    # "not set" -> config.py's _resolve_mold falls back to "list". The CLI
    # --mold/--mold-baseline/--mold-global flags override this when passed.
    mold_mode: str | None = None
    # Space-separated PN list appended to MOLD_EXCLUDED_PN (global/deny-list
    # scope only), for recipes discovered to break under global mold that
    # aren't already in mold.bbclass's own MOLD_EXCLUDED_PN default.
    mold_extra_excluded_pn: str | None = None
    # Host-provided uninative tarball enable toggle (default off). Only has an
    # effect on an Arch-family host in host mode with the yocto-uninative-tarball
    # package installed; see _uninative_extra_overlays for the full gate.
    uninative: bool = False
    # Address the workspace cache services (hashserv, prserv) bind to so other
    # cluster nodes can reach them. None keeps the safe localhost-only default;
    # set it to the node's cluster-reachable IP (e.g. the direct-link address)
    # to share one hashserv/prserv across the cluster.
    cluster_bind_host: str | None = None
    # Central cross-node coordination tier (Rust/PostgreSQL hashserv + prserv,
    # provisioned by `bakar setup`). When set, the build points BB_HASHSERVE /
    # PRSERV_HOST at these shared endpoints instead of the per-workspace bitbake
    # daemons, so every node reports to one hash-equivalence + PR service.
    bb_hashserve: str | None = None
    prserv_host: str | None = None
    # Explicit cluster-mode opt-in (default off). The single gating signal for the
    # cluster preflight checks (central hashserv/prserv liveness, shared-mount
    # validation); a default single-node build never probes cluster infra. Distinct
    # from bb_hashserve/prserv_host being set, which can point one node at the
    # central tier for warm-cache reads without cluster intent.
    cluster: bool = False
    # ccache enable toggle (default OFF as of the 2026-08-20 yocto-bench.py A/B
    # campaign on core-image-minimal/qemux86-64: cold-to-warm reuse raised ccache
    # hits 65% (3603/42090 -> 5939/42090) but bought only 2% wall-clock (26.7 ->
    # 26.2 min) even over local disk, and bakar's NFS-shared ccache_dir measured
    # 2.3x slower cold-build wall-clock than local disk at a comparable ~8.7% hit
    # rate. None means "not set in config.toml", distinguishable from an explicit
    # false; the effective default is resolved by config.py's resolve() (which
    # is conditional on sccache_dist), not by this field's own default alone.
    # `use_ccache` (the derived parallelism-dominant-launcher marker), not the
    # raw ccache toggle, goes False whenever sccache_dist is set (mutually
    # exclusive launchers) - the raw toggle here stays on and continues to
    # drive overlay selection. rm_work default off:
    # while bakar is in use the tuning stack strips rm_work so work dirs survive.
    ccache: bool | None = None
    rm_work: bool = False
    # Live build UI: load per-task timing baselines and color drifting tasks.
    # Default off so a fresh checkout renders no misleading drift.
    show_baseline_drift: bool = False
    pressure_max_cpu: float | None = None
    pressure_max_io: float | None = None
    pressure_max_memory: float | None = None
    disk_free_threshold_gb: float = 50.0
    # Abort the build when every running task's log has been silent this many
    # seconds (a wedged task, e.g. a deadlocked final link). 0 disables the guard.
    stall_abort_secs: int = 2700
    # `bakar stop`'s graceful SIGINT wait auto-escalates to SIGTERM->SIGKILL
    # after this many seconds. The 30s default bounds the wait so a non-
    # interactive caller (a script, or an agent driving `bakar stop` through a
    # backgrounded shell) that cannot deliver a Ctrl-C still escalates instead
    # of hanging on a wedged cooker; set to 0 to restore the unbounded wait.
    # Overridable per-invocation via `bakar stop --timeout`.
    stop_grace_seconds: int = 30
    # SIGINT the build as soon as any task fails, instead of waiting for every
    # already-running task to finish on its own (bitbake's own halt-on-failure
    # default already stops scheduling *new* tasks; this just stops bakar from
    # rendering a misleadingly-normal live view while it waits for the drain).
    stop_on_error: bool = True
    # Transient systemd scope. When True (default) `bakar build` and the live
    # `bakar bitbake` path run kas inside a `systemd-run --user
    # --scope`, so the build survives terminal/session teardown; cgroup memory
    # containment is opt-in and OFF by default (see scope_memory_* below). The
    # knobs below tune the scope's resource controls; see bakar.build_scope.
    # Parallelism (BB_NUMBER_THREADS / PARALLEL_MAKE) is intentionally NOT
    # touched by any of these.
    scope: bool = True
    # MemoryHigh (soft reclaim throttle) and MemoryMax (hard OOM ceiling) as
    # fractions of physical RAM; 0.0 (the default) OMITS the control. They are
    # OFF by default: on a host with a large zram/zswap swap MemoryMax does not
    # cap physical RAM (the cgroup compresses pages into zram, which lives in
    # RAM, instead of OOMing), so the ceiling is defeated and MemoryHigh's
    # reclaim just forces a swap-thrash that can soft-lock the box. Set a
    # 0<f<=1 fraction only on a dedicated build host where OOM-killing the build
    # to protect the host is wanted; build_scope then also sets MemorySwapMax=0
    # so the cap becomes a real RAM ceiling.
    scope_memory_high: float = 0.0
    scope_memory_max: float = 0.0
    # Positive oom_score_adjust so under global pressure the build is the OOM
    # victim and system services are protected. 0 disables the adjustment.
    scope_oom_score_adjust: int = 500
    # CPUWeight/IOWeight below the systemd default (100) keep the host
    # responsive under contention; they never slow an otherwise-idle build.
    # 0 omits the property.
    scope_cpu_weight: int = 0
    scope_io_weight: int = 0
    # Structured milestone records to the systemd journal; build output stays in
    # kas.log. See bakar.journal. journal_interval is the progress-snapshot
    # period in seconds.
    journal: bool = True
    journal_interval: int = 300
    # Post-build `bitbake -g` dependency-graph capture. On by default. Setting it
    # false (or passing `bakar build --no-capture-graph`) declines the capture
    # outright, including the cooker-idle wait that precedes it, so declining
    # costs no waiting at the end of a build.
    capture_graph: bool = True
    hashserv: bool = False
    ccache_shared: bool = False
    ccache_dir: str | None = None
    # Local package feed location. Per-workspace by default; opt into a single
    # shared feed across all workspaces via [build] feed_shared, or pin an
    # explicit path via [build] feed_dir. Unlike ccache the shared default sits
    # under the XDG *data* home, because a rendered feed is derived output that
    # is served, not a cache that can be evicted mid-serve.
    #
    # An explicit feed_dir is the path that carries a real deployment: the feed
    # grows on every build and is expensive to re-render, so it usually belongs
    # on a large volume rather than on whichever filesystem the workspace or the
    # data home happens to sit on.
    feed_shared: bool = False
    feed_dir: str | None = None
    # Persisted location of the buildtools-extended toolchain installed by
    # `bakar setup`. detect_buildtools() reads it as a fallback after the
    # BAKAR_BUILDTOOLS_DIR env var so host builds survive into a new shell.
    buildtools_dir: str | None = None
    # Per-release buildtools-extended installs, keyed by the oe-core Yocto
    # release codename (see diagnostics.resolve_oe_core_release_key). A toolchain
    # built against one Yocto release must not silently satisfy a build
    # against a different one, so this coexists with (and takes priority
    # over, when a release_key is supplied) the single flat buildtools_dir
    # above. Parsed from [build.buildtools_dirs] outside the flat _BUILD_KEYS
    # loop since it is a table, not a scalar.
    buildtools_dirs: dict[str, str] | None = None
    psi_autocalibrate: bool = False
    # Decoupled build parallelism. All optional; absent -> None -> the existing
    # NPROC-derived behavior (nproc auto-detected via os.cpu_count). nproc sets
    # the NPROC base; parallel_make overrides compile -j independently (sized to
    # a distributed-compile cluster); bb_number_threads overrides recipe
    # concurrency (sized to local RAM, parse threads follow it).
    nproc: int | None = None
    parallel_make: int | None = None
    bb_number_threads: int | None = None
    # Build-dir template for a worktree-dispatched build; may use {stem} and
    # {worktree}. None keeps the default build dir.
    build_worktree_build_dir: str | None = None
    # [workspaces] release workspace location: template may use {release};
    # [workspaces.releases] maps a release codename to an explicit path.
    workspaces_template: str | None = None
    workspaces_releases: dict[str, str] | None = None
    # [dispatch] remote worktree dispatch.
    dispatch_worktree_root: str | None = None
    # Absolute host path of the layer repositories; None keeps
    # <routed workspace>/.bakar/layers.
    dispatch_layer_repo_dir: str | None = None
    dispatch_snapshot_untracked_cap_mb: int = 50
    # [layers]
    show_hashes: bool = False
    show_sstate_summary: bool = False
    # [host] doctor thresholds; defaults equal today's hardcoded literals in
    # diagnostics.py so verdicts are byte-identical until a value is written.
    host_inotify_instances: int = 4096
    host_inotify_watches: int = 524288
    host_swappiness_max: int = 20
    host_mem_min_gb: float = 16.0
    # Schema version of the on-disk config.toml this object was loaded from.
    config_version: int = CURRENT_CONFIG_VERSION


# Maps a (section, key) pair onto a UserConfig field name. The nxp_/ti_ prefixes
# keep the dataclass flat (one field per TOML key) so config.resolve()'s pick()
# calls map one-to-one without restructuring.
_NXP_KEYS = {
    "machine": "nxp_machine",
    "distro": "nxp_distro",
    "image": "nxp_image",
    "manifest": "nxp_manifest",
    "repo_url": "nxp_repo_url",
}
_TI_KEYS = {
    "machine": "ti_machine",
    "distro": "ti_distro",
    "image": "ti_image",
    "manifest": "ti_manifest",
}
_BUILD_KEYS = {
    "show_doctor_report": "show_doctor_report",
    "dl_dir": "dl_dir",
    "sstate_dir": "sstate_dir",
    "sstate_mirrors": "sstate_mirrors",
    "sstate_mirror_url": "sstate_mirror_url",
    "dl_mirror_url": "dl_mirror_url",
    "dl_mirror_paths": "dl_mirror_paths",
    "cache_push_target": "cache_push_target",
    "scheduler": "scheduler",
    "sccache_dist": "sccache_dist",
    "sccache_scheduler_url": "sccache_scheduler_url",
    "mold": "mold",
    "mold_mode": "mold_mode",
    "mold_extra_excluded_pn": "mold_extra_excluded_pn",
    "uninative": "uninative",
    "cluster_bind_host": "cluster_bind_host",
    "bb_hashserve": "bb_hashserve",
    "prserv_host": "prserv_host",
    "cluster": "cluster",
    "ccache": "ccache",
    "rm_work": "rm_work",
    "show_baseline_drift": "show_baseline_drift",
    "pressure_max_cpu": "pressure_max_cpu",
    "pressure_max_io": "pressure_max_io",
    "pressure_max_memory": "pressure_max_memory",
    "disk_free_threshold_gb": "disk_free_threshold_gb",
    "stall_abort_secs": "stall_abort_secs",
    "stop_grace_seconds": "stop_grace_seconds",
    "stop_on_error": "stop_on_error",
    "scope": "scope",
    "journal": "journal",
    "journal_interval": "journal_interval",
    "capture_graph": "capture_graph",
    "scope_memory_high": "scope_memory_high",
    "scope_memory_max": "scope_memory_max",
    "scope_oom_score_adjust": "scope_oom_score_adjust",
    "scope_cpu_weight": "scope_cpu_weight",
    "scope_io_weight": "scope_io_weight",
    "hashserv": "hashserv",
    "ccache_shared": "ccache_shared",
    "ccache_dir": "ccache_dir",
    "feed_shared": "feed_shared",
    "feed_dir": "feed_dir",
    "buildtools_dir": "buildtools_dir",
    "psi_autocalibrate": "psi_autocalibrate",
    "nproc": "nproc",
    "parallel_make": "parallel_make",
    "bb_number_threads": "bb_number_threads",
    "worktree_build_dir": "build_worktree_build_dir",
}
_WORKSPACES_KEYS = {
    "template": "workspaces_template",
}
_DISPATCH_KEYS = {
    "worktree_root": "dispatch_worktree_root",
    "layer_repo_dir": "dispatch_layer_repo_dir",
    "snapshot_untracked_cap_mb": "dispatch_snapshot_untracked_cap_mb",
}
_LAYERS_KEYS = {
    "show_hashes": "show_hashes",
    "show_sstate_summary": "show_sstate_summary",
}
# Top-level [host] table -> host_* fields. Unlike [defaults.<family>] this is
# not family-scoped, so it parses from the document root, not under [defaults].
_HOST_KEYS = {
    "inotify_instances": "host_inotify_instances",
    "inotify_watches": "host_inotify_watches",
    "swappiness_max": "host_swappiness_max",
    "mem_min_gb": "host_mem_min_gb",
}


# One entry per config.toml table: (table path, key -> field mapping, keys that
# are read elsewhere in this module and so are known but not in the mapping).
SchemaTable = tuple[tuple[str, ...], Mapping[str, str], frozenset[str]]

USER_CONFIG_TABLES: tuple[SchemaTable, ...] = (
    (("defaults",), {}, frozenset({"nxp", "ti"})),
    (("defaults", "nxp"), _NXP_KEYS, frozenset()),
    (("defaults", "ti"), _TI_KEYS, frozenset()),
    (("build",), _BUILD_KEYS, frozenset({"buildtools_dirs"})),
    (("layers",), _LAYERS_KEYS, frozenset()),
    (("host",), _HOST_KEYS, frozenset()),
    (("workspaces",), _WORKSPACES_KEYS, frozenset({"releases"})),
    (("dispatch",), _DISPATCH_KEYS, frozenset()),
)
# Top-level names that are not tables of settings: the version stamp, and the
# [[presets]] array that preset_config reads from this same file.
_TOP_LEVEL_EXTRA = frozenset({"config_version", "presets"})


def walk_schema(
    data: Mapping[str, object],
    path: Path,
    tables: Sequence[SchemaTable],
    *,
    top_level_extra: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Walk ``data`` against ``tables`` and return the mapped ``{field: value}`` pairs.

    A known table that is present but not a table raises ``ValueError`` naming
    ``path`` and the table. An unknown key inside a known table, and an unknown
    top-level name, each emit one ``UserWarning`` naming what is recognized, and
    the load continues. Values are checked with :func:`_check_type`.
    """
    values: dict[str, Any] = {}
    for section, mapping, extra in tables:
        node: object = data
        for depth, name in enumerate(section):
            node = node.get(name) if isinstance(node, Mapping) else None
            if node is None:
                break
            if not isinstance(node, Mapping):
                label = ".".join(section[: depth + 1])
                # ValueError is the config-error contract callers catch, not TypeError.
                raise ValueError(f"{path}: section '[{label}]' must be a table, got {type(node).__name__}")  # noqa: TRY004
        if not isinstance(node, Mapping):
            continue
        label = ".".join(section)
        known = set(mapping) | extra
        for key in node:
            if key not in known:
                warnings.warn(
                    f"{path}: unknown key '{key}' in [{label}] (recognized: {', '.join(sorted(known))})",
                    UserWarning,
                    stacklevel=2,
                )
        for key, field in mapping.items():
            if key in node:
                _check_type(field, node[key], path)
                values[field] = node[key]
    top_known = {section[0] for section, _, _ in tables} | top_level_extra
    for name in data:
        if name not in top_known:
            warnings.warn(
                f"{path}: unknown top-level section '{name}' (recognized: {', '.join(sorted(top_known))})",
                UserWarning,
                stacklevel=2,
            )
    return values


def _check_placeholders(label: str, value: str, allowed: frozenset[str]) -> None:
    """Raise ValueError naming ``label`` unless ``value`` is a valid template over ``allowed``.

    The runtime applies the same check (``release_workspace.check_template``), so
    a template that loads cannot then fail every build.
    """
    try:
        release_workspace.check_template(label, value, allowed)
    except release_workspace.ReleaseRoutingError as exc:
        raise ValueError(str(exc)) from None


def _check_path_setting(field: str, value: str) -> None:
    """Raise ValueError unless a workspace or worktree-root setting is an absolute path.

    ``workspaces.template`` and the ``workspaces.releases`` entries name paths on
    this host (``~`` is expanded); ``dispatch.worktree_root`` names a path on the
    REMOTE host, so ``~`` is refused there.
    """
    try:
        if field == "workspaces_template":
            release_workspace.map_release("x", value, None)
        elif field == "dispatch_worktree_root":
            release_workspace.check_absolute_path("dispatch.worktree_root", value)
        elif field == "dispatch_layer_repo_dir":
            release_workspace.check_absolute_path("dispatch.layer_repo_dir", value)
    except release_workspace.ReleaseRoutingError as exc:
        raise ValueError(str(exc)) from None


def _check_type(field: str, value: object, path: Path) -> None:
    if field in _STR_FIELDS and not isinstance(value, str):
        raise ValueError(f"{path}: '{field}' must be a string, got {type(value).__name__}")
    if field in _TEMPLATE_PLACEHOLDERS and isinstance(value, str):
        label, allowed = _TEMPLATE_PLACEHOLDERS[field]
        try:
            _check_placeholders(label, value, allowed)
        except ValueError as exc:
            raise ValueError(f"{path}: {exc}") from None
    if field in {"workspaces_template", "dispatch_worktree_root", "dispatch_layer_repo_dir"} and isinstance(value, str):
        try:
            _check_path_setting(field, value)
        except ValueError as exc:
            raise ValueError(f"{path}: {exc}") from None
    if (
        field == "dispatch_snapshot_untracked_cap_mb"
        and isinstance(value, int)
        and not isinstance(value, bool)
        and value <= 0
    ):
        raise ValueError(f"{path}: '{field}' must be > 0, got {value}")
    # bool is a subclass of int; reject ints that are not bools explicitly.
    if field in _BOOL_FIELDS and not isinstance(value, bool):
        raise ValueError(f"{path}: '{field}' must be a boolean, got {type(value).__name__}")
    # bool is a subclass of int; test isinstance(value, bool) first to reject it.
    if field in _INT_FIELDS and (not isinstance(value, int) or isinstance(value, bool)):
        raise ValueError(f"{path}: '{field}' must be an integer, got {type(value).__name__}")
    if field == "stall_abort_secs" and isinstance(value, int) and not isinstance(value, bool) and value < 0:
        raise ValueError(f"{path}: '{field}' must be >= 0 (0 disables), got {value}")
    if field == "stop_grace_seconds" and isinstance(value, int) and not isinstance(value, bool) and value < 0:
        raise ValueError(f"{path}: '{field}' must be >= 0 (0 waits unbounded), got {value}")
    # The three parallelism knobs already passed the _INT_FIELDS bool/int guard
    # above; this only adds the strictly-positive requirement.
    if field in _PARALLELISM_FIELDS and isinstance(value, int) and not isinstance(value, bool) and value <= 0:
        raise ValueError(f"{path}: '{field}' must be > 0, got {value}")
    if field in _PSI_FIELDS:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{path}: '{field}' must be a number, got {type(value).__name__}")
        if value < 1:
            raise ValueError(f"{path}: '{field}' must be >= 1 (bitbake minimum), got {value}")
    if field == "disk_free_threshold_gb":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ValueError(f"{path}: '{field}' must be > 0, got {value}")
    if field in _SCOPE_FRACTION_FIELDS:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{path}: '{field}' must be a number, got {type(value).__name__}")
        if not 0 <= value <= 1:
            raise ValueError(f"{path}: '{field}' must be a fraction in [0, 1] (0 disables), got {value}")
    # scope_oom_score_adjust and the two weights are in _INT_FIELDS, whose guard
    # above already raised on a non-int/bool; the isinstance narrows for the type
    # checker, these only add the range bounds.
    if field == "scope_oom_score_adjust" and isinstance(value, int) and not 0 <= value <= 1000:
        raise ValueError(f"{path}: '{field}' must be in [0, 1000] (0 disables), got {value}")
    if field in _SCOPE_WEIGHT_FIELDS and isinstance(value, int) and not 0 <= value <= 10000:
        raise ValueError(f"{path}: '{field}' must be in [0, 10000] (0 disables), got {value}")
    if field in _HOST_FIELDS:
        # All five host thresholds must be a positive number. The four int
        # fields already passed the _INT_FIELDS type check above, so this number
        # guard only bites for host_mem_min_gb; the positivity check is shared.
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{path}: '{field}' must be a number, got {type(value).__name__}")
        if value <= 0:
            raise ValueError(f"{path}: '{field}' must be > 0, got {value}")
    if field == "dl_mirror_paths" and isinstance(value, str):
        entries = value.split()
        if not entries:
            raise ValueError(f"{path}: 'build.dl_mirror_paths' must list at least one absolute directory")
        for entry in entries:
            if not entry.startswith("/"):
                raise ValueError(f"{path}: 'build.dl_mirror_paths' entry {entry!r} is not an absolute path")
            if ".." in entry.split("/"):
                raise ValueError(f"{path}: 'build.dl_mirror_paths' entry {entry!r} contains a '..' component")


def _migrate_config(raw: dict[str, object], from_version: int) -> dict[str, object]:
    """Apply incremental forward migrations to a raw config dict.

    Walks one version at a time from ``from_version`` up to
    :data:`CURRENT_CONFIG_VERSION`, mutating ``raw`` in place per step, and
    stamps the resulting ``config_version`` on the returned dict. Each future
    schema bump adds one ``if migrated < N:`` block here.

    Version 0 -> 1 is the baseline: no field reshaping is needed, the migration
    only records the version, so configs predating the version field load
    cleanly.
    """
    migrated = from_version
    # Version 0 -> 1: no structural change; the field is simply stamped below.
    if migrated < 1:
        migrated = 1
    # Version 1 -> 2: the legacy [build] doctor toggle (skip doctor entirely) is
    # replaced by show_doctor_report (always run, hide the report). A user who had
    # doctor=false wanted a quiet pre-flight, which now maps to show_doctor_report=false.
    if migrated < 2:
        build = raw.get("build")
        if isinstance(build, dict) and "doctor" in build:
            if build.pop("doctor") is False:
                build["show_doctor_report"] = False
        migrated = 2
    # Version 2 -> 3: no structural change. The container_image rename that lived here
    # is moot: the 3 -> 4 step drops the key either way.
    if migrated < 3:
        migrated = 3
    # Version 3 -> 4: the kas-container path is gone, so its settings are dropped.
    # [build] container, host_mode, kas_container_image and container_image no
    # longer exist, and neither does [host] nofile_soft (the container's ulimit).
    # A [[presets]] entry loses container_image and tuning_overlay for the same
    # reason; left in place they would warn on every later load.
    if migrated < 4:
        build = raw.get("build")
        if isinstance(build, dict):
            for key in ("container", "host_mode", "kas_container_image", "container_image"):
                build.pop(key, None)
        host = raw.get("host")
        if isinstance(host, dict):
            host.pop("nofile_soft", None)
        presets = raw.get("presets")
        if isinstance(presets, list):
            for preset in presets:
                if isinstance(preset, dict):
                    for key in ("container_image", "tuning_overlay"):
                        preset.pop(key, None)
        migrated = 4
    raw["config_version"] = migrated
    return raw


def user_config_path() -> Path:
    """Return ``~/.config/bakar/config.toml`` under the current ``HOME``."""
    return Path.home() / ".config" / "bakar" / "config.toml"


def load_user_config(path: Path | None = None) -> UserConfig:
    """Load ``~/.config/bakar/config.toml`` into a :class:`UserConfig`.

    Returns an all-defaults ``UserConfig()`` when the file is absent. Raises
    ``ValueError`` (with the config path in the message) on a TOML parse error
    or a type mismatch (e.g. a string field given a non-string value).

    A config without a ``config_version`` field is treated as version 0 and
    migrated forward to :data:`CURRENT_CONFIG_VERSION`. Once it validates, the
    migrated form is written back to disk (best effort: an unwritable config
    warns and loads from the migrated data). A ``config_version`` greater than
    :data:`CURRENT_CONFIG_VERSION` raises ``ValueError`` naming the unsupported
    version. A config already at the current version is loaded unchanged.
    """
    if path is None:
        path = user_config_path()

    if not path.exists():
        return UserConfig()

    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{path}: invalid TOML: {exc}") from exc

    raw_version = data.get("config_version", 0)
    if isinstance(raw_version, bool) or not isinstance(raw_version, int):
        raise ValueError(f"{path}: 'config_version' must be an integer, got {type(raw_version).__name__}")  # noqa: TRY004
    if raw_version > CURRENT_CONFIG_VERSION:
        raise ValueError(
            f"{path}: config_version {raw_version} is newer than this bakar supports "
            f"(max {CURRENT_CONFIG_VERSION}); upgrade bakar to load it"
        )
    migrated = raw_version < CURRENT_CONFIG_VERSION
    if migrated:
        data = _migrate_config(data, raw_version)

    values = walk_schema(data, path, USER_CONFIG_TABLES, top_level_extra=_TOP_LEVEL_EXTRA)

    build_section = data.get("build", {})
    if isinstance(build_section, dict):
        dirs = build_section.get("buildtools_dirs")
        if isinstance(dirs, dict):
            for release_key, dir_value in dirs.items():
                if not isinstance(release_key, str) or not isinstance(dir_value, str):
                    raise ValueError(f"{path}: 'build.buildtools_dirs' entries must be string -> string")  # noqa: TRY004
            values["buildtools_dirs"] = dict(dirs)

    workspaces_section = data.get("workspaces", {})
    if isinstance(workspaces_section, dict) and "releases" in workspaces_section:
        releases = workspaces_section["releases"]
        if not isinstance(releases, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in releases.items()
        ):
            raise ValueError(f"{path}: 'workspaces.releases' entries must be string -> string")
        for release_key, workspace_path in releases.items():
            try:
                release_workspace.map_release(release_key, None, {release_key: workspace_path})
            except release_workspace.ReleaseRoutingError as exc:
                raise ValueError(f"{path}: {exc}") from None
        values["workspaces_releases"] = dict(releases)

    values["config_version"] = CURRENT_CONFIG_VERSION
    config = UserConfig(**values)
    if migrated and not running_from_dispatch_copy():
        # Persist only a config that validated: a file that fails validation must
        # not be left rewritten at the new version, where an older bakar would
        # refuse it as too new while the real error stays unfixed. A dispatch copy
        # never persists: the host's own bakar reads the same file and must go on
        # understanding it.
        _persist_migrated(path, data)
    return config


def _persist_migrated(path: Path, data: dict[str, object]) -> None:
    """Write a migrated config back to ``path``, best effort.

    The migrated data is already loaded in memory, so a config the user cannot
    write (a read-only directory, a full disk) must not stop every command. It
    warns and migrates again on the next load.
    """
    try:
        _dump_raw(path, data)
    except OSError as exc:
        warnings.warn(
            f"{path}: could not write the migrated config ({exc}); it will be migrated again on the next load",
            stacklevel=2,
        )


@dataclass(frozen=True)
class _SettingSpec:
    """Where a dotted setting key lives in the TOML tree and its declared type.

    ``section`` is the table path (e.g. ``("defaults", "nxp")`` or ``("build",)``),
    ``key`` is the leaf key within that table, and ``field`` is the
    :class:`UserConfig` field it loads into. ``is_bool``, ``is_int``, and
    ``is_float`` are derived from the field-type sets so the dotted-key registry
    shares one source of truth with :func:`load_user_config`.
    """

    section: tuple[str, ...]
    key: str
    field: str
    is_bool: bool
    is_int: bool
    is_float: bool = False


def _build_settings_schema() -> dict[str, _SettingSpec]:
    """Derive the dotted-key registry from the existing key mappings.

    Each ``(section, mapping)`` pair yields one dotted key per TOML key; the
    type is looked up from the mapped dataclass field's membership in
    ``_BOOL_FIELDS``. Keeping this derivation here means a new key added to a
    mapping automatically gains a dotted setting with no second edit.
    """
    schema: dict[str, _SettingSpec] = {}
    table_specs = (
        (("defaults", "nxp"), _NXP_KEYS),
        (("defaults", "ti"), _TI_KEYS),
        (("build",), _BUILD_KEYS),
        (("layers",), _LAYERS_KEYS),
        (("host",), _HOST_KEYS),
        (("workspaces",), _WORKSPACES_KEYS),
        (("dispatch",), _DISPATCH_KEYS),
    )
    for section, mapping in table_specs:
        for key, field in mapping.items():
            dotted = ".".join((*section, key))
            schema[dotted] = _SettingSpec(
                section=section,
                key=key,
                field=field,
                is_bool=field in _BOOL_FIELDS,
                is_int=field in _INT_FIELDS,
                is_float=field in _PSI_FIELDS
                or field in _SCOPE_FRACTION_FIELDS
                or field in {"disk_free_threshold_gb", "host_mem_min_gb"},
            )
    return schema


SETTINGS_SCHEMA: dict[str, _SettingSpec] = _build_settings_schema()

_TRUE_LITERALS = {"true", "1"}
_FALSE_LITERALS = {"false", "0"}


def _config_path(path: Path | None) -> Path:
    if path is None:
        return user_config_path()
    return path


def _require_known(key: str) -> _SettingSpec:
    spec = SETTINGS_SCHEMA.get(key)
    if spec is None:
        raise ValueError(f"unrecognized setting key: {key!r}")
    return spec


def _coerce(spec: _SettingSpec, raw_value: str) -> str | bool | int | float:
    if spec.is_bool:
        lowered = raw_value.strip().lower()
        if lowered in _TRUE_LITERALS:
            return True
        if lowered in _FALSE_LITERALS:
            return False
        raise ValueError(f"value for boolean key must be one of true/false/1/0, got {raw_value!r}")
    if spec.is_int:
        try:
            v = int(raw_value)
        except ValueError:
            raise ValueError(f"value for integer key {spec.key!r} must be a valid integer, got {raw_value!r}") from None
        if spec.key == "stall_abort_secs" and v < 0:
            raise ValueError(f"value for {spec.key!r} must be >= 0 (0 disables), got {v}")
        if (
            spec.key in _HOST_KEYS or spec.key in _PARALLELISM_FIELDS or spec.key == "snapshot_untracked_cap_mb"
        ) and v <= 0:
            raise ValueError(f"value for {spec.key!r} must be > 0, got {v}")
        if spec.key == "scope_oom_score_adjust" and not 0 <= v <= 1000:
            raise ValueError(f"value for {spec.key!r} must be in [0, 1000] (0 disables), got {v}")
        if spec.key in _SCOPE_WEIGHT_FIELDS and not 0 <= v <= 10000:
            raise ValueError(f"value for {spec.key!r} must be in [0, 10000] (0 disables), got {v}")
        return v
    if spec.is_float:
        try:
            v = float(raw_value)
        except ValueError:
            raise ValueError(f"value for {spec.key!r} must be a number, got {raw_value!r}") from None
        if spec.key in {"disk_free_threshold_gb", "mem_min_gb"}:
            if v <= 0:
                raise ValueError(f"value for {spec.key!r} must be > 0, got {v}")
        elif spec.key in _SCOPE_FRACTION_FIELDS:
            if not 0 <= v <= 1:
                raise ValueError(f"value for {spec.key!r} must be a fraction in [0, 1] (0 disables), got {v}")
        elif v < 1:
            raise ValueError(f"value for {spec.key!r} must be >= 1 (bitbake minimum), got {v}")
        return v
    dotted = ".".join((*spec.section, spec.key))
    for label, allowed in _TEMPLATE_PLACEHOLDERS.values():
        if label == dotted:
            _check_placeholders(label, raw_value, allowed)
    if dotted == "workspaces.template":
        _check_path_setting("workspaces_template", raw_value)
    elif dotted == "dispatch.worktree_root":
        _check_path_setting("dispatch_worktree_root", raw_value)
    elif dotted == "dispatch.layer_repo_dir":
        _check_path_setting("dispatch_layer_repo_dir", raw_value)
    return raw_value


def _checked_value(spec: _SettingSpec, raw_value: str, config_path: Path) -> str | bool | int | float:
    """Coerce ``raw_value``, then apply the loader's own rules; ``config_path`` only names the file."""
    value = _coerce(spec, raw_value)
    _check_type(spec.field, value, config_path)
    return value


def _load_raw(path: Path) -> dict[str, object]:
    if not path.exists():
        return {}
    with path.open("rb") as f:
        return tomllib.load(f)


def _dump_raw(path: Path, data: dict[str, object]) -> None:
    # Write through a symlink: replacing the link itself would turn a dotfile
    # manager's config.toml into a plain file and leave its target stale.
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Atomic write (tmp + replace): a crash mid-dump would otherwise leave a
    # truncated config.toml that breaks every command on the next load. Mirrors
    # the tmp+replace pattern used for config writes in kas.py.
    tmp = path.with_name(path.name + ".tmp")
    # Keep the file's mode: it can hold credentialed mirror URLs, so the temp
    # file is created with the final mode rather than chmod'd after the write
    # (a stale temp from a crash is removed first, since O_CREAT keeps its mode).
    tmp.unlink(missing_ok=True)
    mode = (path.stat().st_mode & 0o7777) if path.exists() else 0o666
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        if path.exists():
            os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as f:
            tomli_w.dump(data, f)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def get_setting(key: str, path: Path | None = None) -> str | bool | int | float | None:
    """Return the current value of a recognized dotted ``key``.

    Returns ``None`` when the key is recognized but absent from the config file
    (or the file does not exist). Raises ``ValueError`` for an unrecognized key.
    """
    spec = _require_known(key)
    data = _load_raw(_config_path(path))
    table: object = data
    for part in spec.section:
        if not isinstance(table, dict):
            return None
        table = table.get(part, {})
    if not isinstance(table, dict):
        return None
    value = table.get(spec.key)
    return value if isinstance(value, str | bool | int | float) else None


def set_setting(key: str, raw_value: str, path: Path | None = None) -> None:
    """Coerce and write a recognized dotted ``key`` to the config file.

    Rejects an unrecognized key with ``ValueError`` before touching the file.
    Boolean keys accept ``"true"``/``"false"``/``"1"``/``"0"`` (any other value
    raises ``ValueError``). Creates the file and parent directory if absent and
    preserves every other key already in the file.
    """
    spec = _require_known(key)
    config_path = _config_path(path)
    value = _checked_value(spec, raw_value, config_path)
    data = _load_raw(config_path)
    table: dict[str, object] = data
    for part in spec.section:
        existing = table.get(part)
        if not isinstance(existing, dict):
            existing = {}
            table[part] = existing
        table = existing
    table[spec.key] = value
    _dump_raw(config_path, data)


def unset_setting(key: str, path: Path | None = None) -> None:
    """Remove a recognized dotted ``key`` from the config file.

    Prunes any table left empty by the removal. Rejects an unrecognized key with
    ``ValueError``. A no-op (no write) when the key or its containing tables are
    already absent.
    """
    spec = _require_known(key)
    config_path = _config_path(path)
    if not config_path.exists():
        return
    data = _load_raw(config_path)

    # Walk to the leaf table, recording the chain so emptied tables can be
    # pruned bottom-up after the removal.
    chain: list[tuple[dict[str, object], str]] = []
    table: object = data
    for part in spec.section:
        if not isinstance(table, dict) or not isinstance(table.get(part), dict):
            return
        chain.append((table, part))
        table = table[part]

    if not isinstance(table, dict) or spec.key not in table:
        return
    del table[spec.key]

    for parent, part in reversed(chain):
        child = parent.get(part)
        if isinstance(child, dict) and not child:
            del parent[part]

    _dump_raw(config_path, data)


def apply_settings(
    sets: Mapping[str, str],
    unsets: Iterable[str] = (),
    path: Path | None = None,
) -> None:
    """Validate every change, then apply all of them with one atomic write.

    Every key and value is checked before the file is read, so a bad entry
    raises ``ValueError`` with the file untouched. A key in both ``sets`` and
    ``unsets`` is rejected. Both empty: returns without creating the file.
    """
    unset_keys = list(unsets)
    if not sets and not unset_keys:
        return
    config_path = _config_path(path)
    set_specs = [(spec := _require_known(key), _checked_value(spec, raw, config_path)) for key, raw in sets.items()]
    unset_specs = [_require_known(key) for key in unset_keys]
    overlap = sorted(set(sets) & set(unset_keys))
    if overlap:
        raise ValueError(f"setting key appears in both sets and unsets: {overlap[0]!r}")

    if not sets and not config_path.exists():
        return
    data = _load_raw(config_path)

    for spec, value in set_specs:
        table: dict[str, object] = data
        for part in spec.section:
            existing = table.get(part)
            if not isinstance(existing, dict):
                existing = {}
                table[part] = existing
            table = existing
        table[spec.key] = value

    for spec in unset_specs:
        chain: list[tuple[dict[str, object], str]] = []
        node: object = data
        for part in spec.section:
            if not isinstance(node, dict) or not isinstance(node.get(part), dict):
                break
            chain.append((node, part))
            node = node[part]
        else:
            if isinstance(node, dict) and spec.key in node:
                del node[spec.key]
                for parent, part in reversed(chain):
                    child = parent.get(part)
                    if isinstance(child, dict) and not child:
                        del parent[part]

    _dump_raw(config_path, data)


def set_buildtools_dir_for_release(release_key: str, value: str, path: Path | None = None) -> None:
    """Persist one release's buildtools dir under [build.buildtools_dirs].

    Preserves every other release's entry already recorded there, unlike
    set_setting (which targets scalar [build] keys and would clobber the
    whole table if pointed at it).
    """
    config_path = _config_path(path)
    data = _load_raw(config_path)
    build = data.get("build")
    if not isinstance(build, dict):
        build = {}
        data["build"] = build
    dirs = build.get("buildtools_dirs")
    if not isinstance(dirs, dict):
        dirs = {}
        build["buildtools_dirs"] = dirs
    dirs[release_key] = value
    _dump_raw(config_path, data)


def list_settings(path: Path | None = None) -> dict[str, str | bool | int | float | None]:
    """Return every recognized key mapped to its current value or ``None``.

    Keys absent from the file (or when no file exists) map to ``None``. Order
    follows :data:`SETTINGS_SCHEMA` insertion order.
    """
    return {key: get_setting(key, path) for key in SETTINGS_SCHEMA}
