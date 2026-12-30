"""Overlay and local.conf materialization for the kas build step.

Split out of :mod:`bakar.steps.kas_build`. Callers import these
names from this module directly; patch a name in the module that looks it up.

``_derive_parallelism_plan`` calls the module-level ``probe_cluster`` imported
from :mod:`bakar.probes`; tests patch ``bakar.steps.kas_overlay.probe_cluster``.
"""

from __future__ import annotations

import contextlib
import filecmp
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from bakar import build_layout, sccache_server, tuning
from bakar.fmt import neutralize
from bakar.probes import probe_cluster

if TYPE_CHECKING:
    from collections.abc import Callable

    from bakar.config import BuildConfig


# Overlay materialization: copying the overlay under
# ``<bsp_root>/.bakar/overlays/`` puts it inside ``KAS_WORK_DIR`` so
# the ``<user-yml>:<overlay>`` colon-joined arg resolves cleanly.
_OVERLAY_DIR_RELPATH = Path(".bakar") / "overlays"

# The bakar tuning overlays size build parallelism through a bitbake expression
# `${@os.environ.get('BAKAR_PARALLEL_MAKE') or os.environ.get('NPROC', '16')}`.
# bitbake only honors that env lookup when the var survives clean_environment
# (i.e. is in BB_ENV_PASSTHROUGH_ADDITIONS), which is unreliable across kas
# subcommands - kas build silently dropped it, so every build ran the `16`
# default regardless of config. Resolving the value here and writing a literal
# `-j N` into the materialized overlay makes the figure immune to env scrubbing.
_PARALLELISM_LINE_RE = re.compile(
    r"^(?P<indent>[ \t]*)"
    r"(?P<key>BB_NUMBER_PARSE_THREADS|BB_NUMBER_THREADS|PARALLEL_MAKE)"
    r'\s*=\s*"[^"]*os\.environ\.get[^"]*"',
    re.MULTILINE,
)


def _resolve_nproc_base(cfg: BuildConfig) -> int:
    """Concrete NPROC base, mirroring :func:`_build_env`'s precedence: a
    non-empty live ``NPROC`` env var wins, then ``cfg.nproc``, then
    ``os.cpu_count()``."""
    live = os.environ.get("NPROC")
    if live and live.strip().isdigit():
        return int(live)
    if cfg.nproc is not None:
        return cfg.nproc
    return os.cpu_count() or 16


def _derive_parallelism_plan(
    cfg: BuildConfig, *, probe_cluster_ok: bool, warn: Callable[[str], object] | None = None
) -> tuning.ParallelismPlan:
    """Derive a :class:`tuning.ParallelismPlan` from every perf input bakar can see.

    Computes the NPROC base (:func:`_resolve_nproc_base`), the active launcher,
    host RAM (:func:`tuning.host_ram_gb`), and - only under sccache-dist when
    ``probe_cluster_ok`` - the live cluster cpu count. The cluster probe shells
    out to the scheduler (network), so callers pass ``probe_cluster_ok=False`` on
    side-effect-free paths (dry-run/script-gen). Any probe failure falls back to
    a None cluster cpu count, which sizes PARALLEL_MAKE to the local cpu count,
    and is reported once through ``warn`` when the caller passes one.
    """
    nproc_local = _resolve_nproc_base(cfg)
    launcher = "sccache-dist" if cfg.use_sccache_dist else "ccache" if cfg.use_ccache else "none"
    cluster_cpus: int | None = None
    if cfg.use_sccache_dist and probe_cluster_ok:
        error: object = None
        try:
            report = probe_cluster(cfg.sccache_scheduler_url)
            if report.reachable and report.capacity is not None:
                cluster_cpus = report.capacity.num_cpus
            else:
                error = report.error or "no capacity reported"
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            error = exc
        if error is not None and warn is not None:
            # Deferred: cache_render loads rich, which only a printed warning needs.
            from bakar.cache_render import mask_cluster_error

            # Masked first: the length bound in neutralize can cut the ``@`` off a credential.
            shown = neutralize(mask_cluster_error(error, cfg.sccache_scheduler_url))
            warn(f"compiler cluster not reachable ({shown}); this build uses local parallelism")
    return tuning.derive_parallelism(
        nproc_local=nproc_local,
        ram_gb=tuning.host_ram_gb(),
        launcher=launcher,
        cluster_cpus=cluster_cpus,
    )


