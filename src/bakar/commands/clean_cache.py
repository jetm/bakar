"""bakar clean-cache - prune stale sstate-cache and ccache entries by age.

With ``--full`` the command instead runs a total cold-reset of the sccache-dist
cluster and Yocto caches (ported from the former ``scripts/clean-all-cache.sh``):
it empties the shared sstate in place (NFS-safe), wipes each node's build dir, the
sccache client disk cache, and the local ccache dir, stops the client daemon, then
wipes and reinitialises the sccache-dist server on every cluster node. Unless
``--force`` is passed, it refuses to run while a bitbake build is live (the reset
would abort it) or when a node cannot be asked, and stops midway when a build
starts on this host. It verifies distribution is back before returning.
"""

from __future__ import annotations

import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import typer

from bakar.commands import _cache_prune, _cache_reset, _cache_reset_guards, _tree_removal
from bakar.commands._app import app, console
from bakar.commands._cache_reset import _resolve_ccache_dir, _resolve_sstate_dir
from bakar.fmt import neutralize


def _fmt_size(n_bytes: int) -> str:
    from bakar.fmt import fmt_bytes_iec

    return fmt_bytes_iec(n_bytes)


def _prune_sstate(stale: list[Path], sstate_dir: Path, stat_attr: str, cutoff_ts: float) -> int:
    """Delete *stale*, print the result, and return how many files could not be deleted."""
    why = ""
    try:
        removed, freed, empty_dirs = _cache_prune._delete_stale(stale, sstate_dir)
    except OSError as exc:
        removed = freed = empty_dirs = 0
        why = f" ({exc})"
    console.print(f"[green]sstate: deleted[/] {removed:,} files ([bold]{_fmt_size(freed)}[/] freed)")
    if empty_dirs:
        console.print(f"sstate: removed {empty_dirs} empty directories")

    staging = _cache_prune._staging_dir(sstate_dir)
    try:
        staged = len(list(staging.iterdir()))
    except FileNotFoundError, NotADirectoryError:
        staged = 0
    except OSError as exc:
        staged = 1
        why = f" ({exc})"
    in_place = sum(_cache_prune._still_stale(f, stat_attr, cutoff_ts) for f in stale if f.parent != staging)
    for count, where in ((staged, staging), (in_place, sstate_dir)):
        if count:
            console.print(
                f"[red]sstate: could not delete[/] {count:,} file(s), left in {neutralize(where)}{neutralize(why)}",
                highlight=False,
                soft_wrap=True,
            )
    return staged + in_place


@dataclass(frozen=True, kw_only=True)
class _CleanCacheCtx:
    """CLI flags for one ``clean-cache`` invocation."""

    older_than: int
    sstate_dir: Path | None
    ccache_dir: Path | None
    build_dir: Path | None
    full: bool
    sstate: bool
    ccache: bool
    yes: bool
    dry_run: bool
    force: bool


