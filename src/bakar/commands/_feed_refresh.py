"""Guards and pipeline for ``bakar feed refresh``.

A refresh wipes and rewrites the delta channel directory, so it must not run
beside another refresh, beside a build that is writing the same workspace, over a
mirrored repository, or with a stage root that is really the synced feed. Every
refusal here raises before the caller writes anything; the lock file, a sibling
of the synced feed root, is the only file created ahead of them.

:func:`run_refresh` is the pipeline behind the guards: build the named recipes,
publish only their packages head-only into the delta root, and record what was
built in ``delta.json`` and ``recipe-map.json``.
"""

from __future__ import annotations

import dataclasses
import errno
import fcntl
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast

from bakar import (
    feed,
    feed_consolidate,
    feed_delta,
    feed_filter,
    feed_lock,
    feed_ops,
    feed_preflight,
    feed_ready,
    layers,
    run_discovery,
)
from bakar.commands import bitbake as bitbake_cmd
from bakar.fmt import neutralize
from bakar.gitutil import run_git
from bakar.kas import _bblayers_bodies

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

    from bakar.commands.bitbake import BuildResult
    from bakar.config import BuildConfig
    from bakar.diagnostics import CheckResult
    from bakar.user_config import UserConfig

LOCK_SUFFIX = "-delta.lock"
# Where :func:`_swap_in` puts the served tree while the new one takes its place.
_ASIDE_PREFIX = ".bakar-aside-"
# What is left of a name such as ".old" or "..old": `with_name` refuses these.
_NOT_A_CHANNEL = ("", ".", "..")

# Lock files this process holds, resolved; see :func:`refresh_lock`.
_held_locks: set[Path] = set()


class RefreshRefusedError(RuntimeError):
    """A refresh guard refused; the message names the cause and the way out."""


def lock_path(feed_dir: Path) -> Path:
    """The refresh lock for ``feed_dir``: a sibling file, so the synced root is never written."""
    return feed_dir.parent / f"{feed_dir.name}{LOCK_SUFFIX}"


@contextmanager
def refresh_lock(feed_dir: Path) -> Generator[None]:
    """Hold an exclusive non-blocking POSIX lock on the sibling :func:`lock_path` of ``feed_dir``.

    The lock cannot exist before its file does, so the file is opened (created
    when absent) and locked in one step, and nothing else is written first. It
    sits beside the synced feed root rather than inside it: the refresh must not
    write into that root, and the file would otherwise be served with the feed.
    A second holder is refused rather than queued: the second refresh would wipe
    the delta the first is still building.

    It is ``fcntl.lockf`` and not ``flock`` so that it excludes a refresh on
    another host over NFS; :mod:`bakar.feed_lock` has the reasoning. A POSIX
    lock belongs to the process: a second ``lockf`` here would succeed, and
    closing any descriptor of the file drops the lock. A path this process
    already holds is therefore refused before the file is opened, and closing
    the file is what releases the lock.
    """
    path = lock_path(feed_dir)
    key = path.resolve()
    refusal = f"another refresh holds {path}; wait for it to finish, then retry"
    if key in _held_locks:
        raise RefreshRefusedError(refusal)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as fh:
        try:
            fcntl.lockf(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EACCES):
                raise
            raise RefreshRefusedError(refusal) from exc
        _held_locks.add(key)
        try:
            yield
        finally:
            _held_locks.discard(key)


def check_stage_root(delta_stage_root: Path, *, feed_root: Path, sync_stage_root: Path) -> None:
    """Refuse a delta stage root that resolves to what ``feed sync`` publishes or stages.

    The refresh wipes its stage root. Resolved, so a symlink onto the synced
    feed does not slip past a string comparison.
    """
    resolved = delta_stage_root.resolve()
    if resolved == feed_root.resolve():
        raise RefreshRefusedError(
            f"the delta stage root {delta_stage_root} resolves to the synced feed root {feed_root}; "
            "a refresh would wipe the published packages"
        )
    if resolved == sync_stage_root.resolve():
        raise RefreshRefusedError(
            f"the delta stage root {delta_stage_root} resolves to the synced stage root {sync_stage_root}; "
            "a refresh would wipe the packages `feed sync` accumulated"
        )


def check_no_mirror_markers(channel_dir: Path) -> None:
    """Refuse when any sub-repository under the delta channel directory is a mirror."""
    if not channel_dir.is_dir():
        return
    marked = sorted(p.parent for p in channel_dir.rglob(feed.MIRROR_MARKER))
    if marked:
        raise RefreshRefusedError(
            f"{marked[0]} carries {feed.MIRROR_MARKER}, so `bakar feed mirror` created it; "
            "a refresh would replace another publisher's metadata. Choose another feed root "
            "or remove the mirrored repository"
        )


def check_no_live_build(workspace: Path, *, user_config: UserConfig | None = None) -> None:
    """Refuse while a build is running in the workspace.

    A running build rewrites the deploy tree the refresh stages from.
    """
    live = run_discovery.live_workspace_runs(workspace, user_config=user_config)
    if live:
        names = ", ".join(c.run_dir.name for c in live)
        raise RefreshRefusedError(
            f"a build is running in {workspace} ({names}); wait for it or `bakar stop` it, then retry"
        )


def check_guards(
    *,
    workspace: Path,
    feed_root: Path,
    sync_stage_root: Path,
    delta_stage_root: Path,
    release: str,
    channel: str,
    user_config: UserConfig | None = None,
) -> None:
    """Run every refusal check, cheapest and least stateful first. Writes nothing."""
    check_stage_root(delta_stage_root, feed_root=feed_root, sync_stage_root=sync_stage_root)
    check_no_live_build(workspace, user_config=user_config)
    check_no_mirror_markers(feed.channel_root(delta_stage_root, release=release, channel=channel))


