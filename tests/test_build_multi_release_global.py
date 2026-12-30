"""The multi-release fan-out resolves its config for every release.

Every other multi-release test replaces ``_run_single_preset_release``
outright, so nothing pinned that it resolves its config through
``resolve_global_config``. These tests run the real per-release path and stub
only the kas build runner, recording the BuildConfig each release receives.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest

import bakar.steps.kas_build as step_kas
from bakar.bsp_model import get_model
from bakar.cli import app
from bakar.kas_errors import KasConfigError
from tests.test_cli_build import (
    _make_multi_release_bbsetup_preset,
    _make_multi_release_nxp_preset,
    _stub_preset_loader,
    _stub_user_config_loader,
)

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _hermetic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate HOME, run from a bakar workspace and skip the real doctor checks."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    ws = tmp_path / "ws"
    (ws / "nxp").mkdir(parents=True)
    (ws / ".bakar.toml").write_text("")
    monkeypatch.chdir(ws)
    # Not ``patch``: it exits before ``monkeypatch`` undoes, so a test that re-stubs ``run_all``
    # through ``monkeypatch`` would put the mock back for every later test in the process.
    monkeypatch.setattr("bakar.commands._doctor_gate.run_all", lambda *_a, **_kw: [])


def _built_cfgs(runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, argv: list[str]) -> list[Any]:
    _stub_user_config_loader(monkeypatch, hashserv=False)
    _stub_preset_loader(monkeypatch, [_make_multi_release_bbsetup_preset(tmp_path)])
    seen: list[Any] = []

    def fake_run_build(ctx: Any, **kwargs: Any) -> int:
        seen.append(ctx.cfg)
        return 0

    monkeypatch.setattr(step_kas, "run_build", fake_run_build)

    result = runner.invoke(app, [*argv, "build", "--preset", "avocado-all-machines"])

    assert result.exit_code == 0, result.output
    assert len(seen) == 2, "expected one kas build per release"
    return seen


def test_multi_release_kas_config_error_is_printed_like_other_commands(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stub_user_config_loader(monkeypatch, hashserv=False)
    _stub_preset_loader(monkeypatch, [_make_multi_release_bbsetup_preset(tmp_path)])
    monkeypatch.setenv("COLUMNS", "80")
    long_line = 'Branch "scarthgap" in repository "[meta]:bug:" does not contain commit "' + "0123456789" * 10 + '"'
    calls: list[Any] = []

    def fake_run_build(ctx: Any, **kwargs: Any) -> int:
        calls.append(ctx.cfg)
        if len(calls) == 1:
            raise KasConfigError(f"kas dump failed:\n\x1b[31m{long_line}\x1b[0m")
        return 0

    monkeypatch.setattr(step_kas, "run_build", fake_run_build)

    result = runner.invoke(app, ["build", "--preset", "avocado-all-machines"])

    assert result.exit_code == 1, result.output
    assert len(calls) == 2, "the release after the failed one still runs"
    assert f"release 0 failed: kas dump failed:\n{long_line}\n" in result.stderr
    assert "unexpected error" not in result.stderr


def test_multi_release_runs_one_build_per_release(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert len(_built_cfgs(runner, monkeypatch, tmp_path, [])) == 2


@pytest.mark.parametrize(("flags", "skip_sync"), [([], False), (["--skip-sync"], True)])
def test_multi_release_skip_sync_reaches_sync_step_and_doctor(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch, flags: list[str], skip_sync: bool
) -> None:
    """A manifest preset, since a kas file release never runs the sync step at all."""
    _stub_user_config_loader(monkeypatch, hashserv=False)
    _stub_preset_loader(monkeypatch, [_make_multi_release_nxp_preset()])
    synced: list[Any] = []
    doctored: list[bool] = []
    built: list[Any] = []
    bsp = replace(
        get_model("nxp"),
        sync_step=lambda cfg, log, **kwargs: synced.append(cfg),
        setup_env_step=lambda cfg, log: None,
    )

    def fake_run_all(cfg: Any, *args: Any, **kwargs: Any) -> list[Any]:
        doctored.append(cfg.skip_sync)
        return []

    def fake_run_build(ctx: Any, **kwargs: Any) -> int:
        built.append(ctx.cfg)
        return 0

    monkeypatch.setattr("bakar.commands._build_flavors._dispatch_bsp", lambda manifest: ("nxp", bsp))
    monkeypatch.setattr("bakar.commands._doctor_gate.run_all", fake_run_all)
    monkeypatch.setattr("bakar.steps.bitbake_override.apply", lambda cfg, log: None)
    monkeypatch.setattr("bakar.steps.kas_yaml.regenerate_yaml", lambda cfg, log, **kwargs: None)
    monkeypatch.setattr(step_kas, "run_build", fake_run_build)

    result = runner.invoke(app, ["build", "--preset", "imx8mp-all-releases", *flags])

    assert result.exit_code == 0, result.output
    assert len(built) == 2, "expected one kas build per release"
    assert doctored == [skip_sync, skip_sync]
    assert len(synced) == (0 if skip_sync else 2)
