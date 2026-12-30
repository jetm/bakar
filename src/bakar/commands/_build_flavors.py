"""Per-family build dispatchers for the ``bakar build`` command.

Split off ``commands/build.py`` so that module holds the Typer command and its
flag plumbing while the four pipelines it dispatches to - bbsetup, byo,
manifest, and the single-preset-release wrapper - live here with the two
frozen contexts they read.

``build.py`` imports this module; the run-logger, kas-context, and build-tail
helpers the dispatchers call live in ``_build_common`` so no import cycle exists.
"""

from __future__ import annotations

import os
import signal
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import typer
from rich.markup import escape

import bakar.commands._app as _state
from bakar import bounded_probe, bsp_detect, build_layout, lock_gate, run_records
from bakar.commands import _doctor_gate
from bakar.commands._app import console
from bakar.commands._build_common import _finish_build, _make_kas_ctx, _open_run_logger
from bakar.commands._feed_ready_build import verify_narrowing
from bakar.commands._helpers import (
    _apply_machine_flag,
    _combine_overlays_with_tuning,
    _dispatch_bsp,
    _dispatch_from_yaml,
    _overlay_for,
    _tuning_extra_overlays,
    resolve_global_config,
    split_kas_yaml_arg,
)

# Runtime, not TYPE_CHECKING-guarded: ``_BuildCtx`` is annotated with the two
# request types, and guarding them narrows ``get_type_hints`` against the
# pre-split ``build.py``. ``_CveRequest`` already makes this a runtime import,
# so the guard deferred nothing.
from bakar.commands._post_build import _CveRequest, _FeedRequest, _SbomRequest
from bakar.commands._tree_removal import (
    _clean_build_dir,
    _refuse_if_build_live,
    _refuse_if_cache_inside,
    _remove_tree_or_exit,
    _sweep_dead_trash,
)
from bakar.config import BSPSpec, ResolveRequest
from bakar.feed import ops as feed_ops
from bakar.feed.ready import FeedSelection
from bakar.fmt import neutralize
from bakar.kas import translate_bbsetup_config, write_bbsetup_yaml
from bakar.kas_errors import KasConfigError
from bakar.log_text import clean_text
from bakar.preset_config import load_presets
from bakar.steps import bitbake_override as step_override
from bakar.steps import kas_artifacts as step_artifacts
from bakar.steps import kas_build as step_kas
from bakar.steps import kas_dryrun
from bakar.steps import kas_yaml as step_yaml
from bakar.steps import qcom_build as step_qcom_build
from bakar.steps import ti_layertool as step_ti_layertool
from bakar.workspace import detect

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence
    from types import FrameType

    from bakar.bsp_model import BspModel
    from bakar.config import BuildConfig
    from bakar.observability import RunLogger
    from bakar.preset_config import PresetEntry
    from bakar.workspace import WorkspaceState


def _preset_completer(incomplete: str) -> list[str]:
    """Shell completion for --preset: returns preset names starting with incomplete."""
    try:
        presets = load_presets()
    except ValueError, OSError:
        return []
    return [p.name for p in presets if p.name.startswith(incomplete)]


@dataclass(frozen=True)
class _BbsetupCtx:
    """CLI flags for the bbsetup build path (resolved before cfg is available)."""

    machine: str | None
    distro: str | None
    image: str | None
    clean: bool
    dry_run: bool
    keep_going: bool
    show_layers: bool
    sstate_mirror: str | None
    sccache_scheduler: str | None = None
    target: str | None = None
    dry_run_script: str | None = None
    # --no-capture-graph. Carried per family rather than read off a module global
    # like --no-scope: it is a per-build option on the `build` subcommand, not a
    # top-level callback flag.
    no_capture_graph: bool = False


