"""bakar build subcommand - full BSP build pipeline."""

from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated, NoReturn

import typer
from rich.markup import escape
from rich.table import Table

import bakar.commands._app as _state
from bakar import build_layout
from bakar.bsp_detect import is_meta_avocado_yaml
from bakar.commands import _build_dispatch, _detach_cmd, _doctor_gate, _helpers, _hints
from bakar.commands._app import app, console

# Re-exported, not merely imported. ``build()`` below calls every one of these
# as a bare name, and tests reach them as attributes of THIS module
# (``build_mod._run_single_preset_release`` is patched to count dispatches,
# ``build_mod._preset_completer`` and ``build_mod._BuildCtx`` are called
# directly), so the original import path has to keep resolving after the move.
from bakar.commands._build_common import (  # noqa: F401
    _finish_build,
    _open_run_logger,
    _output_mode,
    _plain_render_console,
)
from bakar.commands._build_flavors import (
    _BbsetupCtx,
    _BuildCtx,
    _built_machine_override,
    _flag_or_env,
    _open_run_record,
    _preset_completer,
    _refuse_file_on_multi_release,
    _refuse_ti_clean_skip_sync,
    _release_name,
    _ReleaseCtx,
    _ReleaseStoppedError,
    _run_bbsetup_build,
    _run_byo_build,
    _run_manifest_build,
    _run_single_preset_release,
    _watch_interrupts,
)
from bakar.commands._build_options import (
    BranchOption,
    CleanOption,
    CveOption,
    DetachOption,
    DistroOption,
    DryRunOption,
    DryRunScriptOption,
    FeedChannelOption,
    FeedOption,
    FeedRecipeOption,
    FeedReleaseOption,
    ImageOption,
    KasYamlArgument,
    KeepGoingOption,
    MachineOption,
    ManifestOption,
    NoCaptureGraphOption,
    OnOption,
    SbomOption,
    ShowLayersOption,
    SkipSyncOption,
    SstateMirrorOption,
    TargetOption,
    YesOption,
)
from bakar.commands._feed_ready_build import feed_recipe_refusal, write_overlay
from bakar.commands._global_flags import global_sccache_dist_override, global_sccache_scheduler
from bakar.commands._helpers import (
    WorkspaceOption,
    _apply_machine_flag,
    _bbsetup_workspace,
    _combine_overlays_with_tuning,
    _dispatch_bsp,
    _dispatch_from_yaml,
    _overlay_for,
    _resolve_workspace,
    _uninitialized_bbsetup_dir,
    _workspace_from_cwd,
    resolve_global_config,
    split_kas_yaml_arg,
)

# Re-exported, not merely imported. Tests reach these as attributes of this
# module (build_mod._CveRequest, build_mod._SbomRequest, build_mod._FeedRequest)
# and _finish_build below reads several as bare names, so every name the
# post-build steps define stays resolvable here. A name meeting neither
# criterion does not belong: _CVE_REPORT_TARGET was re-exported and pinned in
# the same commit, so its pin was the only thing justifying it.
from bakar.commands._post_build import (
    _CveRequest,  # noqa: F401
    _FeedRequest,  # noqa: F401
    _filter_image_sbom,  # noqa: F401
    _generate_cve_report,  # noqa: F401
    _resolve_cve_request,
    _resolve_feed_request,
    _resolve_sbom_request,
    _SbomRequest,  # noqa: F401
    _sync_feed,  # noqa: F401
)
from bakar.commands._tree_removal import _clean_build_dir, _refuse_if_build_live, _refuse_ti_clean_local_commits
from bakar.config import BSPSpec, BuildConfig, ResolveRequest
from bakar.feed import ready as feed_ready
from bakar.feed.ready import overlay_name
from bakar.preset_config import PresetEntry, _is_multi_release, load_presets

