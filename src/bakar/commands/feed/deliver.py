"""The ``bakar feed`` verbs that take a build's packages into a feed.

``doctor``, ``sync``, ``refresh`` and the hidden ``describe`` that a remote
refresh runs on the build host.
"""

from __future__ import annotations

import dataclasses
import subprocess
from pathlib import Path
from typing import Annotated, cast

import typer
from rich.markup import escape

from bakar import feed as feed_mod
from bakar.commands import _feed_config, _feed_refresh, _feed_refresh_output, _feed_refresh_remote
from bakar.commands._app import console
from bakar.commands._feed_describe import DescribeError, describe_build
from bakar.commands._helpers import WorkspaceOption
from bakar.commands._workspace import _resolve_daemon_cfg
from bakar.commands.feed._common import (
    AdvertiseOption,
    AllowPinMismatchOption,
    BaseChannelOption,
    BaseReleaseOption,
    BaseSnapshotOption,
    BindOption,
    FromHostOption,
    InferredChannelOption,
    InferredReleaseOption,
    KasYamlArgument,
    OptionalKasYaml,
    PortOption,
    ProjectOption,
    RecipeOption,
    RefreshYesOption,
    RunIdOption,
    RunOption,
    ServeOption,
    SnapshotOption,
    _default_release_channel,
    _locked,
    _report_preflight,
    feed_app,
)
from bakar.diagnostics import Status, markup_safe
from bakar.feed import describe as feed_describe
from bakar.feed import layout as feed_layout
from bakar.feed import merge as feed_merge
from bakar.feed import ops as feed_ops
from bakar.feed import preflight as feed_preflight
from bakar.feed import refresh as feed_refresh
from bakar.feed import serve as feed_serve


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

    cfg = _feed_config._resolve_refresh_cfg(workspace, kas_yaml)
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
        work_root=feed_root.parent / f"{feed_root.name}{feed_layout.DELTA_SUFFIX}-stage",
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
