"""bakar inspect subcommand - deep per-recipe report.

Combines two bitbake calls inside kas-container to produce a structured
report for a single recipe:

1. ``bitbake-layers show-recipes <recipe>`` - the providing layer and version.
2. ``bitbake -e <recipe>`` - the full environment dump, parsed by
   :func:`~bakar.inspect_parse.parse_env_vars` for identity, sources, the
   WORKDIR/S/B/D/T paths, inherits, packages, and dependencies. ``bitbake -e``
   is a superset of ``bitbake-getvar``, so the paths come from this dump rather
   than a separate per-variable getvar call.

With ``--recursive/-r`` a third call (``bitbake -g <recipe>``) adds the
transitive forward dependency listing (the reverse list is not populated).

For an unknown recipe, the command exits non-zero and surfaces the bitbake
error rather than printing an empty report as success.
"""

from __future__ import annotations

import json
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
from bakar.inspect_parse import parse_env_vars, parse_getvar_value
from bakar.observability import RunLogger
from bakar.steps.kas_build import KasBuildContext, ShellCapture, run_shell_capture

# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def _parse_show_recipes(text: str) -> dict[str, str]:
    """Parse ``bitbake-layers show-recipes <recipe>`` output (no -f flag).

    Without -f, show-recipes emits:

        === Available recipes: ===

        <pn>:
          <layer>                          <version>
          <layer2>                         <version2>

    Returns a dict with keys: ``layer`` (first layer listed), ``version``,
    ``recipe_file`` (always empty - read from env FILE variable instead),
    ``bbappends`` (always empty - not emitted by show-recipes).

    All values default to empty string when not found.
    """
    result: dict[str, str] = {"layer": "", "version": "", "recipe_file": "", "bbappends": ""}
    in_recipe_block = False

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("="):
            in_recipe_block = False
            continue
        # Recipe name header: "busybox:"
        if stripped.endswith(":") and not stripped.startswith(" ") and not stripped.startswith("\t"):
            in_recipe_block = True
            continue
        # Layer + version line: "  meta-oe                          1.36.1"
        # Lines inside a recipe block are indented
        if in_recipe_block and line.startswith((" ", "\t")) and stripped:
            parts = stripped.split()
            # No emptiness guard on result["layer"]: the break below ends the
            # loop at the first layer line reached, so the field is always still
            # empty here. Testing it reads as if the loop scanned on for a first
            # hit, which it has not done since the break was added.
            if parts:
                result["layer"] = parts[0]
                result["version"] = parts[1] if len(parts) > 1 else ""
            break  # first layer entry is the preferred provider

    return result


def _parse_getvar_paths(text: str) -> dict[str, str]:
    """Parse WORKDIR/S/B/D/T from the ``bitbake -e`` environment dump.

    The command passes the ``bitbake -e`` output here (it is a superset of
    ``bitbake-getvar``), so no separate getvar call is made.
    """
    return parse_env_vars(text, ["WORKDIR", "S", "B", "D", "T"])


def _parse_inherits(env_text: str) -> list[str]:
    """Extract inherited bbclasses from ``bitbake -e`` output.

    Looks for the ``INHERITED`` variable which bitbake emits as a
    space-separated list of class names.
    """
    vars_ = parse_env_vars(env_text, ["INHERITED"])
    inherited = vars_.get("INHERITED", "")
    return [c.strip() for c in inherited.split() if c.strip()]


def _parse_packages_rdepends(env_text: str) -> list[dict[str, str | list[str]]]:
    """Extract PACKAGES and per-package RDEPENDS from ``bitbake -e`` output.

    Returns a list of dicts with keys ``package`` and ``rdepends`` (list[str]).
    """
    vars_ = parse_env_vars(env_text, ["PACKAGES"])
    packages_str = vars_.get("PACKAGES", "")
    packages = [p.strip() for p in packages_str.split() if p.strip()]

    # Per-package RDEPENDS are emitted as RDEPENDS_<pkg>="..." in older
    # bitbake and as RDEPENDS:<pkg>="..." in newer versions.
    rdepends_names = [f"RDEPENDS_{pkg}" for pkg in packages] + [f"RDEPENDS:{pkg}" for pkg in packages]
    rdepends_vars = parse_env_vars(env_text, rdepends_names)

    result: list[dict[str, str | list[str]]] = []
    for pkg in packages:
        rdeps_str = rdepends_vars.get(f"RDEPENDS_{pkg}", rdepends_vars.get(f"RDEPENDS:{pkg}", ""))
        rdeps = [d.strip() for d in rdeps_str.split() if d.strip()]
        result.append({"package": pkg, "rdepends": rdeps})
    return result


