"""``--clean`` runs the pre-flight checks before it removes the build directory."""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import typer

import bakar.commands._app as _state
from bakar import diagnostics, mounts
from bakar.cli import app
from bakar.commands import _build_flavors as _flavors
from bakar.commands import _doctor_gate, _tree_removal
from bakar.commands import build as build_cmd
from bakar.commands import sync as sync_cmd
from bakar.config import BuildConfig
from bakar.diagnostics import CheckResult, Severity, Status
from bakar.preset_config import PresetEntry
from bakar.steps import kas_lock
from bakar.user_config import UserConfig

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from typer.testing import CliRunner

pytestmark = pytest.mark.unit

_NOTHING_REMOVED = "refusing --clean: a pre-flight check blocks; nothing was removed"
_WARNED_REMOVAL = "removing the build directory anyway"
_AFTER_CLEAN = ["bitbake-locks", "override-syntax", "dl-mirror-links"]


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
    assert sorted(_AFTER_CLEAN) == sorted(_doctor_gate._AFTER_CLEAN_CHECKS)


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

    monkeypatch.setattr(_doctor_gate, "run_all", slow_checks)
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

    _doctor_gate._refuse_clean_if_blocked(cfg, None)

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

    exclude = _doctor_gate._AFTER_CLEAN_CHECKS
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

    _doctor_gate._refuse_clean_if_blocked(cfg, None)
    with pytest.raises(typer.Exit) as exc:
        _doctor_gate._refuse_clean_if_blocked(cfg, None, tmpdir_only=True)

    assert exc.value.exit_code == 2


@pytest.fixture
def bbsetup_ws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A bitbake-setup workspace with a file in its TMPDIR and every build step stubbed."""
    setup_dir = tmp_path / "bbsetup"
    (setup_dir / "build" / "tmp").mkdir(parents=True)
    (setup_dir / "build" / "tmp" / "keep.txt").write_text("keep")
    monkeypatch.chdir(setup_dir)
    monkeypatch.setattr(_state, "_load_user_config_safe", lambda: UserConfig(hashserv=False))
    monkeypatch.setattr(build_cmd, "_bbsetup_workspace", lambda _ws: setup_dir)
    monkeypatch.setattr(_flavors, "translate_bbsetup_config", lambda *_a, **_kw: {"machine": "qemux86-64"})
    monkeypatch.setattr(_flavors, "write_bbsetup_yaml", lambda *_a, **_kw: None)
    monkeypatch.setattr(_doctor_gate, "_run_doctor_gate", lambda *_a, **_kw: None)
    monkeypatch.setattr(_flavors.step_kas, "run_build", lambda *_a, **_kw: 0)
    monkeypatch.setattr(_flavors, "_finish_build", lambda *_a, **_kw: None)

    # ``run_all`` appends these to a bbsetup list; this workspace holds no bitbake-setup config.
    def passing(_cfg: BuildConfig) -> CheckResult:
        return CheckResult(name="bbsetup", severity=Severity.BLOCK, status=Status.PASS, message="ok")

    monkeypatch.setattr(diagnostics, "check_bbsetup_initialized", passing)
    monkeypatch.setattr(diagnostics, "check_bbsetup_config_sources", passing)
    return setup_dir


def test_bbsetup_clean_removes_the_tmpdir_when_nothing_blocks(
    runner: CliRunner, bbsetup_ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also proves the sentinel sits where the clean removes."""
    monkeypatch.setattr(diagnostics, "SHARED_CHECKS", ())

    result = runner.invoke(app, ["build", "--clean"])

    assert result.exit_code == 0, result.output
    assert not (bbsetup_ws / "build" / "tmp").exists()