# step_kas, step_override and step_qcom_build are read only by the flavor
# dispatchers in _build_flavors now. They stay because several tests patch
# `bakar.commands.build.step_kas.run_build`, `.step_override.apply` and
# `.step_qcom_build.run` - ATTRIBUTE patches, which mutate the shared step module and are therefore seen
# by the dispatchers wherever they live.
#
# Of the files that patch this way, only tests/test_build_manifest_show_layers.py
# was measured to FAIL when the seam is broken; the sites in
# test_cli_build_extended.py, test_qcom_build.py and test_cli_user_config.py
# patch it but pass either way. Do not read the number of patch sites as the
# number of tests holding this - it is one.
#
# The NAME form no longer binds. Patching `bakar.commands.build.step_override`
# itself rebinds a global nothing reads: _run_manifest_build lives in
# _build_flavors and resolves the name from THAT module. It used to bind, when
# the dispatcher was defined here. The patch still resolves, so the failure is
# silent - the real step runs. test_module_boundaries pins the object identity
# these attribute patches depend on.
from bakar.steps import bitbake_override as step_override  # noqa: F401
from bakar.steps import kas_build as step_kas  # noqa: F401
from bakar.steps import kas_dryrun
from bakar.steps import qcom_build as step_qcom_build  # noqa: F401


def _find_preset(name: str | None) -> PresetEntry | None:
    """The preset called ``name``, else None."""
    if name is None:
        return None
    startup_presets = getattr(_state, "_PRESETS", None)
    loaded = startup_presets if startup_presets is not None else load_presets()
    return next((entry for entry in loaded if entry.name == name), None)


def _preset_kas_yaml(preset: str) -> str | None:
    """The kas file the named bbsetup/generic preset resolves to, else None (unknown preset, other family)."""
    entry = _find_preset(preset)
    if entry is None or entry.family not in {"bbsetup", "generic"}:
        return None
    return entry.kas_yaml or (entry.kas_yamls[0] if entry.kas_yamls else None)


def _resolve_feed_recipe(
    feed_recipe: list[str] | None,
    *,
    kas_yaml: str | None,
    preset: str | None,
    feed: bool,
    cve: bool,
    sbom: bool,
    target: str | None,
    image: str | None,
    dry_run_script: str | None,
) -> feed_ready.FeedSelection | None:
    """The ``--feed-recipe`` selection, or None when the option is absent; exits 2 on a refusal."""
    if not feed_recipe:
        return None
    try:
        selection = feed_ready.select(feed_recipe)
    except feed_ready.FeedReadyError as exc:
        console.print(f"[red]{escape(str(exc))}[/]")
        raise typer.Exit(code=2) from exc
    named = kas_yaml if kas_yaml is not None else (_preset_kas_yaml(preset) if preset is not None else None)
    main_yaml = split_kas_yaml_arg(named)[0] if named is not None else None
    avocado_build = main_yaml is not None and (
        is_meta_avocado_yaml(main_yaml) or _build_dispatch._layer_of_on_entry(main_yaml) is not None
    )
    named_preset = _find_preset(preset)
    multi_release = named_preset is not None and _is_multi_release(named_preset)
    refusal = feed_recipe_refusal(
        feed=feed,
        cve=cve,
        sbom=sbom,
        target=target,
        image=image,
        dry_run_script=dry_run_script is not None,
        multi_release_preset=multi_release,
        kas_task=os.environ.get("KAS_TASK"),
        avocado_build=avocado_build,
    )
    if refusal is not None:
        console.print(f"[red]{escape(refusal)}[/]")
        raise typer.Exit(code=2)
    return selection


def _refuse_local_only_flags_with_on(on: str | None, *, feed: bool, clean: bool) -> None:
    """Exit 2 when ``--feed`` or ``--clean`` is combined with ``--on``."""
    # --feed writes into THIS host's feed, and --on moves the build to another
    # one. Allowing the combination renders the feed on the remote, where the
    # local `bakar feed serve` cannot see it and nothing brings it back. Refusing
    # beats silently building a feed on a host that is not serving it.
    if feed and on is not None:
        console.print(
            "[red]--feed cannot be combined with --on[/]: the feed would be rendered on the remote host. "
            "Build with --on, then run `bakar feed sync` there, or build locally."
        )
        raise typer.Exit(code=2)

    # --clean, a clean KAS_TASK and a `recipe:clean*` target are forwarded with
    # everything else, and on the host each deletes a build directory or entries
    # of the shared download and sstate caches. Dispatch refuses every request
    # that asks for a deletion; what bitbake itself replaces inside the build's
    # own tmp tree is not such a request.
    if clean and on is not None:
        console.print(
            "[red]--clean cannot be combined with --on[/]: it would delete the build directory on the remote host. "
            "Build with --on, or run `bakar build --clean` on that host."
        )
        raise typer.Exit(code=2)


