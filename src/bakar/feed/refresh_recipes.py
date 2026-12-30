"""What a delta refresh reads about its recipes: layers, pkgdata, versions and built RPMs.

``feed.refresh`` must not import this module; only the error it raises comes from there.
"""

from __future__ import annotations

import dataclasses
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from bakar import feed
from bakar.feed import delta as feed_delta
from bakar.feed import filter as feed_filter
from bakar.feed import ready as feed_ready
from bakar.feed.refresh import RefreshFailedError
from bakar.gitutil import run_git
from bakar.kas import _bblayers_bodies

if TYPE_CHECKING:
    from bakar.config import BuildConfig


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
