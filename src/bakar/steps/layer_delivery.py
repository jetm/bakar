"""Deliver a local meta-avocado checkout to a remote workspace (local half).

A dirty checkout is captured as a snapshot commit whose parent is HEAD. The
snapshot is built through a temporary index file, so the user's real index,
branch and working tree are never touched and ``git stash`` is never used.
Author and committer dates are pinned to HEAD's committer date, which makes the
snapshot of an unchanged dirty tree the same commit on every dispatch.

The commit is then pushed, without any force, to
``refs/bakar/<name>/<commit12>`` of the remote clone; the remote half
(:mod:`bakar.steps.layer_delivery_remote`) turns that into a worktree.
"""

from __future__ import annotations

import fnmatch
import os
import posixpath
import re
import subprocess
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import yaml

from bakar.release_workspace import is_valid_delivered_name, sanitize_delivered_name

if TYPE_CHECKING:
    from collections.abc import Collection, Generator, Iterable

    from bakar.bsp_detect import LayerRepo
    from bakar.worktree import LinkedWorktree

_RECEIVE_PACK = "git -c receive.autogc=false receive-pack"
_COMMIT_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
# Basenames of key material a snapshot refuses to carry, compared lowercased so
# that a file named ID_RSA or SERVER.PEM is not let through by its case.
_KEY_PATTERNS = (
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.kdbx",
    "*.gpg",
    "*.jks",
    "*.keystore",
    "*.age",
    "*.ppk",
    "*.p8",
    "id_rsa*",
    "id_dsa*",
    "id_ed25519*",
    "id_ecdsa*",
    ".env",
    ".env.*",
    ".netrc",
    ".git-credentials",
    ".pgpass",
    "credentials",
)
# Basenames a key pattern above would catch that carry no secret: public halves
# of ssh keys and the example files a project commits to document its .env.
_KEY_EXEMPT_PATTERNS = (
    "id_*.pub",
    ".env.example",
    ".env.sample",
    ".env.template",
)
_KAS_CONFIG_MAX_BYTES = 1024 * 1024
_KAS_CONFIG_SUFFIXES = (".yml", ".yaml")
# Lists the changed paths, deleted ones and submodule pointers left out.
_NAME_OPTIONS = (
    "--name-only",
    "--no-renames",
    "--no-ext-diff",
    "--ignore-submodules=all",
    "--diff-filter=d",
    "-z",
)
_DIFF_NAMES = ("diff", *_NAME_OPTIONS)


class DeliveryError(Exception):
    """A checkout cannot be delivered to the remote workspace."""


def _git(
    checkout: Path, *args: str, env: dict[str, str] | None = None, text: bool = True
) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(checkout), *args],
        capture_output=True,
        text=text,
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        stderr = proc.stderr if text else proc.stderr.decode(errors="replace")
        raise DeliveryError(f"git {' '.join(args)} failed in {checkout}: {stderr.strip()}")
    return proc


def _ls_untracked(checkout: Path, env: dict[str, str] | None = None) -> list[str]:
    """Return the non-ignored paths of ``checkout`` that the index in ``env`` does not hold."""
    out = _git(checkout, "ls-files", "--others", "--exclude-standard", "-z", env=env, text=False).stdout
    return sorted(os.fsdecode(raw) for raw in out.split(b"\0") if raw)


def snapshot_untracked_paths(checkout: Path) -> list[str]:
    """Return the paths a snapshot of ``checkout`` would carry that git calls untracked.

    A path removed from the index and ignored is not listed, although the snapshot
    takes it; :func:`snapshot_plan_paths` adds it.
    """
    return _ls_untracked(checkout)


@contextmanager
def _head_index(checkout: Path) -> Generator[dict[str, str]]:
    """Yield an environment whose index is a temporary one holding HEAD.

    ``snapshot_commit`` starts from the same index, so what the user's own index
    holds (staged, intent-to-add, renamed, skip-worktree, assume-unchanged) has no say.
    """
    with tempfile.TemporaryDirectory(prefix="bakar-snapshot-") as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        _git(checkout, "read-tree", "HEAD", env=env)
        yield env


