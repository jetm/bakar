"""The suite must not follow an inherited ``GIT_DIR`` into a real repository."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_inherited_git_location_does_not_reach_another_repository(tmp_path: Path) -> None:
    """git hooks and ``rebase -x`` export ``GIT_DIR``, which beats ``git -C <tmp>``."""
    decoy = tmp_path / "decoy"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", str(decoy)], check=True)
    work.mkdir()
    before = (decoy / ".git" / "config").read_text()
    probe = (
        "import subprocess, sys, conftest\n"
        "git = ['git', '-C', sys.argv[1]]\n"
        "subprocess.run([*git, 'init', '-q'], check=True)\n"
        "subprocess.run([*git, 'config', 'user.email', 'leak@example.invalid'], check=True)\n"
    )
    env = {
        **os.environ,
        "GIT_DIR": str(decoy / ".git"),
        "GIT_WORK_TREE": str(decoy),
        "PYTHONPATH": str(Path(__file__).parent),
    }

    subprocess.run([sys.executable, "-c", probe, str(work)], env=env, check=True)

    assert (decoy / ".git" / "config").read_text() == before
    assert (work / ".git").is_dir()