def test_bbsetup_blocking_layer_list_keeps_the_tmpdir(
    runner: CliRunner, bbsetup_ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The TMPDIR removal keeps ``bblayers.conf``, so the layer-list check judges it up front."""
    _synced_workspace(bbsetup_ws)
    _write_bblayers(bbsetup_ws / "build", bbsetup_ws)
    monkeypatch.setattr(diagnostics, "SHARED_CHECKS", (diagnostics.check_override_syntax,))

    result = runner.invoke(app, ["build", "--clean"])

    assert result.exit_code == 2, result.output
    assert _NOTHING_REMOVED in " ".join(result.output.split())
    assert (bbsetup_ws / "build" / "tmp" / "keep.txt").read_text() == "keep"


def test_bbsetup_unattributable_lock_keeps_the_tmpdir(
    runner: CliRunner, bbsetup_ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = bbsetup_ws / "build" / "bitbake.lock"
    lock.write_text("999999\n")
    monkeypatch.setattr(diagnostics, "SHARED_CHECKS", ())
    monkeypatch.setattr(mounts, "is_path_on_nfs", lambda _path: True)

    result = runner.invoke(app, ["build", "--clean"])

    assert result.exit_code == 2, result.output
    assert "no reliable owner" in result.output
    assert "nothing was removed" in result.output
    assert _WARNED_REMOVAL not in " ".join(result.output.split())
    assert (bbsetup_ws / "build" / "tmp" / "keep.txt").read_text() == "keep"
    assert lock.exists()


def test_bbsetup_build_that_starts_during_the_early_pass_keeps_its_tmpdir(
    runner: CliRunner, bbsetup_ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live: list[int] = []

    def slow_checks(*_a: object, **_kw: object) -> list[CheckResult]:
        live.append(4242)
        return []

    monkeypatch.setattr(_doctor_gate, "run_all", slow_checks)
    monkeypatch.setattr(kas_lock, "local_build_holder", lambda _cfg: live[0] if live else None)

    result = runner.invoke(app, ["build", "--clean"])

    assert live == [4242], "the early pass must have run"
    assert result.exit_code == 1, result.output
    assert (bbsetup_ws / "build" / "tmp" / "keep.txt").read_text() == "keep"


@pytest.mark.parametrize("fault", ["blocked", "residue"])
def test_failed_clean_of_one_release_still_builds_the_next(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """A refused or incomplete clean is that release's exit status, not the end of the command."""
    (tmp_path / ".bakar.toml").write_text("")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(_state, "_load_user_config_safe", lambda: UserConfig(hashserv=False))
    yamls: list[str] = []
    sentinels: list[Path] = []
    for name, machine in (("first", "qemux86-64"), ("second", "qemuarm64")):
        path = tmp_path / name / f"{name}.yml"
        path.parent.mkdir()
        path.write_text(f"header:\n  version: 14\nmachine: {machine}\n")
        yamls.append(str(path))
        sentinel = path.parent / "build" / "keep.txt"
        sentinel.parent.mkdir()
        sentinel.write_text("keep")
        sentinels.append(sentinel)
    preset = PresetEntry(name="two", family="generic", kas_yamls=yamls)
    # The app callback reloads the presets on every invocation.
    monkeypatch.setattr(_state, "_load_presets_safe", lambda: None)
    monkeypatch.setattr(_state, "_PRESETS", [preset])
    built: list[str] = []
    monkeypatch.setattr(_flavors, "_run_byo_build", lambda cfg, _log, _ctx: built.append(cfg.kas_yaml.name))

    def check(cfg: BuildConfig) -> CheckResult:
        status = Status.FAIL if fault == "blocked" and cfg.kas_yaml.name == "first.yml" else Status.PASS
        return CheckResult(name="host-preflight", severity=Severity.BLOCK, status=status, message="planted")

    monkeypatch.setattr(diagnostics, "SHARED_CHECKS", (check,))
    monkeypatch.setitem(diagnostics._CHECK_NAME, check, "host-preflight")
    if fault == "residue":
        real_clean = _flavors._clean_build_dir

        def clean(cfg: BuildConfig) -> None:
            if cfg.kas_yaml.name == "first.yml":
                raise typer.Exit(1)
            real_clean(cfg)

        monkeypatch.setattr(_flavors, "_clean_build_dir", clean)

    result = runner.invoke(app, ["build", "--preset", "two", "--clean"])

    assert result.exit_code == 1, result.output
    assert "1 of 2 release(s) failed." in result.output
    assert sentinels[0].read_text() == "keep"
    assert not sentinels[1].exists()
    assert built == ["second.yml"]


@dataclass
class _SharedPreset:
    """A two-release preset whose kas files sit in one directory, so both build in ``<shared>/build``."""

    build_dir: Path
    built: list[str]
    refused: set[str]


@pytest.fixture
def shared_preset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _SharedPreset:
    (tmp_path / ".bakar.toml").write_text("")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(_state, "_load_user_config_safe", lambda: UserConfig(hashserv=False))
    shared = tmp_path / "shared"
    shared.mkdir()
    yamls: list[str] = []
    for name, machine in (("first", "qemux86-64"), ("second", "qemuarm64")):
        path = shared / f"{name}.yml"
        path.write_text(f"header:\n  version: 14\nmachine: {machine}\n")
        yamls.append(str(path))
    preset = PresetEntry(name="two", family="generic", kas_yamls=yamls)
    monkeypatch.setattr(_state, "_load_presets_safe", lambda: None)
    monkeypatch.setattr(_state, "_PRESETS", [preset])
    state = _SharedPreset(build_dir=shared / "build", built=[], refused=set())

    def build(cfg: BuildConfig, _log: object, _ctx: object) -> None:
        state.built.append(cfg.kas_yaml.stem)
        out = cfg.bsp_root / "build"
        out.mkdir(exist_ok=True)
        (out / f"{cfg.kas_yaml.stem}.out").write_text("output")

    monkeypatch.setattr(_flavors, "_run_byo_build", build)

    def check(cfg: BuildConfig) -> CheckResult:
        status = Status.FAIL if cfg.kas_yaml.stem in state.refused else Status.PASS
        return CheckResult(name="host-preflight", severity=Severity.BLOCK, status=status, message="planted")

    monkeypatch.setattr(diagnostics, "SHARED_CHECKS", (check,))
    monkeypatch.setitem(diagnostics._CHECK_NAME, check, "host-preflight")
    return state


def _outputs(directory: Path) -> list[str]:
    """The files of ``directory``; the run logs the build keeps there are not output."""
    return sorted(p.name for p in directory.iterdir() if p.is_file())


def test_releases_sharing_a_build_directory_keep_each_others_output(
    runner: CliRunner, shared_preset: _SharedPreset
) -> None:
    shared_preset.build_dir.mkdir()
    (shared_preset.build_dir / "stale.txt").write_text("stale")

    result = runner.invoke(app, ["build", "--preset", "two", "--clean"])

    assert result.exit_code == 0, result.output
    assert _outputs(shared_preset.build_dir) == ["first.out", "second.out"]
    assert "does not build from scratch" in " ".join(result.output.split())


def test_shared_linked_build_directory_keeps_the_first_output(
    runner: CliRunner, shared_preset: _SharedPreset, tmp_path: Path
) -> None:
    """The first clean removes the link, so the directory the releases share is the one it leaves."""
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "kept.txt").write_text("kept")
    shared_preset.build_dir.symlink_to(target)

    result = runner.invoke(app, ["build", "--preset", "two", "--clean"])

    assert result.exit_code == 0, result.output
    assert not shared_preset.build_dir.is_symlink()
    assert _outputs(shared_preset.build_dir) == ["first.out", "second.out"]
    assert _outputs(target) == ["kept.txt"]


