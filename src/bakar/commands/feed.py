"""bakar feed subcommand - stage, render, serve and prune the local package feed.

Mirrors ``bakar prserv``: verbs over a module, workspace resolved per verb via
``--workspace/-w`` or by walking up from CWD.

``sync`` takes the kas YAML rather than deriving the machine from the workspace,
because the deploy tree a sync stages belongs to one build and the YAML is what
names it. Every other verb addresses the feed itself, which the config already
locates, so the YAML stays optional there - but every verb PRINTS the feed root
it resolved. Without the YAML the workspace comes from a CWD walk, which can land
on a different root than the one a sync used, and a destructive verb planning
against a feed the operator did not mean is not a failure they would otherwise
see.

``gc`` previews by default and needs ``--confirm`` to remove anything. That
asymmetry is deliberate: a retained snapshot costs disk, a wrongly removed pool
entry costs a rebuild.

Library failures are translated here rather than allowed to propagate. The feed
modules raise on a missing scripts checkout and let ``subprocess`` raise on a
failed render, both by design; ``cli.py`` catches neither, so an untranslated
one reaches the user as a traceback.
"""

from __future__ import annotations

import contextlib
import dataclasses
import subprocess
from collections.abc import Generator
from pathlib import Path
from typing import Annotated, cast

import typer
from rich.markup import escape

from bakar import feed as feed_mod
from bakar import (
    feed_compose,
    feed_compose_source,
    feed_describe,
    feed_import,
    feed_import_args,
    feed_index,
    feed_lock,
    feed_merge,
    feed_mirror,
    feed_ops,
    feed_preflight,
    feed_refresh,
    feed_retention,
    feed_serve,
    feed_shadow,
)
from bakar.commands import _feed_check, _feed_refresh, _feed_refresh_output, _feed_refresh_remote
from bakar.commands._app import app, console
from bakar.commands._feed_describe import DescribeError, describe_build
from bakar.commands._helpers import WorkspaceOption, resolve_global_config
from bakar.commands._workspace import _normalize_dispatch, _resolve_daemon_cfg, _resolve_workspace, invoking_cwd
from bakar.diagnostics import Status, markup_safe
from bakar.fmt import fmt_bytes_iec

feed_app = typer.Typer(
    help="Manage the local package feed (doctor/sync/refresh/mirror/import/compose/check/index/serve/stop/status/gc).",
    no_args_is_help=True,
)

KasYamlArgument = Annotated[
    Path,
    typer.Argument(exists=True, help="kas YAML naming the build whose RPMs are staged"),
]

OptionalKasYaml = Annotated[
    Path | None,
    typer.Argument(exists=False, help="Optional kas YAML; selects the build whose feed settings apply"),
]

ReleaseOption = Annotated[str, typer.Option("--release", help="Feed release directory")]
ChannelOption = Annotated[str, typer.Option("--channel", help="Feed channel directory")]
# sync and index (given a kas YAML) default to what the build declares, so None
# means "not given" rather than a value; the other verbs address the feed alone
# and keep the constants above.
InferredReleaseOption = Annotated[
    str | None,
    typer.Option(
        "--release",
        help=f"Feed release directory. Default: the build's declared release; "
        f"{feed_mod.DEFAULT_RELEASE} when it declares none",
        show_default=False,
    ),
]
InferredChannelOption = Annotated[
    str | None,
    typer.Option(
        "--channel",
        help=f"Feed channel directory. Default: the build's declared channel; "
        f"{feed_mod.DEFAULT_CHANNEL} when it declares none",
        show_default=False,
    ),
]
PortOption = Annotated[int, typer.Option("--port", help="Port the static server binds")]
BindOption = Annotated[
    str,
    typer.Option("--bind", help="Interface to bind; the loopback default keeps the feed off the network"),
]

SourceUrlArgument = Annotated[
    str,
    typer.Argument(help="Root URL of a published feed; release and channel are appended"),
]
RepoOption = Annotated[
    list[str] | None,
    typer.Option("--repo", help="Repository path to mirror (repeatable), e.g. sdk/all"),
]
TargetOption = Annotated[
    list[str] | None,
    typer.Option("--target", help="Machine name looked up in the source's targets.json (repeatable)"),
]
MetadataOnlyOption = Annotated[
    bool,
    typer.Option(
        "--metadata-only",
        help="Mirror repository metadata only; no package files are downloaded",
    ),
]
RecipeOption = Annotated[
    list[str] | None,
    typer.Option(
        "--recipe",
        help=(
            "Recipe to build and publish into the delta (repeatable, required); "
            "mc:<multiconfig>:<recipe> names one built in an alternate multiconfig"
        ),
    ),
]
ProjectOption = Annotated[
    Path | None,
    typer.Option(
        "--project",
        help=(
            "avocado project directory the printed repository stanzas are relative to; "
            "required, and the directory must exist"
        ),
    ),
]
ServeOption = Annotated[bool, typer.Option("--serve", help="Serve the delta over HTTP after publishing")]
AdvertiseOption = Annotated[
    str | None,
    typer.Option("--advertise", help="Host printed in the url stanza; defaults to the bound address"),
]
BaseReleaseOption = Annotated[
    str | None,
    typer.Option(
        "--base-release",
        help="Release of the published feed the delta is built against; defaults to the resolved --release",
    ),
]
BaseChannelOption = Annotated[
    str | None,
    typer.Option(
        "--base-channel",
        help="Channel of the published feed the delta is built against; defaults to the resolved --channel",
    ),
]
BaseSnapshotOption = Annotated[
    str | None,
    typer.Option(
        "--base-snapshot",
        help="Snapshot id of the published feed the delta is built against; recorded as null when omitted",
    ),
]
SnapshotOption = Annotated[bool, typer.Option("--snapshot", help="Mint a snapshot, as `feed sync` does")]
RunOption = Annotated[
    bool, typer.Option("--run-avocado", help="Run the printed avocado unlock, install and build commands")
]


