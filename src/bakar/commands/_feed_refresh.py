"""The local pipeline behind ``bakar feed refresh``.

:func:`run_refresh` builds the named recipes, publishes only their packages
head-only into the delta root, and records what was built in ``delta.json`` and
``recipe-map.json``. The guards and the publish live in :mod:`bakar.feed.refresh`,
and what is read about each recipe in :mod:`bakar.feed.refresh_recipes`. What
needs a build, the layer analysis or the console stays here, because the feed
modules may not import those.
"""

from __future__ import annotations

import dataclasses
import os
import shlex
from pathlib import Path
from typing import TYPE_CHECKING

from bakar import feed, layers
from bakar.commands import bitbake as bitbake_cmd
from bakar.feed import consolidate as feed_consolidate
from bakar.feed import delta as feed_delta
from bakar.feed import filter as feed_filter
from bakar.feed import layout as feed_layout
from bakar.feed import lock as feed_lock
from bakar.feed import ops as feed_ops
from bakar.feed import ready as feed_ready
from bakar.feed import refresh as feed_refresh
from bakar.feed import refresh_recipes as feed_refresh_recipes
from bakar.fmt import neutralize

if TYPE_CHECKING:
    from collections.abc import Callable

    from bakar.commands.bitbake import BuildResult
    from bakar.config import BuildConfig


def _layer_commit(loc: feed_refresh_recipes.RecipeLocation, hashes: list[layers.LayerHash]) -> str | None:
    """The abbreviated HEAD commit of the git repository holding the recipe's layer.

    Asks git for the repository's ``rev-parse --short HEAD``, the same form
    :func:`bakar.layers.collect_layer_hashes` records. When git cannot answer
    (no repository), falls back to that collector's entry for the repository,
    and returns None when neither knows the commit.
    """
    short = layers._git_short_hash(loc.repo_path)
    if short:
        return short
    for h in hashes:
        if h.repo in {loc.repo_path.name, loc.layer}:
            return h.short_hash
    return None


def _warn_of_old_named_delta(delta_root: Path) -> None:
    """Point at a ``<channel>.old`` delta whose channel is missing, and leave it where it is.

    A released bakar used that name for the tree it set aside, but so can a
    person, so only they can tell whether it should come back.
    """
    from bakar.commands import console

    pattern = feed.channel_root(Path(), release="*", channel="*.old")
    for old in sorted(delta_root.glob(str(pattern))):
        channel = old.name.removesuffix(".old")
        if channel in feed_refresh._NOT_A_CHANNEL:
            continue
        final = old.with_name(channel)
        if (old / feed_layout.DELTA_RECORD).is_file() and not final.exists(follow_symlinks=False):
            console.print(
                f"[yellow]{neutralize(final)} is missing and {neutralize(old.name)} holds a delta; "
                f"if an interrupted refresh left it, restore it with: "
                # -T: once a later publish has created the channel, do not move the old tree into it.
                f"mv -T {neutralize(shlex.quote(str(old)))} {neutralize(shlex.quote(str(final)))}[/]",
                highlight=False,
                soft_wrap=True,
            )


type ResolveProvider = Callable[[BuildConfig, Path, list[str]], dict[str, Path | None] | None]


def _real_resolve_provider(cfg: BuildConfig, kas_yaml: Path, recipes: list[str]) -> dict[str, Path | None]:
    """Ask bitbake, in one kas shell, which file built each recipe."""
    return bitbake_cmd.resolve_recipe_files(cfg, kas_yaml, recipes)


def _provider_of(
    built: Path | None, candidates: list[feed_refresh_recipes.RecipeLocation]
) -> feed_refresh_recipes.RecipeLocation | None:
    """The candidate whose repository holds ``built``, else None.

    With nested checkouts several candidates can contain the file; the one with
    the longest repository path is the innermost, so it wins.

    ``built`` is a realpath (``resolve_recipe_files`` returns resolved paths), so
    each repository is resolved too before comparing: a layer reached through a
    symlink would otherwise never match.
    """
    if built is None:
        return None
    best: feed_refresh_recipes.RecipeLocation | None = None
    best_len = -1
    for cand in candidates:
        root = Path(os.path.realpath(cand.repo_path))
        if built.is_relative_to(root) and len(root.parts) > best_len:
            best, best_len = cand, len(root.parts)
    return best


