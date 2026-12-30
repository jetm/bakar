"""bakar diff subcommand - compare two manifest/config versions."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path
from typing import Annotated

import typer

import bakar.commands._app as _state
from bakar.commands._app import app, console
from bakar.commands._helpers import (
    WorkspaceOption,
    _dispatch_bsp,
    _resolve_workspace,
    resolve_global_config,
    split_kas_yaml_arg,
)
from bakar.config import BSPSpec, ResolveRequest
from bakar.fmt import neutralize
from bakar.manifest_diff import diff_manifests
from bakar.steps import kas_env
from bakar.workspace import ManifestReadError


@app.command("diff")
def diff(
    old: Annotated[
        Path,
        typer.Argument(help="Old manifest XML (NXP) or kas config (BYO)."),
    ],
    new: Annotated[
        Path,
        typer.Argument(help="New manifest XML (NXP) or kas config (BYO)."),
    ],
    manifest: Annotated[
        str | None,
        typer.Option("--manifest", "-f", help="Manifest filename used to dispatch BSP family"),
    ] = None,
    workspace: WorkspaceOption = None,
) -> None:
    """Compare two versions and report per-layer SHA changes.

    When both arguments are `repo` manifest XMLs (`.xml`), each layer's
    old and new SHA are diffed and rendered with a best-effort commit count
    and a changed/unchanged marker. Otherwise the arguments are treated as
    kas config files (BYO/bbsetup) and the command delegates to `kas diff`.
    """
    family, _bsp = _dispatch_bsp(manifest)
    ws = _resolve_workspace(workspace, family=family)
    cfg = resolve_global_config(
        ResolveRequest(
            workspace=ws,
            bsp_family=family,
            spec=BSPSpec(manifest=manifest),
            user_config=_state._USER_CONFIG,
        )
    )

    if old.suffix == ".xml" and new.suffix == ".xml":
        try:
            diffs = diff_manifests(old, new, checkout_root=cfg.bsp_root / "sources")
        except ManifestReadError as exc:
            console.print(neutralize(exc), highlight=False)
            raise typer.Exit(code=2) from exc
        for d in diffs:
            old_col = d.old_sha[:8] if d.old_sha is not None else "-"
            new_col = d.new_sha[:8] if d.new_sha is not None else "-"
            count_col = f"+{d.commit_count}" if d.commit_count is not None else ""
            marker = "unchanged" if d.old_sha == d.new_sha else "changed"
            console.print(
                f"{neutralize(d.layer)}  {old_col}  {new_col}  {count_col}  {marker}", soft_wrap=True, highlight=False
            )
        raise typer.Exit(code=0)

    stacks = []
    for arg in (old, new):
        head, extras = split_kas_yaml_arg(arg)  # exits 2 for a missing part
        stacks.append(":".join(str(part) for part in (head, *extras)))
    # `kas diff` checks out every pin in its work directory: with the workspace
    # there, a read command would move the clones a build uses.
    with tempfile.TemporaryDirectory(prefix="bakar-diff-") as tmp, kas_env.naming_missing_kas():
        # kas joins a repository's relative path to the work directory unchecked, so
        # it sits deep enough for a `../` path to land inside the temporary one.
        work_dir = os.path.join(tmp, *["work"] * 8)
        os.makedirs(work_dir)
        proc = subprocess.run(
            ["kas", "diff", *stacks], cwd=ws, env={**os.environ, "KAS_WORK_DIR": work_dir}, check=False
        )
    raise typer.Exit(code=proc.returncode)
