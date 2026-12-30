"""CLI wiring tests for ``bakar build --feed-recipe`` (spec feed-ready-build).

A refused combination exits 2 before any workspace resolution or dispatch; an
``--on`` build forwards the option to the remote copy of bakar; a local build
reaches ``_run_byo_build`` narrowed to ``avocado-distro`` with the generated
overlay, and ``--dry-run`` neither probes nor writes the overlay.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

import pytest

from bakar.cli import app
from bakar.commands import _build_dispatch
from bakar.commands import build as build_cmd
from bakar.feed import ready as feed_ready
from bakar.steps import avocado_dispatch
from bakar.steps import remote_dispatch as rd

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner as _CliRunner

pytestmark = pytest.mark.unit

HOST = "pc2"
MC_RECIPE = "mc:jetson-l4t:linux-noble-nvidia-tegra"


@pytest.fixture(autouse=True)
def _stub_doctor_checks():
    from unittest.mock import patch

    with patch("bakar.commands._doctor_gate.run_all", return_value=[]):
        yield


@pytest.fixture(autouse=True)
def _clean_bakar_kas_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    for key in list(os.environ):
        if key.startswith(("BAKAR_", "KAS_")):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".bakar.toml").write_text("")
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def avocado_yaml(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A kas file the build command treats as a meta-avocado entry."""
    yaml_path = workspace / "my.yml"
    yaml_path.write_text("header:\n  version: 14\nmachine: qemux86-64\n")
    monkeypatch.setattr(build_cmd, "is_meta_avocado_yaml", lambda _p: True)
    return yaml_path