@app.command(name="clean-cache")
def clean_cache(
    older_than: Annotated[
        int,
        typer.Option("--older-than", help="Age threshold in days (default: 30)", min=1),
    ] = 30,
    sstate_dir: Annotated[
        str | None,
        typer.Option("--sstate-dir", help="Override SSTATE_DIR path", metavar="PATH"),
    ] = None,
    ccache_dir: Annotated[
        str | None,
        typer.Option("--ccache-dir", help="Override the ccache directory", metavar="PATH"),
    ] = None,
    build_dir: Annotated[
        Path | None,
        typer.Option("--build-dir", help="Override the per-node build dir wiped by --full"),
    ] = None,
    full: Annotated[
        bool,
        typer.Option(
            "--full",
            help="Total cold-reset of the sccache-dist cluster and caches (ignores --older-than)",
        ),
    ] = False,
    sstate: Annotated[
        bool,
        typer.Option("--sstate/--no-sstate", help="Prune the sstate cache (default: on)"),
    ] = True,
    ccache: Annotated[
        bool,
        typer.Option("--ccache/--no-ccache", help="Evict the ccache (default: on)"),
    ] = True,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Skip confirmation prompt (for scripting)"),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", "-n", help="Scan and report without deleting or prompting"),
    ] = False,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="With --full, reset without looking for a running bitbake build here or on the secondary "
            "nodes, even when the nodes cannot be listed or give no answer",
        ),
    ] = False,
) -> None:
    """Prune sstate and ccache entries older than N days.

    sstate is pruned by removing files older than the threshold (atime only on
    strictatime mounts, mtime on relatime/noatime mounts where atime is not a
    reliable last-read signal). ccache is pruned with
    `ccache --evict-older-than Nd` - ccache keeps its own index, so age-based
    eviction must go through ccache itself. Restrict to one cache with
    --no-sstate / --no-ccache.

    SSTATE_DIR is resolved from --sstate-dir, then the SSTATE_DIR env var, then
    ~/.config/bakar/config.toml. The ccache directory is resolved from
    --ccache-dir, then build.ccache_shared / build.ccache_dir, then the current
    workspace's per-workspace cache.

    --full instead runs a total cold-reset of the sccache-dist cluster and
    caches: it empties the shared sstate in place, wipes each node's build dir,
    the sccache client cache, and the local ccache dir (resolved as above),
    stops the client daemon, and resets the sccache-dist server on every cluster
    node. --full ignores the age-based prune options (--older-than / --sstate /
    --ccache). Unless --force is given, it refuses when a bitbake build is
    running (the reset would abort it) or when the secondary nodes cannot be
    listed or do not answer, and skips the remaining steps when a build starts
    on this host meanwhile. It verifies the sccache-dist server is serving again
    before returning.
    """
    # Checked as typed: ``Path("")`` is ``Path(".")``. --full has its own refusal.
    for option, value in (("--sstate-dir", sstate_dir), ("--ccache-dir", ccache_dir)):
        if value == "" and not full:
            console.print(
                f"[red]refusing to prune:[/] {option} is empty; name the directory; nothing was removed",
                highlight=False,
                soft_wrap=True,
            )
            raise typer.Exit(code=2)
    _clean_cache_impl(
        _CleanCacheCtx(
            older_than=older_than,
            sstate_dir=None if sstate_dir is None else Path(sstate_dir),
            ccache_dir=None if ccache_dir is None else Path(ccache_dir),
            build_dir=build_dir,
            full=full,
            sstate=sstate,
            ccache=ccache,
            yes=yes,
            dry_run=dry_run,
            force=force,
        )
    )


