"""``--clean`` runs the pre-flight checks before it removes the build directory."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
import typer

import bakar.commands._app as _state
from bakar import diagnostics
from bakar.cli import app
from bakar.commands import _helpers
from bakar.commands import build as build_cmd
from bakar.config import BuildConfig
from bakar.diagnostics import CheckResult, Severity, Status
from bakar.steps import kas_lock
from bakar.user_config import UserConfig

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner

pytestmark = pytest.mark.unit

_NOTHING_REMOVED = "refusing --clean: a pre-flight check blocks; nothing was removed"
_AFTER_CLEAN = ["disk-free", "bitbake-locks", "override-syntax", "dl-mirror-links", "uninative-dldir-links"]


def _cfg(workspace: Path) -> BuildConfig:
    """A generic cfg building in ``<workspace>/build``: the kas file's own directory is the BSP root."""
    kas_yaml = workspace / "my.yml"
    kas_yaml.write_text("header:\n  version: 14\nmachine: qemux86-64\n")
    return BuildConfig(
        kas_yaml_override=kas_yaml,
        workspace=workspace,
        bsp_family="generic",
        machine="generic",
        distro="generic",
        image="generic",
        manifest="",
        repo_url="https://example.invalid/repo.git",
        repo_branch="",
    )


def _only_check(monkeypatch: pytest.MonkeyPatch, name: str, *, status: Status = Status.FAIL) -> None:
    """Make one check, registered as ``name``, the whole check list; ``run_all`` stays real."""

    def check(_cfg: BuildConfig) -> CheckResult:
        return CheckResult(name=name, severity=Severity.BLOCK, status=status, message="planted [row]")

    monkeypatch.setattr(diagnostics, "SHARED_CHECKS", (check,))
    monkeypatch.setitem(diagnostics._CHECK_NAME, check, name)


@pytest.fixture
def kas_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A generic kas file in a workspace whose build directory is ``<tmp_path>/build``."""
    (tmp_path / ".bakar.toml").write_text("")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(_state, "_load_user_config_safe", lambda: UserConfig(hashserv=False))
    path = tmp_path / "my.yml"
    path.write_text("header:\n  version: 14\nmachine: qemux86-64\n")
    return path


@pytest.fixture
def sentinel(kas_yaml: Path) -> Path:
    """A file below the directory that ``--clean`` removes."""
    path = kas_yaml.parent / "build" / "keep.txt"
    path.parent.mkdir()
    path.write_text("keep")
    return path


@pytest.fixture
def reached(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Every build step that is reached."""
    calls: list[Any] = []
    monkeypatch.setattr(build_cmd, "_run_byo_build", lambda _cfg, _log, ctx: calls.append(ctx))
    return calls


