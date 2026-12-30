"""Resolution of a :class:`~bakar.config.BuildConfig` from every configuration tier.

:func:`resolve` ranks CLI flags, ``BAKAR_*`` variables, the workspace file, the
user config and the built-in defaults. Split out of :mod:`bakar.config`, which
keeps the data types and default values and must not import this module.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

from bakar import bounded_probe, bsp_detect, build_layout, user_config_validate

# ``ResolveRequest`` is needed at run time: tests/test_arity_boundaries.py reads
# it from this module, next to the ``resolve`` that takes it.
from bakar.config import (
    DEFAULT_NXP_DISTRO,
    DEFAULT_NXP_IMAGE,
    DEFAULT_NXP_MACHINE,
    DEFAULT_NXP_MANIFEST,
    DEFAULT_NXP_REPO_BRANCH,
    DEFAULT_QCOM_DISTRO,
    DEFAULT_QCOM_IMAGE,
    DEFAULT_QCOM_MACHINE,
    DEFAULT_QCOM_MANIFEST,
    DEFAULT_QCOM_REPO_BRANCH,
    DEFAULT_QCOM_REPO_URL,
    DEFAULT_REPO_URL,
    DEFAULT_TI_DISTRO,
    DEFAULT_TI_IMAGE,
    DEFAULT_TI_MACHINE,
    DEFAULT_TI_MANIFEST,
    DEFAULT_TI_REPO_BRANCH,
    BSPSpec,
    BuildConfig,
    ResolveRequest,
    infer_bsp_branch,
)
from bakar.sstate_seed import MARKER_NAME, resolve_seed_for_workspace, seed_mirror_line

if TYPE_CHECKING:
    from bakar.user_config import UserConfig
    from bakar.vendor_config import BspFamily, VendorEntry
    from bakar.workspace_config import WorkspaceConfig

# NXP kernel -> variscite-bsp-platform branch mapping. The manifest XML
# files only exist on the branch they were authored for (imx-6.12.*.xml
# lives on walnascar, imx-6.6.*.xml on scarthgap), so `repo init -b`
# must match or the init step fails with "manifest file does not exist".
BRANCH_BY_MANIFEST_PREFIX: dict[str, str] = {
    "imx-6.6.": "scarthgap",
    "imx-6.12.": "walnascar",
}


def infer_repo_branch(manifest: str, fallback: str = DEFAULT_NXP_REPO_BRANCH) -> str:
    """Return the variscite-bsp-platform branch that carries this manifest."""
    for prefix, branch in BRANCH_BY_MANIFEST_PREFIX.items():
        if manifest.startswith(prefix):
            return branch
    return fallback


@dataclass(frozen=True, kw_only=True, slots=True)
class FallbackTiers:
    """The workspace, preset, user and built-in values pick() falls back to, highest first."""

    workspace: str | None = None
    preset: str | None = None
    user: str | None = None
    default: str = ""


def pick(arg: str | None, env_key: str, tiers: FallbackTiers) -> str:
    if arg is not None:
        return arg
    env_val = os.environ.get(env_key)
    if env_val:
        return env_val
    if tiers.workspace is not None:
        return tiers.workspace
    if tiers.preset is not None:
        return tiers.preset
    if tiers.user is not None:
        return tiers.user
    return tiers.default


def pick_bool(env_key: str, *, ws_val: bool | None, user_val: bool) -> bool:
    """Resolve a boolean knob with precedence env > workspace > global.

    Mirrors :func:`pick`'s ordering for the bool tier used by ``rm_work`` and
    other flat-default fields (``ccache`` now uses :func:`pick_bool_tristate`
    instead, since its "unset" default depends on the resolved
    ``sccache_dist`` value rather than a flat default): a set ``BAKAR_*`` env
    var wins (``1/true/yes/on`` truthy, else falsy), then the workspace
    ``.bakar.toml`` value when not ``None`` (its "unset" sentinel), then the
    global config value (``UserConfig`` always carries a concrete bool - its
    built-in default when the key is absent).
    """
    env_val = os.environ.get(env_key)
    if env_val is not None and env_val.strip() != "":
        return env_val.strip().lower() in ("1", "true", "yes", "on")
    if ws_val is not None:
        return ws_val
    return user_val


def pick_bool_tristate(
    env_key: str,
    *,
    ws_val: bool | None,
    user_val: bool | None,
) -> bool | None:
    """Resolve a tri-state boolean toggle, env > workspace > user.

    Mirrors :func:`pick_bool`'s env > workspace > user ordering, but returns
    ``None`` when no tier explicitly sets the toggle, letting the caller fall
    through to its own default or auto-detection. A set ``env_key`` env var
    wins (``1/true/yes/on`` truthy, else falsy); then ``ws_val`` when not
    ``None`` (its "unset" sentinel); then ``user_val`` when not ``None``.
    Callers apply any higher-precedence CLI flag above this helper - e.g.
    the explicit CLI toggle at the call site.
    """
    env_val = os.environ.get(env_key)
    if env_val is not None and env_val.strip() != "":
        return env_val.strip().lower() in ("1", "true", "yes", "on")
    if ws_val is not None:
        return ws_val
    if user_val is not None:
        return user_val
    return None


def _resolve_mold(
    *,
    user_config: UserConfig | None,
) -> tuple[bool, Literal["list", "global", "baseline", "baseline-global"], str | None]:
    """Resolve the mold enable toggle, mode, and extra exclusions at the accelerator tier.

    Precedence for the enable bool is ``BAKAR_MOLD`` env > ``[build] mold``
    config > default off. The mode is ``[build] mold_mode`` config > default
    ``list``; the CLI ``--mold`` / ``--mold-baseline`` / ``--mold-global``
    overrides are applied above ``resolve()`` via
    :func:`bakar.commands._global_flags.apply_mold_overrides` and win over whatever
    this function returns. Unlike mold, the global ``--sccache-dist`` flag is
    threaded INTO ``resolve()`` itself via its ``sccache_dist_override``
    parameter, not folded in afterward - ccache's own resolution depends on the
    resolved ``sccache_dist`` value, so the flag has to be visible before
    ``resolve()`` returns.

    ``mold_extra_excluded_pn`` is a space-separated PN list appended to
    ``MOLD_EXCLUDED_PN`` (deny-list scope only) so a recipe found to break
    under global mold - e.g. a QA check that only fires once that recipe's
    sstate signature actually changes - can be recorded once in config.toml
    and skipped on every later global-mold build, without touching
    mold.bbclass's own baked-in exclusions.
    """
    resolved = pick_bool(
        "BAKAR_MOLD",
        ws_val=None,
        user_val=user_config.mold if user_config is not None else False,
    )
    mode = (user_config.mold_mode if user_config is not None else None) or "list"
    if mode not in user_config_validate._MOLD_MODES:
        raise ValueError(f"[build] mold_mode must be one of {user_config_validate._MOLD_MODES}, got {mode!r}")
    extra_excluded = user_config.mold_extra_excluded_pn if user_config is not None else None
    return resolved, mode, extra_excluded


@dataclass(frozen=True)
class _FamilyDefaults:
    d_machine: str
    d_distro: str
    d_image: str
    d_manifest: str
    d_branch: str
    u_machine: str | None
    u_distro: str | None
    u_image: str | None
    u_manifest: str | None
    ws_machine: str | None
    ws_distro: str | None
    ws_image: str | None
    ws_manifest: str | None
    # Branch of the matching vendor entry; it also outranks a branch inferred from the manifest name.
    v_branch: str | None = None


def _family_defaults(
    bsp_family: Literal["nxp", "ti", "generic", "bbsetup", "qcom"],
    user_config: UserConfig | None,
    workspace_config: WorkspaceConfig,
) -> _FamilyDefaults:
    """Return per-family defaults, user-config, and workspace-config values."""
    if bsp_family == "qcom":
        # qcom has real defaults (like nxp) but no user_config/workspace_config
        # tier yet, so u_*/ws_* stay None; only d_* carry values.
        return _FamilyDefaults(
            d_machine=DEFAULT_QCOM_MACHINE,
            d_distro=DEFAULT_QCOM_DISTRO,
            d_image=DEFAULT_QCOM_IMAGE,
            d_manifest=DEFAULT_QCOM_MANIFEST,
            d_branch=DEFAULT_QCOM_REPO_BRANCH,
            u_machine=None,
            u_distro=None,
            u_image=None,
            u_manifest=None,
            ws_machine=None,
            ws_distro=None,
            ws_image=None,
            ws_manifest=None,
        )
    if bsp_family in ("generic", "bbsetup"):
        return _FamilyDefaults(
            d_machine="generic",
            d_distro="generic",
            d_image="generic",
            d_manifest="",
            d_branch="",
            u_machine=None,
            u_distro=None,
            u_image=None,
            u_manifest=None,
            ws_machine=workspace_config.generic_machine if bsp_family == "generic" else None,
            ws_distro=None,
            ws_image=None,
            ws_manifest=None,
        )
    if bsp_family == "ti":
        return _FamilyDefaults(
            d_machine=DEFAULT_TI_MACHINE,
            d_distro=DEFAULT_TI_DISTRO,
            d_image=DEFAULT_TI_IMAGE,
            d_manifest=DEFAULT_TI_MANIFEST,
            d_branch=DEFAULT_TI_REPO_BRANCH,
            u_machine=user_config.ti_machine if user_config is not None else None,
            u_distro=user_config.ti_distro if user_config is not None else None,
            u_image=user_config.ti_image if user_config is not None else None,
            u_manifest=user_config.ti_manifest if user_config is not None else None,
            ws_machine=workspace_config.ti_machine if workspace_config is not None else None,
            ws_distro=workspace_config.ti_distro if workspace_config is not None else None,
            ws_image=workspace_config.ti_image if workspace_config is not None else None,
            ws_manifest=workspace_config.ti_manifest if workspace_config is not None else None,
        )
    # nxp (default)
    return _FamilyDefaults(
        d_machine=DEFAULT_NXP_MACHINE,
        d_distro=DEFAULT_NXP_DISTRO,
        d_image=DEFAULT_NXP_IMAGE,
        d_manifest=DEFAULT_NXP_MANIFEST,
        d_branch=DEFAULT_NXP_REPO_BRANCH,
        u_machine=user_config.nxp_machine if user_config is not None else None,
        u_distro=user_config.nxp_distro if user_config is not None else None,
        u_image=user_config.nxp_image if user_config is not None else None,
        u_manifest=user_config.nxp_manifest if user_config is not None else None,
        ws_machine=workspace_config.nxp_machine if workspace_config is not None else None,
        ws_distro=workspace_config.nxp_distro if workspace_config is not None else None,
        ws_image=workspace_config.nxp_image if workspace_config is not None else None,
        ws_manifest=workspace_config.nxp_manifest if workspace_config is not None else None,
    )


def _family_vendors(
    bsp_family: Literal["nxp", "ti", "generic", "bbsetup", "qcom"],
) -> list[VendorEntry]:
    """Return the family's ``vendors.toml`` entries in file order, none when the file is invalid."""
    from bakar.vendor_config import load_vendors

    try:
        return [entry for entry in load_vendors() if entry.family == bsp_family]
    except ValueError:
        return []


