"""Pre-flight diagnosis checks.

Each check is a callable returning a :class:`CheckResult`. Checks are
grouped by severity:

* ``BLOCK`` - halt `bakar build` before it spawns anything expensive
* ``WARN``  - print a warning and continue
* ``INFO``  - purely informational, never stops or warns the user

The check list is now BSP-aware: ``SHARED_CHECKS`` runs for every BSP,
and the dispatched :class:`~bakar.bsp_model.BspModel.doctor_extras`
adds the family-specific gates (``check_forks_linux_imx`` and friends
for NXP; the four ``check_ti_*`` functions for TI). Both ``bakar
doctor`` and the pre-flight gate inside ``bakar build`` consume the
same assembled list via :func:`run_all`.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

# ``is_path_on_nfs`` has no reader in this module. lock_gate calls it as
# ``mounts.is_path_on_nfs`` through the module, so there is no import cycle and
# no patch string aimed at this path; the name stays reachable here only for
# callers that still look it up on ``bakar.diagnostics``.
from bakar import build_layout, build_scope, cache_mounts, mounts, native_ledger, native_provenance, pin_state, probes
from bakar.bounded_probe import _resolve_bounded
from bakar.bsp_detect import is_meta_avocado_yaml

# ``resolve_buildtools_dir`` has no reader in this module and no production
# importer: setup/actions/tools.py imports it from ``bakar.buildtools``. The name
# stays reachable here for tests that still look it up at this path.
from bakar.buildtools import (
    BUILDTOOLS_DIR_ENV,
    BuildtoolsToolchain,
    detect_buildtools,
    resolve_buildtools_dir,  # noqa: F401
    resolve_oe_core_release_key,
)
from bakar.config import BuildConfig

# Only the names the staying ``check_uninative_leak`` reads as bare names.
# ``_read_elf`` and ``_HOST_LIB_DIRS`` are deliberately absent: a leak-scan stub
# left aimed at ``bakar.diagnostics`` must raise, because the alternative is the
# real reader walking an empty tree and passing its own "no leak" assertion.
# ``_VERNEED_HEADER`` is absent for the same reason - its only reader is
# ``elfscan`` itself, so a stub aimed at this path would have reached none while
# reading as though it had taken.
from bakar.elfscan import (
    _elf_reader,
    _leak_report,
    _scan_native_tree,
    _unchecked_note,
    _version_tuple,
)
from bakar.fmt import mask_endpoint, mask_url_userinfo, neutralize
from bakar.gitutil import git_stdout
from bakar.kas import parse_bblayers
from bakar.kas_wrapper import meta_avocado_wrapper_text
from bakar.log_text import join_bounded, one_line
from bakar.mounts import (
    _FS_NFS,
    _NFS_DELEG_WARN_THRESHOLD,
    _deleg_counts,
    _mount_entry_for_target,
    _mount_entry_in,
    is_path_on_nfs,  # noqa: F401
)

# Only the two underscore names have a reader left in this module. No
# production module reaches the rest through ``bakar.diagnostics``:
# ``cache_render``, ``commands/monitor``, ``commands/cluster_info``,
# ``steps/kas_pty`` and ``steps/kas_overlay`` import
# them from ``bakar.probes``, and tests/test_import_edges.py fails on any
# production module that imports a re-exported name from here. They stay only
# because tests still call or import them on this path (test_sccache_dist,
# test_cli_cluster_info, test_cli_monitor, test_cache_render,
# test_diagnostics_ccache, test_family_detection); none of those tests patches
# them here. A stub aimed at this path would reach no reader at all while
# reading as though it had taken, which is the failure the elfscan block above
# exists to prevent - and one the not-re-exported inventory cannot catch,
# because the name is present rather than absent. ``ClusterCapacity``,
# ``_parse_cluster_status`` and ``_build_daemon_report_from_stats`` were dropped
# for exactly that reason.
from bakar.probes import (
    BuildDaemonReport,  # noqa: F401
    CcacheReport,  # noqa: F401
    ClusterReport,  # noqa: F401
    _parse_cluster_capacity,
    _withhold_config_error,
    probe_build_daemon,  # noqa: F401
    probe_ccache,  # noqa: F401
    probe_cluster,  # noqa: F401
)
from bakar.setup.profile import _read_sysctl
from bakar.worktree import meta_avocado_checkout, meta_avocado_worktree

if TYPE_CHECKING:
    from bakar.bsp_model import BspModel
    from bakar.workspace import WorkspaceState


class Severity(StrEnum):
    BLOCK = "BLOCK"
    WARN = "WARN"
    INFO = "INFO"


class Status(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    SKIP = "SKIP"


@dataclass(frozen=True)
class CheckResult:
    name: str
    severity: Severity
    status: Status
    message: str
    fix_hint: str | None = None


# Wall-clock ceiling for a single pre-flight check run inside run_all's own
# thread. A check that reads a wedged NFS mount can otherwise hang the whole
# doctor run indefinitely; _POST_BUILD_CHECKS are exempt (see run_all).
_CHECK_DEADLINE_SECONDS = 180.0


@dataclass(frozen=True)
class CheckEvent:
    """Start/end instrumentation for one check, emitted to ``run_all``'s ``on_check``.

    ``status``/``severity`` are plain strings (``CheckResult.status.value`` /
    ``.severity.value``), not the enums, so a caller need not import
    ``Status``/``Severity`` to consume the callback. A timed-out check's end
    event carries ``status == "fail"`` - the same value an ordinary FAIL
    carries - because the event is always built from the one ``CheckResult``
    that got appended to ``results``, never from a distinct timeout state.
    """

    phase: str
    name: str
    status: str
    severity: str
    seconds: float


def _ok(name: str, severity: Severity, message: str) -> CheckResult:
    return CheckResult(name=name, severity=severity, status=Status.PASS, message=message)


def _fail(name: str, severity: Severity, message: str, fix_hint: str | None = None) -> CheckResult:
    return CheckResult(name=name, severity=severity, status=Status.FAIL, message=message, fix_hint=fix_hint)


def _skip(name: str, severity: Severity, message: str) -> CheckResult:
    return CheckResult(name=name, severity=severity, status=Status.SKIP, message=message)


def split_host_port(endpoint: str, default_port: int) -> tuple[str, int]:
    """Split a ``host:port`` endpoint; fall back to ``default_port`` when no numeric port.

    Shared by the cluster preflight checks and ``bakar monitor`` so a bare host
    like ``10.42.0.1`` probes the service's default port rather than failing to
    parse. Handles bracketed IPv6 literals (``[::1]:8686``) by stripping the
    brackets and reading the port after ``]:``, and bare IPv6 literals with no
    port (``::1``) by treating the whole string as the host instead of
    naively splitting on the last colon (which would chop a hextet off).

    Everything up to the last ``@`` is a credential and is dropped, so no probe
    hands a password to the name resolver.
    """
    endpoint = endpoint.rpartition("@")[2]
    if endpoint.startswith("["):
        closing = endpoint.find("]")
        if closing != -1:
            host = endpoint[1:closing]
            rest = endpoint[closing + 1 :]
            if rest.startswith(":") and rest[1:].isdigit():
                return host, int(rest[1:])
            return host, default_port
    if endpoint.count(":") > 1:
        # Bare IPv6 literal with no brackets and no port, e.g. "::1".
        return endpoint, default_port
    host, sep, port = endpoint.rpartition(":")
    if sep and port.isdigit():
        return host, int(port)
    return endpoint, default_port


# ---------------------------------------------------------------------------
# Shared checks (run for every BSP family)
# ---------------------------------------------------------------------------


# Per-family host-tool requirement tuples.
_REQUIRED_TOOLS_BY_FAMILY: dict[str, tuple[str, ...]] = {
    "nxp": ("repo", "kas", "python3"),
    "ti": ("git", "kas", "python3"),
    # qcom is a repo-manifest build that runs bitbake directly under the pinned
    # buildtools (no kas): only repo (sync) and python3 are gated.
    "qcom": ("repo", "python3"),
    # Generic mode does not run repo-tool or oe-layertool-setup.sh; kas
    # itself does any cloning the YAML asks for.
    "generic": ("kas", "python3"),
    # bitbake-setup workspaces are initialized externally; bakar only
    # translates their config to a kas YAML and runs kas. Same
    # toolset as generic - no repo/oe-layertool tools.
    "bbsetup": ("kas", "python3"),
}


# Extra HOSTTOOLS the avocado distro declares (gfortran in meta-avocado
# kas/base.yml, git-lfs in kas/extra/atecc.yml).
_AVOCADO_HOST_TOOLS: tuple[str, ...] = ("gfortran", "git-lfs")


def check_host_tools(cfg: BuildConfig) -> CheckResult:
    required = _REQUIRED_TOOLS_BY_FAMILY.get(
        cfg.bsp_family,
        _REQUIRED_TOOLS_BY_FAMILY["nxp"],
    )
    # Avocado declares extra HOSTTOOLS; without them on the host PATH bitbake
    # aborts at parse ("required tools ... unavailable in PATH").
    if cfg.is_meta_avocado:
        required += _AVOCADO_HOST_TOOLS
    missing = [t for t in required if shutil.which(t) is None]
    if missing:
        return _fail(
            "host-tools",
            Severity.BLOCK,
            f"missing on PATH: {', '.join(missing)}",
            fix_hint="Install with your package manager or `uv tool install kas`.",
        )
    # The family prefix names the SoC vendor tool set for nxp/ti; a generic
    # BYO build has no vendor, so drop it rather than surface the placeholder.
    prefix = "" if cfg.bsp_family == "generic" else f"{cfg.bsp_family.upper()} "
    return _ok(
        "host-tools",
        Severity.BLOCK,
        f"{prefix}required binaries present ({', '.join(required)})",
    )


def _find_local_bitbake_dir(cfg: BuildConfig) -> Path | None:
    """Return the workspace bitbake source directory if present, else None.

    Search order mirrors :func:`bakar.hashserv._find_binary`:
    1. ``cfg.bsp_bitbake_path``              - NXP (sources/poky/bitbake) / TI (sources/bitbake)
    2. ``<bsp_root>/layers/bitbake``         - some generic BYO layouts
    3. ``<bsp_root>/sources/bitbake``        - generic BYO (alternative)
    4. ``<bsp_root>/bitbake``               - workspace-root bitbake
    5. ``<bsp_root.parent>/bitbake``         - meta-avocado style (bsp_root = workspace/build-<stem>)
    """
    candidate = cfg.bsp_bitbake_path
    if (candidate / "bin" / "bitbake").is_file():
        return candidate
    for root in (cfg.bsp_root, cfg.bsp_root.parent):
        for subdir in ("layers", "sources", ""):
            bb = root / subdir / "bitbake" if subdir else root / "bitbake"
            if (bb / "bin" / "bitbake").is_file():
                return bb
    return None


def _parse_bitbake_version(output: str) -> tuple[int, ...] | None:
    """Parse a ``bitbake --version`` stdout string into a version tuple.

    Returns ``None`` when no version number can be extracted.

    Example::

        >>> _parse_bitbake_version("BitBake Build Tool Core version 2.8.0")
        (2, 8, 0)
    """
    m = re.search(r"(\d+(?:\.\d+)+)", output)
    if not m:
        return None
    try:
        return tuple(int(p) for p in m.group(1).split("."))
    except ValueError:
        return None


def _collect_layer_paths_for_check(cfg: BuildConfig) -> list[Path]:
    """Return all layer directories visible to the current kas composition.

    Calls :func:`bakar.kas.parse_bblayers` on ``cfg.bblayers_conf`` to get
    ``{repo: {layer, ...}}``.  For each repo, the resolved workspace root is
    tried in order:

    1. ``<bsp_root>/sources/<repo>``  - NXP / TI workspaces
    2. ``<bsp_root>/layers/<repo>``   - bbsetup workspaces

    Returns every immediate subdirectory of the resolved repo root that
    contains a ``conf/layer.conf`` file.  When ``cfg.bblayers_conf`` is
    ``None`` or does not exist, returns an empty list.
    """
    if cfg.bblayers_conf is None or not cfg.bblayers_conf.is_file():
        return []

    layer_paths: list[Path] = []
    for repo in parse_bblayers(cfg.bblayers_conf):
        sources_path = cfg.bsp_root / "sources" / repo
        layers_path = cfg.bsp_root / "layers" / repo
        if sources_path.is_dir():
            repo_root = sources_path
        elif layers_path.is_dir():
            repo_root = layers_path
        else:
            continue
        layer_paths.extend(
            child
            for child in sorted(repo_root.iterdir())
            if child.is_dir() and (child / "conf" / "layer.conf").is_file()
        )
    return layer_paths


# Compiled regex for deprecated underscore override syntax.
# Matches variable assignments (VAR_append = ...) and function definitions
# (do_install_append() {). Variable names may contain ${...} expansions such
# as FILES_${PN}_append. Does NOT match colon-form overrides.
_OVERRIDE_SYNTAX_RE = re.compile(
    r"^\s*([\w${}]+)_(append|prepend|remove|class-native|class-nativesdk)"
    r"(\s*(?:\?\?=|\?=|:=|\+=|\.=|=\.|=|\(\s*\)\s*\{|\s*\{))",
    re.MULTILINE,
)


def check_override_syntax(cfg: BuildConfig) -> CheckResult:
    """Block (or warn) when recipe/conf files use the deprecated underscore override form.

    Scarthgap (bitbake >= 2.8) rejects ``VAR_append``, ``VAR_prepend``,
    ``VAR_remove``, ``VAR_class-native``, and ``VAR_class-nativesdk`` at
    parse time with a hard ``bb.fatal``. This check surfaces the problem
    before the build starts.

    Gated on the local bitbake version: skipped when the workspace is not
    yet synced, the binary is absent, or the detected version is < 2.8.

    Severity: BLOCK for ``.bb``/``.bbappend``/``.inc``; WARN for ``.conf``.
    """
    name = "override-syntax"

    # --- version gate ---
    bb_dir = _find_local_bitbake_dir(cfg)
    if bb_dir is None:
        return _skip(name, Severity.WARN, "bitbake binary not found (workspace not synced?)")

    try:
        result = subprocess.run(  # pragma: no cover
            [str(bb_dir / "bin" / "bitbake"), "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return _skip(name, Severity.WARN, f"bitbake --version failed: {exc}")

    ver = _parse_bitbake_version(result.stdout)  # pragma: no cover
    if ver is None or ver < (2, 8):  # pragma: no cover
        return _skip(  # pragma: no cover
            name,
            Severity.WARN,
            f"bitbake version {ver} < 2.8; override-syntax check not applicable",
        )

    # --- collect layer paths ---
    layer_paths = _collect_layer_paths_for_check(cfg)
    if not layer_paths:
        return _skip(name, Severity.WARN, "no layer paths found")

    # --- scan recipe files (BLOCK) then conf files (WARN) ---
    recipe_extensions = ("*.bb", "*.bbappend", "*.inc")
    conf_extensions = ("*.conf",)

    for layer_path in layer_paths:
        for glob in recipe_extensions:
            for file_path in sorted(layer_path.rglob(glob)):
                try:
                    content = file_path.read_text(errors="replace")
                except OSError:
                    continue
                m = _OVERRIDE_SYNTAX_RE.search(content)
                if m:
                    line_no = content[: m.start()].count("\n") + 1
                    matched = m.group(0).strip()
                    return _fail(
                        name,
                        Severity.BLOCK,
                        f"{file_path}:{line_no}: {matched}",
                        fix_hint="Use colon form: VAR:append, VAR:prepend, VAR:remove",
                    )

    for layer_path in layer_paths:
        for glob in conf_extensions:
            for file_path in sorted(layer_path.rglob(glob)):
                try:
                    content = file_path.read_text(errors="replace")
                except OSError:
                    continue
                m = _OVERRIDE_SYNTAX_RE.search(content)
                if m:
                    line_no = content[: m.start()].count("\n") + 1
                    matched = m.group(0).strip()
                    return _fail(
                        name,
                        Severity.WARN,
                        f"{file_path}:{line_no}: {matched}",
                        fix_hint="Use colon form: VAR:append, VAR:prepend, VAR:remove",
                    )

    return _ok(name, Severity.BLOCK, "no deprecated underscore override syntax found")


def check_cache_dirs(cfg: BuildConfig) -> CheckResult:
    sstate_env = os.environ.get("SSTATE_DIR", "")
    dl_env = os.environ.get("DL_DIR", "")
    configured = {k: Path(v) for k, v in (("SSTATE_DIR", sstate_env), ("DL_DIR", dl_env)) if v}
    if not configured:
        return _ok("cache-dirs", Severity.BLOCK, "SSTATE_DIR/DL_DIR not set; using kas defaults")
    missing = [str(p) for p in configured.values() if not p.is_dir() or not os.access(p, os.W_OK)]
    if missing:
        return _fail(
            "cache-dirs",
            Severity.BLOCK,
            f"missing or not writable: {', '.join(missing)}",
            fix_hint="mkdir -p the paths above and chown them to $USER",
        )
    return _ok("cache-dirs", Severity.BLOCK, ", ".join(f"{k}={v}" for k, v in configured.items()))


def check_sysctl(cfg: BuildConfig) -> CheckResult:
    keys = {
        "fs.inotify.max_user_instances": (cfg.host_inotify_instances, Severity.WARN),
        "fs.inotify.max_user_watches": (cfg.host_inotify_watches, Severity.WARN),
        "vm.swappiness": (cfg.host_swappiness_max, Severity.INFO),  # check as "<= threshold"
    }
    issues: list[str] = []
    worst_sev = Severity.INFO
    for key, (threshold, sev) in keys.items():
        value = _read_sysctl(key)
        if value is None:
            issues.append(f"{key}: unreadable")
            worst_sev = _max_sev(worst_sev, sev)
            continue
        if key == "vm.swappiness":
            if value > threshold:
                issues.append(f"{key}={value} (>{threshold})")
                worst_sev = _max_sev(worst_sev, sev)
        else:
            if value < threshold:
                issues.append(f"{key}={value} (<{threshold})")
                worst_sev = _max_sev(worst_sev, sev)
    if issues:
        return _fail(
            "sysctl",
            worst_sev,
            "; ".join(issues),
            fix_hint=(
                "Write /etc/sysctl.d/99-yocto.conf with\n"
                "  fs.inotify.max_user_instances = 8192\n"
                "  fs.inotify.max_user_watches = 1048576\n"
                "  vm.swappiness = 10\n"
                "and run `sudo sysctl --system`."
            ),
        )
    return _ok("sysctl", Severity.WARN, "inotify/swappiness sane")


def check_userns(cfg: BuildConfig) -> CheckResult:
    """Warn when the host keeps BitBake from using unprivileged user namespaces.

    BitBake cuts a task off the network inside one. A setting the kernel does
    not have reads as None and counts as unrestricted.
    """
    fails = "BitBake tasks can fail unless an AppArmor profile allows user namespaces"
    leaks = "a task can keep network access, and BitBake does not say so"
    restrictions = (
        ("kernel.apparmor_restrict_unprivileged_userns", 1, fails),
        ("kernel.unprivileged_userns_clone", 0, leaks),
        ("user.max_user_namespaces", 0, leaks),
    )
    found = [(key, value, outcome) for key, value, outcome in restrictions if _read_sysctl(key) == value]
    if found:
        return _fail(
            "userns",
            Severity.WARN,
            "; ".join(f"{key}={value}: {outcome}" for key, value, outcome in found),
            fix_hint="Change " + ", ".join(key for key, _, _ in found) + " with sysctl to allow user namespaces.",
        )
    return _ok("userns", Severity.WARN, "unprivileged user namespaces are not restricted")


def _device_freed_by_removing(tree: Path | None) -> int | None:
    """Device whose space the removal of ``tree`` frees: none for a link, which keeps its target."""
    if tree is None:
        return None
    try:
        st = tree.lstat()
    except OSError:
        return None
    return st.st_dev if stat.S_ISDIR(st.st_mode) else None


def _on_one_btrfs_pool(a: Path, b: Path) -> bool:
    """Whether the mount table puts both paths on btrfs with the same source device.

    Subvolumes of one pool have different ``st_dev`` values. Anything the table
    does not settle counts as separate. Sizes are no evidence: two disks can match.
    """
    try:
        mounts_raw = Path("/proc/mounts").read_text()
    except OSError:
        return False
    sources: list[str] = []
    for target in _resolve_bounded([a, b]).values():
        entry = None if target is None else _mount_entry_for_target(mounts_raw, target)
        if entry is None or entry[2] != "btrfs":
            return False
        sources.append(entry[0])
    return len(set(sources)) == 1


def check_disk_free(cfg: BuildConfig, *, removed_tree: Path | None = None) -> CheckResult:
    """Each checked mount needs at least ``cfg.disk_free_threshold_gb`` free.

    sstate and downloads paths are the ones the build uses: a non-empty
    ``SSTATE_DIR`` / ``DL_DIR`` env var wins, else ``cfg.sstate_dir`` /
    ``cfg.dl_dir``. Candidates that do not exist are skipped, and candidates
    that resolve to a filesystem device already checked (by
    ``os.stat().st_dev``) are deduplicated so a workspace and sstate dir on
    the same partition are measured once.

    qcom builds inside ``qcom/``, which may be its own mount, so that directory
    is measured in place of the workspace once it exists.

    ``removed_tree`` is a directory the caller is about to remove: the device
    that holds it, and any mount of the same btrfs pool, is not judged, because
    the removal frees space there.
    """
    sstate = os.environ.get("SSTATE_DIR") or cfg.sstate_dir
    dl = os.environ.get("DL_DIR") or cfg.dl_dir
    workspace = cfg.bsp_root if cfg.bsp_family == "qcom" and cfg.bsp_root.exists() else cfg.workspace
    candidates = [
        ("workspace", workspace),
        *([("sstate", Path(sstate))] if sstate else []),
        *([("downloads", Path(dl))] if dl else []),
    ]
    low: list[str] = []
    freed_dev = _device_freed_by_removing(removed_tree)
    seen_devs: set[int] = set() if freed_dev is None else {freed_dev}
    for label, named in candidates:
        # A dry run of a new preset has not created the workspace; its disk still counts.
        if label != "workspace" and not named.exists():
            continue
        path = next((p for p in (named, *named.parents) if p.exists()), named)
        try:
            dev = os.stat(path).st_dev
        except OSError:
            continue
        if dev in seen_devs:
            continue
        seen_devs.add(dev)
        st = shutil.disk_usage(path)
        free_gb = st.free / (1024**3)
        if free_gb < cfg.disk_free_threshold_gb:
            if removed_tree is not None and freed_dev is not None and _on_one_btrfs_pool(removed_tree, path):
                continue
            low.append(f"{label}@{path} free={free_gb:.1f}G < {cfg.disk_free_threshold_gb:g}G threshold")
    if low:
        return _fail(
            "disk-free",
            Severity.BLOCK,
            "; ".join(low),
            fix_hint="Remove stale build artifacts or sstate slices.",
        )
    return _ok("disk-free", Severity.BLOCK, f">= {cfg.disk_free_threshold_gb:.0f}G free on each checked mount")


def _swap_free_kb_by_kind() -> tuple[int, int]:
    """Split free swap into ``(disk_kb, zram_kb)`` from ``/proc/swaps``.

    zram swap is RAM-backed, so counting it toward the host memory budget
    double-counts physical RAM. Disk-backed swap is genuine extra capacity, so
    the two kinds are summed separately and only disk swap feeds the floor.
    """
    try:
        lines = Path("/proc/swaps").read_text().splitlines()
    except OSError:
        return (0, 0)
    disk_kb = 0
    zram_kb = 0
    for line in lines[1:]:  # skip the header row
        parts = line.split()
        if len(parts) < 4:
            continue
        name, size_kb, used_kb = parts[0], parts[2], parts[3]
        try:
            free_kb = int(size_kb) - int(used_kb)
        except ValueError:
            continue
        if name.startswith("/dev/zram"):
            zram_kb += free_kb
        else:
            disk_kb += free_kb
    return (disk_kb, zram_kb)


def check_memory(cfg: BuildConfig) -> CheckResult:
    avail_kb = 0
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            avail_kb = int(line.split()[1])
            break
    disk_kb, zram_kb = _swap_free_kb_by_kind()
    total_mb = (avail_kb + disk_kb) / 1024
    detail = f"available={avail_kb / (1024**2):.1f}G + disk-swap={disk_kb / (1024**2):.1f}G"
    if zram_kb:
        detail += f" (zram {zram_kb / (1024**2):.1f}G excluded: RAM-backed)"
    if total_mb < cfg.host_mem_min_gb * 1024:
        return _fail(
            "memory",
            Severity.WARN,
            f"{detail} (<{cfg.host_mem_min_gb:g}G)",
            fix_hint="Close RAM-heavy apps before starting a big bitbake run.",
        )
    return _ok("memory", Severity.WARN, detail)


def check_bitbake_override(cfg: BuildConfig) -> CheckResult:
    """Report whether the upstream-bitbake override is in place.

    Runs for both BSP families: ``override_status(cfg)`` reads from
    ``cfg.bsp_bitbake_path`` (NXP: ``sources/poky/bitbake``; TI:
    ``sources/bitbake``) and ``cfg.bsp_root / upstream-bitbake``.
    """
    from bakar.steps.bitbake_override import status as override_status

    st = override_status(cfg)
    detail_parts: list[str] = [st.detail]
    if st.branch:
        detail_parts.append(f"branch={st.branch}")
    if st.sha:
        detail_parts.append(f"sha={st.sha}")
    if st.upstream_version:
        detail_parts.append(f"upstream={st.upstream_version}")
    detail = " ".join(detail_parts)

    if st.state == "active":
        return _ok("bitbake-override", Severity.INFO, detail)
    if st.state == "stale":
        return _fail(
            "bitbake-override",
            Severity.INFO,
            detail,
            fix_hint="Run `bakar bitbake-override --apply` (or it auto-applies on `bakar build`).",
        )
    if st.state == "disabled":
        return _skip("bitbake-override", Severity.INFO, st.detail)
    return _skip("bitbake-override", Severity.INFO, detail)


# ---------------------------------------------------------------------------
# NXP-only checks
# ---------------------------------------------------------------------------


def check_forks_linux_imx(cfg: BuildConfig) -> CheckResult:
    path = cfg.workspace / "nxp" / "forks" / "linux-imx"
    if not path.is_dir():
        return _fail(
            "forks-linux-imx",
            Severity.INFO,
            "forks/linux-imx absent; kernel fetch will go over the network",
            fix_hint=f"git clone https://github.com/varigit/linux-imx {path}",
        )
    return _ok("forks-linux-imx", Severity.INFO, "present (PREMIRROR will use it)")


def _manifest_difference_hint(cfg: BuildConfig, state: WorkspaceState) -> str:
    """What becomes of a non-blocking difference; promises a sync only when this run does one."""
    from bakar.workspace import manifest_repair_advice

    if cfg.kas_yaml_override is not None:
        return "A build from your own kas YAML does not sync, so the difference stays."
    if not cfg.skip_sync:
        return "`bakar build` will force a full re-sync to reconcile."
    if state.manifest_blocks_sync:
        return manifest_repair_advice(cfg, state)
    return "With `--skip-sync` the difference stays until `bakar sync` runs."


def check_manifest_consistency(cfg: BuildConfig) -> CheckResult:
    """Report when the requested manifest/branch/repo URL or the on-disk checkouts drift from .repo/.

    Imported inside the function to keep the workspace/diagnostics
    dependency direction one-way.
    """
    from bakar.workspace import (
        ManifestReadError,
        detect,
        manifest_repair_advice,
        parse_manifest_pins,
        repo_url_difference,
    )

    state = detect(cfg)
    error = state.manifest_error if state.manifest_blocks_sync else None
    if cfg.skip_sync:
        # No sync will run, so only a build that reads the manifest needs it: an NXP
        # one, which then needs it as it is, missing included. A Qualcomm one does not.
        error = None
        if cfg.bsp_family == "nxp":
            try:
                parse_manifest_pins(cfg.manifest_path)
            except ManifestReadError as exc:
                error = str(exc)
    # A build from the user's own kas YAML neither syncs nor reads the manifest.
    if error is not None and cfg.kas_yaml_override is None:
        return _fail("manifest", Severity.BLOCK, error, fix_hint=manifest_repair_advice(cfg, state))
    if not state.repo_initialized:
        return _skip("manifest", Severity.INFO, ".repo/ missing (first run)")
    issues: list[str] = []
    if state.manifest_error is not None:
        issues.append(state.manifest_error)
    if state.manifest_mismatch:
        issues.append(f"manifest tracked={state.repo_manifest_include!r} requested={cfg.manifest!r}")
    if state.branch_mismatch:
        issues.append(f"branch tracked={state.repo_manifests_branch!r} requested={cfg.repo_branch!r}")
    if state.sha_drift:
        sample = ", ".join(p for p, _, _ in state.sha_drift[:3])
        issues.append(f"{len(state.sha_drift)} pinned SHA drift (e.g. {sample})")
    if state.sync_incomplete:
        issues.append("the last repo sync did not finish")
    if state.missing_projects:
        sample = ", ".join(state.missing_projects[:3])
        issues.append(f"{len(state.missing_projects)} manifest project(s) not checked out (e.g. {sample})")
    if state.repo_broken:
        issues.append(".repo/manifest.xml unreadable")
    hints = [_manifest_difference_hint(cfg, state)] if issues or state.new_repo_url else []
    url = repo_url_difference(cfg)
    if url is not None:
        issues.append(f"repo URL {url.masked()}")
        if not url.explicit:
            how = "add a vendor entry with repo_url" if cfg.bsp_family == "qcom" else "set BAKAR_REPO_URL"
            hints.append(f"A sync keeps the old repo URL; {how} to switch.")
    if issues:
        return _fail("manifest", Severity.INFO, "; ".join(issues), fix_hint=" ".join(hints))
    # Qualcomm pins its layers in included manifests, which the drift check does not read.
    unread = " (included manifests not checked)" if cfg.bsp_family == "qcom" else ""
    return _ok("manifest", Severity.INFO, f"matches .repo/ state{unread}")


def check_git_object_cache(cfg: BuildConfig) -> CheckResult:
    """Report bare git-object cache size under .repo/project-objects/."""
    cache_root = cfg.workspace / "nxp" / ".repo" / "project-objects"
    if not cache_root.is_dir():
        return _skip("git-cache", Severity.INFO, ".repo/project-objects/ absent (pre-bootstrap)")
    entries: list[tuple[str, int]] = []
    total = 0
    for entry in cache_root.iterdir():
        if not entry.name.endswith(".git"):
            continue
        size = _dir_size(entry)
        total += size
        entries.append((entry.name, size))
    if not entries:
        return _skip("git-cache", Severity.INFO, "no *.git entries under .repo/project-objects/")
    entries.sort(key=lambda item: item[1], reverse=True)
    top = ", ".join(f"{name.removesuffix('.git')}={_fmt_size(size)}" for name, size in entries[:5])
    return _ok(
        "git-cache",
        Severity.INFO,
        f"{_fmt_size(total)} across {len(entries)} repos (top: {top})",
    )


# ---------------------------------------------------------------------------
# TI-only checks (Phase A skeletons; no behavior change for NXP builds)
# ---------------------------------------------------------------------------


def check_ti_layertool_present(cfg: BuildConfig) -> CheckResult:
    """Confirm ``ti/oe-layertool/oe-layertool-setup.sh`` is on disk."""
    script = cfg.workspace / "ti" / "oe-layertool" / "oe-layertool-setup.sh"
    if not script.is_file():
        return _fail(
            "ti-layertool",
            Severity.BLOCK,
            f"{script} missing - bakar cannot populate ti/sources/ without it",
            fix_hint=(
                "git clone -b master_var01 https://github.com/varigit/oe-layersetup "
                f"{cfg.workspace / 'ti' / 'oe-layertool'}"
            ),
        )
    return _ok("ti-layertool", Severity.BLOCK, "oe-layertool-setup.sh present")


def check_ti_layertool_config_consistency(cfg: BuildConfig) -> CheckResult:
    """Compare ``ti/conf/active-config.txt`` (last applied) against the
        requested config filename. SKIP on first run before any populate
    has succeeded; FAIL on drift so ``bakar build`` knows to force a
        re-populate.
    """
    tracked = cfg.workspace / "ti" / "conf" / "active-config.txt"
    if not tracked.is_file():
        return _skip("ti-config", Severity.INFO, "active-config.txt absent (first run)")
    try:
        recorded = tracked.read_text(encoding="utf-8").strip()
    except OSError as exc:
        return _fail("ti-config", Severity.INFO, f"unreadable: {exc}")
    if recorded != cfg.manifest:
        return _fail(
            "ti-config",
            Severity.INFO,
            f"tracked={recorded!r} requested={cfg.manifest!r}",
            fix_hint="`bakar build` will re-run oe-layertool-setup.sh to reconcile.",
        )
    return _ok("ti-config", Severity.INFO, f"matches {recorded}")


def check_forks_ti_linux_kernel(cfg: BuildConfig) -> CheckResult:
    """Mirror :func:`check_forks_linux_imx` for the TI kernel fork."""
    path = cfg.workspace / "ti" / "forks" / "ti-linux-kernel"
    if not path.is_dir():
        return _fail(
            "forks-ti-linux-kernel",
            Severity.INFO,
            "ti/forks/ti-linux-kernel absent; kernel fetch will go over the network",
            fix_hint=(
                f"git clone -b ti-linux-6.12.y_11.00.09.04_var01 https://github.com/varigit/ti-linux-kernel {path}"
            ),
        )
    return _ok("forks-ti-linux-kernel", Severity.INFO, "present (PREMIRROR will use it)")


def check_forks_ti_u_boot(cfg: BuildConfig) -> CheckResult:
    """Mirror :func:`check_forks_linux_imx` for the TI u-boot fork."""
    path = cfg.workspace / "ti" / "forks" / "ti-u-boot"
    if not path.is_dir():
        return _fail(
            "forks-ti-u-boot",
            Severity.INFO,
            "ti/forks/ti-u-boot absent; u-boot fetch will go over the network",
            fix_hint=(f"git clone -b ti-u-boot-2025.01_11.00.09.04_var01 https://github.com/varigit/ti-u-boot {path}"),
        )
    return _ok("forks-ti-u-boot", Severity.INFO, "present (PREMIRROR will use it)")


# Bitbake thread knobs the tuning overlay derives from NPROC. A user
# local_conf_header section can re-assign them; _thread_var_overrides
# detects when such an assignment wins over the overlay's NPROC line.
_THREAD_VAR_RE = re.compile(
    r"^\s*(BB_NUMBER_THREADS|BB_NUMBER_PARSE_THREADS|PARALLEL_MAKE)\s*(\?\?=|\?=|:=|\+=|\.=|=)\s*(.*?)\s*$",
    re.MULTILINE,
)


def _thread_var_overrides(local_conf: Path) -> dict[str, str]:
    """Return ``{var: value}`` for thread vars whose winning assignment ignores NPROC.

    kas merges every ``local_conf_header`` section (user yaml and bakar
    tuning overlay alike) into ``local.conf``, so scanning that file with
    last-assignment-wins semantics resolves section ordering empirically
    instead of guessing kas merge order. The tuning overlay's own lines
    derive from NPROC (``${@os.environ.get('NPROC', ...)}``); when the
    last assignment of a variable still references NPROC, the overlay
    won and there is no override to report.

    Weak (``?=``/``??=``) and append (``+=``/``.=``) operators are skipped:
    a weak assignment never beats the overlay's plain ``=`` regardless of
    position, and appends to a thread count are malformed config rather
    than a deliberate override. Returns ``{}`` when ``local.conf`` does
    not exist yet (pre-first-build).
    """
    try:
        text = local_conf.read_text()
    except OSError:
        return {}
    non_comment = "\n".join(line for line in text.splitlines() if not re.match(r"^\s*#", line))
    winners: dict[str, str] = {}
    for m in _THREAD_VAR_RE.finditer(non_comment):
        var, op, value = m.group(1), m.group(2), m.group(3)
        if op not in ("=", ":="):
            continue
        winners[var] = value.strip().strip('"').strip("'")
    return {var: value for var, value in winners.items() if "NPROC" not in value and not value.startswith("${@")}


def check_nproc(cfg: BuildConfig) -> CheckResult:
    """Report the NPROC base and the effective bitbake thread settings.

    The tuning overlay maps the build threads to NPROC unless a config.toml
    [build] override is set: ``bb_number_threads`` drives BB_NUMBER_THREADS and
    BB_NUMBER_PARSE_THREADS (exported as BAKAR_BB_NUMBER_THREADS), and
    ``parallel_make`` drives PARALLEL_MAKE (exported as BAKAR_PARALLEL_MAKE),
    decoupled from NPROC. ``cfg.nproc`` overrides the auto-detected NPROC base.
    The effective values shown here are what bitbake will actually use - unless
    a user conf section re-assigns one of the knobs after the tuning section, in
    which case the local.conf value wins and is shown with a marker.
    """
    # Match _build_env's NPROC precedence: a non-empty live env var wins over
    # cfg.nproc, which wins over the cpu_count auto-detect. The truthiness check
    # treats an exported-but-empty NPROC ("") as unset, exactly as _build_env
    # does, so the doctor and the build never disagree on the value bitbake uses.
    if os.environ.get("NPROC"):
        nproc, source = os.environ["NPROC"], "from environment"
    elif cfg.nproc is not None:
        nproc, source = str(cfg.nproc), "from config.toml"
    else:
        nproc, source = str(os.cpu_count() or 16), "auto-detected; override with $NPROC"
    overrides = _thread_var_overrides(cfg.bsp_root / cfg.build_dir_name / "conf" / "local.conf")
    threads_default = str(cfg.bb_number_threads) if cfg.bb_number_threads is not None else nproc
    make_default = f"-j {cfg.parallel_make}" if cfg.parallel_make is not None else f"-j {nproc}"

    def knob(var: str, default: str) -> str:
        if var in overrides:
            return f"{overrides[var]} (local.conf override)"
        return default

    tasks = knob("BB_NUMBER_THREADS", threads_default)
    parse = knob("BB_NUMBER_PARSE_THREADS", threads_default)
    make = knob("PARALLEL_MAKE", make_default)
    threads = f"{tasks} bitbake tasks, {parse} parse threads, make {make}"
    return _ok("nproc", Severity.INFO, f"NPROC={nproc} ({source}) -> {threads}")


_UNESCAPED_TAG_RE = re.compile(r"(?<!\\)((?:\\\\)*)(\[[a-z#/@][^\[]*?\])")


def markup_safe(text: str) -> str:
    """Escape ``text`` for a markup-enabled Rich console, once, at the print site.

    ``CheckResult.message`` and ``fix_hint`` hold plain text so JSON and
    ``diagnosis.txt`` carry no backslashes; every Rich sink calls this instead.
    Idempotent over text a caller already neutralized (``bakar.fmt.neutralize``
    escapes untrusted names in place): a tag-like token preceded by an odd number
    of backslashes is already escaped and is left alone rather than escaped twice
    into a visible backslash. Rich reads backslashes before a tag in pairs, so a
    token preceded by an even number (none included) is a live tag: each pair is
    doubled and one more backslash is added, which prints that text as recorded.
    Two limits: Rich drops the backslash of a lone ``\\[`` whether or not a tag
    follows, and an odd run before a tag loses one backslash (the already-escaped
    reading), so such text is not printed byte for byte.
    """
    return _UNESCAPED_TAG_RE.sub(lambda m: m.group(1) * 2 + "\\" + m.group(2), text)


def _with_manual_clear(hint: str, marker: Path | None) -> str:
    """Append the marker path and manual-clear sentence to ``hint``."""
    if marker is None:
        return hint
    from bakar.lock_gate import manual_clear_hint

    return f"{hint}. {manual_clear_hint(marker)}"


def check_bitbake_locks(cfg: BuildConfig, *, read_only: bool = False) -> CheckResult:
    """Remove stale bitbake lock and socket files and report the result.

    Defers entirely to :func:`bakar.steps.kas_build.clear_stale_bitbake_locks`,
    which is the host-aware lock authority: on a shared NFS TOPDIR a "stale"
    lock may belong to a live build on a peer fleet node, so ownership is
    checked before any removal happens. This check has no probe or unlink
    logic of its own - it just renders the returned
    :class:`bakar.lock_gate.LockClearOutcome` as a :class:`CheckResult`.

    ``read_only`` removes nothing and still blocks on a lock a build holds.
    """
    from bakar.steps.kas_build import clear_stale_bitbake_locks

    outcome = clear_stale_bitbake_locks(cfg, remove=False) if read_only else clear_stale_bitbake_locks(cfg)
    refusal = outcome.refusal

    if refusal is not None:
        if refusal.reason == "held-locally":
            return _fail(
                "bitbake-locks",
                Severity.BLOCK,
                f"bitbake.lock held by PID {refusal.pid} - another build is running",
                fix_hint="wait for the running build to finish or kill it, then re-run doctor",
            )
        if refusal.reason == "peer-held":
            return _fail(
                "bitbake-locks",
                Severity.BLOCK,
                f"bitbake.lock held by {refusal.host or 'unknown host'} (peer node) - a build is running there"
                + (f" (marker {refusal.marker})" if refusal.marker is not None else ""),
                fix_hint=_with_manual_clear(
                    "wait for the peer build, or build a different machine/TOPDIR", refusal.marker
                ),
            )
        # unattributable (shared-inaction routes through the _ok path above,
        # not this BLOCK branch)
        return _fail(
            "bitbake-locks",
            Severity.BLOCK,
            "bitbake.lock ownership could not be confirmed on a shared filesystem",
            fix_hint=_with_manual_clear(
                "verify no fleet node is building this TOPDIR, "
                "then remove bitbake.lock/bitbake.sock/hashserve.sock manually",
                refusal.marker,
            ),
        )

    if outcome.removed:
        names = ", ".join(p.name for p in outcome.removed)
        if outcome.note:
            return _ok("bitbake-locks", Severity.BLOCK, f"stale files removed: {names} ({outcome.note})")
        return _ok("bitbake-locks", Severity.BLOCK, f"stale files removed: {names}")

    if read_only:
        return _ok("bitbake-locks", Severity.BLOCK, "no active build found; stale files, if any, were left in place")

    return _ok("bitbake-locks", Severity.BLOCK, "no stale locks or sockets")


# ---------------------------------------------------------------------------
# bbsetup-only checks
# ---------------------------------------------------------------------------


def check_bbsetup_initialized(cfg: BuildConfig) -> CheckResult:
    """Confirm the bitbake-setup workspace was initialized.

    A ``bitbake-setup init`` run writes ``config/config-upstream.json``
    and ``build/init-build-env`` under the setup dir. Either being absent
    means the workspace is not ready for a bakar build.
    """
    config_json = cfg.bsp_root / "config" / "config-upstream.json"
    init_env = cfg.bsp_root / "build" / "init-build-env"
    missing = [str(p) for p in (config_json, init_env) if not p.exists()]
    if missing:
        return _fail(
            "bbsetup-init",
            Severity.BLOCK,
            f"workspace not initialized; missing: {', '.join(missing)}",
            fix_hint="Run `bitbake-setup init` to initialize the workspace, then retry.",
        )
    return _ok("bbsetup-init", Severity.BLOCK, "config-upstream.json and build/init-build-env present")


def check_bbsetup_config_sources(cfg: BuildConfig) -> CheckResult:
    """Confirm ``config-upstream.json`` carries a non-empty ``data.sources`` block."""
    config_json = cfg.bsp_root / "config" / "config-upstream.json"
    try:
        data = json.loads(config_json.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        return _fail(
            "bbsetup-sources",
            Severity.BLOCK,
            f"config-upstream.json unreadable: {exc}",
            fix_hint="Re-run `bitbake-setup init` to regenerate config/config-upstream.json.",
        )
    sources = data.get("data", {}).get("sources", {})
    if not sources:
        return _fail(
            "bbsetup-sources",
            Severity.BLOCK,
            "config-upstream.json data.sources is empty or absent",
            fix_hint="Re-run `bitbake-setup init` to regenerate config/config-upstream.json.",
        )
    return _ok("bbsetup-sources", Severity.BLOCK, f"{len(sources)} source(s) in data.sources")


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


CheckFunc = Callable[[BuildConfig], CheckResult]


def _read_psi_avg10(resource: str) -> float | None:
    """Return the ``some avg10=`` value from ``/proc/pressure/<resource>``.

    Returns None when the file is absent, unreadable, or the expected
    field is missing - covers kernels without PSI support and containers
    that lack access to the host procfs.
    """
    try:
        text = Path(f"/proc/pressure/{resource}").read_text()
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("some "):
            for field in line.split():
                if field.startswith("avg10="):
                    try:
                        return float(field.split("=", 1)[1])
                    except ValueError:
                        return None
    return None


def check_psi_support(cfg: BuildConfig) -> CheckResult:
    """Check whether PSI throttling is available and configured."""
    name = "psi_support"
    available = _read_psi_avg10("cpu") is not None
    any_set = any(v is not None for v in (cfg.pressure_max_cpu, cfg.pressure_max_io, cfg.pressure_max_memory))

    if not available and any_set:
        return _fail(
            name,
            Severity.WARN,
            "PSI throttling configured in config.toml but kernel lacks /proc/pressure support",
        )
    if not available:
        return _skip(name, Severity.INFO, "PSI not available on this kernel; throttling disabled")
    if not any_set:
        # The hint depends on whether auto-calibration is already on: when it
        # is, the missing thresholds just mean no calibrated build has
        # completed yet, and suggesting the user set the flag they already
        # set reads as a contradiction.
        if cfg.psi_autocalibrate:
            return _skip(
                name,
                Severity.INFO,
                "PSI available; auto-calibration on, thresholds written after the next successful build",
            )
        return _skip(
            name,
            Severity.INFO,
            "PSI available; no thresholds configured (set [build] psi_autocalibrate = true to tune)",
        )
    active = ", ".join(
        f"{k}={v}"
        for k, v in (
            ("cpu", cfg.pressure_max_cpu),
            ("io", cfg.pressure_max_io),
            ("memory", cfg.pressure_max_memory),
        )
        if v is not None
    )
    return _ok(name, Severity.INFO, f"PSI throttling active: {active}")


def check_systemd_scope(cfg: BuildConfig) -> CheckResult:
    """Verify the build's ``systemd --user`` scope can actually be created.

    When scoping is enabled (the default) but no user manager is reachable
    (missing ``XDG_RUNTIME_DIR``/``DBUS_SESSION_BUS_ADDRESS``, a container
    without systemd, an SSH session with no live user instance),
    :func:`build_scope.wrap_build_command` silently falls back to an UNWRAPPED
    launch: the build still runs, but loses the session-survival and
    oom-victim protections the scope provides. Surface that fallback here so it
    is visible before the build rather than a silent gap.
    """
    name = "systemd-scope"
    if not cfg.scope:
        return _skip(name, Severity.INFO, "build scope disabled (--no-scope / [build] scope = false)")
    if build_scope.systemd_run_available():
        return _ok(name, Severity.INFO, "systemd --user scope available; build will run scoped")
    missing = [k for k in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS") if not os.environ.get(k)]
    detail = f" ({', '.join(missing)} unset)" if missing else ""
    return _fail(
        name,
        Severity.WARN,
        f"scope enabled but 'systemd-run --user --scope' cannot reach a user manager{detail}; "
        "build will run UNSCOPED (no session-survival or oom protection)",
        fix_hint="ensure a systemd --user instance is running (loginctl enable-linger), "
        "or set [build] scope = false to silence this",
    )


# The cgroup v2 unified hierarchy exposes this file; cgroup v1/hybrid does not.
_CGROUP2_CONTROLLERS = Path("/sys/fs/cgroup/cgroup.controllers")


def check_cgroup_v2(cfg: BuildConfig) -> CheckResult:
    """Warn when scope resource controls are set on a non-unified cgroup host.

    bakar's scope memory/CPU/IO controls are cgroup v2 properties
    (``MemoryMax``/``CPUWeight``/``IOWeight``). On a cgroup v1 or hybrid host
    the unified controller file is absent, so systemd cannot apply them as
    documented and the knobs are silently ineffective. Only meaningful when
    scoping is on AND a resource control is actually configured; a
    survival-only scope (all controls off) needs no controllers, so the cgroup
    version is irrelevant there.
    """
    name = "cgroup-v2"
    controls_set = (
        cfg.scope_memory_max > 0 or cfg.scope_memory_high > 0 or cfg.scope_cpu_weight > 0 or cfg.scope_io_weight > 0
    )
    if not cfg.scope or not controls_set:
        return _skip(name, Severity.INFO, "no scope resource controls configured; cgroup version irrelevant")
    if _CGROUP2_CONTROLLERS.exists():
        return _ok(name, Severity.INFO, "cgroup v2 unified hierarchy present; scope resource controls apply")
    return _fail(
        name,
        Severity.WARN,
        "scope resource controls (memory/cpu/io) are configured but this host is not on a "
        "cgroup v2 unified hierarchy; the controls will be silently ineffective",
        fix_hint="boot with systemd.unified_cgroup_hierarchy=1, or clear the [build] scope_* resource controls",
    )


def check_scope_controller_weights(cfg: BuildConfig) -> CheckResult:
    """Warn when the scope sets CPUWeight/IOWeight (enables session-wide controllers).

    ``scope_cpu_weight``/``scope_io_weight`` make bakar pass ``CPUWeight=``/
    ``IOWeight=`` to the build's systemd scope. systemd then realizes the cpu/io
    cgroup controllers not just on the scope but across the whole ``app.slice``
    hierarchy and its siblings (``unit_get_target_mask`` = own | members |
    siblings). Under a heavy-I/O recipe (chromium, webkit, LTO links) the io
    controller's proportional throttling can trigger a priority-inversion stall
    that hangs the whole session with no OOM and no panic - confirmed on a build
    host: a chromium build stalled with these at 50 and ran clean with them at
    0. They are 0 by default, so this warns only when a config re-enables them.
    """
    name = "scope-controller-weights"
    if not cfg.scope:
        return _skip(name, Severity.INFO, "build scope disabled; controller weights not applied")
    active = [
        f"{prop}={val}"
        for prop, val in (("CPUWeight", cfg.scope_cpu_weight), ("IOWeight", cfg.scope_io_weight))
        if val > 0
    ]
    if not active:
        return _skip(name, Severity.INFO, "scope sets no CPU/IO controller weights (recommended)")
    return _fail(
        name,
        Severity.WARN,
        f"scope sets {', '.join(active)}, forcing the cpu/io cgroup controllers across the whole "
        "user session; under heavy build I/O this can cause a session-wide priority-inversion stall",
        fix_hint="set [build] scope_cpu_weight = 0 and scope_io_weight = 0 unless you have measured a need",
    )


def _buildtools_gcc(toolchain: BuildtoolsToolchain) -> Path | None:
    """Locate the native gcc whose loader the uninative probe must run.

    Two detection paths feed this:

    * already-sourced: ``toolchain.sysroot`` points at the native sysroot, so
      its ``usr/bin/gcc`` is the binary to probe.
    * env-script: the toolchain is found via ``BAKAR_BUILDTOOLS_DIR`` and not
      yet sourced; the install root carries the native sysroot under
      ``sysroots/*-pokysdk-linux``. Probe that gcc when it is on disk.

    Returns None when no concrete gcc is locatable (env-script path with an
    unconventional layout); the caller then reports presence without a loader
    probe rather than a false failure.
    """
    if toolchain.sysroot is not None:
        gcc = toolchain.sysroot / "usr" / "bin" / "gcc"
        return gcc if gcc.exists() else None
    if toolchain.env_script is not None:
        for gcc in sorted(toolchain.env_script.parent.glob("sysroots/*-pokysdk-linux/usr/bin/gcc")):
            return gcc
    return None


def check_host_preflight(cfg: BuildConfig) -> CheckResult:
    """Host preflight: buildtools-extended present AND uninative loader runs.

    Host builds run bitbake against the pinned ``buildtools-extended`` toolchain
    whose ``-native`` binaries carry uninative's shipped dynamic loader. This
    gate fails loudly before a build when the toolchain is absent (so bitbake
    never falls back to the system gcc) or when its loader cannot execute on
    the host kernel (the uninative independence the host path depends on).

    """
    name = "host-preflight"

    release_key = resolve_oe_core_release_key(cfg.workspace)
    toolchain = detect_buildtools(release_key=release_key)
    if not toolchain.present:
        return _fail(
            name,
            Severity.BLOCK,
            f"buildtools-extended toolchain not found ({toolchain.detail})",
            fix_hint=(
                f"Install the buildtools-extended-tarball and source its environment-setup-* "
                f"script, or set {BUILDTOOLS_DIR_ENV} to its install dir."
            ),
        )

    gcc = _buildtools_gcc(toolchain)
    if gcc is None:
        return _ok(
            name,
            Severity.BLOCK,
            f"buildtools-extended present ({toolchain.detail}); loader probe skipped (gcc not locatable)",
        )

    try:
        out = subprocess.run(
            [str(gcc), "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except OSError as exc:
        return _fail(
            name,
            Severity.BLOCK,
            f"uninative loader for {gcc} is not runnable: {exc}",
            fix_hint="Rebuild uninative against a newer glibc or pin a worker kernel/glibc floor.",
        )
    if out.returncode != 0:
        return _fail(
            name,
            Severity.BLOCK,
            f"uninative loader for {gcc} failed (exit {out.returncode}): {out.stderr.strip()}",
            fix_hint="Rebuild uninative against a newer glibc or pin a worker kernel/glibc floor.",
        )
    return _ok(
        name,
        Severity.BLOCK,
        f"buildtools-extended present and uninative loader runs ({toolchain.detail})",
    )


# ---------------------------------------------------------------------------
# uninative fragment integrity (uninative-fragment-integrity)
# ---------------------------------------------------------------------------

# Where the yocto-uninative-tarball Arch package installs its bitbake fragment,
# and the file host detection reads. This is the single definition: commands/
# _overlays imports these names (commands may import core; the reverse is
# forbidden by .arch-rules.toml). Kept at module level so tests can repoint
# them at fixtures; a test repoints each on the module whose code reads it.
_UNINATIVE_FRAGMENT = Path("/usr/share/yocto-uninative/uninative.inc")
_UNINATIVE_OS_RELEASE = Path("/etc/os-release")

# Assignments the fragment emits. The optional ``:forcevariable`` suffix is part
# of the variable name for the two values the package must win outright against
# oe-core's own defaults, and ``[x86_64]`` is a varflag on the checksum, so both
# have to be tolerated by the same pattern.
_UNINATIVE_ASSIGN_RE = re.compile(
    r"^\s*(?P<var>UNINATIVE_[A-Z_]+)(?::forcevariable)?(?:\[(?P<flag>[^\]]+)\])?\s*=\s*\"(?P<value>[^\"]*)\"",
)

# (variable, varflag, attribute) for every value the checks below consume. The
# tarball's glibc is read from UNINATIVE_MAXGLIBCVERSION and nowhere else:
# UNINATIVE_TARBALL_GLIBC exists neither in the shipped fragment nor in oe-core,
# so a parser hunting for it would find nothing and degrade to a permanent pass.
# UNINATIVE_VERSION carries an Arch release counter and a git hash
# ("2.44+r5+g7cba77790f32") that defeat numeric comparison, so it names the
# payload file and the installed version but never feeds the comparator.
_UNINATIVE_REQUIRED: tuple[tuple[str, str | None, str], ...] = (
    ("UNINATIVE_VERSION", None, "version"),
    ("UNINATIVE_MAXGLIBCVERSION", None, "max_glibc"),
    ("UNINATIVE_CHECKSUM", "x86_64", "checksum"),
    ("UNINATIVE_URL", None, "url"),
)


@dataclass(frozen=True)
class UninativeFragment:
    """Values declared by the installed uninative fragment, or why they are missing.

    Three states, and the callers must treat them differently:

    * ``present`` False - the package is not installed. Only
      :func:`check_uninative_fragment` reports on that; the other checks skip so
      one missing package produces one finding rather than three.
    * ``present`` True with ``error`` set - the fragment is on disk but does not
      declare something the checks read. This is the state that must never
      degrade to a pass: a safety gate that silently stops comparing is
      indistinguishable from a gate that always agrees, so every consumer BLOCKs.
    * ``present`` True with ``error`` None - all four values parsed.
    """

    path: Path
    present: bool = False
    version: str | None = None
    max_glibc: str | None = None
    checksum: str | None = None
    url: str | None = None
    error: str | None = None


def parse_uninative_fragment(path: Path | None = None) -> UninativeFragment:
    """Read the installed fragment once and return everything the checks need.

    One parser feeds all three integrity checks because the fragment is generated
    by a PKGBUILD this project does not own, and a restructured fragment is the
    most likely way these checks break (assumption A5). One reader means one
    place to update, and one place where "present but incomplete" is turned into
    a loud failure instead of three chances to get it wrong.
    """
    fragment = _UNINATIVE_FRAGMENT if path is None else path
    if not fragment.is_file():
        return UninativeFragment(path=fragment, present=False, error=f"{fragment} is not installed")
    try:
        text = fragment.read_text(encoding="utf-8")
    except OSError as exc:
        return UninativeFragment(path=fragment, present=True, error=f"{fragment} is unreadable: {exc}")

    assignments: dict[tuple[str, str | None], str] = {}
    for line in text.splitlines():
        match = _UNINATIVE_ASSIGN_RE.match(line)
        if match:
            assignments[(match["var"], match["flag"])] = match["value"].strip()

    values: dict[str, str] = {}
    missing: list[str] = []
    for var, flag, attr in _UNINATIVE_REQUIRED:
        value = assignments.get((var, flag))
        if value:
            values[attr] = value
        else:
            missing.append(var if flag is None else f"{var}[{flag}]")
    if missing:
        return UninativeFragment(
            path=fragment,
            present=True,
            error=f"{fragment} declares no {', '.join(missing)}",
        )
    return UninativeFragment(path=fragment, present=True, error=None, **values)


def _host_is_arch_like() -> bool:
    """Return True when the build host is Arch Linux or an Arch derivative.

    Reads ID and ID_LIKE from /etc/os-release and looks for ``arch`` in either,
    so the derivatives (CachyOS reports ``ID=cachyos ID_LIKE=arch``,
    EndeavourOS, Manjaro) are covered without enumerating them. Returns False
    when the file is absent or unreadable, which skips the uninative checks
    rather than demanding a package the host cannot install.

    Also the probe ``commands/_overlays.py`` gates its uninative overlays on.
    """
    try:
        text = _UNINATIVE_OS_RELEASE.read_text(encoding="utf-8")
    except OSError:
        return False
    ids: set[str] = set()
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() in ("ID", "ID_LIKE"):
            ids.update(value.strip().strip('"').strip("'").split())
    return "arch" in ids


def _uninative_gate(cfg: BuildConfig) -> str | None:
    """Return None when the uninative checks apply, else why they do not.

    Shares ``_uninative_extra_overlays``' gate (``commands/_overlays.py``)
    minus its ``_UNINATIVE_FRAGMENT.is_file()`` condition, exactly as
    ``_arch_probe_extra_overlays`` (``commands/_overlays.py``) already does. The
    omission is load-bearing rather than a simplification: with the fragment
    condition included, the check whose whole purpose is to report a missing
    fragment would skip itself precisely when the fragment is missing.

    Gating on the uninative setting alone would instead fire on every Debian
    host that never installs the Arch-only package.
    """
    if not cfg.uninative:
        return "[build] uninative is off; no host uninative tarball is wired in"
    if not _host_is_arch_like():
        return "host is not Arch-family; the providing package targets Arch only"
    return None


def _buildtools_sysroot_glibc(cfg: BuildConfig) -> tuple[str | None, str]:
    """Resolve the glibc version of the pinned buildtools sysroot.

    Returns ``(version, detail)`` where a None version means no sysroot glibc
    could be resolved and ``detail`` says why, so the caller reports a SKIP
    naming the reason instead of a verdict it cannot support.

    The sysroot's own ``libc.so.6`` prints its release version when executed,
    which is the version any native binary linked by that sysroot's gcc can emit
    version nodes for. Located relative to the gcc :func:`_buildtools_gcc`
    already resolves (``<sysroot>/usr/bin/gcc``) so both the already-sourced and
    the env-script layouts land on the same sysroot root.
    """
    release_key = resolve_oe_core_release_key(cfg.workspace)
    toolchain = detect_buildtools(release_key=release_key)
    if not toolchain.present:
        return None, f"no buildtools toolchain ({toolchain.detail})"
    gcc = _buildtools_gcc(toolchain)
    if gcc is None:
        return None, f"buildtools present ({toolchain.detail}) but its native gcc is not locatable"
    sysroot = gcc.parents[2]
    candidates = (
        sysroot / "lib" / "libc.so.6",
        sysroot / "lib64" / "libc.so.6",
        sysroot / "usr" / "lib" / "libc.so.6",
    )
    for candidate in candidates:
        if not candidate.exists():
            continue
        try:
            out = subprocess.run([str(candidate)], capture_output=True, text=True, timeout=10, check=False)
        except OSError as exc:
            return None, f"{candidate} is not runnable: {exc}"
        found = re.search(r"release version (\d+(?:\.\d+)*)", out.stdout)
        if found:
            return found.group(1), str(candidate)
        return None, f"{candidate} printed no recognizable release version"
    return None, f"no libc.so.6 under {sysroot}"


def check_uninative_fragment(cfg: BuildConfig) -> CheckResult:
    """Assert the yocto-uninative-tarball fragment is installed when uninative is on.

    ``_uninative_extra_overlays`` gates overlay selection on the fragment being a
    file, so an absent package does not fail the build - it silently drops the
    whole uninative wiring and the build proceeds with oe-core's own
    UNINATIVE_MAXGLIBCVERSION cap, changing sstate signatures without a word.
    The ``require`` inside the overlay only fails loudly in the window between
    selection and parse, which that gate never opens. Preflight is therefore the
    only place the silent drop is observable.
    """
    name = "uninative-fragment"
    skip_reason = _uninative_gate(cfg)
    if skip_reason is not None:
        return _skip(name, Severity.INFO, skip_reason)

    fragment = parse_uninative_fragment()
    if not fragment.present:
        return _fail(
            name,
            Severity.BLOCK,
            f"[build] uninative is on but {fragment.path} is absent, so the uninative overlay is "
            "not selected and the wiring is silently skipped - the build would run against "
            "oe-core's own glibc cap with different sstate signatures",
            fix_hint="Install the yocto-uninative-tarball package, or set [build] uninative = false.",
        )
    if fragment.error is not None:
        return _fail(
            name,
            Severity.BLOCK,
            f"the installed uninative fragment is incomplete: {fragment.error}",
            fix_hint="Reinstall or rebuild yocto-uninative-tarball; its generated fragment is malformed.",
        )
    return _ok(
        name,
        Severity.BLOCK,
        f"uninative fragment installed at {fragment.path} (version {fragment.version}, "
        f"glibc ceiling {fragment.max_glibc})",
    )


def check_uninative_glibc(cfg: BuildConfig) -> CheckResult:
    """Assert the uninative tarball's glibc is at least the buildtools sysroot's.

    The tarball ships the dynamic loader every ``-native`` binary runs under, and
    that loader can only resolve version nodes up to its own glibc. The
    buildtools sysroot's gcc is what links those binaries, so its glibc is the
    ceiling on the nodes they can emit. Tarball glibc below sysroot glibc means a
    native binary can reference a symbol version its own loader does not have,
    which surfaces as an unrelated-looking runtime failure deep in a do_compile.

    This is NOT oe-core's comparison. ``uninative.bbclass:99`` compares the
    tarball against the *host* glibc and the providing package's pacman hook
    warns on the same pair at upgrade time; both are about whether uninative
    stays enabled. This one is about whether the enabled tarball is new enough
    for the toolchain, and must not be deduplicated against either.
    """
    name = "uninative-glibc"
    skip_reason = _uninative_gate(cfg)
    if skip_reason is not None:
        return _skip(name, Severity.INFO, skip_reason)

    fragment = parse_uninative_fragment()
    if not fragment.present:
        return _skip(name, Severity.INFO, f"{fragment.path} is not installed (see uninative-fragment)")
    if fragment.error is not None:
        return _fail(
            name,
            Severity.BLOCK,
            f"cannot verify the glibc invariant: {fragment.error}",
            fix_hint="Reinstall or rebuild yocto-uninative-tarball; its generated fragment is malformed.",
        )

    sysroot_glibc, detail = _buildtools_sysroot_glibc(cfg)
    if sysroot_glibc is None:
        return _skip(name, Severity.INFO, f"buildtools sysroot glibc unresolved: {detail}")

    pin = _version_tuple(fragment.max_glibc or "")
    sysroot = _version_tuple(sysroot_glibc)
    if pin is None or sysroot is None:
        return _skip(
            name,
            Severity.INFO,
            f"non-numeric glibc version (tarball {fragment.max_glibc!r}, sysroot {sysroot_glibc!r})",
        )

    if pin < sysroot:
        return _fail(
            name,
            Severity.BLOCK,
            f"the uninative tarball caps glibc at {fragment.max_glibc}, but the buildtools sysroot "
            f"that links every native binary ships glibc {sysroot_glibc} ({detail}); those binaries "
            f"can emit GLIBC_{sysroot_glibc} version nodes that the tarball's own loader cannot "
            "resolve, so the tarball's ceiling must be at least the sysroot's",
            fix_hint=(
                "Rebuild yocto-uninative-tarball against a glibc at least as new as the buildtools "
                "sysroot's, or pin buildtools to a release built against an older glibc."
            ),
        )
    if pin == sysroot:
        return _ok(
            name,
            Severity.BLOCK,
            f"uninative tarball glibc {fragment.max_glibc} exactly matches the buildtools sysroot's "
            f"({detail}); the invariant holds with no headroom, so the next buildtools bump breaks it "
            "unless the tarball is rebuilt in the same step",
        )
    return _ok(
        name,
        Severity.BLOCK,
        f"uninative tarball glibc {fragment.max_glibc} is above the buildtools sysroot's "
        f"{sysroot_glibc} ({detail}); the loader resolves every node those binaries can emit, and "
        f"a buildtools bump stays safe up to glibc {fragment.max_glibc}",
    )


def check_uninative_checksum(cfg: BuildConfig) -> CheckResult:
    """Assert the mirrored payload hashes to the checksum the fragment declares.

    The comparison is fragment-declared checksum against the SHA-256 of the
    tarball actually sitting in the fragment's own mirror. There is deliberately
    nothing to compare against oe-core: ``yocto-uninative.inc:16`` assigns
    ``UNINATIVE_CHECKSUM[x86_64] ?=`` (weak) while the fragment assigns it
    plainly from local.conf, which parses first - so the fragment's value wins
    outright, oe-core's is never consulted, and the two differing is the expected
    state rather than a fault.

    A mismatch or an absent payload is a BLOCK because uninative's fetch keys on
    the checksum: bitbake would either refuse the tarball mid-parse or fall back
    to a network fetch of a tarball this host's glibc was never validated against.
    """
    name = "uninative-checksum"
    skip_reason = _uninative_gate(cfg)
    if skip_reason is not None:
        return _skip(name, Severity.INFO, skip_reason)

    fragment = parse_uninative_fragment()
    if not fragment.present:
        return _skip(name, Severity.INFO, f"{fragment.path} is not installed (see uninative-fragment)")
    if fragment.error is not None:
        return _fail(
            name,
            Severity.BLOCK,
            f"cannot verify the payload checksum: {fragment.error}",
            fix_hint="Reinstall or rebuild yocto-uninative-tarball; its generated fragment is malformed.",
        )

    url = fragment.url or ""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "file" or not parsed.path:
        return _skip(
            name, Severity.INFO, f"UNINATIVE_URL {mask_url_userinfo(url)!r} is not a local mirror; nothing to hash here"
        )
    payload = Path(parsed.path) / f"x86_64-nativesdk-libc-{fragment.version}.tar.xz"
    if not payload.is_file():
        return _fail(
            name,
            Severity.BLOCK,
            f"the fragment points UNINATIVE_URL at {mask_url_userinfo(url)} but {payload} is absent, so uninative "
            "would fall back to a network fetch of a tarball this host's glibc was never "
            "validated against",
            fix_hint="Reinstall yocto-uninative-tarball to restore its mirrored payload.",
        )

    try:
        with payload.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256")
    except OSError as exc:
        return _fail(
            name,
            Severity.BLOCK,
            f"cannot read the mirrored payload {payload}: {exc}",
            fix_hint="Reinstall yocto-uninative-tarball to restore its mirrored payload.",
        )
    actual = digest.hexdigest()
    if actual != fragment.checksum:
        return _fail(
            name,
            Severity.BLOCK,
            f"the fragment declares UNINATIVE_CHECKSUM[x86_64] = {fragment.checksum} but "
            f"{payload} hashes to {actual}; uninative keys its fetch on the declared value, so the "
            "mirrored tarball would be rejected or silently replaced by a network fetch",
            fix_hint="Reinstall or rebuild yocto-uninative-tarball so its fragment and payload agree.",
        )
    return _ok(
        name,
        Severity.BLOCK,
        f"mirrored payload {payload} matches the fragment's declared checksum {actual}",
    )


# ---------------------------------------------------------------------------
# uninative DL_DIR cache state (uninative-dldir-links, uninative-mirror-hit)
# ---------------------------------------------------------------------------


def _uninative_tarball_name(version: str) -> str:
    """Name the payload file uninative expects inside a cache entry.

    Mirrors ``UNINATIVE_TARBALL`` (``uninative.bbclass:11``),
    ``${BUILD_ARCH}-nativesdk-libc-${UNINATIVE_VERSION}.tar.xz``, with the same
    hardcoded ``x86_64`` the checksum check already assumes - the providing
    package ships an x86_64 payload and declares only
    ``UNINATIVE_CHECKSUM[x86_64]``, so there is no other arch to name.
    """
    return f"x86_64-nativesdk-libc-{version}.tar.xz"


def _uninative_dldir(cfg: BuildConfig) -> Path | None:
    """Resolve ``<DL_DIR>/uninative``, or None when no usable DL_DIR exists.

    ``UNINATIVE_DLDIR ?= "${DL_DIR}/uninative/"`` (``uninative.bbclass:16``).
    DL_DIR precedence copies ``check_shared_cache_mounts`` (env wins over
    config) so these checks judge the same directory the build will actually
    write into rather than a second opinion about it.

    Returns None for an absent, relative, or filesystem-root DL_DIR. That guard
    is load-bearing rather than defensive: :func:`check_uninative_dldir_links`
    deletes directories under the returned path, and a DL_DIR that resolved to
    ``/`` would point the repair at ``/uninative`` on a host that never had one.
    """
    dl = os.environ.get("DL_DIR") or cfg.dl_dir
    if not dl:
        return None
    root = Path(dl)
    if not root.is_absolute() or len(root.parts) <= 1:
        return None
    return root / "uninative"


def check_uninative_dldir_links(cfg: BuildConfig, *, read_only: bool = False) -> CheckResult:
    """Delete uninative cache entries whose mirrored payload link has gone dangling.

    The cache is one directory per checksum holding the payload plus a sibling
    ``<tarball>.done`` stamp (``uninative.bbclass:53-56``). With a ``file://``
    UNINATIVE_URL the payload is a *symlink* into the mirror, so a routine
    ``pacman -Syu`` of yocto-uninative-tarball deletes the file the link points
    at and leaves the link dangling with its ``.done`` stamp intact.

    Nothing self-heals from there. The stamp makes ``uninative.bbclass:56`` skip
    the entire fetch block - including the bbclass' own broken-symlink cleanup
    at lines 89-91 - so the untar at line 105 fails, and lines 124-128 catch the
    CalledProcessError, downgrade it to a ``bb.warn``, and silently disable
    uninative for the rest of the build. NATIVELSBSTRING stops being universal
    and every later fresh-TMPDIR build repeats the same silent degradation.

    Removing the entry directory takes the stamp with it, which is the whole
    repair: the next build finds no stamp and re-runs the fetch. The removal is
    scoped to the entry holding a dangling link so a sibling entry for another
    checksum - a payload that still resolves - survives untouched. The verdict
    is a FAIL rather than a PASS even though the tree is now healthy, because
    the operator should know a cached artifact was deleted under them.

    ``read_only`` deletes nothing: an entry a later run would delete is a WARN,
    and one that run could not delete stays a BLOCK.
    """
    name = "uninative-dldir-links"
    skip_reason = _uninative_gate(cfg)
    if skip_reason is not None:
        return _skip(name, Severity.INFO, skip_reason)

    dldir = _uninative_dldir(cfg)
    if dldir is None:
        return _skip(name, Severity.INFO, "no DL_DIR resolves from the environment or config")
    if not dldir.is_dir():
        return _ok(name, Severity.BLOCK, f"{dldir} does not exist yet; the next build populates it")

    removed: list[str] = []
    repairable: list[str] = []
    failures: list[str] = []
    shared: list[str] = []
    try:
        entries = sorted(dldir.iterdir())
    except OSError as exc:
        return _fail(
            name,
            Severity.BLOCK,
            f"cannot list the uninative cache {dldir}: {exc}",
            fix_hint=f"Check the permissions on {dldir}, or remove it so the next build refetches.",
        )

    for entry in entries:
        # A direct child of <DL_DIR>/uninative, a real directory rather than a
        # symlink to one, so the removal can never follow a link out of the
        # tree it is scoped to.
        if entry.is_symlink() or not entry.is_dir():
            continue
        # Guarded because a shared DL_DIR routinely holds entries owned by
        # another uid at mode 0700. Unguarded, one such entry raises out of the
        # whole check and it is reported as an internal crash - losing both the
        # actionable message below and any record of what was already removed.
        try:
            children = sorted(entry.iterdir())
        except OSError as exc:
            failures.append(f"{entry}: {exc}")
            continue
        dangling = [c for c in children if c.is_symlink() and not c.exists()]
        if not dangling:
            continue
        if cfg.cluster:
            # The payload link is an absolute host-local path into this node's
            # own /usr/share mirror, so on a SHARED DL_DIR a peer's entry reads
            # dangling from here while resolving perfectly on the node that
            # wrote it. Removing it would destroy a live peer's cache entry and
            # race its in-flight fetch. Report instead: the owning node repairs
            # its own entry on its next run.
            shared.append(f"{entry} (payload link {', '.join(d.name for d in dangling)} does not resolve here)")
            continue
        if read_only:
            locked = [d for d in (dldir, entry) if not os.access(d, os.W_OK | os.X_OK)]
            if locked:
                failures.append(f"{entry}: no write permission on {', '.join(str(d) for d in locked)}")
            else:
                repairable.append(f"{entry} (payload link {', '.join(d.name for d in dangling)} resolves to nothing)")
            continue
        try:
            shutil.rmtree(entry)
        except OSError as exc:
            failures.append(f"{entry} (holding {', '.join(str(d) for d in dangling)}): {exc}")
            continue
        removed.append(f"{entry} (payload link {', '.join(d.name for d in dangling)} resolved to nothing)")

    if failures:
        return _fail(
            name,
            Severity.BLOCK,
            f"{len(failures)} uninative cache entr{'y' if len(failures) == 1 else 'ies'} hold a dangling "
            f"payload link and could not be removed: {'; '.join(failures)}; the surviving .done stamp "
            "makes uninative skip its fetch and silently disable itself mid-build",
            fix_hint="Remove the listed entry directories by hand so the next build refetches the payload.",
        )
    if shared:
        return _fail(
            name,
            Severity.BLOCK,
            f"{len(shared)} uninative cache entr{'y' if len(shared) == 1 else 'ies'} under the shared "
            f"{dldir} hold a payload link that does not resolve on this node: {'; '.join(shared)}; left "
            "in place because the link is an absolute path into the writing node's own mirror, so "
            "removing it here would destroy a peer's live cache entry",
            fix_hint=(
                "Run bakar doctor on the node that owns the entry so it repairs its own cache, or remove "
                "the listed entries by hand once no peer is using them."
            ),
        )
    if repairable:
        return _fail(
            name,
            Severity.WARN,
            f"{len(repairable)} uninative cache entr{'y' if len(repairable) == 1 else 'ies'} hold a dangling "
            f"payload link: {'; '.join(repairable)}; left in place by this read-only pass",
            fix_hint="No action needed; the next full pre-flight deletes the entry and the build refetches it.",
        )
    if removed:
        # WARN rather than BLOCK: the tree is healthy again by the time this
        # returns, and this check runs inside the build pre-flight gate
        # (_helpers.py run_all), where a BLOCK would abort the build on a
        # condition this same run already fixed - a hard failure that a bare
        # re-run then passes. The FAIL status still surfaces the removal,
        # because a cached artifact was deleted under the operator.
        return _fail(
            name,
            Severity.WARN,
            f"removed {len(removed)} uninative cache entr{'y' if len(removed) == 1 else 'ies'} whose "
            f"mirrored payload had been deleted under it: {'; '.join(removed)}; the entry's .done stamp "
            "went with it, so the next build refetches instead of skipping the fetch and disabling "
            "uninative silently",
            fix_hint="No action needed; the next build repopulates the entry from the fragment's mirror.",
        )
    return _ok(name, Severity.BLOCK, f"every mirrored payload link under {dldir} resolves")


def check_uninative_mirror_hit(cfg: BuildConfig) -> CheckResult:
    """Report whether the cached payload came from the local mirror or the network.

    With a ``file://`` UNINATIVE_URL bitbake's fetcher resolves ``localpath`` to
    the mirror file itself, so ``localpath != tarballpath`` and
    ``uninative.bbclass:80-94`` links the cache entry into the mirror. A network
    fetch instead leaves a regular file. A symlink resolving under the
    fragment's own mirror root is therefore the only positive evidence that the
    payload in use is the one this host's glibc invariant was checked against.

    A network-fetched payload is a WARN, not a BLOCK: the tarball still matches
    the checksum the fragment declares (``check_uninative_checksum`` owns that
    comparison), so the build is correct - what is lost is the offline,
    reproducible path the mirror exists to provide.
    """
    name = "uninative-mirror-hit"
    skip_reason = _uninative_gate(cfg)
    if skip_reason is not None:
        return _skip(name, Severity.INFO, skip_reason)

    fragment = parse_uninative_fragment()
    if not fragment.present:
        return _skip(name, Severity.INFO, f"{fragment.path} is not installed (see uninative-fragment)")
    if fragment.error is not None:
        return _skip(name, Severity.INFO, f"cannot locate the mirror: {fragment.error}")

    parsed = urllib.parse.urlparse(fragment.url or "")
    if parsed.scheme != "file" or not parsed.path:
        return _skip(
            name, Severity.INFO, f"UNINATIVE_URL {mask_url_userinfo(fragment.url or '')!r} is not a local mirror"
        )
    mirror_root = Path(parsed.path)

    dldir = _uninative_dldir(cfg)
    if dldir is None:
        return _skip(name, Severity.INFO, "no DL_DIR resolves from the environment or config")
    # The entry directory is named after the declared checksum
    # (``uninative.bbclass:53``), so the cached path is derivable rather than
    # something to go hunting for.
    cached = dldir / (fragment.checksum or "") / _uninative_tarball_name(fragment.version or "")
    if not cached.exists() and not cached.is_symlink():
        return _skip(name, Severity.INFO, f"nothing cached at {cached} yet")
    if not cached.exists():
        return _skip(name, Severity.INFO, f"{cached} is a dangling link (see uninative-dldir-links)")

    if not cached.is_symlink():
        return _fail(
            name,
            Severity.WARN,
            f"{cached} is a regular file, so the payload was fetched over the network rather than "
            f"linked from the fragment's mirror at {mirror_root}; the checksum still matches but the "
            "offline path the mirror exists to provide is not in use",
            fix_hint=f"Confirm {mirror_root} holds the payload and that PREMIRRORS are not overriding it.",
        )
    target = cached.resolve()
    if not target.is_relative_to(mirror_root.resolve()):
        return _fail(
            name,
            Severity.WARN,
            f"{cached} links to {target}, which is outside the fragment's mirror root {mirror_root}; "
            "the payload in use is not the one the package shipped and validated against this host's "
            "glibc",
            fix_hint=f"Remove {cached.parent} so the next build refetches from {mirror_root}.",
        )
    return _ok(name, Severity.WARN, f"cached payload {cached} links into the fragment's mirror at {target}")


def _forecast_diff_text(diff: native_provenance.RepoDiff) -> str:
    """One differing repository, with its commit distance or an honest unknown."""
    if diff.recorded is None:
        return f"{neutralize(diff.name)} (not in the recorded set)"
    if diff.current is None:
        return f"{neutralize(diff.name)} (in the recorded set but unreadable or absent now, distance unknown)"
    if diff.ahead is None or diff.behind is None:
        return f"{neutralize(diff.name)} (distance unknown)"
    return f"{neutralize(diff.name)} ({diff.ahead} ahead / {diff.behind} behind)"


def check_native_forecast(cfg: BuildConfig) -> CheckResult:
    """Forecast native rebuilds by comparing the revision set with recorded builds.

    Advisory only: no path returns BLOCK. The forecast covers repository
    revisions and nothing else, so configuration changes are outside it. Runs no
    bitbake, kas or git fetch; ``snapshot_repos`` bounds each local git probe.
    """
    name = "native-rebuild-forecast"
    sstate_dir = native_ledger.effective_sstate_dir(cfg.sstate_dir)
    if sstate_dir is None:
        return _skip(name, Severity.INFO, "no sstate directory is configured")

    release_key = resolve_oe_core_release_key(cfg.workspace)
    # Mirrors native_provenance._UNKNOWN_RELEASE, the bucket load_records reads.
    release = neutralize(release_key or "_unknown")
    records, bad_records = native_provenance.load_records(sstate_dir, release_key)
    bad_names = [neutralize(b) for b in bad_records]
    if not records:
        note = f"; unreadable record: {', '.join(bad_names)}" if bad_names else ""
        return _skip(name, Severity.INFO, f"no build has been recorded for {release} yet{note}")

    snapshot = native_provenance.snapshot_repos(cfg.workspace, cfg.bsp_root, probe_timeout=10.0)
    result = native_provenance.forecast(snapshot, records, distance=pin_state.commit_distance)

    extras: list[str] = []
    if result.dirty:
        extras.append("dirty, not forecastable: " + ", ".join(neutralize(d) for d in result.dirty))
    if result.unreadable:
        extras.append("unreadable repository: " + ", ".join(neutralize(u) for u in result.unreadable))
    if bad_names:
        extras.append("unreadable record: " + ", ".join(bad_names))
    tail = "".join(f"; {e}" for e in extras)

    record = result.record
    if record is None:
        return _skip(name, Severity.INFO, f"no build has been recorded for {release} yet")
    seen = neutralize(record.last_seen)
    node = neutralize(record.last_node)
    run_id = neutralize(record.last_run_id)
    if result.kind == "exact":
        if result.dirty:
            return _fail(
                name,
                Severity.WARN,
                "a recorded build matches this revision set but the match cannot be trusted: "
                "uncommitted edits are not part of the revision set; "
                f"last seen on {seen} by {node} (run {run_id}){tail}",
                fix_hint="commit or stash the local edits, then re-run to get a usable forecast",
            )
        if record.last_outcome == "success":
            return _ok(
                name,
                Severity.INFO,
                f"this revision set was last built on {seen} by {node} "
                f"(run {run_id}); configuration changes are not forecast{tail}",
            )
        return _ok(
            name,
            Severity.INFO,
            f"this revision set was last seen on {seen} by {node} (run {run_id}, "
            f"outcome {neutralize(record.last_outcome)}; no completed build is recorded "
            f"for this revision set); configuration changes are not forecast{tail}",
        )

    differing = "; ".join(_forecast_diff_text(d) for d in result.diffs) or "no readable repository differs"
    wide = "; expect a wide native rebuild" if result.core_moved else ""
    severity = Severity.WARN if (result.core_moved or result.dirty) else Severity.INFO
    return _fail(
        name,
        severity,
        f"no recorded build matches this revision set; nearest is run {run_id} on "
        f"{node} ({seen}); differing: {differing}{wide}{tail}",
        fix_hint="run `bakar insights --natives` after the build to see which natives rebuilt and why",
    )


# Subdirectory the per-node ceiling records live in, created under the shared
# cache root. A dedicated, clearly-named directory keeps these records out of
# bitbake's own namespace: sstate stores its artifacts under two-character
# hash-prefix directories and DL_DIR under checksum-named ones, so a spelled-out
# name collides with neither and is obvious to a human browsing the export.
_UNINATIVE_CEILING_DIRNAME = "bakar-uninative-ceilings"


def _uninative_ceiling_root(cfg: BuildConfig) -> Path | None:
    """Resolve the shared directory the per-node ceiling records rendezvous in.

    Reuses the effective-dir resolution :func:`check_shared_cache_mounts` applies
    (env wins over config, sstate preferred over downloads) rather than a new
    config field, because that check already validates in cluster mode that these
    dirs are writable NFS mounts - so the rendezvous point is one this node and
    every peer provably share. Returns None when neither resolves to a directory
    that exists, which the caller reports as a WARN: with nowhere to publish, the
    check cannot make a claim either way.
    """
    for value in (os.environ.get("SSTATE_DIR") or cfg.sstate_dir, os.environ.get("DL_DIR") or cfg.dl_dir):
        if not value:
            continue
        root = Path(value)
        if root.is_dir():
            return root / _UNINATIVE_CEILING_DIRNAME
    return None


def _ensure_ceiling_dir(root: Path) -> None:
    """Create the record directory group-writable and sticky, or widen one this user owns.

    Peers under other uids create their own records here, and the sticky bit stops
    them replacing each other's. Not world-writable: a fake record from any local
    user would block every node's build. Raises OSError only when it cannot be
    created; a refused mode change is left for the record write to judge.
    """
    try:
        os.mkdir(root, 0o775)
        created = True
    except FileExistsError:
        created = False
    with contextlib.suppress(OSError):
        # Through a descriptor that refuses a symlink, so the directory whose owner
        # was checked is the one changed, never something a link points at.
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            # A uid-mapping export can show a directory created here as another uid's.
            if created or info.st_uid == os.geteuid():
                # Setgid is kept: it hands new records to the export's shared group.
                mode = 0o1775 | (info.st_mode & stat.S_ISGID)
                if stat.S_IMODE(info.st_mode) != mode:
                    # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
                    os.fchmod(fd, mode)
        finally:
            os.close(fd)


def _record_states_ceiling(record: Path, ceiling: str) -> bool:
    """True when ``record`` is readable and already states ``ceiling``."""
    try:
        parsed = json.loads(record.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return False
    return isinstance(parsed, dict) and parsed.get("ceiling") == ceiling


def _publish_ceiling(record: Path, node: str, ceiling: str) -> None:
    """Write this node's ceiling to ``record``, creating its directory. Raises OSError."""
    root = record.parent
    # Overwrite this node's own record rather than appending a new one, so the
    # directory holds exactly one current ceiling per node however many times the
    # check runs. Written via a temp file plus os.replace so an interrupted write
    # cannot leave a truncated record for a peer to read as a disagreement.
    payload = json.dumps(
        {"node": node, "ceiling": ceiling, "written": time.strftime("%Y-%m-%dT%H:%M:%S%z")},
        indent=2,
    )
    _ensure_ceiling_dir(root)
    # The peer scan reads every "*.json" name and does NOT skip dotfiles -
    # so a ".json" suffix here would make an orphaned temp file
    # (left by a kill between the write and the replace) read back as a peer
    # carrying this node's own hostname and a stale ceiling, which is a
    # permanent self-disagreement BLOCK no package install can clear.
    fd, tmp_name = tempfile.mkstemp(prefix=f".{node}.", suffix=".json.tmp", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload + "\n")
        # mkstemp creates 0600 and os.replace preserves it, but this
        # directory exists to be read by peers that may run under a
        # different uid on a non-squashed export. Left at 0600 the peers'
        # reads raise PermissionError, land in `unreadable`, and the check
        # degrades to WARN - failing OPEN on the one condition it exists to
        # block. Same reason the directory is widened above.
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, record)
    except OSError:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def check_uninative_cluster_consistency(cfg: BuildConfig, *, read_only: bool = False) -> CheckResult:
    """Cluster-mode: BLOCK when a peer node resolved a different uninative ceiling.

    Every node sharing the sstate export must agree on
    ``UNINATIVE_MAXGLIBCVERSION``: the value participates in native task hashes,
    so two nodes carrying different ceilings populate one cache with artifacts
    built against incompatible loader assumptions, and the corruption only
    surfaces later as an unresolvable version node on whichever node pulls the
    other's sstate.

    The rendezvous is a record on the shared mount, not an ssh probe of a peer
    list. An ssh probe was considered and rejected: ``--on <host>`` is
    per-invocation so a probe would need a new persistent peer list to maintain,
    and an ssh failure cannot distinguish "peer offline" from "key rotated" from
    "network partition" - all three collapse to a WARN, which blunts the gate.
    The shared mount already exists, is already validated writable by
    :func:`check_shared_cache_mounts`, and survives a peer being renamed or
    re-IP'd.

    THE ORDERING IS THE POINT AND MUST NOT BE SIMPLIFIED AWAY. This node's record
    is written FIRST, then every sibling is read and compared. That is what makes
    the check a preventer rather than a logger: the node whose ceiling just moved
    publishes its new value, sees every peer still on the old one, and blocks
    ITSELF - which is exactly the node that must refuse to build. Returning PASS
    on the strength of a successful write would let that node poison the shared
    cache and leave the peers to discover it.

    A lone record is a PASS ("no peer has reported yet"), because a single-node
    cluster or a first run is not a disagreement. An unreadable or malformed peer
    record is a WARN naming it, never silent agreement - an unparsed record is
    indistinguishable from one that disagrees.

    A failed publish never hides a disagreement: the peers are compared first, and
    only without a mismatch does the failure become a WARN. A record of this node
    that already states the same ceiling counts as published.

    ``read_only`` publishes nothing and compares the peers against the value this
    node would publish: the pass before a ``--clean`` must refuse on a mismatch,
    and the full run after the removal publishes.
    """
    name = "uninative-cluster-ceiling"
    skip_reason = _uninative_gate(cfg)
    if skip_reason is not None:
        return _skip(name, Severity.INFO, skip_reason)

    fragment = parse_uninative_fragment()
    if not fragment.present:
        return _skip(name, Severity.INFO, f"{fragment.path} is not installed (see uninative-fragment)")
    if fragment.error is not None:
        return _skip(name, Severity.INFO, f"cannot read this node's ceiling: {fragment.error}")
    ceiling = fragment.max_glibc or ""

    root = _uninative_ceiling_root(cfg)
    if root is None:
        return _fail(
            name,
            Severity.WARN,
            "cluster mode is on but neither SSTATE_DIR nor DL_DIR resolves to an existing directory, so "
            "this node cannot publish its uninative ceiling for the peers to compare against",
            fix_hint="Set [build] sstate_dir (or SSTATE_DIR) to the shared NFS export; see shared-mounts.",
        )

    node = socket.gethostname()
    record = root / f"{node}.json"
    publish_error: OSError | None = None
    try:
        # Read-only compares without guessing whether a write would work: on a
        # uid-mapping export only the server knows, and a wrong guess would mislead.
        if not read_only:
            _publish_ceiling(record, node, ceiling)
    except OSError as exc:
        # In a sticky directory a record another user wrote for this node cannot be
        # replaced, but when it states the same ceiling the peers already have it.
        if not _record_states_ceiling(record, ceiling):
            publish_error = exc

    disagreements: list[str] = []
    unreadable: list[str] = []
    peers: list[str] = []
    try:
        # Not glob: it swallows a listing error, which would read as "no peers".
        entries = sorted(p for p in root.iterdir() if p.name.endswith(".json"))
    except FileNotFoundError:
        entries = []
    except OSError as exc:
        entries = []
        unreadable.append(f"cannot list {root}: {exc}")
    for entry in entries:
        if entry.name == record.name:
            continue
        try:
            parsed = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            unreadable.append(f"{entry.name}: {exc}")
            continue
        peer_ceiling = parsed.get("ceiling") if isinstance(parsed, dict) else None
        if not isinstance(peer_ceiling, str) or not peer_ceiling:
            unreadable.append(f"{entry.name}: declares no ceiling")
            continue
        peer_node = parsed.get("node") if isinstance(parsed.get("node"), str) else entry.stem
        peers.append(peer_node)
        if peer_ceiling != ceiling:
            disagreements.append(f"{peer_node} reports {peer_ceiling}, this node ({node}) resolved {ceiling}")

    if disagreements:
        unpublished = f"; this node also could not publish its ceiling: {publish_error}" if publish_error else ""
        return _fail(
            name,
            Severity.BLOCK,
            "uninative ceiling disagrees across the cluster: "
            + "; ".join(disagreements)
            + f"; the value feeds native task hashes, so building would mix incompatible artifacts into {root.parent}"
            + unpublished,
            fix_hint=(
                "Install the same yocto-uninative-tarball build on every node, then re-run doctor on each so "
                "their records agree before any of them builds."
            ),
        )
    if publish_error is not None:
        also = f"; a peer record could not be read either: {'; '.join(unreadable)}" if unreadable else ""
        return _fail(
            name,
            Severity.WARN,
            f"cannot publish this node's uninative ceiling {ceiling} to {record}: {publish_error}; the peers "
            f"cannot compare against it, so a ceiling mismatch could go undetected on them{also}",
            fix_hint=(
                f"Make {root} (or {root.parent}, if it does not exist yet) writable from this node through its "
                f"owner or a shared group, and remove {record} if another user owns it."
            ),
        )
    if unreadable:
        own = f"resolved ceiling {ceiling}" if read_only else f"published ceiling {ceiling} to {record}"
        return _fail(
            name,
            Severity.WARN,
            f"this node {own}, but a peer record could not be read: "
            + "; ".join(unreadable)
            + "; an unparsed record cannot be counted as agreement",
            fix_hint=f"Inspect or delete the unreadable record(s) under {root}.",
        )
    if not peers:
        own = f"this node resolved ceiling {ceiling}" if read_only else f"published ceiling {ceiling} to {record}"
        return _ok(name, Severity.BLOCK, f"{own}; no peer has reported yet")
    return _ok(
        name,
        Severity.BLOCK,
        f"ceiling {ceiling} matches every peer that has reported ({', '.join(sorted(peers))})",
    )


# ---------------------------------------------------------------------------
# post-build native artifact leak scan (uninative-leak-scan)
# ---------------------------------------------------------------------------


def check_uninative_leak(cfg: BuildConfig) -> CheckResult:
    """Post-build: no native artifact references a glibc node above the ceiling.

    The whole uninative override rests on the claim that every native compile
    goes through the buildtools gcc, so nothing can emit a version node the
    uninative loader cannot resolve. This is the only check that tests the claim
    against real output rather than asserting it: it walks the native work tree
    after a build and compares every version node it can reach against the
    fragment's ``UNINATIVE_MAXGLIBCVERSION``.

    Reaching means two things, not one. An artifact's own nodes are the obvious
    half; the half that actually bites is a DT_NEEDED edge to a host library
    (``/usr/lib/libz.so`` and friends that ``ASSUME_PROVIDED``/``HOSTTOOLS`` let
    a configure script find). That library was built against the host glibc, so
    under the uninative loader it needs a node uninative's libc does not define -
    while the artifact's own symbol table reads clean. Checking only the artifact
    would report a false all-clear for exactly the failure mode this exists for.

    Post-build only (``_POST_BUILD_CHECKS``): the walk costs a full native tree
    traversal, and before a build there is nothing in it to read.
    """
    name = "uninative-leak"
    skip_reason = _uninative_gate(cfg)
    if skip_reason is not None:
        return _skip(name, Severity.INFO, skip_reason)

    fragment = parse_uninative_fragment()
    if not fragment.present:
        return _skip(name, Severity.INFO, f"{fragment.path} is not installed (see uninative-fragment)")
    if fragment.error:
        return _fail(
            name,
            Severity.BLOCK,
            f"cannot resolve the glibc ceiling to scan against: {fragment.error}",
            fix_hint="Reinstall or rebuild yocto-uninative-tarball; its generated fragment is malformed.",
        )
    ceiling_text = fragment.max_glibc or ""
    ceiling = _version_tuple(ceiling_text)
    if ceiling is None:
        return _skip(
            name,
            Severity.INFO,
            f"the fragment declares UNINATIVE_MAXGLIBCVERSION {ceiling_text!r}, which is not a dotted "
            "numeric version, so there is no ceiling to compare against",
        )

    work = cfg.resolved_tmpdir / "work" / "x86_64-linux"
    if not work.is_dir():
        return _skip(
            name,
            Severity.INFO,
            f"{work} does not exist, so nothing has been built to scan for glibc leaks yet",
        )
    reader = _elf_reader()
    if reader is None:
        return _skip(
            name,
            Severity.INFO,
            f"no ELF reader is available (objdump is not on PATH), so {work} cannot be scanned for "
            "glibc leaks; this is unscanned, not clean",
        )

    # The two trees whose libraries are sanctioned by construction: the pinned
    # buildtools sysroot every native compile is supposed to go through, and the
    # uninative sysroot whose loader will load the result.
    sanctioned: list[Path] = [cfg.resolved_tmpdir / "sysroots-uninative"]
    release_key = resolve_oe_core_release_key(cfg.workspace)
    toolchain = detect_buildtools(release_key=release_key)
    gcc = _buildtools_gcc(toolchain) if toolchain.present else None
    if gcc is not None:
        sanctioned.append(gcc.parents[2])

    leaks, unresolved, scanned, excluded = _scan_native_tree(work, reader, ceiling, tuple(sanctioned))

    if scanned == 0:
        # Derived from what the walk read, not from what the config permits: a
        # tree stripped by an rm_work inherited from the distro or from
        # local.conf leaves bakar's own config flag False, and a PASS here is a
        # BLOCK-severity all-clear over zero evidence. Zero is the only
        # defensible floor - one dynamically linked artifact is evidence, and
        # any higher threshold would be a guess about how large a work tree
        # ought to be.
        detail = (
            f"{work} exists but holds no dynamically linked native artifact this scan could read, so it "
            "can support no claim either way; the usual cause is rm_work, which deletes each recipe's work "
            "directory as soon as that recipe finishes - run `bakar settings unset build.rm_work` (and "
            "check whether the distro or local.conf inherits rm_work) for a build whose output this gate "
            "has to vouch for"
        )
        if unresolved:
            # rm_work leaves an empty tree, not an unreadable one, so a
            # non-empty list here contradicts the reason above and has to travel
            # with it. Folded into the SKIP rather than evaluated ahead of this
            # guard so the zero-evidence verdict stays a SKIP: with nothing
            # readable there is no scanned population for a WARN to be about.
            detail += (
                f"; separately, {len(unresolved)} path(s) under it could not be read at all, which rm_work "
                "does not explain: " + _leak_report(unresolved)
            )
        return _skip(name, Severity.INFO, detail)

    if leaks:
        recipes = sorted({leak.recipe for leak in leaks})
        return _fail(
            name,
            Severity.BLOCK,
            f"{len(leaks)} glibc version node(s) above the uninative ceiling {ceiling_text} in {work}: "
            + _leak_report([leak.describe() for leak in leaks])
            + "; such artifacts cannot load under the uninative loader, and any of their output already "
            "published to a shared sstate mirror carries the fault to every node that reuses it"
            # Every verdict the walk can reach carries the record, so narrowing
            # the warning never costs the operator the fact that an edge went
            # unfollowed - least of all on the verdict they will act on.
             + _unchecked_note(excluded),
            fix_hint=(
                "Discard the cached output of the affected recipe(s) with 'bitbake -c cleansstate "
                # Recipe names are work-tree path components, so the fix hint is
                # artifact-derived too - and _print_diagnosis renders it through
                # markup just like the message.
                #
                # This call uses the public bakar.fmt.neutralize; the scan
                # messages in elfscan go through `bakar.elfscan._neutralized`,
                # so a stub aimed at one does not reach the other.
                + " ".join(neutralize(recipe) for recipe in recipes)
                + "', then find why the compile escaped the buildtools toolchain before rebuilding."
            ),
        )
    if unresolved:
        return _fail(
            name,
            Severity.WARN,
            f"scanned {scanned} dynamically linked native artifact(s) under {work} against ceiling "
            f"{ceiling_text} with no leak "
            f"found, but {len(unresolved)} dependenc(y/ies) could not be checked: "
            + _leak_report(unresolved)
            + "; an unchecked dependency is not evidence of a clean tree"
            + _unchecked_note(excluded),
            fix_hint=(
                "Inspect the named dependencies by hand; a host library the loader cannot find here is also "
                "one bitbake's native tasks may not find."
            ),
        )
    return _ok(
        name,
        Severity.BLOCK,
        f"no glibc version node above the uninative ceiling {ceiling_text} in {scanned} dynamically linked "
        f"native artifact(s) scanned under {work}" + _unchecked_note(excluded),
    )


def _git_identity_probe_dir(workspace: Path) -> str | None:
    """Pick a directory whose ``git config`` query resolves the identity git
    will actually use during a build.

    ``includeIf "gitdir:..."`` conditionals only fire when git is operating
    inside a repository. The workspace root is frequently not a git repo (the
    kas/repo-tool layout keeps the layers as sub-repos), so querying from there
    never matches the conditional and a valid per-tree identity reads as
    missing. Probe the first sub-repo instead so the conditional resolves the
    same way the sync steps will.
    """
    if not workspace.is_dir():
        return None
    if (workspace / ".git").exists():
        return str(workspace)
    try:
        children = sorted(c for c in workspace.iterdir() if c.is_dir())
    except OSError:
        return str(workspace)
    for child in children:
        if (child / ".git").exists():
            return str(child)
    # repo/kas layouts nest the layer sub-repos one level below the family
    # dir (<ws>/<family>/layers/<repo> for the qcom QLI tree,
    # <ws>/<family>/sources/<repo> for nxp/ti). The family dir itself is not a
    # git repo, so descend into those nesting dirs to find a real sub-repo -
    # otherwise a per-tree includeIf identity reads as missing.
    for child in children:
        for nest in ("layers", "sources"):
            nested = child / nest
            if not nested.is_dir():
                continue
            try:
                for repo in sorted(nested.iterdir()):
                    if repo.is_dir() and (repo / ".git").exists():
                        return str(repo)
            except OSError:
                pass
    return str(workspace)


def check_git_global_config(cfg: BuildConfig) -> CheckResult:
    """Verify that ``user.email`` and ``user.name`` are configured for the workspace.

    A missing identity makes ``repo`` and ``oe-layertool`` sync steps fail
    mid-fetch with opaque errors (``please tell me who you are``). This BLOCK
    check surfaces the misconfiguration before any sync runs.

    Runs ``git config <key>`` (without ``--global``) from a workspace sub-repo
    (see ``_git_identity_probe_dir``) so that ``includeIf "gitdir:..."``
    conditionals in ``~/.gitconfig`` are honoured - a developer who keeps
    separate identities for different project trees (work vs. personal) would
    otherwise see a false BLOCK even though git resolves the right identity
    during a build. The workspace root itself is often not a git repo, where
    the conditional cannot match.
    """
    name = "git-global-config"
    cwd = _git_identity_probe_dir(cfg.workspace)

    def _read(key: str) -> str | None:
        try:
            out = subprocess.run(
                ["git", "config", key],
                capture_output=True,
                text=True,
                timeout=5,
                cwd=cwd,
                check=False,
            )
        except FileNotFoundError, subprocess.TimeoutExpired:
            return None
        if out.returncode != 0:
            return None
        value = out.stdout.strip()
        return value or None

    email = _read("user.email")
    user_name = _read("user.name")

    missing = [k for k, v in (("user.email", email), ("user.name", user_name)) if v is None]
    if missing:
        hint_lines = [f'git config {k} "{"you@example.com" if k == "user.email" else "Your Name"}"' for k in missing]
        return _fail(
            name,
            Severity.BLOCK,
            f"missing global git identity: {', '.join(missing)}",
            fix_hint="; ".join(hint_lines),
        )
    return _ok(name, Severity.BLOCK, f"user.email={email}")


def check_layer_history(cfg: BuildConfig) -> CheckResult:
    """Warn when the meta-avocado clone that holds the kas file is shallow.

    The layer numbers a local build by the commits behind HEAD, and writes 0 in a
    shallow clone because its depth is not a real count. Two builds then order by
    commit hash alone, so a newer package can sort below an older one, and nothing
    else reports it. A git that cannot answer is a skip, never a pass.

    The hint says when to run the fix: a build reads the version again in its
    workers, so a count that changes under a running build would not match.
    """
    name = "layer-history"
    checkout = meta_avocado_checkout(cfg.kas_yaml)
    if checkout is None:
        return _skip(name, Severity.INFO, "the kas file is not in a meta-avocado checkout")
    answer = git_stdout(checkout, "rev-parse", "--is-shallow-repository")
    if answer is None:
        return _skip(name, Severity.WARN, f"git could not read {checkout}")
    if answer.strip() != "true":
        return _ok(name, Severity.WARN, f"{checkout} has its full history")
    return _fail(
        name,
        Severity.WARN,
        f"{checkout} is a shallow clone, so the layer numbers every local build 0 and a newer package "
        "can sort below an older one",
        fix_hint=f"git -C {shlex.quote(str(checkout))} fetch --unshallow, while no build runs from this clone",
    )


def check_kas_yaml_syntax(cfg: BuildConfig, *, read_only: bool = False) -> CheckResult:
    """Validate the generated kas YAML parses cleanly via ``kas dump``.

    A malformed kas YAML otherwise fails mid-build with an opaque kas
    traceback. This BLOCK check runs ``kas dump <file>`` before any expensive
    step and surfaces the parser's error verbatim.

    Skipped when the YAML has not been generated yet (manifest-flow runs
    create it on the fly) or when no ``kas`` binary is on PATH
    (``check_host_tools`` enforces the ``kas`` requirement separately).

    ``read_only`` keeps kas from cloning or checking out any repository.
    """
    name = "kas-yaml-syntax"
    kas_yaml = cfg.kas_yaml

    from bakar.release_workspace import (
        REPO_POLICY_ENV,
        REPO_POLICY_KAS,
        REPO_POLICY_REUSE,
        ReleaseRoutingError,
        parse_repo_policy,
    )

    # Parsed before either skip: the build refuses a misspelt policy for a
    # meta-avocado kas file in every mode, so doctor must not report SKIP for a
    # run that cannot start. Any other kas file never reads the policy, so a bad
    # value there blocks nothing and is ignored.
    try:
        policy = parse_repo_policy(os.environ.get(REPO_POLICY_ENV))
    except ReleaseRoutingError as exc:
        if is_meta_avocado_yaml(kas_yaml) or meta_avocado_checkout(kas_yaml) is not None:
            return _fail(name, Severity.BLOCK, str(exc), fix_hint="Unset BAKAR_REPO_POLICY or set it to kas or reuse.")
        policy = REPO_POLICY_KAS

    if not kas_yaml.exists():
        return _skip(name, Severity.BLOCK, f"kas YAML {kas_yaml} not yet generated")
    # A layer entry lives in a layer repository, not in a meta-avocado checkout.
    # A plain `kas dump` with the shared workspace as work directory would move
    # its clean repositories to their pins, so the entry is read through the
    # read-only layer reader against the workspace's meta-avocado clone.
    from bakar import bsp_detect
    from bakar.steps.kas_pins import read_merged_config_layer

    try:
        layer = bsp_detect.layer_repo_of(kas_yaml) if build_layout.layer_reuse_applies(kas_yaml) else None
        if layer is not None:
            read_merged_config_layer(layer, cfg.workspace / "meta-avocado")
    except ReleaseRoutingError as exc:
        return _fail(name, Severity.BLOCK, str(exc), fix_hint=f"Edit {kas_yaml} and re-run.")
    if layer is not None:
        return _ok(name, Severity.BLOCK, f"{kas_yaml} parses cleanly")

    # A kas file whose meta-avocado checkout is not the workspace's own (a linked
    # worktree, or a main checkout outside a routed workspace) is validated
    # through the same wrapper the build uses, so its includes resolve against
    # that checkout rather than the workspace's meta-avocado.
    checkout = meta_avocado_checkout(kas_yaml)
    wt = meta_avocado_worktree(kas_yaml)

    # The build applies reuse only to a kas file inside a meta-avocado checkout
    # and falls back to kas otherwise; the check follows the same rule.
    if policy == REPO_POLICY_REUSE and checkout is not None:
        # The workspace is shared: a plain `kas dump` with KAS_WORK_DIR at it
        # moves every clean repository to its pin. Read the merged config in a
        # throwaway work directory instead.
        from bakar.steps.kas_pins import read_merged_config

        try:
            read_merged_config(kas_yaml, checkout=checkout)
        except ReleaseRoutingError as exc:
            return _fail(name, Severity.BLOCK, str(exc), fix_hint=f"Edit {kas_yaml} and re-run.")
        return _ok(name, Severity.BLOCK, f"{kas_yaml} parses cleanly")

    try:
        routed = checkout is not None and checkout.resolve() != (cfg.workspace / "meta-avocado").resolve()
    except OSError:
        routed = checkout is not None

    if read_only and routed:
        # The wrapper reaches the file through a repository include, which the
        # skipped steps would leave unread: nothing of the file would be checked.
        return _skip(name, Severity.BLOCK, f"{kas_yaml} not read: a dry run does not set up its meta-avocado include")

    def _dump(target: Path) -> subprocess.CompletedProcess[str]:
        # Pin KAS_WORK_DIR (and cwd) to the workspace so kas validates the
        # workspace's repo checkouts, not whatever repos happen to sit under the
        # process cwd. Without this, a build invoked from a subdir (e.g. the
        # per-machine build-<x>/ dir) makes kas default KAS_WORK_DIR to that
        # subdir and trip on stale clones left there, failing an otherwise-valid
        # YAML on a spurious `git remote set-url` error.
        # A plain dump clones missing repositories and checks out the pins. Without
        # those steps kas still validates the file, and leaves an include from
        # another repository unread.
        skips = ("repo_setup_loop", "finish_setup_repos", "repos_checkout") if read_only else ()
        with contextlib.ExitStack() as scratch:
            work = cfg.workspace
            if read_only and not work.is_dir():
                # A dry run of a new preset has not created the workspace.
                work = Path(scratch.enter_context(tempfile.TemporaryDirectory()))
            return subprocess.run(
                ["kas", "dump", *(arg for step in skips for arg in ("--skip", step)), str(target)],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
                cwd=work,
                env={**os.environ, "KAS_WORK_DIR": str(work)},
            )

    try:
        if not routed or checkout is None:
            # The common case dumps the user's file directly and touches no
            # temporary directory, so an unusable TMPDIR cannot affect it.
            wrapper_path = str(kas_yaml)
            out = _dump(kas_yaml)
        else:
            with tempfile.TemporaryDirectory() as tmp:
                target = Path(tmp) / "avocado-wrapper.yml"
                target.write_text(meta_avocado_wrapper_text(checkout, kas_yaml))
                wrapper_path = str(target)
                out = _dump(target)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return _skip(name, Severity.BLOCK, f"kas unavailable: {exc}")
    if out.returncode != 0:
        from bakar.steps.kas_pins import error_record

        record = error_record(out.stderr) or "kas dump exited non-zero with empty stderr"
        record = record.replace(wrapper_path, str(kas_yaml))
        first_line = record.partition("\n")[0]
        # Git repo state errors (branch/commit mismatch) are not YAML syntax
        # problems. Skip so a stale commit reference does not block an
        # otherwise-valid build; the sync step will reconcile the state.
        if "does not contain commit" in first_line or "no such remote ref" in first_line:
            # Strip kas log prefix "DATE TIME - LEVEL    - " and truncate long commit
            # hashes to 12 chars so the detail fits in a single table row.
            parts = first_line.strip().split(" - ", 2)
            msg = parts[2] if len(parts) >= 3 else first_line.strip()
            msg = re.sub(r"\b([0-9a-f]{12})[0-9a-f]{28}\b", r"\1", msg)
            return _skip(
                name,
                Severity.BLOCK,
                f"git-state mismatch (run bakar sync): {msg}",
            )
        if routed:
            # Plain `kas dump <file>` resolves `{repo: meta-avocado}` includes from
            # the workspace's checkout, which is the wrong tree for this kas file.
            kind = "worktree" if wt is not None else "meta-avocado"
            hint = (
                f"Edit {kas_yaml} and re-run. This check validated it through bakar's {kind} "
                f"wrapper pinning meta-avocado to {checkout}, so `kas dump` on the file alone "
                "resolves meta-avocado includes from another checkout and can report a different error."
            )
        else:
            hint = f"Edit {kas_yaml} and re-run; see `kas dump {kas_yaml}` for the full parser error."
        return _fail(name, Severity.BLOCK, f"{kas_yaml}: {record}", fix_hint=hint)
    unread = " (includes from other repositories not read in a dry run)" if read_only else ""
    return _ok(name, Severity.BLOCK, f"{kas_yaml} parses cleanly{unread}")


# Recognized local-disk filesystems where Yocto/BitBake builds run cleanly.
_FS_ALLOW: frozenset[str] = frozenset({"ext4", "btrfs", "xfs", "zfs", "overlay"})

# Filesystems known to break or severely degrade BitBake builds: case
# sensitivity, hardlink/permission semantics, or network latency render them
# unusable as a workspace root.
_FS_BLOCK: frozenset[str] = frozenset({"vfat", "exfat", "ntfs", "9p", "nfs", "nfs4", "cifs", "smb", "smb3", "smbfs"})

# Kernel lease-break timeout, i.e. the worst-case stall per conflicting open.
_LEASE_BREAK_TIME_PATH = Path("/proc/sys/fs/lease-break-time")


_PUSH_BACKLOG_WARN_S = 3600.0
_PUSH_BACKLOG_INFO_S = 900.0
_STALE_TARBALL_AGE_S = 3600.0
_STALE_TARBALL_LIST_MAX = 10
# devtool-debt: fixed 60 GB limit. Ceiling: a host class whose downloads disk is much
# smaller or larger than the pc2 and pc3 builders. Upgrade trigger: a second host class
# needs a different limit, at which point it becomes a [build] key.
_DL_DIR_WARN_BYTES = 60 * 10**9
_DL_DIR_WALK_BOUND_S = 5.0


def check_cache_push_service(cfg: BuildConfig) -> CheckResult:
    """Report ``bakar-cache-push.service`` health and the push queue backlog.

    Skipped on a store host (``cache_push_target`` unset). Only advisory
    severities: an inactive unit or a >60 min backlog is WARN, a >15 min
    backlog is INFO; none of them can stop a build.
    """
    name = "cache-push-service"
    if not cfg.cache_push_target:
        return _skip(name, Severity.INFO, "cache_push_target not set (store host)")
    from bakar import detach_records
    from bakar.steps.cache_queue import PushQueue, queue_exists

    unit = "bakar-cache-push.service"
    if not detach_records.systemctl_unit_active(unit):
        return _fail(
            name,
            Severity.WARN,
            f"{unit} is not active",
            fix_hint=f"systemctl --user enable --now {unit}",
        )
    # A diagnostic must not create state: with no queue database yet there is no
    # backlog, and opening PushQueue would create the state directory and WAL files.
    if not queue_exists():
        return _ok(name, Severity.INFO, f"{unit} active, no queue yet")
    with PushQueue() as queue:
        age = queue.snapshot().oldest_age_s
    if age is None:
        return _ok(name, Severity.INFO, f"{unit} active, queue empty")
    minutes = int(age // 60)
    if age > _PUSH_BACKLOG_WARN_S:
        return _fail(name, Severity.WARN, f"oldest queued push is {minutes} min old")
    if age > _PUSH_BACKLOG_INFO_S:
        return _fail(name, Severity.INFO, f"oldest queued push is {minutes} min old")
    return _ok(name, Severity.INFO, f"{unit} active, oldest queued push {minutes} min old")


def check_sstate_mirror_shared_mount(cfg: BuildConfig) -> CheckResult:
    """Fail when an http(s) SSTATE_MIRRORS entry coexists with an NFS sstate dir.

    A mirror fetch into a shared sstate directory takes a lock inside it, so
    this is the one new cache-sharing row allowed to BLOCK.
    """
    name = "sstate-mirror-shared-mount"
    mirrors = os.environ.get("SSTATE_MIRRORS") or cfg.sstate_mirrors or ""
    if not mirrors:
        # The shared-cache overlay sets SSTATE_MIRRORS with ?=, so it supplies
        # the effective http(s) mirror only when none is set explicitly.
        # Config only: the build drops a caller's BAKAR_SSTATE_MIRROR_URL and
        # exports cfg.sstate_mirror_url, so reading the env here would disagree.
        mirror_url = (cfg.sstate_mirror_url or "").strip()
        if cfg.use_shared_cache and mirror_url.startswith(("http://", "https://")):
            mirrors = f"{mirror_url.rstrip('/')}/all/PATH"
    if "http://" not in mirrors and "https://" not in mirrors:
        return _ok(name, Severity.INFO, "no http(s) sstate mirror configured")
    sstate = os.environ.get("SSTATE_DIR") or cfg.sstate_dir
    if not sstate:
        return _skip(name, Severity.INFO, "no sstate directory configured")
    on_nfs = mounts.is_path_on_nfs(Path(sstate))
    if on_nfs is None:
        return _fail(
            name,
            Severity.WARN,
            f"could not determine the filesystem of sstate directory {sstate}",
        )
    if on_nfs:
        return _fail(
            name,
            Severity.BLOCK,
            f"SSTATE_MIRRORS names an http(s) mirror ({mask_url_userinfo(mirrors.strip())}) "
            f"while sstate directory {sstate} is on NFS",
            fix_hint="use a file:// mirror or move the sstate directory off NFS",
        )
    return _ok(name, Severity.INFO, f"http(s) sstate mirror with local sstate directory {sstate}")


def _display_mirror(url: str) -> str:
    """``url`` without userinfo, so a mirror password never reaches check output."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        netloc = host + (f":{parts.port}" if parts.port else "")
        if not parts.scheme or not netloc:
            return url.rsplit("@", 1)[-1]
        return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))
    except ValueError:
        return url.rsplit("@", 1)[-1]


def _check_mirror_reachable(name: str, url: str | None, doc: str, fallback: str) -> CheckResult:
    mirror = (url or "").strip()
    if not mirror:
        return _skip(name, Severity.INFO, "no mirror URL configured")
    shown = _display_mirror(mirror)
    if not mirror.lower().startswith(("http://", "https://")):
        # A file:// mirror is a valid SSTATE_MIRRORS source; there is no server to probe.
        return _ok(name, Severity.INFO, f"mirror {shown} is not an http(s) URL, so it is not probed")
    if probes.http_reachable(mirror, timeout=3.0):
        return _ok(name, Severity.INFO, f"mirror {shown} is reachable")
    return _fail(
        name,
        Severity.WARN,
        f"mirror {shown} did not answer; {fallback}",
        fix_hint=doc,
    )


def check_sstate_mirror_reachable(cfg: BuildConfig) -> CheckResult:
    """Warn when the configured sstate mirror does not answer an HTTP probe."""
    return _check_mirror_reachable(
        "sstate-mirror-reachable",
        cfg.sstate_mirror_url,
        "docs/features/sstate-mirror.md#what-your-host-needs",
        "builds rebuild what the mirror would have supplied",
    )


def check_dl_mirror_reachable(cfg: BuildConfig) -> CheckResult:
    """Warn when the configured download mirror does not answer an HTTP probe."""
    return _check_mirror_reachable(
        "dl-mirror-reachable",
        cfg.dl_mirror_url,
        "docs/features/dl-mirror.md#what-your-host-needs",
        "builds fall back to upstream fetches",
    )


def check_dl_mirror_paths_ready(cfg: BuildConfig) -> CheckResult:
    """Warn when a configured ``dl_mirror_paths`` directory is not ready for the build."""
    name = "dl-mirror-paths-ready"
    if not cfg.dl_mirror_paths:
        return _skip(name, Severity.INFO, "no dl_mirror_paths configured")
    from bakar.steps import hub_mount

    statuses = hub_mount.probe_dirs(hub_mount.parse_dirs(cfg.dl_mirror_paths))
    bad = [s for s in statuses if s.state != "ready"]
    if not bad:
        return _ok(name, Severity.INFO, "ready: " + ", ".join(str(s.path) for s in statuses))
    return _fail(
        name,
        Severity.WARN,
        "not ready: " + "; ".join(f"{s.path} ({s.state})" for s in bad),
        fix_hint="docs/features/dl-mirror.md",
    )


_DL_MIRROR_LINKS_NAME_MAX = 10
_DL_MIRROR_LINKS_DEADLINE_S = 10.0


def check_dl_mirror_links(cfg: BuildConfig) -> CheckResult:
    """Link mirror payloads the downloads directory lacks; WARN at most, never BLOCK.

    The links are created by ``dl_link.apply_links``, the same call as
    ``bakar cache link-mirror --apply``; this function creates nothing itself.
    """
    name = "dl-mirror-links"
    if not cfg.dl_mirror_paths:
        return _skip(name, Severity.INFO, "no dl_mirror_paths configured")
    dl_dir = os.environ.get("DL_DIR") or cfg.dl_dir
    if not dl_dir:
        return _skip(name, Severity.INFO, "no downloads directory configured")
    from bakar.steps import dl_link, hub_mount

    statuses = hub_mount.probe_dirs(hub_mount.parse_dirs(cfg.dl_mirror_paths))
    ready = [s.path for s in statuses if s.state == "ready"]
    if not ready:
        return _skip(name, Severity.INFO, "no mirror directory is ready; see dl-mirror-paths-ready")
    try:
        plan = dl_link.plan_links(Path(dl_dir), ready, deadline_s=_DL_MIRROR_LINKS_DEADLINE_S)
    except OSError:
        return _skip(name, Severity.INFO, f"cannot read {dl_dir}")
    unlisted_note = ""
    if plan.unlisted:
        unlisted_note = "; mirror not listed: " + ", ".join(str(p) for p in plan.unlisted)
    empty_dirs = ", ".join(str(p) for p in plan.empty)
    empty_note = f"; mirror lists no files: {empty_dirs}" if plan.empty else ""
    note = unlisted_note + empty_note
    result = dl_link.apply_links(plan, Path(dl_dir))
    failed = result.kept.get(dl_link.KEPT_LINK_FAILED, 0)
    if failed:
        return _fail(
            name,
            Severity.WARN,
            f"{failed} link(s) could not be created in {dl_dir} ({result.first_error}); "
            f"run bakar cache link-mirror{note}",
        )
    if result.linked:
        names = ", ".join(neutralize(n) for n in sorted(result.linked_names)[:_DL_MIRROR_LINKS_NAME_MAX])
        return _ok(name, Severity.INFO, f"linked {result.linked} file(s) from the mirror: {names}{note}")
    if plan.listed == 0:
        return _skip(name, Severity.INFO, f"no mirror directory could be listed{note}")
    if plan.empty and len(plan.empty) == plan.listed:
        message = f"no file to link: {empty_dirs} {dl_link.EMPTY_HINT}{unlisted_note}"
        return _fail(name, Severity.WARN, message)
    return _ok(name, Severity.INFO, f"nothing to link{note}")


def check_store_stale_tarballs(cfg: BuildConfig) -> CheckResult:
    """Warn about ``git2_*.tar.gz.tmp`` files left over in the store host's DL_DIR."""
    name = "store-stale-tarballs"
    if cfg.cache_push_target:
        return _skip(name, Severity.INFO, "cache_push_target set (pusher host)")
    if not cfg.dl_dir:
        return _skip(name, Severity.INFO, "no downloads directory configured")
    cutoff = time.time() - _STALE_TARBALL_AGE_S
    stale: list[str] = []
    try:
        for entry in Path(cfg.dl_dir).glob("git2_*.tar.gz.tmp"):
            try:
                if entry.is_file() and not entry.is_symlink() and entry.stat().st_mtime < cutoff:
                    stale.append(entry.name)
            except OSError:
                continue
    except OSError:
        return _skip(name, Severity.INFO, f"cannot read {cfg.dl_dir}")
    if not stale:
        return _ok(name, Severity.INFO, "no stale git2 tarball temp files")
    names = ", ".join(sorted(stale)[:_STALE_TARBALL_LIST_MAX])
    return _fail(
        name,
        Severity.WARN,
        f"{len(stale)} stale git2_*.tar.gz.tmp file(s) older than 1 h in {cfg.dl_dir}: {names}",
    )


def _dl_dir_regular_bytes(root: str, deadline: float) -> int | None:
    """Sum regular-file sizes under ``root``; None when ``deadline`` passes first.

    Iterative so a deep tree cannot hit the recursion limit. Symbolic links are
    never followed and never counted, directories contribute no size, and the
    monotonic deadline is checked per entry. Raises OSError when ``root`` cannot
    be opened; unreadable subdirectories and vanished files are skipped.
    """
    total = 0
    pending = [root]
    first = True
    while pending:
        current = pending.pop()
        try:
            it = os.scandir(current)
        except OSError:
            if first:
                raise
            continue
        first = False
        with it:
            for entry in it:
                if time.monotonic() > deadline:
                    return None
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    total += st.st_size
                elif stat.S_ISDIR(st.st_mode):
                    pending.append(entry.path)
    return total


def check_dl_dir_size(cfg: BuildConfig) -> CheckResult:
    """Warn when the pusher host's DL_DIR has grown past the size limit."""
    name = "dl-dir-size"
    if not cfg.cache_push_target:
        return _skip(name, Severity.INFO, "no cache_push_target (store host)")
    if not cfg.dl_dir:
        return _skip(name, Severity.INFO, "no downloads directory configured")
    try:
        size = _dl_dir_regular_bytes(cfg.dl_dir, time.monotonic() + _DL_DIR_WALK_BOUND_S)
    except OSError:
        return _skip(name, Severity.INFO, f"cannot read {cfg.dl_dir}")
    if size is None:
        return _skip(name, Severity.INFO, "size not measured: walk exceeded 5 s")
    gb = size / 10**9
    if size > _DL_DIR_WARN_BYTES:
        return _fail(
            name,
            Severity.WARN,
            f"{gb:.1f} GB in {cfg.dl_dir} (limit 60 GB); run bakar cache prune-downloads to see what can be reclaimed",
        )
    return _ok(name, Severity.INFO, f"{gb:.1f} GB")


def check_nfs_delegations(cfg: BuildConfig) -> CheckResult:
    """Warn when this host exports the build tree and holds NFS delegations on it.

    When ``nfsd`` has handed a peer read delegations covering the build
    directory, every *local* open that conflicts with one must recall it first.
    The opening thread blocks in the kernel's ``__break_lease`` for up to
    ``/proc/sys/fs/lease-break-time`` seconds (45 by default) per file. bitbake's
    parse touches thousands of files, so a build on a heavily delegated tree
    stops looking like a build at all: the cooker sits at ~0% CPU with no parser
    children and no progress, while the client's keepalive pings keep answering
    "Still alive!" - indistinguishable from a hang unless you look at
    ``/proc/locks``.

    This is a ``Severity.WARN`` FAIL, never a BLOCK: the build is not guaranteed
    to stall (it depends on which files the recall actually conflicts with), and
    the condition clears on its own once the peer returns the delegations.
    SKIPs cleanly when nfsd is not running or the kernel files are unreadable,
    so a host that exports nothing never pays for this check.
    """
    name = "nfs-delegations"
    try:
        locks_raw = Path("/proc/locks").read_text()
    except OSError as exc:
        return _skip(name, Severity.WARN, f"/proc/locks unreadable: {exc}")

    topdir = cfg.resolved_tmpdir.resolve(strict=False)
    probe = topdir if topdir.exists() else cfg.workspace.resolve()
    try:
        stat_result = probe.stat()
    except OSError as exc:
        return _skip(name, Severity.WARN, f"cannot stat {probe}: {exc}")
    device = (os.major(stat_result.st_dev), os.minor(stat_result.st_dev))

    on_device, total = _deleg_counts(locks_raw, device)
    if on_device < _NFS_DELEG_WARN_THRESHOLD:
        return _ok(
            name,
            Severity.WARN,
            f"{on_device} NFS delegations on the build device ({total} host-wide)",
        )

    try:
        lease_break = _LEASE_BREAK_TIME_PATH.read_text().strip()
    except OSError:
        lease_break = "45"
    return _fail(
        name,
        Severity.WARN,
        f"{on_device} active NFS delegations on the build device ({probe}); a local build can stall "
        f"up to {lease_break}s per conflicting file while the kernel recalls each one",
        fix_hint=(
            "This host is exporting the build tree over NFS and a peer holds read delegations on it. "
            "Unmount the export on the peer (or stop its build) and re-check, or disable delegations "
            "on this host with `echo 0 > /proc/sys/fs/leases-enable` (root) before building locally. "
            "A stalled build shows a ~0% CPU cooker with no parser children and threads in "
            "__break_lease (check: grep -c DELEG /proc/locks)."
        ),
    )


_NFS_BUILD_TREE_HINT = (
    "Move the workspace and its build directory to a node-local ext4, btrfs or xfs path, then re-run. "
    "The shared sstate, downloads and ccache directories may stay on NFS."
)


def _undetermined_fs_reason(entry: tuple[str, str, str, str] | None) -> str | None:
    """Why a covering mount entry cannot name a real filesystem, or None when it can.

    ``None`` from :func:`_mount_entry_in` is a bounded-resolve timeout (or, in
    principle, no covering mount); an ``autofs`` entry is a trap the kernel
    resolves through to whatever gets auto-mounted, frequently NFS here. Neither
    confirms the path is local, so neither may PASS.
    """
    if entry is None:
        return "the mount lookup timed out or found no covering mount"
    if entry[2] == "autofs":
        return f"only an autofs trap covers it at {entry[1]} (not mounted yet)"
    return None


def _resolve_after_removal(paths: Sequence[Path], removed_tree: Path | None) -> dict[Path, Path | None]:
    """:func:`_resolve_bounded` for the layout left once ``removed_tree`` is gone.

    A link at or below ``removed_tree`` goes with it and the next build creates
    a plain directory there, so only the links above it are followed.
    """
    if removed_tree is None:
        return _resolve_bounded(paths)
    gone = {path for path in paths if path.is_relative_to(removed_tree)}
    parent = removed_tree.parent
    resolved = _resolve_bounded([*(path for path in paths if path not in gone), parent])
    base = resolved[parent]
    for path in gone:
        resolved[path] = None if base is None else base / path.relative_to(parent)
    return resolved


def check_workspace_filesystem(cfg: BuildConfig, *, removed_tree: Path | None = None) -> CheckResult:
    """Judge the workspace-root, TOPDIR and resolved-``TMPDIR`` fstypes.

    - A workspace or TOPDIR (``bsp_root/build_dir_name``) on nfs/nfs4 is
      refused: building through NFS is not supported. This is a
      ``Severity.BLOCK`` FAIL, judged first so the default all-on-NFS layout
      names the workspace rather than only its TMPDIR. Shared sstate, downloads
      and ccache directories on NFS stay supported (the cache checks judge
      those).
    - The resolved ``TMPDIR`` on nfs/nfs4 under a local build tree is fatal:
      bitbake's sanity check aborts (``TMPDIR ... can't be located on nfs``)
      and pseudo's hardlink tracking corrupts. This is a ``Severity.BLOCK``
      FAIL whose hint asks for node-local storage under the build ``TMPDIR``.
    - A path covered only by an ``autofs`` trap, or whose bounded mount lookup
      timed out, has an undetermined filesystem: a ``Severity.WARN`` FAIL,
      never a PASS.
    - The source workspace on a non-network blocking fstype (vfat/exfat/ntfs/9p
      or cifs/smb\\*) breaks the build through the *source layers* - case
      folding, missing xattrs, no atomic rename - regardless of where
      ``TMPDIR`` lives, so a local ``TMPDIR`` must NOT false-PASS it.
      This is a ``Severity.WARN`` FAIL.

    All-local or unrecognized fstypes PASS exactly as before.

    ``removed_tree`` is a directory the caller is about to remove: the paths are
    then judged where the next build creates them (:func:`_resolve_after_removal`).
    """
    name = "workspace-filesystem"
    try:
        mounts_raw = Path("/proc/mounts").read_text()
    except OSError as exc:
        return _skip(name, Severity.WARN, f"/proc/mounts unreadable: {exc}")

    # Resolve symlinks (strict=False semantics tolerate not-yet-created leaves): a
    # build/ or tmp symlinked onto an NFS target would otherwise be
    # classified by its lexical local path and wrongly PASS while bitbake follows
    # the link to NFS. All three targets share ONE bounded deadline, so a wedged
    # mount costs 20 s in total rather than 20 s per target; a timed-out target
    # resolves to None and falls through to the undetermined WARN below.
    ws_raw = cfg.workspace
    top_raw = cfg.bsp_root / cfg.build_dir_name
    tmp_raw = cfg.resolved_tmpdir
    resolved = _resolve_after_removal([ws_raw, top_raw, tmp_raw], removed_tree)
    workspace = resolved[ws_raw] or ws_raw
    topdir = resolved[top_raw] or top_raw
    tmpdir = resolved[tmp_raw] or tmp_raw
    ws_entry = _mount_entry_for_target(mounts_raw, workspace) if resolved[ws_raw] is not None else None
    top_entry = _mount_entry_for_target(mounts_raw, topdir) if resolved[top_raw] is not None else None
    tmp_entry = _mount_entry_for_target(mounts_raw, tmpdir) if resolved[tmp_raw] is not None else None
    ws_fstype = ws_entry[2] if ws_entry is not None else None
    tmp_fstype = tmp_entry[2] if tmp_entry is not None else None
    tmp_mount = tmp_entry[1] if tmp_entry is not None else None

    # (a) the workspace, then its build directory (TOPDIR), on NFS is refused
    # whatever TMPDIR is. TOPDIR holds bitbake.lock, the build config and the
    # default TMPDIR.
    for label, path, entry in (("workspace", workspace, ws_entry), ("build directory", topdir, top_entry)):
        if entry is not None and entry[2] in _FS_NFS:
            return _fail(
                name,
                Severity.BLOCK,
                f"{label} {path} is on {entry[2]} at {entry[1]}: building through NFS is not supported",
                fix_hint=_NFS_BUILD_TREE_HINT,
            )

    # (a2) resolved TMPDIR on NFS under a local build tree -> fatal, bitbake's
    # sanity check aborts.
    if tmp_fstype in _FS_NFS:
        return _fail(
            name,
            Severity.BLOCK,
            f"resolved TMPDIR {tmpdir} is on {tmp_fstype} at {tmp_mount}: bitbake aborts on TMPDIR over NFS",
            fix_hint=(
                "Put the build TMPDIR on node-local ext4, btrfs or xfs storage (a mount or symlink "
                "onto NFS at that path is the usual cause), then re-run."
            ),
        )

    # (b) an autofs-only entry or a timed-out lookup cannot confirm locality.
    for label, path, entry in (
        ("workspace", workspace, ws_entry),
        ("build directory", topdir, top_entry),
        ("TMPDIR", tmpdir, tmp_entry),
    ):
        reason = _undetermined_fs_reason(entry)
        if reason is not None:
            return _fail(
                name,
                Severity.WARN,
                f"the filesystem of the {label} {path} could not be determined: {reason}",
                fix_hint=(
                    f"Access {path} once so any automount completes (e.g. `ls {path}`), confirm it is a "
                    "node-local ext4/btrfs/xfs path, then re-run."
                ),
            )

    assert ws_entry is not None  # (b) returned for an undetermined workspace
    ws_mount = ws_entry[1]

    # (c) workspace on a non-NFS blocking fstype breaks the source layers
    # regardless of where TMPDIR lives.
    if ws_fstype in _FS_BLOCK:
        return _fail(
            name,
            Severity.WARN,
            f"{ws_fstype} at {ws_mount} cannot host a Yocto build",
            fix_hint=(
                "Move the workspace to a local ext4/btrfs/xfs path, e.g. /var/cache/sstate or ~/yocto, then re-run."
            ),
        )

    # (d) all-local or unrecognized fstype - unchanged.
    if ws_fstype in _FS_ALLOW:
        return _ok(name, Severity.WARN, f"{ws_fstype} at {ws_mount}")

    return _ok(name, Severity.WARN, f"{ws_fstype} (unrecognized, assumed OK)")


def _ccache_max_size_is_default(env: dict[str, str]) -> bool:
    """Return True when ccache's max_size comes from its built-in default.

    ``ccache --show-config`` annotates each value's origin, e.g.
    ``(default) max_size = 5.0 GiB`` versus ``(environment) max_size = 50.0 GB``
    or ``(/path/ccache.conf) max_size = 0``. A ``default`` origin means no cap is
    actually configured for this cache dir. On any error, return False so the
    caller falls back to the normal threshold check.
    """
    try:
        out = subprocess.run(
            ["ccache", "--show-config"],
            capture_output=True,
            text=True,
            timeout=5,
            env=env,
            check=False,
        )
    except FileNotFoundError, subprocess.TimeoutExpired:
        return False
    if out.returncode != 0:
        return False
    for line in out.stdout.splitlines():
        m = re.match(r"\((?P<origin>[^)]*)\)\s+max_size\s*=", line)
        if m:
            return m.group("origin") == "default"
    return False


def check_ccache_health(cfg: BuildConfig) -> CheckResult:
    """Verify the workspace ccache is not at its eviction threshold.

    ccache is a host-side directory the build reuses across runs. A
    near-full cache evicts entries on every store, defeating
    the speedup it exists to provide. This WARN check parses
    ``ccache --print-stats`` (ccache 4.0+) and fails when the cache is
    >=90% full so the user can grow ``max_size`` or clear the cache before
    the next build wastes cycles.

    SKIP when ccache is disabled (``[build] ccache = false``, mirroring
    :func:`check_shared_cache_mounts`'s ``cfg.ccache`` gate - a populated
    cache dir surviving from before ccache was disabled would otherwise
    still get a fullness WARN for a feature nothing writes to anymore), the
    ccache directory has not been populated yet, the ``ccache`` binary is
    missing, the stats command fails, or the stats output predates the 4.0
    machine-readable keys.
    """
    name = "ccache-health"
    if not cfg.ccache:
        return _skip(name, Severity.WARN, "ccache disabled ([build] ccache = false)")
    ccache_dir = cfg.effective_ccache_dir
    if not ccache_dir.exists():
        return _skip(
            name,
            Severity.WARN,
            f"{ccache_dir} absent; ccache populates on first build",
        )

    if shutil.which("ccache") is None:
        return _skip(name, Severity.WARN, "ccache binary not on PATH")

    env = {**os.environ, "CCACHE_DIR": str(ccache_dir)}
    try:
        out = subprocess.run(
            ["ccache", "--print-stats"],
            capture_output=True,
            text=True,
            timeout=5,
            env=env,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return _skip(name, Severity.WARN, f"ccache --print-stats failed: {exc}")
    if out.returncode != 0:
        return _skip(
            name,
            Severity.WARN,
            out.stderr.strip() or "ccache --print-stats exited non-zero",
        )

    cache_size: int | None = None
    max_size: int | None = None
    for line in out.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        key, value = parts
        if key == "cache_size_kibibyte":
            try:
                cache_size = int(value)
            except ValueError:
                continue
        elif key in ("max_cache_size_kibibyte", "max_size_kibibyte"):
            # ccache 4.x renamed max_size_kibibyte -> max_cache_size_kibibyte;
            # accept both so the check works across versions.
            try:
                max_size = int(value)
            except ValueError:
                continue

    if cache_size is None or max_size is None:
        return _skip(
            name,
            Severity.WARN,
            "ccache --print-stats output missing size keys",
        )

    if max_size == 0:
        return _ok(
            name,
            Severity.WARN,
            "ccache uncapped (max cache size = 0)",
        )

    # The build configures ccache via oe-core's CCACHE_CONFIGPATH
    # (meta/conf/ccache.conf, uncapped). The doctor only sets CCACHE_DIR, so
    # when no cap is configured for this dir, max_size resolves to ccache's
    # built-in 5 GiB default that nothing enforces - failing against it is a
    # false positive. Report the size without the threshold check in that case.
    if _ccache_max_size_is_default(env):
        used = _fmt_size(cache_size * 1024)
        return _ok(
            name,
            Severity.WARN,
            f"{used} cached; max_size not configured here (build sets its own ccache config)",
        )

    ratio = cache_size / max_size
    used = _fmt_size(cache_size * 1024)
    cap = _fmt_size(max_size * 1024)
    pct = int(ratio * 100)
    if ratio < 0.90:
        return _ok(name, Severity.WARN, f"{pct}% full ({used} of {cap})")

    return _fail(
        name,
        Severity.WARN,
        f"{pct}% full ({used} of {cap})",
        fix_hint=(
            f"Grow the cache with `ccache --max-size=<larger-than-{cap}>` "
            "or clear it with `ccache -C` before the next build."
        ),
    )


def check_sccache_dist(cfg: BuildConfig) -> CheckResult:
    """Verify the sccache client + scheduler are usable when distributed compile is on.

    SKIP at INFO severity when ``cfg.use_sccache_dist`` is False - the user
    did not opt into distributed compilation so there is nothing to verify and
    the build is byte-for-byte unchanged.

    When enabled, the check enforces three prerequisites so a missing one fails
    fast at BLOCK severity instead of silently degrading to a local-only
    compile:

    1. The ``sccache`` binary is on PATH (the overlay routes ``CC`` through it).
    2. The configured scheduler URL responds: the host/port from
       ``cfg.sccache_scheduler_url`` is parsed and a 1-second TCP
       ``create_connection`` to it succeeds (mirroring :func:`check_hashserv`).
       An unset URL fails too - there is nothing to distribute to.
    3. The running client has distributed compile enabled: ``sccache
       --dist-status`` exits 0 and does not report ``Disabled``. A reachable scheduler with
       a client whose ``~/.config/sccache/config`` lacks the auth token still
       compiles local-only, which the TCP probe alone cannot catch.
    """
    name = "sccache-dist"
    if not cfg.use_sccache_dist:
        return _skip(name, Severity.INFO, "distributed compile not configured ([build] sccache_dist = false)")

    if shutil.which("sccache") is None:
        return _fail(
            name,
            Severity.BLOCK,
            "sccache binary not found on PATH",
            fix_hint="Install sccache (e.g. `cargo install sccache` or your package manager).",
        )

    url = cfg.sccache_scheduler_url
    if not url:
        return _fail(
            name,
            Severity.BLOCK,
            "sccache_dist is enabled but no scheduler URL is set",
            fix_hint="Set [build] sccache_scheduler_url or pass --sccache-scheduler URL.",
        )

    try:
        parsed = urllib.parse.urlparse(url)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        # The parser's error quotes the part it rejects, which can be the password.
        host = port = None
    if host is None or port is None:
        return _fail(
            name,
            Severity.BLOCK,
            f"scheduler URL `{mask_endpoint(url)}` has no host:port to probe",
            fix_hint="Use a URL like http://localhost:10600 with an explicit port.",
        )

    # A `#`, `?` or `/` in the password ends the parsed host early, so the parsed
    # host and port can be the user and the start of the password.
    shown = mask_endpoint(url) if "@" in url else f"{host}:{port}"
    try:
        sock = socket.create_connection((host, port), timeout=1.0)
    except OSError, UnicodeError:
        return _fail(
            name,
            Severity.BLOCK,
            f"scheduler unreachable at {shown}",
            fix_hint="Start the sccache-dist scheduler and confirm the URL/port.",
        )
    sock.close()

    # A reachable scheduler is necessary but not sufficient: if the running
    # sccache client never loaded its dist config (e.g. ~/.config/sccache/config
    # lacks the auth token) it reports "Disabled" and every compile silently
    # runs local-only. `sccache --dist-status` is the only signal that reflects
    # the client's real runtime state, so probe it rather than trust the TCP
    # connect alone. A client that does not run or answer in time must not
    # block - the scheduler is reachable.
    try:
        status = subprocess.run(
            ["sccache", "--dist-status"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return _ok(name, Severity.BLOCK, f"sccache present; scheduler reachable at {shown}")

    if "Disabled" in status.stdout:
        return _fail(
            name,
            Severity.BLOCK,
            "sccache client reports distributed compile disabled",
            fix_hint=(
                "Set [dist] scheduler_url and [dist.auth] token in ~/.config/sccache/config, "
                "then restart the client: sccache --stop-server && "
                "SCCACHE_CONF=~/.config/sccache/config sccache --start-server."
            ),
        )

    if status.returncode != 0:
        # Deferred: cache_render loads rich.
        from bakar.cache_render import mask_cluster_error

        raw = status.stderr.strip() or status.stdout.strip()
        withheld = _withhold_config_error(raw)
        detail = mask_cluster_error(withheld, url)
        msg = f"sccache --dist-status exited {status.returncode}"
        # Only a config or startup error is sure to break the build: this call
        # asks the server on sccache's default port, not the build's socket.
        return _fail(
            name,
            Severity.BLOCK if withheld != raw else Severity.WARN,
            f"{msg}: {detail}" if detail else msg,
            fix_hint="Fix the sccache client until `sccache --dist-status` exits 0, then re-run `bakar doctor`.",
        )

    base = f"sccache present; scheduler reachable at {shown}; client dist enabled"
    capacity = _parse_cluster_capacity(status.stdout)
    message = f"{base}; cluster: {capacity}" if capacity else base
    return _ok(name, Severity.BLOCK, message)


def check_hashserv(cfg: BuildConfig) -> CheckResult:
    """Verify the workspace hashserv daemon is reachable when configured.

    SKIP at INFO severity when ``cfg.use_hashequiv`` is False - the user
    did not opt into the persistent daemon so the overlay's ``auto``
    fallback is in play and there is nothing to inspect.

    When configured, the check probes three layers in order: (1) the
    recorded PID is alive AND its cmdline names ``bitbake-hashserv``
    (delegated to :func:`bakar.hashserv.is_running`), (2) the PID and port
    state is still readable via :func:`bakar.hashserv.read_state` (a
    concurrent ``bakar hashserv stop`` between the PID-liveness probe and
    the read is treated as "not running"), and (3) a TCP connect to the
    configured bind host (``localhost`` when unset) on ``<port>`` succeeds
    within 1s.
    Only when all three pass does the check PASS at WARN severity.
    """
    from bakar import central_service, hashserv

    name = "hashserv"
    if not cfg.use_hashequiv:
        return _skip(name, Severity.INFO, "hashserv daemon not configured ([build] hashserv = false)")

    if not hashserv.is_running(cfg.hashserv_state_key):
        # The build auto-starts the daemon via _build_env, so a not-yet-running
        # daemon is benign as long as the bitbake-hashserv binary is present -
        # warning here fires on every pre-build doctor run for no reason. Only
        # flag the case the user cannot recover by building: the binary is not
        # synced, so the build silently falls back to bitbake's per-build "auto"
        # server and loses the persistent cross-build hash-equivalence DB.
        if hashserv.binary_available(cfg.bsp_root):
            return _ok(name, Severity.INFO, "daemon not running; bakar build will auto-start it")
        return _fail(
            name,
            Severity.WARN,
            "hashserv enabled but bitbake-hashserv is not synced; builds fall back to "
            "bitbake's per-build auto server (no persistent cross-build hash DB)",
            fix_hint="sync the workspace so bitbake-hashserv exists, then `bakar hashserv start`",
        )

    # is_running() returned True but the PID/port files may vanish mid-check (a
    # concurrent `bakar hashserv stop`, or a crash between the two writes): treat
    # that race as the daemon not running.
    state = hashserv.read_state(cfg.hashserv_state_key)
    if state is None:
        return _fail(
            name,
            Severity.WARN,
            "hashserv daemon is not running (state files vanished mid-check)",
            fix_hint="bakar hashserv start",
        )
    pid, port = state

    bind_host = cfg.cluster_bind_host or "localhost"
    url = hashserv.bound_url(port, cfg.cluster_bind_host)
    if not central_service.is_listening(bind_host, port, timeout=1.0):
        return _fail(
            name,
            Severity.WARN,
            f"daemon configured but unreachable at {url} (PID {pid} alive, TCP probe failed)",
            fix_hint="bakar hashserv stop && bakar hashserv start",
        )
    return _ok(name, Severity.WARN, f"running at {url} (PID {pid})")


def check_daemon_state(cfg: BuildConfig) -> CheckResult:
    """Refuse a per-workspace hashserv/prserv daemon whose state sits on NFS.

    SKIP when neither per-workspace daemon is actually in use: hashserv is off
    or points at a central endpoint, AND prserv points at a central endpoint - a node fully on the central tier never
    touches its own state directory for either service. Delegates the
    network-filesystem predicate to :func:`bakar.hashserv.daemon_state_refusal`
    rather than re-deriving it, so this check and the launch-gate refusal
    (steps layer) can never drift apart on what counts as unsafe.
    """
    from bakar import hashserv

    name = "daemon-state"
    hashserv_in_use = cfg.bb_hashserve is None and cfg.use_hashequiv
    prserv_in_use = cfg.prserv_host is None
    if not hashserv_in_use and not prserv_in_use:
        return _skip(name, Severity.BLOCK, "no per-workspace hashserv/prserv daemon in use")

    reason = hashserv.daemon_state_refusal(cfg)
    if reason is not None:
        return _fail(
            name,
            Severity.BLOCK,
            reason,
            fix_hint=("set [build] bb_hashserve / prserv_host to the central tier, or point sstate_dir at local disk"),
        )
    return _ok(name, Severity.BLOCK, "per-workspace daemon state is on local disk")


# Host-specific variables that, if they feed bitbake task signatures, make
# sstate hashes vary across builds/hosts. Each must be excluded from
# signature computation with a ``[vardepsexclude]`` annotation.
_HASH_LEAK_VARS: tuple[str, ...] = (
    "DATETIME",
    "BUILD_REPRODUCIBLE_BINARIES",
    "PWD",
    "USER",
    "HOME",
    "HOSTNAME",
)


def _scan_hash_leak_conf_files(conf_dir: Path) -> list[Path]:
    """Return ``local.conf`` plus sibling conf-include/overlay files to scan.

    kas may write the host-variable assignments into ``local.conf`` directly
    (``local_conf_header``) or into a sibling ``.conf``/``.inc`` include in the
    same ``conf`` directory. Scanning the whole conf dir covers design
    assumption A2's fallback without parsing every overlay reference.
    """
    files: list[Path] = []
    local_conf = conf_dir / "local.conf"
    if local_conf.is_file():
        files.append(local_conf)
    try:
        siblings = sorted(conf_dir.glob("*.conf")) + sorted(conf_dir.glob("*.inc"))
    except OSError:
        return files
    for path in siblings:
        if path == local_conf or not path.is_file():
            continue
        files.append(path)
    return files


def check_sstate_hash_leak(cfg: BuildConfig) -> CheckResult:
    """Warn when host-specific variables can corrupt sstate task signatures.

    Yocto computes sstate hashes from the variables a task depends on. If a
    host-varying variable (``DATETIME``, ``PWD``, ``USER``, ``HOME``,
    ``HOSTNAME``, ``BUILD_REPRODUCIBLE_BINARIES``) is assigned in
    ``<build dir>/conf/local.conf`` (or a sibling conf-include/overlay) without a
    matching ``[vardepsexclude]`` annotation, that variable leaks into the
    signature and breaks sstate reuse across builds and hosts.

    This is advisory (``WARN``, never ``BLOCK``): it scans config text, not
    real signatures. It reads only host-side files. ``_skip`` when
    ``local.conf`` does not exist yet (pre-sync).
    """
    name = "sstate-hash-leak"
    conf_dir = cfg.bsp_root / cfg.build_dir_name / "conf"
    local_conf = conf_dir / "local.conf"
    if not local_conf.is_file():
        return _skip(name, Severity.WARN, f"{local_conf} not present (pre-sync)")

    conf_files = _scan_hash_leak_conf_files(conf_dir)
    assigned: set[str] = set()
    excluded: set[str] = set()
    for path in conf_files:
        try:
            text = path.read_text()
        except OSError:
            continue
        non_comment_lines = "\n".join(line for line in text.splitlines() if not re.match(r"^\s*#", line))
        for var in _HASH_LEAK_VARS:
            # Detect assignments: =, ?=, ??=, :=, +=, .=, =. and :override-suffix forms
            if re.search(
                rf"^\s*{re.escape(var)}(?::[A-Za-z0-9_-]+)*\s*(?:\?\?=|\?=|:=|\+=|\.=|=\.|=)",
                non_comment_lines,
                re.MULTILINE,
            ):
                assigned.add(var)
            # Only count exclusion annotations that are not commented out
            if re.search(rf"\[\s*vardepsexclude\s*\].*\b{re.escape(var)}\b", non_comment_lines):
                excluded.add(var)

    leaked = sorted(var for var in assigned if var not in excluded)
    if not leaked:
        return _ok(name, Severity.WARN, "no host-specific variables leak into sstate signatures")

    leaked_list = ", ".join(leaked)
    fix_lines = "\n".join(f'{var}[vardepsexclude] += "{var}"' for var in leaked)
    return _fail(
        name,
        Severity.WARN,
        f"host-specific variable(s) assigned without [vardepsexclude]: {leaked_list}",
        fix_hint=(
            "Add a [vardepsexclude] annotation in local.conf (or an overlay) so these "
            f"do not corrupt sstate hashes:\n{fix_lines}"
        ),
    )


# Checks that run unconditionally for every BSP family. Per-BSP extras
# are sourced from ``BspModel.doctor_extras`` at dispatch time.
#
# NOTE: this tuple is the run registry; its order does not matter (checks are
# independent). The pre-flight REPORT is sorted by group via ``CHECK_GROUPS``
# below - when adding a check here, also list it in the matching group there.
def _is_loopback(host: str) -> bool:
    h = host.strip("[]")  # tolerate a bracketed IPv6 literal like [::1]
    return h in {"localhost", "127.0.0.1", "::1"} or h.startswith("127.")


def endpoint_unusable(service: str, endpoint: str) -> bool:
    """Whether BitBake cannot use ``endpoint`` for ``service`` because it holds a credential.

    BitBake splits both endpoints on ``:`` and takes exactly a host and a port,
    so ``user:secret@host:port`` stops the build. Only a hashserv ``ws://`` or
    ``wss://`` URL is passed on whole.
    """
    return "@" in endpoint and not (service == "hashserv" and endpoint.startswith(("ws://", "wss://")))


def _unusable_endpoint(name: str, severity: Severity, unusable: dict[str, str]) -> CheckResult:
    """The failure for ``unusable``, a map of service name to endpoint."""
    listed = ", ".join(f"{service} endpoint {mask_endpoint(endpoint)}" for service, endpoint in unusable.items())
    return _fail(
        name,
        severity,
        f"BitBake cannot parse the credential in the central {listed}",
        fix_hint="set it to a plain host:port; only a hashserv ws:// or wss:// URL can hold a credential",
    )


def _probe_endpoint(endpoint: str, default_port: int, probe: Callable[[str, int], bool]) -> tuple[bool, str]:
    """Return whether ``endpoint`` answers, and its ``host:port`` with any credential masked."""
    host, port = split_host_port(endpoint, default_port)
    try:
        answers = probe(host, port)
    except UnicodeError:
        # The resolver refuses a label over 63 characters.
        answers = False
    return answers, f"{'***@' if '@' in endpoint else ''}{host}:{port}"


def _check_central_endpoint(
    *,
    name: str,
    endpoint: str | None,
    default_port: int,
    probe: Callable[[str, int], bool],
    service: str,
) -> CheckResult:
    """Cluster-mode liveness of a central-tier endpoint.

    Only runs in cluster mode - ``run_all`` filters the cluster checks out when
    ``cfg.cluster`` is False. An unset endpoint is WARN (a cluster build with no
    central service is almost always a misconfiguration, but must not block); a
    loopback endpoint is WARN (valid on the hub, poisonous when the config is
    reused on another node); one BitBake cannot parse is BLOCK, without a probe;
    unreachable is BLOCK; reachable is PASS.
    """
    config_key = {"hashserv": "bb_hashserve", "prserv": "prserv_host"}[service]
    if not endpoint:
        return _fail(
            name,
            Severity.WARN,
            f"cluster mode is on but no central {service} is configured - intentional?",
            fix_hint=f"set [build] {config_key} to the shared {service} endpoint, or disable cluster mode",
        )
    if endpoint_unusable(service, endpoint):
        return _unusable_endpoint(name, Severity.BLOCK, {service: endpoint})
    host, _port = split_host_port(endpoint, default_port)
    if _is_loopback(host):
        return _fail(
            name,
            Severity.WARN,
            f"central {service} endpoint {mask_endpoint(endpoint)} is loopback - valid only on the hub node, "
            "but breaks when this config is reused on another cluster node",
        )
    answers, shown = _probe_endpoint(endpoint, default_port, probe)
    if answers:
        return _ok(name, Severity.BLOCK, f"central {service} reachable at {shown}")
    return _fail(
        name,
        Severity.BLOCK,
        f"central {service} unreachable at {shown}",
        fix_hint=f"start the central {service} service, or fix [build] {config_key}",
    )


def check_central_hashserv(cfg: BuildConfig) -> CheckResult:
    """Cluster-mode central hashserv liveness (bb_hashserve); filtered out when cluster is off."""
    from bakar import hashserv

    return _check_central_endpoint(
        name="central-hashserv",
        endpoint=cfg.bb_hashserve,
        default_port=hashserv.CENTRAL_DEFAULT_PORT,
        probe=hashserv.central_listening,
        service="hashserv",
    )


def check_central_prserv(cfg: BuildConfig) -> CheckResult:
    """Cluster-mode central prserv liveness (prserv_host); filtered out when cluster is off."""
    from bakar import prserv

    return _check_central_endpoint(
        name="central-prserv",
        endpoint=cfg.prserv_host,
        default_port=prserv.CENTRAL_DEFAULT_PORT,
        probe=prserv.central_listening,
        service="prserv",
    )


def check_central_endpoints(cfg: BuildConfig) -> CheckResult:
    """Single-node view of configured central endpoints: warn when one does not answer.

    Cluster mode has its own BLOCK-severity central-hashserv/central-prserv
    checks, so this one stands down there and only covers a single-node build
    that still points at a central service.
    """
    from bakar import hashserv, prserv

    name = "central-endpoints"
    if cfg.cluster:
        return _skip(name, Severity.INFO, "cluster mode is on; central-hashserv and central-prserv cover this")
    configured = {"hashserv": cfg.bb_hashserve or "", "prserv": cfg.prserv_host or ""}
    unusable = {service: endpoint for service, endpoint in configured.items() if endpoint_unusable(service, endpoint)}
    if unusable:
        return _unusable_endpoint(name, Severity.WARN, unusable)
    reachable: list[str] = []
    unreachable: list[str] = []
    for service, endpoint, default_port, probe in (
        ("hashserv", cfg.bb_hashserve, hashserv.CENTRAL_DEFAULT_PORT, hashserv.central_listening),
        ("prserv", cfg.prserv_host, prserv.CENTRAL_DEFAULT_PORT, prserv.central_listening),
    ):
        if not endpoint:
            continue
        answers, shown = _probe_endpoint(endpoint, default_port, probe)
        (reachable if answers else unreachable).append(f"{service} at {shown}")
    if not reachable and not unreachable:
        return _skip(name, Severity.INFO, "no central hashserv or prserv endpoint configured")
    if not unreachable:
        return _ok(name, Severity.WARN, f"central {', '.join(reachable)} reachable")
    return _fail(
        name,
        Severity.WARN,
        f"central {', '.join(unreachable)} unreachable",
        fix_hint="bakar settings set build.cluster true",
    )


# bitbake's built-in runqueue schedulers; any other BB_SCHEDULER value must be
# a class that BB_SCHEDULERS makes importable.
_BUILTIN_SCHEDULERS: tuple[str, ...] = ("basic", "speed", "completion")


def check_scheduler_value(cfg: BuildConfig) -> CheckResult:
    """Warn when ``scheduler`` names something other than a built-in bitbake scheduler."""
    name = "scheduler"
    scheduler = (cfg.scheduler or "").strip()
    if not scheduler:
        return _skip(name, Severity.INFO, "no scheduler configured")
    if scheduler in _BUILTIN_SCHEDULERS:
        return _ok(name, Severity.WARN, f"scheduler {scheduler} is a bitbake built-in")
    return _fail(
        name,
        Severity.WARN,
        f"scheduler {scheduler!r} is not one of bitbake's built-in schedulers "
        f"({', '.join(_BUILTIN_SCHEDULERS)}); a custom scheduler needs BB_SCHEDULERS to name its class",
    )


def check_shared_cache_mounts(cfg: BuildConfig, *, read_only: bool = False) -> CheckResult:
    """Cluster-mode: verify each effective shared cache dir is a writable NFS mount.

    Only runs in cluster mode (run_all filters the cluster checks out otherwise).
    Validates the *effective* dirs the build uses - the SSTATE_DIR/DL_DIR env
    overrides and effective_ccache_dir, not the raw config fields - and probes the
    ccache dir only when ccache is enabled. The order is load-bearing: a tempfile
    write probe runs for every dir first (it triggers an autofs automount and is
    truthful where os.access lies under NFS root_squash), THEN /proc/mounts is
    read exactly once and every probed dir is evaluated against that single
    snapshot. A silently-local shared dir is a BLOCK (a private cache defeats
    cross-node reuse); clock skew and soft mounts are WARN riders off the same
    probe file.

    ``read_only`` writes no probe file, so write access and clock skew are not
    judged and the message says so; existence and the mount type still are.
    """
    name = "shared-mounts"
    # (label, path, critical): sstate + downloads must be the shared NFS mounts
    # for cross-node reuse, so a local one is a BLOCK. ccache is non-critical - a
    # local ccache is a legitimate config (it only loses cross-node hit-rate, it
    # does not make the build wrong), so a non-shared ccache is a WARN.
    targets = list(cfg.effective_cache_targets)
    if not targets:
        return _skip(name, Severity.BLOCK, "cluster mode with no shared cache directories configured")

    block_problems: list[str] = []
    warnings: list[str] = []
    oks: list[str] = []

    # Probe every target first (existence + a write probe that triggers an
    # autofs automount) before touching /proc/mounts, so the mounts table is
    # read exactly once for the whole check instead of once per target.
    probed: list[tuple[str, Path, bool]] = []
    for label, path, critical in targets:
        sink = block_problems if critical else warnings
        if not path.exists():
            sink.append(f"{label} {path} is missing")
            continue
        if read_only:
            probed.append((label, path, critical))
            continue
        # Write probe first: triggers an autofs automount and is truthful where
        # os.access lies on an NFS root_squash export. A unique temp name avoids a
        # stale probe from a killed run colliding under PID reuse.
        try:
            fd, probe_name = tempfile.mkstemp(prefix=".bakar-doctor-probe-", dir=path)
        except OSError:
            sink.append(f"{label} {path} exists but is not writable")
            continue
        probe = Path(probe_name)
        try:
            os.close(fd)
            skew = abs(time.time() - probe.stat().st_mtime)
        finally:
            probe.unlink(missing_ok=True)
        if skew > 5.0:
            warnings.append(f"{label}: clock skew ~{skew:.0f}s across the shared mount")
        probed.append((label, path, critical))

    # Read /proc/mounts once, after every write probe (so a just-triggered
    # autofs automount shows for all targets), and evaluate every probed
    # target against that single snapshot. An unreadable /proc/mounts must not
    # discard the existence/writability findings already collected above, so
    # record the read failure per target instead of returning early.
    mounts_raw: str | None = None
    mounts_error: OSError | None = None
    try:
        mounts_raw = Path("/proc/mounts").read_text()
    except OSError as exc:
        mounts_error = exc

    for label, path, critical in probed:
        sink = block_problems if critical else warnings
        if mounts_raw is None:
            sink.append(f"{label} {path}: /proc/mounts unreadable: {mounts_error}")
            continue
        entry = _mount_entry_in(mounts_raw, path)
        if entry is None:
            sink.append(f"{label} {path}: no covering mountpoint in /proc/mounts")
            continue
        source, mountpoint, fstype, opts = entry
        if fstype not in {"nfs", "nfs4"}:
            sink.append(f"{label} {path} is not an NFS mount ({fstype} at {mountpoint})")
            continue
        opt_set = opts.split(",")
        if "soft" in opt_set and "softerr" not in opt_set:
            warnings.append(
                f"{label} {source} is a soft mount (a timed-out request reports EIO, "
                "indistinguishable from a failing disk; use softerr or hard)"
            )
        oks.append(f"{label} {source}")

    if block_problems:
        return _fail(
            name,
            Severity.BLOCK,
            "; ".join(block_problems),
            fix_hint=(
                "mount the shared NFS exports (hard or softerr) at these paths "
                "so the node does not build into a private cache"
            ),
        )
    detail = "; ".join(oks)
    if read_only and detail:
        detail += "; write access not tested"
    if warnings:
        return _fail(name, Severity.WARN, "; ".join(warnings) + (f" ({detail})" if detail else ""))
    return _ok(name, Severity.BLOCK, detail or "shared cache mounts OK")


def _cache_mounts_result(statuses: list[cache_mounts.CacheMountStatus]) -> CheckResult:
    """Turn already-computed :class:`~bakar.cache_mounts.CacheMountStatus` values into a result.

    Pure formatting: takes no config and runs no probe, so ``run_all``'s
    pre-phase and the thin registered :func:`check_cache_mounts` can both
    build their result through this one function without either re-running
    :func:`bakar.cache_mounts.assess_cache_mounts`.

    Any target's problem (:attr:`~bakar.cache_mounts.CacheMountStatus.blocking`)
    fails the check at BLOCK severity, regardless of ``critical`` - the
    cache-mount-readiness spec's "any effective cache directory" wording
    carries no criticality carve-out.
    """
    name = "cache-mounts"
    if not statuses:
        return _skip(name, Severity.BLOCK, "no effective cache directories configured")

    detail = cache_mounts.cache_mount_blocking_detail(statuses)
    if detail is not None:
        return _fail(name, Severity.BLOCK, detail, fix_hint=cache_mounts.CACHE_MOUNT_REMEDIATION_HINT)

    oks = [f"{s.label} {s.source or s.fstab_source or 'local'} ({s.fstype})" for s in statuses]
    return _ok(name, Severity.BLOCK, "; ".join(oks))


def check_cache_mounts(cfg: BuildConfig) -> CheckResult:
    """Registered ``cache-mounts`` check: probe every effective cache directory.

    Runs in every mode (never filtered by ``_CLUSTER_CHECKS``) since a wedged
    NFS cache breaks a single-node build exactly as it breaks a cluster one.
    This function is for a caller that invokes checks individually outside
    ``run_all`` - ``run_all`` itself never calls it, so the readiness probe
    stays to exactly one invocation per run; see the pre-phase in ``run_all``
    and :func:`_cache_mounts_result`.
    """
    return _cache_mounts_result(cache_mounts.assess_cache_mounts(cfg.effective_cache_targets))


# Preflight audit (doctor-cluster-preflight): the severity policy is BLOCK iff a
# check's failure prevents a correct build, else WARN (a degradation) or INFO.
# The full surface was reviewed against that policy - every current severity is
# appropriate, so the audit produced no severity flips. Two overlaps with the
# Cluster-group checks are intentional and must NOT be "deduplicated"; see the
# inline notes on check_cache_dirs and check_hashserv.
SHARED_CHECKS: tuple[CheckFunc, ...] = (
    # First: the NFS cache-mount readiness probe. run_all's pre-phase runs the
    # single shared assessment before this check (or any cache-touching check)
    # is reached, so it must lead the list rather than sit wherever its "Caches
    # & storage" group placement would otherwise put it.
    check_cache_mounts,
    check_host_tools,
    # BLOCK: the env-set SSTATE_DIR/DL_DIR exist and are writable. Overlaps the
    # Cluster group's check_shared_cache_mounts (which validates the *effective*
    # dirs are NFS mounts) - related but distinct: this one validates presence,
    # that one validates the shared mount. Do not merge them.
    check_cache_dirs,
    check_sysctl,
    check_userns,
    check_disk_free,
    check_memory,
    check_nproc,
    check_bitbake_override,
    check_bitbake_locks,
    check_psi_support,
    check_systemd_scope,
    check_cgroup_v2,
    check_scope_controller_weights,
    check_git_global_config,
    check_kas_yaml_syntax,
    check_layer_history,
    check_workspace_filesystem,
    # WARN: this host exports the build tree over NFS and a peer holds
    # delegations on it, so local opens stall in __break_lease. Distinct from
    # check_workspace_filesystem, which judges the fstype of a build whose
    # workspace is an NFS *client* mount - this one fires on the NFS *server*.
    check_nfs_delegations,
    check_ccache_health,
    # Per-workspace hashserv daemon (127.0.0.1). Distinct from the Cluster
    # group's check_central_hashserv (the shared central-tier daemon) - same
    # word, different service.
    check_hashserv,
    check_daemon_state,
    check_sccache_dist,
    check_sstate_hash_leak,
    check_override_syntax,
    check_host_preflight,
    # BLOCK x3: the host uninative tarball's wiring, glibc invariant, and payload
    # integrity. All three self-skip unless [build] uninative is on in host mode
    # on an Arch-family host, so they are host-pure and stay out of
    # _CLUSTER_CHECKS.
    check_uninative_fragment,
    check_uninative_glibc,
    check_uninative_checksum,
    # BLOCK + WARN: the state of the uninative payload cache under DL_DIR. Share
    # the same host-mode/Arch gate as the three above, so likewise host-pure.
    check_uninative_dldir_links,
    check_uninative_mirror_hit,
    # BLOCK: the post-build native-artifact leak scan. Listed here so it shares
    # the one assembly path and the crash isolation, but filtered out of every
    # run that did not ask for post-build checks; see _POST_BUILD_CHECKS.
    check_uninative_leak,
    check_central_hashserv,
    check_central_prserv,
    check_shared_cache_mounts,
    check_uninative_cluster_consistency,
    # INFO/WARN only: advisory forecast of native rebuilds from recorded revision sets.
    check_native_forecast,
    # WARN/INFO only, except the http-mirror-over-NFS sstate row (BLOCK).
    check_cache_push_service,
    check_sstate_mirror_shared_mount,
    # WARN only: a configured mirror that does not answer.
    check_sstate_mirror_reachable,
    check_dl_mirror_reachable,
    check_dl_mirror_paths_ready,
    check_store_stale_tarballs,
    check_dl_dir_size,
    check_dl_mirror_links,
    # WARN only: a scheduler bitbake does not ship, and central endpoints a
    # single-node build points at but cannot reach. central-endpoints is NOT a
    # _CLUSTER_CHECKS member: it must run when cluster mode is off.
    check_scheduler_value,
    check_central_endpoints,
)


# Cluster-mode checks, filtered out of run_all when cfg.cluster is False so a
# default single-node build never runs or lists them.
_CLUSTER_CHECKS: tuple[CheckFunc, ...] = (
    check_central_hashserv,
    check_central_prserv,
    check_shared_cache_mounts,
    # Cluster-only despite its "Uninative wiring" report group: it publishes and
    # compares per-node ceiling records on the shared mount, which only exists
    # (and only matters) in cluster mode. Membership here is what keeps it out of
    # a single-node run's output entirely.
    check_uninative_cluster_consistency,
)


# Post-build checks, filtered out of run_all unless its ``post_build`` argument
# is True. Unlike _CLUSTER_CHECKS the gate is the caller's
# explicit request rather than config: these read what a build produced, so a
# pre-flight run has nothing for them to read and would pay a full native-tree
# walk for a guaranteed skip. Membership is what keeps them out of an ordinary
# ``bakar doctor`` and out of the pre-flight gate inside ``bakar build``.
_POST_BUILD_CHECKS: tuple[CheckFunc, ...] = (check_uninative_leak,)


# Checks that read a cache directory, so run_all's cache-mounts pre-phase must
# skip them (never call them) when the shared assessment found any effective
# cache directory unusable - starting one against a dead NFS share is exactly
# the hang the pre-phase probe exists to prevent.
_CACHE_TOUCHING_CHECKS: tuple[CheckFunc, ...] = (
    check_cache_dirs,
    check_disk_free,
    check_ccache_health,
    check_hashserv,
    check_daemon_state,
    check_shared_cache_mounts,
    check_uninative_dldir_links,
    check_uninative_mirror_hit,
    check_uninative_cluster_consistency,
    check_native_forecast,
    check_sstate_mirror_shared_mount,
    check_store_stale_tarballs,
    check_dl_mirror_links,
)


# Single source of the pre-flight report's grouping and sort order. Each check
# runs independently (run_all passes only cfg, so SHARED_CHECKS order never
# affects results); this table alone decides how the printed report is sorted
# by group. KEEP THE CHECKS SORTED BY GROUP: assign every new check to exactly
# one group here, beside its siblings - a check name absent from every group
# renders under a trailing "Other" section so it is never dropped, but it will
# not be grouped with its peers until listed.
CHECK_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Compute & parallelism",
        ("nproc", "sccache-dist", "memory"),
    ),
    (
        "Tools",
        ("host-tools",),
    ),
    (
        "Caches & storage",
        (
            "cache-mounts",
            "cache-dirs",
            "ccache-health",
            "hashserv",
            "daemon-state",
            "sstate-hash-leak",
            "disk-free",
            "native-rebuild-forecast",
            "cache-push-service",
            "sstate-mirror-shared-mount",
            "sstate-mirror-reachable",
            "dl-mirror-reachable",
            "dl-mirror-paths-ready",
            "store-stale-tarballs",
            "dl-dir-size",
            "dl-mirror-links",
        ),
    ),
    (
        "Cluster",
        ("central-hashserv", "central-prserv", "central-endpoints", "shared-mounts"),
    ),
    (
        "Host tuning",
        (
            "sysctl",
            "userns",
            "workspace-filesystem",
            "psi_support",
            "systemd-scope",
            "cgroup-v2",
            "scope-controller-weights",
            "host-preflight",
        ),
    ),
    # Its own group rather than folded into "Host tuning": these read one
    # installed package's fragment and report on a single wiring chain, so a
    # reader diagnosing a uninative problem wants them adjacent rather than
    # interleaved with sysctl and cgroup findings.
    (
        "Uninative wiring",
        (
            "uninative-fragment",
            "uninative-glibc",
            "uninative-checksum",
            "uninative-dldir-links",
            "uninative-mirror-hit",
            "uninative-cluster-ceiling",
            "uninative-leak",
        ),
    ),
    (
        "Workspace & build config",
        (
            "git-global-config",
            "kas-yaml-syntax",
            "layer-history",
            "override-syntax",
            "bitbake-override",
            "bitbake-locks",
            "scheduler",
        ),
    ),
)


# Per-check metadata: (registered ``name`` string, ceiling severity the check
# can emit across its own _ok/_fail/_skip call sites). Built once so
# run_all's except-Exception branch can resolve a crashed check's real
# registered name and severity instead of the raw Python __name__ (which does
# not always match, e.g. check_psi_support registers "psi_support") and a
# hardcoded WARN. Checks that vary severity by branch (e.g. check_psi_support,
# check_sccache_dist) are listed at their maximum. Every check function used
# in any run_all-assembled list - SHARED_CHECKS, the NXP/TI BspModel
# doctor_extras, and the bbsetup-only extras - is covered so a crash from any
# of them resolves correctly; a check omitted here falls back to its raw
# __name__ and Severity.WARN, matching the prior behavior.
_CHECK_METADATA: tuple[tuple[CheckFunc, str, Severity], ...] = (
    (check_host_tools, "host-tools", Severity.BLOCK),
    (check_cache_mounts, "cache-mounts", Severity.BLOCK),
    (check_cache_dirs, "cache-dirs", Severity.BLOCK),
    (check_sysctl, "sysctl", Severity.WARN),
    (check_userns, "userns", Severity.WARN),
    (check_disk_free, "disk-free", Severity.BLOCK),
    (check_memory, "memory", Severity.WARN),
    (check_nproc, "nproc", Severity.INFO),
    (check_bitbake_override, "bitbake-override", Severity.INFO),
    (check_bitbake_locks, "bitbake-locks", Severity.BLOCK),
    (check_psi_support, "psi_support", Severity.WARN),
    (check_systemd_scope, "systemd-scope", Severity.WARN),
    (check_cgroup_v2, "cgroup-v2", Severity.WARN),
    (check_scope_controller_weights, "scope-controller-weights", Severity.WARN),
    (check_git_global_config, "git-global-config", Severity.BLOCK),
    (check_kas_yaml_syntax, "kas-yaml-syntax", Severity.BLOCK),
    (check_layer_history, "layer-history", Severity.WARN),
    (check_workspace_filesystem, "workspace-filesystem", Severity.BLOCK),
    (check_ccache_health, "ccache-health", Severity.WARN),
    (check_hashserv, "hashserv", Severity.WARN),
    (check_daemon_state, "daemon-state", Severity.BLOCK),
    (check_sccache_dist, "sccache-dist", Severity.BLOCK),
    (check_sstate_hash_leak, "sstate-hash-leak", Severity.WARN),
    (check_override_syntax, "override-syntax", Severity.BLOCK),
    (check_host_preflight, "host-preflight", Severity.BLOCK),
    (check_uninative_fragment, "uninative-fragment", Severity.BLOCK),
    (check_uninative_glibc, "uninative-glibc", Severity.BLOCK),
    (check_uninative_checksum, "uninative-checksum", Severity.BLOCK),
    (check_uninative_dldir_links, "uninative-dldir-links", Severity.BLOCK),
    (check_uninative_mirror_hit, "uninative-mirror-hit", Severity.WARN),
    (check_uninative_leak, "uninative-leak", Severity.BLOCK),
    (check_central_hashserv, "central-hashserv", Severity.BLOCK),
    (check_central_prserv, "central-prserv", Severity.BLOCK),
    (check_shared_cache_mounts, "shared-mounts", Severity.BLOCK),
    (check_uninative_cluster_consistency, "uninative-cluster-ceiling", Severity.BLOCK),
    (check_native_forecast, "native-rebuild-forecast", Severity.WARN),
    (check_cache_push_service, "cache-push-service", Severity.WARN),
    (check_sstate_mirror_shared_mount, "sstate-mirror-shared-mount", Severity.BLOCK),
    (check_sstate_mirror_reachable, "sstate-mirror-reachable", Severity.WARN),
    (check_dl_mirror_reachable, "dl-mirror-reachable", Severity.WARN),
    (check_dl_mirror_paths_ready, "dl-mirror-paths-ready", Severity.WARN),
    (check_store_stale_tarballs, "store-stale-tarballs", Severity.WARN),
    (check_dl_dir_size, "dl-dir-size", Severity.WARN),
    (check_dl_mirror_links, "dl-mirror-links", Severity.WARN),
    (check_scheduler_value, "scheduler", Severity.WARN),
    (check_central_endpoints, "central-endpoints", Severity.WARN),
    # NXP and Qualcomm (BspModel.doctor_extras)
    (check_manifest_consistency, "manifest", Severity.BLOCK),
    # NXP-only (BspModel.doctor_extras)
    (check_forks_linux_imx, "forks-linux-imx", Severity.INFO),
    (check_git_object_cache, "git-cache", Severity.INFO),
    # TI-only (BspModel.doctor_extras)
    (check_ti_layertool_present, "ti-layertool", Severity.BLOCK),
    (check_ti_layertool_config_consistency, "ti-config", Severity.INFO),
    (check_forks_ti_linux_kernel, "forks-ti-linux-kernel", Severity.INFO),
    (check_forks_ti_u_boot, "forks-ti-u-boot", Severity.INFO),
    # bbsetup-only (appended directly in run_all)
    (check_bbsetup_initialized, "bbsetup-init", Severity.BLOCK),
    (check_bbsetup_config_sources, "bbsetup-sources", Severity.BLOCK),
)

_CHECK_SEVERITY: dict[str, Severity] = {name: sev for _func, name, sev in _CHECK_METADATA}
_CHECK_NAME: dict[CheckFunc, str] = {func: name for func, name, _sev in _CHECK_METADATA}


def group_results(results: list[CheckResult]) -> list[tuple[str, list[CheckResult]]]:
    """Order check results into display groups for the pre-flight report.

    Returns ``(group_name, rows)`` pairs in ``CHECK_GROUPS`` order, each group's
    rows kept in the order they were produced. A result whose name is not listed
    in ``CHECK_GROUPS`` is collected into a trailing ``"Other"`` group so a newly
    added check still appears. Groups with no rows are omitted.
    """
    by_name: dict[str, str] = {n: g for g, names in CHECK_GROUPS for n in names}
    buckets: dict[str, list[CheckResult]] = {g: [] for g, _ in CHECK_GROUPS}
    other: list[CheckResult] = []
    for r in results:
        group = by_name.get(r.name)
        (buckets[group] if group is not None else other).append(r)
    grouped = [(g, buckets[g]) for g, _ in CHECK_GROUPS if buckets[g]]
    if other:
        grouped.append(("Other", other))
    return grouped


def _failed_check_severity(name: str, cfg: BuildConfig) -> Severity:
    """The severity of a check that crashed or timed out, which has no verdict of its own."""
    # These runs never block on the manifest, so not knowing its state must not block them either.
    if name == "manifest" and (cfg.kas_yaml_override is not None or (cfg.bsp_family == "qcom" and cfg.skip_sync)):
        return Severity.WARN
    return _CHECK_SEVERITY.get(name, Severity.WARN)


def _check_name(check: CheckFunc) -> str:
    return _CHECK_NAME.get(check, getattr(check, "__name__", "unknown"))


def _select_checks(
    cfg: BuildConfig,
    bsp: BspModel | None,
    *,
    post_build: bool,
    only: Collection[str] | None,
    exclude: Collection[str] | None,
) -> tuple[CheckFunc, ...]:
    """Assemble the checks ``run_all`` runs for ``cfg``, in run order."""
    if bsp is None:
        checks: tuple[CheckFunc, ...] = SHARED_CHECKS
    else:
        checks = SHARED_CHECKS + tuple(bsp.doctor_extras)
    if cfg.bsp_family == "bbsetup":
        checks = (*checks, check_bbsetup_initialized, check_bbsetup_config_sources)
    if not cfg.cluster:
        checks = tuple(c for c in checks if c not in _CLUSTER_CHECKS)
    if not post_build:
        checks = tuple(c for c in checks if c not in _POST_BUILD_CHECKS)
    if only is not None:
        checks = tuple(c for c in checks if _check_name(c) in only)
    if exclude:
        checks = tuple(c for c in checks if _check_name(c) not in exclude)
    return checks


@dataclass
class _CacheProbe:
    """Outcome of the cache-mount pre-phase; the default is "not probed"."""

    statuses: list[cache_mounts.CacheMountStatus] | None = None
    seconds: float = 0.0
    timed_out: bool = False
    crashed: bool = False
    crash_exc: BaseException | None = None


def _probe_cache_mounts(cfg: BuildConfig, check_deadline: float) -> _CacheProbe:
    """Assess the cache mounts on a daemon thread, joined with ``check_deadline``.

    The pre-phase runs under the same daemon-thread + deadline-join pattern as
    every other check (doctor-check-crash-isolation spec: "Each pre-flight
    doctor check SHALL run under an individual deadline of 180 seconds", with
    no stated exception for cache-mounts). Before this fix only probe_statfs's
    own internal 20s bound covered the probe itself; the surrounding
    mount-table/fstab classification and the pre-phase call as a whole had no
    deadline wrapper at all.

    The probe thread also carries its own try/except Exception, same as
    ``_run_isolated`` - an uncaught exception here used to die silently, leave
    the status set as None with no other signal, and fall through to a SKIP
    ("no effective cache directories configured") that read as a clean
    all-clear over directories whose health was never actually determined.
    """
    probe = _CacheProbe()
    slot: dict[str, Any] = {}

    def _run() -> None:
        try:
            slot["result"] = cache_mounts.assess_cache_mounts(cfg.effective_cache_targets)
        except Exception as exc:  # noqa: BLE001 - a crash here must not silently pass every gated check
            slot["exc"] = exc

    thread = threading.Thread(target=_run, daemon=True)
    start = time.monotonic()
    thread.start()
    thread.join(timeout=check_deadline)
    probe.seconds = time.monotonic() - start
    if thread.is_alive():
        probe.timed_out = True
    elif "exc" in slot:
        probe.crashed = True
        probe.crash_exc = slot["exc"]
    else:
        probe.statuses = slot.get("result")
    return probe


def _unusable_caches(cfg: BuildConfig, probe: _CacheProbe) -> tuple[bool, str]:
    """Whether cache-touching checks must be gated, and which targets to name.

    Gate on any problem: CacheMountStatus.blocking covers every unusable target
    regardless of criticality (cache-mount-readiness spec: "any effective cache
    directory"). When the pre-phase timed out OR crashed, no status set was
    produced at all, so every effective cache target is treated as unusable - a
    check reading any of them would hang (or read stale/unknown state) on
    exactly the share the pre-phase never got to classify. A crash must be
    treated identically to a timeout here: otherwise every cache-touching check
    runs ungated against directories whose health was never determined.
    """
    if probe.statuses is not None:
        unusable = [s for s in probe.statuses if s.blocking]
        desc = ", ".join(f"{s.label} {s.path}" for s in unusable)
    elif probe.timed_out or probe.crashed:
        unusable = []
        desc = ", ".join(f"{label} {path}" for label, path, _critical in cfg.effective_cache_targets)
    else:
        unusable = []
        desc = ""
    return bool(unusable) or probe.timed_out or probe.crashed, desc


def _cache_mounts_row(probe: _CacheProbe, check_deadline: float) -> CheckResult:
    """The ``cache-mounts`` row, built from the pre-phase rather than a second probe."""
    if probe.timed_out:
        return CheckResult(
            name="cache-mounts",
            severity=_CHECK_SEVERITY.get("cache-mounts", Severity.BLOCK),
            status=Status.FAIL,
            message=(f"did not finish within {check_deadline:g}s (a filesystem it reads may be unresponsive)"),
        )
    if probe.crashed:
        return CheckResult(
            name="cache-mounts",
            severity=_CHECK_SEVERITY.get("cache-mounts", Severity.BLOCK),
            status=Status.FAIL,
            message=f"check crashed: {probe.crash_exc!r}",
        )
    # Neither timed out nor crashed, so the probe thread stored its result.
    return _cache_mounts_result(cast("list[cache_mounts.CacheMountStatus]", probe.statuses))


def _cache_gated_row(name: str, probe: _CacheProbe, unusable_desc: str) -> CheckResult:
    """The SKIP row of a cache-touching check that must not run."""
    if probe.timed_out:
        message = f"not run: cache-mounts assessment did not complete (unusable: {unusable_desc}) (see cache-mounts)"
    elif probe.crashed:
        message = f"not run: cache-mounts assessment crashed (unusable: {unusable_desc}) (see cache-mounts)"
    else:
        message = f"not run: {unusable_desc} unusable (see cache-mounts)"
    return CheckResult(
        name=name,
        severity=_CHECK_SEVERITY.get(name, Severity.WARN),
        status=Status.SKIP,
        message=message,
    )


def _call_check(check: CheckFunc, cfg: BuildConfig, *, removed_tree: Path | None, read_only: bool) -> CheckResult:
    """Call ``check``, passing the extra arguments the few checks that take them need."""
    if check is check_workspace_filesystem:
        return check_workspace_filesystem(cfg, removed_tree=removed_tree)
    if check is check_disk_free:
        return check_disk_free(cfg, removed_tree=removed_tree)
    if check is check_uninative_dldir_links:
        return check_uninative_dldir_links(cfg, read_only=read_only or removed_tree is not None)
    if check is check_uninative_cluster_consistency:
        return check_uninative_cluster_consistency(cfg, read_only=read_only or removed_tree is not None)
    if check is check_shared_cache_mounts:
        return check_shared_cache_mounts(cfg, read_only=read_only)
    if check is check_bitbake_locks:
        return check_bitbake_locks(cfg, read_only=read_only)
    if check is check_kas_yaml_syntax:
        return check_kas_yaml_syntax(cfg, read_only=read_only)
    return check(cfg)


def _run_isolated(  # noqa: PLR0913 - forwards run_all's per-check keyword options
    check: CheckFunc,
    name: str,
    cfg: BuildConfig,
    check_deadline: float,
    *,
    removed_tree: Path | None,
    read_only: bool,
) -> tuple[CheckResult, float]:
    """Run one check on a daemon thread; return its row and the seconds it took."""
    slot: dict[str, Any] = {}

    def _run() -> None:
        try:
            slot["result"] = _call_check(check, cfg, removed_tree=removed_tree, read_only=read_only)
        except Exception as exc:  # noqa: BLE001 - one check's bug must not abort the doctor run
            slot["exc"] = exc

    thread = threading.Thread(target=_run, daemon=True)
    join_timeout = None if check in _POST_BUILD_CHECKS else check_deadline
    thread_start = time.monotonic()
    thread.start()
    thread.join(timeout=join_timeout)
    elapsed = time.monotonic() - thread_start

    if thread.is_alive():
        result = CheckResult(
            name=name,
            severity=_failed_check_severity(name, cfg),
            status=Status.FAIL,
            message=(f"did not finish within {check_deadline:g}s (a filesystem it reads may be unresponsive)"),
        )
    elif "exc" in slot:
        result = CheckResult(
            name=name,
            severity=_failed_check_severity(name, cfg),
            status=Status.FAIL,
            message=f"check crashed: {slot['exc']!r}",
        )
    else:
        result = slot["result"]
    return result, elapsed


def run_all(  # noqa: PLR0913 - keyword-only options on one runner entry point
    cfg: BuildConfig,
    bsp: BspModel | None = None,
    *,
    post_build: bool = False,
    on_check: Callable[[CheckEvent], None] | None = None,
    only: Collection[str] | None = None,
    exclude: Collection[str] | None = None,
    deadline: float | None = None,
    removed_tree: Path | None = None,
    read_only: bool = False,
) -> list[CheckResult]:
    """Run every applicable check, return results in order.

    ``only``, when given, keeps just the checks whose registered name is in
    it, applied after every other filter; ``exclude`` drops the checks whose
    name is in it, after ``only``. ``deadline`` replaces
    ``_CHECK_DEADLINE_SECONDS`` for every per-check join and the cache-mount
    pre-phase join; post-build checks still run with no deadline.

    ``removed_tree`` names the directory a ``--clean`` removes after this run,
    so ``workspace-filesystem`` judges the layout that removal leaves,
    ``disk-free`` skips the device it frees, ``uninative-dldir-links`` deletes
    nothing and ``uninative-cluster-ceiling`` publishes nothing.

    ``read_only`` is for a run that must change nothing, such as a dry run: those
    two checks behave the same way, ``shared-mounts`` writes no probe file,
    ``bitbake-locks`` removes no stale lock and ``kas-yaml-syntax`` fetches and
    checks out no repository. Unlike ``removed_tree`` it relaxes no verdict about
    the layout or the disk. It leaves ``dl-mirror-links`` as is, so such a caller
    also excludes that check.

    When ``bsp`` is provided, the assembled list is
    ``SHARED_CHECKS + bsp.doctor_extras``. ``bsp=None`` runs only
    ``SHARED_CHECKS`` - the generic BYO path
    (``commands._workspace._dispatch_from_yaml`` returns ``bsp=None`` when the
    YAML does not target an NXP/TI SoM); family-specific gates such as
    ``check_forks_linux_imx`` would always fail in that mode and are
    skipped.

    When ``cfg.bsp_family == "bbsetup"`` the bbsetup pre-flight checks
    are appended after the shared checks (bbsetup has no ``BspModel``,
    so it cannot carry them via ``doctor_extras``).

    ``post_build`` is additive rather than a mode switch: False (the default)
    filters ``_POST_BUILD_CHECKS`` out, True leaves them in alongside every
    pre-flight check, so a post-build run is a superset of an ordinary one.
    Keyword-only with a default so the existing two-argument callers and test
    stubs keep working untouched.

    Each check runs on its own daemon thread and the main thread joins with a
    ``_CHECK_DEADLINE_SECONDS`` timeout, so a check reading a wedged NFS mount
    fails the one check under its registered ceiling severity instead of
    hanging the whole run; the timed-out thread is abandoned (daemon, never
    joined again). ``_POST_BUILD_CHECKS`` run with no deadline. ``on_check``,
    when given, is called with a ``start`` event immediately before a check
    begins and an ``end`` event once its result has been appended to the
    returned list - for every check, whether it ran, was skipped by the
    cache-mount gate, crashed, or timed out.
    """
    checks = _select_checks(cfg, bsp, post_build=post_build, only=only, exclude=exclude)
    check_deadline = _CHECK_DEADLINE_SECONDS if deadline is None else deadline
    results: list[CheckResult] = []

    def _emit(phase: str, name: str, result: CheckResult | None, seconds: float) -> None:
        if on_check is None:
            return
        status = result.status.value if result is not None else ""
        severity = result.severity.value if result is not None else ""
        on_check(CheckEvent(phase=phase, name=name, status=status, severity=severity, seconds=seconds))

    # Pre-phase: the cache-mount readiness probe runs at most once per call,
    # ahead of every other check, so an idle automount is mounted before any
    # cache-touching check reads it and no check ever starts against a dead
    # share. check_cache_mounts's own result is built from this same
    # assessment via _cache_mounts_row rather than by calling
    # check_cache_mounts(cfg) itself, which would re-run the probe. Its
    # on_check start/end pair brackets this pre-phase call, not the later loop
    # iteration that appends its result.
    probe = _CacheProbe()
    if check_cache_mounts in checks:
        _emit("start", "cache-mounts", None, 0.0)
        probe = _probe_cache_mounts(cfg, check_deadline)
    any_cache_unusable, unusable_desc = _unusable_caches(cfg, probe)

    for check in checks:
        if check is check_cache_mounts:
            result = _cache_mounts_row(probe, check_deadline)
            results.append(result)
            _emit("end", result.name, result, probe.seconds)
            continue
        resolved_name = _check_name(check)
        _emit("start", resolved_name, None, 0.0)
        if any_cache_unusable and check in _CACHE_TOUCHING_CHECKS:
            result, elapsed = _cache_gated_row(resolved_name, probe, unusable_desc), 0.0
        else:
            result, elapsed = _run_isolated(
                check, resolved_name, cfg, check_deadline, removed_tree=removed_tree, read_only=read_only
            )
        results.append(result)
        _emit("end", resolved_name, result, elapsed)
    return results


def blocking_failures(results: list[CheckResult]) -> list[CheckResult]:
    return [r for r in results if r.severity is Severity.BLOCK and r.status is Status.FAIL]


def any_blocking_failure(results: list[CheckResult]) -> bool:
    return bool(blocking_failures(results))


def doctor_failure_text(results: list[CheckResult]) -> str | None:
    """One bounded line naming every blocking failure, or None when none failed."""
    failed = blocking_failures(results)
    if not failed:
        return None
    entries = []
    for r in failed:
        name, message = one_line(r.name), one_line(r.message)
        entries.append(f"{name}: {message}" if message else name)
    return join_bounded(entries)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


_SEV_RANK = {Severity.INFO: 0, Severity.WARN: 1, Severity.BLOCK: 2}


def _max_sev(a: Severity, b: Severity) -> Severity:
    return a if _SEV_RANK[a] >= _SEV_RANK[b] else b


def _dir_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.stat(Path(root) / name, follow_symlinks=False).st_size
            except OSError:
                continue
    return total


def _fmt_size(num_bytes: float) -> str:
    from bakar.fmt import fmt_bytes

    return fmt_bytes(num_bytes)
