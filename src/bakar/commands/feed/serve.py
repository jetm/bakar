"""The ``bakar feed`` verbs that serve the feed, report on it and prune it.

``serve``, ``stop``, ``status`` and ``gc``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, cast

import typer

from bakar import feed as feed_mod
from bakar.commands._app import console
from bakar.commands._helpers import WorkspaceOption
from bakar.commands._workspace import _resolve_daemon_cfg
from bakar.commands.feed._common import (
    BindOption,
    ChannelOption,
    OptionalKasYaml,
    PortOption,
    ReleaseOption,
    ServeChannelOption,
    ServeReleaseOption,
    _locked,
    _require_index_channel,
    feed_app,
)
from bakar.diagnostics import markup_safe
from bakar.feed import layout as feed_layout
from bakar.feed import retention as feed_retention
from bakar.feed import serve as feed_serve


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
            f"ignored under {feed_layout.SNAPSHOTS_DIR}/: {', '.join(plan.foreign_snapshot_entries)} "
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
            f"skipped {len(plan.unreadable_indexes)} repository(ies) whose {feed_layout.REPOMD} "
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