def _resolve_parallelism(cfg: BuildConfig, *, warn: Callable[[str], object] | None = None) -> tuple[int, int]:
    """Resolve ``(PARALLEL_MAKE -j, BB_NUMBER_THREADS)`` to concrete ints.

    An explicit cfg override always wins; an unset field is derived from the
    topology- and RAM-aware plan (:func:`_derive_parallelism_plan`). Cluster
    probing is enabled here because the only caller, :func:`materialize_overlay`
    via :func:`_inject_literal_parallelism`, runs solely on the real-build path -
    the dry-run/script-gen paths return before the overlay materialize calls and
    never reach this code.
    """
    if cfg.parallel_make is not None and cfg.bb_number_threads is not None:
        return cfg.parallel_make, cfg.bb_number_threads
    plan = _derive_parallelism_plan(cfg, probe_cluster_ok=True, warn=warn)
    parallel_make = cfg.parallel_make if cfg.parallel_make is not None else plan.parallel_make
    bb_number_threads = cfg.bb_number_threads if cfg.bb_number_threads is not None else plan.bb_number_threads
    return parallel_make, bb_number_threads


def _inject_literal_parallelism(cfg: BuildConfig, text: str, *, warn: Callable[[str], object] | None = None) -> str:
    """Replace the overlay's ``os.environ``-based PARALLEL_MAKE/BB_NUMBER_THREADS
    expressions with the resolved literal values. Lines without the env lookup
    (and overlays without these keys) are returned unchanged, and an overlay
    with no such line derives nothing, so the cluster is not probed for it."""
    if not _PARALLELISM_LINE_RE.search(text):
        return text
    parallel_make, bb_number_threads = _resolve_parallelism(cfg, warn=warn)
    values = {
        "BB_NUMBER_THREADS": str(bb_number_threads),
        "BB_NUMBER_PARSE_THREADS": str(bb_number_threads),
        "PARALLEL_MAKE": f"-j {parallel_make}",
    }

    def _sub(match: re.Match[str]) -> str:
        key = match.group("key")
        return f'{match.group("indent")}{key} = "{values[key]}"'

    return _PARALLELISM_LINE_RE.sub(_sub, text)


def _append_local_conf_lines(text: str, lines: list[str]) -> str:
    """Append ``lines`` to ``text``'s ``local_conf_header`` block, indented to
    match the block's own ``INHERIT`` line (or 4 spaces if none is found).

    Pure (no filesystem side effects). Callers own idempotency - each line
    already present in ``text`` must be filtered out before calling, since this
    always appends whatever it is given. Returns ``text`` unchanged when
    ``lines`` is empty."""
    if not lines:
        return text
    m = re.search(r"^(?P<indent>[ \t]+)INHERIT\b", text, re.MULTILINE)
    indent = m.group("indent") if m else "    "
    addition = "".join(f"{indent}{line}\n" for line in lines)
    return text.rstrip("\n") + "\n" + addition


def _inject_literal_sccache(cfg: BuildConfig, text: str) -> str:
    """Append the literal, exported ``SCCACHE_SERVER_UDS`` assignment to the
    sccache overlay's ``local_conf_header`` (:func:`_inject_host_sccache`): it
    exports the pre-started daemon's unix socket so private-netns do_compile can
    reach it."""
    if not cfg.use_sccache_dist:
        return text
    return _inject_host_sccache(text)


def _inject_host_sccache(text: str) -> str:
    """Bake the pre-started daemon's unix socket into the sccache overlay.

    bitbake runs each task in a private network namespace (loopback down for
    tasks without a [network] grant), so a TCP ``127.0.0.1:4226`` daemon is
    unreachable: the task's ``sccache gcc`` auto-starts its own server, which
    inherits the kas throwaway ``HOME``, finds no ``~/.config/sccache/config``,
    and compiles locally - the whole build runs on one node while the cluster
    sits idle.

    A unix-domain socket is a filesystem path: it is reachable across the network
    namespace boundary AND without loopback, so every task (do_compile with a
    [network] grant and do_configure without one) can connect to the pre-started
    daemon over it. The daemon - started by ``ensure_running`` in the host netns
    with the real config - does the dist dispatch. Bake an exported
    ``SCCACHE_SERVER_UDS`` into ``local.conf`` so it survives kas's
    ``clean_environment`` scrub. The path matches
    :func:`sccache_server.default_uds_path`, which ``ensure_running`` binds.

    A global export routes do_configure's conftests through the daemon too (they
    distribute or fail fast to a local recompile); a task-scoped socket is NOT an
    option, because a configure task stripped of the socket falls back to the TCP
    port and its loopback-down netns then makes sccache fail outright.
    """
    if re.search(r"^\s*export\s+SCCACHE_SERVER_UDS\b", text, re.MULTILINE):
        return text
    uds = sccache_server.default_uds_path()
    return _append_local_conf_lines(text, [f'export SCCACHE_SERVER_UDS = "{uds}"'])