def preflight_results(
    *,
    scripts: Path | None,
    deploy_dir: Path | None,
    roots: feed.FeedRoots | None,
    release: str,
    channel: str,
) -> list[CheckResult]:
    """Preflight that works before a first build.

    ``deploy_dir=None`` skips the build-output checks, since the refresh builds
    first and a deploy tree does not exist yet. Pass the deploy directory after
    the build to run ``check_build_output`` and the freshness checks. A missing
    scripts checkout is reported in both phases.
    """
    results = feed_preflight.preflight(
        roots=roots,
        build=feed_preflight.PreflightBuild(deploy_dir=deploy_dir, scripts=scripts, release=release, channel=channel),
    )
    if scripts is None and deploy_dir is None:
        results.extend(feed_preflight.check_scripts(None))
    return results


class RefreshFailedError(RuntimeError):
    """The refresh could not complete; the message says what was missing and what was left untouched."""


@dataclass(frozen=True, kw_only=True, slots=True)
class RefreshRequest:
    """One refresh: what to build, where the delta lands, and what it was built against.

    ``delta_root`` is the feed root the delta is published into and ``work_root``
    is the stage root the publish unions into; both are wiped (their
    ``release/channel`` directory only) before the new delta is written.
    ``feed_root`` and ``sync_stage_root`` are the ordinary sync's roots, named so
    the guards can refuse a delta root that aliases them. ``base_*`` describe the
    published feed the delta was built against and come from the caller.
    """

    cfg: BuildConfig
    kas_yaml: Path
    recipes: tuple[str, ...]
    feed_root: Path
    sync_stage_root: Path
    delta_root: Path
    work_root: Path
    release: str = feed.DEFAULT_RELEASE
    channel: str = feed.DEFAULT_CHANNEL
    base_release: str = feed.DEFAULT_RELEASE
    base_channel: str = feed.DEFAULT_CHANNEL
    base_snapshot_id: str | None = None
    snapshot: bool = False
    user_config: UserConfig | None = None


@dataclass(frozen=True, slots=True)
class RefreshResult:
    channel_dir: Path
    run_id: str
    recipes: tuple[str, ...]
    sync: dict[str, object]
    entries: list[feed_delta.RecipeEntry]
    warnings: tuple[str, ...] = ()
    # The pair the delta was published under; a remote refresh takes it from the build.
    release: str | None = None
    channel: str | None = None
    notes: tuple[str, ...] = ()


def check_typed_pair(requested_release: str | None, requested_channel: str | None) -> None:
    """Refuse a typed release or channel that is not one directory name.

    Both become directory names under the delta root, and the remote path applies
    the same rule. Callers run it before building, because a malformed value is
    knowable without the build.
    """
    for what, value in (("release", requested_release), ("channel", requested_channel)):
        if value is not None and (value in {"", ".", ".."} or any(c in value for c in "/\\\0")):
            raise RefreshFailedError(f"requested {what} {value!r} is not a single directory name; nothing was built")


def resolve_publish_pair(
    declared_release: str | None,
    declared_channel: str | None,
    requested_release: str | None,
    requested_channel: str | None,
) -> tuple[str | None, str | None, tuple[str, ...]]:
    """Pick the (release, channel) a delta is published under, plus any warnings.

    A requested release that differs from a declared one is refused: repository
    metadata stays separate per release. A requested channel that differs from a
    declared one is kept with a warning, since consumers must name the delta path.
    """
    check_typed_pair(requested_release, requested_channel)
    declared = f"{declared_release or '-'}/{declared_channel or '-'}"
    if requested_release is not None and declared_release and requested_release != declared_release:
        raise RefreshFailedError(
            f"requested release {requested_release} but the build declares {declared}; "
            "repository metadata stays separate per release; the previous delta is untouched"
        )
    warnings: tuple[str, ...] = ()
    if requested_channel is not None and declared_channel and requested_channel != declared_channel:
        warnings = (
            f"requested channel {requested_channel} but the build declares {declared}; "
            "consumers must name this delta's path",
        )
    release = requested_release if requested_release is not None else declared_release
    channel = requested_channel if requested_channel is not None else declared_channel
    return release or None, channel or None, warnings


_LAYER_DIRS = ("layers", "sources")


@dataclass(frozen=True, slots=True)
class RecipeLocation:
    """A recipe file, its layer directory name, and the layer repository that holds it.

    The recipe map records ``repo_path.name`` (``meta-openembedded``), not
    ``layer`` (``meta-oe``): consumers key layers by repository directory.
    """

    path: Path
    layer: str
    repo_path: Path


def _is_pruned(name: str) -> bool:
    """Directories a recipe scan skips: git metadata and bitbake ``tmp`` trees."""
    return name == ".git" or name == "tmp" or name.startswith(("tmp-", "tmp_"))


def _git_toplevel(path: Path) -> Path:
    """The git repository root holding ``path``, else ``path`` itself."""
    out = run_git(["git", "-C", str(path), "rev-parse", "--show-toplevel"])
    if out is None or out.returncode != 0 or not out.stdout.strip():
        return path
    return Path(out.stdout.strip()).resolve()


