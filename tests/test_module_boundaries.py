"""Executable inventory of the module boundaries this repository relies on.

Six kinds of fact live here, and each is asserted rather than documented so a
later extraction that violates it fails instead of drifting quietly.

The first is a security invariant: ``_resolve_roots`` is the only sanctioned
producer of the ``permitted`` allowlist that ``_resolve_needed`` consumes, so
the two must stay in one module. Split them across a boundary and a third
caller could hand ``_resolve_needed`` an allowlist nothing canonicalised.

The second is the set of names ``bakar.diagnostics`` still exposes, and the
two ``RELOCATED_*`` lists that record names deliberately NOT re-exported from
the module a symbol left. Those lists start empty and are extended - as data,
never as logic - by each extraction. ``BUILD_RE_EXPORTED_NAMES`` records the
inverse for ``bakar.commands.build``: names that moved but must stay reachable
through it, because callers and tests still read them there.

The third is the guard the two lists depend on: patching an absent attribute
must raise. If any patch form this repository uses tolerated a missing name, a
stale ``monkeypatch``/``mock.patch`` left behind on a moved symbol would
install a mock nothing reads and the test around it would pass while testing
nothing.

The fourth is the governance contract with ``.arch-rules.toml``: every module
an extraction created must be matched by some group, and every declared group
must still match a file. Both halves fail open rather than loud - an unmatched
module and a group whose paths match nothing each leave the fitness check
reporting "no violations" over something it never examined.

The fifth is that each extracted module imports standalone in a fresh
interpreter. The rest of the suite imports these modules into one already
populated ``sys.modules``, which is exactly the condition under which an
import cycle does not fire; the CLI reaches them through ``cli.py``'s
registration path instead. Only an interpreter that imports one of them FIRST
observes the module-level import order an extraction actually changed.

The sixth is that ``bakar.diagnostics`` still DEFINES all 48 ``check_*``
functions. Only helpers were extracted, so the check surface `bakar doctor`
walks is meant to be untouched - and that claim is what makes a doctor run
against a real workspace unnecessary as evidence. The pinned set below was
taken by diffing the sorted ``^def check_`` lists of ``diagnostics.py`` at
``e62f601`` (the pre-split commit) and at the end of the split: 48 names on
both sides, no difference.
"""

from __future__ import annotations

import ast
import inspect
import subprocess
import sys
import tomllib
from importlib import import_module
from pathlib import Path, PurePosixPath
from typing import get_type_hints
from unittest import mock

import pytest

from bakar import diagnostics
from bakar.bsp_model import get_model
from bakar.elfscan import _resolve_needed, _resolve_roots

pytestmark = pytest.mark.unit

# Names that have MOVED off ``bakar.diagnostics`` and must not be re-exported
# from it. Each entry is a ``(module_path, symbol_name)`` pair. Extend this
# list - not the test body - when an extraction removes a name.
RELOCATED_SYMBOLS: list[tuple[str, str]] = [
    ("bakar.diagnostics", "_NFS_BOUNDED_LOOKUP_OPTS"),
    ("bakar.diagnostics", "_NFS_LOW_ACTIMEO_SECONDS"),
    ("bakar.diagnostics", "_NFS_ACTIMEO_OPTS"),
    ("bakar.diagnostics", "_BUILDTOOLS_ENV_SCRIPT_GLOB"),
    ("bakar.diagnostics", "load_user_config"),
    ("bakar.diagnostics", "_format_capacity"),
    ("bakar.diagnostics", "_query_sccache_daemon"),
    ("bakar.diagnostics", "_probe_host_uds_daemon"),
    ("bakar.diagnostics", "_DYNAMIC_HEADER"),
    ("bakar.diagnostics", "_READER_ENV"),
    ("bakar.diagnostics", "_GLIBC_NODE_RE"),
    ("bakar.diagnostics", "_ELF_NEEDED_RE"),
    ("bakar.diagnostics", "_ELF_RUNPATH_RE"),
    ("bakar.diagnostics", "_required_glibc_nodes"),
    ("bakar.diagnostics", "_LD_CONF_MAX_DEPTH"),
    ("bakar.diagnostics", "_LD_SO_CONF"),
    ("bakar.diagnostics", "_ld_so_conf_dirs"),
    ("bakar.diagnostics", "_unique"),
    ("bakar.diagnostics", "_HOST_LIB_DIRS"),
    ("bakar.diagnostics", "_LEAK_REPORT_LIMIT"),
    ("bakar.diagnostics", "_CONTROL_RE"),
    ("bakar.diagnostics", "_ARTIFACT_TEXT_LIMIT"),
    ("bakar.diagnostics", "_ELISION"),
    ("bakar.diagnostics", "_ENTRY_SEPARATOR"),
    ("bakar.diagnostics", "_NativeLeak"),
    ("bakar.diagnostics", "_ElfInfo"),
    ("bakar.diagnostics", "_is_elf"),
    ("bakar.diagnostics", "_read_elf"),
    ("bakar.diagnostics", "_runpath_dirs"),
    ("bakar.diagnostics", "_normalized"),
    ("bakar.diagnostics", "_lexically_within"),
    ("bakar.diagnostics", "_resolve_roots"),
    ("bakar.diagnostics", "_resolve_needed"),
    ("bakar.diagnostics", "_within_any"),
    ("bakar.diagnostics", "_nodes_above"),
    ("bakar.diagnostics", "_producing_recipe"),
    ("bakar.diagnostics", "_HOST_ELF_MACHINE"),
    ("bakar.diagnostics", "_HOST_ELF_OSABI"),
    ("bakar.diagnostics", "_UNCHECKED_PROVIDED"),
    ("bakar.diagnostics", "_UNCHECKED_FOREIGN"),
    ("bakar.diagnostics", "_UNCHECKED_NO_GLIBC"),
    ("bakar.diagnostics", "_host_platform_elf"),
    ("bakar.diagnostics", "_Unclassified"),
    ("bakar.diagnostics", "_unchecked_reason"),
    # Dropped as surplus: each had no production importer and no reader left in
    # ``diagnostics``, so a stub aimed at the origin would have reached nothing
    # while reading as though it had taken.
    ("bakar.diagnostics", "_VERNEED_HEADER"),
    ("bakar.diagnostics", "ClusterCapacity"),
    ("bakar.diagnostics", "_parse_cluster_status"),
    ("bakar.diagnostics", "_build_daemon_report_from_stats"),
    # The probes took the last module-level reader of build_stop with them, so
    # diagnostics dropped the binding. Pinned because a re-export would silently
    # revive the stale patch path: a bakar.diagnostics spelling would start
    # resolving again while intercepting nothing.
    ("bakar.diagnostics", "build_stop"),
]

# Same contract, for names that have moved off ``bakar.commands.build``. Not
# empty any more: the post-review pass dropped two names from that module's
# re-export block, and a drop without a pin is exactly the surplus re-export it
# removed, free to come back unopposed.
RELOCATED_BUILD_SYMBOLS: list[tuple[str, str]] = [
    # Re-exported for a build_mod attribute access that never existed; its
    # re-export and the assertion pinning it landed in the same commit.
    ("bakar.commands.build", "_CVE_REPORT_TARGET"),
    # Retained so build_mod.subprocess resolved for three sbom patch sites. They
    # patch _post_build.subprocess now - the module that actually calls it.
    ("bakar.commands.build", "subprocess"),
    # Moved to ``_build_dispatch``, or read only by what moved. ``build()`` reads
    # them through that module object, so a patch left here must raise.
    *(
        ("bakar.commands.build", name)
        for name in (
            "_NO_ROUTING_MSG",
            "_dispatch_user_config",
            "_refuse_release_workspace_mirror",
            "_same_path",
            "_detach_hint_lines",
            "_dispatch_meta_avocado",
            "_layer_of_on_entry",
            "_dispatch_layer",
            "layer_repo_of",
            "meta_avocado_checkout",
            "meta_avocado_worktree",
        )
    ),
]

# The INVERSE contract: names that moved off ``bakar.commands.build`` but must
# stay reachable through it. Tests reach them as module attributes
# (``build_mod._CveRequest``) and ``_finish_build``/``build()`` still read them
# as bare names, so dropping the re-export breaks callers rather than tidying
# the surface. Extend this list - not the test body - when a move keeps a name.
#
# A name meeting NEITHER criterion does not belong here. ``_CVE_REPORT_TARGET``
# was listed once: its re-export and this pin landed in the same commit, so the
# pin was the only thing keeping it alive and could never have failed for the
# reason this test gives.
BUILD_RE_EXPORTED_NAMES: tuple[str, ...] = (
    "_CveRequest",
    "_resolve_cve_request",
    "_generate_cve_report",
    "_SbomRequest",
    "_resolve_sbom_request",
    "_filter_image_sbom",
    "_FeedRequest",
    "_resolve_feed_request",
    "_sync_feed",
    # The flavor dispatchers and the two frozen contexts they read, moved to
    # ``bakar.commands._build_flavors``. ``build()`` calls every one as a bare
    # name and tests patch ``build_mod._run_single_preset_release`` to count
    # dispatches, so the origin path has to keep resolving.
    "_preset_completer",
    "_BbsetupCtx",
    "_run_bbsetup_build",
    "_BuildCtx",
    "_run_byo_build",
    "_run_manifest_build",
    "_is_multi_release",
    "_run_single_preset_release",
    # Not moved symbols but module objects the cve/qcom/layers tests patch
    # THROUGH ``bakar.commands.build`` to reach the step modules. ``subprocess``
    # is deliberately NOT here: the sbom tests now patch it through
    # ``_post_build``, the module that actually calls it.
    "step_kas",
    "step_override",
    "step_qcom_build",
)

