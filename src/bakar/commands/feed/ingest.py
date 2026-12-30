"""The ``bakar feed`` verbs that take in packages from elsewhere or read a channel's content.

``mirror``, ``import``, ``compose``, ``check`` and ``index``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, cast

import typer
from rich.markup import escape

from bakar import feed as feed_mod
from bakar.commands import _feed_check
from bakar.commands._app import console
from bakar.commands._helpers import WorkspaceOption
from bakar.commands._workspace import _resolve_daemon_cfg, invoking_cwd
from bakar.commands.feed._common import (
    ChannelOption,
    ComposeAgainstOption,
    ComposeChannelOption,
    ComposeNameOption,
    ComposeReleaseOption,
    ComposeSourceOption,
    ComposeStrictOption,
    ComposeTargetOption,
    ImportChannelOption,
    ImportLabelOption,
    ImportLayoutOption,
    ImportReleaseOption,
    ImportRepoOption,
    ImportScriptsOption,
    ImportSourceArgument,
    InferredChannelOption,
    InferredReleaseOption,
    MetadataOnlyOption,
    OptionalKasYaml,
    ReleaseOption,
    RepoOption,
    SourceUrlArgument,
    TargetOption,
    _default_release_channel,
    _locked,
    _report_preflight,
    _require_index_channel,
    feed_app,
)
from bakar.diagnostics import markup_safe
from bakar.feed import compose as feed_compose
from bakar.feed import compose_source as feed_compose_source
from bakar.feed import import_args as feed_import_args
from bakar.feed import importer as feed_import
from bakar.feed import index as feed_index
from bakar.feed import mirror as feed_mirror
from bakar.feed import ops as feed_ops
from bakar.feed import preflight as feed_preflight
from bakar.feed import shadow as feed_shadow
from bakar.fmt import fmt_bytes_iec, neutralize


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
    console.print(f"source: {neutralize(result.source_channel)}", soft_wrap=True, highlight=False)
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


def _write_index(feed_root: Path, release: str, channel: str) -> None:
    channel_dir = _require_index_channel(feed_root, release, channel)

    path = feed_index.write_targets_index(channel_dir)
    machines = list(feed_index.derive_targets(channel_dir))
    console.print(f"feed: {feed_root}")
    console.print(f"wrote {path}")
    console.print(f"targets: {', '.join(machines) or '(none rendered yet)'}")