def _apply_vendor_entry(fd: _FamilyDefaults, vendors: list[VendorEntry], manifest: str) -> _FamilyDefaults:
    """Replace the built-in defaults with those of the first entry that matches ``manifest``."""
    name = Path(manifest).name
    entry = next((entry for entry in vendors if re.match(entry.manifest_regex, name)), None)
    if entry is None:
        return fd
    return replace(
        fd,
        d_machine=entry.default_machine or fd.d_machine,
        d_distro=entry.default_distro or fd.d_distro,
        d_image=entry.default_image or fd.d_image,
        v_branch=entry.default_branch or None,
    )


def _resolve_branch(
    bsp_family: Literal["nxp", "ti", "generic", "bbsetup", "qcom"],
    fd: _FamilyDefaults,
    repo_branch: str | None,
    resolved_manifest: str,
) -> str:
    """Resolve the effective repo branch from CLI flag, env, and BSP family inference."""
    if fd.v_branch is not None:
        return pick(repo_branch, "BAKAR_REPO_BRANCH", FallbackTiers(default=fd.v_branch))
    # qcom uses a fixed branch (no per-manifest inference), like generic/bbsetup.
    if bsp_family in ("generic", "bbsetup", "qcom"):
        return pick(repo_branch, "BAKAR_REPO_BRANCH", FallbackTiers(default=fd.d_branch))
    # Inference reads the file name: a manifest may be given with a directory part.
    name = Path(resolved_manifest).name
    if bsp_family == "ti":
        inferred = infer_bsp_branch(name)
        if inferred == "<unknown>":
            inferred = fd.d_branch
        return pick(repo_branch, "BAKAR_REPO_BRANCH", FallbackTiers(default=inferred))
    # nxp
    return pick(
        repo_branch,
        "BAKAR_REPO_BRANCH",
        FallbackTiers(default=infer_repo_branch(name, fd.d_branch)),
    )