def _refuse_remote_deletions(target: str | None, image: str | None) -> None:
    """Exit 2 when the target, the image or ``KAS_TASK`` asks the host for a clean task."""
    from bakar.steps.remote_dispatch import deleting_requests

    requests = deleting_requests(target, os.environ, image=image)
    for request in requests:
        console.print(
            f"[red]{escape(request)} cannot be combined with --on[/]: it runs a clean task that would delete the "
            "target's build output, downloads or sstate on the remote host. Build with --on, or run the "
            "clean on that host.",
        )
    if requests:
        raise typer.Exit(code=2)


@dataclass(frozen=True, slots=True, kw_only=True)
class _OnFlags:
    """How an ``--on`` build is dispatched, beside what it names."""

    workspace: Path | None
    sccache_dist: bool
    assume_yes: bool
    detach: bool
    dry_run: bool
    dry_run_script: bool


def _refuse_remote_dry_run(kas_yaml: str | None, flags: _OnFlags) -> None:
    """Exit 2 for a dry run the remote dispatch cannot do."""
    if flags.dry_run_script:
        console.print("[red]--on cannot be combined with --dry-run-script[/]; run the dry run locally.")
        raise typer.Exit(code=2)
    if flags.dry_run and flags.detach:
        console.print("[red]--detach cannot be combined with --dry-run/--dry-run-script[/]; run it in the foreground.")
        raise typer.Exit(code=2)
    if flags.dry_run:
        main_yaml = split_kas_yaml_arg(kas_yaml)[0] if kas_yaml is not None else None
        if main_yaml is None or (
            not is_meta_avocado_yaml(main_yaml) and _build_dispatch._layer_of_on_entry(main_yaml) is None
        ):
            console.print("[red]the remote dry run supports meta-avocado kas builds only[/]; run the dry run locally.")
            raise typer.Exit(code=2)


def _dispatch_avocado_build(
    host: str, kas_yaml: str, local_args: list[str], invoking_cwd: Path, flags: _OnFlags
) -> int | None:
    """Dispatch a meta-avocado or layer kas file and return its exit code, else None (any other kas file)."""
    main_yaml, _ = split_kas_yaml_arg(kas_yaml)
    if is_meta_avocado_yaml(main_yaml):
        return _build_dispatch._dispatch_meta_avocado(
            host,
            kas_arg=kas_yaml,
            main_yaml=main_yaml,
            local_args=local_args,
            invoking_cwd=invoking_cwd,
            workspace=flags.workspace,
            sccache_dist=flags.sccache_dist,
            assume_yes=flags.assume_yes,
            detach=flags.detach,
            dry_run=flags.dry_run,
        )
    layer = _build_dispatch._layer_of_on_entry(main_yaml)
    if layer is None:
        return None
    return _build_dispatch._dispatch_layer(
        host,
        layer=layer,
        kas_arg=kas_yaml,
        main_yaml=main_yaml,
        local_args=local_args,
        invoking_cwd=invoking_cwd,
        workspace=flags.workspace,
        sccache_dist=flags.sccache_dist,
        assume_yes=flags.assume_yes,
        detach=flags.detach,
        dry_run=flags.dry_run,
    )


def _mirrored_workspace(workspace: Path | None, *, kas_yaml: str | None, manifest: str | None) -> Path:
    """The workspace the local build would resolve, which the dispatch mirrors to the host."""
    if kas_yaml is not None:
        # Mirror the workspace the local build would resolve, so a generic BYO
        # YAML run from outside a workspace does not exit 2, and a
        # manifest/bbsetup run mirrors the same tree the local build would.
        main_yaml, _ = split_kas_yaml_arg(kas_yaml)
        family, _ = _dispatch_from_yaml(main_yaml)
        return _resolve_workspace(workspace, kas_yaml=main_yaml, family=family)
    if manifest is not None:
        family, _ = _dispatch_bsp(manifest)
        return _resolve_workspace(workspace, family=family)
    # A manifest preset resolves after the dispatch, so it lands here too and
    # is caught by the release-workspace check like a bare build.
    return _bbsetup_workspace(workspace) or _workspace_from_cwd()


