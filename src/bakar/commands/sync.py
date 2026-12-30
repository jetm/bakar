"""bakar sync subcommand - manifest-driven source sync without building."""

from __future__ import annotations

import os
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
from rich.markup import escape

import bakar.commands._app as _state
from bakar.commands import _doctor_gate
from bakar.commands._app import app, console
from bakar.commands._helpers import (
    WorkspaceOption,
    _bbsetup_workspace,
    _dispatch_bsp,
    _overlay_for,
    _tuning_extra_overlays,
    _workspace_from_cwd,
    resolve_global_config,
)
from bakar.commands._tree_removal import _clean_build_dir, _refuse_if_build_live, _refuse_ti_clean_local_commits
from bakar.config import BSPSpec, ResolveRequest
from bakar.fmt import mask_url_userinfo, neutralize
from bakar.observability import RunLogger
from bakar.steps.ti_layertool import _build_layertool_cmd, _record_active_config
from bakar.workspace import detect, keep_default_origin, manifest_repair_advice

if TYPE_CHECKING:
    from bakar.bsp_model import BspModel
    from bakar.config import BuildConfig


def _keep_default_origin(cfg: BuildConfig) -> BuildConfig:
    """Return the config to sync with; warn when it keeps a checkout off the default repo URL."""
    cfg, warning = keep_default_origin(cfg)
    if warning is not None:
        console.print(f"[yellow]repo URL[/] {neutralize(warning)}", highlight=False, soft_wrap=True)
    return cfg


def _print_dry_run(cfg: BuildConfig, family: str) -> None:
    """Print the sync commands that would run as structured ``key: value`` lines.

    Reflects the actual resolved manifest/branch/paths and the workspace state,
    so the preview matches what a real sync would invoke, each command in the
    directory it runs in. ``repo init`` is listed only when ``.repo/`` is
    missing or the state calls for a full re-init. A workspace that needs no
    sync is reported as already synced; Qualcomm always syncs.
    """
    cfg = _keep_default_origin(cfg)
    state = detect(cfg)
    if state.manifest_blocks_sync:
        console.print(f"[red]a real sync would be blocked:[/] {neutralize(state.manifest_error)}", highlight=False)
        # Not wrapped: the advice holds commands to copy.
        advice = neutralize(manifest_repair_advice(cfg, state))
        console.print(f"[yellow]fix:[/] {advice}", highlight=False, soft_wrap=True)
        raise typer.Exit(code=2)
    if not state.needs_repo_sync:
        command = "(already synced)"
    elif family == "ti":
        layertool = shlex.join(_build_layertool_cmd(cfg, force_init=state.needs_full_reinit))
        command = f"cd {shlex.quote(str(cfg.bsp_root / 'oe-layertool'))} && {layertool}"
    else:
        nproc = os.environ.get("NPROC", str(os.cpu_count() or 8))
        steps = f"repo sync -j {shlex.quote(nproc)} --force-sync --no-clone-bundle"
        # The condition the real sync runs ``repo init`` on.
        if state.needs_full_reinit or not state.repo_initialized:
            config_name = " --config-name" if family == "nxp" else ""
            url, branch, manifest = (shlex.quote(v) for v in (cfg.repo_url, cfg.repo_branch, cfg.manifest))
            init = f"repo init -u {url} -b {branch} -m {manifest}{config_name}"
            steps = f"{init} && {steps}"
        command = f"cd {shlex.quote(str(cfg.bsp_root))} && {steps}"
    # Preview prose is for a human, so it goes to the diagnostic stream with
    # every other human-facing line (see ``commands/_app.py``). Plain print
    # rather than console.print: this line interpolates a shell command built
    # from resolved paths, and Rich would parse a literal `[` as markup and
    # hard-wrap it at console width - matching kas_build.py's own dry-run
    # preview and _build_flavors.py.
    print(f"command: {mask_url_userinfo(command)}", file=sys.stderr)


