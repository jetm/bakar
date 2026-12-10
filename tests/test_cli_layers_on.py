"""``bakar layers inspect|status KAS --on HOST``: answered on the host, never locally.

``dispatch_query`` is faked and the local shell runner raises, so a local
fallback cannot pass unnoticed. A local run leaves neither a run directory nor a
loose capture file in the run area. The bare ``layers`` stays refused.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, ClassVar
from unittest.mock import patch

import pytest

import bakar.cli
from bakar.commands import app
from bakar.steps import avocado_dispatch
from tests._fakes import make_fake_run_shell_capture
from tests.test_cli_sync import _patch_pins

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner

pytestmark = pytest.mark.unit

_VERBS = ("inspect", "status")


@pytest.fixture
def host_run(meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch):
    """Configure routing, forbid a local run, and record what reaches ``dispatch_query``."""
    from bakar.user_config import UserConfig

    lay = meta_avocado_worktree_layout
    _patch_pins(monkeypatch, "0" * 40)
    cfg = UserConfig(workspaces_releases={"wrynose": str(lay.ws)})
    monkeypatch.setattr("bakar.commands._app.load_user_config", lambda *a, **k: cfg)

    def local_run(*_a, **_k):
        raise AssertionError("layers ran locally")

    monkeypatch.setattr("bakar.steps.kas_build.run_shell_capture", local_run)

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
    monkeypatch.setattr(sys, "argv", ["bakar", "layers", *args])
    return runner.invoke(app, ["layers", *args])


@pytest.mark.parametrize("verb", _VERBS)
def test_output_is_relayed_and_args_reach_the_host(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    host_run.outcome = avocado_dispatch.QueryOutcome(kind="ran", rc=0, stdout='{"layers": []}\n', stderr="note\n")

    result = _invoke(runner, monkeypatch, verb, str(host_run.kas_yaml), "--json", "--on", "pc2")

    assert result.exit_code == 0, result.output
    assert result.stdout == '{"layers": []}\n'
    assert result.stderr == "note\n"
    ((host, request),) = host_run.calls
    assert host == "pc2"
    assert request.local_args == ["layers", verb, str(host_run.kas_yaml), "--json", "--on", "pc2"]


@pytest.mark.parametrize("verb", _VERBS)
def test_host_status_is_the_exit_status(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    host_run.outcome = avocado_dispatch.QueryOutcome(kind="ran", rc=3, stderr="boom\n")

    result = _invoke(runner, monkeypatch, verb, str(host_run.kas_yaml), "--on", "pc2")

    assert result.exit_code == 3
    assert result.stderr == "boom\n"


@pytest.mark.parametrize("verb", _VERBS)
def test_host_status_of_one_passes_through_unchanged(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    host_run.outcome = avocado_dispatch.QueryOutcome(kind="ran", rc=1, stderr="bitbake -e failed (exit 1).\n")

    result = _invoke(runner, monkeypatch, verb, str(host_run.kas_yaml), "--on", "pc2")

    assert result.exit_code == 1
    assert result.stderr == "bitbake -e failed (exit 1).\n"


@pytest.mark.parametrize("verb", _VERBS)
def test_workspace_option_is_refused(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, verb: str
) -> None:
    result = _invoke(runner, monkeypatch, verb, str(host_run.kas_yaml), "--on", "pc2", "-w", str(tmp_path))

    assert result.exit_code == 2
    assert "-w cannot be combined with --on" in result.output
    assert host_run.calls == []


@pytest.mark.parametrize("verb", _VERBS)
def test_missing_kas_file_is_refused_with_the_usage(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    result = _invoke(runner, monkeypatch, verb, "--on", "pc2")

    assert result.exit_code == 2
    assert f"bakar layers {verb} KAS --on HOST" in " ".join(result.output.split())
    assert host_run.calls == []


@pytest.mark.parametrize("verb", _VERBS)
def test_non_meta_avocado_kas_file_is_refused(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, verb: str
) -> None:
    other = tmp_path / "other" / "byo.yml"
    other.parent.mkdir()
    other.write_text("header:\n  version: 16\n")

    result = _invoke(runner, monkeypatch, verb, str(other), "--on", "pc2")

    assert result.exit_code == 2
    assert "meta-avocado machine kas files only" in " ".join(result.output.split())
    assert host_run.calls == []


def test_bare_layers_on_is_still_refused_with_a_reason(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["bakar", "layers", "--on", "pc2"])
    rc = bakar.cli.main()
    captured = capsys.readouterr()
    text = " ".join((captured.out + captured.err).split())
    assert rc == 2, text
    assert "layers stays local" in text
    assert "No such option" not in text


@pytest.mark.parametrize("verb", _VERBS)
def test_local_run_leaves_no_run_directory_or_capture_file(runner: CliRunner, nxp_workspace: Path, verb: str) -> None:
    fake = make_fake_run_shell_capture([('MACHINE = "m"\n', 0)], [])

    with patch("bakar.steps.kas_build.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["layers", verb, "--manifest", "imx-6.6.52-2.2.0.xml", "--workspace", str(nxp_workspace)],
        )

    assert result.exit_code == 0, result.output
    runs = list(nxp_workspace.rglob("runs"))
    assert [d for r in runs for d in r.iterdir()] == []
    assert not list(nxp_workspace.rglob("layers_inspect.txt"))
    assert not list(nxp_workspace.rglob("layers_status_env.txt"))


@pytest.mark.parametrize("verb", _VERBS)
def test_a_failed_local_capture_shows_bitbakes_own_text(runner: CliRunner, nxp_workspace: Path, verb: str) -> None:
    # The capture file goes away with the ephemeral run directory, so the text must reach the terminal.
    fake = make_fake_run_shell_capture([("ERROR: bitbake boom\n", 1)], [])

    with patch("bakar.steps.kas_build.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["layers", verb, "--manifest", "imx-6.6.52-2.2.0.xml", "--workspace", str(nxp_workspace)],
        )

    assert "ERROR: bitbake boom" in result.output
    assert "failed (exit 1)" in result.output
    assert result.exit_code == 1


@pytest.mark.parametrize("verb", _VERBS)
def test_colon_joined_stack_reaches_the_host_as_typed(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    extra = host_run.kas_yaml.parent / "extra.yml"
    extra.write_text("header:\n  version: 16\n")
    typed = f"{host_run.kas_yaml}:{extra}"

    result = _invoke(runner, monkeypatch, verb, typed, "--on", "pc2")

    assert result.exit_code == 0, result.output
    ((_host, request),) = host_run.calls
    assert request.kas_arg == typed
    assert request.local_args == ["layers", verb, typed, "--on", "pc2"]


@pytest.mark.parametrize("verb", _VERBS)
def test_manifest_kas_file_reaches_the_host(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    result = _invoke(runner, monkeypatch, verb, "-f", str(host_run.kas_yaml), "--on", "pc2")

    assert result.exit_code == 0, result.output
    ((_host, request),) = host_run.calls
    assert request.kas_arg == str(host_run.kas_yaml)


@pytest.mark.parametrize("verb", _VERBS)
def test_refusal_names_the_subcommand_when_host_is_typed_first(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, verb: str
) -> None:
    other = tmp_path / "other" / "byo.yml"
    other.parent.mkdir()
    other.write_text("header:\n  version: 16\n")
    monkeypatch.setattr(sys, "argv", ["bakar", "--host", "layers", verb, str(other), "--on", "pc2"])

    result = runner.invoke(app, ["--host", "layers", verb, str(other), "--on", "pc2"])

    assert result.exit_code == 2
    assert f"layers {verb} --on supports meta-avocado machine kas files only" in " ".join(result.output.split())
    assert host_run.calls == []