def _run_bbsetup_build(
    setup_dir: Path,
    ctx: _BbsetupCtx,
) -> None:
    """Full build pipeline for a bitbake-setup workspace.

    Factored out of ``build()`` to keep the main function readable.
    """
    cfg = resolve_global_config(
        ResolveRequest(
            workspace=setup_dir,
            bsp_family="bbsetup",
            spec=BSPSpec(
                machine=ctx.machine,
                distro=ctx.distro,
                image=ctx.image,
            ),
            user_config=_state._USER_CONFIG,
        )
    )
    if ctx.sstate_mirror is not None:
        cfg = replace(cfg, sstate_mirror_url=ctx.sstate_mirror)
    if ctx.sccache_scheduler is not None:
        cfg = replace(cfg, sccache_scheduler_url=ctx.sccache_scheduler)
    if ctx.no_capture_graph:
        cfg = replace(cfg, capture_graph=False)
    overlay_source = _overlay_for(None)
    bb_target = cfg.image if cfg.image not in ("", "generic") else "core-image-minimal"

    try:
        translated = translate_bbsetup_config(
            setup_dir, target=bb_target, machine_override=ctx.machine, distro_override=ctx.distro
        )
    except ValueError as exc:
        console.print(f"[red]bitbake-setup config error:[/] {escape(str(exc))}")
        raise typer.Exit(code=2) from exc
    if translated["machine"] is None:
        console.print(
            "[red]no machine selected[/] - pass --machine or add a `machine/<name>` "
            "fragment to the bitbake-setup config"
        )
        raise typer.Exit(code=2)

    console.print(f"[bold]::[/] bakar build \\[bbsetup] {escape(str(setup_dir))}")

    if ctx.clean and not (ctx.dry_run or ctx.dry_run_script is not None):
        # This branch removes the TMPDIR itself and never reaches
        # _clean_build_dir, so it takes the same live-build gate here.
        _refuse_if_build_live(cfg, warn=False)
        # resolved_tmpdir is the single source of truth for the build TMPDIR,
        # so this clean deletes the tree the build writes.
        tmp_dir = cfg.resolved_tmpdir
        _refuse_if_cache_inside(cfg, tmp_dir)
        _doctor_gate._refuse_clean_if_blocked(cfg, None, tmpdir_only=True)
        # The live-build gate only warns here, and the full pre-flight, which blocks on it,
        # runs after the removal.
        refusal = lock_gate.lock_mutation_guard(cfg)
        if refusal is not None and refusal.reason == "unattributable":
            hint = lock_gate.manual_clear_hint(refusal.marker or lock_gate.lock_marker_path(cfg))
            console.print(
                "[red]refusing --clean: the bitbake lock has no reliable owner on a shared or unverifiable "
                f"filesystem; nothing was removed.[/] {neutralize(hint)}",
                highlight=False,
                soft_wrap=True,
            )
            raise typer.Exit(code=2)
        # Again: the checks can take minutes and a build may have started meanwhile.
        _refuse_if_build_live(cfg)
        _sweep_dead_trash(tmp_dir.parent)
        if os.path.lexists(tmp_dir):
            # Shared helper: a partial removal is reported and exits 1 instead
            # of leaking a PermissionError traceback from the first stuck entry.
            _remove_tree_or_exit(tmp_dir, f"Removing {neutralize(tmp_dir.name)}/")

    effective_show_layers = ctx.show_layers or (_state._USER_CONFIG is not None and _state._USER_CONFIG.show_hashes)

    extra_overlays_bbsetup = _tuning_extra_overlays(cfg)
    bbsetup_args = kas_dryrun.KasBuildArgs(
        kas_yaml=cfg.kas_yaml,
        overlay_source=overlay_source,
        extra_overlays=extra_overlays_bbsetup,
        keep_going=ctx.keep_going,
        target=ctx.target,
    )

    if ctx.dry_run_script is not None:
        try:
            script = kas_dryrun.generate_dry_run_script(cfg, bbsetup_args)
        except ValueError as exc:
            console.print(f"[red]Cannot generate dry-run script:[/] {escape(str(exc))}")
            raise typer.Exit(code=2) from None
        if ctx.dry_run_script == "-":
            sys.stdout.write(script)
        else:
            Path(ctx.dry_run_script).write_text(script)
        raise typer.Exit(code=0)

    if ctx.dry_run:
        # Dry-run: kas never writes build/conf/bblayers.conf, so print best-effort
        # from any pre-existing conf (same as BYO dry-run).
        if effective_show_layers:
            _doctor_gate._print_layer_hashes(cfg)
        for line in kas_dryrun.dry_run_preview_lines(cfg, bbsetup_args):
            # stderr, like the kas path's identical preview loop in
            # ``steps/kas_build.py``: preview prose is human-facing and stdout is
            # reserved for machine-readable payloads (see ``commands/_app.py``).
            # A family that printed it to stdout would make
            # ``bakar build --dry-run > payload`` mean one thing on bbsetup and
            # another on nxp.
            print(line, file=sys.stderr)
        raise typer.Exit(code=0)

    cfg.runs_dir.mkdir(parents=True, exist_ok=True)
    with _open_run_logger(cfg) as log:
        log.info(f"build mode=bbsetup bsp=bbsetup yaml={cfg.kas_yaml} overlay={overlay_source}")

        _doctor_gate._run_doctor_gate(cfg, log, None)

        write_bbsetup_yaml(
            setup_dir,
            target=bb_target,
            machine_override=ctx.machine,
            distro_override=ctx.distro,
        )

        kas_ctx = _make_kas_ctx(cfg, log, overlay_source, ctx)
        rc = step_kas.run_build(
            kas_ctx,
            extra_overlays=_tuning_extra_overlays(cfg),
            show_layers=effective_show_layers,
        )
        # KAS_MACHINE overrides the machine written into kas-bbsetup.yml.
        _finish_build(cfg, log, rc, os.environ.get("KAS_MACHINE") or translated["machine"])