# Names that moved off ``bakar.build_stop`` (or were removed with the container
# runtime support) and must NOT reappear on it; a re-export would revive stale
# ``build_stop.<name>`` patches that install a mock nothing reads.
RELOCATED_STOP_SYMBOLS: list[tuple[str, str]] = [
    ("bakar.build_stop", name)
    for name in (
        "_run_runtime",
        "_container_gone",
        "_container_id",
        "_sigint_bitbake_in_container",
        "_container_liveness",
        "_escalate_container",
        "_RuntimeResult",
        "discover_running_containers",
        "discover_running_containers_or_warn",
        "dedup_container_candidates",
        "ContainerCandidate",
        "run_id_label",
        "_detect_runtime",
        "_RUNTIME_QUERY_TIMEOUT_S",
        "_RUN_ID_LABEL_KEY",
        "_CONTAINER_GONE_MARKERS",
        "subprocess",
        "read_lock_pid",
        "_read_bitbake_server_pid",
        "pid_alive",
        "_bitbake_server_alive",
        "_pgid_alive",
        "_ScopedProcs",
        "_all_pids",
        "_proc_cmdline",
        "_proc_ppid",
        "_ProcView",
        "_LIVE_PROC_VIEW",
        "_PROC_ROOT",
        "_COOKER_ARGV_FILES",
        "_collect_build_pids",
        "_discover_host_cookers",
        "_kill_pid",
        "_killpg",
        "_host_build_alive",
        "_bitbake_server_pid_verified",
        # The workspace-wide discovery section, moved whole to
        # ``bakar.run_discovery`` together with what only it used.
        "_logger",
        "RunRoot",
        "SkippedRoot",
        "RunCandidate",
        "RunScan",
        "_workspace_roots",
        "enumerate_workspace_runs",
        "is_candidate_live",
        "live_workspace_runs",
        "correlate_host_discoveries",
        "dedup_across_sources",
        "_container_id_status",
        "detect_runtime",
        "resolve",
        "ResolveRequest",
        # The launch record, moved to ``bakar.launch_record``. ``stop_run`` still
        # reads it, through the module, so a patch has one place to go.
        "_PID_FILENAME",
        "_META_FILENAME",
        "_PID_MAX",
        "_HOST_MODE",
        "_UNKNOWN_MODE",
        "_LEADER_KAS",
        "_LEADER_BITBAKE",
        "write_pid",
        "remove_pid",
        "LaunchRecord",
        "write_launch_record",
        "read_launch_record",
        "_read_lenient",
        "_parse_meta",
        "unreadable_launch_files",
        "is_build_running",
        "_leader_matches",
        # The lock gate, moved to ``bakar.lock_gate`` and read the same way.
        "console",
        "_say",
        "_STALE_BITBAKE_FILES",
        "_LOCK_MARKER_FILENAME",
        "LockRefusal",
        "manual_clear_hint",
        "_say_stop_refusal",
        "LockClearOutcome",
        "lock_marker_path",
        "read_marker",
        "read_marker_owner",
        "lock_mutation_guard",
        "_clean_stale_bitbake_files",
        "_report_stale_cleanup",
        "_verify_clean",
    )
]

# The INVERSE contract for ``bakar.build_stop``: names that stay reachable
# through it. ``_ALIVE``/``_DEAD``/``_ERROR`` are read bare by ``_graceful_wait``
# and ``stop_run``. Nothing from ``launch_record`` or ``lock_gate`` belongs here:
# ``build_stop`` reads both through the module.
STOP_RE_EXPORTED_NAMES: tuple[str, ...] = (
    "_ALIVE",
    "_DEAD",
    "_ERROR",
)

# Names that moved off ``bakar.steps.remote_dispatch``. It reads them through the
# ``dispatch_*`` module objects, so none may reappear on it: a stale patch there
# would leave a test running real ssh. ``subprocess`` cannot be pinned (the rsync
# and preflight calls stayed), so tests replace it in every module that uses it.
RELOCATED_DISPATCH_SYMBOLS: list[tuple[str, str]] = [
    ("bakar.steps.remote_dispatch", name)
    for name in (
        # dispatch_ssh
        "console",
        "_STREAM_POLL_SECONDS",
        "_STREAM_CHUNK_BYTES",
        "_echo",
        "SSH_BOUND_OPTS",
        "PROBE_TIMEOUT_SECONDS",
        "_ssh_argv",
        "_unreachable",
        "CaptureTimedOut",
        "decode_partial",
        "_ssh_bash_capture",
        "stream_bash_script",
        "_ssh_bash_popen",
        "_silence_stdout",
        "stdout_reader_gone",
        # dispatch_script
        "_NO_UNIT_MARKER",
        "_NO_UNIT_EXIT",
        "_DISPATCH_UNIT_NAME_RE",
        "_DISPATCH_LOG_DIR_EXPR",
        "remote_log_expr",
        "dispatch_unit_name",
        "RemoteScriptSpec",
        "_guarded_bakar_command",
        "build_query_script",
        "build_remote_script",
        # dispatch_follow
        "_RUN_ID_RE",
        "_RUN_DIR_NAME_RE",
        "_DISPATCH_START_RE",
        "_DISPATCH_UNIT_RE",
        "_DISPATCH_LOG_RE",
        "_DISPATCH_RC_RE",
        "_DISPATCH_WARN_RE",
        "_NO_UNIT_REFUSED_EXIT",
        "_DISPATCH_NO_UNIT_RE",
        "_DISPATCH_LOST_RE",
        "_FOLLOW_POLL_SECONDS",
        "_FOLLOW_SENTINEL_GRACE_SECONDS",
        "_FOLLOW_DRAIN_SECONDS",
        "_FOLLOW_LIVENESS_MISSES",
        "_FOLLOW_LOST_RC",
        "_DISPATCH_LOST_EXIT",
        "_DISPATCH_LOG_PATH_RE",
        "_first_match",
        "_last_match",
        "build_follow_script",
        "_follow_remote_log",
        "_StreamState",
        "_stream_state",
        "_print_refused_announcement",
        "_stream_remote_build",
        "RunLookupFailed",
        "_discover_newest_run_id",
        "_surface_run_id",
        "_DETACH_POLL_SECONDS",
        "_DETACH_POLL_BUDGET_SECONDS",
        "_DETACH_CAPTURE_TIMEOUT_SECONDS",
        "_DETACH_UNCONFIRMED_EXIT",
        "DetachedPoll",
        "_ssh_failure",
        "_poll_detached_status",
        "_report_detached",
        "run_remote_build",
        # dispatch_stop
        "_running_dispatch_units",
        "_stop_request_lines",
        "build_stop_units_script",
        "stop_remote_dispatch",
    )
]

# Names that moved from ``commands.status`` to ``commands._remote_query``. A
# patch of ``_preflight`` left on ``status`` would run real ssh.
RELOCATED_QUERY_SYMBOLS: list[tuple[str, str]] = [
    ("bakar.commands.status", name)
    for name in (
        "SSH_TRANSPORT_FAILURE",
        "REMOTE_STATUS_TIMEOUT",
        "EXIT_REFUSED",
        "_PROBE_SCRIPT",
        "_report_transport",
        "_preflight",
        "_version_base",
        "_check_remote_version",
        "_fill_host",
        "_status_record",
        "_unusable_record",
        "_typed_global_flags",
        "run_on_host",
        "stream_on_host",
    )
]

# Names that moved off ``bakar.steps.kas_build``. It reads them through the
# ``kas_env``, ``kas_artifacts``, ``kas_yaml`` and ``kas_dryrun`` module objects, so
# none may reappear on it: a stale patch there would let a test source a real
# toolchain, start a daemon or run a real ``kas dump``. The last group are imports
# only the moved code read, which tests patched or imported there.
RELOCATED_KAS_SYMBOLS: list[tuple[str, str]] = [
    ("bakar.steps.kas_build", name)
    for name in (
        # kas_env
        "BuildtoolsMissingError",
        "BitbakeBinMissingError",
        "_capture_sourced_env",
        "_provision_buildtools",
        "_apply_host_env",
        "_build_env",
        # kas_artifacts
        "_find_oe_eventlog",
        "copy_oe_eventlog_to_run_dir",
        "NativeRunSummary",
        "_load_events_artifact",
        "_capture_native_ledger",
        "_write_native_record",
        "persist_run_artifacts",
        # kas_yaml
        "_setup_meta_avocado_build_dir",
        "_pinned_checkout",
        "_write_meta_avocado_wrapper",
        "_REUSE_OVERLAY_YAML",
        "_PIN_YAML",
        "_write_meta_avocado_pin",
        "_write_layer_wrapper",
        "_write_layer_pin",
        "_repo_policy",
        "_main_file_pins",
        "_write_reuse_overlay",
        "_apply_reuse_states",
        "_classify_layer",
        "_layer_refusal",
        "_layer_reuse_entry",
        "_dump_layer_entry",
        "_BAKAR_OWNED_PREFIXES",
        "_FILTERED_ENTRY_YAML",
        "_entry_without_bakar_sections",
        "_strip_branch_from_dump",
        "_run_kas_dump",
        "_resolve_user_yaml",
        "regenerate_yaml",
        "_build_kas_arg",
        # kas_dryrun
        "KasBuildArgs",
        "_friendly_overlay_path",
        "friendly_overlay_lines",
        "dry_run_preview_lines",
        "_dry_run_kas_arg",
        "_shell_export_lines",
        "_sync_step_lines",
        "generate_dry_run_script",
        # imports that left with them
        "BUILD_ENV_PREFIXES",
        "detect_buildtools",
        "prserv",
        "sccache_server",
        "GENERATED_BUILD_YAML",
        "kas_pins",
        "layer_repo_of",
        "write_yaml",
        "materialize_cache_classify_layer",
        "materialize_host_layer",
        "materialize_layer",
        "materialize_overlay",
        "materialize_sccache_layer",
    )
]

