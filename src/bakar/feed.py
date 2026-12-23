"""Local package feed: root resolution, staging layout and repo-map parsing.

This module owns the post-build half of the package pipeline - the part that
turns a finished build's ``tmp/deploy/rpm`` into something ``avocado-cli`` and
``dnf`` can install from. Production reaches the same place through eight stages,
two of which exist only because Pulp is the cloud's content store; running
``createrepo_c`` over a staged tree substitutes for reading a Pulp publication,
which collapses the local pipeline to produce, stage, render, index, serve.

The rendering itself is NOT implemented here. ``meta-avocado``'s
``render-pool-local.py`` and ``repo-stage-rpms.sh`` are driven as subprocesses,
because the entire value of a local feed is fidelity to production and a forked
renderer loses fidelity *silently* - the feed still serves, dnf still resolves,
it simply stops matching production. meta-avocado's mirror is tracked against
the production renderer, so driving it puts bakar behind that tracking rather
than owning a third copy.

Two roots, deliberately separate:

- The **feed root** (``resolve_feed_root``) is served verbatim by a static file
  server, so everything beneath it is public.
- The **stage root** (``resolve_stage_root``) is pre-render input: staged RPMs
  with no repodata over them. It is derived from the feed root but always sits
  *outside* it, because serving a staged tree would advertise packages that no
  repository indexes.

A channel keeps its packages in its own published lists, not in the stage. The
renderer publishes exactly the staged tree it is handed, and ``sdk/all`` is
release-global, so a tree holding only one build would shrink the shared
toolchain repository to whatever was synced last, and nothing would error. A
sync therefore reads what each repository lists now, links those packages into
the stage beside the new build's, and compares every rendered list with that
union before a client can see it. The stage lives only as long as the sync: it
is emptied before and after, and deleting it loses nothing. Only a delta publish
(``accumulate=False``) lists just what is staged and leaves the stage alone.

An extension repository (``target/<machine>-ext``) is never built. A sync copies
the synced machine's into its snapshot and creates an empty one for any machine
of the channel that has none; one that holds anything is only read.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from bakar import feed_index, feed_merge, feed_sbom
from bakar.atomic_write import atomic_write_text
from bakar.bsp_detect import detect_kas_workspace
from bakar.config import FEED_STAGE_SUFFIX
from bakar.feed_filter import map_writers_hint
from bakar.worktree import meta_avocado_worktree

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from bakar.config import BuildConfig

# Release and channel the feed renders into by default. Both are overridable
# because two releases are live in practice (jetson and raspberrypi5 on 2024,
# imx93-frdm on 2026) and their repository metadata must stay separate - one
# release's target resolving another's packages is the failure being avoided.
DEFAULT_RELEASE = "2024"
DEFAULT_CHANNEL = "edge"


@dataclass(frozen=True, kw_only=True, slots=True)
class FeedRoots:
    """The feed root a sync renders into and the stage root it copies a build below."""

    feed_root: Path
    stage_root: Path


@dataclass(frozen=True, kw_only=True, slots=True)
class FeedPublish:
    """One build to publish, the scripts that render it, and where in the feed it lands."""

    deploy_dir: Path
    scripts: Path
    release: str = DEFAULT_RELEASE
    channel: str = DEFAULT_CHANNEL
    snapshot: str | None = None
    sboms: list[Path] | None = None
    # Publish the head subpaths only: no snapshot render, no sbom, no pointer.
    # A first-build loop wants packages resolvable at the live head without
    # minting a snapshot a client could pin against.
    head_only: bool = False
    # Merge into the channel: keep the packages it publishes, check each rendered
    # list, copy the extension repository into the snapshot, create the missing
    # extension repositories, and empty the stage before and after. On by default
    # because a caller that forgets it must not publish a shortened list.
    accumulate: bool = True


# Suffix appended to the feed root's own name to derive the stage root. A suffix
# on the sibling rather than a subdirectory: `<feed>/_stage` would be inside the
# served tree.
_STAGE_SUFFIX = FEED_STAGE_SUFFIX

# Extension repositories are advertised by the index but never staged from a
# build - their content comes from `avocado ext package`. Staging one here would
# render an empty repository over whatever the extension flow already published.
_EXT_SUFFIX = "-ext"

# The map writes repo roots with a `$releasever/` prefix that the renderer
# substitutes. Carrying it into a subpath would create a literal `$releasever`
# directory in the feed.
_RELEASEVER_PREFIX = "$releasever/"

# Scripts driven rather than reimplemented. See the module docstring for why.
_STAGE_SCRIPT = "repo-stage-rpms.sh"
_RENDER_SCRIPT = "render-pool-local.py"

# What avocado-cli reads to auto-pin a runtime. Its schema is two fields, `id`
# and an optional `created`; matched against the live production body rather
# than invented here.
_LATEST_POINTER = "snapshots-latest.json"

# Immutable snapshots live under this prefix inside the channel root. The
# renderer needs no knowledge of it: a snapshot subpath is simply deeper, and
# the pool reference it derives from subpath depth still lands on the channel
# root's single `_pkgs`.
_SNAPSHOTS_DIR = "snapshots"

#: Written beside ``repodata/`` by ``feed mirror``. Lives here, not in
#: ``feed_mirror``, because ``sync_paths`` must recognise it and ``feed`` cannot
#: import ``feed_mirror`` (which imports ``feed``).
MIRROR_MARKER = ".bakar-mirror.json"


class MirrorMarkerError(RuntimeError):
    """A sync was aimed at a channel directory a mirror run created."""


def is_directory_name(value: str) -> bool:
    """Whether ``value`` names one directory, so joining it cannot leave its parent."""
    return value not in {"", ".", ".."} and not any(c in value for c in "/\\\0")


def _is_complete_extension_mirror(channel_dir: Path, marker: Path) -> bool:
    """Whether ``marker`` belongs to a fully downloaded mirror of ``target/<machine>-ext``.

    A sync only reads such a repository. The mirror writes the marker before
    ``repomd.xml``, so a marker without an index is a killed run.
    """
    repo = marker.parent
    if repo.parent != channel_dir / _TARGET_DIR or not repo.name.endswith(_EXT_SUFFIX):
        return False
    if marker.is_symlink() or not marker.is_file() or not (repo / "repodata" / "repomd.xml").is_file():
        return False
    try:
        body = json.loads(marker.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return False
    return isinstance(body, dict) and body.get("mode") == "full"


def _refuse_mirrored_channel(channel_dir: Path) -> None:
    """Refuse to publish a local build into a repository ``feed mirror`` wrote.

    A mirror holds another publisher's metadata, possibly repodata only with no
    packages. Rendering a local build over it would interleave two publishers
    under one head. Any marker under the channel counts, declared repo or not,
    except that of a complete extension mirror, which a sync never writes to.
    The check runs before staging touches the disk.
    """
    if not channel_dir.is_dir():
        return
    marked = sorted(channel_dir.rglob(MIRROR_MARKER), key=lambda p: p.parent)
    refused = [p.parent for p in marked if not _is_complete_extension_mirror(channel_dir, p)]
    if marked and not refused:
        # A repository that is a link into a mirror would be published through the link.
        links = [p.resolve() for p in channel_dir.rglob("*") if p.is_symlink() and p.is_dir()]
        refused = [p.parent for p in marked if any(link.is_relative_to(p.parent.resolve()) for link in links)]
    if refused:
        raise MirrorMarkerError(
            f"refusing to sync into {channel_dir}: {refused[0]} carries {MIRROR_MARKER}, "
            "so it was created by `bakar feed mirror`; choose another feed root "
            "(-w or build.feed_dir) or remove the mirrored repository"
        )


# Where per-machine repositories live inside a channel, and therefore where the
# per-machine snapshot pointer goes. Matches avocado-cli's `machine_short`
# convention: the leading `avocado-` is already stripped by the repo map, so
# `target/qemux86-64` rather than `target/avocado-qemux86-64`.
_TARGET_DIR = "target"


def resolve_feed_root(cfg: BuildConfig) -> Path:
    """Return the served root of the local package feed.

    Thin by design: where the feed lives is a configuration question that
    ``BuildConfig.effective_feed_dir`` already answers, and having one answer
    rather than two is the point.
    """
    return cfg.effective_feed_dir


def resolve_stage_root(cfg: BuildConfig) -> Path:
    """Return the staging root RPMs are copied into before rendering.

    Derived from the feed root as a sibling, so each feed has a stage root of its
    own. An ordinary sync leaves nothing in it: the packages a channel keeps are
    the ones its published repositories list - see the module docstring.

    Never a subdirectory of the feed root, because the feed root is served.
    """
    feed = resolve_feed_root(cfg)
    return feed.parent / f"{feed.name}{_STAGE_SUFFIX}"


def channel_root(
    feed_root: Path,
    *,
    release: str = DEFAULT_RELEASE,
    channel: str = DEFAULT_CHANNEL,
) -> Path:
    """Return ``<feed_root>/<release>/<channel>``.

    This is the directory the renderer treats as its channel root, so the
    content pool lands at ``<release>/<channel>/_pkgs`` - per release and
    channel, matching production. A single feed-wide pool was measured and
    rejected: the two live releases share zero byte-identical packages, so a
    global pool saves nothing while placing the pool at a depth production does
    not use.
    """
    return feed_root / release / channel


def meta_avocado_scripts(yaml_path: Path) -> Path:
    """Return the ``meta-avocado/scripts`` directory for a build's kas YAML.

    Resolved through :func:`bakar.bsp_detect.detect_kas_workspace`, which already
    walks up to the ``meta-avocado`` boundary for every build, so no new path
    logic is introduced here.

    Raises:
        FileNotFoundError: the directory is absent, with the path named. Raising
            beats returning None: without these scripts a sync renders nothing,
            and a sync that renders nothing while reporting success is worse
            than one that stops.
    """
    wt = meta_avocado_worktree(yaml_path)
    if wt is not None:
        # A kas file inside a linked worktree is built from that checkout, so
        # its scripts must come from it too, not from the main checkout.
        scripts = wt.checkout / "scripts"
    else:
        scripts = detect_kas_workspace(yaml_path) / "meta-avocado" / "scripts"
    if not scripts.is_dir():
        raise FileNotFoundError(
            f"meta-avocado scripts not found at {scripts}. The local feed drives "
            "meta-avocado's render-pool-local.py and repo-stage-rpms.sh rather "
            "than reimplementing them, so this checkout is required."
        )
    return scripts


def parse_repo_map(map_path: Path) -> list[str]:
    """Return the repository roots a build declares, in first-seen order.

    Reads the ``repo=`` lines of an ``avocado-repo.map``, which is the build's own
    statement of which repository each package belongs to. Repository membership
    is never inferred from directory names: the arch-keyed lines in the same file
    map an arch directory to a path *inside* a repository, and reading those as
    roots would render a repository per architecture.

    ``$releasever/`` is stripped and ``target/<machine>-ext`` entries are skipped.

    Raises:
        FileNotFoundError: the map is absent, with the path named.
    """
    if not map_path.is_file():
        raise FileNotFoundError(
            f"avocado-repo.map not found at {map_path}. It is written by the build "
            "into its RPM deploy directory; a build that has not produced one has "
            f"nothing to stage: {map_writers_hint(staging=True)}"
        )

    roots: list[str] = []
    for raw in map_path.read_text().splitlines():
        line = raw.strip()
        if not line.startswith("repo="):
            continue
        root = line.removeprefix("repo=").removeprefix(_RELEASEVER_PREFIX).strip("/")
        if not root or root.endswith(_EXT_SUFFIX) or root in roots:
            continue
        roots.append(root)
    return roots


def snapshot_id(*, now: datetime | None = None) -> str:
    """Return a snapshot identifier: a sortable UTC stamp.

    Sortable so retention can order snapshots without parsing, and UTC so two
    machines syncing into one feed cannot mint ids that sort by local offset.
    """
    moment = now or datetime.now(UTC)
    return moment.strftime("%Y%m%dT%H%M%SZ")


def stage_build(
    *,
    deploy_dir: Path,
    stage_root: Path,
    scripts: Path,
    release: str,
    channel: str,
) -> Path:
    """Stage a finished build's RPMs and return the staged release/channel root.

    ``release`` and ``channel`` are passed to the script as one ``releasever``
    argument because the script expands ``$releasever`` inside each map value -
    so the staged tree already carries the prefix, and the renderer can be
    pointed straight at ``<stage>/<release>/<channel>/<repo root>``.

    Staging is a tar-pipe of the whole deploy directory with no incremental
    mode, which is tolerable for an inner loop and deliberately not optimised
    until it hurts.
    """
    subprocess.run(
        [str(scripts / _STAGE_SCRIPT), str(deploy_dir), str(stage_root), f"{release}/{channel}"],
        check=True,
    )
    return stage_root / release / channel


def render_repo(*, scripts: Path, staged: Path, channel_root: Path, subpath: str, timeout: float | None = None) -> None:
    """Render one repository's metadata from its staged tree.

    A repository is rendered from its OWN staged subtree. Handing the renderer
    the whole stage root would make every repository contain every other
    repository's packages.

    ``timeout`` (seconds) is passed to the subprocess only when given, so a caller
    that sets none runs the script exactly as before.
    """
    command = [
        str(scripts / _RENDER_SCRIPT),
        "--staged",
        str(staged),
        "--channel-root",
        str(channel_root),
        "--subpath",
        subpath,
    ]
    if timeout is None:
        subprocess.run(command, check=True)
    else:
        subprocess.run(command, check=True, timeout=timeout)


def pointer_machines(repos: Iterable[str]) -> list[str]:
    """Return the machines a pointer must be written for, given rendered repos.

    A machine is one that published a ``target/<machine>`` repository. Extension
    repositories are excluded: ``target/<machine>-ext`` belongs TO a machine and
    is not one, so treating it as one would publish a pointer at
    ``target/<machine>-ext/`` that no client ever reads.
    """
    machines = {
        root.removeprefix(f"{_TARGET_DIR}/")
        for root in repos
        if root.startswith(f"{_TARGET_DIR}/") and not root.endswith(_EXT_SUFFIX)
    }
    return sorted(machines)


def write_latest_pointer(
    channel_root: Path,
    snapshot: str,
    *,
    machines: Iterable[str],
    now: datetime | None = None,
) -> list[Path]:
    """Announce ``snapshot`` as the newest one, per machine, and return the paths.

    One pointer per machine at ``<channel>/target/<machine>/snapshots-latest.json``,
    because that is where the only consumer looks. avocado-cli composes the URL
    as ``{release}/{channel}/target/<machine>/snapshots-latest.json``
    (``utils/snapshot.rs:86``), and its module docstring calls the pointer
    "published per (channel, target)".

    A single pointer at the channel root is not a near-miss, it is invisible:
    avocado-cli treats a 404 here as "feed without snapshots" and falls back to
    tracking the live head while recording no pin at all. So the snapshot
    machinery would appear to work and pin nothing, which is the failure mode
    worth avoiding over an outright error.

    Nothing in ``meta-avocado`` writes this file - the publish pipeline does - so
    avocado-cli's reader is the authority on its location, not the layer.

    Called only after every repository in that snapshot has rendered, so an
    interrupted sync leaves the previous pointer rather than announcing a
    snapshot whose repositories are missing. See :func:`sync`.
    """
    moment = now or datetime.now(UTC)
    body = json.dumps({"id": snapshot, "created": moment.strftime("%Y-%m-%dT%H:%M:%SZ")}) + "\n"

    written: list[Path] = []
    for machine in machines:
        target = channel_root / _TARGET_DIR / machine
        target.mkdir(parents=True, exist_ok=True)
        pointer = target / _LATEST_POINTER
        atomic_write_text(pointer, body)
        written.append(pointer)
    return written


def sync(
    cfg: BuildConfig,
    *,
    publish: FeedPublish,
    feed_root: Path | None = None,
    stage_root: Path | None = None,
    snapshot: str | None = None,
) -> dict[str, object]:
    """Publish a build together with the packages its channel already lists.

    The channel's own lists are the record of what it holds. The stage is emptied
    before and after, so neither its content nor its absence changes the result.
    A publish with ``accumulate`` off lists only the staged packages instead.

    Ordering is the contract. Every published list is read before anything is
    written. The snapshot's repositories are rendered and read back before the
    first published one is replaced, so a short list never reaches a client. The
    pointer naming the snapshot is written LAST, after every repository.

    That ordering is what makes an interrupted sync safe. The pointer is what a
    client pins against, so announcing a snapshot whose repositories are still
    missing hands out a pin that cannot resolve; leaving the pointer absent, or
    still naming the previous snapshot, is the correct failure. Nothing here
    catches the subprocess failure for the same reason - the exception must
    propagate before the pointer write is reached.
    """
    roots = FeedRoots(
        feed_root=feed_root if feed_root is not None else resolve_feed_root(cfg),
        stage_root=stage_root if stage_root is not None else resolve_stage_root(cfg),
    )
    if snapshot is not None:
        if publish.head_only:
            raise ValueError("snapshot cannot be combined with head_only: a head-only publish writes no snapshot")
        publish = replace(publish, snapshot=snapshot)
    return sync_paths(roots=roots, publish=publish)


def sync_paths(*, roots: FeedRoots, publish: FeedPublish) -> dict[str, object]:
    """Sync against explicit roots rather than a resolved build configuration.

    The same operation as :func:`sync`, addressed by path. Consolidation walks
    build trees it discovered on disk, which have no configuration to resolve -
    they are somebody else's finished builds - so it needs to name the feed and
    stage roots directly. :func:`sync` is the thin wrapper that derives both
    from a config for the ordinary in-workspace case.
    """
    if publish.accumulate and publish.head_only:
        raise ValueError(
            "accumulate cannot be combined with head_only: a head-only publish has no snapshot to check "
            "before the published list changes"
        )
    if publish.accumulate:
        for what, value in (("release", publish.release), ("channel", publish.channel)):
            if not is_directory_name(value):
                raise feed_merge.FeedMergeError(f"{what} {value!r} is not a single directory name; nothing was written")
    channel_dir = channel_root(roots.feed_root, release=publish.release, channel=publish.channel)
    _refuse_mirrored_channel(channel_dir)
    if publish.accumulate:
        return _sync_merged(roots, publish, channel_dir)
    return _sync_staged(roots, publish, channel_dir)


def _sync_merged(roots: FeedRoots, publish: FeedPublish, channel_dir: Path) -> dict[str, object]:
    """Publish what the channel lists now plus the build, checking each list before a client can see it."""
    release, channel, scripts = publish.release, publish.channel, publish.scripts
    snap = publish.snapshot or snapshot_id()
    declared = parse_repo_map(publish.deploy_dir / "avocado-repo.map")
    published = {root: feed_merge.read_published(channel_dir, root) for root in declared}
    # The map's `-ext` lines are not in `declared`; read now, so an unreadable one refuses before any write.
    extensions = {
        machine: feed_merge.read_published(channel_dir, f"{_TARGET_DIR}/{machine}{_EXT_SUFFIX}")
        for machine in pointer_machines(declared)
    }
    warnings = [p.warning for p in (*published.values(), *extensions.values()) if p.warning]

    feed_merge.clear_side(channel_dir)
    feed_merge.empty_stage(roots.stage_root, release, channel)
    staged_base = stage_build(
        deploy_dir=publish.deploy_dir,
        stage_root=roots.stage_root,
        scripts=scripts,
        release=release,
        channel=channel,
    )
    # A map declares every repository the machine COULD publish; one whose arch
    # directories are all absent from this build stages nothing.
    built = [root for root in declared if (staged_base / root).is_dir()]
    kept = [root for root in declared if root in built or published[root].exists]
    expected = {
        root: feed_merge.carry_over(published[root].packages, staged_base / root, published[root].sizes)
        for root in kept
    }

    verified: set[Path] = set()
    for root in kept:
        subpath = f"{_SNAPSHOTS_DIR}/{snap}/{root}"
        if expected[root]:
            render_repo(scripts=scripts, staged=staged_base / root, channel_root=channel_dir, subpath=subpath)
            feed_merge.check_rendered(channel_dir, subpath, expected[root], published[root].checksums, verified)
        else:
            # The renderer writes nothing for a tree without packages.
            feed_merge.create_empty_repository(channel_dir / subpath)

    # A snapshot gets a copy of each extension repository; the published one is only read.
    machines = pointer_machines(kept)
    for machine in machines:
        subpath = f"{_SNAPSHOTS_DIR}/{snap}/{_TARGET_DIR}/{machine}{_EXT_SUFFIX}"
        # A directory of its own: no map line stages here.
        staged = staged_base / "_extensions" / machine
        names = feed_merge.carry_over(extensions[machine].packages, staged, extensions[machine].sizes)
        if names:
            render_repo(scripts=scripts, staged=staged, channel_root=channel_dir, subpath=subpath)
            feed_merge.check_rendered(channel_dir, subpath, names, extensions[machine].checksums, verified)
        else:
            feed_merge.create_empty_repository(channel_dir / subpath)

    for root in built:
        if not expected[root] and published[root].exists:
            continue
        side = feed_merge.side_path(root)
        try:
            if expected[root]:
                render_repo(scripts=scripts, staged=staged_base / root, channel_root=channel_dir, subpath=side)
                feed_merge.check_rendered(channel_dir, side, expected[root], published[root].checksums, verified)
            else:
                # Beside its place too: creating it there would replace the whole
                # directory, and a machine's holds its snapshot pointer.
                feed_merge.create_empty_repository(channel_dir / side)
            feed_merge.publish(channel_dir, root)
        finally:
            feed_merge.clear_side(channel_dir)

    # The index lists an extension repository for every machine, not only the synced one.
    for machine in feed_index.derive_targets(channel_dir):
        warning = feed_merge.ensure_extension(channel_dir / _TARGET_DIR / f"{machine}{_EXT_SUFFIX}")
        if warning:
            warnings.append(warning)

    # Inventory before pointer, for the reason given in `_sync_staged`.
    published_sboms = feed_sbom.publish_sbom(channel_dir, snap, list(publish.sboms or []))
    pointers = write_latest_pointer(channel_dir, snap, machines=machines)
    try:
        feed_merge.empty_stage(roots.stage_root, release, channel)
    except feed_merge.FeedMergeError as exc:
        # Everything is published, and the next sync empties the stage before it uses it.
        warnings.append(str(exc))
    return {
        "snapshot": snap,
        "channel_root": channel_dir,
        "repos": kept,
        "declared": declared,
        "unstaged": [root for root in declared if root not in kept],
        "machines": machines,
        "pointers": pointers,
        "sboms": published_sboms,
        "warnings": warnings,
    }


def _sync_staged(roots: FeedRoots, publish: FeedPublish, channel_dir: Path) -> dict[str, object]:
    """Publish exactly what is staged, in place, and leave the stage alone."""
    deploy_dir, scripts = publish.deploy_dir, publish.scripts
    snap = None if publish.head_only else (publish.snapshot or snapshot_id())
    staged_base = stage_build(
        deploy_dir=deploy_dir,
        stage_root=roots.stage_root,
        scripts=scripts,
        release=publish.release,
        channel=publish.channel,
    )

    declared = parse_repo_map(deploy_dir / "avocado-repo.map")
    rendered: list[str] = []
    unstaged: list[str] = []

    for root in declared:
        staged = staged_base / root
        # A map declares every repo root the machine COULD publish, and a root
        # whose contributing arch directories are all absent from THIS build
        # stages nothing. The renderer tolerates an empty staged directory but
        # exits non-zero on a missing one, so rendering it would fail the whole
        # sync over a repo the build simply did not produce. Observed on the real
        # imx93 tree: its map declares sdk/imx93-frdm while the only arch dir
        # feeding that root does not exist in the deploy tree.
        if not staged.is_dir():
            unstaged.append(root)
            continue
        render_repo(scripts=scripts, staged=staged, channel_root=channel_dir, subpath=root)
        if snap is not None:
            render_repo(
                scripts=scripts,
                staged=staged,
                channel_root=channel_dir,
                subpath=f"{_SNAPSHOTS_DIR}/{snap}/{root}",
            )
        rendered.append(root)

    # BEFORE the pointer, for the same reason every repository is rendered before
    # it. A consumer reads the pointer, derives snapshots/<id>/sbom/ from the id
    # it names, and fetches. Publishing afterwards leaves a window in which that
    # derived path 404s - and unlike a missing repository, nothing else in a sync
    # would report it, because the packages resolve perfectly.
    machines = pointer_machines(rendered)
    published_sboms: list[Path] = []
    pointers: list[Path] = []
    if snap is not None:
        published_sboms = feed_sbom.publish_sbom(channel_dir, snap, list(publish.sboms or []))
        pointers = write_latest_pointer(channel_dir, snap, machines=machines)
    return {
        "snapshot": snap,
        "channel_root": channel_dir,
        "repos": rendered,
        "declared": declared,
        "unstaged": unstaged,
        "machines": machines,
        "pointers": pointers,
        "sboms": published_sboms,
        "warnings": [],
    }