def _run_sync_body(
    cfg: BuildConfig,
    log: RunLogger,
    *,
    bsp: BspModel,
    family: str,
    effective_show_layers: bool,
) -> None:
    """Execute the sync steps inside an active RunLogger context."""
    _doctor_gate._run_doctor_gate(cfg, log, bsp)

    cfg = _keep_default_origin(cfg)
    state = detect(cfg)
    # Read now: after the sync the manifest or config matches again.
    needs_setup = state.needs_setup_env
    if state.needs_repo_sync:
        if state.drift_reasons:
            reasons = neutralize("; ".join(state.drift_reasons))
            console.print(f"[yellow]manifest drift:[/] {reasons} - forcing full re-sync")
        bsp.sync_step(cfg, log, force_init=state.needs_full_reinit)
    else:
        log.step_skip(
            "repo_sync" if family in ("nxp", "qcom") else "ti_layertool",
            reason="already synced",
        )

    if needs_setup or detect(cfg).needs_setup_env:
        bsp.setup_env_step(cfg, log)
        if family == "ti" and state.needs_repo_sync:
            _record_active_config(cfg)
    else:
        log.step_skip("setup_env", reason="bblayers.conf present")

    if effective_show_layers:
        _doctor_gate._print_layer_hashes(cfg)


@dataclass(frozen=True, kw_only=True)
class _SyncCtx:
    """The ten ``sync`` CLI parameters, packed for :func:`_sync_impl`.

    Typer cannot bind a dataclass-annotated parameter, so the command keeps
    its ten annotated parameters and packs them here in its body. Field names
    match the parameter names one-for-one; a transposition is caught by
    ``test_sync_ctx_carries_every_flag_unchanged`` and by the per-flag
    ``test_sync_ctx_sets_only_the_flag_passed``.
    """

    machine: str | None
    distro: str | None
    image: str | None
    manifest: str | None
    branch: str | None
    clean: bool
    workspace: Path | None
    show_layers: bool
    dry_run: bool
    dry_run_script: str | None


@app.command()
def sync(
    kas_yaml: Annotated[
        str | None,
        typer.Argument(
            help="A kas file inside a meta-avocado checkout: move the shared clones of its release "
            "workspace onto their pins instead of running the manifest sync.",
        ),
    ] = None,
    machine: Annotated[str | None, typer.Option("--machine", "-m")] = None,
    distro: Annotated[str | None, typer.Option("--distro", "-d")] = None,
    image: Annotated[str | None, typer.Option("--image", "-i")] = None,
    manifest: Annotated[
        str | None,
        typer.Option(
            "--manifest",
            "-f",
            help="manifest filename (NXP imx-*.xml or TI processor-sdk-*-config_var<N>.txt)",
        ),
    ] = None,
    branch: Annotated[
        str | None,
        typer.Option(
            "--branch",
            "-b",
            help="branch override; inferred from manifest filename when omitted",
        ),
    ] = None,
    clean: Annotated[
        bool,
        typer.Option("--clean", help="Remove <bsp>/build/ before syncing."),
    ] = False,
    workspace: WorkspaceOption = None,
    show_layers: Annotated[
        bool,
        typer.Option("--show-layers", help="Print layer git hashes after sync."),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", "-n", help="Print the sync commands that would run, then exit without syncing."),
    ] = False,
    dry_run_script: Annotated[
        str | None,
        typer.Option(
            "--dry-run-script",
            help="Write a runnable bash script to PATH (or stdout when PATH is '-') and exit without syncing.",
            metavar="PATH",
        ),
    ] = None,
    # Inline rather than the shared OnOption: its help describes dispatching a build.
    on: Annotated[
        str | None,
        typer.Option(
            "--on",
            help="With a kas file: run the pin sync in the release workspace on this host "
            "(ssh alias or user@ip) instead of locally. No bakar install is needed there.",
        ),
    ] = None,
    revert: Annotated[
        str | None,
        typer.Option(
            "--revert",
            metavar="FILE",
            help="Put the clones named in a revert record (<workspace>/.bakar/sync-revert/*.tsv, "
            "written by a pin sync) back on their recorded HEADs. With --on, FILE is a path on that host.",
        ),
    ] = None,
) -> None:
    """Run the manifest-driven sync without building.

    `bakar sync --revert FILE [--on HOST]` undoes a pin sync from its record.

    With a kas file (`bakar sync <meta-avocado kas file>`) it instead moves the
    shared clones of that release workspace onto the commits the kas file pins;
    `--dry-run` lists what would move, `--on HOST` runs it on that host.

    Equivalent to the first half of `bakar build`: doctor, then
    repo init+sync (NXP) or oe-layertool populate (TI), then var-setup-release
    or local.conf fixup. Useful when you want to refresh `sources/`
    without kicking off a kas build.

    bitbake-setup workspaces are initialized externally via
    `bitbake-setup init`; `bakar sync` fails fast for them.
    """
    if kas_yaml is not None or on is not None or revert is not None:
        from bakar.commands._sync_pins import SyncPinsRequest, run_pin_sync

        manifest_flags = {
            "--machine": machine is not None,
            "--distro": distro is not None,
            "--image": image is not None,
            "--manifest": manifest is not None,
            "--branch": branch is not None,
            "--clean": clean,
            "--show-layers": show_layers,
            "--dry-run-script": dry_run_script is not None,
        }
        code = run_pin_sync(
            SyncPinsRequest(
                kas_yaml=kas_yaml,
                on=on,
                workspace=workspace,
                dry_run=dry_run,
                conflicts=tuple(flag for flag, given in manifest_flags.items() if given),
                revert=revert,
            )
        )
        raise typer.Exit(code=code)
    _sync_impl(
        _SyncCtx(
            machine=machine,
            distro=distro,
            image=image,
            manifest=manifest,
            branch=branch,
            clean=clean,
            workspace=workspace,
            show_layers=show_layers,
            dry_run=dry_run,
            dry_run_script=dry_run_script,
        )
    )