def _parse_recursive_deps(text: str) -> dict[str, list[str]]:
    """Parse ``bitbake -g <recipe>`` pn-buildlist output for transitive deps.

    ``bitbake -g`` writes ``pn-buildlist`` and ``task-depends.dot`` to the
    build dir. When we capture stdout, it contains the recipe list emitted
    to stdout. Returns a dict with ``forward`` and ``reverse`` lists.

    In practice we parse the captured output lines which contain recipe names.
    """
    forward: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and not stripped.startswith("NOTE"):
            forward.append(stripped)
    return {"forward": forward, "reverse": []}


# ---------------------------------------------------------------------------
# Report assembly
# ---------------------------------------------------------------------------


def _assemble_report(
    recipe: str,
    show_recipes_text: str,
    getvar_paths_text: str,
    env_text: str,
    recursive_text: str | None,
) -> dict:
    """Assemble the full inspect report dict from raw bitbake outputs."""
    # Identity
    show_info = _parse_show_recipes(show_recipes_text)
    identity_vars = parse_env_vars(env_text, ["PN", "PV", "PR", "FILE"])
    identity: dict[str, str] = {
        "PN": identity_vars.get("PN", recipe),
        "PV": identity_vars.get("PV", ""),
        "PR": identity_vars.get("PR", ""),
        "layer": show_info["layer"],
        "recipe_file": identity_vars.get("FILE", ""),
        "bbappends": show_info["bbappends"],
    }

    # Sources
    sources_vars = parse_env_vars(env_text, ["SRC_URI", "LICENSE", "LIC_FILES_CHKSUM"])
    sources: dict[str, str] = {
        "SRC_URI": sources_vars.get("SRC_URI", ""),
        "LICENSE": sources_vars.get("LICENSE", ""),
        "LIC_FILES_CHKSUM": sources_vars.get("LIC_FILES_CHKSUM", ""),
    }

    # Paths
    paths = _parse_getvar_paths(getvar_paths_text)

    # Inherits
    inherits = _parse_inherits(env_text)

    # Packages + per-package RDEPENDS
    packages = _parse_packages_rdepends(env_text)

    # Dependencies
    deps_vars = parse_env_vars(env_text, ["DEPENDS", "RDEPENDS"])
    dependencies: dict[str, list[str]] = {
        "DEPENDS": [d.strip() for d in deps_vars.get("DEPENDS", "").split() if d.strip()],
        "RDEPENDS": [d.strip() for d in deps_vars.get("RDEPENDS", "").split() if d.strip()],
    }
    if recursive_text is not None:
        rec = _parse_recursive_deps(recursive_text)
        dependencies["transitive_forward"] = rec["forward"]
        dependencies["transitive_reverse"] = rec["reverse"]

    return {
        "identity": identity,
        "sources": sources,
        "paths": paths,
        "inherits": inherits,
        "packages": packages,
        "dependencies": dependencies,
    }