def _configured_repo_url(
    bsp_family: Literal["nxp", "ti", "generic", "bbsetup", "qcom"],
    user_config: UserConfig | None,
    manifest: str,
) -> tuple[str | None, bool]:
    """Return the repo URL the user set, and whether it re-points an existing checkout.

    ``BAKAR_REPO_URL`` wins; then a :class:`VendorEntry` of the family with
    ``repo_url`` set whose ``manifest_regex`` matches the manifest's file name;
    then the NXP user-config value. ``BAKAR_REPO_URL`` and that value are the
    NXP URL: Qualcomm ignores the value, and takes the variable only for a fresh
    ``repo init`` when no vendor entry matches.
    """
    env_url = os.environ.get("BAKAR_REPO_URL")
    if env_url and bsp_family != "qcom":
        return env_url, True
    for entry in _family_vendors(bsp_family):
        if entry.repo_url and re.match(entry.manifest_regex, Path(manifest).name):
            return entry.repo_url, True
    if env_url:
        return env_url, False
    if bsp_family != "qcom" and user_config is not None and user_config.nxp_repo_url:
        return user_config.nxp_repo_url, True
    return None, False


@cache
def _seed_marker_present(marker: Path) -> bool:
    """Return whether the seed marker is a file, without hanging on a dead mount.

    ``sstate_dir`` may sit on NFS, where an in-process ``stat`` against a dead
    server never returns. A bounded child probes first, and only a mount that
    answered is read here. Memoized, so a process pays the deadline once.
    """
    try:
        states = bounded_probe.probe_statfs([marker], deadline_s=bounded_probe.CACHE_PROBE_DEADLINE_S)
    except OSError, ValueError:  # the stat program cannot be spawned
        return False
    return states[marker][0] == "ready" and marker.is_file()


