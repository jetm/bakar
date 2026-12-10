"""bakar layers sub-app - display synced layer git state and per-layer details."""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path
from typing import Annotated

import typer

import bakar.commands._app as _state
from bakar.commands._app import app, console
from bakar.commands._helpers import (
    WorkspaceOption,
    _combine_overlays_with_tuning,
    _normalize_dispatch,
    _overlay_for,
    _print_layer_hashes,
    _resolve_workspace,
    failed_capture_tail,
    normalize_stack_dispatch,
    resolve_global_config,
)
from bakar.config import BSPSpec, ResolveRequest
from bakar.inspect_parse import parse_env_vars, parse_layer_conf
from bakar.kas import parse_bblayers
from bakar.layers import _parse_bbsetup_layer_repos, collect_layer_hashes
from bakar.observability import RunLogger
from bakar.steps import kas_build as step_kas
from bakar.steps.kas_build import KasBuildContext

# ---------------------------------------------------------------------------
# Sub-app
# ---------------------------------------------------------------------------

layers_app = typer.Typer(
    name="layers",
    help="Display synced layer git state and per-layer details.",
    no_args_is_help=False,
    invoke_without_command=True,
)

app.add_typer(layers_app, name="layers")

# ---------------------------------------------------------------------------
# Shared option helpers (avoids B008 by wrapping in lambdas or using defaults
# on the Annotated type - kept as type aliases here for readability)
# ---------------------------------------------------------------------------


def _common_options(
    kas_yaml: str | None,
    manifest: str | None,
    workspace: Path | None,
) -> tuple:
    """Validate mutual-exclusion, split the kas stack, and resolve (family, bsp, ws, cfg, extras)."""
    stack = normalize_stack_dispatch(kas_yaml, manifest)
    ws = _resolve_workspace(workspace, kas_yaml=stack.kas_yaml, family=stack.family)
    cfg = resolve_global_config(
        ResolveRequest(
            workspace=ws,
            bsp_family=stack.family,
            spec=BSPSpec(manifest=stack.manifest),
            kas_yaml=stack.kas_yaml,
            user_config=_state._USER_CONFIG,
        )
    )
    return stack.family, stack.bsp, ws, cfg, stack.extras


# ---------------------------------------------------------------------------
# Bare ``bakar layers`` - preserved git-hash + branch listing
# ---------------------------------------------------------------------------


@layers_app.callback(invoke_without_command=True)
def layers(
    ctx: typer.Context,
    manifest: Annotated[
        str | None,
        typer.Option("--manifest", "-f", help="Manifest filename used to dispatch BSP family"),
    ] = None,
    workspace: WorkspaceOption = None,
) -> None:
    """Print each synced layer's repo name, git short-hash, and branch.

    Read-only: collects layer git state once and never triggers a build,
    sync, or any workspace write.
    """
    if ctx.invoked_subcommand is not None:
        # A sub-verb was given (inspect / status) - let the subcommand run.
        return

    family, _bsp, _kas_yaml, manifest = _normalize_dispatch(None, manifest)
    ws = _resolve_workspace(workspace, kas_yaml=_kas_yaml, family=family)
    cfg = resolve_global_config(
        ResolveRequest(
            workspace=ws,
            bsp_family=family,
            spec=BSPSpec(manifest=manifest),
            kas_yaml=_kas_yaml,
            user_config=_state._USER_CONFIG,
        )
    )

    hashes = collect_layer_hashes(cfg)
    if not hashes:
        console.print("no layers yet; run `bakar build` or `bakar sync` first")
        raise typer.Exit(code=0)

    _print_layer_hashes(cfg, hashes=hashes)


# ---------------------------------------------------------------------------
# ``bakar layers inspect`` - per-layer report
# ---------------------------------------------------------------------------


