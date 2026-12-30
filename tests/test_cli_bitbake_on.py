"""``bakar bitbake --on HOST``: only ``--task listtasks`` reaches the host, through the query mode."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from bakar.cli import app
from bakar.steps import avocado_dispatch as ad
from bakar.steps import kas_pins

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner as _CliRunner

pytestmark = pytest.mark.unit

ON = "pc2"
KAS = "kas/machine/m.yml"


@pytest.fixture(autouse=True)
def _stub_doctor_checks():
    with patch("bakar.commands._doctor_gate.run_all", return_value=[]):
        yield


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Records every request sent to the host and answers with a canned outcome."""
    sent: list[Any] = []
    outcome = {"value": ad.QueryOutcome(kind="ran", rc=0, stdout="Tasks for busybox:\n  do_fetch\n")}

    def fake_query(host: str, request: Any, **_kw: Any) -> ad.QueryOutcome:
        sent.append((host, request))
        return outcome["value"]

    monkeypatch.setattr(ad, "dispatch_query", fake_query)
    sent.append(outcome)
    return sent


def _setup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, lay: Any) -> None:
    from bakar.user_config import UserConfig

    cfg = UserConfig(workspaces_template=str(tmp_path / "absent-{release}"))
    monkeypatch.setattr("bakar.commands._app.load_user_config", lambda *a, **k: cfg)
    monkeypatch.setattr(kas_pins, "probe_pins", lambda _yaml, _checkout: ("wrynose", {}))
    monkeypatch.chdir(lay.worktree)


def _invoke(runner: _CliRunner, monkeypatch: pytest.MonkeyPatch, *args: str):
    argv = ["bitbake", *args]
    monkeypatch.setattr(sys, "argv", ["bakar", *argv])
    return runner.invoke(app, argv)


def _sent(host: list[Any]) -> list[Any]:
    return [entry for entry in host if isinstance(entry, tuple)]


