"""bakar clean subcommand - wipe the BSP build directory."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

import bakar.commands._app as _state
from bakar.commands._app import app, console
from bakar.commands._helpers import (
    WorkspaceOption,
    _bsp_from_cwd,
    _dispatch_bsp,
    _dispatch_from_yaml,
    _resolve_workspace,
    _workspace_from_cwd,
    resolve_global_config,
    split_kas_yaml_arg,
)
from bakar.commands._tree_removal import _clean_build_dir, _refuse_if_build_live, _refuse_if_cache_inside
from bakar.config import BSPSpec, ResolveRequest

if TYPE_CHECKING:
    from bakar.vendor_config import ManifestFamily


def _resolve_family(
    bsp: str | None,
    manifest: str | None,
    ws: Path,
) -> ManifestFamily:
    """Resolve the BSP family from clean's flag ladder.

    Order: explicit ``--bsp`` value (validated against ``nxp``/``ti``); the
    ``--manifest`` alias dispatched through :func:`_dispatch_bsp`; cwd
    auto-detection via :func:`_bsp_from_cwd`. Any unresolvable path raises
    ``typer.Exit(code=2)`` with the appropriate hint - matching the prior
    inline behavior so callers do not need to special-case None.
    """
    if bsp is not None:
        if bsp == "nxp":
            return "nxp"
        if bsp == "ti":
            return "ti"
        console.print(f"[red]invalid --bsp value[/]: {bsp!r} (expected 'nxp' or 'ti')")
        raise typer.Exit(code=2)
    if manifest is not None:
        family, _bsp_model = _dispatch_bsp(manifest)
        return family
    family = _bsp_from_cwd(ws)
    if family is None:
        console.print("[red]could not auto-detect BSP from cwd. Pass --bsp nxp|ti or --manifest <file>.[/]")
        raise typer.Exit(code=2)
    return family


@app.command()
def clean(
    kas_yaml: Annotated[
        str | None,
        typer.Argument(
            help="BYO kas YAML (e.g. meta-avocado/kas/machine/qemuarm64.yml). When given, "
            "clean that build dir (workspace/build-<stem>) instead of an nxp/ti BSP dir.",
        ),
    ] = None,
    all: Annotated[
        bool,
        typer.Option(
            "--all", help="Also remove the generated kas YAML (a kas YAML passed on the command line is never removed)"
        ),
    ] = False,
    bsp: Annotated[
        str | None,
        typer.Option("--bsp", help="BSP family to clean: 'nxp' or 'ti'. Auto-detected from cwd if omitted."),
    ] = None,
    manifest: Annotated[
        str | None,
        typer.Option("--manifest", "-f", help="Manifest filename (back-compat alias for --bsp)"),
    ] = None,
    workspace: WorkspaceOption = None,
) -> None:
    """Remove the build/ directory. Use --all to also drop the generated kas YAML.

    A kas YAML passed on the command line is never removed by --all.

    Pass a kas YAML positionally to clean a BYO/meta-avocado build dir
    (`workspace/build-<yaml-stem>/build`), mirroring `bakar build my.yml`;
    otherwise the nxp/ti BSP build dir is cleaned.
    """
    if kas_yaml is not None:
        # BYO/generic form: resolve the build dir from the YAML exactly as
        # `bakar build my.yml` does, so a meta-avocado machine build dir is
        # reachable (the --bsp ladder only expresses nxp/ti).
        main_yaml, _extras = split_kas_yaml_arg(kas_yaml)
        family, _bsp = _dispatch_from_yaml(main_yaml)
        ws = _resolve_workspace(workspace, kas_yaml=main_yaml, family=family)
        cfg = resolve_global_config(
            ResolveRequest(workspace=ws, bsp_family=family, kas_yaml=main_yaml, user_config=_state._USER_CONFIG)
        )
    else:
        ws = workspace or _workspace_from_cwd()
        family = _resolve_family(bsp, manifest, ws)
        # The manifest picks the vendor entry, and with it a Qualcomm build directory.
        cfg = resolve_global_config(
            ResolveRequest(
                workspace=ws, bsp_family=family, spec=BSPSpec(manifest=manifest), user_config=_state._USER_CONFIG
            )
        )
    # Refuse before anything is stopped: hashserv.stop below would disrupt a
    # peer's build before _clean_build_dir's own checks could refuse.
    _refuse_if_cache_inside(cfg, cfg.bsp_root / cfg.build_dir_name)
    _refuse_if_build_live(cfg)
    if all and cfg.hashserv_state_key == cfg.bsp_root:
        # Stop the hashserv daemon before wiping, but only when it is keyed to
        # this workspace (the no-shared-sstate fallback). When the daemon is
        # keyed to a shared SSTATE_DIR, sibling workspaces depend on it and its
        # DB lives outside this build dir, so wiping the dir leaves it valid -
        # stopping it here would disrupt an unrelated workspace's build. Lazy
        # import to avoid any future import cycle if hashserv grows deps.
        from bakar import hashserv

        hashserv.stop(cfg.hashserv_state_key)
    _clean_build_dir(cfg, gated=True)
    if all and kas_yaml is not None:
        console.print(f"[yellow]kept[/] {cfg.kas_yaml}: --all removes only a generated kas YAML, never one you pass")
    elif all and cfg.kas_yaml.exists():
        cfg.kas_yaml.unlink()
        console.print(f"[green]removed[/] {cfg.kas_yaml}")