def _dispatch_on_host(host: str, request: _build_dispatch._OnRequest, flags: _OnFlags) -> NoReturn:
    """Run the build on ``host`` and exit with its code; exits 2 on a refusal."""
    _refuse_remote_dry_run(request.kas_yaml, flags)
    # A foreground --on build is the case a tool-call timeout actually hits.
    if not flags.detach and not flags.dry_run and _hints.agent_mode():
        _hints.emit(_hints.foreground_nudge())
    # The invoking cwd is captured before _enter_workspace's eager -w chdir
    # (the bakar-stop-and-workspace-cwd A10 lesson), so the remote reproduces
    # PC1's path resolution exactly - not the post-chdir workspace root.
    invoking_cwd = _helpers.invoking_cwd()

    # A meta-avocado build is routed to its release workspace BEFORE the local
    # workspace is resolved: only the remote copy of that workspace matters,
    # so one missing here must not block the dispatch.
    if request.kas_yaml is not None:
        rc = _dispatch_avocado_build(host, request.kas_yaml, request.local_args, invoking_cwd, flags)
        if rc is not None:
            raise typer.Exit(code=rc)
    ws_root = _mirrored_workspace(flags.workspace, kas_yaml=request.kas_yaml, manifest=request.manifest)
    if _build_dispatch._refuse_release_workspace_mirror(ws_root, host):
        raise typer.Exit(code=2)
    from bakar.steps.remote_dispatch import DispatchFlags, MirrorRequest, dispatch_remote_build

    # Both paths are sent to the remote, so each has to name a directory that
    # exists THERE. Resolving them (which getcwd and detect_kas_workspace both
    # do) yields paths that only exist on the node whose layout produced
    # them: a shared workspace mounted at a home-relative path on every node
    # is a symlink onto the storage volume on the node that owns it. See
    # logical_path.
    rc = dispatch_remote_build(
        host,
        MirrorRequest(
            ws_root=_helpers.logical_path(ws_root),
            cwd=_helpers.logical_path(invoking_cwd),
            local_args=request.local_args,
        ),
        DispatchFlags(
            sccache_dist=flags.sccache_dist,
            assume_yes=flags.assume_yes,
            detach=flags.detach,
            hint_lines=_build_dispatch._detach_hint_lines,
        ),
    )
    raise typer.Exit(code=rc)


def _detach_or_hint(*, detach: bool, dry_run: bool) -> None:
    """Hand the command to a transient unit with ``--detach``, else nudge an agent about a foreground build."""
    # --detach: hand the whole command to a transient unit. Nothing is resolved
    # here (no workspace, no config); the unit re-runs the command and does that.
    if detach:
        if dry_run:
            console.print(
                "[red]--detach cannot be combined with --dry-run/--dry-run-script[/]; run it in the foreground."
            )
            raise typer.Exit(code=2)
        _detach_cmd.detach_and_exit(sys.argv[1:], _helpers.invoking_cwd())
    if _hints.agent_mode() and not dry_run:
        _hints.emit(_hints.foreground_nudge())


def _activate_preset(
    preset: str, *, kas_yaml: str | None, manifest: str | None
) -> tuple[PresetEntry, str | None, str | None]:
    """The preset called ``preset``, with the kas file and manifest it gives where the caller gave none."""
    active_preset = _find_preset(preset)
    if active_preset is None:
        console.print(f"[red]Preset '{preset}' not found.[/] Run `bakar presets list` to see available presets.")
        raise typer.Exit(code=1)
    _refuse_file_on_multi_release(active_preset, manifest=manifest, kas_yaml=kas_yaml)

    # For bbsetup/generic presets, set kas_yaml from the preset (unless
    # the caller already supplied one explicitly).
    if active_preset.family in {"bbsetup", "generic"} and kas_yaml is None:
        if active_preset.kas_yaml:
            kas_yaml = active_preset.kas_yaml
        elif active_preset.kas_yamls:
            kas_yaml = active_preset.kas_yamls[0]

    # For nxp/ti presets, set manifest from the environment or the preset
    # (unless the caller already supplied one explicitly).
    if active_preset.family in {"nxp", "ti"} and manifest is None:
        manifest = os.environ.get("BAKAR_MANIFEST") or active_preset.resolve()[0].manifest
    return active_preset, kas_yaml, manifest