def _paths_absent_from_head(checkout: Path) -> list[str]:
    """Return the paths a snapshot of ``checkout`` would add to HEAD."""
    with _head_index(checkout) as env:
        return _ls_untracked(checkout, env)


def _paths_differing_from_head(checkout: Path) -> list[str]:
    """Return the paths HEAD holds whose file on disk differs from it, deleted ones left out.

    ``diff.autoRefreshIndex`` is forced on because without it git lists every file
    whose stat data the index lacks, which is all of them in a fresh index.
    Submodules are skipped: a snapshot carries their commit id, never their content.
    Paths are relative to ``checkout``, as ``ls-files`` prints them, also when
    ``checkout`` is a directory inside the repository rather than its top.
    """
    with _head_index(checkout) as env:
        out = _git(checkout, "-c", "diff.autoRefreshIndex=true", *_DIFF_NAMES, "--relative", env=env, text=False).stdout
    return [os.fsdecode(raw) for raw in out.split(b"\0") if raw]


def staged_paths(git_dir: Path) -> list[str]:
    """Return the paths the index of ``git_dir`` holds that HEAD does not hold with that content.

    ``git_dir`` is the git directory itself, also that of a submodule, of a linked
    worktree or of a repository without a commit. It doubles as the work tree, which
    this diff never reads: the ``core.worktree`` of a submodule whose directory was
    removed names a missing path, and git would fail to change into it.
    The index is named because an inherited ``GIT_INDEX_FILE`` would replace it.
    """
    env = {**os.environ, "GIT_INDEX_FILE": str(git_dir / "index")}
    where = (f"--git-dir={git_dir}", f"--work-tree={git_dir}")
    # For a directory it does not accept, `git diff` only prints its usage; this names the reason.
    _git(git_dir, *where, "rev-parse", "--git-dir", env=env)
    out = _git(git_dir, *where, *_DIFF_NAMES, "--cached", env=env, text=False).stdout
    return [os.fsdecode(raw) for raw in out.split(b"\0") if raw]


def _paths_with_other_bytes(checkout: Path, paths: list[str]) -> list[str]:
    """Return the ``paths`` whose bytes on disk are not the blob HEAD holds.

    ``git diff`` runs the clean filter first, so a file git-crypt decrypted reads as
    unchanged while a copy of the disk carries the plaintext. Only paths with a
    ``filter`` attribute are compared, LFS left out: line-ending conversion hides
    nothing, and an LFS file on disk is the content that was committed. A symlink is
    left to the diff: a copy carries the link, not what it points at.
    """
    # The same index the diff reads, so an uncommitted `git rm .gitattributes` cannot split them.
    with _head_index(checkout) as env:
        attrs = _git(checkout, "check-attr", "-z", "filter", "--", *paths, env=env, text=False).stdout.split(b"\0")
    plain = (b"unspecified", b"unset", b"lfs")
    paths = [os.fsdecode(path) for path, value in zip(attrs[::3], attrs[2::3], strict=False) if value not in plain]
    if not paths:
        return []
    tree = _git(checkout, "--literal-pathspecs", "ls-tree", "-r", "-z", "HEAD", "--", *paths, text=False).stdout
    blobs: dict[str, str] = {}
    for entry in tree.split(b"\0"):
        meta, _, name = entry.partition(b"\t")
        if name:
            blobs[os.fsdecode(name)] = meta.split()[2].decode()
    return [
        path
        for path, blob in blobs.items()
        if (checkout / path).is_file()
        and not (checkout / path).is_symlink()
        and _git(checkout, "hash-object", "--no-filters", "--", path).stdout.strip() != blob
    ]