@pytest.mark.parametrize("fault", ["blocked", "residue"])
def test_failed_clean_of_a_shared_directory_is_attempted_again(
    runner: CliRunner, shared_preset: _SharedPreset, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    shared_preset.build_dir.mkdir()
    (shared_preset.build_dir / "stale.txt").write_text("stale")
    if fault == "blocked":
        shared_preset.refused.add("first")
    else:
        real_clean = _flavors._clean_build_dir

        def clean(cfg: BuildConfig) -> None:
            if cfg.kas_yaml.stem == "first":
                raise typer.Exit(1)
            real_clean(cfg)

        monkeypatch.setattr(_flavors, "_clean_build_dir", clean)

    result = runner.invoke(app, ["build", "--preset", "two", "--clean"])

    assert result.exit_code == 1, result.output
    assert shared_preset.built == ["second"]
    assert _outputs(shared_preset.build_dir) == ["second.out"]


@pytest.fixture
def sync_ws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An NXP workspace with a file below the build directory that ``sync --clean`` removes."""
    (tmp_path / ".bakar.toml").write_text("")
    sentinel = tmp_path / "nxp" / "build" / "keep.txt"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_text("keep")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(_state, "_load_user_config_safe", lambda: UserConfig(hashserv=False))
    return sentinel


@pytest.fixture
def synced(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Every sync that is started."""
    calls: list[Any] = []
    monkeypatch.setattr(sync_cmd, "_run_sync_body", lambda cfg, _log, **_kw: calls.append(cfg))
    return calls


_SYNC_CLEAN = ["sync", "--manifest", "imx-6.6.52-2.2.2.xml", "--clean"]


def test_sync_blocking_check_refuses_the_clean(
    runner: CliRunner, sync_ws: Path, synced: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _only_check(monkeypatch, "host-preflight")

    result = runner.invoke(app, _SYNC_CLEAN)

    assert result.exit_code == 2, result.output
    assert "host-preflight" in result.output
    assert _NOTHING_REMOVED in " ".join(result.output.split())
    assert sync_ws.read_text() == "keep"
    assert synced == []


def test_sync_clean_removes_the_build_directory_when_nothing_blocks(
    runner: CliRunner, sync_ws: Path, synced: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also proves the sentinel sits where the clean removes."""
    _only_check(monkeypatch, "host-preflight", status=Status.PASS)

    result = runner.invoke(app, _SYNC_CLEAN)

    assert result.exit_code == 0, result.output
    assert not sync_ws.exists()
    assert len(synced) == 1


def test_sync_running_build_wins_over_a_blocking_check(
    runner: CliRunner, sync_ws: Path, synced: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _only_check(monkeypatch, "host-preflight")
    monkeypatch.setattr(kas_lock, "local_build_holder", lambda _cfg: 4242)

    result = runner.invoke(app, _SYNC_CLEAN)

    assert result.exit_code == 1, result.output
    assert "pid 4242" in result.output
    assert "host-preflight" not in result.output
    assert sync_ws.read_text() == "keep"
    assert synced == []


def test_sync_build_that_starts_during_the_early_pass_keeps_its_directory(
    runner: CliRunner, sync_ws: Path, synced: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    live: list[int] = []

    def slow_checks(*_a: object, **_kw: object) -> list[CheckResult]:
        live.append(4242)
        return []

    monkeypatch.setattr(_doctor_gate, "run_all", slow_checks)
    monkeypatch.setattr(kas_lock, "local_build_holder", lambda _cfg: live[0] if live else None)

    result = runner.invoke(app, _SYNC_CLEAN)

    assert live == [4242], "the early pass must have run"
    assert result.exit_code == 1, result.output
    assert sync_ws.read_text() == "keep"
    assert synced == []


def _plant_warn_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    """The removal gate finds a lock it cannot attribute and no local build."""
    verdict = kas_lock.GateVerdict(kind="warn", warning="planted")
    monkeypatch.setattr(kas_lock, "removal_gate_verdict", lambda _cfg: verdict)


def _assert_warned_once_before_removal(output: str, *, releases: int) -> None:
    flat = " ".join(output.split())
    assert flat.count(_WARNED_REMOVAL) == releases, output
    assert flat.index(_WARNED_REMOVAL) < flat.index("removed "), output


def _two_release_preset(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    yamls: list[str] = []
    for name in ("one", "two"):
        yaml = workspace / name / f"{name}.yml"
        yaml.parent.mkdir()
        yaml.write_text("header:\n  version: 14\nmachine: qemux86-64\n")
        (yaml.parent / "build").mkdir()
        yamls.append(str(yaml))
    preset = PresetEntry(name="two", family="generic", kas_yamls=yamls)
    monkeypatch.setattr(_state, "_load_presets_safe", lambda: None)
    monkeypatch.setattr(_state, "_PRESETS", [preset])
    monkeypatch.setattr(_flavors, "_run_byo_build", lambda *_a: None)


@pytest.mark.parametrize("path", ["build", "preset", "sync", "bbsetup"])
def test_unattributable_lock_warns_once_before_the_removal(
    runner: CliRunner, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    args = ["build", "--clean"]
    if path == "sync":
        request.getfixturevalue("sync_ws")
        request.getfixturevalue("synced")
        args = _SYNC_CLEAN
    elif path == "bbsetup":
        request.getfixturevalue("bbsetup_ws")
    else:
        request.getfixturevalue("sentinel")
        workspace = request.getfixturevalue("tmp_path")
        if path == "preset":
            _two_release_preset(workspace, monkeypatch)
            args = ["build", "--preset", "two", "--clean"]
        else:
            args = ["build", "my.yml", "--clean"]
            monkeypatch.setattr(build_cmd, "_run_byo_build", lambda *_a: None)
    monkeypatch.setattr(diagnostics, "SHARED_CHECKS", ())
    _plant_warn_verdict(monkeypatch)

    result = runner.invoke(app, args)

    assert result.exit_code == 0, result.output
    _assert_warned_once_before_removal(result.output, releases=2 if path == "preset" else 1)


def test_refused_clean_prints_no_removal_warning(
    runner: CliRunner, sync_ws: Path, synced: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _only_check(monkeypatch, "host-preflight")
    _plant_warn_verdict(monkeypatch)

    result = runner.invoke(app, _SYNC_CLEAN)

    assert result.exit_code == 2, result.output
    assert _WARNED_REMOVAL not in " ".join(result.output.split())
    assert sync_ws.read_text() == "keep"


@pytest.fixture
def mount_table(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Run only the file-system check, over an ext4 table with the given directories on NFS."""
    monkeypatch.setattr(diagnostics, "SHARED_CHECKS", (diagnostics.check_workspace_filesystem,))
    real_read_text = Path.read_text

    def plant(*nfs: Path) -> None:
        table = "none / ext4 rw 0 0\n" + "".join(f"server:/x {path.resolve()} nfs4 rw 0 0\n" for path in nfs)

        def read_text(self: Path, *args: Any, **kwargs: Any) -> str:
            return table if str(self) == "/proc/mounts" else real_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read_text)

    return plant


def _nfs_dir(tmp_path: Path) -> Path:
    path = tmp_path / "nfs"
    (path / "tmp").mkdir(parents=True)
    (path / "tmp" / "kept.txt").write_text("kept")
    return path


@pytest.mark.parametrize("dangling", [False, True], ids=["target", "dangling"])
def test_build_linked_onto_nfs_does_not_refuse_its_own_removal(
    runner: CliRunner,
    kas_yaml: Path,
    reached: list[Any],
    mount_table: Callable[..., None],
    dangling: bool,
) -> None:
    nfs = _nfs_dir(kas_yaml.parent)
    build = kas_yaml.parent / "build"
    build.symlink_to(nfs / "gone" if dangling else nfs)
    mount_table(nfs)

    result = runner.invoke(app, ["build", str(kas_yaml), "--clean"])

    assert result.exit_code == 0, result.output
    assert not build.is_symlink()
    assert (nfs / "tmp" / "kept.txt").read_text() == "kept"
    assert len(reached) == 1


def test_tmp_linked_onto_nfs_does_not_refuse_the_removal_of_a_local_build(
    runner: CliRunner, kas_yaml: Path, sentinel: Path, reached: list[Any], mount_table: Callable[..., None]
) -> None:
    nfs = _nfs_dir(kas_yaml.parent)
    (sentinel.parent / "tmp").symlink_to(nfs / "tmp")
    mount_table(nfs)

    result = runner.invoke(app, ["build", str(kas_yaml), "--clean"])

    assert result.exit_code == 0, result.output
    assert not sentinel.exists()
    assert (nfs / "tmp" / "kept.txt").read_text() == "kept"
    assert len(reached) == 1


@pytest.mark.parametrize("linked", ["build", "build/tmp"])
def test_nfs_workspace_with_a_link_to_local_storage_still_refuses(
    runner: CliRunner, kas_yaml: Path, reached: list[Any], mount_table: Callable[..., None], linked: str
) -> None:
    """The next build writes where the link was, which is on NFS."""
    workspace = kas_yaml.parent
    local = workspace.parent / f"{workspace.name}-local"
    local.mkdir()
    (local / "keep.txt").write_text("keep")
    link = workspace / linked
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(local)
    mount_table(workspace)

    result = runner.invoke(app, ["build", str(kas_yaml), "--clean"])

    assert result.exit_code == 2, result.output
    assert _NOTHING_REMOVED in " ".join(result.output.split())
    assert (link / "keep.txt").read_text() == "keep"
    assert reached == []


def test_link_above_the_removed_tree_is_followed(tmp_path: Path, mount_table: Callable[..., None]) -> None:
    """The kas file's directory is reached through a link onto NFS; ``build`` in it is a link to local storage."""
    nfs = _nfs_dir(tmp_path)
    local = tmp_path / "local"
    local.mkdir()
    (nfs / "build").symlink_to(local)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "bsp").symlink_to(nfs)
    cfg = replace(_cfg(workspace), kas_yaml_override=workspace / "bsp" / "my.yml")
    assert cfg.bsp_root == workspace / "bsp"
    mount_table(nfs)

    with pytest.raises(typer.Exit) as exc:
        _doctor_gate._refuse_clean_if_blocked(cfg, None)

    assert exc.value.exit_code == 2


def test_bbsetup_tmp_linked_onto_nfs_does_not_refuse_its_own_removal(
    runner: CliRunner, bbsetup_ws: Path, tmp_path: Path, mount_table: Callable[..., None]
) -> None:
    nfs = _nfs_dir(tmp_path)
    tmp = bbsetup_ws / "build" / "tmp"
    tmp.rename(bbsetup_ws / "old-tmp")
    tmp.symlink_to(nfs / "tmp")
    mount_table(nfs)

    result = runner.invoke(app, ["build", "--clean"])

    assert result.exit_code == 0, result.output
    assert not tmp.is_symlink()
    assert (nfs / "tmp" / "kept.txt").read_text() == "kept"


def test_bbsetup_build_linked_onto_nfs_refuses_the_tmpdir_removal(
    runner: CliRunner, bbsetup_ws: Path, tmp_path: Path, mount_table: Callable[..., None]
) -> None:
    """The TMPDIR-only removal keeps ``build``, so its link still decides where the next build writes."""
    nfs = _nfs_dir(tmp_path)
    (bbsetup_ws / "build").rename(bbsetup_ws / "old-build")
    (bbsetup_ws / "build").symlink_to(nfs)
    mount_table(nfs)

    result = runner.invoke(app, ["build", "--clean"])

    assert result.exit_code == 2, result.output
    assert _NOTHING_REMOVED in " ".join(result.output.split())
    assert (nfs / "tmp" / "kept.txt").read_text() == "kept"


def test_filesystem_check_keeps_its_deadline_in_the_early_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mount_table: Callable[..., None]
) -> None:
    mount_table()
    release = threading.Event()

    def wedged(paths: Sequence[Path], **_kw: object) -> dict[Path, Path | None]:
        release.wait(30)
        return dict.fromkeys(paths)

    monkeypatch.setattr(diagnostics, "_resolve_bounded", wedged)
    try:
        (result,) = diagnostics.run_all(_cfg(tmp_path), None, deadline=0.1, removed_tree=tmp_path / "build")
    finally:
        release.set()

    assert result.status is Status.FAIL
    assert "did not finish within" in result.message


