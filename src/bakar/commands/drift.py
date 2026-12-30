"""bakar drift subcommand - compare workspace sources against pinned state.

For each cloned source repo under the workspace, reports the pinned SHA (from
the manifest XML for the NXP family, the manifest ``repo manifest`` resolves for
Qualcomm, the oe-layertool config for TI, or the lockfile ``kas lock`` writes
next to the kas YAML for BYO/bbsetup)
against the actual on-disk HEAD. Sources whose HEAD matches the pin are clean;
``--all`` includes them in the output. The exit status follows drift alone.

Pin-key reconciliation: manifest pins use keys like ``"sources/meta-imx"``
(relative to ``bsp_root``), while :func:`~bakar.layers.discover_source_repos`
returns bare names like ``"meta-imx"``. This module normalises by stripping any
leading path component (``"sources/"``, ``"layers/"`` etc.) when building the
name-to-pin map for the manifest families. TI's layer config names its sources
without a path, and may pin one to a tag, which is resolved in the clone.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, NoReturn

import typer
from rich.markup import escape

import bakar.commands._app as _state
from bakar import pin_state
from bakar.bsp_detect import is_meta_avocado_yaml
from bakar.commands._app import app, console
from bakar.commands._helpers import (
    WorkspaceOption,
    _normalize_dispatch,
    _resolve_workspace,
)
from bakar.commands._sync_pins import printable
from bakar.config import BSPSpec, ResolveRequest
from bakar.config_resolve import resolve
from bakar.fmt import neutralize
from bakar.layers import discover_source_repos
from bakar.release_workspace import ReleaseRoutingError
from bakar.steps import kas_pins, repo_reuse
from bakar.worktree import meta_avocado_checkout

if TYPE_CHECKING:
    from collections.abc import Callable


def _locate_lockfile(cfg_bsp_root: Path, kas_yaml: Path) -> Path | None:
    """Return the kas lockfile path when it exists, or None.

    Tries the lockfile ``kas lock`` writes for ``kas_yaml`` (``<name>.lock.yml``
    for ``<name>.yml``), then the legacy ``kas.lock`` beside the YAML, then the
    legacy file at ``<bsp_root>/kas.lock``.
    """
    candidates = [
        kas_yaml.parent / pin_state.kas_lockfile_name(kas_yaml),
        kas_yaml.parent / pin_state.LEGACY_LOCKFILE_NAME,
        cfg_bsp_root / pin_state.LEGACY_LOCKFILE_NAME,
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _refuse_missing_manifest(family: str, path: Path) -> NoReturn:
    """Name the NXP manifest or TI layer config that is not there, and exit 2."""
    if family == "ti":
        # The config is a file of the oe-layertool clone, which `bakar sync` does not make.
        console.print(
            f"[red]TI layer config not found:[/] {neutralize(path)}\n"
            "Check the --manifest filename and the oe-layertool branch: "
            "ti/oe-layertool is a clone of varigit/oe-layersetup at master_var01.",
            soft_wrap=True,
            highlight=False,
        )
    else:
        console.print(
            f"[red]Manifest not found:[/] {neutralize(path)}\n"
            "Run 'bakar sync' first or pass --manifest to name the manifest.",
            soft_wrap=True,
            highlight=False,
        )
    raise typer.Exit(code=2)


@app.command("drift")
def drift(
    kas_yaml: Annotated[
        Path | None,
        typer.Argument(help="kas YAML (BYO/bbsetup). Omit when using --manifest/-f for NXP, Qualcomm or TI."),
    ] = None,
    manifest: Annotated[
        str | None,
        typer.Option(
            "--manifest",
            "-f",
            help="Manifest filename (NXP, Qualcomm), oe-layertool config filename (TI), or kas YAML path.",
        ),
    ] = None,
    workspace: WorkspaceOption = None,
    show_json: Annotated[
        bool,
        typer.Option("--json", help="Emit JSON array to stdout instead of plain text."),
    ] = False,
    fmt: Annotated[
        str,
        typer.Option("--format", help="Output format: text (default) or md (markdown table)."),
    ] = "text",
    show_all: Annotated[
        bool,
        typer.Option("--all", help="Include clean (non-drifted) sources in output."),
    ] = False,
    on: Annotated[
        str | None,
        typer.Option("--on", help="Inspect the release workspace on this ssh host (needs a meta-avocado kas file)."),
    ] = None,
) -> None:
    """Compare each cloned source repo's HEAD against its pinned revision.

    Pin sources differ by workspace family:

    - NXP: pins are read from the manifest XML (`--manifest/-f`).
    - Qualcomm: pins are read from the manifest with its includes resolved,
      as `repo manifest` prints it in the workspace. A project whose revision
      is not a full SHA has no pin.
    - TI: refs are read from the oe-layertool config (`--manifest/-f`); a
      source set to `HEAD` has no pin. A pinned source with no clone is
      missing, and a ref or HEAD its clone cannot resolve is unknown; both
      count as drift.
    - BYO/bbsetup: pins are read from the lockfile `kas lock` writes next
      to the kas YAML (`<name>.lock.yml` for `<name>.yml`; a legacy
      `kas.lock` is still read), falling back to each source's current git
      HEAD (zero drift reported).

    Exits 1 when any source has drifted, also with --all, --json or --format;
    exits 0 when none has; exits 2 when the pin input is missing or cannot be
    used.

    With `--on HOST` the pins come from a meta-avocado kas file read here and
    the clones are inspected read-only on the host's release workspace.
    """
    if fmt not in ("text", "md"):
        console.print(
            f"[red]Unknown format:[/] '{neutralize(fmt)}'. Valid values: text, md", soft_wrap=True, highlight=False
        )
        raise typer.Exit(code=2)
    if on is not None:
        _drift_on_host(on, kas_yaml, manifest, workspace, show_json, fmt, show_all)

    family, _bsp, kas_yaml, manifest = _normalize_dispatch(kas_yaml, manifest)
    ws = _resolve_workspace(workspace, kas_yaml=kas_yaml, family=family)
    cfg = resolve(
        ResolveRequest(
            workspace=ws,
            bsp_family=family,
            spec=BSPSpec(manifest=manifest),
            kas_yaml=kas_yaml,
            user_config=_state._USER_CONFIG,
        )
    )

    # -- meta-avocado: pins come from the kas file's merged configuration ----
    if kas_yaml is not None and family not in pin_state.MANIFEST_PIN_FAMILIES and is_meta_avocado_yaml(kas_yaml):
        checkout = meta_avocado_checkout(kas_yaml)
        if checkout is not None:
            rows = _meta_avocado_rows(kas_yaml, checkout, ws, show_all)
            _emit(rows, show_json, fmt, show_all, with_state=True)

    # -- Resolve pin source -----------------------------------------------
    raw_pins: dict[str, str]
    if family in pin_state.MANIFEST_PIN_FAMILIES:
        # repo resolves the Qualcomm manifest itself and names what it cannot read.
        if family != "qcom" and not cfg.manifest_path.is_file():
            _refuse_missing_manifest(family, cfg.manifest_path)
        try:
            raw_pins = pin_state.read_pins(family, manifest=cfg.manifest_path, workspace=cfg.bsp_root)
        except ValueError as exc:
            console.print(f"[red]Cannot read pins:[/] {escape(str(exc))}")
            raise typer.Exit(code=2) from None
    else:
        lockfile = _locate_lockfile(cfg.bsp_root, cfg.kas_yaml)
        try:
            raw_pins = pin_state.read_pins(
                family,
                lockfile=lockfile,
                workspace=cfg.bsp_root,
            )
        except ValueError as exc:
            console.print(f"[red]Cannot read pins:[/] {escape(str(exc))}")
            raise typer.Exit(code=2) from None

    sources = discover_source_repos(cfg)
    if family == "ti":
        _emit(_ti_rows(sources, raw_pins, show_all), show_json, fmt, show_all, with_state=True)

    pin_lookup = pin_state._normalize_pin_keys(raw_pins, is_manifest=family in pin_state.MANIFEST_PIN_FAMILIES)

    rows: list[dict[str, object]] = []
    for name, path in sources:
        pinned = pin_lookup.get(name)
        actual = pin_state._git_head(path)
        if actual is None:
            continue  # unreadable checkout - skip silently

        if pinned is None:
            # Source not in pin map (e.g., untracked clone). Only show with --all.
            if show_all:
                rows.append(
                    {
                        "source": name,
                        "pinned": None,
                        "actual": actual,
                        "distance": None,
                        "drifted": False,
                    }
                )
            continue

        drifted = pinned != actual
        distance: int | None = None
        if drifted:
            distance = pin_state.commit_distance(path, pinned, actual)

        if drifted or show_all:
            rows.append(
                {
                    "source": name,
                    "pinned": pinned,
                    "actual": actual,
                    "distance": distance,
                    "drifted": drifted,
                }
            )

    _emit(rows, show_json, fmt, show_all, with_state=False)


def _ti_rows(sources: list[tuple[str, Path]], refs: dict[str, str], show_all: bool) -> list[dict[str, object]]:
    """Build drift rows from the refs of a TI layer config.

    A pin that cannot be compared, because the clone does not resolve the ref or
    has no readable HEAD, counts as drift and is marked ``pin_unknown``.
    """
    rows: list[dict[str, object]] = []
    clones = dict(sources)
    for name in sorted(clones.keys() | refs.keys()):
        path = clones.get(name)
        ref = refs.get(name)
        actual = pin_state._git_head(path) if path is not None else None
        commit = pin_state.resolve_commit(path, ref) if path is not None and ref is not None else None
        unknown = path is not None and ref is not None and (commit is None or actual is None)
        drifted = ref is not None and (path is None or unknown or commit != actual)
        if not (drifted or show_all):
            continue
        distance = None
        if drifted and path is not None and commit is not None and actual is not None:
            distance = pin_state.commit_distance(path, commit, actual)
        row: dict[str, object] = {
            "source": name,
            "pinned": commit or ref,
            "actual": actual,
            "distance": distance,
            "drifted": drifted,
            "missing": path is None,
        }
        if unknown:
            row["pin_unknown"] = True
        rows.append(row)
    return rows


def _meta_avocado_rows(kas_yaml: Path, checkout: Path, ws: Path, show_all: bool) -> list[dict[str, object]]:
    """Build drift rows from the merged kas configuration of a meta-avocado kas file."""
    try:
        merged = kas_pins.read_merged_config(kas_yaml, checkout=checkout)
    except ReleaseRoutingError as exc:
        console.print(f"[red]{escape(str(exc))}[/]")
        raise typer.Exit(code=2) from None
    entries = repo_reuse.pinned_entries(merged.get("repos") or {}, ws)
    facts = repo_reuse.gather_local_facts(entries)
    # A clone the build refuses (dirty bitbake, a missing or malformed pin) drifts even at its pin.
    states = repo_reuse.classify_facts(entries, facts, pair_core_with_bitbake=True)

    def ahead(entry: repo_reuse.PinnedRepo, fact: repo_reuse.RepoFacts) -> int | None:
        if entry.pin is None or not fact.pin_present or fact.head is None:
            return None
        return pin_state.commit_distance(entry.path, entry.pin, fact.head)

    def behind(entry: repo_reuse.PinnedRepo, fact: repo_reuse.RepoFacts) -> int | None:
        if entry.pin is None or fact.head is None:
            return None
        return pin_state.commit_distance(entry.path, fact.head, entry.pin)

    return _build_rows(entries, facts, states, show_all, ahead, behind)


def _build_rows(
    entries: list[repo_reuse.PinnedRepo],
    facts: list[repo_reuse.RepoFacts],
    states: list[repo_reuse.RepoState],
    show_all: bool,
    ahead_of: Callable[[repo_reuse.PinnedRepo, repo_reuse.RepoFacts], int | None],
    behind_of: Callable[[repo_reuse.PinnedRepo, repo_reuse.RepoFacts], int | None],
    *,
    note_absent_pin: bool = False,
) -> list[dict[str, object]]:
    """Turn classified clones into drift rows; ``ahead_of``/``behind_of`` count commits against the pin.

    ``note_absent_pin`` adds ``pin_in_clone: False`` to a drifted row whose clone
    lacks the pin object, so the report can say why no distance exists.
    """
    rows: list[dict[str, object]] = []
    for entry, fact, state in zip(entries, facts, states, strict=True):
        missing = not fact.exists
        pinned = entry.pin
        actual = fact.head if fact.exists else None
        distance = ahead_of(entry, fact) if actual is not None else None
        at_pin = pinned is not None and (actual or "").lower().startswith(pinned.lower())
        drifted = missing or (pinned is not None and not at_pin) or state.blocking is not None
        if drifted and distance == 0 and not at_pin and pinned is not None and actual is not None:
            # pinned..actual is empty when the clone sits behind its pin: count the other way, negative.
            back = behind_of(entry, fact)
            distance = -back if back else None
        if drifted or show_all:
            row: dict[str, object] = {
                "source": entry.name,
                "pinned": pinned,
                "actual": actual,
                "distance": distance,
                "drifted": drifted,
                "missing": missing,
            }
            if note_absent_pin and drifted and actual is not None and pinned is not None and fact.pin_present is False:
                row["pin_in_clone"] = False
            rows.append(row)
    return rows


def _drift_on_host(
    host: str,
    kas_yaml: Path | None,
    manifest: str | None,
    workspace: Path | None,
    show_json: bool,
    fmt: str,
    show_all: bool,
) -> NoReturn:
    """``bakar drift KAS --on HOST``: the same report, read from the host's release workspace."""
    from bakar.commands._sync_pins import probe_with_distances, resolve_inspection_host
    from bakar.steps import repo_reuse

    problem = None
    if kas_yaml is None:
        problem = "--on needs a kas file: bakar drift <kas file> --on HOST"
    elif manifest is not None:
        problem = "a kas file cannot be combined with --manifest"
    elif workspace is not None:
        problem = (
            "-w cannot be combined with --on: the release maps to the workspace on the host, "
            "so naming one here would be ignored"
        )
    elif host.startswith("-"):
        problem = f"--on host {host!r} begins with '-'"
    if problem is not None or kas_yaml is None:
        console.print(problem, style="red", markup=False, highlight=False, soft_wrap=True)
        raise typer.Exit(code=2)
    resolved = resolve_inspection_host(str(kas_yaml), host)
    if isinstance(resolved, int):
        raise typer.Exit(code=resolved)
    target, _main_yaml = resolved
    probed = probe_with_distances(target)
    if isinstance(probed, int):
        raise typer.Exit(code=probed)
    facts, distances = probed
    states = repo_reuse.classify_facts(target.entries, facts, pair_core_with_bitbake=target.pair_core_with_bitbake)
    index_of = {id(entry): i for i, entry in enumerate(target.entries)}

    def ahead(entry: repo_reuse.PinnedRepo, _fact: repo_reuse.RepoFacts) -> int | None:
        found = distances.get(index_of[id(entry)])
        return None if found is None else found[0]

    def behind(entry: repo_reuse.PinnedRepo, _fact: repo_reuse.RepoFacts) -> int | None:
        found = distances.get(index_of[id(entry)])
        return None if found is None else found[1]

    rows = _build_rows(target.entries, facts, states, show_all, ahead, behind, note_absent_pin=True)
    _emit(rows, show_json, fmt, show_all, with_state=True)
    raise typer.Exit(code=0)  # unreachable: _emit always exits