@layers_app.command("inspect")
def layers_inspect(
    kas_yaml: Annotated[
        str | None,
        typer.Argument(
            help="Optional kas YAML (BYO); supports colon-overlay syntax: machine.yml:overlay.yml; "
            "resolves the workspace next to it.",
        ),
    ] = None,
    manifest: Annotated[
        str | None,
        typer.Option("--manifest", "-f", help="Manifest filename used to dispatch BSP family"),
    ] = None,
    workspace: WorkspaceOption = None,
    output_json: Annotated[
        bool,
        typer.Option("--json", help="Emit JSON instead of human-readable text"),
    ] = False,
    on: Annotated[
        str | None,
        typer.Option(
            "--on",
            help="Run this on a host (ssh alias or user@ip) in the release workspace the kas file "
            "maps to there. Needs a meta-avocado machine kas file; prints the host's output.",
        ),
    ] = None,
) -> None:
    """Print a per-layer report: name, path, priority, compat releases, version.

    Reads layer.conf from the local workspace to extract BBFILE_PRIORITY,
    LAYERSERIES_COMPAT, and LAYERVERSION, then runs ``bitbake-layers
    show-layers`` inside kas-container for the canonical priority and
    what each layer provides.

    Container-backed: requires a synced workspace.
    """
    if on is not None:
        from bakar.commands._query_on import run_query_on

        run_query_on(
            on,
            name="layers inspect",
            usage="bakar layers inspect KAS --on HOST",
            kas_yaml=kas_yaml,
            manifest=manifest,
            workspace=workspace,
        )
    _family, bsp, _ws, cfg, extras = _common_options(kas_yaml, manifest, workspace)

    overlay_source = _overlay_for(bsp)

    # Build the per-layer data from local layer.conf files
    # bblayers.conf lists paths like /work/sources/<repo>/meta-<layer>
    # or ${TOPDIR}/../layers/<repo>/<layer>. We parse them to find layer.conf.
    layer_records: list[dict] = []

    # Collect layer paths from bblayers.conf
    layer_paths = _collect_bblayer_paths(cfg)

    for layer_name, layer_path in layer_paths:
        conf_path = layer_path / "conf" / "layer.conf"
        conf_data: dict = {}
        if conf_path.is_file():
            try:
                conf_data = parse_layer_conf(conf_path.read_text())
            except OSError:
                pass

        record: dict = {
            "name": layer_name,
            "path": str(layer_path),
            "priority": conf_data.get("BBFILE_PRIORITY", ""),
            "compat": conf_data.get("LAYERSERIES_COMPAT", ""),
            "version": conf_data.get("LAYERVERSION", ""),
            "provides": _detect_provides(layer_path),
        }
        layer_records.append(record)

    # Run bitbake-layers show-layers inside the container for authoritative data
    # A failed capture still shows the local report, then ends with its status.
    capture_rc = 0
    # inspect is not a build: an ephemeral run dir (capture file included) keeps it
    # from leaving a run entry that `report`/`triage` would surface.
    with tempfile.TemporaryDirectory() as runs_tmp, RunLogger(runs_dir=Path(runs_tmp)) as log:
        kas_ctx = KasBuildContext(
            cfg, log, cfg.kas_yaml, overlay_source, extra_overlays=_combine_overlays_with_tuning(extras, cfg)
        )
        capture_path = Path(runs_tmp) / "layers_inspect.txt"
        rc = step_kas.run_shell_capture(
            kas_ctx,
            "bitbake-layers show-layers",
            step_kas.ShellCapture(stdout_path=capture_path, step="layers_inspect"),
        )
        if rc == 0 and capture_path.is_file():
            _merge_show_layers(capture_path.read_text(), layer_records)
        elif rc != 0:
            _echo_failed_capture("bitbake-layers show-layers", rc, capture_path)
            capture_rc = rc

    # distro_codename is intentionally "" here: inspect runs without a container
    # call so DISTRO_CODENAME is not available. _check_compat_mismatch returns []
    # on an empty codename (graceful skip). Wire the real codename when inspect
    # gains access to bitbake-getvar output.
    cross_validation_warnings = (
        _check_compat_mismatch(layer_records, "")
        + _check_duplicate_priority(layer_records)
        + _check_orphan_bbappend(layer_paths)
    )

    if output_json:
        out: dict = {"layers": layer_records, "cross_validation_warnings": cross_validation_warnings}
        typer.echo(json.dumps(out, indent=2))
        if capture_rc:
            raise typer.Exit(code=capture_rc)
        return

    if not layer_records:
        console.print("no layers found; run `bakar build` or `bakar sync` first")
        raise typer.Exit(code=capture_rc)

    for rec in layer_records:
        console.print(f"[bold]{rec['name']}[/]")
        if rec["path"]:
            console.print(f"  path:     {rec['path']}", highlight=False)
        if rec["priority"]:
            console.print(f"  priority: {rec['priority']}", highlight=False)
        if rec["compat"]:
            console.print(f"  compat:   {rec['compat']}", highlight=False)
        if rec["version"]:
            console.print(f"  version:  {rec['version']}", highlight=False)
        if rec.get("provides"):
            console.print(f"  provides: {rec['provides']}", highlight=False)
        console.print()

    for w in cross_validation_warnings:
        console.print(f"[yellow]WARN[/] {w}")

    if capture_rc:
        raise typer.Exit(code=capture_rc)