def _refuse_post_build_flags(
    active_preset: PresetEntry | None, *, kas_yaml: str | None, feed: bool, cve: bool, sbom: bool
) -> None:
    """Exit 2 when ``--feed``, ``--cve`` or ``--sbom`` has no single kas build to work on."""
    multi_release = active_preset is not None and _is_multi_release(active_preset)
    if feed:
        if kas_yaml is None:
            console.print("[red]--feed needs a kas YAML[/]: it names the build whose RPMs are staged.")
            raise typer.Exit(code=2)
        if multi_release:
            # One sync stages one deploy tree, and a multi-release fan-out
            # produces several. Refusing beats the alternative that shipped
            # first, where the flag was silently dropped and the build reported
            # success over an untouched feed.
            console.print(
                "[red]--feed cannot be combined with a multi-release preset[/]: each release would need its own "
                "sync. Build the releases, then run `bakar feed sync` per release."
            )
            raise typer.Exit(code=2)

    # The same byo-only reach as --feed above: the
    # report run is derived from the kas context, which the qcom path never
    # builds and the multi-release fan-out builds once per release. Refusing
    # beats reporting success over a report that was never produced.
    if cve:
        if kas_yaml is None:
            console.print("[red]--cve needs a kas YAML[/]: it names the build the report describes.")
            raise typer.Exit(code=2)
        if multi_release:
            console.print(
                "[red]--cve cannot be combined with a multi-release preset[/]: each release produces its own "
                "report. Build the releases, then run `bakar build <yaml> -t avocado-cve-report` per release."
            )
            raise typer.Exit(code=2)

    # Manifest and bitbake-setup builds (no kas YAML) and the multi-release
    # fan-out do not filter the SBOM.
    if sbom:
        if kas_yaml is None:
            console.print("[red]--sbom needs a kas YAML[/]: manifest and bitbake-setup builds do not filter the SBOM.")
            raise typer.Exit(code=2)
        if multi_release:
            console.print(
                "[red]--sbom cannot be combined with a multi-release preset[/]: no release's SBOM is filtered."
            )
            raise typer.Exit(code=2)


def _run_multi_release(active_preset: PresetEntry, total: int, release_ctx: _ReleaseCtx) -> NoReturn:
    """Build each release of the preset in turn, print the summary, and exit 0 only when all were built."""
    results: list[tuple[str, str, float]] = []
    with _watch_interrupts() as interrupts:
        for i in range(total):
            release_id = _release_name(active_preset, i, release_ctx)
            t0 = time.monotonic()
            stopped = False
            try:
                console.print(
                    f"\n[bold]::[/] bakar build \\[{escape(active_preset.family)}] "
                    f"release {i + 1}/{total}: {release_id}"
                )
                rc = _run_single_preset_release(active_preset, i, ctx=release_ctx)
            except _ReleaseStoppedError as exc:
                rc, stopped = exc.exit_code, True
            except KeyboardInterrupt:
                rc, stopped = 1, True
            stopped = stopped or interrupts.seen
            elapsed = time.monotonic() - t0
            # A release whose build finished before the stop reached it is built.
            status = "[green]passed[/]" if rc == 0 else "[yellow]stopped[/]" if stopped else "[red]failed[/]"
            results.append((release_id, status, elapsed))
            if stopped:
                break

    # Print summary table.
    table = Table(title="Multi-release build summary")
    table.add_column("Release", style="bold")
    table.add_column("Status")
    table.add_column("Duration")
    for release_id, status, elapsed in results:
        mins, secs = divmod(int(elapsed), 60)
        duration_str = f"{mins}m {secs:02d}s" if mins else f"{secs}s"
        table.add_row(release_id, status, duration_str)
    for i in range(len(results), total):
        table.add_row(_release_name(active_preset, i, release_ctx), "[yellow]not started[/]", "-")
    console.print(table)

    passed = sum(1 for _, status, _ in results if "passed" in status)
    failures = sum(1 for _, status, _ in results if "failed" in status)
    if failures:
        console.print(f"[red]{failures} of {total} release(s) failed.[/]")
    if unbuilt := total - passed - failures:
        console.print(f"[yellow]stopped: {unbuilt} of {total} release(s) were not built.[/]")
    raise typer.Exit(code=0 if passed == total else 1)


def _refuse_uninitialized_bbsetup(workspace: Path | None) -> None:
    """Exit 2 when the workspace is a bitbake-setup one that was never initialized."""
    pending = _uninitialized_bbsetup_dir(workspace)
    if pending is not None:
        console.print(
            f"[red]bitbake-setup workspace at {pending} is not initialized[/] "
            "- run `bitbake-setup init` first, then retry"
        )
        raise typer.Exit(code=2)


