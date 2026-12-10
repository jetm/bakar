"""``bakar graph RECIPE KAS --on HOST``: the graph is built on the host, never locally.

Same seam as the other delivered-query tests: ``dispatch_query`` is faked and the local
shell runner raises, so a local fallback cannot pass unnoticed. A local run also
leaves no ``runs/<timestamp>`` directory behind.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, ClassVar
from unittest.mock import patch

import pytest

from bakar.commands import app
from bakar.commands._on_refusals import ON_REFUSALS
from bakar.steps import avocado_dispatch
from tests._fakes import make_fake_run_shell_capture
from tests.test_cli_sync import _patch_pins

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner

pytestmark = pytest.mark.unit

_DOT = 'digraph depends {\n"a.do_compile" -> "b.do_compile"\n}\n'


@pytest.fixture
def host_run(meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch):
    """Configure routing, forbid a local run, and record what reaches ``dispatch_query``."""
    from bakar.user_config import UserConfig

    lay = meta_avocado_worktree_layout
    _patch_pins(monkeypatch, "0" * 40)
    cfg = UserConfig(workspaces_releases={"wrynose": str(lay.ws)})
    monkeypatch.setattr("bakar.commands._app.load_user_config", lambda *a, **k: cfg)

    def local_run(*_a, **_k):
        raise AssertionError("the graph ran locally")

    monkeypatch.setattr("bakar.commands.graph.run_shell_capture", local_run)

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
    monkeypatch.setattr(sys, "argv", ["bakar", "graph", *args])
    return runner.invoke(app, ["graph", *args])


def test_graph_is_not_in_the_refusal_table() -> None:
    assert "graph" not in ON_REFUSALS


def test_dot_goes_to_stdout_and_text_to_stderr(runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch) -> None:
    host_run.outcome = avocado_dispatch.QueryOutcome(kind="ran", rc=0, stdout=_DOT, stderr="note\n")

    result = _invoke(runner, monkeypatch, "busybox", str(host_run.kas_yaml), "--format", "dot", "--on", "pc2")

    assert result.exit_code == 0, result.output
    assert result.stdout == _DOT
    assert result.stderr == "note\n"
    ((host, request),) = host_run.calls
    assert host == "pc2"
    assert request.local_args == ["graph", "busybox", str(host_run.kas_yaml), "--format", "dot", "--on", "pc2"]


def test_depth_reaches_the_host(runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _invoke(
        runner, monkeypatch, "busybox", str(host_run.kas_yaml), "--depth", "2", "--format", "json", "--on", "pc2"
    )

    assert result.exit_code == 0, result.output
    ((_host, request),) = host_run.calls
    assert request.local_args == [
        "graph",
        "busybox",
        str(host_run.kas_yaml),
        "--depth",
        "2",
        "--format",
        "json",
        "--on",
        "pc2",
    ]
    assert request.kas_arg == str(host_run.kas_yaml)


def test_host_status_is_the_exit_status(runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch) -> None:
    host_run.outcome = avocado_dispatch.QueryOutcome(kind="ran", rc=3, stderr="boom\n")

    result = _invoke(runner, monkeypatch, "busybox", str(host_run.kas_yaml), "--on", "pc2")

    assert result.exit_code == 3
    assert result.stderr == "boom\n"


def test_workspace_option_is_refused(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result = _invoke(runner, monkeypatch, "busybox", str(host_run.kas_yaml), "--on", "pc2", "-w", str(tmp_path))

    assert result.exit_code == 2
    assert "-w cannot be combined with --on" in result.output
    assert host_run.calls == []


def test_missing_kas_file_is_refused(runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _invoke(runner, monkeypatch, "busybox", "--on", "pc2")

    assert result.exit_code == 2
    assert "needs a meta-avocado kas file" in result.output
    assert host_run.calls == []


def test_non_meta_avocado_kas_file_is_refused(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    other = tmp_path / "other" / "byo.yml"
    other.parent.mkdir()
    other.write_text("header:\n  version: 16\n")

    result = _invoke(runner, monkeypatch, "busybox", str(other), "--on", "pc2")

    assert result.exit_code == 2
    assert "meta-avocado machine kas files only" in " ".join(result.output.split())
    assert host_run.calls == []


def test_local_run_creates_no_run_directory(runner: CliRunner, nxp_workspace: Path) -> None:
    payloads = [('TOPDIR="/build"\n', 0), ("NOTE\n", 0), (_DOT, 0), ("a\nb\n", 0)]
    fake = make_fake_run_shell_capture(payloads, [])

    with patch("bakar.commands.graph.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["graph", "busybox", "--manifest", "imx-6.6.52-2.2.0.xml", "--workspace", str(nxp_workspace)],
        )

    assert result.exit_code == 0, result.output
    runs = list(nxp_workspace.rglob("runs"))
    assert [d for r in runs for d in r.iterdir()] == []


def test_colon_stack_reaches_the_host_as_typed(runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch) -> None:
    extra = host_run.kas_yaml.parent / "extra.yml"
    extra.write_text("header:\n  version: 16\n")
    typed = f"{host_run.kas_yaml}:{extra}"

    result = _invoke(runner, monkeypatch, "busybox", typed, "--on", "pc2")

    assert result.exit_code == 0, result.output
    ((_host, request),) = host_run.calls
    assert request.local_args == ["graph", "busybox", typed, "--on", "pc2"]
    assert request.kas_arg == typed


def test_manifest_kas_file_reaches_the_host_as_typed(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _invoke(runner, monkeypatch, "busybox", "-f", str(host_run.kas_yaml), "--on", "pc2")

    assert result.exit_code == 0, result.output
    ((_host, request),) = host_run.calls
    assert request.kas_arg == str(host_run.kas_yaml)


def test_non_meta_avocado_refusal_names_graph_when_host_is_typed_first(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    other = tmp_path / "other" / "byo.yml"
    other.parent.mkdir()
    other.write_text("header:\n  version: 16\n")
    monkeypatch.setattr(sys, "argv", ["bakar", "--host", "graph", "busybox", str(other), "--on", "pc2"])

    result = runner.invoke(app, ["--host", "graph", "busybox", str(other), "--on", "pc2"])

    assert result.exit_code == 2
    assert "graph --on supports meta-avocado machine kas files only" in " ".join(result.output.split())
    assert host_run.calls == []