# ---------------------------------------------------------------------------
# ``bakar layers status`` - project-level summary
# ---------------------------------------------------------------------------

_STATUS_VARS = [
    "MACHINE",
    "DISTRO",
    "DISTRO_CODENAME",
    "BB_NUMBER_THREADS",
    "PARALLEL_MAKE",
    "SOURCE_MIRROR_URL",
    "SSTATE_MIRRORS",
    "BB_HASHSERV",
]


@layers_app.command("status")
def layers_status(
    kas_yaml: Annotated[
        str | None,
        typer.Argument(
            help="Optional kas YAML (BYO); supports colon-overlay syntax: machine.yml:overlay.yml; "
            "resolves the workspace next to it.",
        ),
    ] = None,
    manifest: Annotated[
        str | None,
        typer.Option("--manifest", "-f", help="Manifest filename used to dispatch BSP family"),
    ] = None,
    workspace: WorkspaceOption = None,
    output_json: Annotated[
        bool,
        typer.Option("--json", help="Emit JSON instead of human-readable text"),
    ] = False,
    on: Annotated[
        str | None,
        typer.Option(
            "--on",
            help="Run this on a host (ssh alias or user@ip) in the release workspace the kas file "
            "maps to there. Needs a meta-avocado machine kas file; prints the host's output.",
        ),
    ] = None,
) -> None:
    """Print a project-level build summary.

    Queries effective MACHINE, DISTRO, DISTRO_CODENAME, BB_NUMBER_THREADS,
    PARALLEL_MAKE, SOURCE_MIRROR_URL, SSTATE_MIRRORS, and the hashserv URL
    via ``bitbake-getvar`` inside kas-container.

    Container-backed: requires a synced workspace.
    """
    if on is not None:
        from bakar.commands._query_on import run_query_on

        run_query_on(
            on,
            name="layers status",
            usage="bakar layers status KAS --on HOST",
            kas_yaml=kas_yaml,
            manifest=manifest,
            workspace=workspace,
        )
    _family, bsp, _ws, cfg, extras = _common_options(kas_yaml, manifest, workspace)

    overlay_source = _overlay_for(bsp)

    var_values: dict[str, str] = {}

    # status is not a build: ephemeral run dir, capture file included.
    with tempfile.TemporaryDirectory() as runs_tmp, RunLogger(runs_dir=Path(runs_tmp)) as log:
        kas_ctx = KasBuildContext(
            cfg, log, cfg.kas_yaml, overlay_source, extra_overlays=_combine_overlays_with_tuning(extras, cfg)
        )
        # bitbake -e dumps every variable at once, so one container invocation
        # replaces the eight per-var bitbake-getvar calls (getvar takes exactly
        # one positional). Same values: getvar is a subset of the -e dump.
        capture_path = Path(runs_tmp) / "layers_status_env.txt"
        rc = step_kas.run_shell_capture(
            kas_ctx,
            "bitbake -e",
            step_kas.ShellCapture(stdout_path=capture_path, step="layers_status"),
        )
        if rc == 0 and capture_path.is_file():
            var_values = {
                var: value for var, value in parse_env_vars(capture_path.read_text(), _STATUS_VARS).items() if value
            }
        elif rc != 0:
            _echo_failed_capture("bitbake -e", rc, capture_path)
            # No status block: every value would read as (not set) and hide the failure.
            raise typer.Exit(code=rc)

    if output_json:
        summary = _build_status_summary(var_values)
        typer.echo(json.dumps(summary, indent=2))
        return

    _print_status(var_values)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _echo_failed_capture(command: str, rc: int, capture_path: Path) -> None:
    """Say why a capture failed; its file is removed with the ephemeral run directory."""
    console.print(f"[red]{command} failed (exit {rc}).[/]")
    text = capture_path.read_text(errors="replace") if capture_path.is_file() else ""
    if text.strip():
        # The error sits at the end; a failed `bitbake -e` can have dumped the whole environment first.
        console.print(failed_capture_tail(text), markup=False, highlight=False)


def _detect_provides(layer_path: Path) -> str:
    """Return a summary of what a layer provides by scanning its conf/ dirs.

    Checks ``conf/machine/*.conf`` and ``conf/distro/*.conf`` under the
    layer path. Returns a human-readable string like "machines: imx8mp,
    imx6; distros: fsl-imx-xwayland" or empty string when nothing is found.
    """
    parts: list[str] = []
    try:
        machines = sorted(p.stem for p in (layer_path / "conf" / "machine").iterdir() if p.suffix == ".conf")
        if machines:
            parts.append("machines: " + ", ".join(machines))
    except OSError:
        pass
    try:
        distros = sorted(p.stem for p in (layer_path / "conf" / "distro").iterdir() if p.suffix == ".conf")
        if distros:
            parts.append("distros: " + ", ".join(distros))
    except OSError:
        pass
    return "; ".join(parts)


