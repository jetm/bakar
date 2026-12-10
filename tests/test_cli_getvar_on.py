"""``bakar getvar VAR KAS --on HOST``: the query runs on the host, never locally.

``dispatch_query`` is the seam: the tests replace it with a fake that records the
request and returns a canned outcome, and make the local kas runner raise so a
local fallback cannot pass unnoticed.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, ClassVar, Literal

import pytest

from bakar.commands import app
from bakar.steps import avocado_dispatch
from bakar.steps.remote_dispatch import strip_dispatch_options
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
        raise AssertionError("the query ran locally")

    monkeypatch.setattr("bakar.commands.getvar.run_shell_capture", local_run)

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
    monkeypatch.setattr(sys, "argv", ["bakar", "getvar", *args])
    return runner.invoke(app, ["getvar", *args])


def test_host_output_is_passed_through_on_its_own_streams(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    host_run.outcome = avocado_dispatch.QueryOutcome(kind="ran", rc=0, stdout="qemux86-64\n", stderr="note\n")

    result = _invoke(runner, monkeypatch, "MACHINE", str(host_run.kas_yaml), "--on", "pc2")

    assert result.exit_code == 0, result.output
    assert result.stdout == "qemux86-64\n"
    assert result.stderr == "note\n"
    ((host, request),) = host_run.calls
    assert host == "pc2"
    assert request.local_args == ["getvar", "MACHINE", str(host_run.kas_yaml), "--on", "pc2"]
    assert "--on" not in strip_dispatch_options(request.local_args)


def test_host_status_is_the_exit_status(runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch) -> None:
    host_run.outcome = avocado_dispatch.QueryOutcome(kind="ran", rc=3, stderr="boom\n")

    result = _invoke(runner, monkeypatch, "MACHINE", str(host_run.kas_yaml), "--on", "pc2")

    assert result.exit_code == 3
    assert result.stderr == "boom\n"


def test_live_build_lock_on_the_host_exits_1_naming_the_lock(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = "build/bitbake.lock held by a running build (pid 4242)\n"
    host_run.outcome = avocado_dispatch.QueryOutcome(kind="ran", rc=1, stderr=lock)

    result = _invoke(runner, monkeypatch, "MACHINE", str(host_run.kas_yaml), "--on", "pc2")

    assert result.exit_code == 1
    assert "bitbake.lock" in result.stderr


@pytest.mark.parametrize("kind", ["transport", "timeout"])
def test_host_failure_exits_2_naming_the_host_and_never_runs_locally(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, kind: Literal["transport", "timeout"]
) -> None:
    host_run.outcome = avocado_dispatch.QueryOutcome(
        kind=kind, rc=255, stderr="the query did not finish within 900s on pc2\nmore"
    )

    result = _invoke(runner, monkeypatch, "MACHINE", str(host_run.kas_yaml), "--on", "pc2")

    assert result.exit_code == 2
    assert result.stderr.count("\n") == 1
    assert "pc2" in result.stderr


def test_preflight_failure_exits_2_without_a_second_message(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    host_run.outcome = avocado_dispatch.QueryOutcome(kind="preflight", rc=2)

    result = _invoke(runner, monkeypatch, "MACHINE", str(host_run.kas_yaml), "--on", "pc2")

    assert result.exit_code == 2
    assert result.stderr == ""


def test_refused_dispatch_keeps_its_status(runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch) -> None:
    host_run.outcome = avocado_dispatch.QueryOutcome(kind="refused", rc=1)

    result = _invoke(runner, monkeypatch, "MACHINE", str(host_run.kas_yaml), "--on", "pc2")

    assert result.exit_code == 1


def test_workspace_option_is_refused(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result = _invoke(runner, monkeypatch, "MACHINE", str(host_run.kas_yaml), "--on", "pc2", "-w", str(tmp_path))

    assert result.exit_code == 2
    assert "-w cannot be combined with --on" in result.output
    assert host_run.calls == []


def test_missing_kas_file_is_refused(runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _invoke(runner, monkeypatch, "MACHINE", "--on", "pc2")

    assert result.exit_code == 2
    assert "needs a meta-avocado kas file" in result.output
    assert host_run.calls == []


def test_non_meta_avocado_kas_file_is_refused(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    other = tmp_path / "other" / "byo.yml"
    other.parent.mkdir()
    other.write_text("header:\n  version: 16\n")

    result = _invoke(runner, monkeypatch, "MACHINE", str(other), "--on", "pc2")

    assert result.exit_code == 2
    assert "meta-avocado machine kas files only" in " ".join(result.output.split())
    assert host_run.calls == []


def test_manifest_typed_kas_file_reaches_the_host(runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _invoke(runner, monkeypatch, "MACHINE", "-f", str(host_run.kas_yaml), "--on", "pc2")

    assert result.exit_code == 0, result.output
    ((host, request),) = host_run.calls
    assert host == "pc2"
    assert request.kas_arg == str(host_run.kas_yaml)


def test_positional_with_manifest_kas_file_is_refused_and_sends_nothing(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _invoke(runner, monkeypatch, "MACHINE", str(host_run.kas_yaml), "-f", "x.yml", "--on", "pc2")

    assert result.exit_code == 2
    assert "not both" in " ".join(result.output.split())
    assert host_run.calls == []


def test_refusal_names_getvar_when_host_is_typed_first(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    other = tmp_path / "other" / "byo.yml"
    other.parent.mkdir()
    other.write_text("header:\n  version: 16\n")
    monkeypatch.setattr(sys, "argv", ["bakar", "--host", "getvar", "MACHINE", str(other), "--on", "pc2"])

    result = runner.invoke(app, ["--host", "getvar", "MACHINE", str(other), "--on", "pc2"])

    assert result.exit_code == 2
    assert " ".join(result.output.split()).startswith("getvar --on supports meta-avocado")
    assert host_run.calls == []