def build_entries(
    cfg: BuildConfig,
    kas_yaml: Path,
    release: str,
    *,
    recipes: tuple[str, ...],
    pkgdata: dict[str, feed_refresh_recipes.RecipePkgdata],
    rpms: dict[str, list[str]],
    tmpdir: Path,
    machine: str,
    locations: dict[str, list[feed_refresh_recipes.RecipeLocation]],
    resolve_provider: ResolveProvider,
) -> tuple[list[feed_delta.RecipeEntry], tuple[str, ...]]:
    """Build and validate every recipe entry, and name recipes several layers provide.

    Raises before anything is published. Pkgdata carries no recipe path
    (``PKGDATA_VARS`` has no ``FILE_DIRNAME``), so when several layers provide a
    recipe, ``resolve_provider`` is asked once, for all of them, which file
    bitbake built; the layer whose repository holds it is recorded. Without an
    answer the first layer's name is recorded and ``layer_commit`` is null
    rather than a guess when the layers span repositories. A warning names every
    layer either way.
    """
    hashes = layers.collect_layer_hashes(cfg)
    entries = []
    warnings: list[str] = []
    # Layers of one repository share a commit, so only a recipe spanning repositories needs bitbake's answer.
    ambiguous = [r for r in recipes if len({c.repo_path for c in locations[r]}) > 1]
    resolved: dict[str, Path | None] = {}
    if ambiguous:
        try:
            answer = resolve_provider(cfg, kas_yaml, ambiguous)
            # `or {}` would drop an empty answer's run_id, so test for None only.
            resolved = {} if answer is None else answer
        except Exception as exc:  # noqa: BLE001 - a lookup failure must never fail the refresh
            warnings.append(
                f"could not ask bitbake which layer built {', '.join(ambiguous)}: {exc}; "
                "recorded the first layer of each"
            )
    for recipe in recipes:
        # The recipe map records the recipe; the multiconfig only located its build output.
        _mc, bare = feed_refresh_recipes.split_multiconfig(recipe)
        pd = pkgdata[recipe]
        names = [n for n in pd.packages if n in rpms]
        files = [f for n in names for f in rpms[n]]
        candidates = locations[recipe]
        built = _provider_of(resolved.get(recipe), candidates)
        loc = built or candidates[0]
        layer, commit = loc.repo_path.name, _layer_commit(loc, hashes)
        if len(candidates) > 1:
            # Layers of one repository (meta-oe and meta-python in meta-openembedded)
            # share a single commit, so only layers in different repositories make it unknown.
            spans = len({c.repo_path for c in candidates}) > 1
            if built is None and spans:
                commit = None
            note = ""
            if commit is None:
                if built is None and spans:
                    note = " with a null layer_commit because the layers span several repositories"
                else:
                    note = f" with a null layer_commit because the commit of {layer} could not be determined"
            tail = ""
            if not spans:
                tail = "; the layers share one repository, so bitbake was not asked which built it"
            elif built is None:
                tail = "; bitbake could not answer which layer built it"
                run_id = getattr(resolved, "run_id", None)
                if run_id:
                    tail += f"; see recipe-files.err in the recipe_files run {run_id} (bakar log --run {run_id})"
            warnings.append(
                f"recipe {recipe} is provided by layers {', '.join(c.layer for c in candidates)}; "
                f"recorded {layer}{note}{tail}"
            )
        try:
            probe = feed_delta.entry_from_package_files(
                recipe=bare,
                package_files=files,
                packages=names,
                layer=layer,
                epoch=pd.epoch,
                srcrev=None,
                layer_commit=commit,
                machine=machine,
                release=release,
                task_hash=None,
            )
        except ValueError as exc:
            raise feed_refresh.RefreshFailedError(f"{exc}; the previous delta is untouched") from exc
        task_hash = feed_delta.read_task_hash(
            feed_refresh_recipes.recipe_tmpdir(tmpdir, recipe) / "stamps", pd.built_as or bare, probe.pv
        )
        entries.append(
            dataclasses.replace(probe, task_hash=task_hash, srcrev=feed_refresh_recipes._srcrev_of(probe.pv))
        )
    return entries, tuple(warnings)


def _check_delta_guards(req: feed_refresh.RefreshRequest) -> None:
    """Run the refresh guards for the delta root, then for the work root."""
    for root in (req.delta_root, req.work_root):
        feed_refresh.check_guards(
            workspace=req.cfg.workspace,
            feed_root=req.feed_root,
            sync_stage_root=req.sync_stage_root,
            delta_stage_root=root,
            release=req.release,
            channel=req.channel,
            user_config=req.user_config,
        )


def _locate_recipes(
    req: feed_refresh.RefreshRequest,
    recipes: tuple[str, ...],
    locate_recipe: Callable[[BuildConfig, str], list[feed_refresh_recipes.RecipeLocation]],
) -> dict[str, list[feed_refresh_recipes.RecipeLocation]]:
    """The layers that provide each recipe; raises when a recipe is in none of them."""
    locations = {r: locate_recipe(req.cfg, feed_refresh_recipes.split_multiconfig(r)[1]) for r in recipes}
    unknown = [r for r in recipes if not locations[r]]
    if unknown:
        conf = getattr(req.cfg, "bblayers_conf", None)
        hint = ""
        if isinstance(conf, Path) and not conf.is_file():
            hint = (
                f" ({conf} does not exist, so the layers could not be read; this build directory has not been "
                "built here. A dispatched build names its directory with BAKAR_WORKTREE_BUILD_DIR - set the "
                "same value, or run from the worktree that built it)"
            )
        raise feed_refresh.RefreshFailedError(
            f"recipe not found in the configured layers: {', '.join(unknown)}{hint}; nothing was built"
        )
    return locations