def _bblayers_layers(cfg: BuildConfig) -> list[tuple[str, Path, Path]]:
    """Layers named by the build's ``conf/bblayers.conf``, as ``(layer, layer_dir, repo)``.

    ``${TOPDIR}`` is the build directory that holds ``conf/`` (the file's
    grandparent), and a token such as ``${TOPDIR}/../../meta-oe`` is normalized,
    symlinks followed, and de-duplicated by real path. ``layer`` is the layer
    directory's name (``meta-oe``); ``repo`` is that directory's git toplevel
    (the ``meta-openembedded`` checkout), which is what the layer commit names.
    Returns ``[]`` when the file is absent or unreadable.
    """
    conf = getattr(cfg, "bblayers_conf", None)
    if not isinstance(conf, Path) or not conf.is_file():
        return []
    topdir = str(conf.parent.parent)
    try:
        bodies = _bblayers_bodies(conf)
    except OSError:
        return []
    seen: set[Path] = set()
    found: list[tuple[str, Path, Path]] = []
    for body in bodies:
        for token in body.split():
            layer_dir = Path(os.path.normpath(token.replace("${TOPDIR}", topdir))).resolve()
            if layer_dir in seen or not layer_dir.is_dir():
                continue
            seen.add(layer_dir)
            found.append((layer_dir.name, layer_dir, _git_toplevel(layer_dir)))
    return found


def _convention_layers(cfg: BuildConfig) -> list[tuple[str, Path, Path]]:
    """Layer repositories under the ``layers/`` and ``sources/`` conventions, as ``(layer, dir, repo)``.

    The fallback for a workspace with no ``bblayers.conf`` yet. Both the
    workspace and ``bsp_root`` are searched, which differ for meta-avocado
    (``bsp_root`` is a ``build-<stem>`` directory inside the workspace). A BYO
    build with neither directory scans ``bsp_root`` itself.
    """
    seen: set[Path] = set()
    found: list[tuple[str, Path, Path]] = []
    for base in dict.fromkeys((cfg.workspace, cfg.bsp_root)):
        for dirname in _LAYER_DIRS:
            root = base / dirname
            if not root.is_dir():
                continue
            try:
                entries = sorted(root.iterdir())
            except OSError:
                continue
            for entry in entries:
                real = entry.resolve()
                if entry.is_dir() and real not in seen:
                    seen.add(real)
                    found.append((entry.name, real, real))
    return found or [(cfg.bsp_root.name, cfg.bsp_root.resolve(), cfg.bsp_root.resolve())]


def find_recipes(cfg: BuildConfig, recipe: str) -> list[RecipeLocation]:
    """Locate ``<recipe>.bb`` or ``<recipe>_<version>.bb`` in every layer that provides it.

    One location per layer, in layer order. The layers come from
    ``bblayers.conf``; the ``layers/`` and ``sources/`` conventions are used
    only when that file does not exist.
    """
    exact, prefix = f"{recipe}.bb", f"{recipe}_"
    found: list[RecipeLocation] = []
    for layer, layer_dir, repo in _bblayers_layers(cfg) or _convention_layers(cfg):
        hit = _recipe_in_layer(layer_dir, exact, prefix)
        if hit is not None:
            found.append(RecipeLocation(path=hit, layer=layer, repo_path=repo))
    return found


def _recipe_in_layer(layer_dir: Path, exact: str, prefix: str) -> Path | None:
    visited: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(layer_dir, followlinks=True):
        real = os.path.realpath(dirpath)
        if real in visited:
            dirnames[:] = []
            continue
        visited.add(real)
        dirnames[:] = sorted(d for d in dirnames if not _is_pruned(d))
        for name in sorted(filenames):
            if name == exact or (name.startswith(prefix) and name.endswith(".bb")):
                return Path(dirpath) / name
    return None


def _read_pkgdata(path: Path) -> dict[str, str]:
    """Parse a bitbake pkgdata file of ``KEY: value`` lines; later keys win."""
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        key, sep, value = line.partition(": ")
        if sep:
            out[key] = value
    return out


@dataclass(frozen=True, slots=True)
class RecipePkgdata:
    packages: list[str]
    epoch: int
    # The pkgdata name the packages were read under: the recipe, or ``nativesdk-<recipe>`` when only that was built.
    built_as: str = ""
    # RPM name to the (version, release) its file must carry; filled for an ``mc:`` recipe only (pin_recipe_rpms).
    versions: dict[str, tuple[str, str]] = dataclasses.field(default_factory=dict)


def split_multiconfig(recipe: str) -> tuple[str | None, str]:
    """Split ``mc:<multiconfig>:<recipe>`` into its multiconfig and bare recipe name.

    A name without the ``mc:`` prefix belongs to the primary multiconfig, so its
    multiconfig is None. A malformed ``mc:`` name is refused rather than read as
    a recipe called ``mc``.
    """
    try:
        return feed_ready.split_recipe_name(recipe)
    except feed_ready.FeedReadyError as exc:
        raise RefreshFailedError(str(exc)) from exc


def recipe_tmpdir(tmpdir: Path, recipe: str) -> Path:
    """The TMPDIR the recipe was built in: ``tmpdir`` itself, or ``tmp-<multiconfig>`` beside it.

    ``tmp-<multiconfig>`` is the convention the multiconfig files set (``TMPDIR =
    "${TOPDIR}/tmp-<name>"``); bitbake is not asked, so a multiconfig with another
    TMPDIR is reported missing by :func:`read_recipe_pkgdata` rather than guessed.
    """
    mc, _name = split_multiconfig(recipe)
    return tmpdir if mc is None else tmpdir.parent / f"tmp-{mc}"


