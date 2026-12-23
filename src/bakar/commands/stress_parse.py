"""bakar stress-parse subcommand - bitbake parser fork-race stress test."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape
from rich.table import Table
from rich.text import Text

import bakar.commands._app as _state
from bakar.bsp_detect import machine_from_yaml
from bakar.commands._app import app, console
from bakar.commands._helpers import (
    WorkspaceOption,
    _combine_overlays_with_tuning,
    _dispatch_bsp,
    _dispatch_from_yaml,
    _overlay_for,
    _resolve_workspace,
    resolve_global_config,
    split_kas_yaml_arg,
)
from bakar.commands._tree_removal import _print_gate_refusal, _refuse_if_build_live
from bakar.config import BSPSpec, ResolveRequest
from bakar.fmt import neutralize
from bakar.observability import RunLogger
from bakar.steps import bitbake_override as step_override
from bakar.steps import kas_yaml as step_yaml
from bakar.steps import stress_parse as step_stress_parse


@dataclass(frozen=True, kw_only=True)
class _StressParseCtx:
    """The eleven ``stress-parse`` CLI parameters, packed for :func:`_stress_parse_impl`.

    Typer cannot bind a dataclass-annotated parameter, so the command keeps
    its eleven annotated parameters and packs them here in its body. Field
    names match the parameter names one-for-one; a transposition is caught by
    ``test_stress_parse_ctx_carries_every_flag_unchanged``.
    """

    kas_yaml: str | None
    runs: int
    target: str
    parse_threads: int | None
    machine: str | None
    image: str | None
    manifest: str | None
    branch: str | None
    workspace: Path | None
    label: str | None
    python: Path | None


@app.command("stress-parse")
def stress_parse(
    kas_yaml: Annotated[
        str | None,
        typer.Argument(
            help="Optional kas YAML (BYO form) for BYO/generic workspaces with no "
            "manifest to dispatch from. Colon-separated overlays are supported: "
            "main.yml:overlay.yml.",
        ),
    ] = None,
    runs: Annotated[
        int,
        typer.Option("--runs", "-n", help="Number of bitbake -p iterations to run."),
    ] = 10,
    target: Annotated[
        str,
        typer.Option(
            "--target",
            help="bitbake parse target. Default 'world' parses every recipe in the layer graph.",
        ),
    ] = "world",
    parse_threads: Annotated[
        int | None,
        typer.Option(
            "--parse-threads",
            help="Override BB_NUMBER_PARSE_THREADS for each iteration. "
            "Use 1 to confirm the serial baseline; raise above nproc to amplify the race.",
        ),
    ] = None,
    machine: Annotated[str | None, typer.Option("--machine", "-m")] = None,
    image: Annotated[str | None, typer.Option("--image", "-i")] = None,
    manifest: Annotated[
        str | None,
        typer.Option("--manifest", "-f", help="Manifest filename used to dispatch BSP family."),
    ] = None,
    branch: Annotated[
        str | None,
        typer.Option("--branch", "-b", help="Branch override; inferred from manifest when omitted."),
    ] = None,
    workspace: WorkspaceOption = None,
    label: Annotated[
        str | None,
        typer.Option(
            "--label",
            help="Free-form tag persisted into summary.json for cross-run aggregation. "
            "Used by the patch-ablation matrix and CPython version sweep to group runs.",
        ),
    ] = None,
    python: Annotated[
        Path | None,
        typer.Option(
            "--python",
            help="Override which Python bitbake re-execs into. Sets BB_PYTHON3 and "
            "leads PATH with the interpreter's bin dir, so stress-parse can validate "
            "a locally-built CPython (e.g. one carrying an obmalloc fork-"
            "safety patch) without reinstalling bakar under that interpreter. Pass "
            "the absolute path to a python binary; defaults to bakar's own interpreter.",
        ),
    ] = None,
) -> None:
    """Stress-test the bitbake parser fork-race fix with N parse-only iterations.

    Loops `bitbake -p <target>` directly on the host with host kas and
    scans each iteration's output
    for the canonical fork-race signatures. Writes per-iteration logs
    and a `summary.json` under
    `<bsp>/build/runs/<run-id>/stress-parse/`. Exits non-zero if any
    iteration tripped a signature.

    Two forms, mirroring `bakar build`: manifest-driven (`--manifest`)
    for NXP/TI workspaces, or BYO (a positional kas YAML) for generic
    workspaces with no manifest to dispatch from - e.g. `bakar
    stress-parse meta-avocado/kas/machine/qemux86-64.yml`. The two forms
    are mutually exclusive: passing both exits non-zero.

    Assumes the workspace is already synced (run `bakar build` once
    first); applies the bitbake override (skipped in BYO generic mode)
    and regenerates the kas YAML (skipped in BYO mode - the user's YAML
    is already the source) before looping. Skips the doctor pre-flight -
    the user opts into stress-parse explicitly.
    """
    _stress_parse_impl(
        _StressParseCtx(
            kas_yaml=kas_yaml,
            runs=runs,
            target=target,
            parse_threads=parse_threads,
            machine=machine,
            image=image,
            manifest=manifest,
            branch=branch,
            workspace=workspace,
            label=label,
            python=python,
        )
    )


def _stress_parse_impl(ctx: _StressParseCtx) -> None:
    """Run the stress-parse loop described by ``ctx``.

    Split out of :func:`stress_parse` so the command holds only its eleven
    annotated Typer parameters. Kept in this module because the tests patch
    ``step_override``, ``step_kas`` and ``step_stress_parse`` as bare names
    here.
    """
    kas_yaml = ctx.kas_yaml
    runs = ctx.runs
    target = ctx.target
    parse_threads = ctx.parse_threads
    machine = ctx.machine
    image = ctx.image
    manifest = ctx.manifest
    branch = ctx.branch
    workspace = ctx.workspace
    label = ctx.label
    python = ctx.python

    if runs < 1:
        console.print("[red]--runs must be >= 1[/]")
        raise typer.Exit(code=2)

    python_executable: Path | None = None
    if python is not None:
        python_executable = python.expanduser().resolve()
        if not python_executable.is_file() or not os.access(python_executable, os.X_OK):
            console.print(f"[red]--python: not an executable file: {python_executable}[/]")
            raise typer.Exit(code=2)

    byo_form = kas_yaml is not None
    if byo_form and manifest is not None:
        console.print("[red]choose either a positional kas YAML or --manifest, not both[/]")
        raise typer.Exit(code=2)

    main_yaml, user_extras = split_kas_yaml_arg(kas_yaml if byo_form else None)

    if main_yaml is not None:
        family, bsp = _dispatch_from_yaml(main_yaml)
    else:
        family, bsp = _dispatch_bsp(manifest)

    # BYO kas YAMLs carry the real MACHINE; without an explicit --machine the
    # family default ("generic") would otherwise land the artifacts path on a
    # nonexistent deploy/images/generic dir.
    if main_yaml is not None and machine is None:
        machine = machine_from_yaml(main_yaml)

    ws = _resolve_workspace(workspace, kas_yaml=main_yaml, family=family)
    cfg = resolve_global_config(
        ResolveRequest(
            workspace=ws,
            bsp_family=family,
            spec=BSPSpec(machine=machine, image=image, manifest=manifest, repo_branch=branch),
            kas_yaml=main_yaml,
            user_config=_state._USER_CONFIG,
        )
    )
    overlay_source = _overlay_for(bsp)
    extra_overlays = _combine_overlays_with_tuning(user_extras, cfg)

    label_bit = f"BYO {kas_yaml}" if byo_form else f"{cfg.machine} / {cfg.image}"
    console.print(
        f"[bold]::[/] bakar stress-parse \\[{escape(family)}] {escape(label_bit)} "
        f"target={target} runs={runs}"
        + (f" parse-threads={parse_threads}" if parse_threads is not None else "")
        + (f" label={label!r}" if label else "")
        + (f" python={python_executable}" if python_executable is not None else "")
    )

    # Each iteration wipes the parse caches (including bb_persist_data.sqlite3's
    # directory); a build holding this TOPDIR would lose them, so refuse once up
    # front, before the override, the YAML regeneration and the first iteration.
    _refuse_if_build_live(cfg, action="wipe the parse caches", doing="wiping the parse caches")

    cfg.runs_dir.mkdir(parents=True, exist_ok=True)
    try:
        with RunLogger(runs_dir=cfg.runs_dir) as log:
            if family == "generic":
                log.step_skip("bitbake_override", reason="generic mode")
            else:
                step_override.apply(cfg, log)
            if not byo_form and bsp is not None:
                step_yaml.regenerate_yaml(cfg, log, bsp=bsp)
            summary = step_stress_parse.run(
                ctx=step_stress_parse.StressParseContext(
                    cfg=cfg,
                    log=log,
                    overlay_source=overlay_source,
                    extra_overlays=extra_overlays,
                    runs=runs,
                    target=target,
                    parse_threads=parse_threads,
                    label=label,
                    python_executable=python_executable,
                )
            )
            if summary["failed"] > 0:
                log.exit_status = 1
    except step_stress_parse.BuildLiveError as exc:
        # A build appeared between iterations. The step already ran the gate
        # (marker re-read included); print its verdict, not a second run's.
        # The logger has already recorded run_error on the way out of the with block.
        if exc.verdict is not None:
            _print_gate_refusal(exc.verdict, "wipe the parse caches")
        else:
            console.print(f"[red]refusing to wipe the parse caches: {escape(neutralize(exc))}[/]")
        raise typer.Exit(code=1) from None

    table = Table(title=f"stress-parse summary ({family})", show_edge=False)
    table.add_column("metric", no_wrap=True)
    table.add_column("value")
    table.add_row("runs", str(summary["runs"]))
    table.add_row("passed", f"[green]{summary['passed']}[/]")
    fail_colour = "red" if summary["failed"] else "dim"
    table.add_row("failed", f"[{fail_colour}]{summary['failed']}[/]")
    if summary["elapsed_seconds"]:
        avg = sum(summary["elapsed_seconds"]) / len(summary["elapsed_seconds"])
        table.add_row("avg seconds", f"{avg:.1f}")
    if summary["override"]:
        ov = summary["override"]
        table.add_row(
            "override",
            f"{ov.get('state')} branch={ov.get('branch')} sha={ov.get('sha')}",
        )
    console.print(table)

    if summary["failed"] > 0:
        for sig in summary["failure_signatures"][:10]:
            # Text, not markup: a regex pattern such as ``Parser-\d+\[\d+\]`` loses a
            # backslash through rich.markup.escape, so it must not be parsed at all.
            console.print(Text.assemble((f"run {sig['run']}", "red"), f" [{sig['pattern']}] {sig['match']}"))
        if len(summary["failure_signatures"]) > 10:
            console.print(f"[dim]... {len(summary['failure_signatures']) - 10} more matches truncated[/]")
        raise typer.Exit(code=1)
