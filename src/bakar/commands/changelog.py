"""bakar changelog subcommand - diff two pinned workspace states.

Compares two pinned workspace states and emits Added/Removed/Modified
sections. Each positional argument is auto-detected as:

- A ``.xml`` file path -> manifest XML (NXP pin map via
  :func:`bakar.workspace.parse_manifest_pins`).
- A kas lockfile, the YAML or JSON file ``kas lock`` writes -> BYO/bbsetup pin
  map via :func:`bakar.pin_state.parse_kas_lockfile`.
- Anything else -> git ref (the configured manifest, or the first kas lockfile,
  read via ``git show <ref>:<path>``).

Modified layers list a commit count and a ``git log --oneline <from>..<to>``
excerpt from the checked-out source directory. Unchanged layers are omitted.

Pin-key reconciliation: manifest keys carry a leading path component
(``"sources/meta-imx"``); the name used for display and source-dir lookup is
the key without that first component. This mirrors the reconciliation in
:mod:`bakar.commands.drift`.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape

import bakar.commands._app as _state
from bakar import pin_state
from bakar.commands._app import app, console
from bakar.commands._helpers import WorkspaceOption, _dispatch_bsp, _resolve_workspace
from bakar.config import DEFAULT_NXP_MANIFEST, BSPSpec, ResolveRequest
from bakar.config_resolve import resolve
from bakar.fmt import neutralize
from bakar.workspace import ManifestReadError, parse_manifest_pins, read_repo_manifest_include
from bakar.workspace_config import load_workspace_config

# ---------------------------------------------------------------------------
# Pin-input detection
# ---------------------------------------------------------------------------


def _is_manifest_xml(path: Path) -> bool:
    """Return True when *path* has a ``.xml`` extension."""
    return path.suffix.lower() == ".xml"


def _read_pins_from_file(path: Path) -> tuple[dict[str, str], bool]:
    """Return ``(pins, is_manifest)`` for a file path.

    Raises :exc:`typer.Exit` (code 2) on any parse failure.
    """
    if _is_manifest_xml(path):
        try:
            return dict(parse_manifest_pins(path)), True
        except ManifestReadError as exc:
            console.print(f"[red]Error:[/] {neutralize(exc)}", highlight=False)
            raise typer.Exit(code=2) from None

    try:
        return pin_state.parse_kas_lockfile(path), False
    except ValueError as exc:
        console.print(
            f"[red]Cannot determine pin format for:[/] {neutralize(path)}: {neutralize(exc)}", highlight=False
        )
    console.print(
        "Expected a .xml manifest or a kas lockfile (the YAML or JSON file kas lock writes, "
        "with a commit per repository under overrides.repos, or JSON with a top-level repos key)."
    )
    raise typer.Exit(code=2)


def _git_text(cwd: Path, *args: str) -> str:
    """Return the output of a git command, raising :exc:`ValueError` with git's reason on failure."""
    try:
        out = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise ValueError(str(exc)) from exc
    if out.returncode != 0:
        raise ValueError(next(iter(out.stderr.splitlines()), f"git exited {out.returncode}"))
    return out.stdout


def _show_at_ref(ref: str, cwd: Path, name: str) -> str:
    try:
        # "./" keeps the path relative to cwd when it is a repository subdirectory.
        return _git_text(cwd, "show", f"{ref}:./{name}")
    except ValueError as exc:
        raise ValueError(f"cannot read {ref}:{name}: {exc}") from exc


def _manifest_pins_at_ref(ref: str, manifest: Path) -> dict[str, str]:
    """Return the pins of *manifest* as committed at *ref*; raise ValueError when it yields none."""
    if not _is_manifest_xml(manifest):
        raise ValueError(f"changelog does not read TI layer config files: {manifest}")
    # The manifests directory is its own git repository, so ref is resolved there.
    content = _show_at_ref(ref, manifest.parent, manifest.name)
    with tempfile.NamedTemporaryFile(suffix=".xml", mode="w", delete=False) as tmp:
        tmp.write(content)
        tmp_path = Path(tmp.name)
    try:
        pins = dict(parse_manifest_pins(tmp_path))
    except ManifestReadError as exc:
        # Name the file the user knows, not the temporary copy.
        raise ValueError(str(exc).replace(str(tmp_path), f"{ref}:{manifest.name}")) from exc
    finally:
        tmp_path.unlink(missing_ok=True)
    if not pins:
        raise ValueError(f"manifest {ref}:{manifest.name} pins no project to a commit")
    return pins


def _lockfile_pins_at_ref(ref: str, bsp_root: Path) -> dict[str, str]:
    """Return the pins of the first kas lockfile at *ref*: ``kas.lock``, then ``<name>.lock.*`` sorted."""
    names = [
        n
        for n in _git_text(bsp_root, "ls-tree", "--name-only", ref, "--").splitlines()
        if n == pin_state.LEGACY_LOCKFILE_NAME or pin_state.is_kas_lockfile_name(n)
    ]
    if not names:
        raise ValueError("No manifest XML or kas lockfile found at that ref under the workspace.")
    first = min(names, key=lambda n: (n != pin_state.LEGACY_LOCKFILE_NAME, n))
    return pin_state.parse_kas_lockfile_text(_show_at_ref(ref, bsp_root, first), name=f"{ref}:{first}")