def read_recipe_pkgdata(tmpdir: Path, recipe: str) -> RecipePkgdata:
    """Read a built recipe's RPM package names and epoch from ``pkgdata``.

    ``pkgdata/<pkgarch>/<recipe>`` lists ``PACKAGES``; a package renamed at
    packaging time (``PKG:<pkg>``) is published under the new name, so the
    runtime file decides the RPM name. Without pkgdata the recipe's own name is
    the only name that can be assumed. The recipe file carries no layer or
    directory information, so neither is read here.

    A BBCLASSEXTEND recipe built only as ``nativesdk-<recipe>`` has no pkgdata
    under its own name; the ``nativesdk-<recipe>`` file is read instead, and its
    package names already carry the prefix. A recipe with its own pkgdata never
    looks at the variant.

    ``recipe`` may be ``mc:<multiconfig>:<recipe>``; its pkgdata is then read
    from that multiconfig's TMPDIR (:func:`recipe_tmpdir`), and a missing tree or
    recipe file is refused naming the multiconfig and the path, never assumed.
    A plain name reads only the primary TMPDIR, even when an alternate
    multiconfig built a recipe of the same name for another kernel: name that
    one with the ``mc:`` form.

    For an ``mc:`` recipe each package's ``PKGV`` and ``PKGR`` are recorded too,
    as the version and release its RPM file name carries (``package_rpm`` turns
    a dash into ``+``), so :func:`pin_recipe_rpms` can pick that file when
    another kernel multiconfig publishes the same unversioned package name.
    """
    mc, name = split_multiconfig(recipe)
    pkgdata_dir = recipe_tmpdir(tmpdir, recipe) / "pkgdata"
    if mc is not None and not pkgdata_dir.is_dir():
        raise RefreshFailedError(
            f"multiconfig {mc} has no package data at {pkgdata_dir}; the previous delta is untouched"
        )
    built_as = name
    recipe_files = sorted(p for p in pkgdata_dir.glob(f"*/{built_as}") if p.is_file())
    if not recipe_files:
        built_as = f"nativesdk-{name}"
        recipe_files = sorted(p for p in pkgdata_dir.glob(f"*/{built_as}") if p.is_file())
    if not recipe_files:
        if mc is not None:
            raise RefreshFailedError(
                f"multiconfig {mc} has no package data for {name} under {pkgdata_dir}; the previous delta is untouched"
            )
        return RecipePkgdata(packages=[name], epoch=0, built_as=name)
    data = _read_pkgdata(recipe_files[0])
    runtime = recipe_files[0].parent / "runtime"
    names: list[str] = []
    versions: dict[str, tuple[str, str]] = {}
    epoch = 0
    for pkg in data.get("PACKAGES", "").split() or [built_as]:
        rt = runtime / pkg
        rpm_name = pkg
        rt_data = _read_pkgdata(rt) if rt.is_file() else {}
        if rt_data:
            rpm_name = rt_data.get(f"PKG:{pkg}", pkg).strip() or pkg
            if pkg == built_as and rt_data.get("PKGE", "").strip().isdigit():
                epoch = int(rt_data["PKGE"])
        if mc is not None:
            pkgv, pkgr = (
                (rt_data.get(f"{var}:{pkg}") or rt_data.get(var, "")).strip().replace("-", "+")
                for var in ("PKGV", "PKGR")
            )
            if not pkgv or not pkgr:
                raise RefreshFailedError(
                    f"multiconfig {mc} package data {rt} carries no PKGV and PKGR, so the RPM of {rpm_name} "
                    "cannot be told from another kernel's; the previous delta is untouched"
                )
            versions[rpm_name] = (pkgv, pkgr)
        if rpm_name not in names:
            names.append(rpm_name)
    return RecipePkgdata(packages=names, epoch=epoch, built_as=built_as, versions=versions)


def _layer_commit(loc: RecipeLocation, hashes: list[layers.LayerHash]) -> str | None:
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


def _srcrev_of(pv: str) -> str | None:
    """The abbreviated source revision of a ``+git`` version, else None.

    A recipe following a git branch has ``PKGV`` of the form
    ``3.5.0+git0+0123abcd``: the hash is the text after the last ``+``. A release
    version carries none, and nothing else in the deploy tree records one.
    """
    if "+git" not in pv:
        return None
    tail = pv.rsplit("+", 1)[1]
    return tail if re.fullmatch(r"[0-9a-f]{7,40}", tail) else None


_VersionKey = tuple[tuple[int, int, str], ...]


def _version_key(text: str) -> _VersionKey:
    """Order key for a version or release string, comparing digit runs numerically.

    Digit runs compare as integers and sort above letter runs; a longer string
    wins when it extends a shorter one. This approximates ``rpmvercmp`` for
    bitbake's ``<n>.<m>`` releases and dotted versions; it does not handle the
    ``~`` and ``^`` operators or epochs.
    """
    return tuple((1, int(tok), "") if tok.isdigit() else (0, 0, tok) for tok in re.findall(r"\d+|[A-Za-z]+", text))


def rpm_files(deploy: Path) -> dict[str, list[str]]:
    """Map RPM package name to the file names of its newest build in the deploy tree.

    A PR bump leaves ``foo-1.0-r0`` and ``foo-1.0-r1`` side by side; only the
    newest per (name, arch) is kept, so one recipe never publishes two builds.
    """
    best: dict[tuple[str, str], tuple[tuple[_VersionKey, _VersionKey], str]] = {}
    for rpm in sorted(deploy.glob("*/*.rpm")):
        try:
            nevra = feed_delta.parse_nevra(rpm.name)
        except ValueError:
            continue
        key = (_version_key(nevra.version), _version_key(nevra.release))
        slot = (nevra.name, nevra.arch)
        if slot not in best or key > best[slot][0]:
            best[slot] = (key, rpm.name)
    found: dict[str, list[str]] = {}
    for (name, _arch), (_key, filename) in sorted(best.items()):
        found.setdefault(name, []).append(filename)
    return found