def test_listtasks_on_prints_the_hosts_task_names_and_runs_nothing_locally(
    runner: _CliRunner,
    meta_avocado_worktree_layout: Any,
    host: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _setup(monkeypatch, tmp_path, meta_avocado_worktree_layout)
    with (
        patch("bakar.commands.bitbake.run_shell_capture") as capture,
        patch("bakar.commands.bitbake.run_shell_live") as live,
    ):
        result = _invoke(runner, monkeypatch, "busybox", KAS, "--task", "listtasks", "--on", ON)

    assert result.exit_code == 0, result.output
    assert "do_fetch" in result.output
    assert capture.call_count == 0
    assert live.call_count == 0
    sent = _sent(host)
    assert len(sent) == 1
    assert sent[0][0] == ON
    assert sent[0][1].local_args == ["bitbake", "busybox", KAS, "--task", "listtasks", "--on", ON]


@pytest.mark.parametrize(
    "extra",
    [
        ["--task", "cleansstate"],
        ["--task", "devshell"],
        ["--task", "compile"],
        [],
        ["--task", "listtasks", "--detach"],
        ["--task", "listtasks", "-w", "/tmp"],
    ],
)
def test_every_other_form_exits_2_before_anything_is_sent(  # noqa: PLR0913
    runner: _CliRunner,
    meta_avocado_worktree_layout: Any,
    host: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    extra: list[str],
) -> None:
    _setup(monkeypatch, tmp_path, meta_avocado_worktree_layout)
    probes: list[Any] = []
    monkeypatch.setattr(kas_pins, "probe_pins", lambda *a: probes.append(a))

    result = _invoke(runner, monkeypatch, "busybox", KAS, *extra, "--on", ON)

    assert result.exit_code == 2, result.output
    assert _sent(host) == []
    assert probes == []
    if "--task" in extra and extra[1] != "listtasks":
        assert extra[1] in result.output
        assert f"bakar build --on {ON}" in result.output


@pytest.mark.parametrize("target", ["avocado-distro:do_cleansstate", "mc:x:avocado-distro:do_build"])
def test_a_task_target_exits_2_before_anything_is_sent(  # noqa: PLR0913
    runner: _CliRunner,
    meta_avocado_worktree_layout: Any,
    host: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    target: str,
) -> None:
    _setup(monkeypatch, tmp_path, meta_avocado_worktree_layout)

    result = _invoke(runner, monkeypatch, target, KAS, "--task", "listtasks", "--on", ON)

    assert result.exit_code == 2, result.output
    assert target in result.output
    assert "listtasks" in result.output
    assert _sent(host) == []


@pytest.mark.parametrize("target", ["busybox", "mc:x:busybox"])
def test_a_plain_or_multiconfig_recipe_still_goes_through(  # noqa: PLR0913
    runner: _CliRunner,
    meta_avocado_worktree_layout: Any,
    host: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    target: str,
) -> None:
    _setup(monkeypatch, tmp_path, meta_avocado_worktree_layout)

    result = _invoke(runner, monkeypatch, target, KAS, "--task", "listtasks", "--on", ON)

    assert result.exit_code == 0, result.output
    assert len(_sent(host)) == 1


def test_a_non_meta_avocado_kas_file_exits_2(
    runner: _CliRunner, host: list[Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    yml = tmp_path / "my.yml"
    yml.write_text("header:\n  version: 14\n")
    monkeypatch.chdir(tmp_path)

    result = _invoke(runner, monkeypatch, "busybox", str(yml), "--task", "listtasks", "--on", ON)

    assert result.exit_code == 2, result.output
    assert "meta-avocado" in result.output
    assert _sent(host) == []


def test_listtasks_on_without_a_kas_file_exits_2(
    runner: _CliRunner, host: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _invoke(runner, monkeypatch, "busybox", "--task", "listtasks", "--on", ON)

    assert result.exit_code == 2, result.output
    assert _sent(host) == []


@pytest.mark.parametrize(
    ("outcome", "expected_rc", "needle"),
    [
        (ad.QueryOutcome(kind="ran", rc=3, stdout="", stderr="boom\n"), 3, "boom"),
        (ad.QueryOutcome(kind="refused", rc=1), 1, ""),
        (ad.QueryOutcome(kind="preflight", rc=2), 2, ""),
        (ad.QueryOutcome(kind="transport", rc=255), 2, ON),
        (ad.QueryOutcome(kind="timeout", rc=-9), 2, "900 s"),
    ],
)
def test_outcome_kinds_map_to_exit_codes(  # noqa: PLR0913
    runner: _CliRunner,
    meta_avocado_worktree_layout: Any,
    host: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    outcome: ad.QueryOutcome,
    expected_rc: int,
    needle: str,
) -> None:
    _setup(monkeypatch, tmp_path, meta_avocado_worktree_layout)
    next(e for e in host if isinstance(e, dict))["value"] = outcome

    result = _invoke(runner, monkeypatch, "busybox", KAS, "--task", "listtasks", "--on", ON)

    assert result.exit_code == expected_rc, result.output
    assert needle in result.output


def test_local_listtasks_leaves_no_run_directory(
    runner: _CliRunner, nxp_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_capture(ctx, command, capture):
        capture.stdout_path.write_text("do_fetch   Fetch\n")
        return 0

    with patch("bakar.commands.bitbake.run_shell_capture", fake_capture):
        result = runner.invoke(
            app,
            [
                "bitbake",
                "busybox",
                "--task",
                "listtasks",
                "--manifest",
                "imx-6.6.52-2.2.0.xml",
                "--workspace",
                str(nxp_workspace),
            ],
        )

    assert result.exit_code == 0, result.output
    assert "do_fetch" in result.output
    assert list(nxp_workspace.rglob("runs/*")) == []


def test_listtasks_on_takes_the_kas_file_typed_through_f(
    runner: _CliRunner,
    meta_avocado_worktree_layout: Any,
    host: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _setup(monkeypatch, tmp_path, meta_avocado_worktree_layout)

    result = _invoke(runner, monkeypatch, "busybox", "-f", KAS, "--task", "listtasks", "--on", ON)

    assert result.exit_code == 0, result.output
    sent = _sent(host)
    assert len(sent) == 1
    assert sent[0][0] == ON
    assert sent[0][1].kas_arg == KAS


def test_a_non_listtasks_task_names_the_alternative_with_on_typed_first(
    runner: _CliRunner,
    meta_avocado_worktree_layout: Any,
    host: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _setup(monkeypatch, tmp_path, meta_avocado_worktree_layout)

    result = _invoke(runner, monkeypatch, "--on", ON, "busybox", "-f", KAS, "--task", "compile")

    assert result.exit_code == 2, result.output
    assert f"bakar build --on {ON}" in result.output
    assert _sent(host) == []
