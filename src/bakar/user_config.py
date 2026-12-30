from __future__ import annotations

import fcntl
import os
import tempfile
import tomllib
import warnings
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import tomli_w

from bakar import release_workspace, running_from_dispatch_copy, user_config_validate

# Bumped whenever a forward migration is added below. A config.toml without a
# config_version field is treated as version 0 and migrated to this version.
CURRENT_CONFIG_VERSION = 4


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
    # "not set" -> config_resolve._resolve_mold falls back to "list". The CLI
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
    # false; the effective default is resolved by config_resolve.resolve() (which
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
# keep the dataclass flat (one field per TOML key) so config_resolve.resolve()'s pick()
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
                user_config_validate._check_type(field, node[key], path)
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

    loaded = path.read_bytes()
    try:
        data = tomllib.loads(loaded.decode())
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
        _persist_migrated(path, data, loaded)
    return config


def _persist_migrated(path: Path, data: dict[str, object], loaded: bytes) -> None:
    """Write a migrated config back to ``path``, best effort.

    The migrated data is already loaded in memory, so a config the user cannot
    write (a read-only directory, a full disk) must not stop every command. It
    warns and migrates again on the next load. ``loaded`` is the content the
    migration started from: a file another process changed since then is left
    alone, because writing ``data`` would undo that change.
    """
    try:
        with settings_lock(path):
            if path.read_bytes() == loaded:
                _dump_raw(path, data)
    except OSError as exc:
        warnings.warn(
            f"{path}: could not write the migrated config ({exc}); it will be migrated again on the next load",
            stacklevel=2,
        )


@contextmanager
def settings_lock(path: Path) -> Generator[None]:
    """Hold the exclusive lock that every read-modify-write of ``path`` takes.

    Read with :func:`_load_raw` and write with :func:`_dump_raw` inside the body.
    The lock does not nest: a second ``settings_lock`` on the same file inside
    the body, including one taken by a ``settings_edit`` writer or by a
    migrating :func:`load_user_config`, waits forever.
    """
    # Lock the file a symlink points at, as _dump_raw writes it.
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    # A sidecar, never the config itself: the config is replaced by rename, which
    # would leave the lock on the old inode. It is never removed, because a waiter
    # may already hold it open.
    fd = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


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
    # The file can hold credentialed mirror URLs: mkstemp creates it 0600, which
    # a new config keeps, and an existing config's mode is set before the write.
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            if path.exists():
                os.fchmod(fd, path.stat().st_mode & 0o7777)
            tomli_w.dump(data, f)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
