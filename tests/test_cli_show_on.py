"""``bakar show KAS --on HOST``: the host's configuration is printed, never this machine's.

Same seam as the other delivered-query tests: ``dispatch_query`` is faked and local
workspace resolution raises, so a local fallback cannot pass unnoticed.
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

_HOST_CONFIG = '{\n  "config": {"machine": "host-machine"}\n}\n'


@pytest.fixture
def host_run(meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch):
    """Configure routing, forbid a local run, and record what reaches ``dispatch_query``."""
    from bakar.user_config import UserConfig

    lay = meta_avocado_worktree_layout
    _patch_pins(monkeypatch, "0" * 40)
    cfg = UserConfig(workspaces_releases={"wrynose": str(lay.ws)})
    monkeypatch.setattr("bakar.commands._app.load_user_config", lambda *a, **k: cfg)

    def local_run(*_a, **_k):
        raise AssertionError("show ran locally")

    monkeypatch.setattr("bakar.commands.show.resolve_query_target", local_run)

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
    monkeypatch.setattr(sys, "argv", ["bakar", "show", *args])
    return runner.invoke(app, ["show", *args])


def test_show_is_not_in_the_refusal_table() -> None:
    assert "show" not in ON_REFUSALS


def test_host_output_arrives_on_stdout_with_json_forwarded(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    host_run.outcome = avocado_dispatch.QueryOutcome(kind="ran", rc=0, stdout=_HOST_CONFIG)

    result = _invoke(runner, monkeypatch, str(host_run.kas_yaml), "--json", "--on", "pc2")

    assert result.exit_code == 0, result.output
    assert result.stdout == _HOST_CONFIG
    ((host, request),) = host_run.calls
    assert host == "pc2"
    assert request.local_args == ["show", str(host_run.kas_yaml), "--json", "--on", "pc2"]
    assert request.kas_arg == str(host_run.kas_yaml)


def test_format_reaches_the_host_and_status_is_relayed(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    host_run.outcome = avocado_dispatch.QueryOutcome(kind="ran", rc=2, stderr="unknown format\n")

    result = _invoke(runner, monkeypatch, str(host_run.kas_yaml), "--format", "md", "--on", "pc2")

    assert result.exit_code == 2
    assert result.stderr == "unknown format\n"
    ((_, request),) = host_run.calls
    assert "--format" in request.local_args
    assert "md" in request.local_args


def test_workspace_option_is_refused(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result = _invoke(runner, monkeypatch, str(host_run.kas_yaml), "--on", "pc2", "-w", str(tmp_path))

    assert result.exit_code == 2
    assert "-w cannot be combined with --on" in result.output
    assert host_run.calls == []


def test_missing_kas_file_is_refused_and_prints_no_local_config(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _invoke(runner, monkeypatch, "--on", "pc2")

    assert result.exit_code == 2
    assert "needs a meta-avocado kas file" in result.output
    assert "Config:" not in result.output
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


def test_colon_joined_stack_reaches_the_host_as_typed(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    extra = host_run.kas_yaml.parent / "extra.yml"
    extra.write_text("header:\n  version: 16\n")
    typed = f"{host_run.kas_yaml}:{extra}"

    result = _invoke(runner, monkeypatch, typed, "--on", "pc2")

    assert result.exit_code == 0, result.output
    ((_host, request),) = host_run.calls
    assert request.kas_arg == typed
    assert request.local_args == ["show", typed, "--on", "pc2"]


def test_manifest_kas_file_reaches_the_host_as_typed(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _invoke(runner, monkeypatch, "-f", str(host_run.kas_yaml), "--on", "pc2")

    assert result.exit_code == 0, result.output
    ((_host, request),) = host_run.calls
    assert request.kas_arg == str(host_run.kas_yaml)


def test_local_show_describes_a_workspace_that_is_not_routed(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Without ``--on``, a missing routed workspace falls back instead of refusing."""
    from bakar.steps import kas_pins
    from bakar.user_config import UserConfig

    cfg = UserConfig(workspaces_releases={"wrynose": str(tmp_path / "absent")})
    monkeypatch.setattr("bakar.commands._workspace.load_user_config", lambda: cfg)
    monkeypatch.setattr(kas_pins, "probe_release", lambda _yaml, _checkout: "wrynose")

    result = _invoke(runner, monkeypatch, str(meta_avocado_worktree_layout.kas_yaml))

    assert result.exit_code == 0, result.output
    output = " ".join(result.output.split())
    assert "using the unrouted workspace" in output
    assert "Config:" in output