def _paths_removed_from_index(checkout: Path) -> list[str]:
    """Return the paths HEAD holds, the user's index no longer does, and the disk still has.

    The snapshot reads HEAD, so ``add -A`` takes their current content, ignored or not.
    """
    args = ("diff", "--cached", "--name-only", "--no-renames", "--diff-filter=D", "-z", "HEAD")
    out = _git(checkout, *args, text=False).stdout
    return [path for raw in out.split(b"\0") if raw and (checkout / (path := os.fsdecode(raw))).is_file()]


def snapshot_plan_paths(checkout: Path, untracked: Iterable[str], held_back: Collection[str] = ()) -> list[str]:
    """Return what a dispatch plan lists as carried: ``untracked`` plus the paths removed from the index.

    The second kind is absent from the ``untracked`` listing when ignored, yet the snapshot takes it.
    """
    return sorted({*untracked, *_paths_removed_from_index(checkout)} - set(held_back))


def _has_files(directory: Path) -> bool:
    for _, dirs, files in os.walk(directory):
        if ".git" in dirs:
            dirs.remove(".git")
        if any(name != ".git" for name in files):
            return True
    return False


def undelivered_repos(checkout: Path) -> list[str]:
    """Return the submodules and nested repositories of ``checkout`` whose files a delivery leaves behind.

    A delivery carries only the commit id of each: those HEAD holds as gitlinks,
    and the untracked ones ``add -A`` turns into gitlinks. An empty or missing
    directory has no content to lose and is not named.
    """
    tree = _git(checkout, "ls-tree", "-r", "-z", "HEAD", text=False).stdout
    links = {os.fsdecode(entry.partition(b"\t")[2]) for entry in tree.split(b"\0") if entry.startswith(b"160000 ")}
    links.update(path.rstrip("/") for path in _paths_absent_from_head(checkout) if path.endswith("/"))
    return sorted(path for path in links if _has_files(checkout / path))


def _added_bytes(checkout: Path, paths: list[str]) -> int:
    total = 0
    for path in paths:
        try:
            total += (checkout / path).lstat().st_size
        except OSError:
            continue
    return total


def looks_like_key(path: str) -> bool:
    """Whether the basename of ``path`` is that of key material, the exempt names left out."""

    base = posixpath.basename(path).lower()
    if any(fnmatch.fnmatchcase(base, pat) for pat in _KEY_EXEMPT_PATTERNS):
        return False
    return any(fnmatch.fnmatchcase(base, pat) for pat in _KEY_PATTERNS)


def _key_material(paths: list[str]) -> list[str]:
    return [p for p in paths if looks_like_key(p)]


def _refuse_key_material(checkout: Path, paths: list[str]) -> None:
    """Refuse the snapshot of ``checkout`` when one of the ``paths`` it carries looks like a key.

    The snapshot lands in a permanent ref on a shared build host, so key material
    must never ride along just because nobody ignored it.
    """
    keys = _key_material(paths)
    if keys:
        raise DeliveryError(
            f"uncommitted files in {checkout} look like key material: {', '.join(keys)}; "
            "move them out of the checkout, ignore them, or, when they hold no secret, commit them after review; "
            "for a file HEAD holds, ignoring does not help: restore it, commit its removal or move it out; "
            "when only its .gitattributes filter rule changed, restore that rule; "
            "a key ever committed travels with the history and has to be rotated"
        )


def _enclosing_checkout(path: Path) -> Path | None:
    """Return the nearest directory above ``path`` that holds a ``.git`` entry."""
    return next((parent for parent in path.parents if (parent / ".git").exists()), None)


