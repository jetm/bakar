"""bakar dump subcommand - flatten the kas YAML and overlays into resolved output."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Annotated

import typer

from bakar.commands._app import app, console
from bakar.commands._helpers import (
    WorkspaceOption,
    resolve_query_target,
)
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

    Runs host `kas dump` on the build-YAML-plus-overlay argument. With no
    `--output` the resolved YAML is printed to stdout; otherwise it is
    written to the given path.

    `--on HOST` runs the same dump on HOST and prints its output here; it
    cannot be combined with `--output` (redirect stdout instead).
    """
    if on is not None:
        from bakar.commands._query_on import run_query_on

        run_query_on(
            on,
            name="dump",
            usage="bakar dump KAS --on HOST",
            kas_yaml=kas_yaml,
            manifest=manifest,
            workspace=workspace,
            refusal=(
                "-o/--output cannot be combined with --on: the file would be written on the host; "
                "redirect stdout instead (bakar dump KAS --on HOST > file)"
                if output is not None
                else None
            ),
        )
    target = resolve_query_target(kas_yaml, manifest, workspace)
    cfg = target.cfg
    # dump is not a build: use an ephemeral run dir so it does not leave a
    # bogus build/runs/<ts>/ entry that `report`/`triage` would surface.
    with tempfile.TemporaryDirectory() as runs_tmp, RunLogger(runs_dir=Path(runs_tmp)) as log:
        kas_ctx = KasBuildContext(cfg, log, cfg.kas_yaml, target.overlay_source, extra_overlays=target.extra_overlays)
        try:
            rc = step_kas.run_kas_subcommand(
                kas_ctx,
                step_kas.KasSubcommand(subcommand="dump", extra_args=[], capture_to=output),
            )
        except FileNotFoundError:
            console.print("[red]kas not found[/]; install kas and put it on PATH")
            raise typer.Exit(code=2) from None
    raise typer.Exit(code=rc)
