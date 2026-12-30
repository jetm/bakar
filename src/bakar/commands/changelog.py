"""bakar changelog subcommand - diff two pinned workspace states.

Compares two pinned workspace states and emits Added/Removed/Modified
sections. Each positional argument is auto-detected as:

- A ``.xml`` file path -> manifest XML (NXP/TI pin map via
  :func:`bakar.workspace.parse_manifest_pins`).
- A kas lockfile, the YAML or JSON file ``kas lock`` writes -> BYO/bbsetup pin
  map via :func:`bakar.pin_state.parse_kas_lockfile`.
- Anything else -> git ref (the ref's tree is read for a manifest XML or kas
  lockfile via ``git show <ref>:<path>``).

Modified layers list a commit count and a ``git log --oneline <from>..<to>``
excerpt from the checked-out source directory. Unchanged layers are omitted.

Pin-key reconciliation: manifest keys carry a leading path component
(``"sources/meta-imx"``); the bare name used for display and source-dir
lookup is the last component. This mirrors the reconciliation in
:mod:`bakar.commands.drift`.
"""

from __future__ import annotations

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
from bakar.config import BSPSpec, ResolveRequest, resolve
from bakar.fmt import neutralize
from bakar.workspace import ManifestReadError, parse_manifest_pins

# ---------------------------------------------------------------------------
# Pin-input detection
# ---------------------------------------------------------------------------


def _is_manifest_xml(path: Path) -> bool:
    """Return True when *path* has a ``.xml`` extension."""
    return path.suffix.lower() == ".xml"


# Pin-key normalization now lives in pin_state so drift and changelog share one
# implementation; re-exported here for callers that import the old name.
_normalize_pins = pin_state._normalize_pin_keys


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


def _read_pins_from_git_ref(ref: str, bsp_root: Path) -> tuple[dict[str, str], bool]:
    """Return ``(pins, is_manifest)`` by reading a manifest or lockfile at a git ref.

    Searches common paths under *bsp_root* for a manifest XML or kas lockfile
    tracked in git. A candidate that does not parse is skipped; when none
    works, prints the last parse failure and raises :exc:`typer.Exit` (code 2).

    Strategy:
    1. Try ``git show <ref>:.repo/manifests/<last-manifest-xml>`` for NXP/TI.
    2. For BYO/bbsetup, list the top-level names at the ref and read the kas
       lockfiles (``kas.lock`` first, then ``<name>.lock.yml|yaml|json`` in
       sorted order); the first that parses wins.
    """
    # For NXP/TI, .repo/manifests is its own git repo (not tracked by bsp_root).
    # Run git commands inside .repo/manifests to list and read manifest XMLs.
    manifests_dir = bsp_root / ".repo" / "manifests"
    candidates: list[tuple[Path, str, bool]] = []  # (git_cwd, git_path, is_manifest)

    if manifests_dir.is_dir():
        try:
            ls = subprocess.run(
                ["git", "-C", str(manifests_dir), "ls-tree", "--name-only", ref, "--"],
                capture_output=True,
                text=True,
                check=False,
            )
            if ls.returncode == 0:
                candidates.extend(
                    (manifests_dir, fname, True) for fname in ls.stdout.splitlines() if fname.endswith(".xml")
                )
        except OSError:
            pass

    # BYO/bbsetup: the lockfile kas lock writes, or a legacy kas.lock, at the bsp_root.
    try:
        ws_ls = subprocess.run(
            ["git", "-C", str(bsp_root), "ls-tree", "--name-only", ref, "--"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        ws_ls = None
    if ws_ls is not None and ws_ls.returncode == 0:
        names = {
            n
            for n in ws_ls.stdout.splitlines()
            if n == pin_state.LEGACY_LOCKFILE_NAME or pin_state.is_kas_lockfile_name(n)
        }
        ordered = sorted(names, key=lambda n: (n != pin_state.LEGACY_LOCKFILE_NAME, n))
        # "./" keeps the path relative to bsp_root when it is a repository subdirectory.
        candidates.extend((bsp_root, f"./{n}", False) for n in ordered)

    last_reason: str | None = None
    for git_cwd, git_path, is_manifest in candidates:
        try:
            out = subprocess.run(
                ["git", "-C", str(git_cwd), "show", f"{ref}:{git_path}"],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            continue
        except UnicodeDecodeError as exc:
            last_reason = f"cannot read {git_path}: {exc}"
            continue
        if out.returncode != 0:
            continue

        content = out.stdout
        if is_manifest:
            # Write to a temp file and parse via parse_manifest_pins
            with tempfile.NamedTemporaryFile(suffix=".xml", mode="w", delete=False) as tmp:
                tmp.write(content)
                tmp_path = Path(tmp.name)
            try:
                pins = dict(parse_manifest_pins(tmp_path))
            except ManifestReadError as exc:
                # Name the file the user knows, not the temporary copy.
                last_reason = str(exc).replace(str(tmp_path), f"{ref}:{git_path}")
                continue
            finally:
                tmp_path.unlink(missing_ok=True)
            if pins:
                return pins, True
        else:
            try:
                return pin_state.parse_kas_lockfile_text(content, name=git_path), False
            except ValueError as exc:
                last_reason = str(exc)
                continue

    console.print(f"[red]Cannot read pins from git ref:[/] {neutralize(repr(ref))}", highlight=False)
    if last_reason is not None:
        console.print(neutralize(last_reason), highlight=False)
    else:
        console.print("No manifest XML or kas lockfile found at that ref under the workspace.")
    raise typer.Exit(code=2)


def _resolve_pins(arg: str, bsp_root: Path) -> tuple[dict[str, str], bool]:
    """Return ``(pins, is_manifest)`` for a positional ``<from>``/``<to>`` argument.

    Dispatches on:
    - ``.xml`` extension -> manifest file
    - kas lockfile (the YAML or JSON file ``kas lock`` writes) -> pin map
    - otherwise -> git ref
    """
    path = Path(arg)

    # Explicit file path checks
    if path.suffix.lower() == ".xml":
        return _read_pins_from_file(path)
    if path.is_file():
        return _read_pins_from_file(path)

    # Git ref path
    return _read_pins_from_git_ref(arg, bsp_root)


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
        typer.Option("--manifest", "-f", help="Manifest filename (NXP/TI) used to dispatch BSP family."),
    ] = None,
    fmt: Annotated[
        str,
        typer.Option("--format", help="Output format: text (default) or md (markdown)."),
    ] = "text",
) -> None:
    """Generate release notes between two pinned workspace states.

    Each positional argument is auto-detected:

    - A `.xml` file -> manifest XML pin map (NXP/TI).
    - A kas lockfile, the YAML or JSON file `kas lock` writes -> pin map (BYO/bbsetup).
    - Anything else -> a git ref (read manifest or lockfile content from that ref).

    Outputs Added (only in `<to>`), Removed (only in `<from>`), and
    Modified (SHA changed) sections. Unchanged layers are omitted. For
    Modified layers, lists the commit count and a `git log --oneline` excerpt
    from the checked-out source directory.

    Markdown output (`--format md`) starts with a heading naming the
    from/to states.
    """
    if fmt not in ("text", "md"):
        console.print(f"[red]Unknown format:[/] {fmt!r}. Valid values: text, md")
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

    # Resolve pins for both states
    from_pins_raw, from_is_manifest = _resolve_pins(from_state, bsp_root)
    to_pins_raw, to_is_manifest = _resolve_pins(to_state, bsp_root)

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