def files_not_as_committed(files: Iterable[Path]) -> tuple[list[Path], list[str]]:
    """Return the ``files`` that are not in HEAD of their repository with the content on disk.

    A file in no repository counts, and so does every file of a repository git
    cannot answer for; the second value holds git's message for each of those.
    """
    by_checkout: dict[Path | None, list[Path]] = {}
    for path in files:
        by_checkout.setdefault(_enclosing_checkout(path), []).append(path)
    found = by_checkout.pop(None, [])
    errors: list[str] = []
    for checkout, paths in by_checkout.items():
        if checkout is None:
            continue
        try:
            with _head_index(checkout) as env:
                listing = _git(checkout, "ls-files", "-z", env=env, text=False).stdout
            committed = {os.fsdecode(raw) for raw in listing.split(b"\0")}
            # The diff reads every file of the checkout, so it runs only when its answer matters.
            if tracked := [rel for p in paths if (rel := str(p.relative_to(checkout))) in committed]:
                committed.difference_update(_paths_differing_from_head(checkout))
                committed.difference_update(_paths_with_other_bytes(checkout, tracked))
        except DeliveryError as exc:
            errors.append(str(exc))
            committed = set()
        found.extend(p for p in paths if str(p.relative_to(checkout)) not in committed)
    return sorted(found), errors


def is_kas_config(path: Path) -> bool:
    """Whether ``path`` is a kas configuration: a YAML mapping whose ``header`` has a ``version``."""
    if path.suffix not in _KAS_CONFIG_SUFFIXES:
        return False
    try:
        # A FIFO or device node under a .yml name must not be opened: reading it can block forever.
        if not path.is_file() or path.stat().st_size > _KAS_CONFIG_MAX_BYTES:
            return False
        text = path.read_text(encoding="utf-8-sig")
        # devtool-debt: a column-zero `header:` line gates the YAML parse, so large non-kas files skip it.
        # Ceiling: a kas file in flow style or with a quoted `header` key is not recognized,
        # so it is delivered instead of held back.
        # Upgrade trigger: a kas file is delivered that should have been held back.
        if not re.search(r"^header\s*:", text, re.MULTILINE):
            return False
        data = yaml.safe_load(text)
    except OSError, UnicodeDecodeError, yaml.YAMLError, ValueError, RecursionError:
        return False
    header = data.get("header") if isinstance(data, dict) else None
    return isinstance(header, dict) and "version" in header


def held_back_kas_files(checkout: Path, untracked: Iterable[str], included: Collection[Path]) -> list[str]:
    """Return the untracked kas configurations of ``checkout`` that ``included`` does not name.

    Both sides are compared resolved, so a checkout reached through a symlink
    holds back only the files the stack really does not include.
    """
    included_resolved = {p.resolve() for p in included}
    return [
        path
        for path in untracked
        # The suffix test is is_kas_config's own; run first it spares a resolve() per untracked path.
        if Path(path).suffix in _KAS_CONFIG_SUFFIXES
        and (checkout / path).resolve() not in included_resolved
        and is_kas_config(checkout / path)
    ]


def _has_carried_changes(status_z: bytes, held_back: frozenset[str]) -> bool:
    """Whether a ``status --porcelain -z`` listing holds anything besides held-back untracked files.

    The listing is bytes: ``-z`` stops git quoting a path, so a name that is not
    valid UTF-8 reaches us raw and is compared in the same fsdecoded form as
    ``snapshot_untracked_paths``.
    """
    for raw in status_z.split(b"\0"):
        if not raw:
            continue
        entry = os.fsdecode(raw)
        if entry.startswith("?? ") and entry[3:] in held_back:
            continue
        return True
    return False


@dataclass(frozen=True)
class SnapshotPreview:
    """What a dispatch snapshot would capture, computed without writing into the repository."""

    head: str
    dirty: bool
    untracked: list[str]


