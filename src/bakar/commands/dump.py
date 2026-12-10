"""bakar dump subcommand - flatten the kas YAML and overlays into resolved output."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Annotated, NoReturn

import typer
from rich.markup import escape

import bakar.commands._app as _state
from bakar.commands._app import app, console
from bakar.commands._helpers import (
    WorkspaceOption,
    _combine_overlays_with_tuning,
    _normalize_dispatch,
    _overlay_for,
    _resolve_workspace,
    resolve_global_config,
    split_kas_yaml_arg,
)
from bakar.config import BSPSpec, ResolveRequest
from bakar.observability import RunLogger
from bakar.steps import kas_build as step_kas
from bakar.steps.kas_build import KasBuildContext


@app.command("dump")
def dump(
    kas_yaml: Annotated[
        str | None,
        typer.Argument(
            help="Optional kas YAML (BYO); supports colon-overlay syntax: machine.yml:overlay.yml.",
        ),
    ] = None,
    manifest: Annotated[
        str | None,
        typer.Option("--manifest", "-f", help="Manifest filename used to dispatch BSP family"),
    ] = None,
    workspace: WorkspaceOption = None,
    output: Annotated[
        Path | None,
        typer.Option(
            "--output",
            "-o",
            help="Write the resolved YAML to this path instead of stdout.",
        ),
    ] = None,
    on: Annotated[
        str | None,
        typer.Option(
            "--on",
            help="Run the dump on this host (ssh alias or user@ip) in the release workspace the kas file "
            "maps to there. Needs a meta-avocado machine kas file; prints the host's output.",
        ),
    ] = None,
) -> None:
    """Flatten the build kas YAML plus tuning overlay into a single resolved YAML.

    Runs ``kas dump`` on the build-YAML-plus-overlay argument, honoring
    container-vs-host mode. With no ``--output`` the resolved YAML is printed
    to stdout; otherwise it is written to the given path.

    ``--on HOST`` runs the same dump on HOST and prints its output here; it
    cannot be combined with ``--output`` (redirect stdout instead).
    """
    if on is not None:
        _dump_on(on, kas_yaml, workspace, output)
    main_yaml, user_extras = split_kas_yaml_arg(kas_yaml)
    family, bsp, main_yaml, manifest = _normalize_dispatch(main_yaml, manifest)
    ws = _resolve_workspace(workspace, kas_yaml=main_yaml, family=family)
    cfg = resolve_global_config(
        ResolveRequest(
            workspace=ws,
            bsp_family=family,
            spec=BSPSpec(manifest=manifest),
            kas_yaml=main_yaml,
            user_config=_state._USER_CONFIG,
        )
    )
    overlay_source = _overlay_for(bsp)
    extra_overlays = _combine_overlays_with_tuning(user_extras, cfg)
    # dump is not a build: use an ephemeral run dir so it does not leave a
    # bogus build/runs/<ts>/ entry that `report`/`triage` would surface.
    with tempfile.TemporaryDirectory() as runs_tmp, RunLogger(runs_dir=Path(runs_tmp)) as log:
        kas_ctx = KasBuildContext(cfg, log, cfg.kas_yaml, overlay_source, extra_overlays=extra_overlays)
        try:
            rc = step_kas.run_kas_subcommand(
                kas_ctx,
                step_kas.KasSubcommand(subcommand="dump", extra_args=[], capture_to=output),
            )
        except FileNotFoundError:
            exe = "kas" if cfg.host_mode else "kas-container"
            console.print(f"[red]{exe} not found[/]; pass --host to use plain kas, or install kas-container")
            raise typer.Exit(code=2) from None
    raise typer.Exit(code=rc)


def _dump_on(host: str, kas_yaml: str | None, workspace: Path | None, output: Path | None) -> NoReturn:
    """Run the dump on ``host`` and exit with its status; refusals exit 2 before anything is sent.

    The ladder lives in :mod:`bakar.commands._query_on`; ``dispatch_query``
    strips ``--on`` from the argv the host runs.
    """
    import sys

    from bakar.commands._query_on import refuse_query_on, run_delivered_query

    if output is not None:
        console.print(
            "[red]-o/--output cannot be combined with --on: the file would be written on the host; "
            "redirect stdout instead (bakar dump KAS --on HOST > file)[/]",
            soft_wrap=True,
        )
        raise typer.Exit(code=2)
    refusal = refuse_query_on(host, kas_yaml, workspace, "bakar dump KAS --on HOST")
    if refusal is not None:
        console.print(f"[red]{escape(refusal)}[/]")
        raise typer.Exit(code=2)
    assert kas_yaml is not None  # refuse_query_on returns a refusal for None
    raise typer.Exit(code=run_delivered_query(host, kas_yaml, sys.argv[1:]))
