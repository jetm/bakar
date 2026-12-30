"""The local deletes of ``bakar clean-cache --full``: empty a cache in place, or remove it whole.

``_cache_reset`` imports this module, so nothing here may import it back.
"""

from __future__ import annotations

import errno
import shutil
import stat
from pathlib import Path

from bakar.commands import _cache_reset_guards
from bakar.commands._app import console
from bakar.commands._helpers import _find_workspace_from_cwd
from bakar.commands._tree_removal import _print_leftover, _remove_tree_report
from bakar.fmt import neutralize
from bakar.fsremove import _with_residue, parallel_apply


def _remove_child(child: Path) -> tuple[Path, BaseException] | None:
    """Remove one direct child of an emptied root; return ``(path, error)`` on residue.

    A directory goes through ``shutil.rmtree``, which walks by descriptor and
    refuses a symlink, so a symlink a peer swaps into a peer-writable sstate tree
    after listing cannot redirect the delete outside it. The path-based
    :func:`bakar.fsremove.parallel_rmtree` re-resolves names and would follow it.
    An entry already gone (another node emptied it first) is not residue.
    """
    try:
        st = child.lstat()
        if not stat.S_ISDIR(st.st_mode):
            child.unlink()
            return None
    except FileNotFoundError:
        return None
    except OSError as exc:
        return (child, exc)

    errors: list[tuple[Path, OSError]] = []

    def _onexc(func: object, p: str, exc: BaseException) -> None:
        if isinstance(exc, FileNotFoundError):
            return
        if isinstance(exc, OSError):
            errors.append((Path(p), exc.with_traceback(None)))

    shutil.rmtree(child, onexc=_onexc)
    if not errors:
        return None
    # A directory refused as non-empty only repeats the residue below it.
    causes = [e for e in errors if e[1].errno not in (errno.ENOTEMPTY, errno.EEXIST)] or errors
    first_path, first_err = causes[0]
    return (first_path, _with_residue(first_err, len(causes), errors))


def _empty_dir_in_place(path: Path) -> list[tuple[Path, BaseException]]:
    """Delete every child of *path* but keep *path* itself (NFS-safe).

    Removing and recreating an NFS-exported directory swaps its inode and breaks
    every client mount (the secondary sees ESTALE). Emptying its contents in place
    cools the shared cache for all nodes while preserving the export root. Creates
    *path* first when absent - bakar doctor needs it to exist.

    Returns ``(path, error)`` for each child that could not be fully removed, or
    the root itself when it cannot be created or listed; an empty list means
    *path* is now empty. Children are removed across the shared pool, each by
    :func:`_remove_child`.
    """
    try:
        path.mkdir(parents=True, exist_ok=True)
        children = list(path.iterdir())
    except OSError as exc:
        return [(path, exc)]
    results = parallel_apply(children, _remove_child, f"Emptying {neutralize(path.name)}/", show_eta=False)
    return [r for r in results if r is not None]


def _protected_paths(paths: list[Path]) -> list[Path]:
    """*paths*, the workspace and its build directories, resolved, for :func:`_wipe_local_dir`.

    Call this before the first delete: it reads the cwd, which may be a
    directory that the reset removes.
    """
    protected = [p.resolve() for p in paths]
    ws = _find_workspace_from_cwd()
    if ws is not None:
        protected.append(ws.resolve())
        protected.extend(b.resolve() for b in ws.glob("build-*") if b.is_dir())
    reset_ws = _cache_reset_guards._reset_workspace_from_cwd()
    if reset_ws is not None:
        protected.append(reset_ws)
    return protected


def _empty_linked_build_dir(link: Path, protected: list[Path]) -> int:
    """Empty the target of a linked build dir, keeping the link; return the leftover count.

    The target is itself one of the *protected* build directories, so it alone is taken out.
    """
    target = link.resolve()
    return _wipe_local_dir(link, [p for p in protected if p != target])


def _keep_linked_dir(link: Path) -> int:
    """Report a ``build-*`` link whose target is no build directory; return the leftover count.

    An empty target, such as one an earlier reset emptied, is no leftover. A
    missing target is one: its disk may only be unmounted.
    """
    if _cache_reset_guards._is_empty_dir(link):
        _cache_reset_guards._log(f"{neutralize(link)} is a link to an empty directory; nothing to empty")
        return 0
    shown_link, shown_target = neutralize(link), neutralize(link.resolve())
    why = "holds no BitBake configuration or is a source checkout"
    if not link.exists():
        why = "does not exist (an unmounted disk?)"
    console.print(
        f"[red]kept[/] {shown_link} -> {shown_target}: the target {neutralize(why)}",
        highlight=False,
        soft_wrap=True,
    )
    return 1


def _wipe_local_dir(c: Path, protected: list[Path]) -> int:
    """Wipe a local cache dir; return the leftover count.

    A symlinked root is resolved and its target emptied in place, keeping the
    link: removing only the link would report the cache removed while every
    cached object in the target stays warm. A target that
    :func:`_refused_wipe_target` rejects is refused and counted as a leftover,
    so a cache link cannot be pointed at the workspace. *protected* comes from
    :func:`_protected_paths`.
    """
    if not c.is_symlink():
        return 0 if _remove_tree_report(c, f"Removing {neutralize(c.name)}/") else 1
    target = c.resolve()
    if not target.is_dir():
        _cache_reset_guards._log(f"{neutralize(c)} is a symlink that does not reach a directory; nothing to wipe")
        return 0
    reason = _cache_reset_guards._refused_wipe_target(target, protected)
    if reason is not None:
        shown_link, shown_target, shown_why = neutralize(c), neutralize(target), neutralize(reason)
        console.print(
            f"[red]refusing to empty[/] {shown_link} -> {shown_target}: the target is {shown_why}",
            highlight=False,
        )
        return 1
    leftover = _empty_dir_in_place(target)
    for path, err in leftover:
        _print_leftover(target, path, err)
    if not leftover:
        shown_target, shown_link = neutralize(target), neutralize(c)
        console.print(f"[green]emptied[/] {shown_target} (via symlink {shown_link})", highlight=False)
    return len(leftover)
