"""Tests for ``remote_dispatch.build_query_script``: the host script that runs one command in a delivered worktree.

The script text is run under bash against a temporary git repository standing in for the delivered
worktree, with a fake ``bakar`` first on PATH.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from typing import TYPE_CHECKING

import pytest

from bakar.steps.layer_delivery_remote import EXIT_MOVED, EXIT_NO_BUILD_LOCK, build_guard, build_lock_path
from bakar.steps.remote_dispatch import RemoteScriptSpec, build_query_script, build_remote_script

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

NAME = "feature-x"


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@e",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@e",
    }
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


@pytest.fixture
def delivered(tmp_path: Path) -> tuple[Path, Path, str]:
    root = tmp_path / "worktrees"
    wt = root / NAME / "meta-avocado"
    wt.mkdir(parents=True)
    _git(wt, "init", "-q")
    (wt / "file").write_text("x")
    _git(wt, "add", "file")
    _git(wt, "commit", "-q", "-m", "c")
    return root, wt, _git(wt, "rev-parse", "HEAD")


def _fake_bakar(tmp_path: Path, body: str) -> dict[str, str]:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / "bakar"
    exe.write_text("#!/bin/bash\n" + body)
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}


def _spec(
    root: Path, wt: Path, commit: str, argv: list[str], env_vars: dict[str, str] | None = None
) -> RemoteScriptSpec:
    return RemoteScriptSpec(
        remote_argv=argv,
        cwd=wt,
        env_vars=env_vars or {},
        sccache_off=False,
        guard=build_guard(worktree_root=str(root), name=NAME, commit=commit),
    )


def _run(script: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", "-c", script], check=False, capture_output=True, text=True, env=env, timeout=60)


def test_prints_command_output_unchanged_and_passes_exit_status(
    delivered: tuple[Path, Path, str], tmp_path: Path
) -> None:
    root, wt, commit = delivered
    env = _fake_bakar(tmp_path, 'echo "out:$*"; echo "err" >&2; pwd; echo "$FOO"; exit 7\n')
    proc = _run(build_query_script(_spec(root, wt, commit, ["status", "a b"], {"FOO": "bar baz"})), env)
    assert proc.returncode == 7
    assert proc.stdout == f"out:status a b\n{wt.resolve()}\nbar baz\n"
    assert proc.stderr == "err\n"
    assert "BAKAR_DISPATCH" not in proc.stdout + proc.stderr


def test_holds_the_shared_build_lock_while_the_command_runs(delivered: tuple[Path, Path, str], tmp_path: Path) -> None:
    root, wt, commit = delivered
    lock = build_lock_path(str(root), NAME)
    # A delivery takes the lock exclusively; the probe must be refused while the query runs.
    env = _fake_bakar(tmp_path, f'flock -n -x {lock} true; echo "excl=$?"\n')
    proc = _run(build_query_script(_spec(root, wt, commit, ["x"])), env)
    assert proc.stdout == "excl=1\n"
    # Once the script has exited the lock is free again.
    assert subprocess.run(["flock", "-n", "-x", lock, "true"], check=False).returncode == 0


def test_refuses_when_the_worktree_moved_and_never_runs_the_command(
    delivered: tuple[Path, Path, str], tmp_path: Path
) -> None:
    root, wt, commit = delivered
    env = _fake_bakar(tmp_path, "echo ran\n")
    (wt / "file").write_text("y")
    _git(wt, "commit", "-q", "-am", "moved")
    proc = _run(build_query_script(_spec(root, wt, commit, ["x"])), env)
    assert proc.returncode == EXIT_MOVED
    assert "ran" not in proc.stdout


def test_exits_9_when_the_lock_cannot_be_opened(delivered: tuple[Path, Path, str], tmp_path: Path) -> None:
    root, wt, commit = delivered
    env = _fake_bakar(tmp_path, "echo ran\n")
    shutil.rmtree(root / "nope", ignore_errors=True)
    bad = _spec(tmp_path / "missing-root", wt, commit, ["x"])
    proc = _run(build_query_script(bad), env)
    assert proc.returncode == EXIT_NO_BUILD_LOCK
    assert "ran" not in proc.stdout


def test_deletes_nothing(delivered: tuple[Path, Path, str], tmp_path: Path) -> None:
    root, wt, commit = delivered
    env = _fake_bakar(tmp_path, "true\n")
    before = {p.relative_to(root) for p in root.rglob("*")}
    script = build_query_script(_spec(root, wt, commit, ["x"]))
    _run(script, env)
    after = {p.relative_to(root) for p in root.rglob("*")}
    assert before <= after
    assert "rm " not in script


def test_uses_the_build_script_environment_and_no_unit(delivered: tuple[Path, Path, str]) -> None:
    root, wt, commit = delivered
    spec = _spec(root, wt, commit, ["x"], {"BAKAR_BUILD_DIR": "build-feature-x"})
    query = build_query_script(spec)
    build = build_remote_script(spec, unit="u")
    assert "BAKAR_BUILD_DIR=build-feature-x" in query
    assert query.splitlines()[-1].removeprefix("exec ") in build
    assert "systemd-run" not in query


def test_requires_a_guard(delivered: tuple[Path, Path, str]) -> None:
    _, wt, _ = delivered
    with pytest.raises(ValueError):
        build_query_script(RemoteScriptSpec(remote_argv=["x"], cwd=wt, env_vars={}, sccache_off=False))
