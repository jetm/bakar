"""Assemble the environment a kas build runs with.

Split out of :mod:`bakar.steps.kas_build`, which imports this module, so nothing
here may import ``kas_build``. ``kas_build`` and ``kas_pty`` read these names
through the module object (``kas_env._build_env``), so a test patches them here.
"""

from __future__ import annotations

import errno
import os
import shlex
import subprocess
import sys
import sysconfig
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from bakar import hashserv, prserv, sccache_server
from bakar.buildtools import BUILDTOOLS_DIR_ENV, detect_buildtools, resolve_oe_core_release_key
from bakar.detach_records import BUILD_ENV_PREFIXES
from bakar.fmt import neutralize
from bakar.log_text import join_bounded, one_line
from bakar.steps import hub_mount
from bakar.steps.kas_overlay import _derive_parallelism_plan

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from bakar.config import BuildConfig


class BuildtoolsMissingError(RuntimeError):
    """A host build was requested but the pinned buildtools-extended toolchain is unusable.

    Raised before bitbake is invoked so the build fails loudly instead of
    silently falling back to the system ``/usr/bin/gcc``. Either the toolchain
    is not present, and the message names it and how to point bakar at it, or
    its ``environment-setup-*`` script failed, and the message gives the
    script, its exit status and what it wrote on standard error.
    """


class BitbakeBinMissingError(RuntimeError):
    """A host build's derived bitbake ``bin`` directory does not exist on disk.

    Raised before bitbake is invoked so a wrong :attr:`BuildConfig.bitbake_bin_path`
    derivation fails loudly. Without this dir on the launch PATH, kas's
    ``find_program(ctx.environ['PATH'], 'bitbake')`` cannot locate bitbake and
    the launch fails with a confusing downstream error.
    """


class KasMissingError(FileNotFoundError):
    """The ``kas`` executable is not on the PATH a launch searches.

    A :class:`FileNotFoundError` still, so a caller that handles the failed spawn
    keeps doing so.
    """

    def __init__(self) -> None:
        super().__init__(errno.ENOENT, "No such file or directory", "kas")

    def __str__(self) -> str:
        return "kas not found; install kas and put it on PATH"


@contextmanager
def naming_missing_kas() -> Generator[None]:
    """Raise :class:`KasMissingError` when spawning ``kas`` finds no executable."""
    try:
        yield
    except FileNotFoundError as exc:
        # A missing working directory raises the same type and names the directory.
        if exc.filename != "kas":
            raise
        raise KasMissingError from exc