def _settle_publish_pair(
    req: feed_refresh.RefreshRequest,
    *,
    codename: str | None,
    deploy: Path,
    built: str,
    requested_release: str | None,
    requested_channel: str | None,
    requested_base_release: str | None,
    requested_base_channel: str | None,
) -> tuple[feed_refresh.RefreshRequest, tuple[str, ...], tuple[str, ...]]:
    """The request under the release and channel the build settled on, with its warnings and notes.

    Raises before anything is published. The caller runs the guards again when the pair changed.
    """
    from_codename = feed_consolidate.release_channel_of(codename)
    if not codename:
        # pair_check refused this before bitbake started; kept as a backstop for a builder that skips it. The
        # build was feed-ready, so image test data may be left from an older full build; do not read it.
        backstop = feed_consolidate.publish_pair_refusal(None, None, requested_release, requested_channel)
        if backstop is not None:
            raise feed_refresh.RefreshFailedError(f"{backstop}; the previous delta is untouched")
    declared_release, declared_channel = (
        from_codename
        if from_codename[0] is not None or not codename
        else feed_consolidate.declared_release_channel(deploy.parent, built)
    )
    pair_release, pair_channel, pair_warnings = feed_refresh.resolve_publish_pair(
        declared_release, declared_channel, requested_release, requested_channel
    )
    notes: tuple[str, ...] = ()
    if pair_release is None and pair_channel is None:
        notes = (
            f"the build declares no release or channel and none was given; publishing under "
            f"{req.release}/{req.channel}",
        )
    else:
        release = pair_release or req.release
        channel = pair_channel or req.channel
        req = dataclasses.replace(
            req,
            release=release,
            channel=channel,
            base_release=requested_base_release or release,
            base_channel=requested_base_channel or channel,
        )
        if from_codename[0] is not None:
            # A typed release that differs was refused above, so only a typed channel can replace a part.
            typed_channel = requested_channel is not None and requested_channel != from_codename[1]
            notes = (
                f"the build's DISTRO_CODENAME is {from_codename[0]}/{from_codename[1]}"
                + ("; the typed channel replaces its channel" if typed_channel else ""),
            )
    return req, pair_warnings, notes