def _inject_literal_ccache(cfg: BuildConfig, text: str) -> str:
    """Set ``CCACHE_DIR`` to the absolute host cache path.

    The overlay carries a neutral, host-canonical default (``${TOPDIR}/ccache``);
    this rewrites it to ``cfg.effective_ccache_dir``.

    Only the ``CCACHE_DIR`` line is touched - ``CCACHE_MAXSIZE``, the
    ``export CCACHE_MAXSIZE``, ``INHERIT += "ccache"``, and the nodejs disable
    are left alone. The original indentation is preserved. Kept pure (no
    filesystem side effects) so dry-run rendering is safe; the host dir is
    created by the caller (``materialize_overlay``)."""
    target = str(cfg.effective_ccache_dir)
    return re.sub(
        r'^(?P<indent>[ \t]*)CCACHE_DIR\s*=\s*"[^"]*"',
        lambda m: f'{m.group("indent")}CCACHE_DIR = "{target}"',
        text,
        count=1,
        flags=re.MULTILINE,
    )


# The per-build link-timing log the mold overlay's wrappers append to. The path
# is delivered as an exported literal baked into the
# overlay - kas scrubs env passthrough, so a BAKAR_MOLD_LINKLOG env var would
# reach the daemon empty (see _inject_literal_sccache for the same problem).
_MOLD_LINKLOG_NAME = "mold-linklog.jsonl"


def _inject_literal_mold(cfg: BuildConfig, text: str) -> str:
    """Bake the mold link-log path, non-default ``MOLD_MODE``, and extra
    exclusions into the overlay.

    Three literals are appended to the mold overlay's ``local_conf_header`` block:

    * ``export BAKAR_MOLD_LINKLOG`` - the per-build link-timing log. The log
      lands under KAS_WORK_DIR (``cfg.workspace`` for meta-avocado, else
      ``cfg.bsp_root``), written as an absolute host path.
    * ``MOLD_MODE`` - emitted only when ``cfg.mold_mode`` is not ``list``. The
      bbclass carries ``MOLD_MODE ??= "list"``, so list is already the default
      and needs no line; ``baseline`` (the symmetric bfd measurement arm) and
      ``global`` are unreachable unless the mode is written into local.conf here.
    * ``MOLD_EXCLUDED_PN:append`` - emitted only when ``cfg.mold_extra_excluded_pn``
      is set. Read only in deny-list scope (``global``/``baseline-global``); a
      harmless no-op in ``list``/``baseline`` scope, where the bbclass never
      consults ``MOLD_EXCLUDED_PN`` at all. Lets a recipe found to break under
      global mold be recorded once in config.toml rather than rediscovered on
      every later global-mold build.

    Each line is guarded so re-running the injector no-ops (idempotent) and it is
    pure (no filesystem side effects), so dry-run rendering is safe."""
    lines = []
    if cfg.mold_mode != "list" and not re.search(r"^\s*MOLD_MODE\b", text, re.MULTILINE):
        lines.append(f'MOLD_MODE = "{cfg.mold_mode}"')
    if cfg.mold_extra_excluded_pn and not re.search(r"^\s*MOLD_EXCLUDED_PN:append\b", text, re.MULTILINE):
        lines.append(f'MOLD_EXCLUDED_PN:append = " {cfg.mold_extra_excluded_pn}"')
    if not re.search(r"^\s*export\s+BAKAR_MOLD_LINKLOG\b", text, re.MULTILINE):
        base = cfg.kas_work_dir
        log_path = str(base / _MOLD_LINKLOG_NAME)
        lines.append(f'export BAKAR_MOLD_LINKLOG = "{log_path}"')
    return _append_local_conf_lines(text, lines)