def _capture_sourced_env(env_script: Path) -> dict[str, str]:
    """Source ``env_script`` in a clean shell and return the resulting environment.

    The buildtools-extended ``environment-setup-*`` script mutates PATH,
    OECORE_NATIVE_SYSROOT, CC/CXX and friends. Sourcing it in a subshell and
    dumping ``env`` is the only faithful way to capture those edits without
    reimplementing the script.
    """
    result = subprocess.run(
        ["bash", "-c", f". {shlex.quote(str(env_script))} && env -0"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        # The script's own explanation is the only thing that says what to fix.
        said = join_bounded([one_line(result.stderr)], limit=1000) or "no error output"
        raise BuildtoolsMissingError(
            f"buildtools environment script {one_line(str(env_script))} failed "
            f"with exit status {result.returncode}: {said}"
        )
    captured: dict[str, str] = {}
    for entry in result.stdout.split("\0"):
        key, sep, value = entry.partition("=")
        if sep:
            captured[key] = value
    return captured


def _provision_buildtools(cfg: BuildConfig, passthrough: dict[str, str]) -> None:
    """Stage the pinned buildtools-extended toolchain into the host build env.

    Host builds must run against the pinned ``buildtools-extended`` gcc, never
    the rolling Arch system gcc. Detect the toolchain via
    :func:`bakar.diagnostics.detect_buildtools`; if it is absent, raise
    :class:`BuildtoolsMissingError` naming it instead of letting bitbake fall
    back to ``/usr/bin/gcc``. When present via the env-script path, source the
    script and merge its PATH/sysroot/compiler exports into ``passthrough``;
    when already sourced, the process env already carries them.
    """
    release_key = resolve_oe_core_release_key(cfg.workspace)
    toolchain = detect_buildtools(release_key=release_key)
    if not toolchain.present:
        raise BuildtoolsMissingError(
            "host build requires the pinned buildtools-extended toolchain, but it "
            f"was not found: {toolchain.detail}. Install Yocto's "
            "buildtools-extended-tarball and either source its environment-setup "
            f"script or set {BUILDTOOLS_DIR_ENV} to its install directory. Refusing "
            "to fall back to the system /usr/bin/gcc."
        )
    if toolchain.env_script is not None:
        sourced = _capture_sourced_env(toolchain.env_script)
        # Carry the toolchain's PATH (pinned gcc first) and every OE/SDK var the
        # script exports so the host bitbake sees the pinned compiler.
        if "PATH" in sourced:
            passthrough["PATH"] = sourced["PATH"]
        passthrough.update(
            {
                key: value
                for key, value in sourced.items()
                if key.startswith(("OECORE_", "SDKTARGETSYSROOT")) or key in {"CC", "CXX", "CPP", "AR", "LD", "CFLAGS"}
            }
        )
        # The env-setup script prepends the SDK bin dir (<sysroot>/usr/bin, where
        # python3 and gcc live) as the first PATH entry. OECORE_NATIVE_SYSROOT is
        # NOT reliably exported by the buildtools-extended script, so take the bin
        # dir from PATH directly rather than from that var.
        sdk_bin = sourced["PATH"].split(os.pathsep)[0] if sourced.get("PATH") else None
    else:
        sdk_bin = str(toolchain.sysroot / "usr" / "bin") if toolchain.sysroot is not None else None
    # Host bitbake must run under the SDK's own python, which ships bitbake's
    # runtime deps (e.g. websockets for the hashserv ws client) and matches the
    # release the metadata targets. Its bin is already first on PATH via the
    # sourced toolchain PATH above, so the bitbake shebang resolves to it; record
    # BB_PYTHON3 too for any sub-invocation that honors it.
    if sdk_bin:
        passthrough["BB_PYTHON3"] = str(Path(sdk_bin) / "python3")
        # That python has its cert path baked in as the SDK's own build path
        # (/usr/local/oe-sdk-hardcoded-buildpath/...), which does not survive
        # relocation, so ssl.get_default_verify_paths() reports cafile=None and
        # every HTTPS verify under it fails. The tarball ships a usable bundle
        # and nothing points at it: cve-update-nvd2-native's do_fetch burns its
        # five retries on CERTIFICATE_VERIFY_FAILED and leaves whatever CVE
        # database it already had, which reads as a fresh scan against months-old
        # advisories. An explicit value wins - a corporate trust store is not in
        # the SDK's bundle, and overriding it would break the fetch it fixes.
        if "SSL_CERT_FILE" not in passthrough:
            ca_bundle = Path(sdk_bin).parent.parent / "etc" / "ssl" / "certs" / "ca-certificates.crt"
            # Only when it is really there: openssl treats an unreadable
            # SSL_CERT_FILE as an empty trust store, so a wrong path is worse
            # than none.
            if ca_bundle.is_file():
                passthrough["SSL_CERT_FILE"] = str(ca_bundle)


def _apply_host_env(
    cfg: BuildConfig,
    python_executable: Path | None,
    passthrough: dict[str, str],
    *,
    provision_buildtools: bool = True,
) -> None:
    """Inject host Python interpreter settings into the env dict (mutates in place).

    ``provision_buildtools`` gates the buildtools-extended staging side effect
    (and its loud failure when absent) so dry-run/script-gen env rendering never
    sources the toolchain or aborts on a missing one - it mirrors the
    ``ensure_hashserv`` guard the hashserv/sccache side effects use.
    """
    # Stage the pinned buildtools-extended toolchain first (raises loudly
    # when absent). _provision_buildtools sets BB_PYTHON3 to the SDK python,
    # which ships bitbake's runtime deps; do not shadow it with bakar's venv.
    if provision_buildtools:
        _provision_buildtools(cfg, passthrough)
        # OE's HOSTTOOLS resolves each tool against BB_ORIGENV's PATH, and kas
        # launches bitbake via find_program(ctx.environ['PATH'], 'bitbake'), so
        # the bundled bitbake bin must be on the launch PATH. Fail loud on a
        # wrong derivation instead of producing a broken launch. Gated on
        # provision_buildtools so dry-run/script-gen rendering never aborts.
        if not cfg.bitbake_bin_path.is_dir():
            raise BitbakeBinMissingError(
                "host build requires the bundled bitbake bin directory on the "
                f"launch PATH, but it does not exist: {cfg.bitbake_bin_path}. "
                "Check the workspace layout (bitbake must be provisioned before "
                "the build)."
            )
    # Prepend the bitbake bin after the buildtools toolbin so kas's launch
    # can find bitbake; the SDK python (set by _provision_buildtools, its bin
    # already first on PATH) stays the host interpreter by default.
    passthrough["PATH"] = str(cfg.bitbake_bin_path) + os.pathsep + passthrough.get("PATH", "")
    if python_executable is not None:
        # Explicit interpreter override (e.g. stress-parse's obmalloc-patched
        # CPython) wins over the SDK python and goes first on PATH.
        py_path = python_executable.resolve()
        passthrough["BB_PYTHON3"] = str(py_path)
        passthrough["PATH"] = str(py_path.parent) + os.pathsep + passthrough.get("PATH", "")
    elif not provision_buildtools:
        # Dry-run/script-gen skipped provisioning, so no SDK is on PATH; fall
        # back to bakar's interpreter for env rendering only. Real builds skip
        # this branch and keep the SDK python first on PATH.
        passthrough["BB_PYTHON3"] = sys.executable
        passthrough["PATH"] = sysconfig.get_path("scripts") + os.pathsep + passthrough.get("PATH", "")


def _shell_env(cfg: BuildConfig) -> dict[str, str]:
    """Return the variables kept from the caller's shell, with PATH, HOME and NPROC filled in."""
    # SSL_CERT_FILE so an operator who names a trust store keeps it: the
    # buildtools default below is a fallback for the relocated SDK's missing
    # one, not a policy about which CAs to trust. BAKAR_DL_MIRROR_URL so the hub
    # download mirror a caller exports survives into the build; nothing else
    # under BAKAR_ should. These match whole names: a prefix match would also
    # carry USER_TOKEN or HOMEBREW_GITHUB_API_TOKEN into the build and the
    # generated script.
    exact = {"PATH", "HOME", "USER", "SSL_CERT_FILE", "BAKAR_DL_MIRROR_URL"}
    passthrough = {k: v for k, v in os.environ.items() if k in exact or k.startswith(BUILD_ENV_PREFIXES)}
    # A caller's shell may not export PATH at all; kas needs one.
    passthrough.setdefault("PATH", os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"))
    passthrough.setdefault("HOME", os.environ.get("HOME", "/tmp"))
    # NPROC precedence: a non-empty live env var wins, then cfg.nproc, then the
    # cpu_count auto-detect. An exported-but-empty NPROC ("") is treated as unset
    # so the overlays never expand BB_NUMBER_THREADS to "" or PARALLEL_MAKE to
    # "-j ". This truthiness check matches check_nproc, so the doctor and the
    # build agree on the empty case.
    if not passthrough.get("NPROC"):
        passthrough["NPROC"] = str(cfg.nproc if cfg.nproc is not None else (os.cpu_count() or 16))
    return passthrough


def _apply_cache_env(cfg: BuildConfig, passthrough: dict[str, str]) -> None:
    """Set the cache directory and mirror variables (mutates in place)."""
    # Cache dirs: config value is a fallback; a live env var wins. An empty value
    # counts as unset, as in clean-cache and the doctor, so the build never gets an
    # empty directory. SSTATE_MIRRORS is no directory: an empty export still wins.
    for name, configured in (("DL_DIR", cfg.dl_dir), ("SSTATE_DIR", cfg.sstate_dir)):
        if not passthrough.get(name):
            passthrough.pop(name, None)
            if configured:
                passthrough[name] = configured
    if cfg.sstate_mirrors is not None:
        passthrough.setdefault("SSTATE_MIRRORS", cfg.sstate_mirrors)
    if cfg.sstate_mirror_url is not None:
        passthrough.setdefault("BAKAR_SSTATE_MIRROR_URL", cfg.sstate_mirror_url)
    # An exported-but-empty value is treated as unset, so the configured URL wins
    # and the hub overlay never renders an empty mirror.
    if not passthrough.get("BAKAR_DL_MIRROR_URL"):
        passthrough.pop("BAKAR_DL_MIRROR_URL", None)
        if cfg.dl_mirror_url:
            passthrough["BAKAR_DL_MIRROR_URL"] = cfg.dl_mirror_url
    # Ready downloads directories read in place. The name is not in the prefix
    # tuple above, so a caller's value never survives.
    ready = hub_mount.ready_dirs(cfg.dl_mirror_paths)
    if ready:
        passthrough["BAKAR_DL_MIRROR_PATHS"] = " ".join(str(p) for p in ready)


def _apply_tuning_env(cfg: BuildConfig, passthrough: dict[str, str]) -> None:
    """Set the sccache scheduler, BB_SCHEDULER and pressure variables (mutates in place)."""
    # sccache-dist scheduler: exported only when distributed-compile is enabled,
    # so a disabled build is byte-for-byte unchanged. The sccache overlay reads
    # this var (like BAKAR_SSTATE_MIRROR_URL above).
    if cfg.use_sccache_dist and cfg.sccache_scheduler_url is not None:
        passthrough.setdefault("BAKAR_SCCACHE_SCHEDULER_URL", cfg.sccache_scheduler_url)
    # Scheduler and PSI thresholds:
    # only emit when set (empty dimension is disabled in the overlay via the
    # os.environ.get(..., '') expression, so omitting the key is equivalent).
    # Config stores avg10 percent (0-100, the unit psi.py calibrates from);
    # bitbake's exceeds_max_pressure() compares against the delta of the
    # total= stall counter in microseconds per second (0-1,000,000), so
    # convert percent -> us/s here at the boundary. Without the conversion
    # a 20% threshold lands as 20 us/s (0.002% stall) and throttles task
    # launch for nearly the whole build.
    if cfg.scheduler is not None:
        passthrough["BB_SCHEDULER"] = cfg.scheduler
    if cfg.pressure_max_cpu is not None:
        passthrough["BB_PRESSURE_MAX_CPU"] = str(int(cfg.pressure_max_cpu * 10_000))
    if cfg.pressure_max_io is not None:
        passthrough["BB_PRESSURE_MAX_IO"] = str(int(cfg.pressure_max_io * 10_000))
    if cfg.pressure_max_memory is not None:
        passthrough["BB_PRESSURE_MAX_MEMORY"] = str(int(cfg.pressure_max_memory * 10_000))


def _apply_parallelism_env(cfg: BuildConfig, passthrough: dict[str, str], *, ensure_hashserv: bool) -> None:
    """Set BAKAR_PARALLEL_MAKE and BAKAR_BB_NUMBER_THREADS (mutates in place)."""
    # Decoupled parallelism: an explicit cfg override always wins. When a field
    # is None, derive it from every perf input bakar can observe (local cpus,
    # host RAM, the active launcher, and the live cluster cpu count under
    # sccache-dist) via the shared _derive_parallelism_plan helper - the same
    # path materialize_overlay uses for its literal, so both
    # derive identically. ``ensure_hashserv`` doubles as the
    # cluster-probe side-effect guard so dry-run/script-gen never reach the
    # network. parallel_make sizes compile -j to the cluster; bb_number_threads
    # sizes recipe concurrency to local RAM.
    if cfg.parallel_make is None or cfg.bb_number_threads is None:
        plan = _derive_parallelism_plan(cfg, probe_cluster_ok=ensure_hashserv)
    if cfg.parallel_make is not None:
        passthrough["BAKAR_PARALLEL_MAKE"] = str(cfg.parallel_make)
    else:
        passthrough["BAKAR_PARALLEL_MAKE"] = str(plan.parallel_make)
    if cfg.bb_number_threads is not None:
        passthrough["BAKAR_BB_NUMBER_THREADS"] = str(cfg.bb_number_threads)
    else:
        passthrough["BAKAR_BB_NUMBER_THREADS"] = str(plan.bb_number_threads)


def _apply_hashserv_env(
    cfg: BuildConfig,
    passthrough: dict[str, str],
    *,
    ensure_hashserv: bool,
    warn: Callable[[str], object] | None,
) -> None:
    """Point BB_HASHSERVE at the central or persistent hashserv (mutates in place)."""
    # Persistent hashserv: when enabled, ensure the workspace-scoped
    # daemon is running.
    # The overlay's BB_HASHSERVE = ${@os.environ.get('BB_HASHSERVE', 'auto')}
    # falls through to "auto" when this block omits the key.
    if cfg.bb_hashserve is not None:
        # Central cross-node tier: point at the shared Rust/PostgreSQL hashserv
        # (the host:port endpoint comes from user configuration; the setup
        # action that would persist it is not wired) instead of the
        # per-workspace bitbake daemon.
        # ``is not None`` (not truthiness) matches hashserv.daemon_state_refusal's
        # own gate, so an empty-but-configured endpoint is never mistaken for
        # "unconfigured" and routed into starting a redundant local daemon.
        passthrough["BB_HASHSERVE"] = cfg.bb_hashserve
    elif cfg.use_hashequiv and ensure_hashserv:
        url = hashserv.ensure_running(
            cfg.hashserv_state_key,
            binary_root=cfg.bsp_root,
            bind_host=cfg.cluster_bind_host or "localhost",
        )
        if url is not None:
            passthrough["BB_HASHSERVE"] = url
        # A caller's exported BB_HASHSERVE reaches BitBake, so no per-build server then.
        elif warn is not None and not passthrough.get("BB_HASHSERVE") and hashserv.binary_available(cfg.bsp_root):
            log_path = neutralize(cfg.hashserv_state_key / ".bakar" / "hashserv.stderr")
            warn(
                "persistent hashserv is not serving this build, which uses BitBake's own per-build server; "
                f"see {log_path}"
            )


def _apply_prserv_env(
    cfg: BuildConfig,
    passthrough: dict[str, str],
    *,
    ensure_hashserv: bool,
    warn: Callable[[str], object] | None,
) -> None:
    """Point PRSERV_HOST at the central or persistent prserv (mutates in place)."""
    # Persistent, cluster-reachable PR service.
    # sets PRSERV_HOST=localhost:0, a per-build autostart whose DB sits under the
    # volatile PERSISTENT_DIR (TMPDIR/cache); a wiped build tree then resets PRs
    # to r0 while TOPDIR buildhistory keeps r0.N, failing the
    # version-going-backwards QA on do_packagedata_setscene. Start one managed
    # prserv keyed to the shared sstate and override PRSERV_HOST so PRs stay
    # monotonic across builds/TMPDIR-wipes and reach other cluster nodes via
    # cluster_bind_host. ``ensure_hashserv`` is the dry-run/script-gen guard.
    if cfg.prserv_host is not None:
        # Central cross-node tier: the shared Rust/PostgreSQL prserv
        # (the endpoint comes from user configuration; the setup action that
        # would persist it is not wired). One monotonic PR DB for the
        # whole cluster, surviving TMPDIR wipes, instead of the per-workspace
        # bitbake daemon - so PRs never go backwards regardless of build tree.
        # ``is not None`` matches hashserv.daemon_state_refusal's own gate - see
        # the BB_HASHSERVE branch above.
        passthrough["PRSERV_HOST"] = cfg.prserv_host
    elif ensure_hashserv:
        prserv_addr = prserv.ensure_running(
            cfg.prserv_state_key,
            binary_root=cfg.bsp_root,
            bind_host=cfg.cluster_bind_host or "localhost",
        )
        if prserv_addr is not None:
            passthrough["PRSERV_HOST"] = prserv_addr
        elif warn is not None and hashserv.binary_available(cfg.bsp_root):
            log_path = neutralize(cfg.prserv_state_key / ".bakar" / "prserv.stderr")
            warn(
                "persistent prserv is not serving this build, which uses BitBake's own per-build server, "
                "so package revisions can go backwards after the build directory is wiped; "
                f"see {log_path}"
            )


def _build_env(
    cfg: BuildConfig,
    python_executable: Path | None = None,
    *,
    ensure_hashserv: bool = True,
    eventlog_path: str | None = None,
    warn: Callable[[str], object] | None = None,
) -> dict[str, str]:
    """Return the environment to hand to kas.

    Keeps the variables named by ``BUILD_ENV_PREFIXES`` (shared with the
    detached launch) from the caller's shell, plus PATH, HOME, USER,
    SSL_CERT_FILE and BAKAR_DL_MIRROR_URL, so the subprocess behaves the
    same as an interactive shell run. NPROC defaults to cfg.nproc, then
    os.cpu_count(), when not set by the caller, so BB_NUMBER_THREADS and
    PARALLEL_MAKE in the overlay pick up the actual machine core count
    instead of the hardcoded fallback.

    KAS_WORK_DIR is forced to ``cfg.kas_work_dir``.

    ``python_executable`` overrides the BB_PYTHON3 and PATH interpreter.
    Lets stress-parse point bitbake at a locally-built CPython (e.g. one
    with the obmalloc atfork patch) without reinstalling bakar under it.
    When None, the buildtools SDK python is used, or ``sys.executable``
    when ``ensure_hashserv`` is False and no SDK is provisioned.

    ``warn`` is called once for each persistent service (hashserv, prserv) that
    should serve this build and does not, provided the workspace's BitBake is
    synced. Only callers that start a live build pass it.
    """
    passthrough = _shell_env(cfg)
    _apply_cache_env(cfg, passthrough)
    _apply_tuning_env(cfg, passthrough)
    _apply_parallelism_env(cfg, passthrough, ensure_hashserv=ensure_hashserv)
    _apply_hashserv_env(cfg, passthrough, ensure_hashserv=ensure_hashserv, warn=warn)
    _apply_prserv_env(cfg, passthrough, ensure_hashserv=ensure_hashserv, warn=warn)
    # Persistent sccache server: pre-start one detached server so
    # it survives bitbake's per-task process-group teardown. Without it the
    # first task's auto-started server dies with that task, churning fallbacks
    # and poisoning the cache with truncated objects. ``ensure_hashserv``
    # doubles as the side-effect guard, so dry-run/script-gen never spawn it.
    if cfg.use_sccache_dist and ensure_hashserv:
        sccache_server.ensure_running(cfg.sccache_scheduler_url, uds_path=str(sccache_server.default_uds_path()))
    passthrough["KAS_WORK_DIR"] = str(cfg.kas_work_dir)
    if cfg.is_meta_avocado:
        passthrough["KAS_BUILD_DIR"] = str(cfg.bsp_root / "build")

    _apply_host_env(cfg, python_executable, passthrough, provision_buildtools=ensure_hashserv)
    # When the caller supplies an event-log path, point
    # bitbake at it via BB_DEFAULT_EVENTLOG (cooker.py honors this var literally
    # via setupEventLog, no datetime substitution). Omit the key when None so
    # the env-rendering-only sites and the existing _build_env test calls keep
    # producing the pre-change env.
    if eventlog_path is not None:
        passthrough["BB_DEFAULT_EVENTLOG"] = eventlog_path
    return passthrough
