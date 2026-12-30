"""bakar shell and run subcommands - interactive kas shell and QEMU execution."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape

import bakar.commands._app as _state
from bakar.commands._app import app, console
from bakar.commands._helpers import (
    WorkspaceOption,
    _combine_overlays_with_tuning,
    _dispatch_from_yaml,
    _normalize_dispatch,
    _overlay_for,
    _resolve_workspace,
    resolve_global_config,
)
from bakar.config import BSPSpec, ResolveRequest
from bakar.config_resolve import resolve
from bakar.observability import RunLogger
from bakar.steps import kas_shell
from bakar.steps import run_qemu as step_run
from bakar.steps.kas_build import KasBuildContext


@app.command()
def shell(
    kas_yaml: Annotated[
        Path | None,
        typer.Argument(
            exists=False,
            help="Optional kas YAML; when supplied, BSP family is inferred from it instead of --manifest.",
        ),
    ] = None,
    command: Annotated[
        str | None,
        typer.Option(
            "--command",
            "-c",
            help="Run command inside kas shell instead of dropping into an interactive shell",
        ),
    ] = None,
    manifest: Annotated[
        str | None,
        typer.Option("--manifest", "-f", help="Manifest filename used to dispatch BSP family"),
    ] = None,
    extra: Annotated[
        list[str] | None,
        typer.Argument(help="Extra args passed through to kas shell"),
    ] = None,
    workspace: WorkspaceOption = None,
) -> None:
    """Drop into a `kas shell` for this project, or run a single command via -c.

    Requires host bitbake build prereqs.
    """
    family, bsp, kas_yaml, manifest = _normalize_dispatch(kas_yaml, manifest)
    ws = _resolve_workspace(workspace, kas_yaml=kas_yaml, family=family)
    cfg = resolve_global_config(
        ResolveRequest(
            workspace=ws,
            bsp_family=family,
            spec=BSPSpec(manifest=manifest),
            kas_yaml=kas_yaml,
            user_config=_state._USER_CONFIG,
        )
    )
    overlay_source = _overlay_for(bsp)
    cfg.runs_dir.mkdir(parents=True, exist_ok=True)
    with RunLogger(runs_dir=cfg.runs_dir) as log:
        kas_ctx = KasBuildContext(
            cfg, log, cfg.kas_yaml, overlay_source, extra_overlays=_combine_overlays_with_tuning([], cfg)
        )
        rc = kas_shell.run_shell(
            kas_ctx,
            list(extra or []),
            command=command,
            take_lock_marker=command is not None,
        )
        log.exit_status = rc
    raise typer.Exit(code=rc)


@app.command()
def run(
    kas_yaml: Annotated[
        str,
        typer.Argument(
            help="kas YAML identifying the target machine. Accepts colon-separated overlays "
            "(e.g. kas/machine/qemux86-64.yml:kas/target/qemu-provision.yml); overlays are "
            "ignored for machine resolution but allow the same invocation used with build.",
        ),
    ],
    swtpm: Annotated[
        bool,
        typer.Option(
            "--swtpm/--no-swtpm",
            help="Run with a software TPM via the swtpm daemon. Applies to the machines that "
            "support a software TPM (qemux86-64) and is ignored for others (default: enabled).",
        ),
    ] = True,
    workspace: WorkspaceOption = None,
) -> None:
    """Boot an avocado-os image in QEMU from the build directory.

    Requires a completed build with stone provisioning. Run
    `bakar build kas/machine/qemux86-64.yml:kas/target/qemu-provision.yml`
    first to produce the bootable disk image.

    Only supported for meta-avocado builds (avocado-qemux86-64, avocado-qemuarm64).
    """
    main_yaml = Path(kas_yaml.split(":")[0])
    family, _ = _dispatch_from_yaml(main_yaml)
    ws = _resolve_workspace(workspace, kas_yaml=main_yaml, family=family)
    cfg = resolve(
        ResolveRequest(
            workspace=ws,
            bsp_family=family,
            kas_yaml=main_yaml,
            user_config=_state._USER_CONFIG,
        )
    )

    if not cfg.is_meta_avocado:
        console.print("[red]bakar run currently only supports meta-avocado builds[/]")
        raise typer.Exit(code=2)

    cfg.runs_dir.mkdir(parents=True, exist_ok=True)
    with RunLogger(runs_dir=cfg.runs_dir) as log:
        try:
            rc = step_run.run_qemu(cfg, log, swtpm=swtpm, kas_yaml=main_yaml)
            log.exit_status = rc
        except FileNotFoundError as exc:
            console.print(f"[red]{escape(str(exc))}[/]")
            log.step_fail("run_qemu", reason=str(exc), error=str(exc))
            raise typer.Exit(code=2) from None
        except RuntimeError as exc:
            console.print(f"[red]{escape(str(exc))}[/]")
            log.step_fail("run_qemu", reason=str(exc), error=str(exc))
            raise typer.Exit(code=1) from None
    raise typer.Exit(code=rc)