def _clean_cache_impl(ctx: _CleanCacheCtx) -> None:
    """Body of ``clean-cache``, kept in this module so bare-name patches reach it."""
    if ctx.full:
        console.print(
            "[yellow]--full:[/] total cold-reset; the age-based prune options "
            "(--older-than / --sstate / --ccache) are ignored.",
        )
        _cache_reset._run_full_reset(
            sstate_override=ctx.sstate_dir,
            build_dir_override=ctx.build_dir,
            ccache_override=ctx.ccache_dir,
            yes=ctx.yes,
            dry_run=ctx.dry_run,
            force=ctx.force,
        )
        return

    if not ctx.sstate and not ctx.ccache:
        console.print("[yellow]Nothing to do[/] (both --no-sstate and --no-ccache).")
        raise typer.Exit

    # --- plan sstate ---
    sstate_ok = False
    sstate_effective: Path | None = None
    stale: list[Path] = []
    sstate_total = 0
    stat_attr = "st_mtime"
    cutoff_ts = time.time() - ctx.older_than * 86_400
    if ctx.sstate:
        sstate_effective = _resolve_sstate_dir(ctx.sstate_dir)
        # A typed path is relative to the shell; BitBake resolves a setting from the build directory.
        if sstate_effective is not None and ctx.sstate_dir is None:
            unplaceable = _tree_removal._unplaceable_reason(_cache_reset._sstate_setting(), sstate_effective)
            if unplaceable is not None:
                console.print(
                    f"[red]refusing to prune:[/] {neutralize(unplaceable)}; nothing was removed",
                    highlight=False,
                    soft_wrap=True,
                )
                raise typer.Exit(code=2)
        if sstate_effective is None:
            console.print(
                "[red]SSTATE_DIR not set.[/] Export it as an env var or add "
                "'sstate_dir = \"/path\"' under \\[build] in ~/.config/bakar/config.toml"
            )
        elif not sstate_effective.is_dir():
            console.print(f"[red]SSTATE_DIR does not exist:[/] {neutralize(sstate_effective)}")
        else:
            ws = _cache_reset_guards._reset_workspace_from_cwd()
            reason = _cache_reset_guards._refused_wipe_target(
                sstate_effective.resolve(), [ws] if ws is not None else []
            )
            if reason is not None:
                refusal = f"SSTATE_DIR {_cache_reset_guards._link_desc(sstate_effective)} is {reason}"
                console.print(
                    f"[red]refusing to prune:[/] {neutralize(refusal)}; nothing was removed",
                    highlight=False,
                    soft_wrap=True,
                )
                raise typer.Exit(code=2)
            use_atime = _cache_prune._atime_tracked(sstate_effective)
            console.print(f"SSTATE_DIR : {neutralize(sstate_effective)}")
            if use_atime:
                time_label = "atime (last read)"
            else:
                console.print(
                    "[yellow]Warning:[/] this filesystem is mounted relatime or noatime, "
                    "so access times are not a reliable last-read signal (a backup or indexer "
                    "pass resets them). Falling back to [bold]mtime[/].\n"
                    "bitbake from OE-core 5.0 (scarthgap) on refreshes a file's mtime whenever it reuses it, so "
                    "there mtime is the last use. On older releases mtime is the creation date, and a file past "
                    "the threshold is removed even if reused recently."
                )
                time_label = "mtime (last use on OE-core 5.0+, creation date before)"
            console.print(f"Time basis : {time_label}")
            console.print(f"Threshold  : {ctx.older_than} days")
            stat_attr = "st_atime" if use_atime else "st_mtime"
            stale, sstate_total = _cache_prune._scan_stale_files(sstate_effective, stat_attr, cutoff_ts)
            if stale:
                console.print(
                    f"sstate     : [bold]{len(stale):,}[/] files older than {ctx.older_than} days, "
                    f"totalling [bold]{_fmt_size(sstate_total)}[/]"
                )
            else:
                console.print(f"[green]sstate: Nothing to remove.[/] No files older than {ctx.older_than} days.")
            sstate_ok = True

    # --- plan ccache ---
    ccache_ok = False
    ccache_effective: Path | None = None
    ccache_before: int | None = None
    if ctx.ccache:
        ccache_effective = _resolve_ccache_dir(ctx.ccache_dir)
        if ccache_effective is not None and ctx.ccache_dir is None:
            unplaceable = _tree_removal._unplaceable_reason("ccache_dir", ccache_effective)
            if unplaceable is not None:
                console.print(
                    f"[red]refusing to prune:[/] {neutralize(unplaceable)}; nothing was removed",
                    highlight=False,
                    soft_wrap=True,
                )
                raise typer.Exit(code=2)
        if ccache_effective is None:
            console.print(
                "[yellow]ccache:[/] no cache directory (not in a workspace and no "
                "\\[build] ccache_shared / ccache_dir set); skipping. Pass --ccache-dir to target one."
            )
        elif not ccache_effective.is_dir():
            console.print(f"[yellow]ccache:[/] {neutralize(ccache_effective)} absent; skipping.")
        elif shutil.which("ccache") is None:
            console.print("[yellow]ccache:[/] binary not on PATH; skipping.")
        else:
            ccache_before = _cache_prune._ccache_size_kib(ccache_effective)
            size_note = f" ({_fmt_size(ccache_before * 1024)})" if ccache_before is not None else ""
            console.print(f"ccache     : {neutralize(ccache_effective)}{size_note}")
            ccache_ok = True

    if not sstate_ok and not ccache_ok:
        raise typer.Exit(code=2)

    if ctx.dry_run:
        console.print()
        console.print(f"Dry run - no changes made (would evict ccache entries older than {ctx.older_than} days).")
        return

    actions: list[str] = []
    if sstate_ok and stale:
        actions.append(f"delete {len(stale):,} sstate files ({_fmt_size(sstate_total)})")
    if ccache_ok:
        actions.append(f"evict ccache entries older than {ctx.older_than} days")
    if not actions:
        return

    console.print()
    if not ctx.yes:
        confirmed = typer.confirm("Proceed to " + " and ".join(actions) + "?")
        if not confirmed:
            console.print("Aborted.")
            raise typer.Exit

    failed = False
    if sstate_ok and stale and sstate_effective is not None:
        failed = _prune_sstate(stale, sstate_effective, stat_attr, cutoff_ts) > 0

    if ccache_ok and ccache_effective is not None:
        evict_error = _cache_prune._ccache_evict(ccache_effective, ctx.older_than)
        if evict_error is None:
            after = _cache_prune._ccache_size_kib(ccache_effective)
            if ccache_before is not None and after is not None:
                freed_str = _fmt_size(max(0, ccache_before - after) * 1024)
                console.print(
                    f"[green]ccache: evicted[/] entries older than {ctx.older_than} days ([bold]{freed_str}[/] freed)"
                )
            else:
                console.print(f"[green]ccache: evicted[/] entries older than {ctx.older_than} days")
        else:
            console.print(
                f"[red]ccache: eviction failed:[/] {neutralize(evict_error)}", highlight=False, soft_wrap=True
            )
            failed = True

    if failed:
        raise typer.Exit(code=1)
