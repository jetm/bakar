"""Round trip against the real kas: ``kas lock`` output feeds ``drift`` and ``changelog``.

Every repository is a local ``file://`` git repo under ``tmp_path``, so kas
needs no network. kas locks only floating repositories (no ``commit:``), so
every fixture repository stays on a branch.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest

from bakar import pin_state
from bakar.cli import app

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner

pytestmark = pytest.mark.skipif(shutil.which("kas") is None, reason="kas is not on PATH")

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **_GIT_ENV},
    ).stdout.strip()


@dataclass(frozen=True)
class _Workspace:
    ws: Path
    c1: str
    c2: str


def _kas_lock(ws: Path, spec: str) -> None:
    subprocess.run(
        ["kas", "lock", spec],
        cwd=ws,
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **_GIT_ENV, "KAS_WORK_DIR": str(ws)},
        timeout=25,
    )


def _kas_yaml(url: str, branch: str, path: str) -> str:
    return (
        "header:\n  version: 14\nmachine: qemux86-64\ndistro: poky\n"
        f"repos:\n  probe-layer:\n    url: {url}\n    branch: {branch}\n    path: {path}\n"
    )


@pytest.fixture
def workspace(tmp_path: Path) -> _Workspace:
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q", "-b", "main")
    (upstream / "f").write_text("one\n")
    _git(upstream, "add", "f")
    _git(upstream, "commit", "-q", "-m", "one")
    c1 = _git(upstream, "rev-parse", "HEAD")
    _git(upstream, "branch", "old")
    (upstream / "f").write_text("two\n")
    _git(upstream, "commit", "-q", "-am", "two")
    c2 = _git(upstream, "rev-parse", "HEAD")

    ws = tmp_path / "ws"
    ws.mkdir()
    url = f"file://{upstream}"
    (ws / "my-project.yml").write_text(_kas_yaml(url, "main", "layers/probe-layer"))
    (ws / "overlay.yml").write_text("header:\n  version: 14\n")
    (ws / "old.yml").write_text(_kas_yaml(url, "old", "layers/probe-old"))
    return _Workspace(ws, c1, c2)


def test_kas_lock_names_the_lockfile_after_the_first_yaml(workspace: _Workspace) -> None:
    _kas_lock(workspace.ws, "my-project.yml:overlay.yml")

    lockfile = workspace.ws / "my-project.lock.yml"
    assert lockfile.is_file()
    assert not (workspace.ws / "kas.lock").exists()
    assert pin_state.parse_kas_lockfile(lockfile) == {"probe-layer": workspace.c2}


def test_drift_reads_what_kas_lock_wrote(runner: CliRunner, workspace: _Workspace) -> None:
    ws = workspace.ws
    _kas_lock(ws, "my-project.yml:overlay.yml")
    clone = ws / "layers" / "probe-layer"
    assert (clone / ".git").exists(), "kas lock is expected to clone the floating repository"

    _git(clone, "checkout", "-q", "--detach", workspace.c1)
    drifted = runner.invoke(app, ["drift", str(ws / "my-project.yml"), "-w", str(ws)])
    assert drifted.exit_code == 1, drifted.output
    assert workspace.c1[:7] in drifted.output
    assert workspace.c2[:7] in drifted.output

    _git(clone, "checkout", "-q", "--detach", workspace.c2)
    clean = runner.invoke(app, ["drift", str(ws / "my-project.yml"), "-w", str(ws)])
    assert clean.exit_code == 0, clean.output


def test_changelog_reads_two_lockfiles_kas_wrote(runner: CliRunner, workspace: _Workspace) -> None:
    ws = workspace.ws
    _kas_lock(ws, "old.yml")
    _kas_lock(ws, "my-project.yml:overlay.yml")
    assert pin_state.parse_kas_lockfile(ws / "old.lock.yml") == {"probe-layer": workspace.c1}

    result = runner.invoke(app, ["changelog", str(ws / "old.lock.yml"), str(ws / "my-project.lock.yml"), "-w", str(ws)])

    assert result.exit_code == 0, result.output
    assert "Modified" in result.output
    assert "probe-layer" in result.output