def _emit(rows: list[dict[str, object]], show_json: bool, fmt: str, show_all: bool, *, with_state: bool) -> None:
    """Render ``rows`` and exit 1 when any drifted, else 0; ``with_state`` adds the state keys to the JSON."""
    if show_json:
        keys = ("source", "pinned", "actual", "distance")
        if with_state:
            keys += ("drifted", "missing")
        optional = ("pin_in_clone", "pin_unknown")
        out = [{k: r[k] for k in keys + tuple(k for k in optional if k in r)} for r in rows]
        typer.echo(json.dumps(out, indent=2))
        raise typer.Exit(code=1 if any(r["drifted"] for r in rows) else 0)

    if not rows:
        if show_all:
            console.print("No sources found.")
        else:
            console.print("All sources are on their pinned revision.")
        raise typer.Exit(code=0)

    if fmt == "md":
        _render_markdown(rows)
    else:
        _render_text(rows)

    has_drift = any(r["drifted"] for r in rows)
    raise typer.Exit(code=1 if has_drift else 0)


def _columns(r: dict[str, object]) -> tuple[str, str, str, str, str]:
    """``(source, pinned, actual, distance, status)`` for one row, safe to print.

    Names and pins come from kas files, so control characters are replaced before
    they reach the terminal; the caller prints with markup off.
    """
    pinned = str(r["pinned"] or "-")
    # Only a full SHA is cut: a TI config can pin a tag, and "10.01.10.04" is not "10.01.10".
    pinned_col = printable(pinned[:8] if len(pinned) >= 40 else pinned)
    actual_col = "missing" if r.get("missing") else (printable(str(r["actual"])[:8]) if r["actual"] else "-")
    if r["distance"] is not None:
        dist_col = f"{r['distance']:+d}"
    elif r.get("pin_in_clone") is False:
        dist_col = "absent"
    else:
        dist_col = "?" if r["drifted"] else ""
    status = "DRIFTED" if r["drifted"] else "clean"
    if r.get("pin_unknown"):
        status = "unknown"
    return printable(str(r["source"])), pinned_col, actual_col, dist_col, status


def _render_text(rows: list[dict[str, object]]) -> None:
    """Print a plain-text table to the console."""
    console.print(f"{'Source':<30}  {'Pinned':>10}  {'Actual':>10}  {'Distance':>8}  Status")
    console.print("-" * 75)
    for r in rows:
        source, pinned_col, actual_col, dist_col, status = _columns(r)
        console.print(
            f"{source:<30}  {pinned_col:>10}  {actual_col:>10}  {dist_col:>8}  {status}", markup=False, highlight=False
        )


def _render_markdown(rows: list[dict[str, object]]) -> None:
    """Print a markdown table to the console."""
    console.print("| Source | Pinned | Actual | Distance | Status |")
    console.print("|--------|--------|--------|----------|--------|")
    for r in rows:
        source, pinned_col, actual_col, dist_col, status = _columns(r)
        console.print(
            f"| {source} | {pinned_col} | {actual_col} | {dist_col} | {status} |", markup=False, highlight=False
        )