def run_refresh(
    req: feed_refresh.RefreshRequest,
    *,
    builder: Callable[..., BuildResult] | None = None,
    locate_recipe: Callable[
        [BuildConfig, str], list[feed_refresh_recipes.RecipeLocation]
    ] = feed_refresh_recipes.find_recipes,
    resolve_provider: ResolveProvider | None = None,
    requested_release: str | None = None,
    requested_channel: str | None = None,
    requested_base_release: str | None = None,
    requested_base_channel: str | None = None,
) -> feed_refresh.RefreshResult:
    """Build the named recipes and replace the delta with exactly their packages.

    Order is the contract. The guards and the unknown-recipe check run before the
    build; the map-staleness check, the empty-output check and every manifest
    entry (including the version-release agreement of a recipe's files) run after
    it, and only then is anything published. The delta and its stage are written
    into fresh ``.new`` siblings, ``delta.json`` and ``recipe-map.json`` included,
    and swapped into place last, so a refused or failed refresh, at any step,
    leaves the previous delta in place.

    The workspace is ``cfg.workspace`` for the build and the live-build guard
    alike; ``cfg.bsp_root`` is a build directory inside it for meta-avocado and
    is not a workspace. The tmpdir, deploy and stamps directories are the cfg's
    own, which is where a build launched against that workspace writes.
    """
    recipes = tuple(dict.fromkeys(req.recipes))
    if not recipes:
        raise feed_refresh.RefreshFailedError("name at least one recipe to build; nothing was built")
    try:
        selection = feed_ready.select(recipes)
    except feed_ready.FeedReadyError as exc:
        raise feed_refresh.RefreshFailedError(f"{exc}; nothing was built") from exc
    feed_refresh.check_typed_pair(requested_release, requested_channel)
    build = builder or bitbake_cmd.build_targets
    workspace = req.cfg.workspace
    try:
        feed_lock.validate_timeout()
    except ValueError as exc:
        raise feed_refresh.RefreshFailedError(f"{exc}; nothing was built") from exc
    with feed_refresh.refresh_lock(req.feed_root):
        _check_delta_guards(req)
        # Before the build, so that a build that fails still leaves a delta to serve.
        _warn_of_old_named_delta(req.delta_root)
        feed_refresh._restore_interrupted_swap(req)
        scripts = feed_ops.scripts_dir(req.kas_yaml)
        if scripts is None:
            raise feed_refresh.RefreshFailedError(
                f"meta-avocado scripts not found for {req.kas_yaml}; nothing was built"
            )
        locations = _locate_recipes(req, recipes, locate_recipe)

        tmpdir = req.cfg.resolved_tmpdir
        deploy = feed_ops.deploy_dir(req.cfg)
        before = feed_refresh_recipes._rpm_snapshot(deploy)

        def pair_check(codename: str | None) -> str | None:
            # Runs inside build_targets' open RunLogger, so check_no_live_build would refuse this very run.
            # A build with no usable codename arrives as None: the rule then needs both options typed.
            declared = feed_consolidate.release_channel_of(codename)
            refusal = feed_consolidate.publish_pair_refusal(*declared, requested_release, requested_channel)
            if refusal is not None:
                return refusal
            release = requested_release if requested_release is not None else declared[0]
            channel = requested_channel if requested_channel is not None else declared[1]
            if (release, channel) == (req.release, req.channel):
                return None
            assert release is not None and channel is not None  # publish_pair_refusal accepted the pair
            try:
                for root in (req.delta_root, req.work_root):
                    feed_refresh.check_stage_root(root, feed_root=req.feed_root, sync_stage_root=req.sync_stage_root)
                    feed_refresh.check_no_mirror_markers(feed.channel_root(root, release=release, channel=channel))
            except (feed_refresh.RefreshRefusedError, feed_refresh.RefreshFailedError) as exc:
                return str(exc)
            return None

        result = build(
            [feed_ready.TARGET],
            kas_yaml=str(req.kas_yaml),
            workspace=workspace,
            feed_selection=selection,
            pair_check=pair_check,
        )
        if result.refusal:
            raise feed_refresh.RefreshFailedError(f"{result.refusal}; the previous delta is untouched")
        if result.exit_code != 0:
            raise feed_refresh.RefreshFailedError(
                f"build failed (exit {result.exit_code}, run {result.run_id}); the previous delta is untouched"
            )

        try:
            pkgdata = {r: feed_refresh_recipes.read_recipe_pkgdata(tmpdir, r) for r in recipes}
            own_names = frozenset(n for pd in pkgdata.values() for n in pd.packages)
            stale = feed_refresh_recipes.stale_map_message(deploy, own_names, before)
        except OSError as exc:
            raise feed_refresh.RefreshFailedError(
                f"could not read the build output: {exc}; the previous delta is untouched"
            ) from exc
        if stale:
            raise feed_refresh.RefreshFailedError(f"{stale}; the previous delta is untouched")
        rpms = feed_refresh_recipes.pin_recipe_rpms(deploy, feed_refresh_recipes.rpm_files(deploy), recipes, pkgdata)
        missing = [r for r, pd in pkgdata.items() if not any(n in rpms for n in pd.packages)]
        if missing:
            raise feed_refresh.RefreshFailedError(
                f"the build produced no packages for {', '.join(missing)}; the previous delta is untouched"
            )
        built = feed_ops.built_machine(req.cfg)
        try:
            machine = feed_refresh_recipes.target_slug(built, deploy)
        except UnicodeDecodeError as exc:
            raise feed_refresh.RefreshFailedError(
                f"{feed_filter.REPO_MAP_NAME} is not valid UTF-8 ({exc.reason} at byte {exc.start}); "
                "the previous delta is untouched"
            ) from exc
        guarded = (req.release, req.channel)
        req, pair_warnings, notes = _settle_publish_pair(
            req,
            codename=result.codename,
            deploy=deploy,
            built=built,
            requested_release=requested_release,
            requested_channel=requested_channel,
            requested_base_release=requested_base_release,
            requested_base_channel=requested_base_channel,
        )
        if (req.release, req.channel) != guarded:
            _check_delta_guards(req)
        entries, build_warnings = build_entries(
            req.cfg,
            req.kas_yaml,
            req.release,
            recipes=recipes,
            pkgdata=pkgdata,
            rpms=rpms,
            tmpdir=tmpdir,
            machine=machine,
            locations=locations,
            resolve_provider=resolve_provider or _real_resolve_provider,
        )

        sync, channel_dir = feed_refresh.publish_delta(
            req,
            deploy=deploy,
            scripts=scripts,
            own_names=own_names,
            rpms=rpms,
            entries=entries,
            recipes=recipes,
            run_id=result.run_id,
        )
    return feed_refresh.RefreshResult(
        channel_dir=channel_dir,
        run_id=result.run_id,
        recipes=recipes,
        sync=sync,
        entries=entries,
        warnings=(*pair_warnings, *build_warnings),
        release=req.release,
        channel=req.channel,
        notes=notes,
    )