def snapshot_preview(checkout: Path, *, cap_mb: int, held_back: Collection[str] = ()) -> SnapshotPreview:
    """Run ``snapshot_commit``'s refusal checks without writing any object into the repository.

    ``held_back`` paths are ignored by the dirty decision and every check.

    Raises the same ``DeliveryError`` for key material among the files whose
    content the snapshot changes and for the size cap on new content. Writes no
    git object into the repository: the index it reads HEAD into and the objects
    of the tree it judges live in temporary directories.
    """
    head = _git(checkout, "rev-parse", "HEAD").stdout.strip()
    held = frozenset(held_back)
    status = _git(checkout, "status", "--porcelain", "-z", "--untracked-files=all", text=False).stdout
    if not _has_carried_changes(status, held):
        return SnapshotPreview(head=head, dirty=False, untracked=[])

    untracked_paths = [p for p in snapshot_untracked_paths(checkout) if p not in held]
    absent = {*_paths_absent_from_head(checkout)} - held
    removed = {*_paths_removed_from_index(checkout)} - held
    changed = {*_paths_differing_from_head(checkout)} - held
    _refuse_key_material(checkout, sorted(absent | removed | changed))
    added = _added_bytes(checkout, sorted(absent | (removed & changed)))
    cap = cap_mb * 1024 * 1024
    if added > cap:
        raise DeliveryError(
            f"uncommitted new files in {checkout} total {added / (1024 * 1024):.1f} MiB, "
            f"above the {cap_mb} MiB snapshot cap; commit, ignore or remove them, or raise the cap"
        )
    # Last, because it stores the content of every changed file in the temporary directory.
    _refuse_key_material(checkout, _paths_a_snapshot_changes(checkout, head, held))
    return SnapshotPreview(head=head, dirty=True, untracked=sorted({*untracked_paths, *removed}))


def _drop_from_index(checkout: Path, paths: list[str], env: dict[str, str]) -> None:
    """Remove ``paths`` from the temporary index in ``env``; the worktree and real index stay untouched.

    ``-f`` because the index is private: git's lost-content check would only fail the delivery
    when a held-back file is rewritten between ``add -A`` and this call.
    """
    literal = {**env, "GIT_LITERAL_PATHSPECS": "1"}
    for start in range(0, len(paths), 200):
        _git(checkout, "rm", "--cached", "-f", "-q", "--ignore-unmatch", "--", *paths[start : start + 200], env=literal)


def _snapshot_tree(checkout: Path, env: dict[str, str], held_back: Collection[str]) -> str:
    """Write the tree a snapshot of ``checkout`` pushes, through the ``_head_index`` in ``env``."""
    _git(checkout, "add", "-A", env=env)
    _drop_from_index(checkout, sorted(held_back), env)
    return _git(checkout, "write-tree", env=env).stdout.strip()


def _paths_the_tree_changes(checkout: Path, head: str, tree: str, env: dict[str, str]) -> list[str]:
    """Return the paths ``tree`` holds that ``head`` does not hold with that content, submodules left out."""
    out = _git(checkout, "diff-tree", "-r", *_NAME_OPTIONS, head, tree, env=env, text=False).stdout
    return [os.fsdecode(raw) for raw in out.split(b"\0") if raw]


def _paths_a_snapshot_changes(checkout: Path, head: str, held_back: Collection[str]) -> list[str]:
    """Return the paths whose content a snapshot changes, without writing an object into ``checkout``.

    ``git diff`` reads a removed ``.gitattributes`` from the index and calls a file
    git-crypt decrypted unchanged, while ``add -A`` drops the rule and stores the plaintext.
    Only the tree itself shows that, so it is built in a temporary object directory. The
    alternates file names the real one: the environment variable splits a path at a colon.
    """
    where = _git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "objects", text=False).stdout
    with tempfile.TemporaryDirectory(prefix="bakar-objects-") as tmp, _head_index(checkout) as index_env:
        (Path(tmp) / "info").mkdir()
        (Path(tmp) / "info" / "alternates").write_bytes(where)
        env = {**index_env, "GIT_OBJECT_DIRECTORY": tmp}
        return _paths_the_tree_changes(checkout, head, _snapshot_tree(checkout, env, held_back), env)


