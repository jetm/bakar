"""The doctor check that warns about a shallow meta-avocado clone, on real git repositories."""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING

import pytest

from bakar import diagnostics
from bakar.config import BuildConfig
from bakar.diagnostics import Severity, Status, check_layer_history

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

pytestmark = pytest.mark.unit


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "protocol.file.allow=always", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def clone(tmp_path: Path) -> Callable[..., Path]:
    """Clone a two-commit repository named meta-avocado (bakar reads the name from ``origin``)."""
    source = tmp_path / "origin" / "meta-avocado"
    (source / "kas").mkdir(parents=True)
    _git(source, "init", "-q")
    for text in ("one", "two"):
        (source / "kas" / "m.yml").write_text(f"header:\n  version: 14\n# {text}\n")
        _git(source, "add", "-A")
        _git(source, "commit", "-qm", text)

    def make(where: str, *options: str) -> Path:
        parent = tmp_path / where
        parent.mkdir()
        _git(parent, "clone", "-q", *options, source.as_uri(), "meta-avocado")
        return parent / "meta-avocado"

    return make


def _check(kas_yaml: Path) -> diagnostics.CheckResult:
    cfg = BuildConfig(
        workspace=kas_yaml.parent,
        bsp_family="generic",
        machine="qemux86-64",
        distro="generic",
        image="generic",
        manifest="",
        repo_url="https://example.invalid/repo.git",
        repo_branch="",
        kas_yaml_override=kas_yaml,
    )
    return check_layer_history(cfg)


def test_a_shallow_clone_warns_with_the_command_that_fixes_it(clone: Callable[..., Path]) -> None:
    checkout = clone("ws", "--depth", "1")
    result = _check(checkout / "kas" / "m.yml")
    assert (result.status, result.severity) == (Status.FAIL, Severity.WARN)
    assert str(checkout) in result.message
    assert result.fix_hint is not None
    assert f"git -C {checkout} fetch --unshallow" in result.fix_hint
    assert "while no build runs" in result.fix_hint


def test_a_worktree_of_a_shallow_clone_warns(clone: Callable[..., Path], tmp_path: Path) -> None:
    checkout = clone("ws", "--depth", "1")
    worktree = tmp_path / "wt" / "topic"
    _git(checkout, "worktree", "add", "-q", "--detach", str(worktree))
    result = _check(worktree / "kas" / "m.yml")
    assert (result.status, result.severity) == (Status.FAIL, Severity.WARN)
    assert str(worktree) in result.message


def test_a_full_clone_passes(clone: Callable[..., Path]) -> None:
    assert _check(clone("ws") / "kas" / "m.yml").status is Status.PASS


def test_a_kas_file_of_another_project_is_skipped(tmp_path: Path) -> None:
    (tmp_path / "my.yml").write_text("header:\n  version: 14\n")
    assert _check(tmp_path / "my.yml").status is Status.SKIP


def test_an_unreadable_clone_is_skipped_and_never_passes(
    clone: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = clone("ws")
    monkeypatch.setattr(diagnostics, "git_stdout", lambda *_a, **_k: None)
    result = _check(checkout / "kas" / "m.yml")
    assert result.status is Status.SKIP
    assert str(checkout) in result.message


def test_the_check_is_registered_with_its_group_and_severity() -> None:
    assert check_layer_history in diagnostics.SHARED_CHECKS
    assert "layer-history" in dict(diagnostics.CHECK_GROUPS)["Workspace & build config"]
    assert (check_layer_history, "layer-history", Severity.WARN) in diagnostics._CHECK_METADATA