def pin_recipe_rpms(
    deploy: Path, rpms: dict[str, list[str]], recipes: tuple[str, ...], pkgdata: dict[str, RecipePkgdata]
) -> dict[str, list[str]]:
    """``rpms`` with each ``mc:`` recipe's packages narrowed to the files of its own version-release.

    Every kernel multiconfig publishes ``kernel``, ``kernel-dev`` and the other
    unversioned names into the one merged deploy tree, so the newest file of
    such a name can be another kernel's. An ``mc:`` recipe therefore takes the
    file whose version and release equal its pkgdata's ``PKGV`` and ``PKGR``,
    and is refused, naming the files found, when none does. A plain recipe keeps
    the newest file, and with no ``mc:`` recipe ``rpms`` is returned as is. A
    package with no RPM at all is left out, as for any recipe. Two recipes that
    would publish different files under one name are refused.
    """
    if not any(pkgdata[r].versions for r in recipes):
        return rpms
    by_name: dict[str, list[tuple[str, str, str]]] = {}
    for rpm in sorted(deploy.glob("*/*.rpm")):
        try:
            nevra = feed_delta.parse_nevra(rpm.name)
        except ValueError:
            continue
        by_name.setdefault(nevra.name, []).append((nevra.version, nevra.release, rpm.name))
    pinned = dict(rpms)
    claims: dict[str, tuple[str, list[str]]] = {}
    for recipe in recipes:
        pd = pkgdata[recipe]
        for name in pd.packages:
            if name not in by_name:
                continue
            files = sorted(rpms[name])
            if name in pd.versions:
                version, release = pd.versions[name]
                files = sorted(f for v, r, f in by_name[name] if (v, r) == (version, release))
                if not files:
                    found = ", ".join(f for _v, _r, f in by_name[name])
                    raise RefreshFailedError(
                        f"package {name} of {recipe} has no RPM at version-release {version}-{release}; "
                        f"found {found}; the previous delta is untouched"
                    )
            owner, owned = claims.setdefault(name, (recipe, files))
            if owned != files:
                raise RefreshFailedError(
                    f"package {name} is claimed by both {owner} and {recipe} with different files "
                    f"({', '.join(owned)} and {', '.join(files)}); refresh them separately; "
                    "the previous delta is untouched"
                )
            pinned[name] = files
    return pinned


def _rpm_snapshot(deploy: Path) -> dict[str, int]:
    """Map ``<arch>/<file>`` to mtime in nanoseconds for every RPM in the deploy tree."""
    out: dict[str, int] = {}
    for rpm in deploy.glob("*/*.rpm"):
        try:
            out[f"{rpm.parent.name}/{rpm.name}"] = rpm.stat().st_mtime_ns
        except OSError:
            continue
    return out


def stale_map_message(deploy: Path, own_names: frozenset[str], before: dict[str, int]) -> str | None:
    """Refuse reason when ``avocado-repo.map`` predates packages that were there before the refresh.

    Spike 1.2 measured that a leaf-recipe build does not rewrite the map, so the
    map is always older than the refresh's own packages and comparing against
    them would refuse every refresh. For the same reason a runtime dependency
    this build rewrote is newer than the map without the map having been stale.
    The comparison therefore uses only RPMs that were already in the deploy tree
    before the build (``before``, from :func:`_rpm_snapshot`) and were not
    rewritten by it, excluding the recipes' own packages: a map older than those
    was stale before this refresh started.
    """
    repo_map = deploy / feed_filter.REPO_MAP_NAME
    if not repo_map.is_file():
        return None
    mtimes: list[int] = []
    for key, mtime in _rpm_snapshot(deploy).items():
        if before.get(key) != mtime:
            continue
        try:
            if feed_delta.parse_nevra(key.rpartition("/")[2]).name not in own_names:
                mtimes.append(mtime)
        except ValueError:
            continue
    if mtimes and repo_map.stat().st_mtime_ns < max(mtimes):
        return (
            f"{repo_map} is older than packages already in {deploy}, so a sync from it can omit them; "
            "rebuild an image or the avocado-complete target to rewrite the map, then retry"
        )
    return None


def _createrepo(repo: Path) -> None:
    """Write gzip-compressed ``repodata/`` for the RPMs under ``repo``, hrefs relative to ``repo``."""
    subprocess.run(["createrepo_c", "--general-compress-type", "gz", str(repo)], check=True)


def make_repos_self_contained(channel_dir: Path, stage_channel: Path, sync: dict[str, object]) -> list[str]:
    """Replace the pooled repositories ``feed.sync`` rendered with self-contained ones.

    ``render-pool-local`` writes ``repodata/`` whose ``location_href`` points at
    ``../../_pkgs/<aa>/<sha>.rpm``, outside the repository directory. A consumer
    that mounts one repository directory on its own (avocado-cli mounts a path
    feed at ``/run/avocado-feeds/paths/<name>``) cannot follow that. Each
    rendered repository (and each snapshot copy of it) therefore gets its staged
    RPMs hardlinked in under ``<arch>/`` (copied across filesystems), fresh
    ``createrepo_c`` metadata with hrefs relative to the repository directory, and
    the channel's ``_pkgs`` pool is dropped. The ordinary ``feed sync`` is not
    routed through here and keeps the pooled layout.

    A repository the build staged no RPMs for (the ``sdk`` repository of a
    target-only recipe) is removed rather than left as an empty one, and is
    left out of the returned list of repositories that now exist.
    """
    snapshot = sync.get("snapshot")
    kept_roots: list[str] = []
    for root in (str(r) for r in cast("list[object]", sync.get("repos", []))):
        staged = stage_channel / root
        rpms = sorted(staged.rglob("*.rpm")) if staged.is_dir() else []
        subpaths = [root] if not snapshot else [root, f"snapshots/{snapshot}/{root}"]
        for sub in subpaths:
            repo = channel_dir / sub
            if not rpms:
                _wipe(repo)
                _prune_empty_parents(repo.parent, channel_dir)
                continue
            _wipe(repo / "repodata")
            for rpm in rpms:
                dest = repo / rpm.relative_to(staged)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.unlink(missing_ok=True)
                feed_filter.link_or_copy(rpm, dest)
            _createrepo(repo)
        if rpms:
            kept_roots.append(root)
    _wipe(channel_dir / "_pkgs")
    return kept_roots


