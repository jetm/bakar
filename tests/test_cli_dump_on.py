"""``bakar dump KAS --on HOST``: the dump runs on the host, never locally.

Same seam as the other delivered-query tests: ``dispatch_query`` is faked and the local kas
runner raises, so a local fallback cannot pass unnoticed.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, ClassVar

import pytest

from bakar.commands import app
from bakar.commands._on_refusals import ON_REFUSALS
from bakar.steps import avocado_dispatch
from tests.test_cli_sync import _patch_pins

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner

pytestmark = pytest.mark.unit


@pytest.fixture
def host_run(meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch):
    """Configure routing, forbid a local run, and record what reaches ``dispatch_query``."""
    from bakar.user_config import UserConfig

    lay = meta_avocado_worktree_layout
    _patch_pins(monkeypatch, "0" * 40)
    cfg = UserConfig(workspaces_releases={"wrynose": str(lay.ws)})
    monkeypatch.setattr("bakar.commands._app.load_user_config", lambda *a, **k: cfg)

    def local_run(*_a, **_k):
        raise AssertionError("the dump ran locally")

    monkeypatch.setattr("bakar.commands.dump.step_kas.run_kas_subcommand", local_run)

    class Run:
        outcome = avocado_dispatch.QueryOutcome(kind="ran", rc=0)
        calls: ClassVar[list[tuple[str, avocado_dispatch.AvocadoDispatchRequest]]] = []
        kas_yaml: Path = lay.kas_yaml

    def fake_query(host, request, **_kw):
        Run.calls.append((host, request))
        return Run.outcome

    Run.calls = []
    monkeypatch.setattr(avocado_dispatch, "dispatch_query", fake_query)
    return Run


def _invoke(runner: CliRunner, monkeypatch: pytest.MonkeyPatch, *args: str):
    monkeypatch.setattr(sys, "argv", ["bakar", "dump", *args])
    return runner.invoke(app, ["dump", *args])


def test_dump_is_not_in_the_refusal_table() -> None:
    assert "dump" not in ON_REFUSALS


def test_host_output_is_passed_through_on_its_own_streams(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    host_run.outcome = avocado_dispatch.QueryOutcome(kind="ran", rc=0, stdout="header:\n  version: 16\n", stderr="n\n")

    result = _invoke(runner, monkeypatch, str(host_run.kas_yaml), "--on", "pc2")

    assert result.exit_code == 0, result.output
    assert result.stdout == "header:\n  version: 16\n"
    assert result.stderr == "n\n"
    ((host, request),) = host_run.calls
    assert host == "pc2"
    assert request.local_args == ["dump", str(host_run.kas_yaml), "--on", "pc2"]


def test_colon_joined_overlays_reach_the_host_as_typed(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    extra = host_run.kas_yaml.parent / "extra.yml"
    extra.write_text("header:\n  version: 16\n")
    typed = f"{host_run.kas_yaml}:{extra}"

    result = _invoke(runner, monkeypatch, typed, "--on", "pc2")

    assert result.exit_code == 0, result.output
    ((_host, request),) = host_run.calls
    assert request.local_args == ["dump", typed, "--on", "pc2"]
    assert request.kas_arg == typed


def test_host_status_is_the_exit_status(runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch) -> None:
    host_run.outcome = avocado_dispatch.QueryOutcome(kind="ran", rc=3, stderr="boom\n")

    result = _invoke(runner, monkeypatch, str(host_run.kas_yaml), "--on", "pc2")

    assert result.exit_code == 3
    assert result.stderr == "boom\n"


@pytest.mark.parametrize("flag", ["-o", "--output"])
def test_output_file_is_refused_before_anything_is_sent(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, flag: str
) -> None:
    result = _invoke(runner, monkeypatch, str(host_run.kas_yaml), "--on", "pc2", flag, str(tmp_path / "out.yml"))

    assert result.exit_code == 2
    out = " ".join(result.output.split())
    assert "host" in out
    assert "redirect" in out
    assert len([line for line in result.output.splitlines() if line.strip()]) == 1
    assert host_run.calls == []
    assert not (tmp_path / "out.yml").exists()


def test_workspace_option_is_refused(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result = _invoke(runner, monkeypatch, str(host_run.kas_yaml), "--on", "pc2", "-w", str(tmp_path))

    assert result.exit_code == 2
    assert "-w cannot be combined with --on" in result.output
    assert host_run.calls == []


def test_missing_kas_file_is_refused(runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _invoke(runner, monkeypatch, "--on", "pc2")

    assert result.exit_code == 2
    assert "needs a meta-avocado kas file" in result.output
    assert host_run.calls == []


def test_non_meta_avocado_kas_file_is_refused(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    other = tmp_path / "other" / "byo.yml"
    other.parent.mkdir()
    other.write_text("header:\n  version: 16\n")

    result = _invoke(runner, monkeypatch, str(other), "--on", "pc2")

    assert result.exit_code == 2
    assert "meta-avocado machine kas files only" in " ".join(result.output.split())
    assert host_run.calls == []


def test_manifest_kas_file_reaches_the_host_as_typed(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _invoke(runner, monkeypatch, "-f", str(host_run.kas_yaml), "--on", "pc2")

    assert result.exit_code == 0, result.output
    ((_host, request),) = host_run.calls
    assert request.kas_arg == str(host_run.kas_yaml)


def test_positional_file_with_manifest_file_is_refused(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _invoke(runner, monkeypatch, str(host_run.kas_yaml), "-f", "x.yml", "--on", "pc2")

    assert result.exit_code == 2
    assert "not both" in result.output
    assert host_run.calls == []


def test_non_meta_avocado_refusal_names_dump_when_host_is_typed_first(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    other = tmp_path / "other" / "byo.yml"
    other.parent.mkdir()
    other.write_text("header:\n  version: 16\n")
    monkeypatch.setattr(sys, "argv", ["bakar", "--host", "dump", str(other), "--on", "pc2"])

    result = runner.invoke(app, ["--host", "dump", str(other), "--on", "pc2"])

    assert result.exit_code == 2
    assert "dump --on supports meta-avocado machine kas files only" in " ".join(result.output.split())
    assert host_run.calls == []