# Names that moved off ``bakar.commands._helpers``. Nothing there re-exports them:
# a stale patch of a removal helper would let a test run a real delete. The last
# group are imports only the moved code read.
RELOCATED_HELPER_SYMBOLS: list[tuple[str, str]] = [
    ("bakar.commands._helpers", name)
    for name in (
        # _tree_removal
        "_print_leftover",
        "_remove_tree_report",
        "_TRASH_PREFIX",
        "_TRASH_RE",
        "_restore_trash",
        "_remove_trees_or_exit",
        "_remove_tree_or_exit",
        "_sweep_dead_trash",
        "_refuse_if_build_live",
        "_print_gate_refusal",
        "_clean_build_dir",
        # _run_roots
        "RunFamily",
        "candidate_runs_dirs",
        "resolve_run_config",
        "_find_run",
        "registered_run_dir",
        "registered_run_root",
        "registered_run_entry",
        "_run_started_epoch",
        # _global_flags
        "global_output_mode_override",
        "apply_sccache_overrides",
        "global_no_scope",
        "global_sccache_scheduler",
        "global_sccache_dist_override",
        "apply_scope_override",
        "apply_mold_overrides",
        # imports that left with them
        "os",
        "re",
        "neutralize",
        "detach_records",
        "is_bbsetup_workspace",
        "run_id_epoch",
    )
]

# Names that moved off ``bakar.commands._helpers`` into ``_doctor_gate``. Commands
# read them as ``_doctor_gate.name``, so a stale patch raises instead of letting a
# test run the real host checks.
RELOCATED_DOCTOR_GATE_SYMBOLS: list[tuple[str, str]] = [
    *(
        ("bakar.commands._helpers", name)
        for name in (
            "_PASS_NOTE_MIN_CHARS",
            "_print_diagnosis",
            "_run_doctor_gate",
            "_AFTER_CLEAN_CHECKS",
            "_refuse_clean_if_blocked",
            "_print_layer_hashes",
            "_SstateRender",
            "_render_sstate_lines",
            "_print_sstate_summary",
            # imports that left with them
            "typer",
            "Table",
            "CheckEvent",
            "CheckResult",
            "Severity",
            "Status",
            "any_blocking_failure",
            "blocking_failures",
            "doctor_failure_text",
            "group_results",
            "markup_safe",
            "run_all",
            "collect_layer_hashes",
        )
    ),
    # Former by-name importers.
    ("bakar.commands._build_common", "_print_sstate_summary"),
    ("bakar.commands._build_flavors", "_print_layer_hashes"),
    ("bakar.commands._build_flavors", "_refuse_clean_if_blocked"),
    ("bakar.commands._build_flavors", "_run_doctor_gate"),
    ("bakar.commands.build", "_refuse_clean_if_blocked"),
    ("bakar.commands.doctor", "_print_diagnosis"),
    ("bakar.commands.layers", "_print_layer_hashes"),
    ("bakar.commands.report", "_print_layer_hashes"),
    ("bakar.commands.report", "_render_sstate_lines"),
    ("bakar.commands.report", "_SstateRender"),
    ("bakar.commands.sync", "_print_layer_hashes"),
    ("bakar.commands.sync", "_refuse_clean_if_blocked"),
    ("bakar.commands.sync", "_run_doctor_gate"),
]

# Names that moved off ``bakar.commands.clean_cache``, the command that deletes
# data. It reads them through ``_cache_prune``, ``_cache_reset`` and the modules split
# out of that, so a stale patch raises instead of letting a test scan the host or
# delete for real.
RELOCATED_CLEAN_CACHE_SYMBOLS: list[tuple[str, str]] = [
    ("bakar.commands.clean_cache", name)
    for name in (
        # _cache_prune
        "_atime_tracked",
        "_DAEMON_STATE_DIR",
        "_AGING_STATE_SUBDIRS",
        "_is_daemon_state_dir",
        "_scan_stale_files",
        "_ccache_size_kib",
        "_CCACHE_EVICT_TIMEOUT",
        "_ccache_evict",
        "_delete_stale",
        "_staging_dir",
        "_stage_and_delete",
        "_still_stale",
        # _cache_reset and its guards, wipe and cluster modules
        "_DIST_VERIFY_RETRIES",
        "_DIST_VERIFY_INTERVAL",
        "_log",
        "_bitbake_build_running",
        "_verify_distribution",
        "_resolve_build_dirs",
        "_remove_child",
        "_empty_dir_in_place",
        "_link_desc",
        "_is_reset_workspace_root",
        "_reset_workspace_from_cwd",
        "_refused_wipe_target",
        "_lacks_bitbake_conf",
        "_sstate_setting",
        "_build_dir_setting",
        "_full_reset_refusal",
        "_wipe_local_dir",
        "_run_full_reset",
        # imports that left with them
        "_state",
        "errno",
        "os",
        "stat",
        "subprocess",
        "parallel_apply",
        "require_ssh_host",
        "_find_workspace_from_cwd",
        "_is_workspace_root",
        "_mount_entry_in",
        "_parse_dist_status_servers",
        "_print_leftover",
        "_remote_reset_cmd",
        "_remove_tree_report",
        "_reset_dist_server_cmd",
        "_resolve_secondaries",
        "_sccache_client_cache_dirs",
        "_sweep_dead_trash",
        "_with_residue",
        "markup_safe",
        "shared_ccache_dir",
    )
]

# Names that moved off ``bakar.commands._feed_refresh`` into the feed family. It
# reads them as ``feed_refresh.name`` and ``feed_refresh_recipes.name``, so a stale
# patch raises instead of letting a test run createrepo or scan for live builds.
RELOCATED_FEED_REFRESH_SYMBOLS: list[tuple[str, str]] = [
    ("bakar.commands._feed_refresh", name)
    for name in (
        # feed_refresh
        "LOCK_SUFFIX",
        "_ASIDE_PREFIX",
        "_NOT_A_CHANNEL",
        "_held_locks",
        "RefreshRefusedError",
        "lock_path",
        "refresh_lock",
        "check_stage_root",
        "check_no_mirror_markers",
        "check_no_live_build",
        "check_guards",
        "preflight_results",
        "RefreshFailedError",
        "RefreshRequest",
        "RefreshResult",
        "check_typed_pair",
        "resolve_publish_pair",
        "_createrepo",
        "make_repos_self_contained",
        "_prune_empty_parents",
        "_wipe",
        "_sibling",
        "_swap_in",
        "_swap_all",
        "_set_aside_trees",
        "_restore_interrupted_swap",
        "publish_delta",
        # feed_refresh_recipes
        "_LAYER_DIRS",
        "RecipeLocation",
        "_is_pruned",
        "_git_toplevel",
        "_bblayers_layers",
        "_convention_layers",
        "find_recipes",
        "_recipe_in_layer",
        "_read_pkgdata",
        "RecipePkgdata",
        "split_multiconfig",
        "recipe_tmpdir",
        "read_recipe_pkgdata",
        "_srcrev_of",
        "_VersionKey",
        "_version_key",
        "rpm_files",
        "pin_recipe_rpms",
        "_rpm_snapshot",
        "stale_map_message",
        "target_slug",
        # imports that left with them
        "errno",
        "fcntl",
        "re",
        "shutil",
        "subprocess",
        "tempfile",
        "feed_preflight",
        "run_discovery",
        "run_git",
        "_bblayers_bodies",
    )
]

# Names that moved off ``bakar.mounts``. The readers use ``bounded_probe.name`` and
# ``cache_mounts.name``, so a stale patch raises instead of letting a test probe
# the machine's real mounts. The second group pins the ``mounts`` handle itself
# off the modules that no longer read anything through it.
RELOCATED_MOUNTS_SYMBOLS: list[tuple[str, str]] = [
    *(
        ("bakar.mounts", name)
        for name in (
            # bounded_probe
            "CACHE_PROBE_DEADLINE_S",
            "_ENOENT_TEXT",
            "_POLL_DELAY_MIN_S",
            "_POLL_DELAY_MAX_S",
            "_lexical_normalize",
            "_run_bounded",
            "_resolve_bounded",
            "_resolve_one_bounded",
            "CacheMountState",
            "probe_statfs",
            "probe_free_bytes",
            "_parse_free_bytes",
            "list_regular_files",
            # cache_mounts
            "CacheMountStatus",
            "CACHE_MOUNT_REMEDIATION_HINT",
            "cache_mount_server",
            "cache_mount_state_detail",
            "cache_mount_blocking_detail",
            "assess_cache_mounts",
            # imports that left with them
            "os",
            "shutil",
            "subprocess",
            "tempfile",
            "threading",
            "time",
        )
    ),
    *(
        (module_path, "mounts")
        for module_path in (
            "bakar.central_service",
            "bakar.config",
            "bakar.host_snapshot",
            "bakar.steps.hub_mount",
            "bakar.steps.kas_build",
        )
    ),
]