def test_blocking_check_refuses_the_clean(
    runner: CliRunner, kas_yaml: Path, sentinel: Path, reached: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _only_check(monkeypatch, "host-preflight")

    result = runner.invoke(app, ["build", str(kas_yaml), "--clean"])

    assert result.exit_code == 2, result.output
    assert "host-preflight" in result.output
    assert "planted [row]" in result.output
    assert _NOTHING_REMOVED in " ".join(result.output.split())
    assert sentinel.read_text() == "keep"
    assert reached == []


def test_passing_checks_let_the_clean_run_and_print_nothing(
    runner: CliRunner, kas_yaml: Path, sentinel: Path, reached: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a blocking row the sentinel goes, which also proves it sits where ``--clean`` removes."""
    _only_check(monkeypatch, "host-preflight", status=Status.PASS)

    result = runner.invoke(app, ["build", str(kas_yaml), "--clean"])

    assert result.exit_code == 0, result.output
    assert not sentinel.exists()
    assert len(reached) == 1
    assert "doctor" not in result.output
    assert "Pre-flight" not in result.output


@pytest.mark.parametrize("name", _AFTER_CLEAN)
def test_check_left_for_after_the_clean_does_not_refuse_it(
    runner: CliRunner, sentinel: Path, reached: list[Any], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    assert name in diagnostics._CHECK_NAME.values()
    _only_check(monkeypatch, name)

    result = runner.invoke(app, ["build", str(sentinel.parents[1] / "my.yml"), "--clean"])

    assert result.exit_code == 0, result.output
    assert not sentinel.exists()
    assert len(reached) == 1


def test_after_clean_checks_are_exactly_the_tested_ones() -> None:
    assert sorted(_AFTER_CLEAN) == sorted(_helpers._AFTER_CLEAN_CHECKS)


def test_running_build_wins_over_a_blocking_check(
    runner: CliRunner, kas_yaml: Path, sentinel: Path, reached: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _only_check(monkeypatch, "host-preflight")
    monkeypatch.setattr(kas_lock, "local_build_holder", lambda _cfg: 4242)

    result = runner.invoke(app, ["build", str(kas_yaml), "--clean"])

    assert result.exit_code == 1, result.output
    assert "pid 4242" in result.output
    assert "host-preflight" not in result.output
    assert sentinel.read_text() == "keep"
    assert reached == []


def test_build_that_starts_during_the_early_pass_keeps_its_directory(
    runner: CliRunner, kas_yaml: Path, sentinel: Path, reached: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    live: list[int] = []

    def slow_checks(*_a: object, **_kw: object) -> list[CheckResult]:
        live.append(4242)
        return []

    monkeypatch.setattr(_helpers, "run_all", slow_checks)
    monkeypatch.setattr(kas_lock, "local_build_holder", lambda _cfg: live[0] if live else None)

    result = runner.invoke(app, ["build", str(kas_yaml), "--clean"])

    assert live == [4242], "the early pass must have run"
    assert result.exit_code == 1, result.output
    assert sentinel.read_text() == "keep"
    assert reached == []


def test_early_pass_leaves_a_stale_lock_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _cfg(tmp_path)
    lock = tmp_path / "build" / "bitbake.lock"
    lock.parent.mkdir()
    lock.write_text("999999\n")  # below pid_max: a larger number reads as a server mid-startup
    monkeypatch.setattr(diagnostics, "SHARED_CHECKS", (diagnostics.check_bitbake_locks,))

    _helpers._refuse_clean_if_blocked(cfg, None)

    assert lock.exists()
    # The same list without the exclusion does delete it.
    diagnostics.run_all(cfg, None)
    assert not lock.exists()


def _synced_workspace(root: Path) -> BuildConfig:
    """A workspace with a BitBake 2.8 and one layer whose recipe ``override-syntax`` blocks on."""
    layer = root / "sources" / "meta-x" / "meta-one"
    (layer / "conf").mkdir(parents=True)
    (layer / "conf" / "layer.conf").write_text("")
    (layer / "bad.bb").write_text('SRC_URI_append = " file://x"\n')
    bitbake = root / "sources" / "bitbake" / "bin" / "bitbake"
    bitbake.parent.mkdir(parents=True)
    bitbake.write_text("#!/bin/sh\necho BitBake Build Tool Core version 2.8.0\n")
    bitbake.chmod(0o755)
    return _cfg(root)


def _write_bblayers(build_dir: Path, workspace: Path) -> None:
    conf = build_dir / "conf" / "bblayers.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text(f'BBLAYERS ?= " \\\n    {workspace}/sources/meta-x/meta-one \\\n"\n')


def _blocking_names(cfg: BuildConfig, exclude: frozenset[str]) -> set[str]:
    return {r.name for r in diagnostics.blocking_failures(diagnostics.run_all(cfg, None, exclude=exclude))}


def test_real_checks_block_alike_with_and_without_a_build_directory(tmp_path: Path) -> None:
    """No check of the early pass may judge what the clean is about to remove."""
    present = _synced_workspace(tmp_path / "present")
    _write_bblayers(present.workspace / "build", present.workspace)
    absent = _synced_workspace(tmp_path / "absent")
    linked = _synced_workspace(tmp_path / "linked")
    outside = tmp_path / "outside"
    _write_bblayers(outside, linked.workspace)
    (linked.workspace / "build").symlink_to(outside, target_is_directory=True)

    exclude = _helpers._AFTER_CLEAN_CHECKS
    expected = _blocking_names(absent, exclude)

    assert _blocking_names(present, exclude) == expected
    assert _blocking_names(linked, exclude) == expected
    # The workspaces do differ for a check that reads the build directory.
    assert "override-syntax" in _blocking_names(present, exclude - {"override-syntax"})
    assert "override-syntax" not in _blocking_names(absent, exclude - {"override-syntax"})


def test_tmpdir_only_keeps_the_layer_list_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _synced_workspace(tmp_path)
    _write_bblayers(tmp_path / "build", tmp_path)
    monkeypatch.setattr(diagnostics, "SHARED_CHECKS", (diagnostics.check_override_syntax,))

    _helpers._refuse_clean_if_blocked(cfg, None)
    with pytest.raises(typer.Exit) as exc:
        _helpers._refuse_clean_if_blocked(cfg, None, tmpdir_only=True)

    assert exc.value.exit_code == 2
