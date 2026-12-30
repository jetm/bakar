"""Tests for the ``bakar lock`` command.

Drives the command through the Typer ``CliRunner``. The NXP path wraps
``repo manifest -r`` via ``subprocess.run`` (referenced as a module attribute,
so it is patched on ``lock_module.subprocess.run``). The BYO path wraps
``kas lock`` via ``run_kas_subcommand`` (imported directly into the command
module, so it is patched on ``lock_module.run_kas_subcommand``).

The NXP path is reached with the default manifest (no positional YAML, no
``--manifest``); the BYO path with a positional ``.yml`` whose ``machine:``
classifies as generic.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from typing import TYPE_CHECKING

import pytest
import yaml

import bakar.commands.lock as lock_module
from bakar.cli import app
from tests._fakes import Completed as _Completed

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner as _CliRunner

pytestmark = pytest.mark.unit


def _byo_yaml(tmp_path: Path) -> Path:
    """A generic (non-NXP/TI) kas YAML so dispatch takes the BYO/kas-lock path."""
    p = tmp_path / "kas.yml"
    p.write_text("machine: qemuarm64\n", encoding="utf-8")
    return p


# ---------------------------------------------------------------------------
# NXP path - repo manifest -r
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_nxp_path_invokes_repo_manifest_r(
    runner: _CliRunner, nxp_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The NXP workspace path invokes ``repo manifest -r`` with cwd ending in nxp."""
    calls: list[dict] = []

    def fake_run(argv, **kwargs):
        calls.append({"argv": list(argv), "kwargs": kwargs})
        return _Completed(0)

    monkeypatch.setattr(lock_module.subprocess, "run", fake_run)
    result = runner.invoke(app, ["lock", "--workspace", str(nxp_workspace)])

    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    argv = calls[0]["argv"]
    assert argv[0] == "repo"
    assert "manifest" in argv
    assert "-r" in argv
    cwd = calls[0]["kwargs"]["cwd"]
    assert str(cwd).endswith("nxp"), cwd


