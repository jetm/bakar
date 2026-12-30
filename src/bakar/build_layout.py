"""Where a build's files go: overlay data, shared cache and feed dirs, build dir names.

Split out of :mod:`bakar.config`, which reads it; this module imports nothing
from ``bakar.config``.
"""

from __future__ import annotations

import importlib.resources
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING

from bakar import bsp_detect, release_workspace
from bakar.worktree import meta_avocado_worktree

if TYPE_CHECKING:
    from bakar.preset_config import PresetEntry
    from bakar.user_config import UserConfig


def _overlay_dir() -> Path:
    """Locate the ``overlays/`` package data directory.

    Uses ``importlib.resources`` so the lookup works for both editable installs
    (source tree) and wheel installs (site-packages). ``uv_build`` includes all
    non-``.py`` files under ``src/bakar/`` automatically, so the YAMLs land at
    ``bakar/overlays/`` in the wheel. Lives here (foundation) rather than in
    ``commands/_helpers`` so ``steps`` can import it without a steps->commands edge.
    """
    return Path(str(importlib.resources.files("bakar") / "overlays"))


# The flattened config bakar writes into the build dir. Named here rather than
# inline because bsp_root branches on it: it is the one kas YAML that already
# sits in the directory kas should run from, which is what separates it from
# every source YAML.
GENERATED_BUILD_YAML = "avocado-bakar.yml"


def layer_reuse_applies(kas_yaml: Path) -> bool:
    """True when ``kas_yaml`` is built as a layer entry of a release workspace.

    One predicate for every site that must agree on it: the build step, the
    build-directory choice (``BuildConfig.bsp_root``), triage and doctor. It
    holds only under the ``reuse`` policy, which routing sets for a release
    workspace; the default and an explicit ``kas`` policy keep the entry's own
    directory as the build directory. An unparsable policy is left to the
    existing flow, which refuses it.
    """
    try:
        policy = release_workspace.parse_repo_policy(os.environ.get(release_workspace.REPO_POLICY_ENV))
    except release_workspace.ReleaseRoutingError:
        return False
    return policy == release_workspace.REPO_POLICY_REUSE and kas_yaml.name != GENERATED_BUILD_YAML


def shared_ccache_dir(ccache_dir: str | None, *, ccache_shared: bool) -> Path | None:
    """Resolve a non-per-workspace ccache directory, or None for per-workspace.

    An explicit ``ccache_dir`` wins; otherwise ``ccache_shared`` selects a single
    cache under the XDG cache home (``~/.cache/bakar/ccache``). Returns None when
    neither is set, signalling the caller to use the per-workspace default. Shared
    by :attr:`BuildConfig.effective_ccache_dir` and the ``clean-cache`` command so
    both agree on where a shared cache lives.
    """
    if ccache_dir:
        return Path(ccache_dir).expanduser()
    if ccache_shared:
        cache_home = os.environ.get("XDG_CACHE_HOME")
        base = Path(cache_home) if cache_home else Path.home() / ".cache"
        return base / "bakar" / "ccache"
    return None


def shared_feed_dir(feed_dir: str | None, *, feed_shared: bool) -> Path | None:
    """Resolve a non-per-workspace package feed directory, or None for per-workspace.

    Mirrors :func:`shared_ccache_dir`: an explicit ``feed_dir`` wins; otherwise
    ``feed_shared`` selects a single feed under the XDG data home
    (``~/.local/share/bakar/feed``). Returns None when neither is set, signalling
    the caller to use the per-workspace default.

    The data home, not the cache home, because a rendered feed is served output
    rather than a cache: a client resolving a package location from repository
    metadata expects the pool entry to still be there, so this is not a directory
    anything may evict behind the reader's back.

    No mount point is hardcoded here on purpose. A real deployment puts the feed
    on a large volume, and which volume that is belongs in config rather than in
    this function - so the deployment path arrives as an explicit ``feed_dir``.
    """
    if feed_dir:
        return Path(feed_dir).expanduser()
    if feed_shared:
        data_home = os.environ.get("XDG_DATA_HOME")
        base = Path(data_home) if data_home else Path.home() / ".local" / "share"
        return base / "bakar" / "feed"
    return None


def _join_name(*parts: str | None) -> str:
    return "-".join(p for p in parts if p is not None)


def _name_part(text: str) -> str:
    """``text`` (a branch or a path) as one piece of a directory name."""
    return re.sub(r"[^\w.+-]+", "-", text).strip("-")


def _manifest_names(prefix: str | None, manifest: str, branch: str | None) -> list[str]:
    """The names of one nxp/ti release, shortest first, each telling more apart."""
    stem = Path(manifest).stem
    m = re.search(r"(\d[\d.\-]+)", stem)
    base = _join_name(prefix, m.group(1).rstrip("-") if m else stem)
    ref = _name_part(branch) if branch else None
    return [
        base,
        _join_name(base, stem),
        _join_name(base, stem, ref),
        _join_name(base, _name_part(manifest), ref),
    ]


