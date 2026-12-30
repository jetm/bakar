"""Field-type sets and value checks for the ``config.toml`` settings.

A leaf: :mod:`bakar.user_config` checks loaded values with it, and
:mod:`bakar.settings_edit` checks values before writing them.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from bakar import release_workspace

if TYPE_CHECKING:
    from pathlib import Path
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
    "bb_hashserve",
    "prserv_host",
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
# [build] mold_mode values; config_resolve._resolve_mold reads the same tuple.
_MOLD_MODES = ("list", "global", "baseline", "baseline-global")
# Cache directories the build takes verbatim: a relative one would resolve
# against whatever directory each tool happens to run in.
_CACHE_DIR_FIELDS = {"dl_dir", "sstate_dir", "ccache_dir"}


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


def _check_usable(field: str, value: object, path: Path) -> None:
    """Raise ValueError for a well-typed value the build cannot use.

    An empty string is left alone: the build reads it as unset.
    """
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{path}: '{field}' must be a finite number, got {value}")
    if not isinstance(value, str) or not value:
        return
    if field == "mold_mode" and value not in _MOLD_MODES:
        raise ValueError(f"{path}: '{field}' must be one of {_MOLD_MODES}, got {value!r}")
    if field in _CACHE_DIR_FIELDS and not value.startswith(("/", "${")):
        home = field == "ccache_dir" and (value == "~" or value.startswith("~/"))
        if not home:
            raise ValueError(f"{path}: '{field}' must be an absolute path or start with '${{', got {value!r}")
    if field == "build_worktree_build_dir":
        # Placeholders were checked first, so this sample render cannot fail.
        try:
            release_workspace.check_dir_name(f"'{field}' {value!r}", value.format(stem="stem", worktree="worktree"))
        except release_workspace.ReleaseRoutingError as exc:
            raise ValueError(f"{path}: {exc}") from None


def _check_string_field(field: str, value: object, path: Path) -> None:
    """Check string typing, path templates and absolute-path settings."""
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


def _check_bool_int(field: str, value: object, path: Path) -> None:
    """Check the snapshot cap, boolean and integer typing, and the non-negative and positive integers."""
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


def _check_ranges(field: str, value: object, path: Path) -> None:
    """Check the pressure, disk and systemd scope ranges."""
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
    # in _check_bool_int already raised on a non-int/bool; the isinstance narrows
    # for the type checker, these only add the range bounds.
    if field == "scope_oom_score_adjust" and isinstance(value, int) and not 0 <= value <= 1000:
        raise ValueError(f"{path}: '{field}' must be in [0, 1000] (0 disables), got {value}")
    if field in _SCOPE_WEIGHT_FIELDS and isinstance(value, int) and not 0 <= value <= 10000:
        raise ValueError(f"{path}: '{field}' must be in [0, 10000] (0 disables), got {value}")


def _check_host_and_mirror(field: str, value: object, path: Path) -> None:
    """Check the host thresholds and the download mirror path list."""
    if field in _HOST_FIELDS:
        # All five host thresholds must be a positive number. The four int
        # fields already passed the _INT_FIELDS type check in _check_bool_int, so
        # this number guard only bites for host_mem_min_gb; the positivity check
        # is shared.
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


def _check_type(field: str, value: object, path: Path) -> None:
    """Raise ValueError naming ``path`` for the first rule ``value`` breaks."""
    _check_string_field(field, value, path)
    _check_usable(field, value, path)
    _check_bool_int(field, value, path)
    _check_ranges(field, value, path)
    _check_host_and_mirror(field, value, path)
