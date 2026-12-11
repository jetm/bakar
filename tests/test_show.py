"""Tests for the ``bakar show`` command.

Drives the command through the Typer ``CliRunner``, monkeypatching
``collect_layer_hashes``, ``discover_source_repos``, and ``bakar.commands._overlays._tuning_extra_overlays``
so no real git work or filesystem access happens.

Importing ``bakar.commands.show`` registers the command on the shared ``app``
(cli.py task 7.1 wires it; this module does the same import to make the test
self-contained).
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

import bakar.commands.show as show_module
from bakar.cli import app
from bakar.layers import LayerHash

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner as _CliRunner

pytestmark = pytest.mark.unit


@pytest.fixture
def nxp_workspace(tmp_path: Path) -> Path:
    """A minimal NXP workspace with a ``.bakar.toml`` marker."""
    (tmp_path / ".bakar.toml").write_text("")
    (tmp_path / "nxp").mkdir()
    return tmp_path


@pytest.fixture
def sample_layer_hashes() -> list[LayerHash]:
    return [
        LayerHash(repo="meta-imx", short_hash="abc1234", branch="scarthgap"),
        LayerHash(repo="poky", short_hash="def5678", branch="scarthgap"),
    ]


@pytest.fixture
def sample_sources(tmp_path: Path) -> list[tuple[str, Path]]:
    return [
        ("meta-imx", tmp_path / "nxp" / "sources" / "meta-imx"),
        ("poky", tmp_path / "nxp" / "sources" / "poky"),
    ]


# ---------------------------------------------------------------------------
# Text output
# ---------------------------------------------------------------------------


def test_show_text_sections_present(
    runner: _CliRunner,
    nxp_workspace: Path,
    sample_layer_hashes: list[LayerHash],
    sample_sources: list[tuple[str, Path]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Text output contains all five section headers."""
    monkeypatch.setattr(show_module, "collect_layer_hashes", lambda cfg: sample_layer_hashes)
    monkeypatch.setattr(show_module, "discover_source_repos", lambda cfg: sample_sources)
    monkeypatch.setattr("bakar.commands._overlays._tuning_extra_overlays", lambda cfg: [])

    result = runner.invoke(app, ["show", "--workspace", str(nxp_workspace)])

    assert result.exit_code == 0, result.output
    assert "Config:" in result.output
    assert "Overlays:" in result.output
    assert "Layers:" in result.output
    assert "Sources:" in result.output
    assert "Command:" in result.output


