"""bakar diffsigs subcommand - why did this task rebuild?

Runs ``bitbake -S printdiff <recipe>`` inside kas-container to generate
sigdata, then ``bitbake-diffsigs -t <recipe> <task>`` to render the
per-variable old-vs-new differences. Requires a prior build so the
reference sigdata files exist.
"""

from __future__ import annotations

import re
import shlex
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
)
from bakar.config import BSPSpec, ResolveRequest
from bakar.observability import RunLogger
from bakar.sigdiff_parse import _extract_dep_diff, _recipe_from_task
from bakar.steps.kas_build import KasBuildContext, ShellCapture, run_shell_capture

# ---------------------------------------------------------------------------
# Output parsing helpers
# ---------------------------------------------------------------------------

# Lines of a failed capture echoed to the terminal: the capture dies with the ephemeral run directory.
_FAILED_CAPTURE_TAIL_LINES = 50

_KAS_LOG_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} - (?:INFO|WARNING|ERROR)\s+-")
_CHAIN_RE = re.compile(r"^(\s*)Hash for task dependency (\S+) changed")
_CAUSE_RE = re.compile(r"Dependency on (variable|function) (\S+) was (added|removed|changed)")
_BASEHASH_RE = re.compile(r"basehash changed from")


def _strip_kas_preamble(lines: list[str]) -> list[str]:
    """Drop kas-container startup log lines (timestamp + level prefix)."""
    return [line for line in lines if not _KAS_LOG_RE.match(line)]


def _render_diffsigs(text: str) -> None:
    """Parse and render bitbake-diffsigs output: root cause, chain, dep diff."""
    lines = text.splitlines()
    clean = _strip_kas_preamble(lines)

    # -- Causal chain (ordered by indentation depth, shallowest first) --
    chain: list[tuple[int, str]] = []
    for line in clean:
        m = _CHAIN_RE.match(line)
        if m:
            chain.append((len(m.group(1)), m.group(2)))
    chain.sort(key=lambda x: x[0])

    # -- Root cause: all "Dependency on variable/function X was ..." lines --
    causes: list[str] = []
    for line in clean:
        m = _CAUSE_RE.search(line)
        if m:
            causes.append(line.strip())

    # -- basehash change present? --
    basehash_changed = any(_BASEHASH_RE.search(line) for line in clean)

    # -- Dep-list diff --
    added, removed = _extract_dep_diff(clean)

    # -- Render --

    # 1. Root cause with count when multiple
    if causes:
        label = "Root cause" if len(causes) == 1 else f"Root causes ({len(causes)})"
        console.print(f"[bold yellow]{label}:[/]", highlight=False)
        for c in causes:
            console.print(f"  {c}", highlight=False)
        if basehash_changed and (added or removed):
            console.print(
                "  [dim](basehash changed because the dep list changed above)[/dim]",
                highlight=False,
            )
        elif basehash_changed:
            console.print(
                "  [dim](basehash changed independently - task function or referenced code changed)[/dim]",
                highlight=False,
            )
        console.print()

    # 2. Chain with depth and cross-recipe boundary note
    if chain:
        depth = len(chain)
        depth_note = f"{depth} level{'s' if depth != 1 else ''} deep"
        requested_recipe = _recipe_from_task(chain[0][1])
        root_recipe = _recipe_from_task(chain[-1][1])
        cross_note = ""
        if depth > 1 and root_recipe != requested_recipe:
            cross_note = f"  [dim]cross-recipe: {root_recipe} → {requested_recipe}[/dim]"

        console.print(f"[bold]Rebuild chain[/]  ({depth_note}){cross_note}:", highlight=False)
        for i, (_, task_name) in enumerate(chain):
            if i == 0:
                console.print(f"  {task_name}  [dim]← requested[/dim]", highlight=False)
            elif i == depth - 1:
                console.print(f"  {'  ' * i}↳ {task_name}  [bold yellow]← root cause[/bold yellow]", highlight=False)
            else:
                console.print(f"  {'  ' * i}↳ {task_name}", highlight=False)
        console.print()

    # 3. Dep-list diff with count summary
    if added or removed:
        parts = []
        if added:
            parts.append(f"[green]{len(added)} added[/green]")
        if removed:
            parts.append(f"[red]{len(removed)} removed[/red]")
        summary = ", ".join(parts)
        console.print(f"[bold]Dependency list diff[/]  ({summary}):", highlight=False)
        for a in added:
            console.print(f"  [green]+ {a}[/green]", highlight=False)
        for r in removed:
            console.print(f"  [red]- {r}[/red]", highlight=False)
        console.print()

    if not causes and not chain:
        # Fallback: no structure found, print the kas-stripped text
        console.print("\n".join(clean), highlight=False)