# Names that moved off ``bakar.bsp_detect``. It reads what it still needs as
# ``worktree.name``, so a stale patch raises. ``git_stdout`` matters most: a spy
# left here would see no call, and the no-network test would pass without looking.
RELOCATED_BSP_DETECT_SYMBOLS: list[tuple[str, str]] = [
    ("bakar.bsp_detect", name)
    for name in (
        # worktree
        "_META_AVOCADO",
        "_origin_repo_name",
        "_origin_vetoes",
        "LinkedWorktree",
        "_BARE_MAIN_CHECKOUT_NAMES",
        "linked_worktree_common_dir",
        "linked_worktree_at",
        "linked_worktree_of",
        "meta_avocado_worktree",
        "meta_avocado_checkout",
        # kas_wrapper
        "_own_repo_pin_block",
        "meta_avocado_wrapper_text",
        "meta_avocado_pin_text",
        "_layer_entry_rel",
        "LAYER_CHECKOUT_REPO",
        "_PLAIN_YAML_KEY_RE",
        "_YAML_RESERVED_WORDS",
        "_yaml_key",
        "_layer_pin_block",
        "_layer_include_repo",
        "layer_wrapper_text",
        "layer_probe_wrapper_text",
        "layer_pin_text",
        # imports that left with them
        "git_stdout",
        "re",
    )
]

# Names that moved off ``bakar.steps.kas_lock``. It reads them as
# ``lock_marker.name``, so a stale patch raises instead of leaving a test to run
# the real marker protocol.
RELOCATED_LOCK_MARKER_SYMBOLS: list[tuple[str, str]] = [
    ("bakar.steps.kas_lock", name)
    for name in (
        "LockHeldByPeerError",
        "LockUnattributableError",
        "LockMarkerUnsupportedError",
        "LockMarkerOutcomeUnknownError",
        "LockMarkerFileError",
        "_errno_text",
        "_MARKER_REREAD_DELAY_S",
        "_MARKER_CREATE_ATTEMPTS",
        "_HARDLINK_UNSUPPORTED_ERRNOS",
        "_chmod_to_umask_default",
        "_marker_names_host",
        "_link_landed",
        "_write_temp_marker",
        "_create_marker_exclusive",
        "_replace_marker",
        "_claim_existing_marker",
        "peer_lock_reason",
        "lock_owner_marker",
        # imports that left with them
        "contextmanager",
        "errno",
        "tempfile",
    )
]

# Names that moved off ``bakar.steps.kas_build``. It reads the ones it still uses
# as ``kas_shell.name``. ``clear_stale_bitbake_locks`` and ``lock_owner_marker``
# are not listed: both modules read them, so a test patches the module it drives.
RELOCATED_KAS_SHELL_SYMBOLS: list[tuple[str, str]] = [
    ("bakar.steps.kas_build", name)
    for name in (
        "cache_mount_refusal",
        "ShellCapture",
        "KasSubcommand",
        "_HOST_PREREQUISITE_ERRORS",
        "_HOST_PREREQUISITE_REASON",
        "_preparing_step",
        "_kas_arg_for_step",
        "_finish_step",
        "run_shell",
        "_CAPTURE_REAP_TIMEOUT_S",
        "run_shell_capture",
        "_run_kas_child",
        "run_kas_subcommand",
        # imports that left with them
        "subprocess",
        "cache_mounts",
        "hashserv",
        "kas_env",
        "repo_reuse",
        "step_yaml",
        "KasConfigError",
        "ReleaseRoutingError",
    )
]

# Submodules of the ``bakar.commands.feed`` package.
_FEED_COMMAND_MODULES: tuple[str, ...] = (
    "bakar.commands.feed._common",
    "bakar.commands.feed.deliver",
    "bakar.commands.feed.ingest",
    "bakar.commands.feed.serve",
)

# Names that moved off ``bakar.commands.feed``. ``deliver`` reads the resolver as
# ``_feed_config.name``, so a stale patch raises instead of letting a test resolve
# a real workspace. The rest are imports only the moved code read.
RELOCATED_FEED_CONFIG_SYMBOLS: list[tuple[str, str]] = [
    (module, name)
    for module in ("bakar.commands.feed", *_FEED_COMMAND_MODULES)
    for name in (
        "_resolve_refresh_cfg",
        # imports that left with it
        "_normalize_dispatch",
        "_resolve_workspace",
        "resolve_global_config",
    )
]

# Names that moved off ``bakar.commands.feed`` into its submodules. ``serve`` is
# left out because the package attribute of that name is the submodule.
RELOCATED_FEED_COMMAND_SYMBOLS: list[tuple[str, str]] = [
    ("bakar.commands.feed", name)
    for name in (
        # _common
        "feed_app",
        "_locked",
        "_report_preflight",
        "_default_release_channel",
        "_require_index_channel",
        # deliver
        "doctor",
        "sync",
        "refresh",
        "describe",
        "_remote_usage_error",
        # ingest
        "mirror",
        "import_",
        "compose",
        "check",
        "index",
        "_import_scripts",
        "_import_preflight",
        "_print_import_result",
        "_compose_usage",
        "_print_compose_result",
        "_LOCAL_ONLY_LIMIT",
        "_compose_shadow",
        "_write_index",
        # serve
        "stop",
        "status",
        "gc",
        "_served_channel",
        "_open_view",
        "_tree_gib",
        "_require_gc_channel",
        "_run_gc",
        # imports that left with them
        "console",
        "_resolve_daemon_cfg",
        "describe_build",
        "_feed_check",
        "_feed_refresh",
        "_feed_refresh_output",
        "_feed_refresh_remote",
        "feed_mod",
        "feed_compose",
        "feed_compose_source",
        "feed_import",
        "feed_index",
        "feed_lock",
        "feed_mirror",
        "feed_ops",
        "feed_preflight",
        "feed_retention",
        "feed_serve",
        "feed_shadow",
    )
]

# Names that moved off ``bakar.commands.status``. It reads them as
# ``_run_roots.name``, so a stale patch raises.
RELOCATED_UNIT_RUN_SYMBOLS: list[tuple[str, str]] = [
    ("bakar.commands.status", "_unit_run"),
]

RELOCATED_EVENTLOG_NORMALIZE_SYMBOLS: list[tuple[str, str]] = [
    ("bakar.eventlog", "SCHEMA_VERSION"),
    ("bakar.eventlog", "_BB_THREADS_ENV"),
    ("bakar.eventlog", "_PARALLEL_MAKE_ENV"),
    ("bakar.eventlog", "_FIRST_INT"),
    ("bakar.eventlog", "_positive_int"),
    ("bakar.eventlog", "_WANTED_VARIABLES"),
    ("bakar.eventlog", "_dump_scalar"),
    ("bakar.eventlog", "_keep_wanted_variables"),
    ("bakar.eventlog", "_knob"),
    ("bakar.eventlog", "_host_block"),
    ("bakar.eventlog", "_NormalizeState"),
    ("bakar.eventlog", "normalize"),
    ("bakar.eventlog", "running_tasks"),
    ("bakar.eventlog", "IncrementalEventLog"),
]

RELOCATED_RUN_RECORDS_SYMBOLS: list[tuple[str, str]] = [
    ("bakar.observability", "_utc_now_iso"),
    ("bakar.observability", "RunEventStats"),
    ("bakar.observability", "iter_run_events"),
    ("bakar.observability", "last_run_event"),
    ("bakar.observability", "_recorded_path"),
    ("bakar.observability", "last_build_paths"),
    ("bakar.observability", "last_build_config"),
    ("bakar.observability", "last_feed_ready"),
    ("bakar.observability", "STOP_REQUEST_FILENAME"),
    ("bakar.observability", "STOP_REQUEST_BY"),
    ("bakar.observability", "STOPPED_STEP"),
    ("bakar.observability", "STOPPED_ERROR"),
    ("bakar.observability", "write_stop_request"),
    ("bakar.observability", "read_stop_request"),
    ("bakar.observability", "terminal_exit_code"),
    ("bakar.observability", "_record_epoch"),
    ("bakar.observability", "run_ended_at"),
    ("bakar.observability", "last_record_at"),
    ("bakar.observability", "frontend_pid"),
    ("bakar.observability", "frontend_alive"),
    ("bakar.observability", "step_fail_text"),
    ("bakar.observability", "run_error_failure"),
]

# Names that moved off ``bakar.user_config`` into the validation and edit
# modules, so a stale patch raises.
RELOCATED_SETTINGS_SYMBOLS: list[tuple[str, str]] = [
    ("bakar.user_config", name)
    for name in (
        "_STR_FIELDS",
        "_BOOL_FIELDS",
        "_INT_FIELDS",
        "_TEMPLATE_PLACEHOLDERS",
        "_PARALLELISM_FIELDS",
        "_PSI_FIELDS",
        "_SCOPE_FRACTION_FIELDS",
        "_SCOPE_WEIGHT_FIELDS",
        "_HOST_FIELDS",
        "_check_placeholders",
        "_check_path_setting",
        "_check_type",
        "_SettingSpec",
        "_build_settings_schema",
        "SETTINGS_SCHEMA",
        "_TRUE_LITERALS",
        "_FALSE_LITERALS",
        "_config_path",
        "_require_known",
        "_coerce",
        "_checked_value",
        "get_setting",
        "set_setting",
        "unset_setting",
        "apply_settings",
        "set_buildtools_dir_for_release",
        "list_settings",
    )
]