def _prune_empty_parents(path: Path, stop: Path) -> None:
    """Remove ``path`` and its parents up to, not including, ``stop`` while each is empty."""
    while path != stop and stop in path.parents:
        try:
            path.rmdir()
        except OSError:
            return
        path = path.parent


def target_slug(machine: str, deploy: Path) -> str:
    """The avocado target slug a build publishes under ``target/<slug>``.

    The recipe map and the repository root must name the same target, and
    ``cfg.machine`` is the MACHINE/package-arch name (``avocado-qemux86-64``),
    not that slug (``qemux86-64``). The slug is what ``feed.pointer_machines``
    derives from the build's own ``avocado-repo.map``; with several targets the
    one equal to, or a suffix of, the machine name wins. A missing or empty map
    leaves the machine name, the only thing known then.
    """
    try:
        slugs = feed.pointer_machines(feed.parse_repo_map(deploy / feed_filter.REPO_MAP_NAME))
    except OSError:
        return machine
    if len(slugs) == 1:
        return slugs[0]
    for slug in slugs:
        if slug == machine or machine.endswith(f"-{slug}"):
            return slug
    return machine


def _wipe(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


def _sibling(path: Path, suffix: str) -> Path:
    return path.with_name(path.name + suffix)


def _swap_in(new: Path, final: Path) -> Path | None:
    """Move ``new`` to ``final``, setting any existing ``final`` aside. Returns the aside path."""
    final.parent.mkdir(parents=True, exist_ok=True)
    aside = None
    if final.exists():
        aside = final.with_name(_ASIDE_PREFIX + final.name)
        _wipe(aside)
        final.rename(aside)
    try:
        new.rename(final)
    except OSError:
        if aside is not None:
            aside.rename(final)
        raise
    return aside


def _swap_all(pairs: list[tuple[Path, Path]]) -> None:
    """Swap every ``(new, final)`` pair into place, or restore every old directory and re-raise."""
    done: list[tuple[Path, Path | None]] = []
    try:
        for new, final in pairs:
            done.append((final, _swap_in(new, final)))
    except BaseException:
        for final, aside in reversed(done):
            _wipe(final)
            if aside is not None:
                aside.rename(final)
        raise
    for _final, aside in done:
        if aside is not None:
            _wipe(aside)


def _set_aside_trees(root: Path) -> list[tuple[Path, Path]]:
    """``(aside, final)`` of every set-aside channel tree below ``root`` whose own place is empty.

    Only :func:`_swap_in`'s own name counts: a channel or a hand-made copy that
    merely looks old is left alone.
    """
    pattern = feed.channel_root(Path(), release="*", channel=f"{_ASIDE_PREFIX}*")
    pairs = [
        (aside, aside.with_name(aside.name.removeprefix(_ASIDE_PREFIX)))
        for aside in sorted(root.glob(str(pattern)))
        if aside.name.removeprefix(_ASIDE_PREFIX) not in _NOT_A_CHANNEL
    ]
    return [(aside, final) for aside, final in pairs if aside.is_dir() and not final.exists(follow_symlinks=False)]


def _warn_of_old_named_delta(delta_root: Path) -> None:
    """Point at a ``<channel>.old`` delta whose channel is missing, and leave it where it is.

    A released bakar used that name for the tree it set aside, but so can a
    person, so only they can tell whether it should come back.
    """
    from bakar.commands import console

    pattern = feed.channel_root(Path(), release="*", channel="*.old")
    for old in sorted(delta_root.glob(str(pattern))):
        channel = old.name.removesuffix(".old")
        if channel in _NOT_A_CHANNEL:
            continue
        final = old.with_name(channel)
        if (old / "delta.json").is_file() and not final.exists(follow_symlinks=False):
            console.print(
                f"[yellow]{neutralize(final)} is missing and {neutralize(old.name)} holds a delta; "
                f"if an interrupted refresh left it, restore it with: "
                # -T: once a later publish has created the channel, do not move the old tree into it.
                f"mv -T {neutralize(shlex.quote(str(old)))} {neutralize(shlex.quote(str(final)))}[/]",
                highlight=False,
                soft_wrap=True,
            )


def _restore_interrupted_swap(req: RefreshRequest) -> None:
    """Put back every tree that a refresh killed inside :func:`_swap_in` left set aside.

    The interrupted refresh may have published under another release and channel,
    and this one's pair is unknown before its build, so every pair is searched.
    The search is repeated under the swap's own locks, because another writer may
    have filled the place while this one waited.
    """
    roots = (req.delta_root, req.work_root)
    try:
        if not any(_set_aside_trees(root) for root in roots):
            return
        with feed_lock.feed_lock(req.delta_root), feed_lock.feed_lock(req.work_root):
            for root in roots:
                for aside, final in _set_aside_trees(root):
                    aside.rename(final)
    except (feed_lock.FeedLockTimeout, ValueError, OSError) as exc:
        raise RefreshFailedError(f"could not put back the delta an interrupted refresh set aside: {exc}") from exc


type ResolveProvider = Callable[[BuildConfig, Path, list[str]], dict[str, Path | None] | None]


def _real_resolve_provider(cfg: BuildConfig, kas_yaml: Path, recipes: list[str]) -> dict[str, Path | None]:
    """Ask bitbake, in one kas shell, which file built each recipe."""
    return bitbake_cmd.resolve_recipe_files(cfg, kas_yaml, recipes)


def _provider_of(built: Path | None, candidates: list[RecipeLocation]) -> RecipeLocation | None:
    """The candidate whose repository holds ``built``, else None.

    With nested checkouts several candidates can contain the file; the one with
    the longest repository path is the innermost, so it wins.

    ``built`` is a realpath (``resolve_recipe_files`` returns resolved paths), so
    each repository is resolved too before comparing: a layer reached through a
    symlink would otherwise never match.
    """
    if built is None:
        return None
    best: RecipeLocation | None = None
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
    pkgdata: dict[str, RecipePkgdata],
    rpms: dict[str, list[str]],
    tmpdir: Path,
    machine: str,
    locations: dict[str, list[RecipeLocation]],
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
        _mc, bare = split_multiconfig(recipe)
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
            raise RefreshFailedError(f"{exc}; the previous delta is untouched") from exc
        task_hash = feed_delta.read_task_hash(recipe_tmpdir(tmpdir, recipe) / "stamps", pd.built_as or bare, probe.pv)
        entries.append(dataclasses.replace(probe, task_hash=task_hash, srcrev=_srcrev_of(probe.pv)))
    return entries, tuple(warnings)


def publish_delta(
    req: RefreshRequest,
    *,
    deploy: Path,
    scripts: Path,
    own_names: frozenset[str],
    rpms: dict[str, list[str]],
    entries: list[feed_delta.RecipeEntry],
    recipes: tuple[str, ...],
    run_id: str,
    source: Mapping[str, object] | None = None,
) -> tuple[dict[str, object], Path]:
    """Publish the entries as the delta and swap it in; return the sync dict and the channel directory.

    Shared by the local refresh and a refresh from another host, so both publish
    through the same filtered view, ``feed.sync``, self-contained repositories,
    ``delta.json`` and swap. Every failure leaves the previous delta in place.
    ``source`` is the remote-refresh record for ``delta.json``; a local refresh
    passes none.
    """
    _restore_interrupted_swap(req)
    channel_dir = feed.channel_root(req.delta_root, release=req.release, channel=req.channel)
    stage_dir = feed.channel_root(req.work_root, release=req.release, channel=req.channel)
    new_delta, new_stage = _sibling(req.delta_root, ".new"), _sibling(req.work_root, ".new")
    kept = {f for n in own_names for f in rpms.get(n, [])}
    for fresh in (new_delta, new_stage):
        _wipe(fresh)
        # `_wipe` ignores errors, and whatever it left would be rendered into the new delta.
        if fresh.exists(follow_symlinks=False):
            raise RefreshFailedError(
                f"could not remove {fresh}, which an earlier refresh left unfinished; remove it, then retry; "
                "the previous delta is untouched"
            )
    try:
        view = Path(tempfile.mkdtemp(prefix="feed-view-", dir=deploy.parent))
    except OSError as exc:
        raise RefreshFailedError(
            f"could not create a scratch directory: {exc}; the previous delta is untouched"
        ) from exc
    try:
        try:
            view_dir = feed_filter.build_filtered_view(deploy, view, own_names, recipes=recipes)
        except FileNotFoundError as exc:
            raise RefreshFailedError(f"{exc}; the previous delta is untouched") from exc
        for linked in view_dir.glob("*/*.rpm"):
            if linked.name not in kept:
                linked.unlink()
        sync = feed.sync(
            req.cfg,
            publish=feed.FeedPublish(
                deploy_dir=view_dir,
                scripts=scripts,
                release=req.release,
                channel=req.channel,
                head_only=not req.snapshot,
            ),
            feed_root=new_delta,
            stage_root=new_stage,
        )
        new_channel = feed.channel_root(new_delta, release=req.release, channel=req.channel)
        new_channel.mkdir(parents=True, exist_ok=True)
        sync = {
            **sync,
            "repos": make_repos_self_contained(
                new_channel,
                feed.channel_root(new_stage, release=req.release, channel=req.channel),
                sync,
            ),
        }
        feed_delta.write_recipe_map(new_channel, entries)
        feed_delta.write_delta(
            new_channel,
            base_release=req.base_release,
            base_channel=req.base_channel,
            built_recipes=list(recipes),
            bakar_run_id=run_id,
            delta_path=str(channel_dir),
            snapshot_id=req.base_snapshot_id,
            source=source,
        )
        new_stage_channel = feed.channel_root(new_stage, release=req.release, channel=req.channel)
        new_stage_channel.mkdir(parents=True, exist_ok=True)
        # A `bakar feed mirror` aimed at these roots writes no marker until its last
        # phase, so the marker check alone can miss one that is still downloading.
        # Take the lock the mirror holds for its whole run, then look again; the
        # check stays as defence in depth for a mirror that finished meanwhile.
        try:
            with feed_lock.feed_lock(req.delta_root), feed_lock.feed_lock(req.work_root):
                check_no_mirror_markers(channel_dir)
                check_no_mirror_markers(stage_dir)
                _swap_all([(new_channel, channel_dir), (new_stage_channel, stage_dir)])
        except (feed_lock.FeedLockTimeout, ValueError) as exc:
            raise RefreshFailedError(f"{exc}; the previous delta is untouched") from exc
    finally:
        for scratch in (view, new_delta, new_stage):
            _wipe(scratch)
    return sync, channel_dir


def run_refresh(
    req: RefreshRequest,
    *,
    builder: Callable[..., BuildResult] | None = None,
    locate_recipe: Callable[[BuildConfig, str], list[RecipeLocation]] = find_recipes,
    resolve_provider: ResolveProvider | None = None,
    requested_release: str | None = None,
    requested_channel: str | None = None,
    requested_base_release: str | None = None,
    requested_base_channel: str | None = None,
) -> RefreshResult:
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
        raise RefreshFailedError("name at least one recipe to build; nothing was built")
    try:
        selection = feed_ready.select(recipes)
    except feed_ready.FeedReadyError as exc:
        raise RefreshFailedError(f"{exc}; nothing was built") from exc
    check_typed_pair(requested_release, requested_channel)
    build = builder or bitbake_cmd.build_targets
    workspace = req.cfg.workspace
    try:
        feed_lock.validate_timeout()
    except ValueError as exc:
        raise RefreshFailedError(f"{exc}; nothing was built") from exc
    with refresh_lock(req.feed_root):
        for root in (req.delta_root, req.work_root):
            check_guards(
                workspace=workspace,
                feed_root=req.feed_root,
                sync_stage_root=req.sync_stage_root,
                delta_stage_root=root,
                release=req.release,
                channel=req.channel,
                user_config=req.user_config,
            )
        # Before the build, so that a build that fails still leaves a delta to serve.
        _warn_of_old_named_delta(req.delta_root)
        _restore_interrupted_swap(req)
        scripts = feed_ops.scripts_dir(req.kas_yaml)
        if scripts is None:
            raise RefreshFailedError(f"meta-avocado scripts not found for {req.kas_yaml}; nothing was built")
        locations = {r: locate_recipe(req.cfg, split_multiconfig(r)[1]) for r in recipes}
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
            raise RefreshFailedError(
                f"recipe not found in the configured layers: {', '.join(unknown)}{hint}; nothing was built"
            )

        tmpdir = req.cfg.resolved_tmpdir
        deploy = feed_ops.deploy_dir(req.cfg)
        before = _rpm_snapshot(deploy)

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
                    check_stage_root(root, feed_root=req.feed_root, sync_stage_root=req.sync_stage_root)
                    check_no_mirror_markers(feed.channel_root(root, release=release, channel=channel))
            except (RefreshRefusedError, RefreshFailedError) as exc:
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
            raise RefreshFailedError(f"{result.refusal}; the previous delta is untouched")
        if result.exit_code != 0:
            raise RefreshFailedError(
                f"build failed (exit {result.exit_code}, run {result.run_id}); the previous delta is untouched"
            )

        try:
            pkgdata = {r: read_recipe_pkgdata(tmpdir, r) for r in recipes}
            own_names = frozenset(n for pd in pkgdata.values() for n in pd.packages)
            stale = stale_map_message(deploy, own_names, before)
        except OSError as exc:
            raise RefreshFailedError(
                f"could not read the build output: {exc}; the previous delta is untouched"
            ) from exc
        if stale:
            raise RefreshFailedError(f"{stale}; the previous delta is untouched")
        rpms = pin_recipe_rpms(deploy, rpm_files(deploy), recipes, pkgdata)
        missing = [r for r, pd in pkgdata.items() if not any(n in rpms for n in pd.packages)]
        if missing:
            raise RefreshFailedError(
                f"the build produced no packages for {', '.join(missing)}; the previous delta is untouched"
            )
        try:
            machine = target_slug(req.cfg.machine, deploy)
        except UnicodeDecodeError as exc:
            raise RefreshFailedError(
                f"{feed_filter.REPO_MAP_NAME} is not valid UTF-8 ({exc.reason} at byte {exc.start}); "
                "the previous delta is untouched"
            ) from exc
        guarded = (req.release, req.channel)
        from_codename = feed_consolidate.release_channel_of(result.codename)
        if not result.codename:
            # pair_check refused this before bitbake started; kept as a backstop for a builder that skips it. The
            # build was feed-ready, so image test data may be left from an older full build; do not read it.
            backstop = feed_consolidate.publish_pair_refusal(None, None, requested_release, requested_channel)
            if backstop is not None:
                raise RefreshFailedError(f"{backstop}; the previous delta is untouched")
        declared_release, declared_channel = (
            from_codename
            if from_codename[0] is not None or not result.codename
            else feed_consolidate.declared_release_channel(deploy.parent)
        )
        pair_release, pair_channel, pair_warnings = resolve_publish_pair(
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
        if (req.release, req.channel) != guarded:
            for root in (req.delta_root, req.work_root):
                check_guards(
                    workspace=workspace,
                    feed_root=req.feed_root,
                    sync_stage_root=req.sync_stage_root,
                    delta_stage_root=root,
                    release=req.release,
                    channel=req.channel,
                    user_config=req.user_config,
                )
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

        sync, channel_dir = publish_delta(
            req,
            deploy=deploy,
            scripts=scripts,
            own_names=own_names,
            rpms=rpms,
            entries=entries,
            recipes=recipes,
            run_id=result.run_id,
        )
    return RefreshResult(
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
