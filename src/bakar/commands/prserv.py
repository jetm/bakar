"""bakar prserv subcommand - lifecycle for the workspace PR-service daemon.

Mirrors ``bakar hashserv``: three verbs (``start``, ``stop``, ``status``) drive
the :mod:`bakar.prserv` module against the current workspace. Workspace
resolution matches the no-manifest read-only commands - each verb accepts
``--workspace/-w`` and otherwise walks up from CWD. The daemon binds
``cluster_bind_host`` (config) so other cluster nodes can reach the PR service;
unset means localhost-only.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape

from bakar import prserv
from bakar.commands._app import app, console
from bakar.commands._helpers import WorkspaceOption
from bakar.commands._workspace import _resolve_daemon_cfg
from bakar.config import BuildConfig
from bakar.hashserv import NetworkStateDirError

prserv_app = typer.Typer(
    help="Manage the workspace bitbake-prserv daemon (start/stop/status).",
    no_args_is_help=True,
)


def _bind_host(cfg: BuildConfig) -> str:
    return cfg.cluster_bind_host or "localhost"


@prserv_app.command("start")
def start(
    kas_yaml: Annotated[
        Path | None,
        typer.Argument(exists=False, help="Optional kas YAML; selects the build whose daemon settings apply"),
    ] = None,
    workspace: WorkspaceOption = None,
) -> None:
    """Start the workspace prserv daemon (or report the existing PRSERV_HOST)."""
    cfg = _resolve_daemon_cfg(workspace, kas_yaml)
    try:
        addr = prserv.ensure_running(cfg.prserv_state_key, binary_root=cfg.bsp_root, bind_host=_bind_host(cfg))
    except NetworkStateDirError as exc:
        console.print(f"[red]{escape(str(exc))}[/]")
        raise typer.Exit(code=1) from exc
    if addr is None:
        console.print(
            "failed to start prserv: bitbake-prserv not found, derived port busy or held by another process, "
            "a live daemon that does not answer, or startup probe failed; "
            f"see {cfg.prserv_state_key}/.bakar/prserv.stderr"
        )
        raise typer.Exit(code=1)
    typer.echo(f"started: PRSERV_HOST={addr}")


@prserv_app.command("stop")
def stop(
    kas_yaml: Annotated[
        Path | None,
        typer.Argument(exists=False, help="Optional kas YAML; selects the build whose daemon settings apply"),
    ] = None,
    workspace: WorkspaceOption = None,
) -> None:
    """Gracefully stop the workspace prserv daemon (preserves the PR DB)."""
    cfg = _resolve_daemon_cfg(workspace, kas_yaml)
    if prserv.stop(cfg.prserv_state_key, binary_root=cfg.bsp_root, bind_host=_bind_host(cfg)):
        typer.echo("stopped")
    else:
        typer.echo("not running")


@prserv_app.command("status")
def status(
    kas_yaml: Annotated[
        Path | None,
        typer.Argument(exists=False, help="Optional kas YAML; selects the build whose daemon settings apply"),
    ] = None,
    workspace: WorkspaceOption = None,
) -> None:
    """Print the current daemon state (PRSERV_HOST, or ``not running``)."""
    cfg = _resolve_daemon_cfg(workspace, kas_yaml)
    host = _bind_host(cfg)
    if prserv.is_running(cfg.prserv_state_key, bind_host=host):
        port = prserv._workspace_port(cfg.prserv_state_key)
        typer.echo(f"running, PRSERV_HOST={host}:{port}")
    else:
        typer.echo("not running")


app.add_typer(prserv_app, name="prserv")