# Names that moved off ``bakar.config`` into ``bakar.build_layout``. Readers name
# them through that module object, so a patch left on an old module must raise.
# The last two are imports only the moved code read.
RELOCATED_BUILD_LAYOUT_SYMBOLS: list[tuple[str, str]] = [
    *(
        ("bakar.config", name)
        for name in (
            "_overlay_dir",
            "GENERATED_BUILD_YAML",
            "layer_reuse_applies",
            "shared_ccache_dir",
            "shared_feed_dir",
            "compose_preset_output_path",
            "worktree_build_template",
            "layer_build_dir_name",
            "meta_avocado_build_dir_name",
            "importlib",
            "meta_avocado_worktree",
        )
    ),
    # Former by-name importers.
    ("bakar.diagnostics", "layer_reuse_applies"),
    ("bakar.commands.triage", "layer_reuse_applies"),
    ("bakar.commands.triage", "meta_avocado_build_dir_name"),
    ("bakar.commands.triage", "worktree_build_template"),
    ("bakar.commands.build", "compose_preset_output_path"),
    ("bakar.commands._build_flavors", "compose_preset_output_path"),
    ("bakar.commands._cache_reset", "shared_ccache_dir"),
    ("bakar.commands._overlays", "_overlay_dir"),
    ("bakar.steps.kas_overlay", "_overlay_dir"),
    ("bakar.steps.kas_yaml", "_overlay_dir"),
    ("bakar.steps.kas_yaml", "GENERATED_BUILD_YAML"),
    ("bakar.steps.kas_yaml", "layer_reuse_applies"),
]

# Names that moved off ``bakar.config`` into ``bakar.config_resolve``. Commands
# import ``resolve`` when called, so a patch left on ``bakar.config`` must raise.
# The last four are imports only the moved code read.
RELOCATED_CONFIG_RESOLVE_SYMBOLS: list[tuple[str, str]] = [
    ("bakar.config", name)
    for name in (
        "BRANCH_BY_MANIFEST_PREFIX",
        "infer_repo_branch",
        "FallbackTiers",
        "pick",
        "pick_bool",
        "pick_bool_tristate",
        "_MOLD_MODES",
        "_resolve_mold",
        "_FamilyDefaults",
        "_family_defaults",
        "_resolve_branch",
        "_configured_repo_url",
        "_sstate_mirror_fields",
        "resolve",
        "MARKER_NAME",
        "resolve_seed_for_workspace",
        "seed_mirror_line",
        "cast",
    )
]

# Names that moved off ``bakar.steps.avocado_dispatch``. It reads them as
# ``avocado_argv.name``, so a stale patch raises.
RELOCATED_AVOCADO_ARGV_SYMBOLS: list[tuple[str, str]] = [
    ("bakar.steps.avocado_dispatch", name)
    for name in (
        "_META_AVOCADO_LABEL",
        "KasArgError",
        "_relative_to_checkout",
        "rewrite_kas_arg",
        "with_workspace_option",
        "strip_workspace_option",
        "build_remote_argv",
        "remote_env",
        # imports that left with them
        "REMOVED_ENV",
        "DEFAULT_BUILD_DIR_TEMPLATE",
        "REPO_POLICY_REUSE",
    )
]

# Names that moved off ``bakar.commands._cache_reset``. It reads them through the
# module that defines them, so a stale patch raises instead of letting a test
# scan the host, ask a node or delete for real.
RELOCATED_CACHE_RESET_SYMBOLS: list[tuple[str, str]] = [
    ("bakar.commands._cache_reset", name)
    for name in (
        # _cache_reset_guards
        "_PROC",
        "_log",
        "_bitbake_build_running",
        "_link_desc",
        "_is_reset_workspace_root",
        "_reset_workspace_from_cwd",
        "_refused_wipe_target",
        "_lacks_bitbake_conf",
        "_full_reset_refusal",
        "_refuse_if_build_running_here",
        "_build_started_here",
        # _cache_reset_wipe
        "_remove_child",
        "_empty_dir_in_place",
        "_wipe_local_dir",
        # _cache_reset_cluster
        "_DIST_VERIFY_RETRIES",
        "_DIST_VERIFY_INTERVAL",
        "_NODE_ANSWER_TIMEOUT",
        "_verify_distribution",
        "_valid_nodes",
        "_ask_nodes",
        "_listed_nodes",
        "_check_for_builds",
        # imports that left with them
        "errno",
        "shutil",
        "stat",
        "time",
        "SCCACHE_DIST_DIRS",
        "_cache_inside_reason",
        "_is_workspace_root",
        "_unplaceable_reason",
        "_with_residue",
        "build_probe_script",
        "is_build_process",
        "markup_safe",
        "parallel_apply",
        "parse_build_probe",
        "require_ssh_host",
    )
]

# Public surface ``bakar.diagnostics`` must keep exposing regardless of what
# moves out of it.
DIAGNOSTICS_PUBLIC_NAMES: tuple[str, ...] = (
    "is_path_on_nfs",
    "detect_buildtools",
    "resolve_buildtools_dir",
    "probe_cluster",
    "probe_build_daemon",
    "probe_ccache",
    "split_host_port",
    "CheckResult",
    "Severity",
    "Status",
    "run_all",
    "any_blocking_failure",
    "group_results",
    "SHARED_CHECKS",
)

# Modules this change extracted. Each must be matched by some group in
# ``.arch-rules.toml``: a module matching no group has its imports silently
# ungoverned, which is the failure mode that shipped once already and is
# invisible to the fitness check itself (it reports "no violations" because it
# never looked at the file). Extend this list - not the test body - when an
# extraction adds a module.
EXTRACTED_MODULES: tuple[str, ...] = (
    "src/bakar/mounts.py",
    "src/bakar/bounded_probe.py",
    "src/bakar/cache_mounts.py",
    "src/bakar/worktree.py",
    "src/bakar/kas_wrapper.py",
    "src/bakar/proc_tree.py",
    "src/bakar/run_discovery.py",
    "src/bakar/launch_record.py",
    "src/bakar/lock_gate.py",
    "src/bakar/buildtools.py",
    "src/bakar/probes.py",
    "src/bakar/elfscan.py",
    "src/bakar/commands/_post_build.py",
    "src/bakar/commands/_build_flavors.py",
    "src/bakar/commands/_build_options.py",
    "src/bakar/sccache_cluster.py",
    "src/bakar/commands/_overlays.py",
    "src/bakar/commands/_workspace.py",
    "src/bakar/insights_churn.py",
    "src/bakar/insights_critical_path.py",
    "src/bakar/insights_joins.py",
    "src/bakar/steps/kas_graph_capture.py",
    "src/bakar/steps/kas_lock.py",
    "src/bakar/steps/lock_marker.py",
    "src/bakar/build_layout.py",
    "src/bakar/config_resolve.py",
    "src/bakar/steps/kas_shell.py",
    "src/bakar/steps/kas_overlay.py",
    "src/bakar/steps/kas_pty.py",
    "src/bakar/steps/build_ui_phase.py",
    "src/bakar/steps/dispatch_ssh.py",
    "src/bakar/steps/dispatch_script.py",
    "src/bakar/steps/dispatch_follow.py",
    "src/bakar/steps/dispatch_stop.py",
    "src/bakar/steps/avocado_argv.py",
    "src/bakar/commands/_remote_query.py",
    "src/bakar/steps/kas_env.py",
    "src/bakar/steps/kas_artifacts.py",
    "src/bakar/steps/kas_yaml.py",
    "src/bakar/steps/kas_dryrun.py",
    "src/bakar/commands/_build_dispatch.py",
    "src/bakar/commands/_tree_removal.py",
    "src/bakar/commands/_run_roots.py",
    "src/bakar/commands/_global_flags.py",
    "src/bakar/commands/_doctor_gate.py",
    "src/bakar/commands/_cache_prune.py",
    "src/bakar/commands/_cache_reset.py",
    "src/bakar/commands/_cache_reset_guards.py",
    "src/bakar/commands/_cache_reset_wipe.py",
    "src/bakar/commands/_cache_reset_cluster.py",
    "src/bakar/feed/check.py",
    "src/bakar/feed/compose.py",
    "src/bakar/feed/compose_source.py",
    "src/bakar/feed/consolidate.py",
    "src/bakar/feed/delta.py",
    "src/bakar/feed/describe.py",
    "src/bakar/feed/filter.py",
    "src/bakar/feed/import_args.py",
    "src/bakar/feed/import_guard.py",
    "src/bakar/feed/import_source.py",
    "src/bakar/feed/importer.py",
    "src/bakar/feed/index.py",
    "src/bakar/feed/layout.py",
    "src/bakar/feed/lock.py",
    "src/bakar/feed/merge.py",
    "src/bakar/feed/mirror.py",
    "src/bakar/feed/mirror_meta.py",
    "src/bakar/feed/mirror_paths.py",
    "src/bakar/feed/ops.py",
    "src/bakar/feed/pins.py",
    "src/bakar/feed/preflight.py",
    "src/bakar/feed/ready.py",
    "src/bakar/feed/refresh.py",
    "src/bakar/feed/refresh_recipes.py",
    "src/bakar/feed/retention.py",
    "src/bakar/feed/sbom.py",
    "src/bakar/feed/selfcontained.py",
    "src/bakar/feed/serve.py",
    "src/bakar/feed/shadow.py",
    "src/bakar/commands/_feed_config.py",
    "src/bakar/commands/feed/_common.py",
    "src/bakar/commands/feed/deliver.py",
    "src/bakar/commands/feed/ingest.py",
    "src/bakar/commands/feed/serve.py",
    "src/bakar/eventlog_normalize.py",
    "src/bakar/run_records.py",
    "src/bakar/user_config_validate.py",
    "src/bakar/settings_edit.py",
)

