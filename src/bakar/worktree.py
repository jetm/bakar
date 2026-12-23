"""Find the git checkout a kas YAML belongs to: linked worktrees and meta-avocado checkouts.

Linked worktrees are recognised by reading ``.git`` files; the only git process
started here reads the ``origin`` URL, which tells meta-avocado apart from
another repository checked out under that name. ``bakar.bsp_detect`` builds on
this module, so nothing here may import it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from bakar.gitutil import git_stdout

_META_AVOCADO = "meta-avocado"


def _origin_repo_name(path: Path) -> str | None:
    """Return the repository name the ``origin`` remote of the repo enclosing ``path`` points at.

    The enclosing repository is the nearest ancestor (or ``path`` itself when it
    is a directory) holding a ``.git`` entry of any kind. The URL is read through
    git, so includes and worktree config resolve as git defines them, and reduced
    to its last ``/``- or ``:``-separated component without a trailing ``/`` or
    ``.git``: scp, https and local-path forms of meta-avocado all give
    ``meta-avocado``. None when there is no enclosing repository, no origin, or
    git cannot answer.
    """
    try:
        resolved = path.resolve()
        start = resolved if resolved.is_dir() else resolved.parent
        root = next((c for c in (start, *start.parents) if (c / ".git").exists()), None)
    except OSError:
        return None
    if root is None:
        return None
    url = git_stdout(root, "config", "--get", "remote.origin.url")
    if url is None:
        return None
    name = re.split(r"[/:]", url.strip().rstrip("/"))[-1].removesuffix(".git")
    return name or None


def _origin_vetoes(path: Path) -> bool:
    """Return True when ``path``'s repository has an origin naming a repository other than meta-avocado.

    A repository with no origin is not vetoed, so a clone without a remote keeps
    the directory-name answer.
    """
    name = _origin_repo_name(path)
    return name is not None and name != _META_AVOCADO


@dataclass(frozen=True)
class LinkedWorktree:
    """A linked git worktree and the main checkout it belongs to."""

    checkout: Path
    main_checkout: Path


# Bare common-directory name -> the main checkout name a worktree of it stands for.
_BARE_MAIN_CHECKOUT_NAMES: dict[str, str] = {"meta-avocado.git": _META_AVOCADO}


def linked_worktree_common_dir(directory: Path) -> Path | None:
    """Return the resolved common git directory when ``directory`` is a linked worktree.

    Inspects only ``directory/.git`` and never starts git. A linked worktree
    has a ``.git`` *file* reading ``gitdir: <admin dir>``; the admin dir holds
    a ``commondir`` file naming the repository's common git directory, whatever
    that directory is called. A main checkout (``.git`` directory) and a
    submodule (admin dir without ``commondir``) yield None. Never raises.

    The mirror guard uses this directly so a worktree of a BARE repository (common
    directory not named ``.git``) is still seen as a worktree and cannot slip past it.
    """
    try:
        dot_git = directory / ".git"
        if not dot_git.is_file():
            return None
        lines = dot_git.read_text(encoding="utf-8").splitlines()
        if not lines or not lines[0].startswith("gitdir:"):
            return None
        admin = Path(lines[0][len("gitdir:") :].strip())
        if not admin.is_absolute():
            admin = directory / admin
        commondir_file = admin / "commondir"
        if not commondir_file.is_file():
            return None
        common = Path(commondir_file.read_text(encoding="utf-8").strip())
        if not common.is_absolute():
            common = admin / common
        return common.resolve()
    except OSError, UnicodeDecodeError:
        return None


def linked_worktree_at(directory: Path) -> LinkedWorktree | None:
    """Return the linked worktree rooted at ``directory`` whose main checkout is known, else None.

    Built on :func:`linked_worktree_common_dir`. The main checkout is the parent of
    a common directory named ``.git``. A worktree of a bare repository named in
    :data:`_BARE_MAIN_CHECKOUT_NAMES` (``meta-avocado.git``) gets a main checkout
    beside the bare directory under the mapped name (``meta-avocado``): that
    location does not exist on disk, and consumers read only its name and its
    parent. A worktree of any other bare repository has no main checkout and
    yields None here.
    """
    common = linked_worktree_common_dir(directory)
    if common is None:
        return None
    if common.name == ".git":
        main_checkout = common.parent
    elif common.name in _BARE_MAIN_CHECKOUT_NAMES:
        main_checkout = common.with_name(_BARE_MAIN_CHECKOUT_NAMES[common.name])
    else:
        return None
    try:
        return LinkedWorktree(checkout=directory.resolve(), main_checkout=main_checkout)
    except OSError:
        return None


def linked_worktree_of(path: Path) -> LinkedWorktree | None:
    """Return the linked worktree containing ``path``, else None.

    Walks up from ``path`` (or its parent when it is a file) to the first
    ancestor holding a ``.git`` entry of any kind and classifies that one.
    """
    try:
        resolved = path.resolve()
        start = resolved if resolved.is_dir() else resolved.parent
        for candidate in (start, *start.parents):
            if (candidate / ".git").exists():
                return linked_worktree_at(candidate)
    except OSError:
        return None
    return None


def meta_avocado_worktree(kas_yaml: Path) -> LinkedWorktree | None:
    """Return the linked worktree of a meta-avocado checkout holding ``kas_yaml``.

    None when the repository's ``origin`` names a repository other than
    meta-avocado, even if its main checkout directory is named ``meta-avocado``.
    """
    wt = linked_worktree_of(kas_yaml)
    if wt is not None and wt.main_checkout.name == _META_AVOCADO and not _origin_vetoes(kas_yaml):
        return wt
    return None


def meta_avocado_checkout(kas_yaml: Path) -> Path | None:
    """Return the meta-avocado checkout holding ``kas_yaml``, worktree or main, else None.

    A linked worktree is checked first: its container under
    ``.worktrees/meta-avocado`` is itself named ``meta-avocado`` and would
    otherwise win the ancestor-name walk. None when the enclosing repository's
    ``origin`` names a repository other than meta-avocado.
    """
    wt = meta_avocado_worktree(kas_yaml)
    if wt is not None:
        return wt.checkout
    try:
        resolved = kas_yaml.resolve()
    except OSError:
        return None
    for parent in resolved.parents:
        if parent.name == _META_AVOCADO:
            return None if _origin_vetoes(kas_yaml) else parent
    return None