@dataclass(frozen=True)
class _BuildCtx:
    """Resolved build flags for byo and manifest paths (assembled after cfg is available)."""

    overlay_source: Path
    extra_overlays: list[Path]
    bsp: BspModel | None
    family: str
    effective_show_layers: bool
    dry_run: bool
    keep_going: bool
    skip_sync: bool
    target: str | None = None
    # The resolved feed request when --feed was passed, else None. Carried as the
    # resolved object rather than a bool because the kas YAML it names is not
    # always the positional argument - a preset supplies one too - so the
    # resolution has to happen once, where both sources are in scope.
    feed: _FeedRequest | None = None
    # Whether --cve survived resolution. A bool rather than a resolved object,
    # unlike ``feed`` above: what the report run needs is the kas context, and
    # that does not exist until the build path has built one.
    cve: bool = False
    # The kas files the user named, without the overlays bakar adds to them.
    kas_stack: tuple[Path, ...] = ()
    # The resolved --sbom request, or None. An object rather than a bool because
    # its prerequisite is checked before the build, so the check has already run
    # by the time this is assembled.
    sbom: _SbomRequest | None = None
    # The recipes a feed-ready build waits on, or None for an ordinary build.
    feed_selection: FeedSelection | None = None


@contextmanager
def _open_run_record(cfg: BuildConfig, *, dry_run: bool) -> Generator[RunLogger]:
    """Open the run record: under the build directory, or in a temporary directory for a dry run.

    A dry run is not a build, so it leaves no run that ``report``, ``triage`` or
    ``feed refresh --from`` would take for the newest one.
    """
    if dry_run:
        # The factory reads nothing but ``runs_dir``.
        with (
            tempfile.TemporaryDirectory(prefix="bakar-dry-run-") as runs_tmp,
            _open_run_logger(cast("BuildConfig", SimpleNamespace(runs_dir=Path(runs_tmp)))) as log,
        ):
            yield log
        return
    cfg.runs_dir.mkdir(parents=True, exist_ok=True)
    with _open_run_logger(cfg) as log:
        yield log


def _finish_dry_run() -> None:
    """Close a dry run without a run id, which would name a record that is about to go."""
    console.print("[bold green]dry run:[/] nothing was synced or built")