def snapshot_commit(checkout: Path, *, cap_mb: int, held_back: Collection[str] = ()) -> tuple[str, bool]:
    """Return ``(commit, is_snapshot)`` for delivering ``checkout``.

    A clean checkout yields HEAD. A dirty one yields a snapshot commit holding
    every tracked change and every untracked non-ignored file. A file HEAD holds
    that was removed from the index and is still on disk goes in with its current
    content, ignored or not. Submodules and nested repositories go in as commit
    ids only. The snapshot is refused when a file whose content it changes
    against HEAD, staged or not, or a file removed from the index looks like key
    material, or when the files it adds together exceed ``cap_mb`` MiB. A file
    whose filter attribute changed counts as changed.
    ``held_back`` untracked paths are left out of the snapshot and out of those
    checks.
    """
    preview = snapshot_preview(checkout, cap_mb=cap_mb, held_back=held_back)
    head = preview.head
    if not preview.dirty:
        return head, False

    branch = _git(checkout, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    date = _git(checkout, "log", "-1", "--format=%ct %z", "HEAD").stdout.strip()
    with _head_index(checkout) as index_env:
        env = {**index_env, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
        tree = _snapshot_tree(checkout, env, held_back)
        # The checkout can change after the preview, so the tree that is pushed is judged itself.
        _refuse_key_material(checkout, _paths_the_tree_changes(checkout, head, tree, env))
        sha = _git(
            checkout,
            "commit-tree",
            "--no-gpg-sign",
            tree,
            "-p",
            head,
            "-m",
            f"bakar dispatch snapshot of {branch}@{head[:12]}",
            env=env,
        ).stdout.strip()
    return sha, True


def delivered_name(checkout: Path, worktree: LinkedWorktree | None) -> str:
    """Name a delivery after the worktree directory, else the current branch."""
    if worktree is not None:
        return sanitize_delivered_name(worktree.checkout.name)
    branch = _git(checkout, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if branch == "HEAD":
        # Every detached checkout would share one remote worktree named HEAD.
        raise DeliveryError(f"{checkout} has a detached HEAD; check out a branch or build from a linked worktree")
    return sanitize_delivered_name(branch)


def layer_delivery_name(layer: LayerRepo) -> str:
    """Name a layer repository's delivery from its recognised checkout.

    A linked worktree is named after its directory, a main checkout after its
    branch. A main checkout with no branch is detached and refused, because
    every detached checkout would otherwise share one remote worktree.
    """
    if layer.is_linked_worktree:
        return sanitize_delivered_name(layer.checkout_name)
    if layer.branch is None:
        raise DeliveryError(f"{layer.checkout} has a detached HEAD; check out a branch or build from a linked worktree")
    return sanitize_delivered_name(layer.branch)


def is_shallow(checkout: Path) -> bool:
    """Whether ``checkout`` is a shallow clone."""
    result = subprocess.run(
        ["git", "-C", str(checkout), "rev-parse", "--is-shallow-repository"],
        check=False,
        capture_output=True,
        text=True,
    )
    return (result.stdout or "").strip() == "true"


def push_argv(checkout: Path, host: str, remote_repo: str, commit: str, name: str) -> list[str]:
    """Build the non-forced push of ``commit`` to ``refs/bakar/<name>/<commit12>``."""
    if not is_valid_delivered_name(name):
        raise DeliveryError(f"refusing to push under the unsafe name {name!r}")
    if _COMMIT_RE.fullmatch(commit) is None:
        raise DeliveryError(f"refusing to push {commit!r}: not a full commit id")
    if not remote_repo.startswith("/"):
        raise DeliveryError(f"remote repository path must be absolute, got {remote_repo!r}")
    return [
        "git",
        "-C",
        str(checkout),
        "push",
        f"--receive-pack={_RECEIVE_PACK}",
        f"ssh://{host}{remote_repo}",
        f"{commit}:refs/bakar/{name}/{commit[:12]}",
    ]