def _print_report(recipe: str, report: dict, *, output_json: bool) -> None:
    """Print the assembled report to stdout."""
    if output_json:
        typer.echo(json.dumps(report, indent=2))
        return

    identity = report["identity"]
    sources = report["sources"]
    paths = report.get("paths", {})
    inherits = report.get("inherits", [])
    packages = report.get("packages", [])
    dependencies: dict[str, list[str]] = report.get("dependencies", {})

    # Identity
    console.print("[bold]Identity:[/]", highlight=False)
    console.print(f"  PN:          {identity.get('PN', '')}", highlight=False)
    console.print(f"  PV:          {identity.get('PV', '')}", highlight=False)
    console.print(f"  PR:          {identity.get('PR', '')}", highlight=False)
    console.print(f"  layer:       {identity.get('layer', '')}", highlight=False)
    console.print(f"  recipe_file: {identity.get('recipe_file', '')}", highlight=False)
    bbappends = identity.get("bbappends", "")
    if bbappends:
        console.print("  bbappends:", highlight=False)
        for a in bbappends.splitlines():
            console.print(f"    {a}", highlight=False)

    # Sources
    console.print("[bold]Sources:[/]", highlight=False)
    console.print(f"  LICENSE:          {sources.get('LICENSE', '')}", highlight=False)
    console.print(f"  LIC_FILES_CHKSUM: {sources.get('LIC_FILES_CHKSUM', '')}", highlight=False)
    src_uri = sources.get("SRC_URI", "")
    if src_uri:
        console.print("  SRC_URI:", highlight=False)
        for uri in src_uri.split():
            console.print(f"    {uri}", highlight=False)
    else:
        console.print("  SRC_URI: (none)", highlight=False)

    # Paths
    console.print("[bold]Paths:[/]", highlight=False)
    for var in ("WORKDIR", "S", "B", "D", "T"):
        val = paths.get(var, "")
        console.print(f"  {var}: {val}", highlight=False)

    # Inherits
    console.print("[bold]Inherits:[/]", highlight=False)
    if inherits:
        console.print(f"  {' '.join(inherits)}", highlight=False)
    else:
        console.print("  (none)", highlight=False)

    # Packages
    console.print("[bold]Packages:[/]", highlight=False)
    if packages:
        for pkg_info in packages:
            pkg = pkg_info["package"]
            rdeps = pkg_info["rdepends"]
            if rdeps:
                console.print(f"  {pkg}:", highlight=False)
                for rd in rdeps:
                    console.print(f"    {rd}", highlight=False)
            else:
                console.print(f"  {pkg}", highlight=False)
    else:
        console.print("  (none)", highlight=False)

    # Dependencies
    console.print("[bold]Dependencies:[/]", highlight=False)
    depends = dependencies.get("DEPENDS", [])
    rdepends = dependencies.get("RDEPENDS", [])
    console.print("  build (DEPENDS):", highlight=False)
    if depends:
        for dep in depends:
            console.print(f"    {dep}", highlight=False)
    else:
        console.print("    (none)", highlight=False)
    console.print("  runtime (RDEPENDS):", highlight=False)
    if rdepends:
        for dep in rdepends:
            console.print(f"    {dep}", highlight=False)
    else:
        console.print("    (none)", highlight=False)

    if "transitive_forward" in dependencies:
        console.print("  transitive forward deps:", highlight=False)
        for dep in dependencies["transitive_forward"]:
            console.print(f"    {dep}", highlight=False)
    if "transitive_reverse" in dependencies:
        console.print("  transitive reverse deps:", highlight=False)
        for dep in dependencies["transitive_reverse"]:
            console.print(f"    {dep}", highlight=False)


# ---------------------------------------------------------------------------
# Command
# ---------------------------------------------------------------------------


