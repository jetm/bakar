"""``bakar diffsigs RECIPE TASK KAS --on HOST``: the diff is built on the host, never locally.

Same seam as the other delivered-query tests: ``dispatch_query`` is faked and the local
shell runner raises, so a local fallback cannot pass unnoticed. diffsigs prints
everything on stderr, so the relayed stderr carries the report. A local run also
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

_REPORT = "Root cause:\n  Dependency on variable FOO was changed\n"


@pytest.fixture
def host_run(meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch):
    """Configure routing, forbid a local run, and record what reaches ``dispatch_query``."""
    from bakar.user_config import UserConfig

    lay = meta_avocado_worktree_layout
    _patch_pins(monkeypatch, "0" * 40)
    cfg = UserConfig(workspaces_releases={"wrynose": str(lay.ws)})
    monkeypatch.setattr("bakar.commands._app.load_user_config", lambda *a, **k: cfg)

    def local_run(*_a, **_k):
        raise AssertionError("diffsigs ran locally")

    monkeypatch.setattr("bakar.commands.diffsigs.run_shell_capture", local_run)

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
    monkeypatch.setattr(sys, "argv", ["bakar", "diffsigs", *args])
    return runner.invoke(app, ["diffsigs", *args])


def test_diffsigs_is_not_in_the_refusal_table() -> None:
    assert "diffsigs" not in ON_REFUSALS


def test_report_arrives_on_stderr(runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch) -> None:
    host_run.outcome = avocado_dispatch.QueryOutcome(kind="ran", rc=0, stdout="", stderr=_REPORT)

    result = _invoke(runner, monkeypatch, "busybox", "do_compile", str(host_run.kas_yaml), "--on", "pc2")

    assert result.exit_code == 0, result.output
    assert result.stderr == _REPORT
    assert result.stdout == ""
    ((host, request),) = host_run.calls
    assert host == "pc2"
    assert request.local_args == ["diffsigs", "busybox", "do_compile", str(host_run.kas_yaml), "--on", "pc2"]
    assert request.kas_arg == str(host_run.kas_yaml)


def test_missing_sigdata_status_is_relayed_unchanged(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    msg = "Required sigdata for busybox:do_compile does not exist.\n"
    host_run.outcome = avocado_dispatch.QueryOutcome(kind="ran", rc=1, stderr=msg)

    result = _invoke(runner, monkeypatch, "busybox", "do_compile", str(host_run.kas_yaml), "--on", "pc2")

    assert result.exit_code == 1
    assert result.stderr == msg


def test_workspace_option_is_refused(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result = _invoke(
        runner, monkeypatch, "busybox", "do_compile", str(host_run.kas_yaml), "--on", "pc2", "-w", str(tmp_path)
    )

    assert result.exit_code == 2
    assert "-w cannot be combined with --on" in result.output
    assert host_run.calls == []


def test_missing_kas_file_is_refused(runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _invoke(runner, monkeypatch, "busybox", "do_compile", "--on", "pc2")

    assert result.exit_code == 2
    assert "needs a meta-avocado kas file" in result.output
    assert host_run.calls == []


def test_non_meta_avocado_kas_file_is_refused(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    other = tmp_path / "other" / "byo.yml"
    other.parent.mkdir()
    other.write_text("header:\n  version: 16\n")

    result = _invoke(runner, monkeypatch, "busybox", "do_compile", str(other), "--on", "pc2")

    assert result.exit_code == 2
    assert "meta-avocado machine kas files only" in " ".join(result.output.split())
    assert host_run.calls == []


def test_colon_stack_reaches_the_host_as_typed(runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch) -> None:
    extra = host_run.kas_yaml.parent / "extra.yml"
    extra.write_text("header:\n  version: 16\n")
    typed = f"{host_run.kas_yaml}:{extra}"

    result = _invoke(runner, monkeypatch, "busybox", "do_compile", typed, "--on", "pc2")

    assert result.exit_code == 0, result.output
    ((_host, request),) = host_run.calls
    assert request.local_args == ["diffsigs", "busybox", "do_compile", typed, "--on", "pc2"]
    assert request.kas_arg == typed


def test_manifest_kas_file_reaches_the_host_as_typed(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _invoke(runner, monkeypatch, "busybox", "do_compile", "-f", str(host_run.kas_yaml), "--on", "pc2")

    assert result.exit_code == 0, result.output
    ((_host, request),) = host_run.calls
    assert request.kas_arg == str(host_run.kas_yaml)


def test_non_meta_avocado_refusal_names_diffsigs_when_host_is_typed_first(
    runner: CliRunner, host_run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    other = tmp_path / "other" / "byo.yml"
    other.parent.mkdir()
    other.write_text("header:\n  version: 16\n")
    argv = ["--host", "diffsigs", "busybox", "do_compile", str(other), "--on", "pc2"]
    monkeypatch.setattr(sys, "argv", ["bakar", *argv])

    result = runner.invoke(app, argv)

    assert result.exit_code == 2
    assert "diffsigs --on supports meta-avocado machine kas files only" in " ".join(result.output.split())
    assert host_run.calls == []


def test_local_run_creates_no_run_directory(runner: CliRunner, nxp_workspace: Path) -> None:
    fake = make_fake_run_shell_capture([("", 0), ("Variable do_compile changed:\n", 0)], [])

    with patch("bakar.commands.diffsigs.run_shell_capture", fake):
        result = runner.invoke(
            app,
            [
                "diffsigs",
                "busybox",
                "do_compile",
                "--manifest",
                "imx-6.6.52-2.2.0.xml",
                "--workspace",
                str(nxp_workspace),
            ],
        )

    assert result.exit_code == 0, result.output
    runs = list(nxp_workspace.rglob("runs"))
    assert [d for r in runs for d in r.iterdir()] == []