def _kas_names(prefix: str | None, kas_yaml: str) -> list[str]:
    """The names of one kas release: its stem, then with one more parent directory each."""
    path = Path(kas_yaml)
    parents = [_name_part(p) for p in path.parent.parts if p not in {path.anchor, ".."}]
    qualified = ["-".join([*parents[i:], path.stem]) for i in range(len(parents), -1, -1)]
    return [_join_name(prefix, name) for name in qualified]


def _distinct_names(candidates: list[list[str]]) -> list[str]:
    """Pick the shortest candidate of each release that no other release picked.

    Every release of a collision moves to its next candidate, not all but the
    first: a name that depended on list order would inherit the tree another
    release was built in. The release number is the last resort, for releases
    that nothing else tells apart.
    """
    ladders = [[*names, f"{names[-1]}-{i}"] for i, names in enumerate(candidates, start=1)]
    while True:
        picked = [ladder[0] for ladder in ladders]
        clashing = [ladder for ladder in ladders if len(ladder) > 1 and picked.count(ladder[0]) > 1]
        if not clashing:
            return picked
        for ladder in clashing:
            del ladder[0]


def compose_preset_output_path(
    preset: PresetEntry,
    release_index: int = 0,
    *,
    manifest: str | None = None,
    machine: str | None = None,
    distro: str | None = None,
) -> str:
    """Return a filesystem-safe output path suffix for a preset build.

    nxp/ti: ``<distro>-<machine>-<manifest_version>`` where manifest_version
    strips the BSP prefix up to the first digit group, e.g.
    ``imx-6.6.52-2.2.2.xml`` -> ``6.6.52-2.2.2``.

    bbsetup/generic single-release: ``<image>-<machine>``.
    bbsetup/generic multi-release: ``<image>-<machine>-<kas_yaml_stem>``.

    ``manifest``, ``machine`` and ``distro`` are the values given for this build;
    each replaces the preset's own. Releases whose names would be equal are all
    suffixed: with the manifest stem, then the branch, or with the parent
    directories of the kas file.
    """
    machine = machine or preset.machine
    if preset.family in {"nxp", "ti"}:
        prefix = _join_name(distro or preset.distro, machine) or None
        candidates = [_manifest_names(prefix, manifest or s.manifest or "", s.branch) for s in preset.resolve()]
        return _distinct_names(candidates)[release_index]

    # bbsetup / generic
    prefix = _join_name(preset.image, machine) or None
    if preset.kas_yamls:
        return _distinct_names([_kas_names(prefix, kas_yaml) for kas_yaml in preset.kas_yamls])[release_index]
    return prefix or "preset"


def worktree_build_template(user_config: UserConfig | None) -> str | None:
    """Return the worktree build-directory template: env first, then user config.

    ``BAKAR_WORKTREE_BUILD_DIR`` wins over ``[build] worktree_build_dir`` so a
    dispatched remote build can carry the dispatching host's choice.
    """
    env = os.environ.get("BAKAR_WORKTREE_BUILD_DIR")
    if env:
        return env
    return user_config.build_worktree_build_dir if user_config is not None else None


def layer_build_dir_name(layer: bsp_detect.LayerRepo, kas_yaml: Path, template: str | None) -> str:
    """Return the build directory name for an entry of the layer repository ``layer``.

    Always renders the template, with a worktree value of
    ``<layer name>-<checkout directory>`` in a linked worktree and
    ``<layer name>`` in a main checkout. A dispatch does not rely on this on the
    host: it sends the template with ``{worktree}`` already filled in.
    """
    worktree = f"{layer.name}-{layer.checkout_name}" if layer.is_linked_worktree else layer.name
    return release_workspace.worktree_build_dir_name(
        kas_yaml.stem,
        worktree,
        template,
        source="BAKAR_WORKTREE_BUILD_DIR or build.worktree_build_dir",
    )


def meta_avocado_build_dir_name(kas_yaml: Path, template: str | None, *, strict: bool = True) -> str:
    """Return the build directory name for a meta-avocado kas file.

    ``build-<stem>`` for a main checkout, the worktree template for a linked
    worktree. The one place that decides it: ``BuildConfig.bsp_root`` and
    ``bakar triage`` both call it, so triage looks where the build wrote.

    A layer-repository entry always renders the template, with a worktree value
    of ``<layer name>-<checkout directory>`` in a linked worktree and
    ``<layer name>`` in a main checkout, so two worktrees of one repository and a
    layer file sharing a stem with a meta-avocado file never share a directory.
    Raises ``ReleaseRoutingError`` for a template that does not render one
    directory name.
    """
    layer = bsp_detect.layer_repo_of(kas_yaml, strict=strict)
    if layer is not None:
        return layer_build_dir_name(layer, kas_yaml, template)
    wt = meta_avocado_worktree(kas_yaml)
    return release_workspace.worktree_build_dir_name(
        kas_yaml.stem,
        wt.checkout.name if wt is not None else None,
        template,
        source="BAKAR_WORKTREE_BUILD_DIR or build.worktree_build_dir",
    )