def _sstate_mirror_fields(
    user_mirrors: str | None,
    sstate_dir: str | None,
    workspace: Path,
) -> dict[str, str | None]:
    """Resolve SSTATE_MIRRORS, preferring an explicit setting over the seed.

    An explicitly configured ``sstate_mirrors`` always wins and is never
    appended to. Someone who wrote that string chose which mirrors this build
    consults, and silently adding another is how a build starts restoring
    objects nobody pointed it at.

    Otherwise a populated seed for this workspace's oe-core release is used.
    Presence is tested by the seed's own marker rather than by the directory
    existing: a bare directory proves nothing about what is in it, while the
    marker is written only by a completed populate run. That keeps a
    half-copied or hand-made directory from being wired in as though bakar had
    vouched for it.

    Staleness needs no check here. Seeds are release-keyed directories, so a
    seed built for another release is not at this path at all and simply is not
    found.
    """
    if user_mirrors:
        return {"sstate_mirrors": user_mirrors, "sstate_mirrors_source": "config"}
    if not sstate_dir:
        return {"sstate_mirrors": None, "sstate_mirrors_source": None}
    seed_dir, _ = resolve_seed_for_workspace(workspace, sstate_dir)
    if not _seed_marker_present(seed_dir / MARKER_NAME):
        return {"sstate_mirrors": None, "sstate_mirrors_source": None}
    return {"sstate_mirrors": seed_mirror_line(seed_dir), "sstate_mirrors_source": "seed"}