def _collect_bblayer_paths(cfg) -> list[tuple[str, Path]]:
    """Return (layer_name, layer_path) pairs from bblayers.conf.

    Tries to resolve paths from the local workspace using the same
    strategies as collect_layer_hashes (bbsetup layers/ and sources/).
    Falls back to skipping unresolvable paths silently.
    """
    if not cfg.bblayers_conf.is_file():
        return []

    results: list[tuple[str, Path]] = []

    # bbsetup strategy: ${TOPDIR}/../layers/<repo>/meta-<layer>
    for repo in _parse_bbsetup_layer_repos(cfg.bblayers_conf):
        repo_path = cfg.bsp_root / "layers" / repo
        if repo_path.is_dir():
            # Find the layer subdirectory (meta-<repo> or the repo itself)
            results.extend(
                (child.name, child)
                for child in sorted(repo_path.iterdir())
                if child.is_dir() and (child / "conf" / "layer.conf").is_file()
            )
            # Also check the repo root itself
            if (repo_path / "conf" / "layer.conf").is_file():
                results.append((repo, repo_path))

    if results:
        return results

    # NXP/TI sources/ strategy - parse_bblayers returns {repo: {layer, ...}}
    for repo in parse_bblayers(cfg.bblayers_conf):
        repo_path = cfg.bsp_root / "sources" / repo
        if repo_path.is_dir():
            results.extend(
                (child.name, child)
                for child in sorted(repo_path.iterdir())
                if child.is_dir() and (child / "conf" / "layer.conf").is_file()
            )
            if (repo_path / "conf" / "layer.conf").is_file():
                results.append((repo, repo_path))

    return results


def _merge_show_layers(text: str, records: list[dict]) -> None:
    """Parse ``bitbake-layers show-layers`` output and enrich *records* in place.

    The output format is::

        layer                 path                                      priority
        =======================================================================
        meta                  /work/sources/poky/meta                   5
        ...

    Matches by layer name and fills in ``priority`` (container-authoritative)
    and ``provides`` (from the path column, if available).
    """

    name_map = {r["name"]: r for r in records}
    for line in text.splitlines():
        # Skip header and separator lines
        stripped = line.strip()
        # Skip separator lines (===...) and the "layer  path  priority" header line.
        # Use "layer " (with space) so layer names like "layer-base" are NOT skipped.
        if not stripped or stripped.startswith(("=", "layer ")):
            continue
        parts = line.split()
        if len(parts) < 3:
            continue
        layer_name = parts[0]
        # priority is the last token (an integer)
        try:
            priority = str(int(parts[-1]))
        except ValueError:
            continue
        if layer_name in name_map:
            # Container-authoritative priority wins over local layer.conf parse
            name_map[layer_name]["priority"] = priority
        else:
            # Layer from container not in our local list - add it
            path_str = parts[1] if len(parts) >= 2 else ""
            new_record = {
                "name": layer_name,
                "path": path_str,
                "priority": priority,
                "compat": "",
                "version": "",
            }
            records.append(new_record)
            name_map[layer_name] = new_record


def _build_status_summary(var_values: dict[str, str]) -> dict:
    """Build the structured summary dict for --json output."""
    return {
        "machine": var_values.get("MACHINE", ""),
        "distro": var_values.get("DISTRO", ""),
        "distro_codename": var_values.get("DISTRO_CODENAME", ""),
        "bb_number_threads": var_values.get("BB_NUMBER_THREADS", ""),
        "parallel_make": var_values.get("PARALLEL_MAKE", ""),
        "source_mirror_url": var_values.get("SOURCE_MIRROR_URL", "") or None,
        "sstate_mirrors_configured": bool(var_values.get("SSTATE_MIRRORS", "").strip()),
        "hashserv_url": var_values.get("BB_HASHSERV", "") or None,
    }