@app.command("inspect")
def inspect(
    recipe: Annotated[
        str,
        typer.Argument(help="Recipe name to inspect (e.g. busybox, core-image-minimal)."),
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
    output_json: Annotated[
        bool,
        typer.Option("--json", help="Emit the report as a JSON document"),
    ] = False,
    recursive: Annotated[
        bool,
        typer.Option("--recursive", "-r", help="Include transitive forward and reverse dependencies"),
    ] = False,
    on: Annotated[
        str | None,
        typer.Option(
            "--on",
            help="Run the inspection on this host (ssh alias or user@ip) in the release workspace the kas file "
            "maps to there. Needs a meta-avocado machine kas file; prints the host's output.",
        ),
    ] = None,
) -> None:
    """Print a deep per-recipe inspection report.

    Combines two bitbake calls inside kas-container:

    \b
    1. bitbake-layers show-recipes <recipe>  (Identity: layer, version)
    2. bitbake -e <recipe>  (Identity FILE, Sources, Paths, Inherits, Packages, Dependencies)

    With ``--recursive/-r`` a third call (``bitbake -g <recipe>``) adds the
    transitive forward dependency listing.

    Exits non-zero when the recipe is unknown, surfacing the bitbake error
    rather than printing an empty report.
    """
    if on is not None:
        _inspect_on(on, kas_yaml, workspace)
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

    # inspect is not a build: an ephemeral run dir keeps it from leaving a bogus
    # build/runs/<ts>/ entry that `report`/`triage` would surface.
    with tempfile.TemporaryDirectory() as runs_tmp, RunLogger(runs_dir=Path(runs_tmp)) as log:
        kas_ctx = KasBuildContext(
            cfg, log, cfg.kas_yaml, overlay_source, extra_overlays=_combine_overlays_with_tuning([], cfg)
        )

        # --- Step 1: layer, recipe file, bbappends ---
        show_recipes_out = log.run_dir / "inspect-show-recipes.log"
        rc_show = run_shell_capture(
            kas_ctx,
            f"bitbake-layers show-recipes {shlex.quote(recipe)}",
            ShellCapture(stdout_path=show_recipes_out, step="inspect_show_recipes"),
        )
        show_recipes_text = show_recipes_out.read_text(errors="replace") if show_recipes_out.exists() else ""

        if rc_show != 0:
            console.print(
                f"[red]bitbake-layers show-recipes failed for recipe '{recipe}' (exit {rc_show}).[/]\n"
                f"{show_recipes_text}"
            )
            raise typer.Exit(code=rc_show)

        # --- Step 2: full environment dump (also provides WORKDIR/S/B/D/T paths) ---
        # bitbake -e is a superset of bitbake-getvar; paths are extracted from the
        # same dump rather than making a separate bitbake-getvar call that would
        # require one call per variable (bitbake-getvar takes exactly one positional).
        env_out = log.run_dir / "inspect-env.log"
        rc_env = run_shell_capture(
            kas_ctx,
            f"bitbake -e {shlex.quote(recipe)}",
            ShellCapture(stdout_path=env_out, step="inspect_env"),
        )
        env_text = env_out.read_text(errors="replace") if env_out.exists() else ""

        if rc_env != 0:
            console.print(f"[red]bitbake -e {recipe} failed (exit {rc_env}).[/]\n{env_text}")
            raise typer.Exit(code=rc_env)
        # --- Step 4 (optional): transitive deps ---
        # ``bitbake -g`` writes pn-buildlist to ${TOPDIR}; its stdout is bitbake
        # log noise, so read the artifact file rather than the captured stdout
        # (mirrors the graph subcommand).
        recursive_text: str | None = None
        if recursive:
            topdir_out = log.run_dir / "inspect-topdir.log"
            rc_topdir = run_shell_capture(
                kas_ctx,
                f"bitbake-getvar -r {shlex.quote(recipe)} TOPDIR",
                ShellCapture(stdout_path=topdir_out, step="inspect_topdir"),
            )
            topdir_text = topdir_out.read_text(errors="replace") if topdir_out.exists() else ""
            if rc_topdir != 0:
                console.print(f"[red]bitbake-getvar TOPDIR failed for recipe '{recipe}' (exit {rc_topdir}).[/]")
                if topdir_text.strip():
                    console.print(topdir_text)
                raise typer.Exit(code=rc_topdir)

            topdir = parse_getvar_value(topdir_text, "TOPDIR").strip()
            if not topdir or "\n" in topdir:
                console.print(f"[red]could not resolve TOPDIR for recipe '{recipe}'.[/]")
                if topdir_text.strip():
                    console.print(topdir_text)
                raise typer.Exit(code=1)

            recursive_out = log.run_dir / "inspect-recursive.log"
            rc_rec = run_shell_capture(
                kas_ctx,
                f"bitbake -g {shlex.quote(recipe)}",
                ShellCapture(stdout_path=recursive_out, step="inspect_recursive"),
            )
            recursive_gen_text = recursive_out.read_text(errors="replace") if recursive_out.exists() else ""
            if rc_rec != 0:
                console.print(f"[red]bitbake -g {recipe} failed (exit {rc_rec}).[/]\n{recursive_gen_text}")
                raise typer.Exit(code=rc_rec)

            buildlist_out = log.run_dir / "inspect-pn-buildlist.log"
            rc_buildlist = run_shell_capture(
                kas_ctx,
                f"cat {shlex.quote(topdir)}/pn-buildlist",
                ShellCapture(stdout_path=buildlist_out, step="inspect_pn_buildlist"),
            )
            recursive_text = buildlist_out.read_text(errors="replace") if buildlist_out.exists() else ""
            if rc_buildlist != 0:
                console.print(f"[red]could not read {topdir}/pn-buildlist (exit {rc_buildlist}).[/]\n{recursive_text}")
                raise typer.Exit(code=rc_buildlist)

    report = _assemble_report(recipe, show_recipes_text, env_text, env_text, recursive_text)
    _print_report(recipe, report, output_json=output_json)


def _inspect_on(host: str, kas_yaml: Path | None, workspace: Path | None) -> NoReturn:
    """Run the inspection on ``host`` and exit with its status; refusals exit 2 before anything is sent.

    The ladder lives in :mod:`bakar.commands._query_on`; ``dispatch_query``
    strips ``--on`` from the argv the host runs.
    """
    import sys

    from bakar.commands._query_on import refuse_query_on, run_delivered_query

    refusal = refuse_query_on(host, kas_yaml, workspace, "bakar inspect RECIPE KAS --on HOST")
    if refusal is not None:
        console.print(f"[red]{escape(refusal)}[/]")
        raise typer.Exit(code=2)
    assert kas_yaml is not None  # refuse_query_on returns a refusal for None
    raise typer.Exit(code=run_delivered_query(host, kas_yaml, sys.argv[1:]))