def _run_byo_build(
    cfg: BuildConfig,
    log: RunLogger,
    ctx: _BuildCtx,
) -> None:
    """Build pipeline for BYO (bring-your-own kas YAML) mode.

    Called inside an active RunLogger context from ``build()``.
    """
    _doctor_gate._run_doctor_gate(cfg, log, ctx.bsp, dry_run=ctx.dry_run)

    # BYO skips sync/setup-env, so kas generates bblayers.conf during run_build.
    # Layer hashes are only on disk once the build has run; only --dry-run can
    # print up front (best effort from any pre-existing conf).
    if ctx.effective_show_layers and ctx.dry_run:
        _doctor_gate._print_layer_hashes(cfg)

    if not ctx.dry_run:
        if ctx.family == "generic":
            log.step_skip("bitbake_override", reason="generic mode")
        else:
            step_override.apply(cfg, log)

    kas_ctx = _make_kas_ctx(cfg, log, ctx.overlay_source, ctx)

    # After step_override.apply (above) so the probe sees the same recipes the build
    # will, and before run_build so a refusal never starts a build. The factory leaves
    # extra_overlays unset, and the probe needs the generated overlay, so replace()
    # adds them without a second construction site.
    if ctx.feed_selection is not None and not ctx.dry_run:
        narrowing = verify_narrowing(replace(kas_ctx, extra_overlays=ctx.extra_overlays), ctx.feed_selection)
        if narrowing.refusal is not None:
            console.print(f"[red]feed-ready:[/] {escape(narrowing.refusal)}")
            # Keep the probe run's artifacts so `bakar status` and `bakar triage` can read them.
            step_artifacts.persist_run_artifacts(cfg, log, exit_status=1)
            raise typer.Exit(code=1)

    rc = step_kas.run_build(
        kas_ctx,
        extra_overlays=ctx.extra_overlays,
        show_layers=ctx.effective_show_layers and not ctx.dry_run,
    )
    if ctx.dry_run:
        _finish_dry_run()
        return
    _finish_build(
        cfg,
        log,
        rc,
        feed_ops.built_machine(cfg),
        feed=ctx.feed,
        # The same overlays this build ran with, not the context's own field -
        # see _CveRequest.
        cve=_CveRequest(kas_ctx=kas_ctx, extra_overlays=ctx.extra_overlays, kas_stack=ctx.kas_stack)
        if ctx.cve
        else None,
        sbom=ctx.sbom,
    )


def _sync_step_name(family: str) -> str:
    return "repo_sync" if family in ("nxp", "qcom") else "ti_layertool"


def _print_drift(state: WorkspaceState, consequence: str) -> None:
    """Print why the workspace does not match the request, or nothing when it only lacks a sync."""
    if state.drift_reasons:
        console.print(f"[yellow]manifest drift:[/] {neutralize('; '.join(state.drift_reasons))} - {consequence}")


def _sync_and_setup(cfg: BuildConfig, log: RunLogger, ctx: _BuildCtx, bsp: BspModel) -> None:
    """Run the sync and setup steps the workspace needs."""
    # Lazy, as in the preview below.
    from bakar.commands.sync import _keep_default_origin

    cfg = _keep_default_origin(cfg)
    state = detect(cfg)
    # Read now: after the sync the manifest or config matches again.
    needs_setup = state.needs_setup_env
    if state.needs_repo_sync and not ctx.skip_sync:
        _print_drift(state, "forcing full re-sync")
        bsp.sync_step(cfg, log, force_init=state.needs_full_reinit)
    else:
        log.step_skip(
            _sync_step_name(ctx.family),
            reason="already synced" if not ctx.skip_sync else "user skipped",
        )

    if needs_setup or detect(cfg).needs_setup_env:
        bsp.setup_env_step(cfg, log)
        # Not under --skip-sync: setup alone does not complete an interrupted sync.
        if ctx.family == "ti" and state.needs_repo_sync and not ctx.skip_sync:
            step_ti_layertool._record_active_config(cfg)
    else:
        log.step_skip("setup_env", reason="bblayers.conf present")


def _preview_sync_and_setup(cfg: BuildConfig, log: RunLogger, ctx: _BuildCtx) -> None:
    """Say which of the steps of :func:`_sync_and_setup` a real build would run; run none."""
    # Lazy: importing the module registers the sync command, ahead of build when done from here.
    from bakar.commands.sync import _keep_default_origin, _print_dry_run

    cfg = _keep_default_origin(cfg)
    state = detect(cfg)
    syncs = state.needs_repo_sync and not ctx.skip_sync
    if syncs:
        _print_drift(state, "a real build would re-sync")
        log.step_skip(_sync_step_name(ctx.family), reason="dry run, would run:")
        _print_dry_run(cfg, ctx.family)
    else:
        log.step_skip(
            _sync_step_name(ctx.family),
            reason="already synced" if not ctx.skip_sync else "user skipped",
        )

    if state.needs_setup_env or (syncs and ctx.family in ("nxp", "ti")):
        # An NXP sync removes the build configuration, a TI sync replaces it.
        reason = f"dry run, would configure {cfg.bblayers_conf.parent}"
    else:
        reason = "bblayers.conf present"
    log.step_skip("setup_env", reason=reason)