def _print_status(var_values: dict[str, str]) -> None:
    """Print the project-level status in human-readable form."""
    machine = var_values.get("MACHINE", "(not set)")
    distro = var_values.get("DISTRO", "(not set)")
    codename = var_values.get("DISTRO_CODENAME", "")
    threads = var_values.get("BB_NUMBER_THREADS", "")
    parallel = var_values.get("PARALLEL_MAKE", "")
    mirror_url = var_values.get("SOURCE_MIRROR_URL", "")
    sstate = var_values.get("SSTATE_MIRRORS", "")
    hashserv = var_values.get("BB_HASHSERV", "")

    console.print("status:", highlight=False)
    console.print(f"  MACHINE:           {machine}", highlight=False)
    console.print(f"  DISTRO:            {distro}", highlight=False)
    if codename:
        console.print(f"  DISTRO_CODENAME:   {codename}", highlight=False)
    if threads:
        console.print(f"  BB_NUMBER_THREADS: {threads}", highlight=False)
    if parallel:
        console.print(f"  PARALLEL_MAKE:     {parallel}", highlight=False)
    console.print(f"  SOURCE_MIRROR_URL: {'set' if mirror_url.strip() else 'not set'}", highlight=False)
    console.print(f"  SSTATE_MIRRORS:    {'configured' if sstate.strip() else 'not configured'}", highlight=False)
    if hashserv:
        console.print(f"  hashserv:          {hashserv}", highlight=False)
    else:
        console.print("  hashserv:          not configured", highlight=False)


def _check_compat_mismatch(layer_records: list[dict], distro_codename: str) -> list[str]:
    """Return warning strings for layers whose compat list excludes distro_codename.

    Each layer record must have ``name`` and ``compat`` keys. The ``compat``
    value is a space-separated list of release codenames (e.g. ``"dunfell kirkstone"``).

    Returns an empty list when ``distro_codename`` is falsy (graceful skip) or
    when all layers with a non-empty compat value include the active codename.
    Layers with an empty or absent ``compat`` value are skipped - only explicit
    declarations that exclude the active codename are flagged.
    """
    if not distro_codename:
        return []

    warnings: list[str] = []
    for rec in layer_records:
        name = rec.get("name", "")
        compat = rec.get("compat", "")
        if not compat:
            continue
        if distro_codename not in compat.split():
            warnings.append(
                f"Layer {name!r} declares compat {compat!r} but active distro codename is {distro_codename!r}"
            )
    return warnings


def _check_duplicate_priority(layer_records: list[dict]) -> list[str]:
    """Return warning strings for layers that share the same BBFILE_PRIORITY value.

    Each layer record must have ``name`` and ``priority`` keys. Records with
    empty, None, or non-numeric ``priority`` values are skipped.

    Returns one warning per duplicate priority group (sorted by priority value)
    naming all layers that share it. Returns an empty list when all priorities
    are unique or when priority data is absent.
    """
    groups: dict[int, list[str]] = {}
    for rec in layer_records:
        raw = rec.get("priority", "")
        if not raw:
            continue
        try:
            priority_int = int(raw)
        except ValueError, TypeError:
            continue
        groups.setdefault(priority_int, []).append(rec.get("name", ""))

    warnings: list[str] = []
    for priority in sorted(groups):
        names = groups[priority]
        if len(names) > 1:
            warnings.append(f"Layers {', '.join(repr(n) for n in names)} share BBFILE_PRIORITY {priority}")
    return warnings


def _check_orphan_bbappend(layer_paths: list[tuple[str, Path]]) -> list[str]:
    """Return warning strings for .bbappend files with no matching base recipe.

    Scans every active layer for ``.bbappend`` files, extracts the base recipe
    name by stripping the version/glob suffix (e.g. ``foo_1.0.bbappend`` and
    ``foo_%.bbappend`` both map to base name ``foo``), then checks whether any
    ``.bb`` file whose stem starts with that base name exists in any active layer.

    A ``.bbappend`` is considered an orphan when no active layer contains a
    ``.bb`` file with a matching base name. Returns one warning string per
    orphan. Returns an empty list when ``layer_paths`` is empty.
    """
    if not layer_paths:
        return []

    all_bb_stems: set[str] = set()
    bbappend_files: list[Path] = []
    for _name, path in layer_paths:
        for f in path.rglob("*"):
            if f.suffix == ".bb":
                all_bb_stems.add(f.stem)
            elif f.suffix == ".bbappend":
                bbappend_files.append(f)

    warnings: list[str] = []
    for bbappend in bbappend_files:
        # Strip version/glob suffix using underscore separator only (Yocto convention).
        # "foo_1.0.bbappend" -> "foo", "foo_%.bbappend" -> "foo".
        # Hyphens are part of the package name (e.g. "linux-firmware"), not separators.
        base = re.sub(r"_[^_]+$", "", bbappend.stem)
        matched = any(s == base or s.startswith((base + "_", base + "-")) for s in all_bb_stems)
        if not matched:
            warnings.append(f"Orphan bbappend: {bbappend} (no matching {base}_*.bb found in active layers)")
    return warnings
