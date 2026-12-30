"""Workspace resolution and BSP dispatch for bakar subcommands.

Split out of ``_helpers.py`` (which re-exports everything here so existing
``from bakar.commands._helpers import ...`` call sites keep working). Every
symbol used from outside this module is re-exported at ``_helpers`` -
import from there unless you are inside ``commands/`` and want the direct
path.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal, NamedTuple, TypeGuard, overload

import typer
from rich.markup import escape

from bakar.bsp_detect import (
    detect_bsp_from_yaml,
    detect_kas_workspace,
    is_bbsetup_workspace,
    is_meta_avocado_yaml,
    layer_repo_of,
)
from bakar.bsp_model import BspModel, detect_bsp_family, get_model
from bakar.release_workspace import (
    REPO_POLICY_ENV,
    REPO_POLICY_REUSE,
    ReleaseRoutingError,
    map_release,
    matches_release_workspace,
    release_key_from_dependency,
)
from bakar.user_config import UserConfig, load_user_config
from bakar.worktree import meta_avocado_checkout

if TYPE_CHECKING:
    from bakar.config import BuildConfig
    from bakar.vendor_config import BspFamily, ManifestFamily

# ---------------------------------------------------------------------------
# Workspace detection
# ---------------------------------------------------------------------------


_WORKSPACE_HELP = "Workspace root; auto-detected if omitted"

# The invoking cwd captured before ``_enter_workspace`` chdirs into a ``-w``
# workspace. ``_bsp_from_cwd`` reads it so family auto-detection reflects where
# the user actually stood (e.g. ``<ws>/ti``) rather than the post-chdir workspace
# root. Reset on every command invocation (the callback always fires), so it never
# leaks a stale cwd into a later ``-w``-less command.
_INVOCATION: dict[str, Path] = {}


def invoking_cwd() -> Path:
    """The cwd captured before ``_enter_workspace`` chdir'd into a ``-w`` workspace.

    Falls back to the live cwd when no ``-w`` was given (the callback pops the
    key on every invocation), so callers get where the user actually stood.
    """
    return _INVOCATION.get("cwd", Path.cwd())


def logical_path(physical: Path) -> Path:
    """Map a physical path back to the logical path the shell is standing in.

    ``os.getcwd()`` and :meth:`Path.resolve` both flatten symlinks. That is
    right for anything used locally and wrong for anything sent to another
    machine, because a resolved path is only guaranteed to exist on the node
    whose filesystem layout produced it.

    The cluster this matters for mounts one shared workspace at the same
    home-relative path on every node, while on the node that owns the storage
    that path is a symlink onto the storage volume. Resolving therefore yields a
    path that exists on exactly one machine, and ``--on`` mirrors the tree to the
    remote at the SAME absolute path before ``cd``-ing to it - so a resolved path
    fails there with ``mkdir ... No such file or directory``.

    ``PWD`` is the shell's own record of the logical route taken, so it is the
    only available source for the unresolved spelling. It is shell-maintained
    rather than kernel-maintained, so it is trusted only when it is absolute AND
    still resolves to a prefix of ``physical``; a relative, stale or unrelated
    value returns ``physical`` unchanged. Inventing a logical path that exists
    nowhere would be worse than a physical one that at least exists locally.
    """
    pwd = os.environ.get("PWD")
    if not pwd:
        return physical
    logical = Path(pwd)
    if not logical.is_absolute():
        return physical
    try:
        anchor = Path(os.path.realpath(logical))
    except OSError:
        return physical
    if not anchor.is_dir():
        return physical
    if physical == anchor:
        return logical
    try:
        relative = physical.relative_to(anchor)
    except ValueError:
        return physical
    return logical / relative


def _enter_workspace(workspace: Path | None) -> Path | None:
    """Resolve, validate, and chdir into an explicit ``-w``/``--workspace`` path.

    Returns ``None`` unchanged (no chdir) so commands without ``-w`` keep their
    CWD-based behavior. Otherwise resolves ``workspace`` to an absolute path,
    ``chdir``s into it, and returns it so a relative positional argument
    resolves against the workspace instead of the original CWD. A missing path
    or a non-directory raises :class:`typer.BadParameter`, which Typer renders
    as exit 2 naming the option.
    """
    _INVOCATION.pop("cwd", None)
    if workspace is None:
        return None
    resolved = workspace.expanduser().resolve()
    if not resolved.is_dir():
        raise typer.BadParameter(
            f"workspace does not exist or is not a directory: {resolved}",
            param_hint="--workspace/-w",
        )
    _INVOCATION["cwd"] = Path.cwd()
    os.chdir(resolved)
    return resolved


def _workspace_callback(value: Path | None) -> Path | None:
    """Typer parameter callback: chdir into ``value`` before the command body runs."""
    return _enter_workspace(value)


WorkspaceOption = Annotated[
    Path | None,
    typer.Option("--workspace", "-w", callback=_workspace_callback, help=_WORKSPACE_HELP, is_eager=True),
]


def _bbsetup_workspace(workspace: Path | None) -> Path | None:
    """Return the setup dir for an initialized bitbake-setup workspace, else None.

    With an explicit ``-w`` the path is checked as-is. Without it, the cwd and
    its parents are walked (mirroring ``_workspace_from_cwd``) so the command
    works from a subdirectory of the workspace.
    """

    if workspace is not None:
        return workspace.resolve() if is_bbsetup_workspace(workspace) else None
    cur = Path.cwd().resolve()
    for cand in (cur, *cur.parents):
        if is_bbsetup_workspace(cand):
            return cand
    return None


def _uninitialized_bbsetup_dir(workspace: Path | None) -> Path | None:
    """Return a dir carrying the bitbake-setup signature but not yet initialized.

    A directory with ``config/config-upstream.json`` looks like a bitbake-setup
    workspace; if it lacks ``build/init-build-env`` it has not been initialized
    (``bitbake-setup init`` writes that file). Returns the first such directory
    found (the given workspace, or walking up from cwd), or None when no
    bitbake-setup signature is present or the workspace is fully initialized.
    """
    if workspace is not None:
        cands: tuple[Path, ...] = (workspace.resolve(),)
    else:
        cur = Path.cwd().resolve()
        cands = (cur, *cur.parents)
    for cand in cands:
        if (cand / "config" / "config-upstream.json").exists():
            return None if is_bbsetup_workspace(cand) else cand
    return None


def _is_workspace_root(path: Path) -> bool:
    """Whether *path* itself is a BSP workspace root.

    Checks in order:
    1. A .bakar.toml marker file in the directory.
    2. An nxp/ or ti/ subdirectory in the directory.
    3. A bitbake-setup workspace (config/config-upstream.json + build/init-build-env).
    """
    if (path / ".bakar.toml").is_file():
        return True
    if (path / "nxp").is_dir() or (path / "ti").is_dir():
        return True
    return is_bbsetup_workspace(path)


def _find_workspace_from_cwd() -> Path | None:
    """Walk up from CWD to find the BSP workspace root, or None if none found.

    Each candidate directory is judged by :func:`_is_workspace_root`.

    Non-raising counterpart of :func:`_workspace_from_cwd`, for callers that
    treat "not in a workspace" as a skip rather than an error.
    """
    cur = Path.cwd().resolve()
    for candidate in (cur, *cur.parents):
        if _is_workspace_root(candidate):
            return candidate
    return None


def _workspace_from_cwd() -> Path:
    """Walk up from CWD to find the BSP workspace root, or exit with a message."""
    found = _find_workspace_from_cwd()
    if found is not None:
        return found

    from bakar.commands import console

    console.print(
        "[red]Not inside a BSP workspace[/] (no .bakar.toml or nxp/ / ti/ found). "
        "cd to the workspace root, pass --workspace, or - for generic kas YAMLs - run "
        "`bakar build <kas.yml>` from anywhere."
    )
    raise typer.Exit(code=2)


def _resolve_workspace(
    workspace: Path | None,
    *,
    kas_yaml: Path | None = None,
    family: BspFamily | None = None,
    strict_routing: bool = True,
) -> Path:
    """Resolve the workspace path with a BYO+generic carve-out.

    Generic mode (``bakar build my.yml`` where ``my.yml`` does not
    target an NXP/TI SoM) does not own a workspace subtree - the
    overlay symlink and per-run state land next to the user's YAML.
    Skip the cwd walk in that case so generic builds work from any
    directory.

    ``strict_routing`` is the default because any command that runs kas against
    the unrouted workspace moves its shared clones to the pins: a missing routed
    directory or a failing release probe is an error. Only the read-only
    commands (``log``, ``stop``, ``show``, ``monitor``, ``triage``) pass False and
    fall back to the unrouted workspace, so they still reach runs made before
    routing was configured.

    An explicit ``-w`` always wins, but when it names a configured release
    workspace the repository policy defaults to ``reuse`` as for a routed one.
    """
    if workspace is not None:
        if kas_yaml is not None:
            _default_reuse_for_release_workspace(workspace, kas_yaml)
        return workspace
    if family == "generic" and kas_yaml is not None:
        routed = _routed_release_workspace(kas_yaml, strict=strict_routing)
        if routed is not None:
            return routed
        # For meta-avocado YAMLs this returns the parent of the
        # meta-avocado/ dir (e.g. sources/). For all other generic
        # YAMLs it returns yaml.parent - same as the old behaviour.
        return detect_kas_workspace(kas_yaml)
    return _workspace_from_cwd()


def _routed_release_workspace(kas_yaml: Path, *, strict: bool = True) -> Path | None:
    """Return the ``[workspaces]``-routed workspace for a meta-avocado or layer-repository kas file, else None.

    Routing only runs when the user config names a template or a per-release
    entry, so an unconfigured host never pays for the ``kas dump`` probe. A
    routed workspace is shared by every checkout of that release, so the build
    defaults to reusing its repositories rather than moving them to the pins
    (``BAKAR_REPO_POLICY=reuse``) unless the caller already chose a policy. A
    layer entry takes its release from its meta-avocado dependency's branch and
    never runs the kas probe.
    """
    from bakar.commands import console

    meta = is_meta_avocado_yaml(kas_yaml)
    cfg = _user_config_or_exit()
    if not (cfg.workspaces_template or cfg.workspaces_releases):
        return None

    from bakar.steps import kas_pins

    try:
        if meta:
            checkout = meta_avocado_checkout(kas_yaml)
            if checkout is None:
                return None
            release = kas_pins.probe_release(kas_yaml, checkout)
        else:
            layer = layer_repo_of(kas_yaml)
            if layer is None:
                return None
            release = release_key_from_dependency(layer.dependency)
        routed = map_release(release, cfg.workspaces_template, cfg.workspaces_releases)
    except ReleaseRoutingError as exc:
        if not strict:
            # A read-only command must still reach its runs while kas is
            # missing or the kas file is mid-edit.
            console.print(
                f"[dim]Cannot route {escape(str(kas_yaml))} to a release workspace ({escape(str(exc))}); "
                f"{escape(_unrouted_note(kas_yaml))}[/]"
            )
            return None
        console.print(f"[red]Cannot route {escape(str(kas_yaml))} to a release workspace:[/] {escape(str(exc))}")
        raise typer.Exit(code=2) from exc
    if routed is None:
        return None
    if not routed.is_dir() and not strict:
        console.print(
            f"[dim]Release workspace {routed} for release {release!r} does not exist here; "
            f"{_unrouted_note(kas_yaml)}[/]"
        )
        return None
    if not routed.is_dir():
        console.print(
            f"[red]Release workspace {routed} for release {release!r} does not exist[/] "
            "(create it, fix \\[workspaces] in the bakar config, or pass --workspace)."
        )
        raise typer.Exit(code=2)
    if not os.environ.get(REPO_POLICY_ENV):
        os.environ[REPO_POLICY_ENV] = REPO_POLICY_REUSE
    return routed


def _unrouted_note(kas_yaml: Path) -> str:
    # Named in full because a read-only command such as ``stop`` would otherwise
    # act on the unrouted workspace's build without saying which one it picked.
    return f"using the unrouted workspace {detect_kas_workspace(kas_yaml)}; pass -w <workspace> to name another one."


def _user_config_or_exit() -> UserConfig:
    # Loaded through this module's own ``load_user_config`` binding rather than
    # the app callback's cached copy: the test suite isolates routing by patching
    # this name, and nothing resets the cached copy between CLI invocations.
    from bakar.commands import console

    try:
        return load_user_config()
    except ValueError as exc:
        console.print(f"[red]Invalid bakar config:[/] {escape(str(exc))}")
        raise typer.Exit(code=2) from exc


def _default_reuse_for_release_workspace(workspace: Path, kas_yaml: Path) -> None:
    """Default ``BAKAR_REPO_POLICY`` to ``reuse`` when ``-w`` names a configured release workspace.

    That workspace is shared by every checkout of its release whether it was
    reached by routing or typed by hand, and plain kas would move every clean
    clone in it to the pins. An explicit policy still wins.
    """
    if os.environ.get(REPO_POLICY_ENV):
        return
    cfg = _user_config_or_exit()
    if not (cfg.workspaces_template or cfg.workspaces_releases):
        return
    if not is_meta_avocado_yaml(kas_yaml):
        try:
            if layer_repo_of(kas_yaml) is None:
                return
        except ReleaseRoutingError:
            # Not a refusal point: the routing step names the unreadable entry.
            return
    if matches_release_workspace(workspace, cfg.workspaces_template, cfg.workspaces_releases):
        os.environ[REPO_POLICY_ENV] = REPO_POLICY_REUSE


# Ordered manifest-family namespaces bakar manages under the workspace root.
# ``_family_from_workspace_contents`` iterates this list, so a future
# repo-manifest family is one entry here rather than a new code path.
_MANIFEST_FAMILIES: tuple[ManifestFamily, ...] = ("nxp", "ti", "qcom")


def _bsp_from_cwd(workspace: Path) -> ManifestFamily | None:
    """Detect BSP family from the current working directory.

    Returns ``"nxp"``, ``"ti"``, or ``"qcom"`` if cwd is inside
    ``workspace/nxp/``, ``workspace/ti/``, or ``workspace/qcom/``; otherwise
    ``None``. Under an explicit ``-w`` the ``_enter_workspace`` callback has
    already chdir'd into the workspace root, so the pre-chdir invoking cwd
    (captured in ``_INVOCATION``) is used instead of the live cwd; without
    ``-w`` the live cwd is used exactly as before.
    """
    cwd = _INVOCATION.get("cwd", Path.cwd()).resolve()
    try:
        rel = cwd.relative_to(workspace.resolve())
    except ValueError:
        return None
    parts = rel.parts
    if not parts:
        return None
    if parts[0] == "nxp":
        return "nxp"
    if parts[0] == "ti":
        return "ti"
    if parts[0] == "qcom":
        return "qcom"
    return None


def _family_from_workspace_contents(workspace: Path) -> ManifestFamily | None:
    """Detect the manifest family from the workspace tree, cwd-independently.

    Fallback for ``_bsp_from_cwd`` when the invoking cwd carries no family
    signal (e.g. ``bakar monitor -w <ws>`` run from an unrelated directory).
    For each family in :data:`_MANIFEST_FAMILIES`, a ``<workspace>/<family>/``
    subtree carrying a ``.repo`` dir (``repo sync`` output) or a ``build-*``
    build directory (qcom's ``build-<distro>``) identifies that family. nxp/ti
    use a plain ``build`` dir, so the ``build-*`` glob is a qcom-only signal in
    practice; applying it to every family keeps the probe a single loop.
    Returns the first match, or ``None`` when the workspace holds no family.
    """
    for family in _MANIFEST_FAMILIES:
        subdir = workspace / family
        if (subdir / ".repo").is_dir() or any(subdir.glob("build-*")):
            return family
    return None


# ---------------------------------------------------------------------------
# BSP dispatch
# ---------------------------------------------------------------------------


def _dispatch_bsp(manifest_arg: str | None) -> tuple[ManifestFamily, BspModel]:
    """Detect the BSP family from the manifest filename and return ``(family, model)``.

    Inspects ``--manifest`` first, then ``BAKAR_MANIFEST``, then falls
    back to the NXP default. Refuses unrecognized shapes with a
    typer.Exit(2) and a hint pointing at the versioning references.
    """
    from bakar.commands import console
    from bakar.config import DEFAULT_NXP_MANIFEST

    pre = manifest_arg or os.environ.get("BAKAR_MANIFEST") or DEFAULT_NXP_MANIFEST
    family = detect_bsp_family(Path(pre), config_file=None)
    if family == "unknown":
        console.print(
            "[red]Unrecognized manifest shape:[/red] "
            f"{escape(repr(pre))} matches neither NXP (imx-A.B.C-X.Y.Z.xml) nor TI "
            "(processor-sdk-...-config_var<N>.txt / arago-*.txt). "
            "Check the manifest filename format.",
            markup=True,
        )
        raise typer.Exit(code=2)
    if family in ("generic", "bbsetup"):
        from bakar.vendor_config import load_vendors

        name = Path(pre).name
        entry = next((v for v in load_vendors() if re.match(v.manifest_regex, name)), None)
        vendor = entry.name if entry is not None else "?"
        console.print(
            f"[red]Vendor entry {escape(repr(vendor))} declares family {escape(repr(family))}, which has no manifest "
            f"build model:[/red] {escape(repr(pre))} cannot be built with --manifest. "
            "Use a kas YAML (bakar build my.yml) or a manifest family (nxp, ti, qcom).",
            markup=True,
        )
        raise typer.Exit(code=2)
    return family, get_model(family)


def _dispatch_from_yaml(yaml_path: Path) -> tuple[Literal["nxp", "ti", "generic"], BspModel | None]:
    """Detect the BSP family from a kas YAML and return ``(family, model)``.

    Used by the BYO ``bakar build my.yml`` path. Inspects the YAML's
    ``machine:`` and ``repos:`` blocks via
    :func:`bakar.bsp_detect.detect_bsp_from_yaml`. Returns the
    matching :class:`BspModel` for NXP/TI and ``None`` for generic
    builds (no BspModel applies; the caller layers
    ``bakar-tuning-generic.yml`` and skips vendor-specific pipeline
    steps). Refuses ``"unknown"`` shapes (empty / unparseable YAMLs)
    with a typer.Exit(2).
    """
    from bakar.commands import console

    if not yaml_path.is_file():
        console.print(f"[red]kas YAML not found:[/red] {escape(str(yaml_path))}")
        raise typer.Exit(code=2)
    family = detect_bsp_from_yaml(yaml_path)
    if family == "unknown":
        console.print(
            f"[red]Could not parse {escape(str(yaml_path))} as a kas build.[/red] "
            "The YAML must declare at least a machine: value, a repos: block, "
            "or a header.includes list. See kas's documentation for the schema.",
            markup=True,
        )
        raise typer.Exit(code=2)
    if family == "generic":
        return ("generic", None)
    return (family, get_model(family))


@overload
def split_kas_yaml_arg(raw: str | Path) -> tuple[Path, list[Path]]: ...
@overload
def split_kas_yaml_arg(raw: None) -> tuple[None, list[Path]]: ...
@overload
def split_kas_yaml_arg(raw: str | Path | None) -> tuple[Path | None, list[Path]]: ...
def split_kas_yaml_arg(raw: str | Path | None) -> tuple[Path | None, list[Path]]:
    """Split a colon-joined kas YAML arg into (head, extras), validating each segment.

    Mirrors kas config.py:53-54: splits on ':', resolves each segment to an
    absolute path, checks it exists. Returns (None, []) for None input.
    Exits with code 2 naming any missing segment.
    """
    if raw is None:
        return None, []
    from bakar.commands._app import console

    parts = str(raw).split(":")
    resolved: list[Path] = []
    for part in parts:
        p = Path(part).resolve()
        if not p.is_file():
            console.print(f"[red]kas YAML not found:[/red] {escape(str(p))}")
            raise typer.Exit(code=2)
        resolved.append(p)
    return resolved[0], resolved[1:]


def is_kas_file_name(value: str | None) -> TypeGuard[str]:
    """True when a ``-f`` value names a kas file (``.yml`` or ``.yaml``), not a BSP manifest."""
    return value is not None and value.endswith((".yml", ".yaml"))


def _normalize_dispatch(
    kas_yaml: Path | None,
    manifest: str | None,
) -> tuple[BspFamily, BspModel | None, Path | None, str | None]:
    """Normalize workspace dispatch args and return ``(family, bsp, kas_yaml, manifest)``.

    Call this instead of ``_dispatch_bsp``/``_dispatch_from_yaml`` directly.
    Handles three cases:
    - Positional ``kas_yaml`` provided: dispatches via :func:`_dispatch_from_yaml`.
    - ``-f <path>.yml`` provided: promotes to ``kas_yaml`` and clears ``manifest``,
      then dispatches via :func:`_dispatch_from_yaml`.  This lets users write
      ``bakar inspect busybox -f meta-avocado/kas/machine/qemux86-64.yml`` and
      have the YAML path flow correctly through to ``config_resolve.resolve()``.
    - ``-f <manifest.xml>`` or default: dispatches via :func:`_dispatch_bsp`.

    Returns the *normalized* ``kas_yaml`` and ``manifest`` values alongside
    ``family`` and ``bsp`` so the caller passes correct values to
    ``_resolve_workspace()`` and ``config_resolve.resolve()``.
    """
    from bakar.commands._app import console

    # Promote -f <yaml> to the positional kas_yaml so the path flows downstream.
    if is_kas_file_name(manifest):
        if kas_yaml is not None:
            console.print("[red]choose either a positional kas YAML or --manifest, not both[/]")
            raise typer.Exit(code=2)
        kas_yaml = Path(manifest)
        manifest = None

    # Standard mutual-exclusion guard.
    if kas_yaml is not None and manifest is not None:
        console.print("[red]choose either a positional kas YAML or --manifest, not both[/]")
        raise typer.Exit(code=2)

    if kas_yaml is not None:
        family, bsp = _dispatch_from_yaml(kas_yaml)
    else:
        family, bsp = _dispatch_bsp(manifest)

    return family, bsp, kas_yaml, manifest


class StackDispatch(NamedTuple):
    """Result of :func:`normalize_stack_dispatch`."""

    family: BspFamily
    bsp: BspModel | None
    kas_yaml: Path | None
    extras: list[Path]
    manifest: str | None


def normalize_stack_dispatch(kas_yaml: str | Path | None, manifest: str | None) -> StackDispatch:
    """Split a colon-joined kas stack, then dispatch on its first file.

    Promotes ``-f <path>.yml`` to the kas argument before splitting so
    ``-f machine.yml:overlay.yml`` behaves like the positional form. A
    ``.xml`` manifest is never promoted, so :func:`_normalize_dispatch` keeps
    its mutual-exclusion exit against a positional file.
    """
    if is_kas_file_name(manifest):
        if kas_yaml is not None:
            from bakar.commands._app import console

            console.print("[red]choose either a positional kas YAML or --manifest, not both[/]")
            raise typer.Exit(code=2)
        kas_yaml = manifest
        manifest = None

    main_yaml, extras = split_kas_yaml_arg(kas_yaml)
    family, bsp, main_yaml, manifest = _normalize_dispatch(main_yaml, manifest)
    return StackDispatch(family, bsp, main_yaml, extras, manifest)


def _resolve_daemon_cfg(workspace: Path | None = None, kas_yaml: Path | None = None) -> BuildConfig:
    """Resolve the :class:`BuildConfig` for a workspace-scoped daemon command.

    Shared by ``bakar hashserv``, ``bakar prserv`` and ``bakar feed``. Mirrors
    the doctor command's no-manifest path: dispatch the BSP family (the NXP
    default when no ``kas_yaml`` is given, the YAML's family otherwise), then
    locate the workspace (walking up from CWD, or the explicit ``workspace``)
    and return the resolved config. Callers read the daemon state key and
    ``bsp_root`` off it.
    """
    import bakar.commands._app as _state
    from bakar.config import ResolveRequest
    from bakar.config_resolve import resolve

    family, _bsp, kas_yaml, _manifest = _normalize_dispatch(kas_yaml, None)
    ws = _resolve_workspace(workspace, kas_yaml=kas_yaml, family=family)
    return resolve(
        ResolveRequest(
            workspace=ws,
            bsp_family=family,
            kas_yaml=kas_yaml,
            user_config=_state._USER_CONFIG,
        )
    )