# The ``check_*`` surface ``bakar doctor`` walks, pinned as it stood at
# ``e62f601`` - the commit before the first extraction. Nothing in this split
# was supposed to move a check, only the helpers underneath them. Adding a
# genuinely new check means extending this list in the same commit.
DIAGNOSTICS_CHECK_NAMES: frozenset[str] = frozenset(
    {
        "check_bbsetup_config_sources",
        "check_bbsetup_initialized",
        "check_bitbake_locks",
        "check_bitbake_override",
        "check_cache_dirs",
        "check_cache_mounts",
        "check_cache_push_service",
        "check_ccache_health",
        "check_central_endpoints",
        "check_central_hashserv",
        "check_central_prserv",
        "check_cgroup_v2",
        "check_daemon_state",
        "check_disk_free",
        "check_dl_dir_size",
        "check_dl_mirror_links",
        "check_dl_mirror_paths_ready",
        "check_dl_mirror_reachable",
        "check_forks_linux_imx",
        "check_forks_ti_linux_kernel",
        "check_forks_ti_u_boot",
        "check_git_global_config",
        "check_git_object_cache",
        "check_hashserv",
        "check_host_preflight",
        "check_host_tools",
        "check_kas_yaml_syntax",
        "check_layer_history",
        "check_manifest_consistency",
        "check_memory",
        "check_native_forecast",
        "check_nfs_delegations",
        "check_nproc",
        "check_override_syntax",
        "check_psi_support",
        "check_sccache_dist",
        "check_scheduler_value",
        "check_scope_controller_weights",
        "check_shared_cache_mounts",
        "check_sstate_mirror_reachable",
        "check_sstate_mirror_shared_mount",
        "check_store_stale_tarballs",
        "check_sstate_hash_leak",
        "check_sysctl",
        "check_systemd_scope",
        "check_ti_layertool_config_consistency",
        "check_ti_layertool_present",
        "check_uninative_checksum",
        "check_userns",
        "check_uninative_cluster_consistency",
        "check_uninative_dldir_links",
        "check_uninative_fragment",
        "check_uninative_glibc",
        "check_uninative_leak",
        "check_uninative_mirror_hit",
        "check_workspace_filesystem",
    }
)

_ARCH_RULES = Path(__file__).resolve().parent.parent / ".arch-rules.toml"

# A name no module defines, used to prove each patch form rejects an absent
# attribute rather than creating one.
_ABSENT_ATTR = "_bakar_definitely_absent_attribute"


def _arch_groups() -> list[dict]:
    """Return the ``[[modules]]`` blocks declared by the committed rules file."""
    return tomllib.loads(_ARCH_RULES.read_text(encoding="utf-8"))["modules"]


def test_resolve_roots_and_needed_share_a_module() -> None:
    """The allowlist producer and its consumer must live in the same module."""
    assert _resolve_roots.__module__ == _resolve_needed.__module__


@pytest.mark.parametrize("name", DIAGNOSTICS_PUBLIC_NAMES)
def test_diagnostics_public_surface_is_intact(name: str) -> None:
    assert hasattr(diagnostics, name), f"bakar.diagnostics lost {name}"


def test_relocated_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


def test_relocated_build_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_BUILD_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


def test_relocated_query_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_QUERY_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


def test_relocated_stop_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_STOP_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


def test_relocated_dispatch_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_DISPATCH_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


def test_relocated_kas_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_KAS_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


def test_relocated_helper_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_HELPER_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


def test_relocated_doctor_gate_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_DOCTOR_GATE_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


def test_relocated_clean_cache_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_CLEAN_CACHE_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


def test_relocated_feed_refresh_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_FEED_REFRESH_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


def test_relocated_mounts_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_MOUNTS_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


def test_relocated_bsp_detect_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_BSP_DETECT_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


def test_relocated_lock_marker_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_LOCK_MARKER_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


def test_relocated_kas_shell_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_KAS_SHELL_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


def test_relocated_feed_config_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_FEED_CONFIG_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


def test_relocated_feed_command_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_FEED_COMMAND_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


def test_relocated_unit_run_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_UNIT_RUN_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


def test_relocated_eventlog_normalize_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_EVENTLOG_NORMALIZE_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


def test_relocated_run_records_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_RUN_RECORDS_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


def test_relocated_settings_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_SETTINGS_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


def test_relocated_build_layout_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_BUILD_LAYOUT_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


def test_relocated_config_resolve_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_CONFIG_RESOLVE_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


def test_relocated_avocado_argv_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_AVOCADO_ARGV_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


def test_relocated_cache_reset_symbols_are_not_re_exported() -> None:
    still_present = [
        f"{module_path}.{symbol}"
        for module_path, symbol in RELOCATED_CACHE_RESET_SYMBOLS
        if hasattr(import_module(module_path), symbol)
    ]
    assert not still_present, f"relocated names re-exported from their origin: {still_present}"


@pytest.mark.parametrize("name", STOP_RE_EXPORTED_NAMES)
def test_stop_re_exported_surface_is_intact(name: str) -> None:
    assert hasattr(import_module("bakar.build_stop"), name), f"bakar.build_stop lost {name}"


@pytest.mark.parametrize("name", BUILD_RE_EXPORTED_NAMES)
def test_build_re_exported_surface_is_intact(name: str) -> None:
    assert hasattr(import_module("bakar.commands.build"), name), f"bakar.commands.build lost {name}"


def test_build_flavors_reaches_steps_through_the_module_object() -> None:
    """``_build_flavors`` must import step MODULES, never their members.

    Several tests patch ``bakar.commands.build.step_override.apply`` and expect
    the dispatchers in ``_build_flavors`` to see it. That works because the
    attribute write lands on the shared ``bakar.steps.*`` module object, which
    both modules merely alias - so the patch is visible wherever the call is
    made from.

    A member import breaks it silently. ``from bakar.steps.bitbake_override
    import apply`` binds the FUNCTION at import time, and the dispatcher then
    calls that binding: the patch still writes to the module attribute, still
    resolves, and reaches nothing. The real step runs against the test's
    workspace and the assertion passes.

    Asserting the import FORM is what makes this falsifiable. An earlier version
    of this test compared ``build.step_override is _build_flavors.step_override``
    and could not fail: both names come from ``sys.modules`` by construction, so
    the identity holds even after a dispatcher has been rewritten to bypass them
    entirely. Applying exactly that rewrite left all three of its cases green.
    """
    source = inspect.getsource(import_module("bakar.commands._build_flavors"))

    member_imports = [
        line.strip() for line in source.splitlines() if line.startswith("from bakar.steps.") and " import " in line
    ]

    assert not member_imports, (
        "_build_flavors must alias step MODULES (from bakar.steps import x as step_x), "
        f"not import their members - these bind at import time and defeat the "
        f"attribute-patch seam: {member_imports}"
    )


def test_patching_an_absent_attribute_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """All three patch forms used here must reject a name that is gone."""
    assert not hasattr(diagnostics, _ABSENT_ATTR)

    with pytest.raises(AttributeError):
        monkeypatch.setattr(diagnostics, _ABSENT_ATTR, object())

    with pytest.raises(AttributeError):
        monkeypatch.setattr(f"bakar.diagnostics.{_ABSENT_ATTR}", object())

    with pytest.raises(AttributeError):
        mock.patch(f"bakar.diagnostics.{_ABSENT_ATTR}").start()


@pytest.mark.parametrize("module_path", EXTRACTED_MODULES)
def test_extracted_module_is_matched_by_exactly_one_arch_group(module_path: str) -> None:
    """An extracted module must land in exactly one ``.arch-rules.toml`` group.

    Zero and two are both failures, for opposite reasons.

    A module matching NO group is not a violation - it is worse. The fitness
    check simply never evaluates its imports and still reports "no violations",
    so the boundary erodes with nothing failing. Four modules sat in exactly
    that state between their extraction and this assertion.

    A module matching TWO groups has no answer to "which layer owns this",
    so which rule applies depends on iteration order rather than on the rules
    file. Asserting non-emptiness alone leaves that case green: a later glob
    widened to overlap an explicit entry passes this test while making
    ownership ambiguous, which is why the count is compared rather than the
    truthiness.
    """
    target = PurePosixPath(module_path)

    matched = [group["name"] for group in _arch_groups() for pattern in group["paths"] if target.full_match(pattern)]

    assert len(matched) == 1, (
        f"{module_path} must match exactly one group in .arch-rules.toml, matched {len(matched)}: {matched or 'none'}"
    )