def _run_manifest_build(
    cfg: BuildConfig,
    log: RunLogger,
    ctx: _BuildCtx,
) -> None:
    """Build pipeline for manifest-driven mode.

    Called inside an active RunLogger context from ``build()``.
    """
    _doctor_gate._run_doctor_gate(cfg, log, ctx.bsp, dry_run=ctx.dry_run)

    # A dry run never reaches run_build's live layer panel; print best-effort
    # from any pre-existing bblayers.conf up front (mirrors the BYO path).
    if ctx.effective_show_layers and ctx.dry_run:
        _doctor_gate._print_layer_hashes(cfg)

    assert ctx.bsp is not None
    if ctx.dry_run:
        _preview_sync_and_setup(cfg, log, ctx)
    else:
        _sync_and_setup(cfg, log, ctx, ctx.bsp)

    if ctx.family == "qcom":
        # QLI is not a kas build: skip the bitbake-swap override, the kas YAML
        # regeneration, and kas run_build. Source setup-environment and run
        # bitbake directly in one bash subshell instead.
        rc = step_qcom_build.run(
            cfg,
            log,
            target=ctx.target or cfg.image,
            keep_going=ctx.keep_going,
            dry_run=ctx.dry_run,
        )
    else:
        if not ctx.dry_run:
            step_override.apply(cfg, log)
            step_yaml.regenerate_yaml(cfg, log, bsp=ctx.bsp)

        kas_ctx = _make_kas_ctx(cfg, log, ctx.overlay_source, ctx)
        rc = step_kas.run_build(
            kas_ctx,
            extra_overlays=_tuning_extra_overlays(cfg),
            show_layers=ctx.effective_show_layers and not ctx.dry_run,
        )
    if ctx.dry_run:
        _finish_dry_run()
        return
    # Qualcomm runs bitbake with its own MACHINE, so KAS_MACHINE does not reach it.
    _finish_build(cfg, log, rc, cfg.machine if ctx.family == "qcom" else feed_ops.built_machine(cfg))


def _is_multi_release(preset: object) -> bool:
    """Return True when a preset expands to more than one release."""
    from bakar.preset_config import PresetEntry

    if not isinstance(preset, PresetEntry):
        return False
    return len(preset.manifests) > 1 or len(preset.kas_yamls) > 1


def _refuse_file_on_multi_release(preset: PresetEntry, *, manifest: str | None, kas_yaml: str | None) -> None:
    """Exit 2 for a manifest or kas file given along with a preset that builds several."""
    given = "--manifest" if manifest is not None else "a kas YAML" if kas_yaml is not None else None
    if given is not None and _is_multi_release(preset):
        console.print(
            f"[red]{given} cannot be combined with a multi-release preset[/]: the preset names the file of each "
            "release. Drop the preset to build one file."
        )
        raise typer.Exit(code=2)


@dataclass(frozen=True, kw_only=True)
class _ReleaseCtx:
    """CLI flags for one preset release (resolved before cfg is available).

    One instance serves every release of a command, so :attr:`cleaned_dirs`
    carries from one release to the next.
    """

    workspace_root: Path
    machine: str | None
    distro: str | None
    image: str | None
    branch: str | None
    skip_sync: bool
    dry_run: bool
    keep_going: bool
    clean: bool
    show_layers: bool
    sstate_mirror: str | None
    sccache_scheduler: str | None = None
    target: str | None = None
    no_capture_graph: bool = False

    # Not a field: it is what the command has done so far, not a flag it was given.
    @cached_property
    def cleaned_dirs(self) -> set[Path]:
        """The build directories an earlier release of this command has cleaned."""
        return set()


class _ReleaseStoppedError(Exception):
    """``bakar stop`` ended this release, so no further release may start.

    ``exit_code`` is what the release itself returned: 0 when its build had already
    finished.
    """

    def __init__(self, exit_code: int) -> None:
        super().__init__(exit_code)
        self.exit_code = exit_code


@dataclass(slots=True)
class _Interrupts:
    seen: bool = False