# The base overlays statically strip rm_work (default off while bakar is in
# use); _inject_rm_work deletes that whole block when [build] rm_work is opted
# back on. The block spans its comment through the USER_CLASSES line, so the
# generated local.conf carries no stale "we disabled rm_work" comment when the
# user kept it on. Only the base overlays carry the block, so this no-ops on the
# opt-in overlays.
_RM_WORK_BLOCK_RE = re.compile(
    r"\n[ \t]*#[^\n]*Disable rm_work while bakar.*?\n[ \t]*USER_CLASSES:remove = \"rm_work\"",
    re.DOTALL,
)


def _inject_rm_work(cfg: BuildConfig, text: str) -> str:
    """Remove the rm_work-removal block when ``cfg.rm_work`` is True.

    Default (rm_work False) keeps the base overlay's ``INHERIT:remove`` /
    ``USER_CLASSES:remove = "rm_work"`` lines so rm_work stays off while bakar is
    in use. When the user opts rm_work back on ([build] rm_work / BAKAR_RM_WORK /
    .bakar.toml), strip the block so the default rm_work stands."""
    if not cfg.rm_work:
        return text
    return _RM_WORK_BLOCK_RE.sub("", text)


def materialize_overlay(cfg: BuildConfig, overlay_source: Path, *, warn: Callable[[str], object] | None = None) -> Path:
    """Copy ``overlay_source`` into ``<bsp_root>/.bakar/overlays/``.

    Returns the path *relative to* ``cfg.bsp_root`` so callers can
    pass it straight into the ``kas build <user>:<overlay>``
    colon-joined argument.

    Always overwrites the destination so the overlay content tracks
    ``overlay_source`` byte-for-byte on every invocation. Earlier
    revisions symlinked, but kas resolves symlinks before running its
    "all configs must share a git repo" check, so a YAML in repo A
    layered with a symlink whose target lives in repo B (the bakar
    install) tripped ``All concatenated config files must belong to
    the same repository or all must be outside of versioning control``.
    Copying drops a real file into the user's tree, putting both
    configs in the same repo (or outside any repo).
    """
    overlay_dir = cfg.bsp_root / _OVERLAY_DIR_RELPATH
    overlay_dir.mkdir(parents=True, exist_ok=True)
    dest = overlay_dir / overlay_source.name
    if dest.is_symlink() or dest.is_file():
        dest.unlink()
    shutil.copy2(overlay_source, dest)
    # Bake the resolved parallelism into the bakar tuning overlays so the figure
    # cannot be lost to bitbake's clean_environment (see _inject_literal_parallelism).
    if overlay_source.name.startswith("bakar-tuning-"):
        original = dest.read_text(encoding="utf-8")
        injected = _inject_literal_parallelism(cfg, original, warn=warn)
        injected = _inject_rm_work(cfg, injected)
        if overlay_source.name == "bakar-tuning-sccache.yml":
            injected = _inject_literal_sccache(cfg, injected)
        if overlay_source.name == "bakar-tuning-ccache.yml":
            injected = _inject_literal_ccache(cfg, injected)
            # Ensure the rewritten host cache dir exists so ccache can write.
            # Real-build-only path - the injector stays pure for dry-run rendering.
            cfg.effective_ccache_dir.mkdir(parents=True, exist_ok=True)
        if overlay_source.name == "bakar-tuning-mold.yml":
            injected = _inject_literal_mold(cfg, injected)
        if injected != original:
            dest.write_text(injected, encoding="utf-8")
    return dest.relative_to(cfg.bsp_root)


# The bakar-provided layers (e.g. classes/sccache.bbclass) are materialized
# next to the overlays under ``.bakar/`` so kas can add them via each tuning
# overlay's ``repos:`` entry. The relative repos path ``.bakar/<name>`` resolves
# against ``KAS_WORK_DIR`` (the build CWD), mirroring :func:`materialize_overlay`.
_SCCACHE_LAYER_NAME = "meta-bakar-sccache"
_HOST_LAYER_NAME = "meta-bakar-host"
_CACHE_CLASSIFY_LAYER_NAME = "meta-bakar-cache-classify"
_MOLD_LAYER_NAME = "meta-bakar-mold"