def _sync_impl(ctx: _SyncCtx) -> None:
    """Run the sync described by ``ctx``.

    Split out of :func:`sync` so the command holds only its ten annotated
    Typer parameters. Kept in this module because the tests patch
    ``bakar.commands.sync.detect``, which the helpers below read as a bare
    name - a bare-name read resolves in the module where the reader lives.
    """
    if _bbsetup_workspace(ctx.workspace) is not None:
        console.print(
            "[red]bitbake-setup workspaces are initialized with `bitbake-setup init`[/] - run that first, then retry"
        )
        raise typer.Exit(code=2)

    family, bsp = _dispatch_bsp(ctx.manifest)
    ws = ctx.workspace or _workspace_from_cwd()
    cfg = resolve_global_config(
        ResolveRequest(
            workspace=ws,
            bsp_family=family,
            spec=BSPSpec(
                machine=ctx.machine,
                distro=ctx.distro,
                image=ctx.image,
                manifest=ctx.manifest,
                repo_branch=ctx.branch,
            ),
            user_config=_state._USER_CONFIG,
        )
    )

    if ctx.dry_run:
        _print_dry_run(cfg, family)
        raise typer.Exit(code=0)

    if ctx.dry_run_script is not None:
        from bakar.steps.kas_dryrun import KasBuildArgs, generate_dry_run_script

        overlay_source = _overlay_for(bsp)
        extra_overlays = _tuning_extra_overlays(cfg)
        try:
            script = generate_dry_run_script(
                cfg,
                KasBuildArgs(kas_yaml=cfg.kas_yaml, overlay_source=overlay_source, extra_overlays=extra_overlays),
                generating_command="bakar sync --dry-run-script",
            )
        except ValueError as exc:
            console.print(f"[red]Cannot generate dry-run script:[/] {escape(str(exc))}")
            raise typer.Exit(code=2) from None
        if ctx.dry_run_script == "-":
            sys.stdout.write(script)
        else:
            Path(ctx.dry_run_script).write_text(script, encoding="utf-8")
        raise typer.Exit(code=0)

    effective_show_layers = ctx.show_layers or (_state._USER_CONFIG is not None and _state._USER_CONFIG.show_hashes)

    console.print(f"[bold]::[/] bakar sync \\[{escape(family)}] manifest={escape(str(cfg.manifest))}")

    if ctx.clean:
        # The full pre-flight runs after the removal, so judge what it can first.
        _refuse_if_build_live(cfg, warn=False)
        _doctor_gate._refuse_clean_if_blocked(cfg, bsp)
        _refuse_ti_clean_local_commits(cfg, family, clean=True)
        # Not ``gated``: the checks take long enough for a build to start.
        _clean_build_dir(cfg)

    cfg.runs_dir.mkdir(parents=True, exist_ok=True)
    with RunLogger(runs_dir=cfg.runs_dir) as log:
        _run_sync_body(cfg, log, bsp=bsp, family=family, effective_show_layers=effective_show_layers)
    console.print("[bold green]sync complete[/]")