@pytest.mark.unit
def test_nxp_default_output_path(runner: _CliRunner, nxp_workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without ``--output`` the pinned manifest targets cfg.bsp_root / pinned-manifest.xml."""
    from bakar.config import ResolveRequest
    from bakar.config_resolve import resolve

    cfg = resolve(ResolveRequest(workspace=nxp_workspace, bsp_family="nxp"))
    expected = str(cfg.bsp_root / "pinned-manifest.xml")

    captured: list[list[str]] = []

    def fake_run(argv, **kwargs):
        captured.append(list(argv))
        return _Completed(0)

    monkeypatch.setattr(lock_module.subprocess, "run", fake_run)
    result = runner.invoke(app, ["lock", "--workspace", str(nxp_workspace)])

    assert result.exit_code == 0, result.output
    argv = captured[0]
    assert "-o" in argv
    out_value = argv[argv.index("-o") + 1]
    assert out_value == expected


@pytest.mark.unit
def test_nxp_output_override(runner: _CliRunner, nxp_workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``--output pinned.xml`` makes the NXP path target that path instead of the default."""
    from bakar.config import ResolveRequest
    from bakar.config_resolve import resolve

    cfg = resolve(ResolveRequest(workspace=nxp_workspace, bsp_family="nxp"))
    default = str(cfg.bsp_root / "pinned-manifest.xml")
    custom = nxp_workspace / "pinned.xml"

    captured: list[list[str]] = []

    def fake_run(argv, **kwargs):
        captured.append(list(argv))
        return _Completed(0)

    monkeypatch.setattr(lock_module.subprocess, "run", fake_run)
    result = runner.invoke(app, ["lock", "--workspace", str(nxp_workspace), "--output", str(custom)])

    assert result.exit_code == 0, result.output
    argv = captured[0]
    out_value = argv[argv.index("-o") + 1]
    assert out_value == str(custom)
    assert out_value != default


@pytest.mark.unit
def test_nxp_nonzero_return_propagates(
    runner: _CliRunner, nxp_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-zero ``repo`` return propagates to a non-zero command exit."""

    def fake_run(argv, **kwargs):
        return _Completed(7)

    monkeypatch.setattr(lock_module.subprocess, "run", fake_run)
    result = runner.invoke(app, ["lock", "--workspace", str(nxp_workspace)])

    assert result.exit_code != 0, result.output


# ---------------------------------------------------------------------------
# BYO path - kas lock via run_kas_subcommand
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_byo_path_calls_run_kas_subcommand_lock(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A positional generic kas YAML calls run_kas_subcommand with subcommand 'lock'."""
    yaml_path = _byo_yaml(tmp_path)
    calls: list[dict] = []

    def fake_kas(ctx, invocation):
        calls.append({"subcommand": invocation.subcommand, "extra_args": list(invocation.extra_args)})
        return 0

    monkeypatch.setattr(lock_module.kas_shell, "run_kas_subcommand", fake_kas)
    result = runner.invoke(app, ["lock", str(yaml_path), "--workspace", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert calls[0]["subcommand"] == "lock"


@pytest.mark.unit
def test_byo_nonzero_return_propagates(runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-zero run_kas_subcommand return propagates to a non-zero command exit."""
    yaml_path = _byo_yaml(tmp_path)

    monkeypatch.setattr(lock_module.kas_shell, "run_kas_subcommand", lambda *a, **k: 3)
    result = runner.invoke(app, ["lock", str(yaml_path), "--workspace", str(tmp_path)])

    assert result.exit_code != 0, result.output


# ---------------------------------------------------------------------------
# meta-avocado path - kas locks the generated YAML in the build directory
# ---------------------------------------------------------------------------

_FLOATING = {"url": "https://example.com/r.git", "branch": "main"}


def _meta_avocado_yaml(tmp_path: Path, name: str = "board.yml") -> Path:
    kas_yaml = tmp_path / "meta-avocado" / "kas" / "machine" / name
    kas_yaml.parent.mkdir(parents=True)
    kas_yaml.write_text("header:\n  version: 14\nmachine: board\n", encoding="utf-8")
    return kas_yaml


def _pins(**commits: str) -> dict:
    return {"header": {"version": 14}, "overrides": {"repos": {name: {"commit": c} for name, c in commits.items()}}}


def _fake_kas_lock(
    monkeypatch: pytest.MonkeyPatch, *, stack: dict, locked: dict[str, str] | None, rc: int = 0
) -> list[Path]:
    """Stand in for kas: write the generated YAML, and its lockfile when ``locked`` is given."""
    build_dirs: list[Path] = []

    def fake_kas(ctx, invocation):
        build_dir = ctx.cfg.bsp_root
        build_dirs.append(build_dir)
        build_dir.mkdir(parents=True, exist_ok=True)
        (build_dir / "avocado-bakar.yml").write_text(yaml.safe_dump(stack), encoding="utf-8")
        if locked is not None:
            (build_dir / "avocado-bakar.lock.yml").write_text(yaml.safe_dump(_pins(**locked)), encoding="utf-8")
        return rc

    monkeypatch.setattr(lock_module.kas_shell, "run_kas_subcommand", fake_kas)
    return build_dirs


def _lock(runner: _CliRunner, tmp_path: Path, kas_yaml: Path):
    return runner.invoke(app, ["lock", str(kas_yaml), "--workspace", str(tmp_path)])


def test_lockfile_moves_beside_the_meta_avocado_file(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kas_yaml = _meta_avocado_yaml(tmp_path)
    build_dirs = _fake_kas_lock(monkeypatch, stack={"repos": {"poky": _FLOATING}}, locked={"poky": "a" * 40})

    result = _lock(runner, tmp_path, kas_yaml)

    assert result.exit_code == 0, result.output
    assert yaml.safe_load((kas_yaml.parent / "board.lock.yml").read_text()) == _pins(poky="a" * 40)
    assert not (build_dirs[0] / "avocado-bakar.lock.yml").exists()


def test_lockfile_beside_a_json_kas_file_is_json(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """kas reads ``.json`` lockfiles with a JSON parser, so the moved file cannot stay YAML."""
    kas_yaml = _meta_avocado_yaml(tmp_path, "board.json")
    kas_yaml.write_text('{"header": {"version": 14}, "machine": "board"}', encoding="utf-8")
    _fake_kas_lock(monkeypatch, stack={"repos": {"poky": _FLOATING}}, locked={"poky": "a" * 40})

    result = _lock(runner, tmp_path, kas_yaml)

    assert result.exit_code == 0, result.output
    assert json.loads((kas_yaml.parent / "board.lock.json").read_text()) == _pins(poky="a" * 40)


def test_lockfile_beside_the_file_keeps_its_older_pins(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """kas writes only the repositories the user's lockfile did not cover, so a plain move would lose the rest."""
    kas_yaml = _meta_avocado_yaml(tmp_path)
    target = kas_yaml.parent / "board.lock.yml"
    target.write_text(yaml.safe_dump(_pins(poky="a" * 40)), encoding="utf-8")
    stack = {"repos": {"poky": _FLOATING, "extra": _FLOATING}, "overrides": _pins(poky="a" * 40)["overrides"]}
    _fake_kas_lock(monkeypatch, stack=stack, locked={"extra": "b" * 40})

    result = _lock(runner, tmp_path, kas_yaml)

    assert result.exit_code == 0, result.output
    assert yaml.safe_load(target.read_text()) == _pins(poky="a" * 40, extra="b" * 40)


def test_lockfile_beside_the_file_takes_only_pins_valid_for_the_stack(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build directory lockfile left by an older bakar may pin what this stack pins itself or lacks."""
    kas_yaml = _meta_avocado_yaml(tmp_path)
    target = kas_yaml.parent / "board.lock.yml"
    target.write_text(yaml.safe_dump(_pins(held="1" * 40)), encoding="utf-8")
    stack = {
        "repos": {"poky": _FLOATING, "held": _FLOATING, "fixed": {**_FLOATING, "commit": "2" * 40}, "local": None},
        "overrides": _pins(held="1" * 40)["overrides"],
    }
    stale = dict.fromkeys(("held", "fixed", "local", "gone"), "f" * 40)
    build_dirs = _fake_kas_lock(monkeypatch, stack=stack, locked={"poky": "a" * 40, **stale})

    result = _lock(runner, tmp_path, kas_yaml)

    assert result.exit_code == 0, result.output
    assert yaml.safe_load(target.read_text()) == _pins(held="1" * 40, poky="a" * 40)
    assert "fixed, gone, held, local" in result.output
    assert not (build_dirs[0] / "avocado-bakar.lock.yml").exists()


def test_leftover_build_dir_lockfile_is_set_aside_before_kas_locks(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kas_yaml = _meta_avocado_yaml(tmp_path)
    build_dirs = _fake_kas_lock(monkeypatch, stack={"repos": {"poky": _FLOATING}}, locked={"poky": "a" * 40})
    assert _lock(runner, tmp_path, kas_yaml).exit_code == 0
    build_dir = build_dirs[0]
    leftover = build_dir / "avocado-bakar.lock.yml"
    leftover.write_text(yaml.safe_dump(_pins(poky="f" * 40)), encoding="utf-8")

    result = _lock(runner, tmp_path, kas_yaml)

    assert result.exit_code == 0, result.output
    assert "set aside a leftover lockfile" in result.output
    assert (build_dir / "avocado-bakar.lock.yml.old").is_file()


def test_failed_lock_puts_the_leftover_lockfile_back(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kas_yaml = _meta_avocado_yaml(tmp_path)
    build_dirs = _fake_kas_lock(monkeypatch, stack={"repos": {"poky": _FLOATING}}, locked={"poky": "a" * 40})
    assert _lock(runner, tmp_path, kas_yaml).exit_code == 0
    leftover = build_dirs[0] / "avocado-bakar.lock.yml"
    leftover.write_text(yaml.safe_dump(_pins(poky="f" * 40)), encoding="utf-8")
    monkeypatch.setattr("bakar.commands.lock.kas_shell.run_kas_subcommand", lambda *_a, **_k: 1)

    result = _lock(runner, tmp_path, kas_yaml)

    assert result.exit_code == 1, result.output
    assert leftover.is_file()


def test_failed_lock_moves_nothing_beside_the_file(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kas_yaml = _meta_avocado_yaml(tmp_path)
    build_dirs = _fake_kas_lock(monkeypatch, stack={"repos": {"poky": _FLOATING}}, locked={"poky": "a" * 40}, rc=3)

    result = _lock(runner, tmp_path, kas_yaml)

    assert result.exit_code == 3, result.output
    assert not (kas_yaml.parent / "board.lock.yml").exists()
    assert (build_dirs[0] / "avocado-bakar.lock.yml").is_file()


def test_unwritable_place_beside_the_file_keeps_the_lockfile(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kas_yaml = _meta_avocado_yaml(tmp_path)
    build_dirs = _fake_kas_lock(monkeypatch, stack={"repos": {"poky": _FLOATING}}, locked={"poky": "a" * 40})

    def refuse(path: Path, text: str) -> None:
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(lock_module, "atomic_write_text", refuse)
    result = _lock(runner, tmp_path, kas_yaml)

    assert result.exit_code == 1, result.output
    assert "Permission denied" in result.output
    assert (build_dirs[0] / "avocado-bakar.lock.yml").is_file()


@pytest.mark.skipif(shutil.which("kas") is None, reason="kas is not on PATH")
def test_real_kas_applies_the_lockfile_beside_the_file(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The moved lockfile holds the branch at its old commit when the next ``bakar lock`` reads the stack."""
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "t")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@example.com")

    def git(repo: Path, *args: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout

    upstream = tmp_path / "upstream"
    upstream.mkdir()
    git(upstream, "init", "-q", "-b", "main")
    git(upstream, "commit", "-q", "--allow-empty", "-m", "one")
    first = git(upstream, "rev-parse", "HEAD").strip()

    ws = tmp_path / "ws"
    ws.mkdir()
    kas_yaml = _meta_avocado_yaml(ws)
    kas_yaml.write_text(
        "header:\n  version: 14\nmachine: board\ndistro: poky\n"
        f"repos:\n  probe:\n    url: file://{upstream}\n    branch: main\n    path: probe\n",
        encoding="utf-8",
    )
    git(ws / "meta-avocado", "init", "-q", "-b", "main")

    result = _lock(runner, ws, kas_yaml)
    assert result.exit_code == 0, result.output
    target = kas_yaml.parent / "board.lock.yml"
    assert yaml.safe_load(target.read_text())["overrides"]["repos"] == {"probe": {"commit": first}}

    written = target.read_bytes()
    again = _lock(runner, ws, kas_yaml)
    assert again.exit_code == 0, again.output
    assert target.read_bytes() == written
    generated = next(ws.glob("build-*/avocado-bakar.yml"))
    assert yaml.safe_load(generated.read_text())["overrides"]["repos"]["probe"]["commit"] == first
    assert not generated.with_name("avocado-bakar.lock.yml").exists()


def test_lock_help_names_the_lockfile_kas_writes() -> None:
    """The lock help names the ``<stem>.lock<suffix>`` file kas writes, not a fixed name."""
    import typer.main

    help_text = " ".join((typer.main.get_command(app).commands["lock"].help or "").split())  # ty: ignore[missing-attribute]

    assert ".lock.yml" in help_text
    assert "kas-project.lock.yml" not in help_text
