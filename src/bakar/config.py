"""Build configuration: the data types and the default values.

The :class:`BuildConfig` carries everything `bakar build` needs to
dispatch a single run for either BSP family. ``bsp_family`` is fixed
at construction time (the dispatcher in cli.py inspects the manifest
filename or the user-supplied YAML and feeds the answer into
:func:`bakar.config_resolve.resolve`); every path property branches on
that field so the rest of bakar does not have to know about the
workspace layout.

Env overrides and argument resolution live in :mod:`bakar.config_resolve`,
which imports this module and which this module must not import.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

# Runtime, not TYPE_CHECKING-guarded: the three config types annotate fields of
# ``ResolveRequest``, and a guarded import leaves ``get_type_hints`` on that
# dataclass raising ``NameError``. None of the three imports ``bakar.config``,
# so this closes no cycle.
from bakar import bounded_probe, bsp_detect, build_layout
from bakar.preset_config import PresetEntry  # noqa: TC001
from bakar.user_config import UserConfig  # noqa: TC001
from bakar.workspace_config import WorkspaceConfig  # noqa: TC001

# ---------------------------------------------------------------------------
# NXP defaults (i.MX BSP, scarthgap warmup machine).
# Any of these can be overridden by BAKAR_* env vars; CLI flags override env.
# ---------------------------------------------------------------------------

# Workspace-relative directory names a per-workspace feed occupies. Named here
# rather than spelled at each use because two modules need them to agree:
# ``effective_feed_dir`` builds the default feed path from the first, and remote
# dispatch excludes both from its additive mirror so the mirror can neither
# overwrite a remote feed nor replace a remote feed symlink with a local
# directory. A rename that updated only one of those would let it do so.
WORKSPACE_FEED_DIRNAME = "_feed"
FEED_STAGE_SUFFIX = "-stage"
WORKSPACE_FEED_STAGE_DIRNAME = f"{WORKSPACE_FEED_DIRNAME}{FEED_STAGE_SUFFIX}"

DEFAULT_NXP_MACHINE = "imx8mp-var-dart"
DEFAULT_NXP_DISTRO = "fsl-imx-xwayland"
DEFAULT_NXP_IMAGE = "core-image-minimal"
DEFAULT_NXP_MANIFEST = "imx-6.6.52-2.2.2.xml"
DEFAULT_NXP_REPO_BRANCH = "scarthgap"

# ---------------------------------------------------------------------------
# TI defaults (Sitara AM62x SoM, scarthgap-based Arago SDK 11.x).
# Pinned to the newest vendor-shipped TI BSP at task creation time;
# bumped when a new processor-sdk-*-config_var<N>.txt config lands.
# ---------------------------------------------------------------------------

DEFAULT_TI_MACHINE = "am62x-var-som"
DEFAULT_TI_DISTRO = "arago"
DEFAULT_TI_IMAGE = "var-thin-image"
DEFAULT_TI_MANIFEST = "processor-sdk-scarthgap-chromium-11.00.09.04-config_var01.txt"
DEFAULT_TI_REPO_BRANCH = "scarthgap_11.00.09.04_var01"

# ---------------------------------------------------------------------------
# Qualcomm QLI defaults (google-`repo` manifest build, scarthgap-based QLI).
# The manifest ships on a fixed branch of the quic-yocto/qcom-manifest repo;
# unlike NXP/TI there is no per-manifest branch inference.
# ---------------------------------------------------------------------------

DEFAULT_QCOM_MACHINE = "exmp-q911"
DEFAULT_QCOM_DISTRO = "qcom-wayland"
DEFAULT_QCOM_IMAGE = "qcom-multimedia-image"
DEFAULT_QCOM_MANIFEST = "qcom-6.6.119-QLI.1.8-Ver.1.1_qim-product-sdk-2.3.1.xml"
DEFAULT_QCOM_REPO_BRANCH = "qcom-linux-scarthgap"
DEFAULT_QCOM_REPO_URL = "https://github.com/quic-yocto/qcom-manifest"

DEFAULT_REPO_URL = "https://github.com/varigit/variscite-bsp-platform.git"

# TI Processor SDK config filename:
#   processor-sdk-<poky>-<flavour>-<sdk>-config_<var>.txt
# where <poky> is the LTS code name (scarthgap, walnascar, ...),
# <flavour> is "chromium" / "non-chromium" / etc,
# <sdk> is a 4-part TI SDK version (11.00.09.04),
# <var>  is "var01" / "var02" / ...
_TI_PROCESSOR_SDK_RE = re.compile(
    r"^processor-sdk-"
    r"(?P<poky>[A-Za-z]\w*)-"
    r".*?-"
    r"(?P<sdk>\d+\.\d+\.\d+\.\d+)-"
    r"config_(?P<var>var\d+)\.txt$"
)


def infer_bsp_branch(config_filename: str) -> str:
    """Derive the ``meta-variscite-bsp-ti`` branch from a TI config name.

    The canonical filename
    ``processor-sdk-scarthgap-chromium-11.00.09.04-config_var01.txt``
    parses to ``(poky=scarthgap, sdk=11.00.09.04, var=var01)`` and
    yields ``scarthgap_11.00.09.04_var01`` - the actual branch name on
    the layer repo.

    Returns ``"<unknown>"`` for inputs that do not match the regex
    (legacy ``arago-*.txt`` configs go through the legacy versioning
    scheme, which is out of scope for this helper).
    """
    m = _TI_PROCESSOR_SDK_RE.match(config_filename)
    if not m:
        return "<unknown>"
    return f"{m.group('poky')}_{m.group('sdk')}_{m.group('var')}"


@dataclass(frozen=True)
class BuildConfig:
    """Resolved settings for a single `bakar build` run.

    The BYO ``bakar build my.yml`` flow sets ``kas_yaml_override`` to
    the user-supplied path; the manifest-driven flow leaves it None and
    falls back to ``default_kas_yaml``.
    """

    workspace: Path
    bsp_family: Literal["nxp", "ti", "generic", "bbsetup", "qcom"]
    machine: str
    distro: str
    image: str
    manifest: str
    repo_url: str
    repo_branch: str
    kas_yaml_override: Path | None = field(default=None)
    # ``build --skip-sync``: no sync will run, so the build reads the workspace as it is.
    skip_sync: bool = False
    # Build-tuning fields sourced from config.toml [build]. These carry the
    # user-supplied values down to _build_env() which emits them into the
    # kas environment; env-var precedence is applied there, not here.
    dl_dir: str | None = field(default=None)
    sstate_dir: str | None = field(default=None)
    sstate_mirrors: str | None = field(default=None)
    # Where sstate_mirrors above came from: "config" for an explicitly set
    # value, "seed" when it was derived from a populated native seed, None when
    # there are no mirrors at all. Carried rather than re-derived because a seed
    # is worth ~65% of a cold build's wall-clock, and a build that silently got
    # that much faster is one nobody can compare against the run before it -
    # which is exactly how this project's own benchmark split into two
    # unrecorded regimes. The build announces the "seed" case; nothing else can
    # tell the two apart once the value is a bare string.
    sstate_mirrors_source: str | None = field(default=None)
    # Build-directory name template for a kas file in a linked meta-avocado
    # worktree; None means the default ``build-{stem}-{worktree}``. See
    # build_layout.worktree_build_template and bsp_root.
    worktree_build_dir_template: str | None = field(default=None)
    scheduler: str | None = field(default=None)
    pressure_max_cpu: float | None = field(default=None)
    pressure_max_io: float | None = field(default=None)
    pressure_max_memory: float | None = field(default=None)
    disk_free_threshold_gb: float = 50.0
    # Abort the build when every running task's log has been silent this many
    # seconds (a wedged task). 0 disables the stall guard. Read by
    # _run_pty_with_ui's watchdog in steps/kas_build.py.
    stall_abort_secs: int = 2700
    # `bakar stop`'s graceful SIGINT wait auto-escalates to SIGTERM->SIGKILL
    # after this many seconds. The 30s default bounds the wait so a wedged
    # cooker (dead client fds holding the server open) cannot deadlock `bakar
    # stop` when no operator is present to press Ctrl-C; set to 0 to restore the
    # unbounded wait. Read by commands/stop.py, overridable per-invocation via
    # `bakar stop --timeout`.
    stop_grace_seconds: int = 30
    # SIGINT the build as soon as any task fails, instead of waiting for every
    # already-running task to drain on its own schedule. Read by
    # _run_pty_with_ui's error watchdog in steps/kas_build.py.
    stop_on_error: bool = True
    # Transient systemd scope. When True (the default) `bakar build` and the
    # live `bakar bitbake` path run kas inside a `systemd-run
    # --user --scope` for session-survival and (opt-in) cgroup containment; see
    # bakar.build_scope. The knobs below tune the scope's resource controls.
    # None of these touch BB_NUMBER_THREADS / PARALLEL_MAKE.
    scope: bool = True
    # MemoryHigh/MemoryMax are OFF by default (0.0 = omit). On a host with a
    # large zram/zswap swap MemoryMax does NOT cap physical RAM - the cgroup
    # compresses its pages into zram (which lives in RAM) instead of OOMing, so
    # the "ceiling" is defeated and MemoryHigh's reclaim just forces a swap-
    # thrash that can soft-lock the box. Enable (set a 0<f<=1 fraction) only on a
    # dedicated build host where OOM-killing the build to protect the host is
    # wanted; build_scope then also sets MemorySwapMax=0 so the cap is real.
    scope_memory_high: float = 0.0
    scope_memory_max: float = 0.0
    scope_oom_score_adjust: int = 500
    scope_cpu_weight: int = 0
    scope_io_weight: int = 0
    # Structured milestone records to the systemd journal (start, phase changes,
    # task failures, a progress snapshot every journal_interval seconds, end).
    # Build output is NOT sent - it stays in kas.log; see bakar.journal for why
    # the firehose must not go to journald. Turn off on a host whose journal is
    # already at its SystemMaxUse cap and evicting.
    journal: bool = True
    journal_interval: int = 300
    # Post-build `bitbake -g` dependency-graph capture (see
    # ``steps/kas_build._capture_dependency_graph``). On by default; `[build]
    # capture_graph = false` or `bakar build --no-capture-graph` declines it.
    # Declining returns before the cooker-idle wait too, so it costs no waiting.
    capture_graph: bool = True
    use_hashequiv: bool = field(default=False)
    # ccache location. Per-workspace by default; opt into a single shared cache
    # across all workspaces via [build] ccache_shared, or pin an explicit path
    # via [build] ccache_dir.
    #
    # NOTE: when ccache_shared is True the single shared cache is still governed
    # by the build cap (CCACHE_MAXSIZE = 50G, set in the tuning overlays). One
    # cache feeding many BSPs may evict under that cap; raise CCACHE_MAXSIZE in
    # the environment (it overrides the overlay) when sharing widely.
    ccache_shared: bool = field(default=False)
    ccache_dir: str | None = field(default=None)
    # Local package feed location. Per-workspace by default; opt into a single
    # shared feed via [build] feed_shared, or pin an explicit path via [build]
    # feed_dir. See build_layout.shared_feed_dir() for why the shared default is the XDG data
    # home rather than the cache home.
    feed_shared: bool = field(default=False)
    feed_dir: str | None = field(default=None)
    # When True, `bakar build` samples /proc/pressure during the build and writes
    # the recommended pressure_max_* back to config.toml.
    psi_autocalibrate: bool = field(default=False)
    sstate_mirror_url: str | None = field(default=None)
    dl_mirror_url: str | None = field(default=None)
    dl_mirror_paths: str | None = field(default=None)
    cache_push_target: str | None = field(default=None)
    # Decoupled build parallelism sourced from config.toml [build]. All None ->
    # the existing NPROC-derived behavior. _build_env() exports NPROC from nproc
    # (cpu_count fallback when None), and BAKAR_PARALLEL_MAKE / BAKAR_BB_NUMBER_THREADS
    # only when their override is set.
    nproc: int | None = field(default=None)
    parallel_make: int | None = field(default=None)
    bb_number_threads: int | None = field(default=None)
    # Distributed-compile via sccache-dist. When sccache_dist is True the tuning
    # stack swaps OE's compiler launcher to sccache and the client points at
    # sccache_scheduler_url. Both default to their unset values, so a build is
    # byte-for-byte unchanged (ccache stays) until the user opts in.
    sccache_dist: bool = field(default=False)
    sccache_scheduler_url: str | None = field(default=None)
    # mold linker. When mold is True the tuning stack adds the meta-bakar-mold
    # layer and inherits mold.bbclass, injecting -fuse-ld=mold into target link
    # steps. mold_mode selects the gate: "list" (allow-list via MOLD_INCLUDED_PN,
    # the default), "global" (deny-list via MOLD_EXCLUDED_PN), "baseline"
    # (inject -fuse-ld=bfd over the allow-list for symmetric measurement), or
    # "baseline-global" (the bfd arm at deny-list scope, to A/B against a
    # "global" mold build over the same recipe set).
    # Default off, so a build is byte-for-byte unchanged until the user opts in.
    mold: bool = field(default=False)
    mold_mode: Literal["list", "global", "baseline", "baseline-global"] = "list"
    # Space-separated PN list appended to MOLD_EXCLUDED_PN (deny-list/global
    # scope only) via _inject_literal_mold. Lets a recipe discovered to break
    # under global mold be recorded once in config.toml rather than
    # rediscovered on every future global-mold build.
    mold_extra_excluded_pn: str | None = field(default=None)
    # Host-provided uninative tarball. When True *and* the host environment
    # qualifies (host mode, Arch-family distro, fragment installed - see
    # _uninative_extra_overlays), the tuning stack requires the fragment the
    # yocto-uninative-tarball package installs, pointing uninative at a tarball
    # built from the host's own glibc rather than the Yocto Project's.
    # Default off: enabling it changes NATIVELSBSTRING to "universal" and so
    # changes sstate signatures, which must be an explicit choice rather than a
    # consequence of which packages happen to be installed on the build host.
    uninative: bool = field(default=False)
    # Bind address for the workspace cache services (hashserv, prserv). None
    # means localhost-only (single-node default); set to a cluster-reachable IP
    # so other nodes can share one hashserv/prserv. See user_config.cluster_bind_host.
    cluster_bind_host: str | None = field(default=None)
    # Central cross-node tier endpoints (host:port), user-configured; the `bakar
    # setup` action that would provision them (CentralTierAction) is not wired to
    # any caller. When set, the build points BB_HASHSERVE / PRSERV_HOST at
    # the shared Rust/PostgreSQL services and skips the per-workspace bitbake
    # daemons; None keeps the per-workspace daemon path. See user_config.bb_hashserve.
    bb_hashserve: str | None = field(default=None)
    prserv_host: str | None = field(default=None)
    # Explicit cluster-mode opt-in (default off); the single gating signal for the
    # cluster preflight checks. See user_config.cluster.
    cluster: bool = field(default=False)
    # ccache enable toggle (default off). ccache and sccache co-exist as a hybrid:
    # the ccache overlay is selected whenever this flag is on (INCLUDING under
    # sccache_dist), so ccache is the local object cache for the non-allowlisted
    # recipe tail while sccache distributes the allowlisted heavy recipes.
    # use_ccache stays the parallelism-dominant-launcher marker (this flag AND NOT
    # sccache_dist). Set ccache=True to opt back into ccache.
    ccache: bool = field(default=False)
    # When False (the default while bakar is in use) the tuning stack strips
    # rm_work from both INHERIT and USER_CLASSES so recipe work dirs survive
    # (stone provisioning depends on previously-built native binaries). Set
    # rm_work=True to keep the default rm_work behavior.
    rm_work: bool = field(default=False)
    # When True, the live build UI loads persisted per-task timing baselines and
    # colors tasks that overrun their historical mean (drift). Default off so a
    # fresh checkout with no baseline history renders no misleading drift; opt in
    # via [build] show_baseline_drift / BAKAR_SHOW_BASELINE_DRIFT.
    show_baseline_drift: bool = field(default=False)
    # [host] doctor thresholds; defaults equal today's hardcoded literals in
    # diagnostics.py so verdicts are byte-identical until a value is written.
    # Resolved with precedence workspace .bakar.toml [host] > user config.toml [host] > default.
    host_inotify_instances: int = 4096
    host_inotify_watches: int = 524288
    host_swappiness_max: int = 20
    host_mem_min_gb: float = 16.0
    # Whether the user set repo_url (environment, vendor file or config.toml), also
    # when it equals the built-in default. Only such a URL re-points an existing
    # manifest checkout; see bakar.workspace.keep_default_origin.
    repo_url_explicit: bool = False

    @property
    def effective_ccache_dir(self) -> Path:
        """Host directory used as the build's ccache directory.

        Per-workspace by default (``<workspace>/ccache``), so each BSP keeps an
        isolated cache. An explicit ``ccache_dir`` is honored verbatim (a shared
        location of the user's choosing); otherwise ``ccache_shared`` selects a
        single cache under the XDG cache home (``~/.cache/bakar/ccache``) that
        every workspace reuses. oe-core sets ``CCACHE_BASEDIR``/``CCACHE_NOHASHDIR``,
        so a shared cache yields cross-workspace hits without path-keyed misses.
        """
        return (
            build_layout.shared_ccache_dir(self.ccache_dir, ccache_shared=self.ccache_shared)
            or self.workspace / "ccache"
        )

    @property
    def effective_cache_targets(self) -> tuple[tuple[str, Path, bool], ...]:
        """Configured cache dirs, in the form :func:`check_shared_cache_mounts` probes.

        Mirrors that check's precedence exactly (env wins over config, sstate
        and downloads are critical, ccache is not) so callers that need the
        same target list - the shared-mount check and NFS-resilience code -
        stay in lockstep with it rather than re-deriving their own copy.
        Unset entries are omitted; paths are returned unresolved, matching the
        shared-mount check's own unresolved use of them.
        """
        targets: list[tuple[str, Path, bool]] = []
        sstate = os.environ.get("SSTATE_DIR") or self.sstate_dir
        if sstate:
            targets.append(("sstate_dir", Path(sstate), True))
        dl = os.environ.get("DL_DIR") or self.dl_dir
        if dl:
            targets.append(("dl_dir", Path(dl), True))
        if self.ccache and self.effective_ccache_dir:
            targets.append(("ccache_dir", Path(self.effective_ccache_dir), False))
        return tuple(targets)

    @property
    def effective_feed_dir(self) -> Path:
        """Root of the local package feed this workspace renders into.

        Per-workspace by default (``<workspace>/_feed``), so two workspaces do
        not render into one another's feed. An explicit ``feed_dir`` is honored
        verbatim; otherwise ``feed_shared`` selects a single feed under the XDG
        data home that every workspace accumulates into.

        The shared case is the useful one for a multi-machine feed: one release's
        toolchain repository is release-global, so machines have to render into a
        common root for it to list the union of them rather than whichever
        machine rendered last.
        """
        return (
            build_layout.shared_feed_dir(self.feed_dir, feed_shared=self.feed_shared)
            or self.workspace / WORKSPACE_FEED_DIRNAME
        )

    @property
    def hashserv_state_key(self) -> Path:
        """Directory that keys the persistent hashserv daemon (port, DB, PID).

        Returns the effective SSTATE_DIR so every workspace sharing one sstate
        cache shares one daemon and one hash-equivalence DB - the cache and its
        equivalence index stay paired instead of being rebuilt per workspace. A
        live ``SSTATE_DIR`` env var wins over the config value, matching the dir
        the build actually writes to (``_build_env`` exports it via setdefault).
        Falls back to ``bsp_root`` (today's per-workspace behavior) when no
        sstate dir is configured.
        """
        sstate = os.environ.get("SSTATE_DIR") or self.sstate_dir
        # Absolutize with bounded_probe._lexical_normalize rather than Path.resolve():
        # a relative SSTATE_DIR would otherwise make the daemon's state dir (and
        # the port derived from it) depend on the CWD the CLI runs from, but
        # resolving symlinks against the filesystem is not needed for that - it
        # only needs to be absolute and stable. Path.resolve() also stats every
        # path component to follow symlinks, which can hang indefinitely on a
        # wedged NFS automount; every real caller of this property either
        # passes the result straight to network_state_reason/is_path_on_nfs
        # (which already does its OWN bounded, hang-safe resolution before
        # judging the mount) or uses it as a literal directory to read/write
        # daemon state under - neither needs symlink-accurate resolution here.
        return bounded_probe._lexical_normalize(Path(sstate)) if sstate else self.bsp_root

    @property
    def resolved_tmpdir(self) -> Path:
        """Directory bitbake uses as its build ``TMPDIR``.

        It is the workspace-relative ``bsp_root/build_dir_name/<tmp_leaf>``.
        ``tmp_leaf`` is ``tmp-glibc`` for the qcom family and ``tmp`` for every
        other, mirroring the build-dir layout each family produces (see the
        ``tmp_name`` split in ``commands/build.py``).

        Unlike :attr:`hashserv_state_key`, this never honors an env ``TMPDIR``:
        that is a universal POSIX temp path exported by CI runners and shells,
        never forwarded to bitbake, so honoring it would either inject ``/tmp``
        into local.conf or make the diagnostics judge a path the build never
        uses.
        """
        tmp_leaf = "tmp-glibc" if self.bsp_family == "qcom" else "tmp"
        return self.bsp_root / self.build_dir_name / tmp_leaf

    @property
    def prserv_state_key(self) -> Path:
        """Directory that keys the persistent prserv daemon (port, DB).

        Shares the hashserv state key (the effective SSTATE_DIR) so the PR
        service DB lives with the same shared-cache lineage as sstate and the
        hash-equivalence DB. PRs then stay monotonic across every build and
        workspace that shares the cache instead of resetting to r0 when one
        build tree's volatile TMPDIR is wiped (the cause of the
        version-going-backwards setscene rejections).
        """
        return self.hashserv_state_key

    @property
    def use_shared_cache(self) -> bool:
        """True when an sstate mirror URL is configured."""
        return bool(self.sstate_mirror_url)

    @property
    def use_hub_mirror(self) -> bool:
        """True when a hub download-mirror URL is configured."""
        return bool(self.dl_mirror_url)

    @property
    def use_hub_mount(self) -> bool:
        """True when hub mirror directories are configured."""
        return bool(self.dl_mirror_paths)

    @property
    def use_sccache_dist(self) -> bool:
        """True when distributed-compile via sccache-dist is enabled."""
        return bool(self.sccache_dist)

    @property
    def use_ccache(self) -> bool:
        """True when ccache is the dominant compile launcher for parallelism sizing.

        ccache and sccache both drive OE's CCACHE slot, but under the hybrid they
        co-exist (sccache for the allowlisted heavy recipes, ccache for the rest).
        This marks whether ccache is the *sole/dominant* launcher, so it stays
        False under sccache-dist - the launcher label feeds PARALLEL_MAKE sizing,
        which sccache-dist governs. Overlay selection uses the raw ``ccache``
        toggle instead (see ``_ccache_extra_overlays``), so the ccache overlay is
        still co-selected under sccache-dist.
        """
        return bool(self.ccache and not self.use_sccache_dist)

    @property
    def workspace_subdir(self) -> str:
        """``"nxp"`` or ``"ti"`` - the BSP namespace under workspace root."""
        return self.bsp_family

    @property
    def is_meta_avocado(self) -> bool:
        """True when the kas YAML lives inside a meta-avocado repository.

        Drives the ``init-build``-style build-directory setup in
        :mod:`bakar.steps.kas_build`: a build dir is created next to
        the ``meta-avocado/`` repo with a symlink back to it so kas can
        resolve all layer paths without cloning meta-avocado again.
        """
        if self.bsp_family != "generic" or self.kas_yaml_override is None:
            return False
        try:
            if "meta-avocado" in self.kas_yaml_override.resolve().parts:
                return True
            # A generated build YAML (e.g. build-<machine>/avocado-bakar.yml)
            # lives outside the meta-avocado tree, so the path-component check
            # misses it. Fall back to the workspace carrying a meta-avocado
            # layer dir, which identifies a meta-avocado build all the same.
            return (self.workspace / "meta-avocado").is_dir()
        except OSError:
            return False

    @property
    def kas_work_dir(self) -> Path:
        """Host directory kas uses as its work directory.

        ``KAS_WORK_DIR`` is set from this. meta-avocado binds the workspace
        (its ``bsp_root`` is a ``build-<stem>`` sibling inside it); every other
        family binds ``bsp_root``.
        """
        if self.is_meta_avocado:
            return self.workspace
        return self.bsp_root

    @property
    def bsp_root(self) -> Path:
        """Effective BSP root directory.

        For NXP and TI this is ``workspace/<bsp_family>/`` - the
        per-BSP namespace bakar manages. Generic mode (BYO with no
        NXP/TI markers) does not own a workspace subdirectory; the
        user's YAML lives wherever they put it, so ``bsp_root`` falls
        back to the YAML's parent directory. That's where the overlay
        symlink and per-run state land for a generic build.

        meta-avocado is the exception: its kas YAMLs live deep inside the
        ``meta-avocado/`` source tree, but kas must run from a dedicated
        build directory that is a sibling of that tree. For those builds
        ``bsp_root`` is ``workspace/build-<yaml-stem>``
        (e.g. ``sources/build-qemux86-64``), mirroring what the
        ``meta-avocado/scripts/init-build`` script produces.
        """
        if self.bsp_family == "generic" and self.kas_yaml_override is not None:
            if self.is_meta_avocado:
                # The generated build YAML is the one file that already sits in
                # the directory kas should run from, so it keeps its own parent.
                # Every other YAML is a source file and gets a sibling build dir
                # - keyed on the generated name rather than on the path holding
                # a "meta-avocado" component, because an entry YAML can live in
                # a repo beside meta-avocado and must not turn that checkout
                # into a build tree.
                if self.kas_yaml_override.name == build_layout.GENERATED_BUILD_YAML:
                    return self.kas_yaml_override.resolve().parent
                # Each linked worktree gets its own build dir so two branches
                # of meta-avocado never share TOPDIR.
                return self.workspace / build_layout.meta_avocado_build_dir_name(
                    self.kas_yaml_override, self.worktree_build_dir_template
                )
            # Non-strict: a property read by read-only commands must not raise on
            # a file that is mid-edit; the build path refuses it where it routes.
            if (
                build_layout.layer_reuse_applies(self.kas_yaml_override)
                and bsp_detect.layer_repo_of(self.kas_yaml_override, strict=False) is not None
            ):
                return self.workspace / build_layout.meta_avocado_build_dir_name(
                    self.kas_yaml_override, self.worktree_build_dir_template, strict=False
                )
            return self.kas_yaml_override.parent
        if self.bsp_family == "bbsetup":
            return self.workspace
        return self.workspace / self.bsp_family

    @property
    def bsp_bitbake_path(self) -> Path:
        """BSP-bundled bitbake directory swapped by the override step.

        NXP ships bitbake under the poky umbrella at
        ``nxp/sources/poky/bitbake/``. TI consumes oe-core directly and
        ships bitbake at the top of ``sources/`` as
        ``ti/sources/bitbake/``.
        """
        if self.bsp_family == "ti":
            return self.bsp_root / "sources" / "bitbake"
        return self.bsp_root / "sources" / "poky" / "bitbake"

    @property
    def bitbake_bin_path(self) -> Path:
        """Bundled bitbake ``bin`` directory for the host-mode launch PATH.

        Host builds launch bitbake via kas's
        ``find_program(ctx.environ['PATH'], 'bitbake')``, so this dir must be
        on the launch PATH or the launch fails. NXP/TI bundle bitbake under
        :attr:`bsp_bitbake_path` (``.../bitbake/bin``); the generic and bbsetup
        flows (including meta-avocado, whose YAML lives deep in the source tree
        but whose bitbake sits at the workspace top) take ``<workspace>/bitbake/bin``.
        """
        if self.bsp_family in ("ti", "nxp"):
            return self.bsp_bitbake_path / "bin"
        return self.workspace / "bitbake" / "bin"

    @property
    def bsp_bitbake_conf(self) -> Path:
        """BSP-bundled ``bitbake.conf`` consumed by the parser-compat check.

        NXP reads it from poky's meta layer; TI reads it from oe-core
        directly (no poky umbrella).
        """
        if self.bsp_family == "ti":
            return self.bsp_root / "sources" / "oe-core" / "meta" / "conf" / "bitbake.conf"
        return self.bsp_root / "sources" / "poky" / "meta" / "conf" / "bitbake.conf"

    @property
    def manifest_path(self) -> Path:
        """Absolute path to the manifest the dispatched step will consume.

        For NXP this is ``nxp/.repo/manifests/<m>.xml`` (managed by
        reading from there keeps bakar aligned with
        what ``repo sync`` last produced.

        For TI this is ``ti/oe-layertool/configs/variscite/<m>.txt`` -
        the config file lives inside the cloned ``varigit/oe-layersetup``
        tree, not in a managed manifests dir.
        """
        if self.bsp_family == "ti":
            return self.bsp_root / "oe-layertool" / "configs" / "variscite" / self.manifest
        return self.bsp_root / ".repo" / "manifests" / self.manifest

    @property
    def build_dir_name(self) -> str:
        """Name of the BUILDDIR under :attr:`bsp_root`.

        QLI's ``setup-environment`` derives BUILDDIR from the distro
        (``build-<DISTRO>``, e.g. ``build-qcom-wayland``); every other family
        uses the plain ``build`` directory kas/init-build produce.
        """
        if self.bsp_family == "qcom":
            return f"build-{self.distro}"
        return "build"

    @property
    def bblayers_conf(self) -> Path:
        return self.bsp_root / self.build_dir_name / "conf" / "bblayers.conf"

    @property
    def default_kas_yaml(self) -> Path:
        """Path the manifest-flow generator writes its output to.

        Lives under ``<bsp_root>/`` so it sits inside the kas work
        directory (``KAS_WORK_DIR`` = ``bsp_root``) and kas can read it
        without an extra bind mount.
        """
        return self.bsp_root / f"kas-{self.bsp_family}.yml"

    @property
    def kas_yaml(self) -> Path:
        """Effective kas YAML for this run.

        Returns ``kas_yaml_override`` when the user supplied one (BYO
        ``bakar build my.yml``); otherwise the manifest-flow default.
        """
        return self.kas_yaml_override if self.kas_yaml_override is not None else self.default_kas_yaml

    @property
    def measurements_dir(self) -> Path:
        return self.bsp_root / self.build_dir_name / "measurements"

    @property
    def runs_dir(self) -> Path:
        """Per-invocation run state (structured log, env snapshot, diagnostics)."""
        return self.bsp_root / self.build_dir_name / "runs"


@dataclass(slots=True, kw_only=True)
class BSPSpec:
    """BSP target fields passed to :func:`resolve`."""

    machine: str | None = None
    distro: str | None = None
    image: str | None = None
    manifest: str | None = None
    repo_branch: str | None = None


@dataclass(frozen=True, kw_only=True)
class ResolveRequest:
    """The ten :func:`resolve` inputs, packed into one argument.

    ``kw_only=True`` keeps the guard the old ``def resolve(*, ...)`` signature
    carried: ten fields, seven of them defaulting to ``None``, are exactly the
    shape where a positional transposition is silent. Matches
    :class:`BSPSpec`, which is kw-only for the same reason.

    Field names match the former keyword-only parameter names one-for-one, so
    a call site reads the same after the repack - only the wrapper is new.
    The dataclass is public because every one of ``resolve``'s callers lives
    in another module and has to name the type, matching
    :class:`bakar.steps.kas_build.KasBuildContext` and
    :class:`bakar.steps.stress_parse.StressParseContext`.

    A dropped or renamed field is caught by
    ``test_resolve_request_carries_the_ten_parameters``; a transposed
    one by ``test_resolve_reads_every_request_field``, which gives each field a
    distinct value. No two fields share a ``(type, default)`` pair - a swap
    between such a pair would be invisible to that test - and
    ``test_resolve_request_has_no_type_default_collision`` fails if a later
    edit introduces one. All three live in ``tests/test_resolve_request.py``.
    """

    workspace: Path
    bsp_family: Literal["nxp", "ti", "generic", "bbsetup", "qcom"] | None = None
    spec: BSPSpec | None = None
    kas_yaml: Path | None = None
    # The files after ``kas_yaml`` in an ``a.yml:b.yml`` stack, in kas order.
    kas_extras: tuple[Path, ...] = ()
    user_config: UserConfig | None = None
    workspace_config: WorkspaceConfig | None = None
    preset: PresetEntry | None = None
    family_is_explicit: bool = True
    sccache_dist_override: bool | None = None