@app.command("diffsigs")
def diffsigs(
    recipe: Annotated[
        str,
        typer.Argument(help="Recipe name to inspect (e.g. busybox, core-image-minimal)."),
    ],
    task: Annotated[
        str,
        typer.Argument(help="Task name to inspect (e.g. do_compile, do_fetch)."),
    ],
    kas_yaml: Annotated[
        Path | None,
        typer.Argument(
            exists=False,
            help="Optional kas YAML (BYO/bbsetup); resolves the workspace next to it.",
        ),
    ] = None,
    manifest: Annotated[
        str | None,
        typer.Option("--manifest", "-f", help="Manifest filename used to dispatch BSP family"),
    ] = None,
    machine: Annotated[
        str | None,
        typer.Option("--machine", "-m", help="Override the target machine"),
    ] = None,
    workspace: WorkspaceOption = None,
    raw: Annotated[
        bool,
        typer.Option("--raw", help="Print the full unprocessed bitbake-diffsigs output including kas startup lines"),
    ] = False,
    on: Annotated[
        str | None,
        typer.Option(
            "--on",
            help="Run diffsigs on this host (ssh alias or user@ip) in the release workspace the kas file "
            "maps to there. Needs a meta-avocado machine kas file; prints the host's output.",
        ),
    ] = None,
) -> None:
    """Show why a task missed sstate and rebuilt.

    Runs ``bitbake -S printdiff <recipe>`` to generate sigdata, then
    ``bitbake-diffsigs -t <recipe> <task>`` to render per-variable
    old-vs-new differences. Requires a prior build so the reference
    sigdata files exist.

    When no prior sigdata is found, exits non-zero with a clear message
    rather than printing an empty diff.
    """
    if on is not None:
        _diffsigs_on(on, kas_yaml, workspace)
    family, bsp, kas_yaml, manifest = _normalize_dispatch(kas_yaml, manifest)
    ws = _resolve_workspace(workspace, kas_yaml=kas_yaml, family=family)
    cfg = resolve_global_config(
        ResolveRequest(
            workspace=ws,
            bsp_family=family,
            spec=BSPSpec(manifest=manifest, machine=machine),
            kas_yaml=kas_yaml,
            user_config=_state._USER_CONFIG,
        )
    )
    overlay_source = _overlay_for(bsp)

    # diffsigs is not a build: an ephemeral run dir keeps it from leaving a bogus
    # build/runs/<ts>/ entry that `report`/`triage` would surface.
    with tempfile.TemporaryDirectory() as runs_tmp, RunLogger(runs_dir=Path(runs_tmp)) as log:
        kas_ctx = KasBuildContext(
            cfg, log, cfg.kas_yaml, overlay_source, extra_overlays=_combine_overlays_with_tuning([], cfg)
        )

        # Step 1: generate sigdata by running bitbake with the printdiff signature handler.
        printdiff_out = log.run_dir / "diffsigs-printdiff.log"
        rc_printdiff = run_shell_capture(
            kas_ctx,
            f"bitbake -S printdiff {shlex.quote(recipe)}",
            ShellCapture(stdout_path=printdiff_out, step="diffsigs_printdiff"),
        )
        if rc_printdiff != 0:
            console.print(
                f"[red]bitbake -S printdiff {recipe} failed (exit {rc_printdiff}).[/]\n"
                "Check that the workspace is synced and the recipe name is correct."
            )
            # The capture is removed with the ephemeral run directory, so its text is the only record.
            printdiff_text = printdiff_out.read_text(errors="replace") if printdiff_out.exists() else ""
            if printdiff_text.strip():
                console.print(
                    "\n".join(printdiff_text.splitlines()[-_FAILED_CAPTURE_TAIL_LINES:]), markup=False, highlight=False
                )
            raise typer.Exit(code=rc_printdiff)

        # Step 2: render the per-variable differences between sigdata files.
        diffsigs_out = log.run_dir / "diffsigs-render.log"
        rc_diffsigs = run_shell_capture(
            kas_ctx,
            f"bitbake-diffsigs -t {shlex.quote(recipe)} {shlex.quote(task)}",
            ShellCapture(stdout_path=diffsigs_out, step="diffsigs_render"),
        )

        if rc_diffsigs != 0:
            # Distinguish missing-sigdata from other errors by inspecting output.
            err_text = diffsigs_out.read_text(errors="replace") if diffsigs_out.exists() else ""
            missing_sigdata = "No such file" in err_text or not err_text.strip()
            if missing_sigdata:
                console.print(
                    f"[red]Required sigdata for {recipe}:{task} does not exist.[/]\n"
                    "Run a build first so bitbake writes the reference sigdata stamps,\n"
                    "then re-run: bakar diffsigs"
                )
            else:
                console.print(f"[red]bitbake-diffsigs failed (exit {rc_diffsigs}).[/]\n{err_text}")
            raise typer.Exit(code=rc_diffsigs)

        diff_text = diffsigs_out.read_text(errors="replace") if diffsigs_out.exists() else ""
        console.print(f"[bold]diffsigs:[/] {recipe} {task}\n")
        if raw:
            console.print(diff_text, highlight=False)
        else:
            _render_diffsigs(diff_text)


def _diffsigs_on(host: str, kas_yaml: Path | None, workspace: Path | None) -> NoReturn:
    """Run diffsigs on ``host`` and exit with its status; refusals exit 2 before anything is sent.

    The ladder lives in :mod:`bakar.commands._query_on`; ``dispatch_query``
    strips ``--on`` from the argv the host runs.
    """
    import sys

    from bakar.commands._query_on import refuse_query_on, run_delivered_query

    refusal = refuse_query_on(host, kas_yaml, workspace, "bakar diffsigs RECIPE TASK KAS --on HOST")
    if refusal is not None:
        console.print(f"[red]{escape(refusal)}[/]")
        raise typer.Exit(code=2)
    assert kas_yaml is not None  # refuse_query_on returns a refusal for None
    raise typer.Exit(code=run_delivered_query(host, kas_yaml, sys.argv[1:]))