@contextmanager
def _watch_interrupts() -> Generator[_Interrupts]:
    """Note every Ctrl-C that reaches this process while the block runs.

    A step may handle the interrupt itself, let the build drain and return an
    ordinary exit status, which then looks like any failed build. The previous
    handler still runs, so nothing changes for the step.
    """
    interrupts = _Interrupts()
    previous = signal.getsignal(signal.SIGINT)
    # Not callable: SIGINT is ignored here, and has to stay ignored.
    if not callable(previous):
        yield interrupts
        return

    def note(signum: int, frame: FrameType | None) -> None:
        interrupts.seen = True
        previous(signum, frame)

    signal.signal(signal.SIGINT, note)
    try:
        yield interrupts
    finally:
        signal.signal(signal.SIGINT, previous)


def _refuse_ti_clean_skip_sync(family: str, *, clean: bool, skip_sync: bool) -> None:
    """Exit 2 for ``--clean --skip-sync`` on TI, before anything is removed.

    TI's build configuration is written by the sync, so a cleaned build directory
    could not be set up again without one.
    """
    if family == "ti" and clean and skip_sync:
        console.print(
            "[red]--clean cannot be combined with --skip-sync[/] on a TI workspace: the clean removes the build "
            "configuration that only the sync writes back. Drop --skip-sync or --clean."
        )
        raise typer.Exit(code=2)


def _build_dir_key(cfg: BuildConfig) -> Path:
    """The directory ``cfg`` builds in, links resolved, for comparing releases."""
    build_dir = cfg.bsp_root / cfg.build_dir_name
    return bounded_probe._resolve_bounded([build_dir])[build_dir] or build_dir


def _flag_or_env(flag: str | None, env_key: str) -> str | None:
    return flag or os.environ.get(env_key) or None


def _built_machine_override(flag: str | None, kas_files: Sequence[Path]) -> str | None:
    """The machine given for this build, or None when the preset's stands.

    kas reads the machine of a kas file build from ``KAS_MACHINE`` or its files,
    so ``BAKAR_MACHINE`` counts there only when no file names one.
    """
    if kas_files:
        given = _flag_or_env(flag, "KAS_MACHINE")
        if given is not None or bsp_detect.machine_from_stack([*kas_files]) is not None:
            return given
    return _flag_or_env(flag, "BAKAR_MACHINE")


def _release_name(preset: PresetEntry, index: int, ctx: _ReleaseCtx) -> str:
    """The output name of one release of a multi-release preset, with this command's overrides.

    ``BAKAR_MANIFEST`` is left out: one manifest cannot stand for the preset's list.
    """
    kas_yaml = preset.resolve()[index].kas_yaml
    # Not split_kas_yaml_arg: a missing file fails its own release, not the summary.
    kas_files = [Path(part) for part in str(kas_yaml).split(":")] if kas_yaml is not None else []
    return build_layout.compose_preset_output_path(
        preset,
        index,
        machine=_built_machine_override(ctx.machine, kas_files),
        distro=_flag_or_env(ctx.distro, "BAKAR_DISTRO"),
    )


