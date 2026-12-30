"""Build-directory removal: the live-build gate, the move aside and the delete."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import TYPE_CHECKING

import typer
from rich.markup import escape

from bakar import bounded_probe
from bakar.diagnostics import markup_safe
from bakar.fmt import neutralize

if TYPE_CHECKING:
    from collections.abc import Sequence

    from bakar.config import BuildConfig
    from bakar.steps.kas_lock import GateVerdict


def _print_leftover(target: Path, path: Path, err: BaseException) -> None:
    """Print one undeletable leftover in the wording ``bakar clean`` uses."""
    from bakar.commands import console

    total = getattr(err, "residue_count", 1)
    more = f" (+{total - 1} more undeletable entries)" if total > 1 else ""
    # Build-tree filenames are untrusted: ``x[`` raises MarkupError, ``[id].js``
    # loses its text, and an OSC escape reaches the terminal.
    console.print(
        f"[red]could not fully remove[/] {neutralize(target)}: {neutralize(path)}: {neutralize(err)}{more}",
        highlight=False,
    )


def _remove_tree_report(target: Path, description: str, *, label: Path | None = None) -> bool:
    """Remove ``target`` via ``parallel_rmtree``; return False naming the residue.

    ``label`` is the path shown in the "removed" line when ``target`` is a
    trash sibling standing in for the directory the user asked to remove.

    A partial removal must not read as success: the caller would go on to build
    on a half-deleted tree. Prints "removed" only when nothing was left behind.
    A symlink is unlinked, never followed, and the line says that only the link
    went.
    """
    from bakar.commands import console
    from bakar.fsremove import parallel_rmtree

    # Read before the unlink, from the path that exists now: the trash sibling
    # keeps the link's parent, so a relative target still resolves against it.
    try:
        kept = os.readlink(target)
    except OSError:
        kept = None  # not a link
    residue = parallel_rmtree(target, description=description)
    if residue is not None:
        path, err = residue
        _print_leftover(target, path, err)
        return False
    shown = label if label is not None else target
    if kept is None:
        console.print(f"[green]removed[/] {neutralize(shown)}")
    else:
        console.print(
            f"[green]removed the link[/] {neutralize(shown)}; "
            f"its target {neutralize(shown.parent / kept)} was not touched",
            highlight=False,
            soft_wrap=True,
        )
    return True


_TRASH_PREFIX = ".bakar-trash-"
_TRASH_RE = re.compile(r"^\.bakar-trash-(\d+)-")


def _restore_trash(target: Path, trash: Path) -> None:
    """Put an undeleted ``trash`` back under ``target`` so a rerun retries as before.

    When ``target`` is occupied (a build started meanwhile) the trash stays and
    its path is printed; the next run's sweep handles it once this pid is dead.
    """
    from bakar.commands import console

    if os.path.lexists(target):
        console.print(
            f"[yellow]left the undeleted remainder at {neutralize(trash)} "
            f"({neutralize(target)} was recreated meanwhile)[/]",
            highlight=False,
        )
        return
    try:
        trash.rename(target)
    except OSError as exc:
        console.print(
            f"[yellow]could not restore {neutralize(target)} ({neutralize(exc)}); "
            f"the remainder is at {neutralize(trash)}[/]",
            highlight=False,
        )


def _remove_trees_or_exit(items: list[tuple[Path, str]]) -> None:
    """Remove every ``(target, description)``; exit 1 on any residue.

    Every target is first renamed to a sibling ``.bakar-trash-<pid>-<name>`` and
    only then are the trashes deleted, so a build that starts while any delete
    runs creates fresh directories the removal never touches (the live-build
    gate ran before the delete and cannot see it). A residue or an interrupt
    renames the undeleted trashes back (:func:`_restore_trash`) so a rerun sees
    exactly what it saw before. A failed rename falls back to an in-place delete
    and says so.
    """
    from bakar.commands import console

    moved: list[tuple[Path, Path, str]] = []
    in_place: list[tuple[Path, str]] = []
    for target, description in items:
        trash = target.with_name(f"{_TRASH_PREFIX}{os.getpid()}-{target.name}")
        try:
            target.rename(trash)
        except OSError as exc:
            console.print(
                f"[yellow]warning: could not move {neutralize(target)} aside ({neutralize(exc)}); "
                "removing it in place[/]",
                highlight=False,
            )
            in_place.append((target, description))
        else:
            moved.append((target, trash, description))

    pending = list(moved)
    try:
        while pending:
            target, trash, description = pending[0]
            if not _remove_tree_report(trash, description, label=target):
                break
            pending.pop(0)
    except BaseException:
        # KeyboardInterrupt included: a half-deleted tree under a name nothing
        # looks at would let the rerun report success over leftovers.
        for target, trash, _ in pending:
            _restore_trash(target, trash)
        raise
    if pending:
        for target, trash, _ in pending:
            _restore_trash(target, trash)
        raise typer.Exit(1)
    for target, description in in_place:
        if not _remove_tree_report(target, description):
            raise typer.Exit(1)


def _remove_tree_or_exit(target: Path, description: str) -> None:
    """Remove ``target`` via :func:`_remove_trees_or_exit`; exit 1 on any residue."""
    _remove_trees_or_exit([(target, description)])


def _sweep_dead_trash(*parents: Path) -> None:
    """Delete ``.bakar-trash-<pid>-*`` siblings under ``parents`` whose pid is dead.

    A run killed between the rename and the delete strands its trash under a
    name nothing else looks at. Trash of a live pid is never touched (that run
    may still be deleting it). Leftovers are reported, not fatal.
    """
    from bakar.commands import console
    from bakar.proc_tree import pid_alive

    for parent in dict.fromkeys(parents):
        try:
            entries = sorted(parent.iterdir())
        except OSError:
            continue
        for entry in entries:
            m = _TRASH_RE.match(entry.name)
            if m is None or pid_alive(int(m.group(1))):
                continue
            if not _remove_tree_report(entry, f"Sweeping {neutralize(entry.name)}/"):
                console.print(f"[yellow]stale trash remains at {neutralize(entry)}[/]", highlight=False)


def _unplaceable_reason(setting: str, path: Path) -> str | None:
    """Why nothing here can say which directory *path* names, or None.

    BitBake expands ``${TOPDIR}`` and resolves from the build directory, not from here.
    """
    if path.is_absolute() and "${" not in str(path):
        return None
    return f"cannot tell where {setting} {path} points; set it to an absolute path without variables"


def _cache_inside_reason(
    trees: list[Path],
    configured: dict[str, str | None],
    *,
    emptied: Sequence[Path] = (),
) -> str | None:
    """Why removing ``trees`` would take a configured cache directory along, or None.

    ``configured`` maps ``SSTATE_DIR``/``DL_DIR`` to the config value; a
    non-empty environment variable wins over it, as it does for the build. An
    unset directory is never judged: BitBake's default lies in the build
    directory and goes with it. ``trees`` and ``emptied`` are those of
    :func:`_containment_reason`.
    """
    caches: list[tuple[str, Path]] = []
    for name, value in configured.items():
        env = os.environ.get(name)
        if env:
            caches.append((name, Path(env)))
        elif value:
            caches.append((name.lower(), Path(value)))
    return _containment_reason(caches, trees, emptied=emptied)


def _containment_reason(
    caches: list[tuple[str, Path]],
    trees: list[Path],
    *,
    emptied: Sequence[Path] = (),
) -> str | None:
    """Why removing ``trees`` would take one of ``caches`` along, or None.

    ``caches`` holds each setting's name and the directory in effect; the
    environment is not consulted.

    Both the written and the resolved path of the cache count. Of a tree only
    the parent is resolved: a tree that is a link loses the link, not its target.
    ``emptied`` names directories whose contents go instead, through a link too,
    so those are resolved in full.
    A path that cannot be resolved (a dead mount) is a reason too, because
    nothing then says where the files are.
    """
    if not caches or not (trees or emptied):
        return None

    def inside(setting: str, cache: Path, tree: str, *, same: bool) -> str:
        return (
            f"{setting} {cache} is {'the directory' if same else 'inside'} {tree}; "
            "move the cache directory out and point the setting to its new place"
        )

    for setting, cache in caches:
        reason = _unplaceable_reason(setting, cache)
        if reason is not None:
            return reason

    for setting, cache in caches:
        written = bounded_probe._lexical_normalize(cache)
        for tree in (*trees, *emptied):
            root = bounded_probe._lexical_normalize(tree)
            if written.is_relative_to(root):
                return inside(setting, cache, str(tree), same=written == root)

    # Bounded: a cache on a dead mount must not hang the clean.
    resolved = bounded_probe._resolve_bounded([*(c for _, c in caches), *(t.parent for t in trees), *emptied])
    roots: list[tuple[Path, Path | None, str]] = []
    for tree in trees:
        real_parent = resolved[tree.parent]
        real_tree = None if real_parent is None else bounded_probe._lexical_normalize(real_parent / tree.name)
        roots.append((tree, real_tree, str(tree)))
    for tree in emptied:
        real_tree = resolved[tree]
        linked = real_tree is not None and real_tree != bounded_probe._lexical_normalize(tree)
        roots.append((tree, real_tree, f"{tree} -> {real_tree}" if linked else str(tree)))
    for setting, cache in caches:
        real_cache = resolved[cache]
        for tree, real_tree, shown in roots:
            if real_cache is None or real_tree is None:
                return f"cannot tell whether {setting} {cache} is inside {tree}: the path could not be resolved"
            if real_cache.is_relative_to(real_tree):
                return inside(setting, cache, shown, same=real_cache == real_tree)
    return None


def _refuse_if_cache_inside(cfg: BuildConfig, tree: Path) -> None:
    """Exit 2 before any removal when the configured sstate or download directory goes with ``tree``."""
    from bakar.commands import console

    reason = _cache_inside_reason([tree], {"SSTATE_DIR": cfg.sstate_dir, "DL_DIR": cfg.dl_dir})
    if reason is None:
        return
    console.print(
        f"[red]refusing to remove {neutralize(tree)}:[/] {neutralize(reason)}; nothing was removed.",
        highlight=False,
        soft_wrap=True,
    )
    raise typer.Exit(code=2)


def _refuse_if_build_live(
    cfg: BuildConfig,
    *,
    action: str = "remove the build directory",
    doing: str = "removing the build directory",
    warn: bool = True,
) -> None:
    """Exit 1 before any removal when a build still holds this build directory.

    A ``peer-held`` marker refuses outright. The guard never reports a build
    running on THIS node (a marker naming this host returns None), so every
    non-peer verdict also consults :func:`kas_lock.local_build_holder`.
    ``unattributable`` and ``shared-inaction`` with no local holder only warn
    (``clean`` is the recovery path from an unreadable lock), after one
    re-read of the marker so a single failed read cannot pass for "no owner".

    ``warn=False`` keeps the refusal and drops the warning, for a gate that a
    later one repeats: the warning then prints once, next to the removal, and
    never ahead of a refusal.
    """
    from bakar.commands import console
    from bakar.steps import kas_lock

    verdict = kas_lock.removal_gate_verdict(cfg)
    if verdict.refuses:
        _print_gate_refusal(verdict, action)
        raise typer.Exit(1)
    if warn and verdict.kind == "warn":
        console.print(
            f"[yellow]warning: {markup_safe(verdict.warning)}; {doing} anyway[/]",
            highlight=False,
            soft_wrap=True,
        )


def _print_gate_refusal(verdict: GateVerdict, action: str) -> None:
    """Print the one refusal wording for a refusing :class:`GateVerdict`."""
    from bakar.commands import console

    console.print(
        f"[red]refusing to {action}: {markup_safe(verdict.label)}[/]{markup_safe(verdict.refusal)}",
        highlight=False,
        soft_wrap=True,
    )


def _clean_build_dir(cfg: BuildConfig, *, gated: bool = False) -> None:
    """Remove the BSP-specific ``build/`` dir. Shared by ``bakar clean``
    and ``bakar build --clean``. No-op if the dir is already absent; a link is
    removed, dangling or not, and its target kept. Exits 1 when the removal
    leaves anything behind.

    Uses :func:`bakar.fsremove.parallel_rmtree` - the same pooled-removal path
    ``clean-cache`` uses for sstate GC - so wiping a multi-hundred-GB ``tmp/``
    parallelizes per-recipe subtree deletion instead of serializing one rmtree.

    ``gated=True`` means the caller already ran :func:`_refuse_if_build_live`
    and the check is not repeated (a second run would print the unattributable
    warning twice). A configured cache directory inside ``build/`` refuses with
    exit 2 either way, see :func:`_refuse_if_cache_inside`.
    """
    build_dir = cfg.bsp_root / cfg.build_dir_name
    # Before the gate, whose warning announces a removal.
    _refuse_if_cache_inside(cfg, build_dir)
    if not gated:
        _refuse_if_build_live(cfg)
    tmpdir = cfg.resolved_tmpdir
    # tmpdir.parent is build_dir, where the bitbake-setup clean strands the trash of a killed tmp-only removal.
    _sweep_dead_trash(build_dir.parent, tmpdir.parent)
    items: list[tuple[Path, str]] = []
    if os.path.lexists(build_dir):
        items.append((build_dir, f"Removing {neutralize(build_dir.name)}/"))
    # The build directory moves aside before it is deleted, so a build
    # published during the delete finds none of the old tree.
    if items:
        _remove_trees_or_exit(items)


def _refuse_ti_clean_local_commits(cfg: BuildConfig, family: str, *, clean: bool) -> None:
    """Exit 2 for a TI ``--clean`` whose sync would refuse, before the build directory is gone."""
    from bakar.commands import console
    from bakar.steps.ti_layertool import local_commits_refusal

    if family == "ti" and clean and (message := local_commits_refusal(cfg)):
        console.print(f"[red]{escape(message)}[/]", soft_wrap=True, highlight=False, emoji=False)
        raise typer.Exit(code=2)
