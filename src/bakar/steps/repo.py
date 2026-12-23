"""repo-tool init and sync."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from typing import TYPE_CHECKING

from defusedxml import DefusedXmlException
from defusedxml import ElementTree as ET  # noqa: N817 - ET for ElementTree is the established convention

from bakar.fmt import mask_url_userinfo, neutralize
from bakar.gitutil import git_stdout
from bakar.workspace import SYNC_INCOMPLETE_MARKER

if TYPE_CHECKING:
    from pathlib import Path

    from bakar.config import BuildConfig
    from bakar.observability import RunLogger

_FULL_SHA = re.compile(r"[0-9a-fA-F]{40}")
# Generous for a history walk on a slow disk, still bounded.
_GIT_TIMEOUT = 30


class RepoSyncError(RuntimeError):
    """A ``repo init`` or ``repo sync`` call exited non-zero."""

    def __init__(self, cmd: list[str], returncode: int) -> None:
        self.cmd = list(cmd)
        self.returncode = returncode
        super().__init__(f"{' '.join(self.cmd)} exited {returncode}")


def _run_repo(argv: list[str], log: RunLogger, *, cwd: Path, stdin: int | None = None) -> None:
    try:
        subprocess.run(argv, check=True, cwd=cwd, stdin=stdin)  # pragma: no cover
    except subprocess.CalledProcessError as exc:
        shown = [mask_url_userinfo(arg) for arg in argv]
        err = RepoSyncError(shown, exc.returncode)
        log.step_fail("repo_sync", reason=str(err), cmd=shown, returncode=exc.returncode)
        # ``from None``: the CalledProcessError text holds the unmasked argv.
        raise err from None


def _layer_names(root: Path) -> list[str]:
    """Checkout paths under ``root``: ``.repo/project.list``, else ``layers/*``."""
    try:
        text = (root / ".repo" / "project.list").read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    names = [line.strip() for line in text.splitlines() if line.strip()]
    if names:
        return names
    try:
        return sorted(f"layers/{p.name}" for p in (root / "layers").iterdir() if p.is_dir())
    except OSError:
        return []


def _manifest_shas(repo_dir: Path) -> list[str]:
    """Every full-SHA ``revision`` in the active manifest, its includes and local manifests.

    A SHA-pinned checkout can sit on a commit no remote ref or tag names.
    A file that cannot be read contributes nothing.
    """
    pending = [repo_dir / "manifest.xml", *sorted((repo_dir / "local_manifests").glob("*.xml"))]
    seen: set[Path] = set()
    shas: set[str] = set()
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        try:
            tree = ET.parse(str(path)).getroot()
        except OSError, ET.ParseError, DefusedXmlException:
            continue
        for element in tree.iter():
            revision = element.get("revision", "")
            if _FULL_SHA.fullmatch(revision):
                shas.add(revision)
            if element.tag == "include" and element.get("name"):
                pending.append(repo_dir / "manifests" / element.get("name", ""))
    return sorted(shas)


def _checkout_description(repo_dir: Path) -> tuple[bytes, bytes] | None:
    """The bytes ``repo init`` rewrites (origin and manifest), or None when unreadable."""
    try:
        return (repo_dir / "manifests.git" / "config").read_bytes(), (repo_dir / "manifest.xml").read_bytes()
    except OSError:
        return None


def _warn_local_commits(root: Path, log: RunLogger) -> None:
    """Name each layer whose ``HEAD`` or local branches hold unpublished commits.

    Only warns: the sync that follows runs whatever this finds.
    """
    shas = _manifest_shas(root / ".repo")
    for name in _layer_names(root):
        layer = root / name
        if not (layer / ".git").exists():
            continue
        found = git_stdout(
            layer,
            "rev-list",
            "--max-count=1",
            "--ignore-missing",
            "HEAD",
            "--branches",
            "--not",
            "--remotes",
            "--tags",
            *shas,
            "--",
            timeout=_GIT_TIMEOUT,
            new_session=True,
        )
        if found is None:
            log.warn(f"could not check {neutralize(name)} for local commits before repo sync")
        elif found.strip():
            log.warn(f"{neutralize(name)} holds commits that no remote, tag or manifest revision contains")


def init_and_sync(
    cfg: BuildConfig,
    log: RunLogger,
    *,
    force_init: bool = False,
) -> None:
    """Run ``repo init`` + ``repo sync`` from ``cfg.workspace``.

    Calls ``repo init`` when ``.repo/`` is missing OR ``force_init`` is
    set. Callers pass ``force_init=True`` when the requested manifest or
    branch has changed since the last sync - ``repo init`` then rewrites
    ``.repo/manifest.xml`` to point at the new manifest, and the
    subsequent ``repo sync`` reshapes ``sources/`` to match.

    Whenever this function runs (init or sync), ``build/conf/`` is
    wiped so ``setup_env`` regenerates ``bblayers.conf`` against the
    current layer set. Sync alone (without init) can still move layer
    SHAs across branches - the prior bblayers.conf is not guaranteed
    to parse against the new tree, so rebuild it.

    Raises ``RepoSyncError`` on ``repo`` failure (after recording ``step_fail``).
    """
    log.step_start(
        "repo_sync",
        manifest=cfg.manifest,
        branch=cfg.repo_branch,
        force_init=force_init,
    )
    root = cfg.workspace / cfg.workspace_subdir
    repo_dir = root / ".repo"
    # Before ``repo init``, which rewrites the manifest describing this checkout.
    if cfg.bsp_family == "qcom":
        _warn_local_commits(root, log)
    need_init = force_init or not repo_dir.is_dir()
    # ``repo init`` rewrites the origin and manifest that describe the checkout, so
    # a failed sync afterwards would read as synced without this marker.
    marker = root / SYNC_INCOMPLETE_MARKER
    if need_init:
        root.mkdir(parents=True, exist_ok=True)
        marked_before = marker.exists()
        described = _checkout_description(repo_dir)
        marker.touch()
        init_argv = [
            "repo",
            "init",
            "-u",
            cfg.repo_url,
            "-b",
            cfg.repo_branch,
            "-m",
            cfg.manifest,
        ]
        # --config-name is a Variscite/NXP-specific repo init flag; the
        # qcom (and any other) manifest layout does not use it.
        if cfg.bsp_family == "nxp":
            init_argv.append("--config-name")
        try:
            _run_repo(init_argv, log, cwd=root, stdin=subprocess.DEVNULL)
        except RepoSyncError:
            # An init that changed nothing leaves a synced checkout synced.
            if not marked_before and described is not None and _checkout_description(repo_dir) == described:
                marker.unlink(missing_ok=True)
            raise
    # Wipe build/conf/ on every sync (init or drift). bblayers.conf
    # rendered against the old tree may reference layer state that has
    # moved under the sync - setup_env regenerates it correctly.
    build_conf = root / "build" / "conf"
    if build_conf.is_dir():
        shutil.rmtree(build_conf)
    nproc = os.environ.get("NPROC", str(os.cpu_count() or 8))
    _run_repo(["repo", "sync", "-j", nproc, "--force-sync", "--no-clone-bundle"], log, cwd=root)
    marker.unlink(missing_ok=True)
    if cfg.bsp_family == "qcom":
        count = sum((root / name).is_dir() for name in _layer_names(root))
    else:
        count = len(list((root / "sources").iterdir())) if (root / "sources").is_dir() else 0
    log.step_ok("repo_sync", repo_count=count)
