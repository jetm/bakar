"""Bracketed text in the sync and stress-parse output must survive Rich markup.

The family tag in the banners and the fork-race signature pattern in the
stress-parse failure lines are bracketed; unescaped, Rich reads them as tags
and drops them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest

from bakar.cli import app
from bakar.commands import app as commands_app
from bakar.fork_race_signatures import FORK_RACE_SIGNATURES
from bakar.workspace import WorkspaceState

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner

pytestmark = pytest.mark.unit


def _squash(text: str) -> str:
    """Drop all whitespace so Rich line wrapping cannot split an assertion."""
    return "".join(text.split())


@pytest.fixture(autouse=True)
def _stub_doctor_checks():
    with patch("bakar.commands._helpers.run_all", return_value=[]):
        yield


def _summary(signatures: list[dict]) -> dict:
    return {
        "bsp_family": "nxp",
        "manifest": "imx-6.6.52-2.2.2.xml",
        "machine": "imx95-var-dart",
        "image": "core-image-minimal",
        "target": "world",
        "runs": 1,
        "passed": 0,
        "failed": 1,
        "elapsed_seconds": [1.0],
        "exit_codes": [1],
        "cache_cleared_pre_iter": [False],
        "runtime_cleared_pre_iter": [False],
        "override": {"state": "active", "branch": "b", "sha": "s", "upstream_version": "1", "bsp_version": "1"},
        "env": {},
        "failure_signatures": signatures,
    }


def _stress_invoke(runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, summary: dict):
    (tmp_path / ".bakar.toml").write_text("")
    monkeypatch.chdir(tmp_path)
    with (
        patch("bakar.commands.stress_parse.step_override.apply", return_value=None),
        patch("bakar.commands.stress_parse.step_kas.regenerate_yaml", return_value=None),
        patch("bakar.commands.stress_parse.step_stress_parse.run", return_value=summary),
    ):
        return runner.invoke(app, ["stress-parse", "--runs", "1", "--manifest", "imx-6.6.52-2.2.2.xml"])


def test_stress_parse_banner_carries_family_tag(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _stress_invoke(runner, tmp_path, monkeypatch, _summary([]))
    assert "bakar stress-parse [nxp] " in result.output, result.output


def test_stress_parse_prints_every_fork_race_signature_pattern(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patterns = [p.pattern for p in FORK_RACE_SIGNATURES]
    sigs = [{"run": 1, "pattern": pat, "match": "matched line"} for pat in patterns[:10]]
    result = _stress_invoke(runner, tmp_path, monkeypatch, _summary(sigs))
    assert result.exit_code == 1, result.output
    out = _squash(result.output)
    for pat in patterns:
        assert _squash(f"[{pat}]") in out, pat


def test_sync_banner_carries_family_tag(
    runner: CliRunner, fake_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(fake_workspace)
    state = WorkspaceState(
        bsp_family="nxp",
        repo_initialized=False,
        sources_populated=False,
        build_dir_exists=False,
        bblayers_present=True,
        kas_yaml_present=False,
        forks_linux_imx=False,
        cache_dirs_ok=True,
        repo_manifest_include=None,
        repo_manifests_branch=None,
        requested_manifest="",
        requested_branch="",
        sha_drift=(),
    )
    monkeypatch.setattr("bakar.commands.sync.detect", lambda cfg: state)
    completed = MagicMock(returncode=0, stdout="", stderr="")
    with patch("bakar.steps.repo.subprocess.run", return_value=completed):
        result = runner.invoke(commands_app, ["sync", "--manifest", "imx-6.6.52-2.2.2.xml"])
    assert result.exit_code == 0, result.output
    assert "bakar sync [nxp] manifest=" in result.output, result.output