# Modules deliberately left outside every group. The seven parsers are named in
# ``.arch-rules.toml`` as an open design question, not an oversight. Adding a
# name here is a decision to leave its imports ungoverned; give the module a
# group in the rules file instead unless that is the intent.
DELIBERATELY_UNCLASSIFIED: frozenset[str] = frozenset(
    {
        "src/bakar/__init__.py",
        "src/bakar/task_timings.py",
        "src/bakar/eventlog.py",
        "src/bakar/fmt.py",
        "src/bakar/graph_analyze.py",
        "src/bakar/inspect_parse.py",
        "src/bakar/pin_state.py",
        "src/bakar/preset_config.py",
    }
)

# Static kas overlay data tree (a vendored bitbake layer), not bakar code.
_UNCLASSIFIED_TREES: tuple[str, ...] = ("src/bakar/overlays/**",)

_REPO_ROOT = _ARCH_RULES.parent


def _all_bakar_modules() -> list[str]:
    """Every governed ``src/bakar`` module, as repo-relative POSIX paths."""
    found = (path.relative_to(_REPO_ROOT).as_posix() for path in sorted((_REPO_ROOT / "src" / "bakar").rglob("*.py")))
    return [
        module
        for module in found
        if module not in DELIBERATELY_UNCLASSIFIED
        and not any(PurePosixPath(module).full_match(tree) for tree in _UNCLASSIFIED_TREES)
    ]


@pytest.mark.parametrize("module_path", _all_bakar_modules())
def test_every_bakar_module_is_matched_by_exactly_one_arch_group(module_path: str) -> None:
    """No ``src/bakar`` module may fall outside the groups unless declared so.

    ``EXTRACTED_MODULES`` only covers modules someone remembered to list, so a
    new module matching no group slipped through the fitness check unnoticed.
    Enumerating the tree closes that: a module absent from every group fails
    here by name, and the only way past is an explicit entry in
    ``DELIBERATELY_UNCLASSIFIED``.
    """
    target = PurePosixPath(module_path)

    matched = [group["name"] for group in _arch_groups() for pattern in group["paths"] if target.full_match(pattern)]

    assert len(matched) == 1, (
        f"{module_path} must match exactly one group in .arch-rules.toml, matched {len(matched)}: {matched or 'none'}. "
        "Add it to a group, or to DELIBERATELY_UNCLASSIFIED if leaving it ungoverned is intended."
    )


def test_every_arch_group_matches_at_least_one_file() -> None:
    """A group whose patterns match nothing governs nothing.

    ``mold`` outlived the modules it named: ``src/bakar/mold_*.py`` matched zero
    files while the group, its layers rule and its ``independent`` entry all
    stayed behind, so the rule set described a boundary that no longer existed.
    """
    repo_root = _ARCH_RULES.parent

    empty = [
        group["name"] for group in _arch_groups() if not any(any(repo_root.glob(pattern)) for pattern in group["paths"])
    ]

    assert not empty, f"groups matching no file: {empty}"


def test_build_annotations_resolve_at_runtime() -> None:
    """Every ``build()`` annotation must be resolvable outside TYPE_CHECKING.

    Typer reads a command signature through ``inspect.signature(eval_str=True)``,
    so an alias hidden behind ``if TYPE_CHECKING:`` fails when the command is
    built. The error is ``NameError: name '<alias>' is not defined``, raised
    while resolving the signature - NOT the ``RuntimeError: Type not yet
    supported`` that a dataclass-typed parameter produces further in. Measured on
    typer 0.25.1; the two are different failures and only the NameError is
    reachable from this rule.
    """
    build = import_module("bakar.commands.build").build

    hints = get_type_hints(build, include_extras=True)

    assert set(inspect.signature(build).parameters) <= set(hints)


def test_post_build_request_annotations_resolve_at_runtime() -> None:
    """The moved request dataclasses must resolve as they did before the split.

    ``build.py`` imported ``KasBuildContext``, ``_FeedRequest`` and
    ``_SbomRequest`` unguarded, so ``get_type_hints`` on the dataclasses
    annotated with them succeeded. Re-guarding any of them during a later move
    would narrow that silently, since nothing in the CLI path resolves these
    hints - only a serializer or an introspection helper would notice.

    ``_BuildCtx`` is resolved with ``BspModel`` supplied, because THAT guard is
    load-bearing and pre-dates the split: ``_build_flavors`` has no runtime
    ``bakar.bsp_model`` import and the old ``build.py`` did not either, so
    ``_BuildCtx`` raised ``NameError`` on it before this change too. Supplying it
    isolates the request types, which are the names the split moved.
    """
    bsp_model = import_module("bakar.bsp_model")
    post_build = import_module("bakar.commands._post_build")
    flavors = import_module("bakar.commands._build_flavors")

    assert "kas_ctx" in get_type_hints(post_build._CveRequest)

    ctx_hints = get_type_hints(flavors._BuildCtx, localns={"BspModel": bsp_model.BspModel})
    assert {"feed", "sbom"} <= set(ctx_hints)


def _dotted(module_path: str) -> str:
    """Map ``src/bakar/commands/_x.py`` to the importable ``bakar.commands._x``."""
    return PurePosixPath(module_path).with_suffix("").as_posix().removeprefix("src/").replace("/", ".")


@pytest.mark.parametrize("module_path", EXTRACTED_MODULES)
def test_extracted_module_imports_first_in_a_fresh_interpreter(module_path: str) -> None:
    """Each extracted module must import standalone, as the FIRST bakar import.

    A plain ``import`` from inside the suite proves nothing here: by the time it
    runs, ``sys.modules`` already holds every module in the package, so a cycle
    that would deadlock a cold interpreter resolves from cache instead. The
    subprocess is the whole test - it is the only context in which the
    module-level import order an extraction rearranged is actually exercised.

    Two couplings are deliberate and must survive this, not be excluded from it.
    ``probes`` imports ``build_stop`` at module level (``build_stop`` itself no
    longer reaches ``diagnostics`` at all), and ``_build_flavors`` binds
    ``bakar.commands.build`` as a module object on its last line because the
    moved dispatchers call back into helpers that stayed on ``build.py``. Both
    are cycles held open by placement alone, which is precisely the kind of
    arrangement a later edit breaks without noticing.
    """
    result = subprocess.run(
        [sys.executable, "-c", f"import {_dotted(module_path)}"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_build_ui_renderer_does_not_import_the_state_module() -> None:
    """``build_ui`` imports the renderer, so the renderer must not import it back."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, bakar.steps.build_ui_render\nassert 'bakar.steps.build_ui' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("module", ["bakar.launch_record", "bakar.lock_gate"])
def test_stop_split_outs_do_not_import_the_stop_module(module: str) -> None:
    """``build_stop`` imports both, so neither may load it or ``diagnostics``."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import sys, {module}\nassert not {{'bakar.build_stop', 'bakar.diagnostics'}} & set(sys.modules)",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("module", ["dispatch_ssh", "dispatch_script", "dispatch_follow", "dispatch_stop"])
def test_dispatch_split_outs_do_not_import_remote_dispatch(module: str) -> None:
    """``remote_dispatch`` imports three of them, so none may load it."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import sys, bakar.steps.{module}\nassert 'bakar.steps.remote_dispatch' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("module", ["kas_env", "kas_artifacts", "kas_yaml", "kas_dryrun", "kas_shell"])
def test_kas_split_outs_do_not_import_kas_build(module: str) -> None:
    """``kas_build`` imports each of them, so none may load it."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import sys, bakar.steps.{module}\nassert 'bakar.steps.kas_build' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_kas_graph_capture_does_not_import_kas_build() -> None:
    """``kas_build`` imports the capture, so only its type-checking block may name ``kas_build``.

    Reads the AST because ``sys.modules`` cannot show an import inside a function
    body, which is how this cycle was held open.
    """
    source = Path(import_module("bakar.steps.kas_graph_capture").__file__ or "").read_text(encoding="utf-8")
    tree = ast.parse(source)
    type_only = {
        id(node)
        for block in tree.body
        if isinstance(block, ast.If) and isinstance(block.test, ast.Name) and block.test.id == "TYPE_CHECKING"
        for stmt in block.body
        for node in ast.walk(stmt)
    }
    found = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom)
        and id(node) not in type_only
        and "kas_build" in ast.unparse(node)
    ]

    assert not found, f"kas_graph_capture imports kas_build at run time on lines {found}"


def test_feed_describe_does_not_import_feed_command() -> None:
    """``feed`` imports the describer, so the describer must not import it back.

    Reads the AST because ``sys.modules`` cannot show an import inside a function
    body, which is how this cycle was held open.
    """
    source = Path(import_module("bakar.commands._feed_describe").__file__ or "").read_text(encoding="utf-8")
    imported: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.extend((node.lineno, f"{node.module}.{alias.name}") for alias in node.names)
            imported.append((node.lineno, node.module or ""))
    found = [line for line, name in imported if f"{name}.".startswith("bakar.commands.feed.")]

    assert not found, f"_feed_describe imports the feed command on lines {found}"


def test_triage_does_not_import_status() -> None:
    """``status`` imports ``triage``, so ``triage`` must not import it back.

    Reads the AST because ``sys.modules`` cannot show an import inside a function
    body, which is how this cycle was held open.
    """
    source = Path(import_module("bakar.commands.triage").__file__ or "").read_text(encoding="utf-8")
    imported: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.extend((node.lineno, f"{node.module}.{alias.name}") for alias in node.names)
            imported.append((node.lineno, node.module or ""))
    found = [line for line, name in imported if name == "bakar.commands.status"]

    assert not found, f"triage imports the status command on lines {found}"