def _read_pins_from_git_ref(ref: str, bsp_root: Path, manifest: Path | None = None) -> tuple[dict[str, str], bool]:
    """Return ``(pins, is_manifest)`` by reading one manifest or lockfile at a git ref.

    Reads *manifest* when it is given, else the first kas lockfile under
    *bsp_root*. When that file cannot be read, prints why and raises
    :exc:`typer.Exit` (code 2): pins from another file would describe a
    different build.
    """
    try:
        if manifest is not None:
            return _manifest_pins_at_ref(ref, manifest), True
        return _lockfile_pins_at_ref(ref, bsp_root), False
    except ValueError as exc:
        console.print(f"[red]Cannot read pins from git ref:[/] {neutralize(repr(ref))}", highlight=False)
        console.print(neutralize(exc), highlight=False)
    if manifest is not None:
        console.print("Pass --manifest to read another manifest, or give a manifest or lockfile path.")
    raise typer.Exit(code=2)


def _resolve_pins(arg: str, bsp_root: Path, manifest: Path | None) -> tuple[dict[str, str], bool]:
    """Return ``(pins, is_manifest)`` for a positional ``<from>``/``<to>`` argument.

    Dispatches on:
    - ``.xml`` extension -> manifest file
    - kas lockfile (the YAML or JSON file ``kas lock`` writes) -> pin map
    - otherwise -> git ref, read from *manifest* when it is given
    """
    path = Path(arg)

    # Explicit file path checks
    if path.suffix.lower() == ".xml":
        return _read_pins_from_file(path)
    if path.is_file():
        return _read_pins_from_file(path)

    # Git ref path
    return _read_pins_from_git_ref(arg, bsp_root, manifest)


# ---------------------------------------------------------------------------
# Commit log excerpt
# ---------------------------------------------------------------------------