def test_full_gate_still_follows_a_build_link_onto_nfs(tmp_path: Path, mount_table: Callable[..., None]) -> None:
    nfs = _nfs_dir(tmp_path)
    cfg = _cfg(tmp_path)
    (tmp_path / "build").symlink_to(nfs)
    mount_table(nfs)

    assert _blocking_names(cfg, frozenset()) == {"workspace-filesystem"}


_GIB = 1024**3


@pytest.fixture
def full_mounts(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Run only the disk check, with no free space on the mounts of the given paths."""
    monkeypatch.setattr(diagnostics, "SHARED_CHECKS", (diagnostics.check_disk_free,))
    monkeypatch.delenv("SSTATE_DIR", raising=False)
    monkeypatch.delenv("DL_DIR", raising=False)

    def plant(*full: Path) -> None:
        def usage(path: Path) -> SimpleNamespace:
            return SimpleNamespace(free=0 if path in full else 1000 * _GIB)

        monkeypatch.setattr(diagnostics.shutil, "disk_usage", usage)

    return plant


def _sstate_on_its_own_device(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    sstate = workspace / "sstate"
    sstate.mkdir()
    monkeypatch.setenv("SSTATE_DIR", str(sstate))
    real_stat = os.stat

    def stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        st = real_stat(path, *args, **kwargs)
        if path != sstate:
            return st
        return os.stat_result((*tuple(st)[:2], st.st_dev + 1, *tuple(st)[3:]))

    monkeypatch.setattr(os, "stat", stat)
    return sstate


def test_full_sstate_mount_refuses_the_clean(
    runner: CliRunner,
    sentinel: Path,
    reached: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    full_mounts: Callable[..., None],
) -> None:
    """Removing the build directory frees nothing on another mount."""
    workspace = sentinel.parents[1]
    sstate = _sstate_on_its_own_device(workspace, monkeypatch)
    full_mounts(sstate)

    result = runner.invoke(app, ["build", str(workspace / "my.yml"), "--clean"])

    assert result.exit_code == 2, result.output
    assert "disk-free" in result.output
    assert _NOTHING_REMOVED in " ".join(result.output.split())
    assert sentinel.read_text() == "keep"
    assert reached == []


def test_full_device_of_the_removed_tree_does_not_refuse_the_clean(
    runner: CliRunner, kas_yaml: Path, sentinel: Path, reached: list[Any], full_mounts: Callable[..., None]
) -> None:
    full_mounts(kas_yaml.parent)

    result = runner.invoke(app, ["build", str(kas_yaml), "--clean"])

    assert result.exit_code == 0, result.output
    assert not sentinel.exists()
    assert len(reached) == 1


@pytest.mark.parametrize("build", ["link", "dangling", "absent"])
def test_full_device_refuses_when_the_removal_frees_nothing(
    tmp_path: Path, full_mounts: Callable[..., None], build: str
) -> None:
    """Removing a link keeps its target, and an absent directory holds no space."""
    outside = tmp_path / "outside"
    if build != "absent":
        (tmp_path / "build").symlink_to(outside)
    if build == "link":
        outside.mkdir()
    full_mounts(tmp_path)

    with pytest.raises(typer.Exit) as exc:
        _doctor_gate._refuse_clean_if_blocked(_cfg(tmp_path), None)

    assert exc.value.exit_code == 2


@pytest.mark.parametrize("linked", [False, True], ids=["real", "link"])
def test_tmpdir_removal_skips_the_device_only_for_a_real_tmpdir(
    tmp_path: Path, full_mounts: Callable[..., None], linked: bool
) -> None:
    cfg = _cfg(tmp_path)
    (tmp_path / "build").mkdir()
    if linked:
        cfg.resolved_tmpdir.symlink_to(tmp_path)
    else:
        cfg.resolved_tmpdir.mkdir()
    full_mounts(tmp_path)

    if not linked:
        _doctor_gate._refuse_clean_if_blocked(cfg, None, tmpdir_only=True)
        return
    with pytest.raises(typer.Exit):
        _doctor_gate._refuse_clean_if_blocked(cfg, None, tmpdir_only=True)


@pytest.fixture
def broken_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An uninative cache entry whose payload link is dangling; only its check runs."""
    monkeypatch.setattr(diagnostics, "SHARED_CHECKS", (diagnostics.check_uninative_dldir_links,))
    monkeypatch.setattr(diagnostics, "_uninative_gate", lambda _cfg: None)
    monkeypatch.setenv("DL_DIR", str(tmp_path / "downloads"))
    entry = tmp_path / "downloads" / "uninative" / "abcd"
    entry.mkdir(parents=True)
    (entry / "payload.tar.xz").symlink_to(tmp_path / "gone")
    (entry / "payload.tar.xz.done").touch()
    return entry


def test_early_pass_reports_a_broken_cache_entry_and_keeps_it(tmp_path: Path, broken_entry: Path) -> None:
    cfg = _cfg(tmp_path)

    (early,) = diagnostics.run_all(
        cfg, None, exclude=_doctor_gate._AFTER_CLEAN_CHECKS, removed_tree=cfg.bsp_root / cfg.build_dir_name
    )
    _doctor_gate._refuse_clean_if_blocked(cfg, None)

    assert (early.status, early.severity) == (Status.FAIL, Severity.WARN)
    assert str(broken_entry) in early.message
    assert "removed" not in early.message
    assert (broken_entry / "payload.tar.xz").is_symlink()
    assert (broken_entry / "payload.tar.xz.done").exists()
    # The full gate after the clean repairs it.
    diagnostics.run_all(cfg, None)
    assert not broken_entry.exists()


def test_broken_shared_cache_entry_refuses_the_clean(tmp_path: Path, broken_entry: Path) -> None:
    """A cluster node never repairs a peer's entry, so the full gate would block too."""
    with pytest.raises(typer.Exit) as exc:
        _doctor_gate._refuse_clean_if_blocked(replace(_cfg(tmp_path), cluster=True), None)

    assert exc.value.exit_code == 2
    assert broken_entry.is_dir()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
@pytest.mark.parametrize("locked", ["cache", "entry", "unlistable"])
def test_broken_cache_entry_the_gate_cannot_remove_refuses_the_clean(
    tmp_path: Path, broken_entry: Path, locked: str
) -> None:
    path = broken_entry if locked == "entry" else broken_entry.parent
    path.chmod(0o000 if locked == "unlistable" else 0o500)
    try:
        with pytest.raises(typer.Exit) as exc:
            _doctor_gate._refuse_clean_if_blocked(_cfg(tmp_path), None)
    finally:
        path.chmod(0o700)

    assert exc.value.exit_code == 2
    assert broken_entry.is_dir()


@pytest.fixture
def ceilings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The shared directory of the cluster ceiling check, not created yet; only that check runs."""
    monkeypatch.setattr(diagnostics, "SHARED_CHECKS", (diagnostics.check_uninative_cluster_consistency,))
    monkeypatch.setattr(diagnostics, "_uninative_gate", lambda _cfg: None)
    fragment = SimpleNamespace(present=True, error=None, max_glibc="2.44", path=tmp_path / "uninative.inc")
    monkeypatch.setattr(diagnostics, "parse_uninative_fragment", lambda: fragment)
    monkeypatch.delenv("DL_DIR", raising=False)
    monkeypatch.setenv("SSTATE_DIR", str(tmp_path / "shared"))
    (tmp_path / "shared").mkdir()
    return tmp_path / "shared" / diagnostics._UNINATIVE_CEILING_DIRNAME


@pytest.mark.parametrize("tmpdir_only", [False, True])
def test_early_pass_writes_no_ceiling_record(tmp_path: Path, ceilings: Path, tmpdir_only: bool) -> None:
    cfg = replace(_cfg(tmp_path), cluster=True)

    _doctor_gate._refuse_clean_if_blocked(cfg, None, tmpdir_only=tmpdir_only)

    assert not ceilings.exists()
    # The full gate after the clean writes it.
    diagnostics.run_all(cfg, None)
    assert len(list(ceilings.iterdir())) == 1


def test_ceiling_mismatch_refuses_the_clean_and_writes_no_record(tmp_path: Path, ceilings: Path) -> None:
    ceilings.mkdir()
    peer = ceilings / "peer-node.json"
    peer.write_text('{"node": "peer-node", "ceiling": "2.41"}')

    with pytest.raises(typer.Exit) as exc:
        _doctor_gate._refuse_clean_if_blocked(replace(_cfg(tmp_path), cluster=True), None)

    assert exc.value.exit_code == 2
    assert list(ceilings.iterdir()) == [peer]


@pytest.mark.parametrize("value", ["downloads", "${TOPDIR}/downloads", "~/downloads", "/srv/${DISTRO}/downloads"])
def test_a_cache_setting_that_cannot_be_placed_is_refused(tmp_path: Path, value: str) -> None:
    """BitBake expands variables and resolves from the build directory, so the guard cannot judge these."""
    reason = _tree_removal._cache_inside_reason([tmp_path / "build"], {"DL_DIR": value})

    assert reason is not None
    assert "cannot tell where" in reason


def test_a_release_whose_directory_contains_an_earlier_one_is_not_cleaned(
    runner: CliRunner, shared_preset: _SharedPreset, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second release builds in a directory the first one's build directory lies inside."""
    shared = shared_preset.build_dir.parent
    nested = shared_preset.build_dir / "sub"
    nested.mkdir(parents=True)
    (nested / "first.yml").write_text((shared / "first.yml").read_text())
    preset = PresetEntry(
        name="two", family="generic", kas_yamls=[str(nested / "first.yml"), str(shared / "second.yml")]
    )
    monkeypatch.setattr(_state, "_PRESETS", [preset])

    result = runner.invoke(app, ["build", "--preset", "two", "--clean"])

    assert result.exit_code == 0, result.output
    assert _outputs(nested / "build") == ["first.out"]
