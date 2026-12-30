"""The ``--on`` dispatch helpers of ``bakar build``.

Routes a meta-avocado or layer-repository build to its release workspace, and
refuses the mirror for a workspace it must not reach. ``build()`` keeps the
``--on`` block that chooses between them.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

import typer
from rich.markup import escape

import bakar.commands._app as _state
from bakar.bsp_detect import layer_repo_of
from bakar.commands import _hints
from bakar.commands._app import console
from bakar.worktree import meta_avocado_checkout, meta_avocado_worktree

if TYPE_CHECKING:
    from bakar.bsp_detect import LayerRepo
    from bakar.preset_config import PresetEntry
    from bakar.user_config import UserConfig


_NO_ROUTING_MSG = "--on for meta-avocado builds needs \\[workspaces] template in the bakar user config"


def _dispatch_user_config() -> UserConfig | None:
    """The user config the app callback loaded, or loaded now; None after printing why it is invalid."""
    from bakar.user_config import load_user_config

    if _state._USER_CONFIG is not None:
        return _state._USER_CONFIG
    try:
        return load_user_config()
    except ValueError as exc:
        console.print(f"[red]Invalid bakar config:[/] {escape(str(exc))}")
        return None


def _refuse_release_workspace_mirror(ws_root: Path, host: str) -> bool:
    """True, after printing why, when ``ws_root`` is a release workspace the mirror must not reach.

    The mirror copies the workspace root with ``.git`` included, which moves a
    shared clone's HEAD on the host and overwrites edits there. A release
    workspace keeps its meta-avocado at the top, so its builds go through the
    layer-delivery flow instead; NXP, TI, qcom and bbsetup workspaces keep theirs
    under a family subdirectory or have none, and stay on the mirror.
    """
    from bakar.release_workspace import matches_release_workspace

    user_config = _dispatch_user_config()
    if user_config is None:
        return True
    configured = matches_release_workspace(ws_root, user_config.workspaces_template, user_config.workspaces_releases)
    if not configured and not (ws_root / "meta-avocado").is_dir():
        return False
    # A root that merely holds a meta-avocado directory (a layer repository whose
    # layer sits at <repo>/meta-avocado) is refused too, since the mirror would
    # still overwrite that clone, but calling it a release workspace misleads.
    reason = (
        "it is a configured release workspace, which bakar builds through the layer-delivery flow"
        if configured
        else "it holds a meta-avocado repository whose clone on the host the mirror would overwrite"
    )
    console.print(
        f"[red]cannot mirror {escape(str(ws_root))} to {escape(host)}[/]: {escape(reason)}. "
        f"Run `bakar build <path to a kas file inside a meta-avocado checkout> --on {escape(host)}` instead.",
    )
    return True


def _same_path(a: Path, b: Path) -> bool:
    """True when ``a`` and ``b`` name the same directory, as spelled or with symlinks resolved."""
    spellings = {os.path.normpath(a.expanduser()), os.path.realpath(a.expanduser())}
    return bool(spellings & {os.path.normpath(b.expanduser()), os.path.realpath(b.expanduser())})


def _detach_hint_lines(handle: str, run_id: str | None, host: str, over_ssh: bool = False) -> list[str]:
    """Hint builder injected into DispatchFlags: steps/ may not import commands/_hints."""
    return _hints.after_detach(handle, run_id, on=host, over_ssh=over_ssh)


@dataclass(frozen=True, kw_only=True)
class _OnRequest:
    """What an ``--on`` build names, and the argv the host is to run."""

    kas_yaml: str | None
    manifest: str | None
    machine: str | None
    distro: str | None
    image: str | None
    feed_recipe: bool
    local_args: list[str]


def _replace_preset_option(args: list[str], replacement: list[str]) -> list[str]:
    """Return ``args`` with ``replacement`` in place of the first ``--preset`` option and any other one dropped."""
    result: list[str] = []
    index = 0
    while index < len(args) and args[index] != "--":
        if args[index] == "--preset" or args[index].startswith("--preset="):
            result.extend(replacement)
            replacement = []
            index += 2 if args[index] == "--preset" else 1
            continue
        result.append(args[index])
        index += 1
    return [*result, *args[index:]]


def _preset_as_kas_file(preset: PresetEntry | None, request: _OnRequest) -> _OnRequest:
    """Name a bbsetup or generic preset by its kas file, since the host need not define the preset.

    The preset's machine, distro and image become options unless the command line
    or a forwarded variable gives one: both outrank a preset, and an option would
    outrank the variable on the host. A manifest preset has no kas file, and one
    not defined here may be defined on the host, so both are forwarded by name.
    Exits 2 for a multi-release preset.
    """
    from bakar.commands._build_flavors import _is_multi_release

    if preset is None:
        return request
    if _is_multi_release(preset):
        console.print(
            "[red]--on cannot be combined with a multi-release preset[/]: a dispatch builds one release. "
            "Dispatch the file of each release on its own."
        )
        raise typer.Exit(code=2)
    if preset.family not in {"bbsetup", "generic"} or request.manifest is not None:
        return request
    kas_yaml = request.kas_yaml
    replacement: list[str] = []
    if kas_yaml is None:
        kas_yaml = preset.kas_yaml or preset.kas_yamls[0]
        replacement.append(kas_yaml)
    image = request.image
    if preset.machine and not (request.machine or os.environ.get("BAKAR_MACHINE") or os.environ.get("KAS_MACHINE")):
        replacement += ["--machine", preset.machine]
    if preset.distro and not (request.distro or os.environ.get("BAKAR_DISTRO")):
        replacement += ["--distro", preset.distro]
    # The host refuses --image with --feed-recipe, which owns the target.
    if preset.image and not (request.feed_recipe or image or os.environ.get("BAKAR_IMAGE")):
        image = preset.image
        replacement += ["--image", image]
    return replace(
        request, kas_yaml=kas_yaml, image=image, local_args=_replace_preset_option(request.local_args, replacement)
    )


def _dispatch_meta_avocado(
    host: str,
    *,
    kas_arg: str,
    local_args: list[str],
    main_yaml: Path,
    invoking_cwd: Path,
    workspace: Path | None,
    sccache_dist: bool,
    assume_yes: bool,
    detach: bool = False,
    dry_run: bool = False,
) -> int:
    """Route a meta-avocado ``--on`` build to its release workspace and dispatch it.

    ``workspace`` is an explicit ``-w``: the release decides where the build
    runs, so a ``-w`` naming another workspace is refused rather than ignored.
    Every refusal here returns before any ssh, rsync or git command runs.
    """
    from bakar import build_layout
    from bakar.commands._helpers import logical_path
    from bakar.release_workspace import ReleaseRoutingError, map_release
    from bakar.steps import avocado_dispatch, kas_pins
    from bakar.steps.remote_dispatch import DispatchFlags

    user_config = _dispatch_user_config()
    if user_config is None:
        return 2
    if not (user_config.workspaces_template or user_config.workspaces_releases):
        # Refused before the release probe: with nothing configured no release
        # can map, so the kas dump would only delay the same answer.
        console.print(f"[red]{_NO_ROUTING_MSG}[/]: it names the release workspace on {escape(host)}.")
        return 2
    checkout = meta_avocado_checkout(main_yaml)
    if checkout is None:
        console.print(f"[red]cannot dispatch {main_yaml}[/]: no meta-avocado checkout holds it.")
        return 2
    try:
        release, repos = kas_pins.probe_pins(main_yaml, checkout)
        routed = map_release(release, user_config.workspaces_template, user_config.workspaces_releases)
    except ReleaseRoutingError as exc:
        console.print(f"[red]Cannot route {escape(str(main_yaml))} to a release workspace:[/] {escape(str(exc))}")
        return 2
    if routed is None:
        console.print(
            f"[red]{_NO_ROUTING_MSG}[/] (or a \\[workspaces.releases] entry for {escape(repr(release))}): "
            f"it names the release workspace on {escape(host)}."
        )
        return 2
    # Without --on the same command builds in -w, so silently building in the
    # routed workspace instead would put the result somewhere the user did not name.
    # The fix cannot be "pass -w <routed>" alone: -w must exist locally, and the
    # routed workspace may exist only on the host.
    if workspace is not None and not _same_path(workspace, routed):
        console.print(
            f"[red]-w {escape(str(workspace))} does not match the release workspace {escape(str(routed))}[/] "
            f"that the {escape(repr(release))} "
            f"build is routed to on {escape(host)}: "
            f"--on builds in the workspace the release maps to on {escape(host)}. "
            f"Drop -w (or point it at {escape(str(routed))} if that path exists locally)."
        )
        return 2
    workspace_source = (
        f"[workspaces.releases] entry for '{release}'"
        if release in (user_config.workspaces_releases or {})
        else "[workspaces] template"
    )
    worktree_root = user_config.dispatch_worktree_root
    return avocado_dispatch.dispatch_avocado_build(
        host,
        avocado_dispatch.AvocadoDispatchRequest(
            workspace=routed,
            checkout=logical_path(checkout),
            worktree=meta_avocado_worktree(main_yaml),
            kas_yaml=main_yaml,
            kas_arg=kas_arg,
            local_args=local_args,
            release=release,
            worktree_root=Path(worktree_root) if worktree_root else None,
            build_dir_template=build_layout.worktree_build_template(user_config),
            cap_mb=user_config.dispatch_snapshot_untracked_cap_mb,
            invoking_cwd=invoking_cwd,
            pinned_repos=repos,
            workspace_source=workspace_source,
        ),
        DispatchFlags(
            sccache_dist=sccache_dist,
            assume_yes=assume_yes,
            detach=detach,
            hint_lines=_detach_hint_lines,
            dry_run=dry_run,
        ),
    )


def _layer_of_on_entry(main_yaml: Path) -> LayerRepo | None:
    """The layer repository ``main_yaml`` is an entry of, else None; exits 2 when it cannot be read."""
    from bakar.release_workspace import ReleaseRoutingError

    try:
        return layer_repo_of(main_yaml)
    except ReleaseRoutingError as exc:
        console.print(f"[red]Cannot dispatch {main_yaml}:[/] {escape(str(exc))}")
        raise typer.Exit(code=2) from exc


def _dispatch_layer(
    host: str,
    *,
    layer: LayerRepo,
    kas_arg: str,
    local_args: list[str],
    main_yaml: Path,
    invoking_cwd: Path,
    workspace: Path | None,
    sccache_dist: bool,
    assume_yes: bool,
    detach: bool = False,
    dry_run: bool = False,
) -> int:
    """Route a layer-repository ``--on`` build to its release workspace and dispatch it.

    The release comes from the layer's meta-avocado dependency, and the routed
    workspace need not exist locally. A ``-w`` naming another workspace is
    refused. Every refusal here returns before any ssh, rsync or git command runs.
    """
    from bakar import build_layout
    from bakar.commands._helpers import logical_path
    from bakar.release_workspace import ReleaseRoutingError, map_release, release_key_from_dependency
    from bakar.steps import avocado_dispatch
    from bakar.steps.remote_dispatch import DispatchFlags

    user_config = _dispatch_user_config()
    if user_config is None:
        return 2
    if not (user_config.workspaces_template or user_config.workspaces_releases):
        console.print(f"[red]{_NO_ROUTING_MSG}[/]: it names the release workspace on {escape(host)}.")
        return 2
    try:
        release = release_key_from_dependency(layer.dependency)
        routed = map_release(release, user_config.workspaces_template, user_config.workspaces_releases)
    except ReleaseRoutingError as exc:
        console.print(f"[red]Cannot route {escape(str(main_yaml))} to a release workspace:[/] {escape(str(exc))}")
        return 2
    if routed is None:
        console.print(
            f"[red]{_NO_ROUTING_MSG}[/] "
            f"(or a \\[workspaces.releases] entry for {release!r}): it names the release workspace on {escape(host)}."
        )
        return 2
    if workspace is not None and not _same_path(workspace, routed):
        console.print(
            f"[red]-w {escape(str(workspace))} does not match the release workspace {escape(str(routed))}[/] "
            f"that the {escape(repr(release))} "
            f"build is routed to on {escape(host)}: "
            f"--on builds in the workspace the release maps to on {escape(host)}. "
            f"Drop -w (or point it at {escape(str(routed))} if that path exists locally)."
        )
        return 2
    workspace_source = (
        f"[workspaces.releases] entry for '{release}'"
        if release in (user_config.workspaces_releases or {})
        else "[workspaces] template"
    )
    worktree_root = user_config.dispatch_worktree_root
    layer_repo_dir = user_config.dispatch_layer_repo_dir
    return avocado_dispatch.dispatch_layer_build(
        host,
        avocado_dispatch.AvocadoDispatchRequest(
            workspace=routed,
            checkout=logical_path(layer.checkout),
            worktree=None,
            kas_yaml=main_yaml,
            kas_arg=kas_arg,
            local_args=local_args,
            release=release,
            worktree_root=Path(worktree_root) if worktree_root else None,
            build_dir_template=build_layout.worktree_build_template(user_config),
            cap_mb=user_config.dispatch_snapshot_untracked_cap_mb,
            invoking_cwd=invoking_cwd,
            workspace_source=workspace_source,
        ),
        layer,
        Path(layer_repo_dir) if layer_repo_dir else None,
        DispatchFlags(
            sccache_dist=sccache_dist,
            assume_yes=assume_yes,
            detach=detach,
            hint_lines=_detach_hint_lines,
            dry_run=dry_run,
        ),
    )