def resolve(request: ResolveRequest) -> BuildConfig:
    """Resolve BuildConfig from CLI flags, env vars, config, and family defaults.

    Every input arrives on ``request``; the names below are its fields.

    Precedence, highest to lowest:
    ``CLI flag > BAKAR_* env var > workspace .bakar.toml > user config.toml >
    vendors.toml default > built-in default``. ``workspace_config`` carries the
    ``[defaults.<family>]`` values from the workspace's ``.bakar.toml``; when
    ``None`` (the default) it is auto-loaded from ``workspace`` via
    :func:`load_workspace_config`, so every existing caller picks up the
    workspace tier with no signature change at the call site. ``user_config``
    carries the values loaded from ``~/.config/bakar/config.toml``; ``None``
    (the default) preserves the pre-config behavior for direct callers.
    ``spec`` is a :class:`BSPSpec` carrying the five BSP target fields
    (``machine``, ``distro``, ``image``, ``manifest``, ``repo_branch``). When
    ``None`` (the default), a :class:`BSPSpec` with all fields at their
    defaults is used. ``repo_branch`` is special: it has no
    config field, so when neither arg nor env is set, the vendor entry supplies
    it; without one, NXP infers it from the manifest filename via
    :data:`BRANCH_BY_MANIFEST_PREFIX` and TI infers it from the
    ``processor-sdk-<poky>-...-<sdk>-config_<var>`` regex via
    :func:`bakar.config.infer_bsp_branch`.

    For a manifest build, a ``vendors.toml`` entry of the family that matches the
    manifest replaces the built-in machine, distro, image and branch, and the
    first entry of the family with a ``default_manifest`` replaces the built-in
    manifest.

    ``kas_yaml`` is the BYO override path. When set, it lands in
    :attr:`BuildConfig.kas_yaml_override` and ``cfg.kas_yaml`` returns
    it instead of the manifest-flow default. Mutually exclusive with
    ``manifest`` in practice; the dataclass is permissive so callers
    can build configs for tests without juggling exclusivity rules.

    ``bsp_family="generic"`` denotes a generic BYO build. The
    machine/distro/image/manifest fields all stay as inert
    placeholders since the manifest-flow pipeline never reads them
    in this mode - the user's kas YAML is the authoritative source.

    ``bsp_family="bbsetup"`` behaves like generic for defaults (inert
    machine/distro/image placeholders, no manifest/branch inference);
    the real machine/distro come from the bitbake-setup config
    translation step, not from this resolver.

    With ``kas_yaml`` set, the machine is the one kas builds: an exported
    ``KAS_MACHINE``, else ``spec.machine``, else the last file of ``kas_yaml``
    and ``kas_extras`` that names one, else the configured value.

    ``family_is_explicit`` (default ``True``) marks whether ``bsp_family``
    came from an explicit user flag. When a caller-supplied ``bsp_family``
    disagrees with an active ``preset``'s family, the default raises
    ``ConfigError`` (a ``ValueError``) loudly. Pass ``family_is_explicit=False`` when
    ``bsp_family`` was instead derived via a heuristic fallback default -
    in that case a disagreement silently defers to the preset's family

    Mold is resolved from env/config only here (``BAKAR_MOLD`` env > ``[build]
    mold`` config > default off, always ``list`` mode); the CLI ``--mold`` /
    ``--mold-baseline`` overrides are folded into the returned config above
    ``resolve()`` via :func:`bakar.commands._global_flags.apply_mold_overrides`.

    ``sccache_dist_override`` threads the global ``--sccache-dist`` CLI flag
    into ``sccache_dist``'s own resolution: when not ``None`` it wins over the
    ``BAKAR_SCCACHE_DIST`` env var and ``user_config.sccache_dist``. ``ccache``
    then falls back to whatever ``sccache_dist`` resolved to (from any tier,
    including this override) whenever ``ccache`` itself is unset at every tier
    - so a plain ``--sccache-dist`` build keeps its local-cache tail for
    non-allowlisted recipes without an explicit ``ccache = true``. An explicit
    ``ccache`` setting at any tier always wins over this fallback.
    """

    workspace = request.workspace
    bsp_family = request.bsp_family
    spec = request.spec
    kas_yaml = request.kas_yaml
    user_config = request.user_config
    workspace_config = request.workspace_config
    preset = request.preset
    family_is_explicit = request.family_is_explicit
    sccache_dist_override = request.sccache_dist_override

    if spec is None:
        spec = BSPSpec()

    # When the caller omits bsp_family (None), an active preset supplies the
    # family; otherwise fall back to "nxp". An explicitly-passed family is never
    # confused with "caller did not specify." When the caller DOES pass an
    # explicit, concrete family (nxp/ti) that disagrees with the active preset's
    # family, that is a genuine conflict (e.g. a TI preset invoked with an NXP
    # manifest) - raise loudly instead of silently keeping the explicit value.
    # "qcom" conflicts only with an NXP or TI preset: a preset cannot declare
    # qcom, so a generic or bbsetup preset leaves the Qualcomm family alone.
    #
    # "generic" is excluded from the conflict check: it is the dispatch
    # classifier's fallback value for "not recognized as nxp/ti", not a
    # concretely-detected family. commands/build.py's BYO dispatch
    # (_dispatch_from_yaml) returns "generic" for any preset whose kas YAML
    # doesn't declare NXP/TI signals - including bbsetup presets, since
    # _dispatch_from_yaml's Literal return type has no "bbsetup" member. Per
    # specs/preset-build-resolution/spec.md's "bbsetup preset dispatches via
    # kas YAML" scenario, dispatch resolving to "generic" there is correct
    # behavior, not a conflict to reject.
    #
    # See the ``family_is_explicit`` docstring paragraph above for what the
    # not-explicit branch below does and why.
    if bsp_family is None:
        bsp_family = cast("BspFamily", preset.family) if preset is not None else "nxp"
    elif (
        preset is not None
        and bsp_family != preset.family
        and (bsp_family in ("nxp", "ti") or (bsp_family == "qcom" and preset.family in ("nxp", "ti")))
        # A preset has no "qcom" family to declare, so its own Qualcomm manifest is no conflict.
        and not (bsp_family == "qcom" and spec.manifest in (preset.manifest, *preset.manifests) and spec.manifest)
    ):
        if not family_is_explicit:
            bsp_family = cast("BspFamily", preset.family)
        else:
            from bakar.workspace_config import ConfigError

            raise ConfigError(
                f"bsp_family={bsp_family!r} conflicts with preset {preset.name!r}'s family={preset.family!r}"
            )

    # Thread preset branch into spec.repo_branch.  BSPSpec is frozen so we
    # create a replacement only when the caller left repo_branch unset. The
    # preset's branch belongs to its own manifests, and ranks below the variable.
    if (
        preset is not None
        and spec.repo_branch is None
        and not os.environ.get("BAKAR_REPO_BRANCH")
        and spec.manifest in (None, preset.manifest, *preset.manifests)
    ):
        # A one-release preset may declare its branch in the `branches` list.
        preset_branch = preset.branches[0] if len(preset.branches) == 1 else preset.branch
        spec = replace(spec, repo_branch=preset_branch)

    if workspace_config is None:
        # Lazy import keeps module load order flexible and avoids a hard
        # import cycle; centralizing the load here means every existing
        # caller of resolve() picks up the workspace tier for free.
        from bakar.workspace_config import load_workspace_config

        workspace_config = load_workspace_config(workspace)

    fd = _family_defaults(bsp_family, user_config, workspace_config)
    # A kas file build has no manifest for a vendor entry to match.
    vendors = _family_vendors(bsp_family) if kas_yaml is None else []
    vendor_manifest = next((entry.default_manifest for entry in vendors if entry.default_manifest), None)

    resolved_manifest = pick(
        spec.manifest,
        "BAKAR_MANIFEST",
        FallbackTiers(
            workspace=fd.ws_manifest,
            preset=preset.manifest if preset is not None else None,
            user=fd.u_manifest,
            default=vendor_manifest or fd.d_manifest,
        ),
    )
    fd = _apply_vendor_entry(fd, vendors, resolved_manifest)
    resolved_branch = _resolve_branch(bsp_family, fd, spec.repo_branch, resolved_manifest)

    def _host(field_name: str, default: float) -> float:
        """Select a host threshold: workspace [host] > user [host] > built-in default.

        Mirrors pick()'s ws-before-user-before-default ordering for the numeric
        host_* fields. The workspace tier is the only sentinel-bearing source
        (its host_* fields are None when [host] is absent); UserConfig always
        carries the literal default, so user_val is never None when present.
        """
        ws_val = getattr(workspace_config, field_name) if workspace_config is not None else None
        if ws_val is not None:
            return ws_val
        user_val = getattr(user_config, field_name) if user_config is not None else None
        if user_val is not None:
            return user_val
        return default

    resolved_mold, resolved_mold_mode, resolved_mold_extra_excluded_pn = _resolve_mold(user_config=user_config)

    # kas takes the machine of a kas file build from KAS_MACHINE or its files, never
    # from bakar's configuration, so those outrank every configured tier. Without
    # them the generic family resolves the literal "generic" (see _FamilyDefaults),
    # a machine with no deploy tree. Resolved here and not in the callers, so that
    # every command names the machine `bakar build` builds. A manifest build has no
    # kas_yaml and keeps its configured machine.
    requested_machine = spec.machine
    if kas_yaml is not None:
        requested_machine = (
            os.environ.get("KAS_MACHINE")
            or spec.machine
            or bsp_detect.machine_from_stack([kas_yaml, *request.kas_extras])
        )

    if sccache_dist_override is not None:
        resolved_sccache_dist = sccache_dist_override
    else:
        resolved_sccache_dist = pick_bool(
            "BAKAR_SCCACHE_DIST",
            ws_val=None,
            user_val=user_config.sccache_dist if user_config is not None else False,
        )
    # An explicit ccache setting at any tier (env, workspace, or user config)
    # always wins. Only when nothing sets it anywhere does ccache fall through
    # to matching resolved_sccache_dist, so a --sccache-dist build keeps its
    # local-cache tail for non-allowlisted recipes without needing an
    # explicit `ccache = true`.
    resolved_ccache = pick_bool_tristate(
        "BAKAR_CCACHE",
        ws_val=workspace_config.ccache if workspace_config is not None else None,
        user_val=user_config.ccache if user_config is not None else None,
    )
    configured_repo_url, repo_url_explicit = _configured_repo_url(bsp_family, user_config, resolved_manifest)

    return BuildConfig(
        workspace=workspace.resolve(),
        bsp_family=bsp_family,
        machine=pick(
            requested_machine,
            "BAKAR_MACHINE",
            FallbackTiers(
                workspace=fd.ws_machine,
                preset=preset.machine if preset is not None else None,
                user=fd.u_machine,
                default=fd.d_machine,
            ),
        ),
        distro=pick(
            spec.distro,
            "BAKAR_DISTRO",
            FallbackTiers(
                workspace=fd.ws_distro,
                preset=preset.distro if preset is not None else None,
                user=fd.u_distro,
                default=fd.d_distro,
            ),
        ),
        image=pick(
            spec.image,
            "BAKAR_IMAGE",
            FallbackTiers(
                workspace=fd.ws_image,
                preset=preset.image if preset is not None else None,
                user=fd.u_image,
                default=fd.d_image,
            ),
        ),
        manifest=resolved_manifest,
        repo_url=configured_repo_url or (DEFAULT_QCOM_REPO_URL if bsp_family == "qcom" else DEFAULT_REPO_URL),
        repo_url_explicit=repo_url_explicit,
        repo_branch=resolved_branch,
        kas_yaml_override=kas_yaml.resolve() if kas_yaml is not None else None,
        dl_dir=user_config.dl_dir if user_config else None,
        sstate_dir=user_config.sstate_dir if user_config else None,
        skip_sync=False,
        **_sstate_mirror_fields(
            user_config.sstate_mirrors if user_config else None,
            user_config.sstate_dir if user_config else None,
            workspace,
        ),
        worktree_build_dir_template=build_layout.worktree_build_template(user_config),
        scheduler=user_config.scheduler if user_config else None,
        pressure_max_cpu=user_config.pressure_max_cpu if user_config else None,
        pressure_max_io=user_config.pressure_max_io if user_config else None,
        pressure_max_memory=user_config.pressure_max_memory if user_config else None,
        disk_free_threshold_gb=user_config.disk_free_threshold_gb if user_config else 50.0,
        stall_abort_secs=user_config.stall_abort_secs if user_config else 2700,
        stop_grace_seconds=user_config.stop_grace_seconds if user_config else 30,
        stop_on_error=user_config.stop_on_error if user_config else True,
        scope=user_config.scope if user_config else True,
        scope_memory_high=user_config.scope_memory_high if user_config else 0.0,
        scope_memory_max=user_config.scope_memory_max if user_config else 0.0,
        scope_oom_score_adjust=user_config.scope_oom_score_adjust if user_config else 500,
        scope_cpu_weight=user_config.scope_cpu_weight if user_config else 0,
        scope_io_weight=user_config.scope_io_weight if user_config else 0,
        journal=user_config.journal if user_config else True,
        journal_interval=user_config.journal_interval if user_config else 300,
        capture_graph=user_config.capture_graph if user_config else True,
        use_hashequiv=user_config.hashserv if user_config else False,
        ccache_shared=user_config.ccache_shared if user_config else False,
        ccache_dir=user_config.ccache_dir if user_config else None,
        feed_shared=user_config.feed_shared if user_config else False,
        feed_dir=user_config.feed_dir if user_config else None,
        psi_autocalibrate=user_config.psi_autocalibrate if user_config else False,
        sstate_mirror_url=user_config.sstate_mirror_url if user_config else None,
        dl_mirror_url=user_config.dl_mirror_url if user_config else None,
        dl_mirror_paths=user_config.dl_mirror_paths if user_config else None,
        cache_push_target=user_config.cache_push_target if user_config else None,
        sccache_dist=resolved_sccache_dist,
        sccache_scheduler_url=user_config.sccache_scheduler_url if user_config else None,
        mold=resolved_mold,
        mold_mode=resolved_mold_mode,
        mold_extra_excluded_pn=resolved_mold_extra_excluded_pn,
        uninative=pick_bool(
            "BAKAR_UNINATIVE",
            ws_val=None,
            user_val=user_config.uninative if user_config is not None else False,
        ),
        cluster_bind_host=user_config.cluster_bind_host if user_config else None,
        bb_hashserve=user_config.bb_hashserve if user_config else None,
        prserv_host=user_config.prserv_host if user_config else None,
        cluster=pick_bool(
            "BAKAR_CLUSTER",
            ws_val=None,
            user_val=user_config.cluster if user_config is not None else False,
        ),
        ccache=resolved_ccache if resolved_ccache is not None else resolved_sccache_dist,
        rm_work=pick_bool(
            "BAKAR_RM_WORK",
            ws_val=workspace_config.rm_work if workspace_config is not None else None,
            user_val=user_config.rm_work if user_config is not None else False,
        ),
        show_baseline_drift=pick_bool(
            "BAKAR_SHOW_BASELINE_DRIFT",
            ws_val=workspace_config.show_baseline_drift if workspace_config is not None else None,
            user_val=user_config.show_baseline_drift if user_config is not None else False,
        ),
        nproc=user_config.nproc if user_config else None,
        parallel_make=user_config.parallel_make if user_config else None,
        bb_number_threads=user_config.bb_number_threads if user_config else None,
        host_inotify_instances=int(_host("host_inotify_instances", 4096)),
        host_inotify_watches=int(_host("host_inotify_watches", 524288)),
        host_swappiness_max=int(_host("host_swappiness_max", 20)),
        host_mem_min_gb=float(_host("host_mem_min_gb", 16.0)),
    )