def test_config_does_not_import_config_resolve() -> None:
    """``config_resolve`` imports ``config``, so ``config`` must not import it back.

    Reads the AST because ``sys.modules`` cannot show an import inside a function
    body, which would hold the cycle open unseen.
    """
    source = Path(import_module("bakar.config").__file__ or "").read_text(encoding="utf-8")
    imported: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.extend((node.lineno, f"{node.module}.{alias.name}") for alias in node.names)
            imported.append((node.lineno, node.module or ""))
    found = [line for line, name in imported if name == "bakar.config_resolve"]

    assert not found, f"config imports config_resolve on lines {found}"


def test_avocado_argv_does_not_import_avocado_dispatch() -> None:
    """``avocado_dispatch`` imports the argv builders, so they must not import it back.

    Reads the AST because ``sys.modules`` cannot show an import inside a function
    body, which would hold the cycle open unseen.
    """
    source = Path(import_module("bakar.steps.avocado_argv").__file__ or "").read_text(encoding="utf-8")
    imported: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.extend((node.lineno, f"{node.module}.{alias.name}") for alias in node.names)
            imported.append((node.lineno, node.module or ""))
    found = [line for line, name in imported if name == "bakar.steps.avocado_dispatch"]

    assert not found, f"avocado_argv imports avocado_dispatch on lines {found}"


def _run_time_imports(module_path: str) -> set[str]:
    """Every name ``module_path`` imports at run time, function bodies included.

    Relative imports are resolved to absolute names, and ``TYPE_CHECKING`` blocks
    are left out.
    """
    source = Path(import_module(module_path).__file__ or "").read_text(encoding="utf-8")
    tree = ast.parse(source)
    type_only = {
        id(node)
        for block in ast.walk(tree)
        if isinstance(block, ast.If) and isinstance(block.test, ast.Name) and block.test.id == "TYPE_CHECKING"
        for stmt in block.body
        for node in ast.walk(stmt)
    }
    package = module_path.split(".")[:-1]
    imported: set[str] = set()
    for node in ast.walk(tree):
        if id(node) in type_only:
            continue
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else []
            origin = ".".join([*base, node.module] if node.module else base)
            imported.add(origin)
            imported.update(f"{origin}.{alias.name}" for alias in node.names)
    return imported


@pytest.mark.parametrize(
    ("module_path", "forbidden"),
    [
        ("bakar.steps.kas_shell", "bakar.steps.kas_build"),
        ("bakar.steps.lock_marker", "bakar.steps.kas_build"),
        ("bakar.steps.lock_marker", "bakar.steps.kas_lock"),
        ("bakar.commands._feed_config", "bakar.commands.feed"),
        ("bakar.commands._feed_describe", "bakar.commands.feed"),
        *(
            (module_path, forbidden)
            for module_path in ("bakar.commands._feed_config", "bakar.commands._feed_describe")
            for forbidden in _FEED_COMMAND_MODULES
        ),
        *((module_path, "bakar.commands.feed") for module_path in _FEED_COMMAND_MODULES),
        *(
            (module_path, forbidden)
            for module_path in _FEED_COMMAND_MODULES
            for forbidden in _FEED_COMMAND_MODULES
            if forbidden not in (module_path, "bakar.commands.feed._common")
        ),
        ("bakar.commands._run_roots", "bakar.commands.status"),
        ("bakar.commands._doctor_gate", "bakar.commands._helpers"),
        ("bakar.commands.triage", "bakar.commands.status"),
        ("bakar.eventlog", "bakar.eventlog_normalize"),
        ("bakar.build_layout", "bakar.config"),
        ("bakar.run_records", "bakar.observability"),
        ("bakar.user_config_validate", "bakar.user_config"),
        ("bakar.user_config", "bakar.settings_edit"),
        ("bakar.steps.kas_lock", "bakar.steps.kas_build"),
    ],
)
def test_split_modules_never_import_back(module_path: str, forbidden: str) -> None:
    """An import back, even inside a function, would recreate a removed cycle."""
    assert forbidden not in _run_time_imports(module_path), f"{module_path} imports {forbidden}"


@pytest.mark.parametrize("module", ["_cache_reset_guards", "_cache_reset_wipe", "_cache_reset_cluster"])
def test_cache_reset_split_outs_do_not_import_cache_reset(module: str) -> None:
    """``_cache_reset`` imports all three, so none may import it back.

    Reads the AST because ``sys.modules`` cannot show an import inside a function
    body, which would hold the cycle open unseen.
    """
    source = Path(import_module(f"bakar.commands.{module}").__file__ or "").read_text(encoding="utf-8")
    imported: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.extend((node.lineno, f"{node.module}.{alias.name}") for alias in node.names)
            imported.append((node.lineno, node.module or ""))
    found = [line for line, name in imported if name == "bakar.commands._cache_reset"]

    assert not found, f"{module} imports _cache_reset on lines {found}"


@pytest.mark.parametrize(
    "module",
    ["_cache_prune", "_cache_reset", "_cache_reset_guards", "_cache_reset_wipe", "_cache_reset_cluster"],
)
def test_cache_split_outs_do_not_import_clean_cache(module: str) -> None:
    """``clean_cache`` imports all of them, some through ``_cache_reset``, so none may load it."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import sys, bakar.commands.{module}\nassert 'bakar.commands.clean_cache' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_mounts_and_bounded_probe_do_not_import_cache_mounts() -> None:
    """``cache_mounts`` builds on both, so neither may load it."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, bakar.bounded_probe\n"
            "assert 'bakar.mounts' not in sys.modules\n"
            "import bakar.mounts\n"
            "assert 'bakar.cache_mounts' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_worktree_and_kas_wrapper_do_not_import_bsp_detect() -> None:
    """``bsp_detect`` builds on ``worktree``, and ``kas_wrapper`` needs its type only for checking."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, bakar.worktree, bakar.kas_wrapper\nassert 'bakar.bsp_detect' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("module", ["feed.refresh", "feed.refresh_recipes"])
def test_feed_refresh_split_outs_stay_below_the_command_layer(module: str) -> None:
    """The feed family may load no command, step or layer analysis module, however indirectly."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import sys, bakar.{module}\n"
            "banned = ('bakar.commands', 'bakar.steps', 'bakar.layers')\n"
            "found = [m for m in sys.modules if m.startswith(banned)]\n"
            "assert not found, found",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_setup_runner_does_not_load_the_command_framework() -> None:
    """The caller passes the prompt in; a ``runner.typer`` patch must raise, not miss."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, bakar.setup.runner\nassert not {'typer', 'bakar.commands'} & set(sys.modules)",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert not hasattr(import_module("bakar.setup.runner"), "typer")


def _registered_checks() -> set[str]:
    """Assemble the check surface ``run_all`` walks, mirroring how it builds it.

    ``run_all`` unions ``SHARED_CHECKS`` with the dispatched model's
    ``doctor_extras``, appends the two bbsetup checks inline for that family,
    and keeps ``_POST_BUILD_CHECKS`` when asked. Its later steps only ever
    FILTER that list (host mode, cluster, post-build), so the union across
    every family is the full set any run can reach.
    """
    registered = set(diagnostics.SHARED_CHECKS)
    for family in ("nxp", "ti", "qcom"):
        registered |= set(get_model(family).doctor_extras)
    # bbsetup carries no BspModel, so run_all appends these two directly.
    registered |= {diagnostics.check_bbsetup_initialized, diagnostics.check_bbsetup_config_sources}
    registered |= set(diagnostics._POST_BUILD_CHECKS)
    # Callable types do not declare __name__; these are plain functions.
    return {check.__name__ for check in registered}  # ty: ignore[missing-attribute]


def test_diagnostics_still_registers_every_check() -> None:
    """No ``check_*`` function left ``bakar doctor``'s reach during the split.

    This is the executable form of the doctor-output question. Re-running
    ``bakar doctor -f <manifest>`` to compare PASS/WARN/BLOCK verdicts needs a
    real workspace and reports on machine state as much as on this code;
    comparing the assembled surface against the set pinned at ``e62f601``
    answers the same question with no manifest and no host dependency.

    Comparing DEFINITIONS alone does not answer it, which an earlier version of
    this test got wrong. Dropping a function from ``SHARED_CHECKS``, from a
    model's ``doctor_extras``, or from run_all's bbsetup pair leaves it defined
    and importable while ``bakar doctor`` silently stops running it - the exact
    regression this file exists to catch, and the one the definition-set
    comparison stayed green through.
    """
    assert _registered_checks() == DIAGNOSTICS_CHECK_NAMES


def test_diagnostics_still_defines_every_check() -> None:
    """Every registered check is still DEFINED here, not re-exported into here.

    Kept beside the registration assertion above rather than folded into it,
    because the two fail on different edits: this one catches a check whose body
    moved to an extracted module and got imported back, which leaves the
    assembled surface identical and so is invisible to the test above.
    """
    defined = {
        name
        for name, value in vars(diagnostics).items()
        if name.startswith("check_") and inspect.isfunction(value) and value.__module__ == "bakar.diagnostics"
    }

    assert defined == DIAGNOSTICS_CHECK_NAMES