def _run_single_preset_release(
    active_preset: object,
    spec_index: int,
    *,
    ctx: _ReleaseCtx,
) -> int:
    """Run the full build pipeline for one PresetSpec and return the exit code.

    Catches typer.Exit so multi-release fan-out can continue after a failed
    release without terminating the process.  Returns 0 on success, non-zero
    on failure.  Raises :class:`_ReleaseStoppedError` instead when the release's
    run carries a stop request, so the fan-out does not continue after a stop.
    """
    from bakar.preset_config import PresetEntry, PresetSpec

    if not isinstance(active_preset, PresetEntry):
        return 1

    specs: list[PresetSpec] = active_preset.resolve()
    if spec_index >= len(specs):
        return 1
    spec = specs[spec_index]

    ws = ctx.workspace_root / "build" / _release_name(active_preset, spec_index, ctx)

    byo_form = spec.kas_yaml is not None
    main_yaml: Path | None
    user_extras: list[Path] = []
    if spec.kas_yaml is not None:
        main_yaml, user_extras = split_kas_yaml_arg(spec.kas_yaml)
        family, bsp = _dispatch_from_yaml(main_yaml)
        if ctx.machine:
            _apply_machine_flag(ctx.machine)
    else:
        family, bsp = _dispatch_bsp(spec.manifest)
        main_yaml = None

    cfg = resolve_global_config(
        ResolveRequest(
            workspace=ws,
            bsp_family=family,
            spec=BSPSpec(
                # resolve() ranks a kas file's own machine above the preset's.
                machine=ctx.machine if byo_form else _flag_or_env(ctx.machine, "BAKAR_MACHINE") or spec.machine,
                distro=_flag_or_env(ctx.distro, "BAKAR_DISTRO") or spec.distro,
                image=ctx.image or spec.image,
                manifest=spec.manifest,
                repo_branch=ctx.branch or spec.branch,
            ),
            kas_yaml=main_yaml,
            kas_extras=tuple(user_extras),
            user_config=_state._USER_CONFIG,
            preset=active_preset,
        )
    )
    if ctx.sstate_mirror is not None:
        cfg = replace(cfg, sstate_mirror_url=ctx.sstate_mirror)
    if ctx.sccache_scheduler is not None:
        cfg = replace(cfg, sccache_scheduler_url=ctx.sccache_scheduler)
    if ctx.no_capture_graph:
        cfg = replace(cfg, capture_graph=False)
    cfg = replace(cfg, skip_sync=ctx.skip_sync)

    overlay_source = _overlay_for(bsp)
    extra_overlays = _combine_overlays_with_tuning(user_extras, cfg)

    effective_show_layers = ctx.show_layers or (_state._USER_CONFIG is not None and _state._USER_CONFIG.show_hashes)

    build_ctx = _BuildCtx(
        overlay_source=overlay_source,
        extra_overlays=extra_overlays,
        bsp=bsp,
        family=family,
        effective_show_layers=effective_show_layers,
        dry_run=ctx.dry_run,
        keep_going=ctx.keep_going,
        skip_sync=ctx.skip_sync,
        target=ctx.target,
    )

    run_dir: Path | None = None
    try:
        # Inside the try: a refused or incomplete clean fails this release only.
        _refuse_ti_clean_skip_sync(family, clean=ctx.clean, skip_sync=ctx.skip_sync)
        # A directory an earlier release cleaned holds that release's output by now.
        clean = ctx.clean and not ctx.dry_run
        # Equal to or around: removing this directory would take that release's output along.
        if clean and any(done.is_relative_to(_build_dir_key(cfg)) for done in ctx.cleaned_dirs):
            console.print(
                f"[yellow]not cleaned again:[/] {neutralize(cfg.bsp_root / cfg.build_dir_name)} holds an earlier "
                "release's output, so this release does not build from scratch",
                highlight=False,
                soft_wrap=True,
            )
        elif clean:
            _refuse_if_build_live(cfg, warn=False)
            _doctor_gate._refuse_clean_if_blocked(cfg, bsp)
            # Not ``gated``: the checks can take minutes and a build may have started meanwhile.
            _clean_build_dir(cfg)
            # Resolved again: a link is gone now, and this is the directory the build creates.
            ctx.cleaned_dirs.add(_build_dir_key(cfg))

        with _open_run_record(cfg, dry_run=ctx.dry_run) as log:
            run_dir = log.run_dir
            log.info(
                f"build mode={'byo' if byo_form else 'manifest'} bsp={escape(family)}"
                f" yaml={cfg.kas_yaml} overlay={overlay_source}"
                f" release_index={spec_index}",
            )
            if byo_form:
                _run_byo_build(cfg, log, build_ctx)
            else:
                _run_manifest_build(cfg, log, build_ctx)
    except typer.Exit as exc:
        rc = exc.exit_code if exc.exit_code is not None else 1
    except KasConfigError as exc:
        text = "\n".join(clean_text(line) for line in str(exc).splitlines())
        # As at the entry point: kas's lines stay whole and ``a:bug:b`` stays text.
        console.print(
            f"release {spec_index} failed: {text}", soft_wrap=True, markup=False, highlight=False, emoji=False
        )
        rc = 1
    except Exception as exc:  # noqa: BLE001 - last-resort CLI handler; unexpected errors must not crash silently
        console.print(f"[red]release {spec_index} failed with unexpected error:[/] {escape(str(exc))}")
        rc = 1
    else:
        rc = 0
    if run_dir is not None and run_records.read_stop_request(run_dir) is not None:
        raise _ReleaseStoppedError(rc)
    return rc