def test_show_text_config_fields(
    runner: _CliRunner,
    nxp_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Config section contains machine, distro, image, bsp_family."""
    monkeypatch.setattr(show_module, "collect_layer_hashes", lambda cfg: [])
    monkeypatch.setattr(show_module, "discover_source_repos", lambda cfg: [])
    monkeypatch.setattr("bakar.commands._overlays._tuning_extra_overlays", lambda cfg: [])

    result = runner.invoke(app, ["show", "--workspace", str(nxp_workspace)])

    assert result.exit_code == 0, result.output
    assert "machine:" in result.output
    assert "distro:" in result.output
    assert "image:" in result.output
    assert "bsp_family:" in result.output


def test_show_text_layer_rows(
    runner: _CliRunner,
    nxp_workspace: Path,
    sample_layer_hashes: list[LayerHash],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Layers section shows each layer's repo name and short hash."""
    monkeypatch.setattr(show_module, "collect_layer_hashes", lambda cfg: sample_layer_hashes)
    monkeypatch.setattr(show_module, "discover_source_repos", lambda cfg: [])
    monkeypatch.setattr("bakar.commands._overlays._tuning_extra_overlays", lambda cfg: [])

    result = runner.invoke(app, ["show", "--workspace", str(nxp_workspace)])

    assert result.exit_code == 0, result.output
    assert "meta-imx" in result.output
    assert "abc1234" in result.output
    assert "poky" in result.output
    assert "def5678" in result.output


def test_show_text_sources_rows(
    runner: _CliRunner,
    nxp_workspace: Path,
    sample_sources: list[tuple[str, Path]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sources section shows each source repo name."""
    monkeypatch.setattr(show_module, "collect_layer_hashes", lambda cfg: [])
    monkeypatch.setattr(show_module, "discover_source_repos", lambda cfg: sample_sources)
    monkeypatch.setattr("bakar.commands._overlays._tuning_extra_overlays", lambda cfg: [])

    result = runner.invoke(app, ["show", "--workspace", str(nxp_workspace)])

    assert result.exit_code == 0, result.output
    assert "meta-imx" in result.output
    assert "poky" in result.output


def test_show_empty_workspace_exits_0(
    runner: _CliRunner,
    nxp_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An un-built workspace (no layers, no sources) still exits 0."""
    monkeypatch.setattr(show_module, "collect_layer_hashes", lambda cfg: [])
    monkeypatch.setattr(show_module, "discover_source_repos", lambda cfg: [])
    monkeypatch.setattr("bakar.commands._overlays._tuning_extra_overlays", lambda cfg: [])

    result = runner.invoke(app, ["show", "--workspace", str(nxp_workspace)])

    assert result.exit_code == 0, result.output
    # Config section still present
    assert "Config:" in result.output
    # Command section still present
    assert "Command:" in result.output


# ---------------------------------------------------------------------------
# JSON output
# ---------------------------------------------------------------------------


def test_show_json_valid_and_keys_present(
    runner: _CliRunner,
    nxp_workspace: Path,
    sample_layer_hashes: list[LayerHash],
    sample_sources: list[tuple[str, Path]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--json`` output parses as JSON and carries the required top-level keys."""
    monkeypatch.setattr(show_module, "collect_layer_hashes", lambda cfg: sample_layer_hashes)
    monkeypatch.setattr(show_module, "discover_source_repos", lambda cfg: sample_sources)
    monkeypatch.setattr("bakar.commands._overlays._tuning_extra_overlays", lambda cfg: [])

    result = runner.invoke(app, ["show", "--workspace", str(nxp_workspace), "--json"])

    assert result.exit_code == 0, result.output
    doc = json.loads(result.output)
    assert "config" in doc
    assert "overlays" in doc
    assert "layers" in doc
    assert "sources" in doc
    assert "command" in doc


def test_show_json_config_subkeys(
    runner: _CliRunner,
    nxp_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``config`` key in JSON output contains the expected subkeys."""
    monkeypatch.setattr(show_module, "collect_layer_hashes", lambda cfg: [])
    monkeypatch.setattr(show_module, "discover_source_repos", lambda cfg: [])
    monkeypatch.setattr("bakar.commands._overlays._tuning_extra_overlays", lambda cfg: [])

    result = runner.invoke(app, ["show", "--workspace", str(nxp_workspace), "--json"])

    assert result.exit_code == 0, result.output
    doc = json.loads(result.output)
    cfg = doc["config"]
    assert "machine" in cfg
    assert "distro" in cfg
    assert "image" in cfg
    assert "bsp_family" in cfg
    assert "kas_container_image" not in cfg


def test_show_json_layers_populated(
    runner: _CliRunner,
    nxp_workspace: Path,
    sample_layer_hashes: list[LayerHash],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``layers`` JSON key lists all layer entries when present."""
    monkeypatch.setattr(show_module, "collect_layer_hashes", lambda cfg: sample_layer_hashes)
    monkeypatch.setattr(show_module, "discover_source_repos", lambda cfg: [])
    monkeypatch.setattr("bakar.commands._overlays._tuning_extra_overlays", lambda cfg: [])

    result = runner.invoke(app, ["show", "--workspace", str(nxp_workspace), "--json"])

    assert result.exit_code == 0, result.output
    doc = json.loads(result.output)
    assert len(doc["layers"]) == 2
    repos = [entry["repo"] for entry in doc["layers"]]
    assert "meta-imx" in repos
    assert "poky" in repos


def test_show_json_command_is_string(
    runner: _CliRunner,
    nxp_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``command`` JSON key is a non-empty string."""
    monkeypatch.setattr(show_module, "collect_layer_hashes", lambda cfg: [])
    monkeypatch.setattr(show_module, "discover_source_repos", lambda cfg: [])
    monkeypatch.setattr("bakar.commands._overlays._tuning_extra_overlays", lambda cfg: [])

    result = runner.invoke(app, ["show", "--workspace", str(nxp_workspace), "--json"])

    assert result.exit_code == 0, result.output
    doc = json.loads(result.output)
    assert isinstance(doc["command"], str)
    assert len(doc["command"]) > 0


# ---------------------------------------------------------------------------
# Markdown format
# ---------------------------------------------------------------------------


def test_show_format_md_section_headings(
    runner: _CliRunner,
    nxp_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--format md`` uses ``## Heading`` style for each section."""
    monkeypatch.setattr(show_module, "collect_layer_hashes", lambda cfg: [])
    monkeypatch.setattr(show_module, "discover_source_repos", lambda cfg: [])
    monkeypatch.setattr("bakar.commands._overlays._tuning_extra_overlays", lambda cfg: [])

    result = runner.invoke(app, ["show", "--workspace", str(nxp_workspace), "--format", "md"])

    assert result.exit_code == 0, result.output
    assert "## Config" in result.output
    assert "## Overlays" in result.output
    assert "## Layers" in result.output
    assert "## Sources" in result.output
    assert "## Command" in result.output


# ---------------------------------------------------------------------------
# Error paths
# ---------------------------------------------------------------------------


def test_show_no_workspace_exits_2(
    runner: _CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Running from a directory with no resolvable workspace exits 2."""
    # tmp_path has no .bakar.toml, nxp/, ti/, or bitbake-setup signature.
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["show"])

    assert result.exit_code == 2, result.output


# ---------------------------------------------------------------------------
# Colon-joined kas stack and output streams
# ---------------------------------------------------------------------------


@pytest.fixture
def stack_yamls(tmp_path: Path) -> tuple[Path, Path]:
    machine = tmp_path / "machine.yml"
    machine.write_text("header:\n  version: 14\nmachine: imx8mp-var-dart\n", encoding="utf-8")
    overlay = tmp_path / "overlay.yml"
    overlay.write_text("header:\n  version: 14\n", encoding="utf-8")
    return machine, overlay


def test_show_stack_overlay_listed_ahead_of_tuning_overlays(
    runner: _CliRunner,
    nxp_workspace: Path,
    stack_yamls: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bakar.user_config import UserConfig

    machine, overlay = stack_yamls
    monkeypatch.setattr("bakar.commands._app._load_user_config_safe", lambda: UserConfig(ccache=False))
    monkeypatch.setattr(show_module, "collect_layer_hashes", lambda cfg: [])
    monkeypatch.setattr(show_module, "discover_source_repos", lambda cfg: [])

    result = runner.invoke(app, ["show", f"{machine}:{overlay}", "--workspace", str(nxp_workspace), "--json"])

    assert result.exit_code == 0, result.stderr
    doc = json.loads(result.stdout)
    overlays = doc["overlays"]
    assert overlays[1] == "overlay.yml"
    assert any(name.startswith("bakar-tuning-") for name in overlays[2:])
    assert ".bakar/overlays/overlay.yml" in doc["command"]


def test_show_stack_missing_segment_exits_2_naming_it(
    runner: _CliRunner,
    nxp_workspace: Path,
    stack_yamls: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    machine, _overlay = stack_yamls
    missing = tmp_path / "missing-overlay.yml"

    result = runner.invoke(app, ["show", f"{machine}:{missing}", "--workspace", str(nxp_workspace)])

    assert result.exit_code == 2
    assert "missing-overlay.yml" in " ".join(result.output.split())


def test_show_text_report_is_on_stderr_and_json_on_stdout(
    runner: _CliRunner,
    nxp_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(show_module, "collect_layer_hashes", lambda cfg: [])
    monkeypatch.setattr(show_module, "discover_source_repos", lambda cfg: [])
    base = ["show", "--workspace", str(nxp_workspace)]

    text = runner.invoke(app, base)
    as_json = runner.invoke(app, [*base, "--json"])

    assert text.exit_code == 0, text.stderr
    assert text.stdout == ""
    assert "Config:" in text.stderr
    assert as_json.exit_code == 0, as_json.stderr
    assert "config" in json.loads(as_json.stdout)