def _replace_if_changed(source: Path, target: Path, staging: Path) -> None:
    """Swap ``source`` in at ``target`` unless content and mode already match.

    The temp file is made in ``staging``, outside the layer, so a concurrent
    preparation does not prune it as a file gone from the source.
    """
    if (
        target.is_file()
        and not target.is_symlink()
        and target.stat().st_mode == source.stat().st_mode
        and filecmp.cmp(source, target, shallow=False)
    ):
        return
    if target.is_dir() and not target.is_symlink():
        shutil.rmtree(target)
    handle, name = tempfile.mkstemp(dir=staging, prefix=".layer-", suffix=".tmp")
    os.close(handle)
    temp = Path(name)
    try:
        shutil.copy2(source, temp)
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)


def _write_changed(source: Path, dest: Path) -> set[Path]:
    """Bring ``dest`` up to date with ``source``; return the relative paths ``source`` holds."""
    wanted: set[Path] = set()
    dest.mkdir(parents=True, exist_ok=True)
    for root, dirs, files in source.walk(follow_symlinks=True):
        if "__pycache__" in dirs:
            dirs.remove("__pycache__")
        relative = root.relative_to(source)
        for name in dirs:
            target = dest / relative / name
            if target.is_symlink() or target.is_file():
                target.unlink(missing_ok=True)
            target.mkdir(exist_ok=True)
        for name in files:
            _replace_if_changed(root / name, dest / relative / name, dest.parent)
        wanted.update(relative / name for name in (*dirs, *files))
    return wanted


def _prune_gone(dest: Path, wanted: set[Path]) -> None:
    """Delete what ``dest`` holds beyond ``wanted``, leaving interpreter caches alone."""
    for root, dirs, files in dest.walk(top_down=False):
        relative = root.relative_to(dest)
        if "__pycache__" in relative.parts:
            continue
        for name in files:
            if relative / name not in wanted:
                (root / name).unlink(missing_ok=True)
        for name in dirs:
            if name != "__pycache__" and relative / name not in wanted:
                # A directory that still holds a cache stays.
                with contextlib.suppress(OSError):
                    (root / name).rmdir()


def materialize_layer(cfg: BuildConfig, name: str) -> Path:
    """Copy the bundled ``<name>`` layer into ``<base>/.bakar/`` and return the dest.

    ``base`` is the workspace for meta-avocado and ``bsp_root`` for every other
    family: kas resolves the overlay's relative ``.bakar/<name>`` repos path
    against KAS_WORK_DIR (see ``_build_env``), and meta-avocado points
    KAS_WORK_DIR at the workspace while ``bsp_root`` is the nested
    ``workspace/build-<stem>`` dir, so the layer must land under the workspace
    ``.bakar``; for every other family KAS_WORK_DIR == ``bsp_root`` and the two
    coincide.

    Brings the destination up to the packaged source byte-for-byte without
    removing it first: a live build may be reading the layer, so only changed
    files are swapped in and only files gone from the source are deleted.
    Returns the destination directory (not a ``bsp_root``-relative
    path, unlike :func:`materialize_overlay`), which each tuning overlay
    references by the relative path ``.bakar/<name>``.

    Raises:
        OSError: the destination is a symlink.
    """
    source = build_layout._overlay_dir() / name
    base = cfg.kas_work_dir
    dest = base / ".bakar" / name
    if dest.is_symlink():
        msg = f"refusing to write through a linked layer directory: {dest}"
        raise OSError(msg)
    _prune_gone(dest, _write_changed(source, dest))
    return dest


def materialize_sccache_layer(cfg: BuildConfig) -> Path:
    """Materialize the ``meta-bakar-sccache`` layer (see :func:`materialize_layer`)."""
    return materialize_layer(cfg, _SCCACHE_LAYER_NAME)


def materialize_host_layer(cfg: BuildConfig) -> Path:
    """Materialize the ``meta-bakar-host`` layer (see :func:`materialize_layer`).

    Only invoked in host mode, where the layer's rpm bbappend keeps rpm-native
    from dlopening the build host's rpm transaction plugins.
    """
    return materialize_layer(cfg, _HOST_LAYER_NAME)


def materialize_cache_classify_layer(cfg: BuildConfig) -> Path:
    """Materialize the ``meta-bakar-cache-classify`` layer (see :func:`materialize_layer`).

    Unlike the gated layers, this one is called unconditionally at every call
    site - the overlay itself is the single unconditional entry in
    ``_tuning_extra_overlays`` (every build gets the cache-backend classification
    emitter, not just sccache-dist/host-mode builds).
    """
    return materialize_layer(cfg, _CACHE_CLASSIFY_LAYER_NAME)