def _emit_dry_run_script(cfg: BuildConfig, args: kas_dryrun.KasBuildArgs, destination: str) -> NoReturn:
    """Write the dry-run script to ``destination`` (``-`` is stdout) and exit; exits 2 when it cannot be made."""
    try:
        script = kas_dryrun.generate_dry_run_script(cfg, args)
    except ValueError as exc:
        console.print(f"[red]Cannot generate dry-run script:[/] {escape(str(exc))}")
        raise typer.Exit(code=2) from None
    if destination == "-":
        sys.stdout.write(script)
    else:
        Path(destination).write_text(script)
    raise typer.Exit(code=0)


@app.command()
def build(
    kas_yaml: KasYamlArgument = None,
    machine: MachineOption = None,
    distro: DistroOption = None,
    image: ImageOption = None,
    target: TargetOption = None,
    manifest: ManifestOption = None,
    branch: BranchOption = None,
    skip_sync: SkipSyncOption = False,
    dry_run: DryRunOption = False,
    keep_going: KeepGoingOption = False,
    clean: CleanOption = False,
    workspace: WorkspaceOption = None,
    show_layers: ShowLayersOption = False,
    sstate_mirror: SstateMirrorOption = None,
    dry_run_script: DryRunScriptOption = None,
    # Inline rather than aliased: the completer lives in ``_build_flavors``,
    # which back-imports this module, so reaching it from ``_build_options``
    # would close a cycle that breaks when ``_build_options`` is imported
    # first. See that module's docstring.
    preset: Annotated[
        str | None,
        typer.Option(
            "--preset",
            autocompletion=_preset_completer,
            help="Named preset from config.toml; additive with explicit flags (explicit flags win).",
        ),
    ] = None,
    on: OnOption = None,
    detach: DetachOption = False,
    yes: YesOption = False,
    feed: FeedOption = False,
    feed_release: FeedReleaseOption = None,
    feed_channel: FeedChannelOption = None,
    feed_recipe: FeedRecipeOption = None,
    cve: CveOption = False,
    sbom: SbomOption = False,
    no_capture_graph: NoCaptureGraphOption = False,
) -> None:
    """Run the build pipeline idempotently.

    Two forms:

    * BYO: `bakar build my.yml` - skip sync/setup-env/gen-kas,
      apply the static tuning overlay, run kas. The YAML is
      classified as NXP, TI, or generic (a kas YAML that does not
      target an NXP/TI SoM). Generic mode picks
      `bakar-tuning-generic.yml` and skips the bitbake-override step
      since that swaps the vendor-bundled bitbake.
    * Manifest-driven: `bakar build -f imx-6.12.49-2.2.0.xml -m imx95-var-dart` -
      run sync, setup-env, gen-kas (topology-only), then apply overlay
      and build. Same flag surface as before, just with the optimization
      stack moved to the overlay file.

    The two forms are mutually exclusive: passing both a positional
    YAML and `--manifest` exits non-zero.
    """
    # --sccache-dist / --sccache-scheduler are global callback options; read them
    # into the local names the body threads through. The other global options
    # are folded in by resolve_global_config.
    sccache_dist = bool(global_sccache_dist_override())
    sccache_scheduler = global_sccache_scheduler()

    feed_selection = _resolve_feed_recipe(
        feed_recipe,
        kas_yaml=kas_yaml,
        preset=preset,
        feed=feed,
        cve=cve,
        sbom=sbom,
        target=target,
        image=image,
        dry_run_script=dry_run_script,
    )
    if feed_selection is not None:
        target = feed_ready.TARGET

    _refuse_local_only_flags_with_on(on, feed=feed, clean=clean)
    # --on <host>: dispatch the entire build to a remote node instead of building
    # locally. Runs before any form-specific branch (preset, bbsetup, byo/manifest)
    # so it covers every build form (design A2). When --on is unset the body below
    # is byte-identical to today - no ssh/rsync is spawned.
    if on is not None:
        # Before any check of the kas file or the image, so a preset's are checked too.
        dispatched = _build_dispatch._preset_as_kas_file(
            _find_preset(preset),
            _build_dispatch._OnRequest(
                kas_yaml=kas_yaml,
                manifest=manifest,
                machine=machine,
                distro=distro,
                image=image,
                feed_recipe=feed_selection is not None,
                local_args=sys.argv[1:],
            ),
        )
        _refuse_remote_deletions(target, dispatched.image)
        _dispatch_on_host(
            on,
            dispatched,
            _OnFlags(
                workspace=workspace,
                sccache_dist=sccache_dist,
                assume_yes=yes,
                detach=detach,
                dry_run=dry_run,
                dry_run_script=dry_run_script is not None,
            ),
        )
    _detach_or_hint(detach=detach, dry_run=dry_run or dry_run_script is not None)
    # Resolve the active preset (if any) before dispatch.
    active_preset: PresetEntry | None = None
    if preset is not None:
        active_preset, kas_yaml, manifest = _activate_preset(preset, kas_yaml=kas_yaml, manifest=manifest)

    # Deliberately AFTER preset resolution: a bbsetup/generic preset assigns
    # kas_yaml just above, so testing the positional argument any earlier refuses
    # `--preset X --feed` for a preset that names a YAML - telling the user their
    # invocation is malformed when it is merely early.
    _refuse_post_build_flags(active_preset, kas_yaml=kas_yaml, feed=feed, cve=cve, sbom=sbom)
    # Multi-release fan-out: when a preset defines more than one release,
    # run each release sequentially, collect results, print a summary table,
    # and exit with code 1 unless every release was built. A failed release does
    # not end the loop; a stopped one does.
    if active_preset is not None and dry_run_script is not None and _is_multi_release(active_preset):
        console.print("[red]--dry-run-script is not supported for multi-release presets.[/]")
        raise typer.Exit(1)
    if active_preset is not None and _is_multi_release(active_preset):
        specs = active_preset.resolve()
        # bbsetup is not in _resolve_workspace's Literal type; treat it like
        # the generic/unknown case which falls back to _workspace_from_cwd().
        _rw_family = active_preset.family if active_preset.family in {"nxp", "ti", "generic"} else None
        ws_root = _resolve_workspace(workspace, kas_yaml=None, family=_rw_family)
        _run_multi_release(
            active_preset,
            len(specs),
            _ReleaseCtx(
                workspace_root=ws_root,
                machine=machine,
                distro=distro,
                image=image,
                branch=branch,
                skip_sync=skip_sync,
                dry_run=dry_run,
                keep_going=keep_going,
                clean=clean,
                show_layers=show_layers,
                sstate_mirror=sstate_mirror,
                sccache_scheduler=sccache_scheduler,
                target=target,
                no_capture_graph=no_capture_graph,
            ),
        )

    byo_form = kas_yaml is not None
    if byo_form and manifest is not None:
        console.print("[red]choose either a positional kas YAML or --manifest, not both[/]")
        raise typer.Exit(code=2)

    setup_dir = _bbsetup_workspace(workspace) if not byo_form and manifest is None else None
    if setup_dir is not None:
        _run_bbsetup_build(
            setup_dir,
            _BbsetupCtx(
                machine=machine,
                distro=distro,
                image=image,
                clean=clean,
                dry_run=dry_run,
                keep_going=keep_going,
                show_layers=show_layers,
                sstate_mirror=sstate_mirror,
                sccache_scheduler=sccache_scheduler,
                target=target,
                dry_run_script=dry_run_script,
                no_capture_graph=no_capture_graph,
            ),
        )
        return

    if not byo_form and manifest is None:
        _refuse_uninitialized_bbsetup(workspace)

    main_yaml, user_extras = split_kas_yaml_arg(kas_yaml if byo_form else None)

    if main_yaml is not None:
        family, bsp = _dispatch_from_yaml(main_yaml)
    else:
        family, bsp = _dispatch_bsp(manifest)

    if main_yaml is not None and machine:
        _apply_machine_flag(machine)

    ws = _resolve_workspace(workspace, kas_yaml=main_yaml, family=family, strict_routing=True)

    # For preset builds, route all output into a composed subdirectory so
    # different presets and releases coexist without colliding in the same
    # workspace.  The override is workspace/build/<composed-path>; this lands
    # inside the existing build/ hierarchy so non-preset runs are unaffected.
    if active_preset is not None:
        kas_files = [main_yaml, *user_extras] if main_yaml is not None else []
        ws = (
            ws
            / "build"
            / build_layout.compose_preset_output_path(
                active_preset,
                manifest=manifest,
                machine=_built_machine_override(machine, kas_files),
                distro=_flag_or_env(distro, "BAKAR_DISTRO"),
            )
        )

    cfg = resolve_global_config(
        ResolveRequest(
            workspace=ws,
            bsp_family=family,
            spec=BSPSpec(
                machine=machine,
                distro=distro,
                image=image,
                manifest=manifest,
                repo_branch=branch,
            ),
            kas_yaml=main_yaml,
            kas_extras=tuple(user_extras),
            user_config=_state._USER_CONFIG,
            preset=active_preset,
        )
    )
    if sstate_mirror is not None:
        cfg = replace(cfg, sstate_mirror_url=sstate_mirror)
    if sccache_scheduler is not None:
        cfg = replace(cfg, sccache_scheduler_url=sccache_scheduler)
    if no_capture_graph:
        cfg = replace(cfg, capture_graph=False)

    extra_overlays = _combine_overlays_with_tuning(user_extras, cfg)
    if feed_selection is not None:
        # A dry run names the overlay in its preview but writes no file.
        overlay = cfg.bsp_root / overlay_name(feed_selection) if dry_run else write_overlay(cfg, feed_selection)
        extra_overlays = [*extra_overlays, overlay]

    overlay_source = _overlay_for(bsp)

    effective_show_layers = show_layers or (_state._USER_CONFIG is not None and _state._USER_CONFIG.show_hashes)

    label = f"BYO {kas_yaml}" if byo_form else f"{cfg.machine} / {cfg.distro} / {cfg.image}"
    console.print(f"[bold]::[/] bakar build \\[{escape(family)}] {escape(label)}")

    if dry_run_script is not None:
        _emit_dry_run_script(
            cfg,
            kas_dryrun.KasBuildArgs(
                kas_yaml=cfg.kas_yaml,
                overlay_source=overlay_source,
                extra_overlays=extra_overlays,
                keep_going=keep_going,
                target=target,
                # A kas file build leaves the checkouts to kas, and a sync step would reset them.
                sync=not (byo_form or skip_sync),
            ),
            dry_run_script,
        )

    cfg = replace(cfg, skip_sync=skip_sync)
    # Each of these can exit 2, so they run before --clean removes anything.
    # A kas file build never syncs: kas writes its own configuration.
    _refuse_ti_clean_skip_sync(family, clean=clean and not byo_form, skip_sync=skip_sync)
    _refuse_ti_clean_local_commits(cfg, family, clean=clean and not byo_form and not dry_run)
    feed_request = _resolve_feed_request(
        cfg, feed=feed, dry_run=dry_run, release=feed_release, channel=feed_channel, clean=clean
    )
    cve_request = _resolve_cve_request(cve=cve, dry_run=dry_run)
    sbom_request = _resolve_sbom_request(cfg, sbom=sbom, dry_run=dry_run)

    if clean and not dry_run:
        _refuse_if_build_live(cfg, warn=False)
        _doctor_gate._refuse_clean_if_blocked(cfg, bsp)
        # Not ``gated``: the checks can take minutes and a build may have started meanwhile.
        _clean_build_dir(cfg)

    ctx = _BuildCtx(
        overlay_source=overlay_source,
        extra_overlays=extra_overlays,
        bsp=bsp,
        family=family,
        effective_show_layers=effective_show_layers,
        dry_run=dry_run,
        keep_going=keep_going,
        skip_sync=skip_sync,
        target=target,
        feed=feed_request,
        cve=cve_request,
        kas_stack=(main_yaml, *user_extras) if main_yaml is not None else (),
        sbom=sbom_request,
        feed_selection=feed_selection,
    )

    with _open_run_record(cfg, dry_run=dry_run) as log:
        overlays = [p for p in (cfg.kas_yaml, overlay_source, *extra_overlays) if p is not None]
        log.info(
            f"build mode={'byo' if byo_form else 'manifest'} bsp={family}, merging {len(overlays)} overlays:\n"
            + kas_dryrun.friendly_overlay_lines(overlays, cfg.workspace),
        )
        if byo_form:
            _run_byo_build(cfg, log, ctx)
        else:
            _run_manifest_build(cfg, log, ctx)
