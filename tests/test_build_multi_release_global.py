"""The multi-release fan-out resolves its config for every release.

Every other multi-release test replaces ``_run_single_preset_release``
outright, so nothing pinned that it resolves its config through
``resolve_global_config``. These tests run the real per-release path and stub
only the kas build runner, recording the BuildConfig each release receives.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

import bakar.steps.kas_build as step_kas
from bakar.cli import app
from bakar.kas_errors import KasConfigError
from tests.test_cli_build import (
    _make_multi_release_bbsetup_preset,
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
    with patch("bakar.commands._helpers.run_all", return_value=[]):
        yield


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