@contextlib.contextmanager
def _locked(feed_root: Path) -> Generator[None]:
    """Hold the feed lock for a writer, turning a refusal into a clean exit 1.

    Only acquiring is translated. The body's own failures keep their own
    handling, and an exception raised inside must not be mistaken for the lock
    failing, so the ``with`` is entered by hand rather than around the body.
    """
    stack = contextlib.ExitStack()
    try:
        stack.enter_context(feed_lock.feed_lock(feed_root))
    except feed_lock.FeedLockTimeout as exc:
        console.print(f"feed locked: {exc}", markup=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        console.print(f"cannot lock the feed {feed_root}: {exc}", markup=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc
    except ValueError as exc:
        # A malformed BAKAR_FEED_LOCK_TIMEOUT; the message already names the variable.
        console.print(f"cannot lock the feed {feed_root}: {exc}", markup=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc
    with stack:
        yield


def _report_preflight(results: list) -> bool:
    """Print prerequisite results and return whether any of them blocks.

    Only prints the passing INFO lines and every failure - a wall of green ticks
    on the common path buries the one line that matters.
    """
    blockers = feed_preflight.blocking(results)
    failures = [r for r in results if r.status is Status.FAIL]

    for result in failures:
        console.print(f"{escape(f'[{result.severity}]')} {escape(result.name)}: {markup_safe(result.message)}")
        if result.fix_hint:
            console.print(f"    -> {markup_safe(result.fix_hint)}")

    if blockers:
        console.print(
            f"{len(blockers)} prerequisite(s) missing; nothing was staged. Run `bakar feed doctor` after fixing them."
        )
    return bool(blockers)


def _default_release_channel(cfg, release: str | None, channel: str | None) -> tuple[str, str]:
    """Fill an omitted release or channel from the build's DISTRO_CODENAME.

    A given flag is kept as given; the preflight cross-check then still blocks a
    pair the build disagrees with. A build declaring no usable codename gets the
    constants, said once, as the preflight's skip message does.
    """
    release, channel, used_constants = feed_ops.default_release_channel(cfg, release, channel)
    if used_constants:
        console.print(f"build declares no usable codename; using {release}/{channel}")
    return release, channel


@feed_app.command("doctor")
def doctor(
    kas_yaml: OptionalKasYaml = None,
    workspace: WorkspaceOption = None,
) -> None:
    """Check everything a feed sync needs, without touching the feed.

    Runs with or without a kas YAML, and without a workspace at all: the host
    tools are the tier a first-time user needs first, and that question has an
    answer before any workspace exists. Refusing to answer it because workspace
    detection failed would make the first command run after `pip install bakar`
    report the wrong problem.
    """
    try:
        cfg = _resolve_daemon_cfg(workspace, kas_yaml)
    except typer.Exit, SystemExit:
        # _resolve_workspace prints its own diagnosis and raises typer.Exit(2).
        # click is deliberately not caught: typer no longer depends on it, so
        # naming it would be an undeclared import for an exception that cannot
        # reach this frame.
        console.print("continuing with host prerequisites only\n")
        cfg = None

    results = feed_ops.preflight_results(cfg, kas_yaml)

    for result in results:
        mark = "ok  " if result.status is Status.PASS else "FAIL"
        console.print(f"{mark} {escape(result.name)}: {markup_safe(result.message)}")
        if result.fix_hint:
            console.print(f"     -> {markup_safe(result.fix_hint)}")

    if feed_preflight.blocking(results):
        raise typer.Exit(code=1)
    if cfg is None:
        console.print(
            "host prerequisites met; run from a workspace (or pass --workspace) to also check "
            "the feed paths, and add a kas YAML for the layer checkout and build output"
        )
    elif kas_yaml is None:
        console.print("host prerequisites met; pass a kas YAML to also check the layer checkout and build output")


@feed_app.command("sync")
def sync(
    kas_yaml: KasYamlArgument,
    workspace: WorkspaceOption = None,
    release: InferredReleaseOption = None,
    channel: InferredChannelOption = None,
) -> None:
    """Stage a finished build and render every repository it declares."""
    cfg = _resolve_daemon_cfg(workspace, kas_yaml)
    release, channel = _default_release_channel(cfg, release, channel)
    scripts = feed_ops.scripts_dir(kas_yaml)

    # Every prerequisite at once, before anything is staged. The feed depends on
    # a native binary and two shell tools that pip cannot install, so a
    # first-time run on a fresh machine typically fails several checks - and
    # surfacing them one exception at a time costs a round trip each.
    results = feed_ops.preflight_results(cfg, kas_yaml, release=release, channel=channel)
    if _report_preflight(results) or scripts is None:
        raise typer.Exit(code=1)

    console.print(f"feed: {feed_mod.resolve_feed_root(cfg)}")
    try:
        with _locked(feed_mod.resolve_feed_root(cfg)):
            result = feed_ops.publish_and_index(
                cfg,
                feed_mod.FeedPublish(
                    deploy_dir=feed_ops.deploy_dir(cfg),
                    scripts=scripts,
                    release=release,
                    channel=channel,
                ),
            )
    except (
        subprocess.CalledProcessError,
        feed_merge.FeedMergeError,
        feed_mod.MirrorMarkerError,
        OSError,
        ValueError,
    ) as exc:
        # The staging and render scripts run with check=True. A non-zero exit
        # leaves the snapshot pointer unwritten by design, so the feed is intact;
        # what the user needs is which script failed, not a traceback. The
        # message is shared with `bakar build --feed` so the two paths cannot
        # drift into describing the same failure differently.
        console.print(f"feed sync failed: {markup_safe(feed_ops.describe_failure(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc

    console.print(f"snapshot: {result['snapshot']}")
    console.print(f"channel:  {result['channel_root']}")
    console.print(f"rendered: {', '.join(cast('list[str]', result['repos'])) or '(none)'}")
    console.print(f"pinned:   {', '.join(cast('list[str]', result['machines'])) or '(no machine repo rendered)'}")
    if result["unstaged"]:
        # Declared-but-absent is normal - a map lists what a machine could
        # publish - so this is reported rather than treated as a failure.
        console.print(f"declared but not built: {', '.join(cast('list[str]', result['unstaged']))}")
    console.print(f"index:    {markup_safe(str(result['index']))}", soft_wrap=True)
    for warning in cast("list[str]", result.get("warnings", [])):
        console.print(f"warning: {markup_safe(warning)}", soft_wrap=True)


def _resolve_refresh_cfg(workspace: Path | None, kas_yaml: Path):
    """Resolve the build config with the global flags applied.

    ``refresh`` launches kas, unlike the other feed verbs, so it cannot use
    ``_resolve_daemon_cfg`` (plain ``resolve``).
    """
    import bakar.commands._app as _state
    from bakar.config import ResolveRequest

    family, _bsp, dispatched_yaml, _manifest = _normalize_dispatch(kas_yaml, None)
    ws = _resolve_workspace(workspace, kas_yaml=dispatched_yaml, family=family)
    return resolve_global_config(
        ResolveRequest(workspace=ws, bsp_family=family, kas_yaml=dispatched_yaml, user_config=_state._USER_CONFIG)
    )


FromHostOption = Annotated[
    str | None,
    typer.Option(
        "--from",
        help="Pull the packages of a finished remote build from this ssh host instead of building (needs --run)",
    ),
]
RunIdOption = Annotated[
    str | None,
    typer.Option("--run", help="Run id the host printed as `remote run-id` (needs --from)"),
]
AllowPinMismatchOption = Annotated[
    bool,
    typer.Option(
        "--allow-pin-mismatch",
        help="Publish even when the host's layer commits differ from the local kas pins (needs --from)",
    ),
]
RefreshYesOption = Annotated[
    bool,
    typer.Option(
        "--yes",
        "-y",
        help="Run the host's own, different bakar when no copy of this one can be used (needs --from)",
    ),
]


def _remote_usage_error(
    from_host: str | None, run_id: str | None, *, allow_pin_mismatch: bool, yes: bool
) -> str | None:
    """Return the usage message for a bad ``--from`` flag combination, before anything runs."""
    if from_host is None:
        if run_id is not None:
            return "--run needs --from HOST: it names a run on the host to pull"
        if allow_pin_mismatch:
            return "--allow-pin-mismatch needs --from HOST: a local refresh has no remote pins to compare"
        if yes:
            return "--yes needs --from HOST: it only lets the host's own, different bakar run"
        return None
    if from_host.startswith("-"):
        return f"--from takes an ssh host, not an option: {from_host}"
    if run_id is None:
        return "--from needs --run RUN_ID: the run id the host printed as `remote run-id`"
    return None


@feed_app.command("refresh")
def refresh(
    kas_yaml: KasYamlArgument,
    recipe: RecipeOption = None,
    project: ProjectOption = None,
    workspace: WorkspaceOption = None,
    release: InferredReleaseOption = None,
    channel: InferredChannelOption = None,
    serve: ServeOption = False,
    bind: BindOption = feed_serve.DEFAULT_BIND,
    port: PortOption = feed_serve.DEFAULT_PORT,
    advertise: AdvertiseOption = None,
    base_release: BaseReleaseOption = None,
    base_channel: BaseChannelOption = None,
    base_snapshot: BaseSnapshotOption = None,
    snapshot: SnapshotOption = False,
    run: RunOption = False,
    from_host: FromHostOption = None,
    run_id: RunIdOption = None,
    allow_pin_mismatch: AllowPinMismatchOption = False,
    yes: RefreshYesOption = False,
) -> None:
    """Build the named recipes and publish only their packages as a delta feed.

    With --from HOST --run RUN_ID nothing is built: the packages of that
    finished remote build are pulled and published instead.

    Prints the repository stanzas and avocado commands that consume the delta;
    no project file is modified.
    """
    usage = _remote_usage_error(from_host, run_id, allow_pin_mismatch=allow_pin_mismatch, yes=yes)
    if usage:
        console.print(markup_safe(usage))
        raise typer.Exit(code=2)
    recipes = tuple(recipe or ())
    if not recipes:
        console.print("nothing to build: pass at least one --recipe")
        raise typer.Exit(code=2)
    if project is None:
        console.print("pass --project DIR, the avocado project the delta is consumed from")
        raise typer.Exit(code=2)
    if not project.is_dir():
        console.print(f"--project {project} is not a directory")
        raise typer.Exit(code=2)

    bad_advertise = _feed_refresh_output.check_advertise(advertise)
    if bad_advertise:
        console.print(markup_safe(bad_advertise))
        raise typer.Exit(code=2)

    import bakar.commands._app as _state

    cfg = _resolve_refresh_cfg(workspace, kas_yaml)
    feed_root = feed_mod.resolve_feed_root(cfg)
    # Only a typed pair is held against the build's declared pair on a remote
    # refresh; the defaults filled in below are local guesses.
    requested_release, requested_channel = release, channel
    requested_base_release, requested_base_channel = base_release, base_channel
    release, channel, _used_constants = feed_ops.default_release_channel(cfg, release, channel)
    base_release = base_release or release
    base_channel = base_channel or channel
    # Siblings of the feed root, never inside it: the feed root is served, and a
    # refresh wipes both of these.
    request = feed_refresh.RefreshRequest(
        cfg=cfg,
        kas_yaml=kas_yaml,
        recipes=recipes,
        feed_root=feed_root,
        sync_stage_root=feed_mod.resolve_stage_root(cfg),
        delta_root=feed_serve.delta_root_of(feed_root),
        work_root=feed_root.parent / f"{feed_root.name}-delta-stage",
        release=release,
        channel=channel,
        base_release=base_release,
        base_channel=base_channel,
        base_snapshot_id=base_snapshot,
        user_config=_state._USER_CONFIG,
    )
    opts = _feed_refresh_output.OutputOptions(
        project_dir=project,
        serve=serve,
        bind=bind,
        port=port,
        advertise=advertise,
        snapshot=snapshot,
        run_avocado=run,
    )
    request = _feed_refresh_output.apply_snapshot(request, opts)

    if _feed_refresh_output.preflight_blocks(
        scripts=feed_ops.scripts_dir(kas_yaml),
        roots=feed_mod.FeedRoots(feed_root=request.delta_root, stage_root=request.work_root),
        release=release,
        channel=channel,
    ):
        raise typer.Exit(code=1)
    refusal = _feed_refresh_output.check_port(opts)
    if refusal:
        console.print(refusal)
        raise typer.Exit(code=1)

    try:
        if from_host is None:
            result = _feed_refresh.run_refresh(
                request,
                requested_release=requested_release,
                requested_channel=requested_channel,
                requested_base_release=requested_base_release,
                requested_base_channel=requested_base_channel,
            )
        else:
            result = _feed_refresh_remote.run_refresh_remote(
                request,
                host=from_host,
                run_id=cast("str", run_id),
                allow_pin_mismatch=allow_pin_mismatch,
                assume_yes=yes,
                requested_release=requested_release,
                requested_channel=requested_channel,
                requested_base_release=requested_base_release,
                requested_base_channel=requested_base_channel,
            )
    except (feed_refresh.RefreshRefusedError, feed_refresh.RefreshFailedError) as exc:
        console.print(f"feed refresh failed: {markup_safe(str(exc))}")
        raise typer.Exit(code=1) from exc
    except subprocess.CalledProcessError as exc:
        # describe_failure's wording is about the feed root's snapshot pointer.
        # A refresh only writes into a fresh .new sibling of the delta (under
        # --snapshot that includes its own snapshots-latest.json), never the
        # feed root, so that wording would be wrong; the swap has not happened.
        script = Path(exc.cmd[0]).name if exc.cmd else "a feed script"
        console.print(
            f"feed refresh failed: {markup_safe(script)} exited {escape(str(exc.returncode))}. "
            "The previous delta is still in place."
        )
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        console.print(f"feed refresh failed: {markup_safe(feed_ops.describe_failure(exc))}")
        raise typer.Exit(code=1) from exc

    for note in result.notes:
        console.print(f"note: {markup_safe(note)}")
    for warning in result.warnings:
        console.print(f"warning: {markup_safe(warning)}")
    if result.release is not None and result.channel is not None:
        # A remote refresh publishes under the pair the host build declares, not the local default.
        request = dataclasses.replace(request, release=result.release, channel=result.channel)
    code = _feed_refresh_output.present_refresh(request, result, opts)
    if code:
        raise typer.Exit(code=code)


@feed_app.command("describe", hidden=True)
def describe(
    run_id: Annotated[str, typer.Argument(help="Run identifier printed as `remote run-id` by dispatch")],
    recipe: Annotated[
        list[str] | None,
        typer.Option(
            "--recipe",
            help="Recipe to describe (repeatable, required); mc:<multiconfig>:<recipe> for an alternate multiconfig",
        ),
    ] = None,
    release: Annotated[
        str | None,
        typer.Option("--release", help="Release for entries when the build declares none"),
    ] = None,
) -> None:
    """Print one JSON document describing a finished build run (run on the build host by `refresh --from`)."""
    if not recipe:
        typer.echo("pass at least one --recipe", err=True)
        raise typer.Exit(code=2)
    try:
        description = describe_build(run_id, tuple(recipe), release=release)
    except DescribeError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    except Exception as exc:
        typer.echo(f"{type(exc).__name__}: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(feed_describe.encode(description))


@feed_app.command("mirror")
def mirror(
    source_url: SourceUrlArgument,
    target: TargetOption = None,
    repo: RepoOption = None,
    workspace: WorkspaceOption = None,
    release: ReleaseOption = feed_mod.DEFAULT_RELEASE,
    channel: ChannelOption = feed_mod.DEFAULT_CHANNEL,
    metadata_only: MetadataOnlyOption = False,
) -> None:
    """Copy repositories of a published feed into the local feed."""
    targets = tuple(target or ())
    repos = tuple(repo or ())
    if not targets and not repos:
        console.print("nothing to mirror: pass at least one --target or --repo")
        raise typer.Exit(code=2)

    cfg = _resolve_daemon_cfg(workspace, None)
    feed_root = feed_mod.resolve_feed_root(cfg)

    request = feed_mirror.MirrorRequest(
        source_url=source_url,
        release=release,
        channel=channel,
        feed_root=feed_root,
        targets=targets,
        repos=repos,
        metadata_only=metadata_only,
    )
    try:
        with _locked(feed_root):
            result = feed_mirror.mirror(request)
    except (feed_mirror.MirrorError, OSError) as exc:
        console.print(f"feed mirror failed: {escape(str(exc))}")
        raise typer.Exit(code=1) from exc

    console.print(f"feed: {result.feed_root}")
    console.print(f"source: {result.source_channel}")
    for outcome in result.repos:
        signed_suffix = " (signed)" if outcome.signed else ""
        console.print(f"  {escape(outcome.repo)}: {outcome.packages} package(s){signed_suffix}")
    if result.unpublished:
        console.print(f"declared but not published: {escape(', '.join(result.unpublished))}")

    console.print(
        f"downloaded: {result.packages_downloaded} packages ({fmt_bytes_iec(result.bytes_downloaded)}), "
        f"reused: {result.packages_reused}"
    )

    next_cmd = f"bakar feed index --release {release} --channel {channel}"
    if workspace is not None:
        next_cmd += f" -w {workspace}"
    console.print(f"next: {next_cmd}")


ImportSourceArgument = Annotated[
    Path,
    typer.Argument(exists=True, file_okay=False, help="Directory holding the RPMs to import"),
]
ImportReleaseOption = Annotated[str, typer.Option("--release", help="Feed release directory (required)")]
ImportChannelOption = Annotated[str, typer.Option("--channel", help="Feed channel directory (required)")]
ImportRepoOption = Annotated[str, typer.Option("--repo", help="Repository path to import into: target/<machine>-ext")]
ImportScriptsOption = Annotated[
    Path | None,
    typer.Option("--scripts", help="meta-avocado scripts directory; alternative to a kas YAML"),
]
ImportLabelOption = Annotated[str | None, typer.Option("--label", help="Label recorded for this import")]
ImportLayoutOption = Annotated[
    str,
    typer.Option(
        "--layout",
        help=(
            "Repository layout: pooled (RPMs shared through the channel's _pkgs pool, the default) or "
            "self-contained (RPMs inside the repository, usable as an avocado path: repository)"
        ),
    ),
]


def _import_scripts(kas_yaml: Path | None, scripts: Path | None) -> Path | None:
    """The scripts directory from exactly one of the kas YAML or ``--scripts``."""
    if (kas_yaml is None) == (scripts is None):
        console.print("pass exactly one of the kas YAML argument or --scripts, not neither and not both")
        raise typer.Exit(code=2)
    return scripts if scripts is not None else feed_ops.scripts_dir(cast("Path", kas_yaml))


def _import_preflight(roots: feed_mod.FeedRoots, scripts: Path | None) -> None:
    """Check the host and scripts an import needs; it needs no finished build."""
    results = feed_preflight.preflight(roots=roots, build=feed_preflight.PreflightBuild(scripts=scripts))
    if scripts is None:
        results.extend(feed_preflight.check_scripts(None))
    if _report_preflight(results):
        raise typer.Exit(code=1)


def _print_import_result(result: feed_import.ImportResult) -> None:
    console.print(f"feed: {result.feed_root}", markup=False, soft_wrap=True)
    console.print(f"channel: {result.channel_dir}", markup=False, soft_wrap=True)
    console.print(f"repository: {result.repo} ({result.packages} package(s))")
    console.print(f"layout: {result.layout}")
    console.print(f"imported: {result.packages}, newly pooled: {result.newly_pooled}")
    console.print(
        f"stale: {result.stale_metadata} metadata file(s), {result.orphan_pool} pool RPM(s) "
        "(bakar feed gc removes them)"
    )
    console.print("note: bakar applies no access control; anyone who can reach this feed's URL can fetch these RPMs")


@feed_app.command("import")
def import_(
    source_dir: ImportSourceArgument,
    release: ImportReleaseOption,
    channel: ImportChannelOption,
    repo: ImportRepoOption,
    kas_yaml: OptionalKasYaml = None,
    scripts: ImportScriptsOption = None,
    label: ImportLabelOption = None,
    layout: ImportLayoutOption = feed_import_args.DEFAULT_LAYOUT,
    workspace: WorkspaceOption = None,
) -> None:
    """Import a directory of RPMs into one repository of the local feed."""
    scripts_path = _import_scripts(kas_yaml, scripts)
    cfg = _resolve_daemon_cfg(workspace, kas_yaml)
    feed_root = feed_mod.resolve_feed_root(cfg)
    stage_root = feed_mod.resolve_stage_root(cfg)
    _import_preflight(feed_mod.FeedRoots(feed_root=feed_root, stage_root=stage_root), scripts_path)

    request = feed_import.ImportRequest(
        source_dir=source_dir,
        release=release,
        channel=channel,
        repo=repo,
        feed_root=feed_root,
        stage_root=stage_root,
        scripts=cast("Path", scripts_path),
        label=label,
        layout=layout,
    )
    try:
        # Before the lock: taking it creates the feed root, and a mistyped option must not do that.
        feed_import.check_arguments(request)
        with _locked(feed_root):
            result = feed_import.import_directory(request)
    except (feed_import_args.ImportRefused, OSError) as exc:
        # markup=False: the reason can quote an RPM name or a SHA256SUMS line from the untrusted source.
        console.print(f"feed import failed: {exc}", markup=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc
    _print_import_result(result)


ComposeNameOption = Annotated[
    str, typer.Option("--name", help="Overlay name; the repository lands at <feed>-overlay/<name>")
]
ComposeSourceOption = Annotated[
    list[Path],
    typer.Option(
        "--source",
        exists=True,
        file_okay=False,
        resolve_path=True,
        help="Source channel directory (repeatable, highest priority first); only read",
    ),
]
ComposeAgainstOption = Annotated[
    str | None,
    typer.Option(
        "--against",
        help="Root URL of the public feed to check the overlay against; needs --release, --channel and one --target",
    ),
]
ComposeReleaseOption = Annotated[str | None, typer.Option("--release", help="Public feed release for --against")]
ComposeChannelOption = Annotated[str | None, typer.Option("--channel", help="Public feed channel for --against")]
ComposeTargetOption = Annotated[
    list[str] | None,
    typer.Option("--target", help="Machine whose repositories are taken from the sources (repeatable)"),
]
ComposeStrictOption = Annotated[
    bool,
    typer.Option("--strict", help="With --against, exit 1 when a package is hidden or the report was skipped"),
]


def _compose_usage(
    against: str | None, release: str | None, channel: str | None, targets: tuple[str, ...], strict: bool
) -> None:
    if against is not None and (release is None or channel is None or len(targets) != 1):
        console.print("--against needs --release, --channel and exactly one --target")
        raise typer.Exit(code=2)
    if strict and against is None:
        console.print("--strict needs --against: it fails on the shadow report, which only --against runs")
        raise typer.Exit(code=2)


def _print_compose_result(result: feed_compose.ComposeResult, sources: list[Path]) -> None:
    counts = dict.fromkeys(range(len(sources)), 0)
    for index in result.taken_from.values():
        counts[index] += 1
    for index, source in enumerate(sources):
        console.print(f"source {index}: {markup_safe(str(source))} ({counts[index]} package(s) taken)")
    for name, winner, losers in result.shadowed:
        hidden_from = ", ".join(markup_safe(str(sources[i])) for i in losers)
        console.print(
            f"shadowed: {markup_safe(name)} taken from {markup_safe(str(sources[winner]))}, ignored in {hidden_from}"
        )
    if result.shadowed:
        console.print("list the overlay entry before avocado in distro.feeds so the winning source is used")
    console.print(f"overlay: {markup_safe(str(result.overlay_dir))} ({result.packages} package(s))")


_LOCAL_ONLY_LIMIT = 20


def _compose_shadow(
    result: feed_compose.ComposeResult, name: str, against: str, release: str, channel: str, target: str
) -> bool:
    """Print the shadow report; return whether it found a hidden package or was skipped."""
    try:
        overlay = feed_compose_source.primary_entries(result.overlay_dir, name)
        public = feed_shadow.fetch_public(against, release, channel, (target,))
        report = feed_shadow.shadow_report(overlay, public)
    except (feed_shadow.ShadowSkipped, feed_compose.ComposeError) as exc:
        reason = exc.reason if isinstance(exc, feed_shadow.ShadowSkipped) else str(exc)
        console.print(f"shadow report skipped: {markup_safe(reason)}")
        return True
    for pkg, local, remote in report.hidden:
        console.print(
            f"hidden: {markup_safe(pkg)} {local} (overlay) is older than {remote} (public); a plain-name "
            "install takes the overlay's older version, so the newer public one is hidden; a dependency "
            "or an explicit version still reaches the public package"
        )
    for pkg in report.local_only[:_LOCAL_ONLY_LIMIT]:
        console.print(f"local only: {markup_safe(pkg)} is not in the public feed")
    if len(report.local_only) > _LOCAL_ONLY_LIMIT:
        console.print(f"local only: and {len(report.local_only) - _LOCAL_ONLY_LIMIT} more not listed")
    counts = report.counts
    console.print(
        f"shadow report: {counts['overlay']} overlay package(s), {counts['public']} public, "
        f"{counts['hidden']} hidden, {counts['local_only']} local only"
    )
    return bool(report.hidden)


@feed_app.command("compose")
def compose(
    name: ComposeNameOption,
    source: ComposeSourceOption,
    against: ComposeAgainstOption = None,
    release: ComposeReleaseOption = None,
    channel: ComposeChannelOption = None,
    target: ComposeTargetOption = None,
    strict: ComposeStrictOption = False,
    workspace: WorkspaceOption = None,
) -> None:
    """Compose source channels into one overlay repository and print the avocado snippet."""
    targets = tuple(target or ())
    _compose_usage(against, release, channel, targets, strict)
    cfg = _resolve_daemon_cfg(workspace, None)
    feed_root = feed_mod.resolve_feed_root(cfg)
    overlay_root = feed_root.parent / f"{feed_root.name}-overlay"
    request = feed_compose.ComposeRequest(name=name, sources=tuple(source), overlay_root=overlay_root, machines=targets)
    try:
        feed_compose.check_request(request)
        with _locked(overlay_root):
            result = feed_compose.compose(request)
    except (feed_compose.ComposeError, OSError) as exc:
        console.print(f"feed compose failed: {markup_safe(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc
    _print_compose_result(result, source)
    typer.echo(
        "distro:\n"
        f"  feeds: [bakar-overlay-{name}, avocado]\n"
        "repos:\n"
        f"  bakar-overlay-{name}:\n"
        f"    path: {result.overlay_dir.resolve()}"
    )
    if against is not None and _compose_shadow(
        result, name, against, cast("str", release), cast("str", channel), targets[0]
    ):
        if strict:
            raise typer.Exit(code=1)


@feed_app.command("check")
def check(
    project: Annotated[Path, typer.Option("--project", help="avocado project directory holding avocado.yaml")],
    target: Annotated[
        str | None, typer.Option("--target", help="Machine to check. Default: the project's default_target")
    ] = None,
    release: Annotated[
        str | None, typer.Option("--release", help="Feed release directory. Default: the project's release")
    ] = None,
    channel: Annotated[
        str | None, typer.Option("--channel", help="Feed channel directory. Default: the project's channel")
    ] = None,
    workspace: WorkspaceOption = None,
) -> None:
    """Report the packages an avocado project asks for that a feed channel cannot provide.

    Runs `avocado config show` in the project, so the project's environment has
    to be loaded. Exits 1 when a package is missing, else 2 when something was
    not checked or the check could not run, else 0.
    """
    # -w has already changed into the workspace; a relative --project is meant from where the user stands.
    project = invoking_cwd() / project.expanduser()
    cfg = _resolve_daemon_cfg(workspace, None)
    code = _feed_check.run_check(
        project, feed_mod.resolve_feed_root(cfg), release=release, channel=channel, target=target
    )
    if code:
        raise typer.Exit(code=code)


@feed_app.command("index")
def index(
    kas_yaml: OptionalKasYaml = None,
    workspace: WorkspaceOption = None,
    release: InferredReleaseOption = None,
    channel: InferredChannelOption = None,
) -> None:
    """Write `targets.json` from what the channel has actually rendered."""
    cfg = _resolve_daemon_cfg(workspace, kas_yaml)
    if kas_yaml is not None:
        release, channel = _default_release_channel(cfg, release, channel)
    else:
        # No kas YAML names no build, so there is no codename to consult.
        release = feed_mod.DEFAULT_RELEASE if release is None else release
        channel = feed_mod.DEFAULT_CHANNEL if channel is None else channel
    feed_root = feed_mod.resolve_feed_root(cfg)
    # Checked before the lock too: taking it creates the feed root, and a mistyped
    # or unmounted feed_dir must be refused, not turned into a fresh directory.
    _require_index_channel(feed_root, release, channel)
    with _locked(feed_root):
        _write_index(feed_root, release, channel)


def _require_index_channel(feed_root: Path, release: str, channel: str) -> Path:
    channel_dir = feed_mod.channel_root(feed_root, release=release, channel=channel)
    if not channel_dir.is_dir():
        # Writing the index would mkdir the channel, so a typo in --channel would
        # otherwise create a new empty one and report "(none rendered yet)" as if
        # the channel were merely unbuilt.
        console.print(f"no such channel: {channel_dir}. Run `bakar feed sync` first, or check --release/--channel.")
        raise typer.Exit(code=1)
    return channel_dir


def _write_index(feed_root: Path, release: str, channel: str) -> None:
    channel_dir = _require_index_channel(feed_root, release, channel)

    path = feed_index.write_targets_index(channel_dir)
    machines = list(feed_index.derive_targets(channel_dir))
    console.print(f"feed: {feed_root}")
    console.print(f"wrote {path}")
    console.print(f"targets: {', '.join(machines) or '(none rendered yet)'}")


# No default, unlike ReleaseOption and ChannelOption: without them the whole feed is served.
ServeReleaseOption = Annotated[
    str | None, typer.Option("--release", help="Serve only one channel of this release; needs --channel")
]
ServeChannelOption = Annotated[str | None, typer.Option("--channel", help="Serve only this channel; needs --release")]


def _served_channel(release: str | None, channel: str | None) -> tuple[str, str] | None:
    """Return the one channel to serve, or None for the whole feed."""
    if release is None and channel is None:
        return None
    if release is None or channel is None:
        console.print("--release and --channel go together: give both to serve one channel, or neither")
        raise typer.Exit(code=2)
    for option, value in (("--release", release), ("--channel", channel)):
        if not feed_mod.is_directory_name(value):
            console.print(f"{option} must be one directory name, got {markup_safe(repr(value))}", soft_wrap=True)
            raise typer.Exit(code=2)
    return release, channel


def _open_view(feed_root: Path, release: str, channel: str) -> Path:
    _require_index_channel(feed_root, release, channel)
    try:
        return feed_serve.open_channel_view(feed_root, release, channel)
    except OSError as exc:
        console.print(f"cannot serve {markup_safe(f'{release}/{channel}')}: {markup_safe(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc


@feed_app.command("serve")
def serve(
    kas_yaml: OptionalKasYaml = None,
    workspace: WorkspaceOption = None,
    release: ServeReleaseOption = None,
    channel: ServeChannelOption = None,
    port: PortOption = feed_serve.DEFAULT_PORT,
    bind: BindOption = feed_serve.DEFAULT_BIND,
) -> None:
    """Serve the feed root, or one channel of it, over HTTP in the background."""
    only = _served_channel(release, channel)
    cfg = _resolve_daemon_cfg(workspace, kas_yaml)
    root = feed_mod.resolve_feed_root(cfg)
    what = str(root)
    if only is not None:
        what = markup_safe(f"{root} {'/'.join(only)}")
        root = _open_view(root, *only)
    if feed_serve.is_serving(root):
        running_port = feed_serve.recorded_port(root)
        where = f" at http://localhost:{running_port}" if running_port is not None else ""
        console.print(f"already serving {what}{where}")
        return

    pid = feed_serve.start_serving(root, port=port, bind=bind)
    if pid is None:
        console.print(
            f"failed to serve {what}: nothing came up on {bind}:{port} - the port is "
            "most likely already in use. Pass --port to pick another."
        )
        raise typer.Exit(code=1)
    console.print(f"serving {what} at http://localhost:{port} (bind {bind}, pid {pid})")


@feed_app.command("stop")
def stop(
    kas_yaml: OptionalKasYaml = None,
    workspace: WorkspaceOption = None,
) -> None:
    """Stop the feed's static servers, those of single channels included."""
    cfg = _resolve_daemon_cfg(workspace, kas_yaml)
    feed_root = feed_mod.resolve_feed_root(cfg)
    # Every root, not the first that runs: a plain `feed serve`, a `refresh --serve`
    # and servers of single channels can run side by side.
    roots = [feed_root, feed_serve.delta_root_of(feed_root), *feed_serve.channel_views(feed_root)]
    stopped = [feed_serve.stop_serving(root) for root in roots]
    if any(stopped):
        console.print("stopped")
    else:
        console.print("not running")


@feed_app.command("status")
def status(
    kas_yaml: OptionalKasYaml = None,
    workspace: WorkspaceOption = None,
    release: ReleaseOption = feed_mod.DEFAULT_RELEASE,
    channel: ChannelOption = feed_mod.DEFAULT_CHANNEL,
    port: PortOption = feed_serve.DEFAULT_PORT,
) -> None:
    """Report what the feed holds, without starting anything."""
    cfg = _resolve_daemon_cfg(workspace, kas_yaml)
    feed_root = feed_mod.resolve_feed_root(cfg)
    report = feed_serve.feed_status(
        feed_root,
        release=release,
        channel=channel,
        port=port,
    )
    targets = cast("list[str]", report["targets"])
    console.print(f"feed:     {report['feed_root']}")
    console.print(f"channel:  {report['channel_root']}")
    console.print(f"targets:  {', '.join(targets) or '(none)'}")
    console.print(f"packages: {report['pool_entries']}")
    console.print(f"snapshot: {', '.join(cast('list[str]', report['snapshots'])) or '(none)'}")
    console.print(f"serving:  {'yes, ' + str(report['url']) if report['serving'] else 'no'}")
    for view in feed_serve.channel_views(feed_root):
        if feed_serve.is_serving(view):
            url = f"http://localhost:{feed_serve.recorded_port(view)}"
            console.print(f"serving:  {markup_safe(f'{view.parent.name}/{view.name}')}, {markup_safe(url)}")

    # The stage holds files only while a sync runs or after one stopped, and `gc`
    # does not touch it, so its size is reported here: "gc freed nothing" must not
    # read as "nothing is using disk".
    stage = feed_mod.resolve_stage_root(cfg)
    size = _tree_gib(stage) if stage.is_dir() else None
    if size is not None:
        console.print(
            f"stage:    {markup_safe(str(stage))} "
            f"({size:.2f} GiB, not pruned by gc; the next sync of a channel clears its part)",
            soft_wrap=True,
        )


def _tree_gib(root: Path) -> float | None:
    """Return the size of a directory's files in GiB, or None when it holds none.

    Links are not files here, and what cannot be stat'd is ignored.
    """
    total = None
    for entry in root.rglob("*"):
        if entry.is_file() and not entry.is_symlink():
            try:
                total = (total or 0) + entry.stat().st_size
            except OSError:
                continue
    return None if total is None else total / 2**30


@feed_app.command("gc")
def gc(
    kas_yaml: OptionalKasYaml = None,
    workspace: WorkspaceOption = None,
    release: ReleaseOption = feed_mod.DEFAULT_RELEASE,
    channel: ChannelOption = feed_mod.DEFAULT_CHANNEL,
    keep: Annotated[int, typer.Option("--keep", min=1, help="Snapshots to retain by age")] = 3,
    confirm: Annotated[bool, typer.Option("--confirm", help="Actually remove; default previews")] = False,
) -> None:
    """Prune old snapshots, stale metadata and orphaned pool entries."""
    cfg = _resolve_daemon_cfg(workspace, kas_yaml)
    feed_root = feed_mod.resolve_feed_root(cfg)
    # Refused before the lock: taking it creates the feed root, so a mistyped or
    # unmounted feed_dir would otherwise get a fresh directory first.
    _require_gc_channel(feed_root, release, channel)
    if not confirm:
        # A preview writes nothing, so it must not wait behind a long sync.
        _run_gc(feed_root, release, channel, keep, confirm)
        return
    with _locked(feed_root):
        _run_gc(feed_root, release, channel, keep, confirm)


def _require_gc_channel(feed_root: Path, release: str, channel: str) -> Path:
    channel_dir = feed_mod.channel_root(feed_root, release=release, channel=channel)

    # Refuse rather than plan against a channel that is not there. Without a kas
    # YAML the workspace comes from a CWD walk, so the resolved feed root can be
    # one this operator never synced - and an absent channel is what that looks
    # like. Planning it would report a clean no-op for the wrong tree.
    if not channel_dir.is_dir():
        console.print(
            f"no such channel: {channel_dir}. Nothing was examined. Check --release/--channel, "
            "or pass the kas YAML (or --workspace) so the feed root resolves to the one you synced."
        )
        raise typer.Exit(code=1)
    return channel_dir


def _run_gc(feed_root: Path, release: str, channel: str, keep: int, confirm: bool) -> None:
    channel_dir = _require_gc_channel(feed_root, release, channel)

    console.print(f"feed:    {feed_root}")
    console.print(f"channel: {channel_dir}")

    plan = feed_retention.plan_retention(channel_dir, feed_root=feed_root, keep=keep)

    if plan.unreadable_pointers:
        console.print(
            f"{len(plan.unreadable_pointers)} pointer(s) exist but name no snapshot, so which "
            f"ones clients are pinning is unknown; no snapshot will be removed. "
            f"First: {plan.unreadable_pointers[0]}"
        )

    if plan.foreign_snapshot_entries:
        console.print(
            f"ignored under snapshots/: {', '.join(plan.foreign_snapshot_entries)} "
            "(not snapshot ids, or symlinks) - left alone, and not counted against --keep"
        )

    if plan.pool_reclaim_suppressed:
        console.print(
            f"pool reclamation SUPPRESSED: {len(plan.unreadable_primaries)} package list(s) "
            "could not be read, so which pool entries they reference is unknown. "
            f"First: {plan.unreadable_primaries[0]}"
        )

    if plan.is_empty:
        console.print(
            f"nothing to reclaim: {len(plan.kept_snapshots)} snapshot(s) retained, "
            "no stale metadata, no orphaned pool entries"
        )
        return

    result = feed_retention.apply_retention(plan, feed_root=feed_root, confirm=confirm)
    verb = "removed" if result.applied else "would remove"

    console.print(f"{verb} snapshots: {', '.join(result.removed_snapshots) or '(none)'}")
    console.print(f"{verb} stale metadata: {len(result.removed_metadata)} file(s)")
    console.print(f"{verb} pool entries: {len(result.removed_pool)}")
    console.print(f"{'freed' if result.applied else 'would free'}: {result.freed_bytes / 2**30:.2f} GiB")
    console.print(f"retained snapshots: {', '.join(plan.kept_snapshots) or '(none)'}")

    if plan.unreadable_indexes:
        console.print(
            f"skipped {len(plan.unreadable_indexes)} repository(ies) whose repomd.xml "
            "could not be read; their metadata was left alone"
        )

    if result.failed_snapshots:
        console.print(f"FAILED to remove: {', '.join(result.failed_snapshots)}")

    if not result.applied:
        console.print("preview only; pass --confirm to remove")
        return

    if not result.audit_clean:
        # A dangling reference means the run left a repository serving an index
        # that names a package which is gone - worse than a missing repository,
        # because it fails at download rather than at resolve. An unreadable
        # primary is not a pass either: it is a repository the audit could not
        # check, so reporting it as clean is how a real break hides.
        for idx, missing in result.dangling[:10]:
            console.print(f"  dangling: {idx} -> {missing}")
        for primary in result.unreadable_primaries[:10]:
            console.print(f"  unverifiable: {primary}")
        console.print(
            f"ERROR: post-run audit not clean - {len(result.dangling)} dangling reference(s), "
            f"{len(result.unreadable_primaries)} unreadable package list(s)"
        )
        raise typer.Exit(code=1)


app.add_typer(feed_app, name="feed")