class _Calls:
    """Records every call to the entry points a refusal must never reach."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def hook(self, name: str):
        def fake(*_a, **_k) -> int:
            self.calls.append(name)
            return 0

        return fake


@pytest.fixture
def tripwires(monkeypatch: pytest.MonkeyPatch) -> _Calls:
    calls = _Calls()
    monkeypatch.setattr(build_cmd, "_resolve_workspace", calls.hook("_resolve_workspace"))
    monkeypatch.setattr(_build_dispatch, "_dispatch_meta_avocado", calls.hook("_dispatch_meta_avocado"))
    monkeypatch.setattr(_build_dispatch, "_dispatch_layer", calls.hook("_dispatch_layer"))
    monkeypatch.setattr(avocado_dispatch, "dispatch_avocado_build", calls.hook("dispatch_avocado_build"))
    monkeypatch.setattr(rd, "dispatch_remote_build", calls.hook("dispatch_remote_build"))
    return calls


def _flat(text: str) -> str:
    return " ".join(text.split())


# ---------------------------------------------------------------------------
# Refused combinations exit 2 before any workspace or dispatch work.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "env", "named"),
    [
        (("--feed",), {}, "--feed"),
        (("--cve",), {}, "--cve"),
        (("--sbom",), {}, "--sbom"),
        (("-t", "busybox"), {}, "--target"),
        (("--image", "core-image-minimal"), {}, "--image"),
        (("--dry-run-script", "-"), {}, "--dry-run-script"),
        ((), {"KAS_TASK": "cleanall"}, "KAS_TASK=cleanall"),
    ],
    ids=["feed", "cve", "sbom", "target", "image", "dry-run-script", "kas-task"],
)
def test_refused_combination_exits_2_before_any_work(  # noqa: PLR0913 - pytest fixtures plus the parameters
    runner: _CliRunner,
    avocado_yaml: Path,
    tripwires: _Calls,
    monkeypatch: pytest.MonkeyPatch,
    args: tuple[str, ...],
    env: dict[str, str],
    named: str,
) -> None:
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    result = runner.invoke(app, ["build", str(avocado_yaml), "--feed-recipe", "htop", *args])

    assert result.exit_code == 2, result.output
    assert f"--feed-recipe cannot be used with {named}" in _flat(result.output)
    assert tripwires.calls == []


def test_nxp_manifest_is_refused(runner: _CliRunner, workspace: Path, tripwires: _Calls) -> None:
    result = runner.invoke(
        app, ["build", "-f", "imx-6.12.49-2.2.0.xml", "-m", "imx95-var-dart", "--feed-recipe", "htop"]
    )

    assert result.exit_code == 2, result.output
    assert "needs a meta-avocado kas file" in _flat(result.output)
    assert tripwires.calls == []


def test_non_avocado_kas_file_is_refused(runner: _CliRunner, workspace: Path, tripwires: _Calls) -> None:
    generic = workspace / "generic.yml"
    generic.write_text("header:\n  version: 14\nmachine: qemux86-64\n")

    result = runner.invoke(app, ["build", str(generic), "--feed-recipe", "htop"])

    assert result.exit_code == 2, result.output
    assert "needs a meta-avocado kas file" in _flat(result.output)
    assert tripwires.calls == []


def test_malformed_multiconfig_name_exits_2(runner: _CliRunner, avocado_yaml: Path, tripwires: _Calls) -> None:
    result = runner.invoke(app, ["build", str(avocado_yaml), "--feed-recipe", "mc:jetson-l4t:"])

    assert result.exit_code == 2, result.output
    assert "mc:<multiconfig>:<recipe>" in _flat(result.output)
    assert tripwires.calls == []


# ---------------------------------------------------------------------------
# --on: --feed still conflicts; the option rides to the remote copy of bakar.
# ---------------------------------------------------------------------------


def test_on_with_feed_exits_2_before_dispatch(
    runner: _CliRunner, avocado_yaml: Path, tripwires: _Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv = ["build", str(avocado_yaml), "--feed-recipe", "htop", "--feed", "--on", HOST]
    monkeypatch.setattr(sys, "argv", ["bakar", *argv])

    result = runner.invoke(app, argv)

    assert result.exit_code == 2, result.output
    assert tripwires.calls == []


def test_on_forwards_the_option_to_the_avocado_dispatch(
    runner: _CliRunner, avocado_yaml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple] = []

    def fake_meta(host: str, **kwargs) -> int:
        seen.append((host, kwargs))
        return 0

    monkeypatch.setattr(_build_dispatch, "_dispatch_meta_avocado", fake_meta)
    argv = ["build", str(avocado_yaml), "--feed-recipe", MC_RECIPE, "--on", HOST, "--yes"]
    monkeypatch.setattr(sys, "argv", ["bakar", *argv])

    result = runner.invoke(app, argv)

    assert result.exit_code == 0, result.output
    assert len(seen) == 1
    host, kwargs = seen[0]
    assert host == HOST
    assert kwargs["kas_arg"] == str(avocado_yaml)


def test_on_reaches_dispatch_avocado_build_with_the_option_in_local_args(
    runner: _CliRunner,
    meta_avocado_worktree_layout,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from bakar.steps import kas_pins
    from bakar.user_config import UserConfig

    lay = meta_avocado_worktree_layout
    cfg = UserConfig(workspaces_template=str(tmp_path / "absent-{release}"))
    monkeypatch.setattr("bakar.commands._app.load_user_config", lambda *a, **k: cfg)
    monkeypatch.setattr(kas_pins, "probe_pins", lambda _y, _c: ("wrynose", {}))
    calls: list[tuple] = []

    def fake(*args, **kwargs) -> int:
        calls.append(args)
        return 0

    monkeypatch.setattr(avocado_dispatch, "dispatch_avocado_build", fake)
    monkeypatch.chdir(lay.worktree)
    argv = ["build", "kas/machine/m.yml", "--feed-recipe", MC_RECIPE, "--on", HOST, "--yes"]
    monkeypatch.setattr(sys, "argv", ["bakar", *argv])

    result = runner.invoke(app, argv)

    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    request = calls[0][1]
    assert request.local_args == argv
    assert "--feed-recipe" in request.local_args
    assert MC_RECIPE in request.local_args


# ---------------------------------------------------------------------------
# Local build: narrowed to avocado-distro with the generated overlay.
# ---------------------------------------------------------------------------


@pytest.fixture
def byo_calls(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []
    monkeypatch.setattr(build_cmd, "_run_byo_build", lambda cfg, log, ctx: calls.append((cfg, ctx)))
    return calls


def test_local_build_reaches_byo_with_target_selection_and_overlay(
    runner: _CliRunner, avocado_yaml: Path, byo_calls: list
) -> None:
    result = runner.invoke(app, ["build", str(avocado_yaml), "--feed-recipe", "htop"])

    assert result.exit_code == 0, result.output
    assert len(byo_calls) == 1
    _cfg, ctx = byo_calls[0]
    assert ctx.target == "avocado-distro"
    assert ctx.feed_selection is not None
    assert ctx.feed_selection.names == ("htop",)
    assert ctx.extra_overlays[-1].name.startswith("avocado-feed-ready-")
    assert ctx.extra_overlays[-1].is_file()


def test_build_without_the_option_never_selects(
    runner: _CliRunner, avocado_yaml: Path, byo_calls: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a, **_k):
        raise AssertionError("select must not run without --feed-recipe")

    monkeypatch.setattr(feed_ready, "select", boom)

    result = runner.invoke(app, ["build", str(avocado_yaml)])

    assert result.exit_code == 0, result.output
    _cfg, ctx = byo_calls[0]
    assert ctx.feed_selection is None
    assert ctx.target != "avocado-distro"


def _invoke_dry_run(runner: _CliRunner, avocado_yaml: Path, monkeypatch: pytest.MonkeyPatch):
    from bakar.commands import _build_flavors, _feed_ready_build

    def boom(*_a, **_k):
        raise AssertionError("--dry-run must not probe the narrowing")

    monkeypatch.setattr(_feed_ready_build, "verify_narrowing", boom)
    monkeypatch.setattr(_build_flavors, "verify_narrowing", boom)
    return runner.invoke(app, ["build", str(avocado_yaml), "--feed-recipe", "htop", "--dry-run"])


def test_dry_run_previews_the_target_without_probe_or_overlay_file(
    runner: _CliRunner, avocado_yaml: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _invoke_dry_run(runner, avocado_yaml, monkeypatch)

    assert result.exit_code == 0, result.output
    assert "--target avocado-distro" in result.output
    assert list(workspace.rglob("avocado-feed-ready-*.yml")) == []


def test_dry_run_preview_names_the_overlay(
    runner: _CliRunner, avocado_yaml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _invoke_dry_run(runner, avocado_yaml, monkeypatch)

    assert result.exit_code == 0, result.output
    assert "avocado-feed-ready-" in result.output