def _git_log_oneline(checkout: Path, from_sha: str, to_sha: str, *, max_lines: int = 10) -> list[str]:
    """Return up to *max_lines* lines of ``git log --oneline <from>..<to>``."""
    if not checkout.is_dir():
        return []
    try:
        out = subprocess.run(
            # --end-of-options: a revision string must never be parsed as a git option.
            ["git", "-C", str(checkout), "log", "--oneline", "--end-of-options", f"{from_sha}..{to_sha}"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return []
    if out.returncode != 0:
        return []
    lines = [line for line in out.stdout.splitlines() if line.strip()]
    return lines[:max_lines]


# ---------------------------------------------------------------------------
# Command
# ---------------------------------------------------------------------------


@app.command("changelog")
def changelog(
    from_state: Annotated[
        str,
        typer.Argument(
            help="From-state: manifest XML path, kas lockfile path (YAML or JSON from kas lock), or git ref."
        ),
    ],
    to_state: Annotated[
        str,
        typer.Argument(help="To-state: manifest XML path, kas lockfile path (YAML or JSON from kas lock), or git ref."),
    ],
    workspace: WorkspaceOption = None,
    manifest: Annotated[
        str | None,
        typer.Option("--manifest", "-f", help="Manifest filename (NXP) to read at a git ref."),
    ] = None,
    fmt: Annotated[
        str,
        typer.Option("--format", help="Output format: text (default) or md (markdown)."),
    ] = "text",
) -> None:
    """Generate release notes between two pinned workspace states.

    Each positional argument is auto-detected:

    - A `.xml` file -> manifest XML pin map (NXP).
    - A kas lockfile, the YAML or JSON file `kas lock` writes -> pin map (BYO/bbsetup).
    - Anything else -> a git ref (read the configured manifest, or the first lockfile, from that ref).

    A git ref whose manifest or lockfile cannot be read exits 2 naming that
    file; no other file is read in its place.

    Outputs Added (only in `<to>`), Removed (only in `<from>`), and
    Modified (SHA changed) sections. Unchanged layers are omitted. For
    Modified layers, lists the commit count and a `git log --oneline` excerpt
    from the checked-out source directory.

    Markdown output (`--format md`) starts with a heading naming the
    from/to states.
    """
    if fmt not in ("text", "md"):
        console.print(f"[red]Unknown format:[/] {neutralize(repr(fmt))}. Valid values: text, md", highlight=False)
        raise typer.Exit(code=2)

    family, _bsp = _dispatch_bsp(manifest)
    ws = _resolve_workspace(workspace, family=family)
    cfg = resolve(
        ResolveRequest(
            workspace=ws,
            bsp_family=family,
            spec=BSPSpec(manifest=manifest),
            user_config=_state._USER_CONFIG,
        )
    )

    bsp_root = cfg.bsp_root

    # A manifest that was named or synced is the source; otherwise the workspace is pinned by a lockfile.
    has_manifest = manifest is not None or cfg.manifest_path.parent.is_dir()
    ref_manifest = cfg.manifest_path if has_manifest else None
    # The synced manifest beats a default, a vendor's included, but not one the user named.
    configured = load_workspace_config(ws).nxp_manifest or (_state._USER_CONFIG and _state._USER_CONFIG.nxp_manifest)
    named = manifest or os.environ.get("BAKAR_MANIFEST")
    # `bakar init` writes the built-in default when the user names none, so it names nothing.
    if configured != DEFAULT_NXP_MANIFEST:
        named = named or configured
    if not named and (synced := read_repo_manifest_include(bsp_root / ".repo")):
        ref_manifest = bsp_root / ".repo" / "manifests" / synced

    # Resolve pins for both states
    from_pins_raw, from_is_manifest = _resolve_pins(from_state, bsp_root, ref_manifest)
    to_pins_raw, to_is_manifest = _resolve_pins(to_state, bsp_root, ref_manifest)

    from_pins = pin_state._normalize_pin_keys(from_pins_raw, is_manifest=from_is_manifest)
    to_pins = pin_state._normalize_pin_keys(to_pins_raw, is_manifest=to_is_manifest)

    # Compute set operations
    from_names = set(from_pins)
    to_names = set(to_pins)

    added = sorted(to_names - from_names)
    removed = sorted(from_names - to_names)
    common = from_names & to_names
    modified = sorted(name for name in common if from_pins[name] != to_pins[name])

    # Source checkout roots to look up commit logs
    source_roots = [bsp_root / "sources", bsp_root / "layers"]

    def _find_checkout(name: str) -> Path | None:
        for root in source_roots:
            cand = root / name
            if cand.is_dir():
                return cand
        return None

    # Render
    if fmt == "md":
        _render_markdown(from_state, to_state, added, removed, modified, from_pins, to_pins, _find_checkout)
    else:
        _render_text(added, removed, modified, from_pins, to_pins, _find_checkout)

    raise typer.Exit(code=0)


# ---------------------------------------------------------------------------
# Renderers
# ---------------------------------------------------------------------------


def _render_text(
    added: list[str],
    removed: list[str],
    modified: list[str],
    from_pins: dict[str, str],
    to_pins: dict[str, str],
    find_checkout: Callable[[str], Path | None],
) -> None:
    """Render plain-text Added/Removed/Modified sections."""
    if added:
        console.print("Added:")
        for name in added:
            sha = to_pins[name]
            console.print(f"  + {escape(name)} ({escape(sha[:8])})")

    if removed:
        console.print("Removed:")
        for name in removed:
            sha = from_pins[name]
            console.print(f"  - {escape(name)} ({escape(sha[:8])})")

    if modified:
        console.print("Modified:")
        for name in modified:
            old_sha = from_pins[name]
            new_sha = to_pins[name]
            checkout = find_checkout(name)
            count = pin_state.commit_distance(checkout, old_sha, new_sha) if checkout else None
            count_str = f" ({count} commit{'s' if count != 1 else ''})" if count is not None else ""
            console.print(f"  ~ {escape(name)}: {escape(f'{old_sha[:8]}..{new_sha[:8]}')}{count_str}")
            if checkout:
                lines = _git_log_oneline(checkout, old_sha, new_sha)
                for line in lines:
                    console.print(f"      {escape(line)}")

    if not added and not removed and not modified:
        console.print("No changes between the two states.")


def _render_markdown(
    from_state: str,
    to_state: str,
    added: list[str],
    removed: list[str],
    modified: list[str],
    from_pins: dict[str, str],
    to_pins: dict[str, str],
    find_checkout: Callable[[str], Path | None],
) -> None:
    """Render markdown output with a heading naming from/to states."""
    console.print(f"## Changelog: {escape(from_state)} -> {escape(to_state)}")
    console.print("")

    if added:
        console.print("### Added")
        console.print("")
        for name in added:
            sha = to_pins[name]
            console.print(f"- **{escape(name)}** ({escape(sha[:8])})")
        console.print("")

    if removed:
        console.print("### Removed")
        console.print("")
        for name in removed:
            sha = from_pins[name]
            console.print(f"- **{escape(name)}** ({escape(sha[:8])})")
        console.print("")

    if modified:
        console.print("### Modified")
        console.print("")
        for name in modified:
            old_sha = from_pins[name]
            new_sha = to_pins[name]
            checkout = find_checkout(name)
            count = pin_state.commit_distance(checkout, old_sha, new_sha) if checkout else None
            count_str = f" ({count} commit{'s' if count != 1 else ''})" if count is not None else ""
            console.print(f"- **{escape(name)}**: `{escape(f'{old_sha[:8]}..{new_sha[:8]}')}`{count_str}")
            if checkout:
                lines = _git_log_oneline(checkout, old_sha, new_sha)
                if lines:
                    console.print("")
                    for line in lines:
                        console.print(f"  - `{escape(line)}`")
        console.print("")

    if not added and not removed and not modified:
        console.print("_No changes between the two states._")
        console.print("")
