"""The ``bakar build`` banners keep their bracketed family tag.

Rich reads ``[nxp]`` as a markup tag and drops it, so an unescaped banner
prints ``bakar build  label`` with a double space. Each test renders one banner
through the real print path and asserts the tag survives.
"""

from __future__ import annotations

import io
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest
from rich.console import Console

from bakar.cli import app
from bakar.preset_config import PresetEntry
from bakar.user_config import UserConfig

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner

pytestmark = pytest.mark.unit


@pytest.fixture
def captured() -> tuple[Console, io.StringIO]:
    """A markup-on console writing to a buffer, as the real console does."""
    buf = io.StringIO()
    return Console(file=buf, width=200, force_terminal=False, color_system=None), buf


def _fake_cfg(root: Path) -> MagicMock:
    cfg = MagicMock()
    cfg.machine = "imx95-var-dart"
    cfg.distro = "fsl-imx-xwayland"
    cfg.image = "core-image-minimal"
    cfg.kas_yaml = root / "kas.yml"
    cfg.bsp_root = root
    cfg.runs_dir = root / "runs"
    cfg.resolved_tmpdir = root / "tmp"
    cfg.sstate_mirror_url = None
    return cfg


def _runlogger_cm() -> MagicMock:
    cm = MagicMock()
    cm.return_value.__enter__.return_value = MagicMock(run_id="20260603-000000")
    cm.return_value.__exit__.return_value = False
    return cm


def test_standard_banner_keeps_family_tag(
    runner: CliRunner, tmp_path: Path, captured: tuple[Console, io.StringIO], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``bakar build [nxp] label`` prints the tag, with no double space."""
    console, buf = captured
    (tmp_path / ".bakar.toml").write_text("")
    monkeypatch.chdir(tmp_path)
    yaml_path = tmp_path / "my.yml"
    yaml_path.write_text("header:\n  version: 14\nmachine: imx95-var-dart\n")
    with (
        patch("bakar.commands._app._load_user_config_safe", return_value=UserConfig()),
        patch("bakar.commands._app._get_vendors", return_value=[]),
        patch("bakar.commands.build.console", console),
        patch("bakar.commands.build._dispatch_from_yaml", return_value=("nxp", None)),
        patch("bakar.commands.build._resolve_workspace", return_value=tmp_path),
        patch("bakar.commands.build.resolve_global_config", return_value=_fake_cfg(tmp_path)),
        patch("bakar.commands._build_flavors._run_doctor_gate"),
        patch("bakar.commands._build_common.RunLogger", _runlogger_cm()),
        patch("bakar.commands.build.step_kas.run_build", MagicMock(return_value=0)),
        patch("bakar.commands.build.step_kas.dry_run_preview_lines", return_value=[]),
    ):
        runner.invoke(app, ["build", str(yaml_path), "--dry-run"])

    out = buf.getvalue()
    assert "bakar build [nxp] BYO " in out, out
    assert "bakar build  " not in out


def test_multi_release_banner_keeps_family_tag(
    runner: CliRunner, tmp_path: Path, captured: tuple[Console, io.StringIO], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The per-release banner of a multi-release preset prints ``[nxp]``."""
    console, buf = captured
    (tmp_path / ".bakar.toml").write_text("")
    monkeypatch.chdir(tmp_path)
    preset = PresetEntry(
        name="multi", family="nxp", machine="imx95-var-dart", manifests=["a.xml", "b.xml"], branches=["x", "y"]
    )
    with (
        patch("bakar.commands._app._load_user_config_safe", return_value=UserConfig()),
        patch("bakar.commands._app._get_vendors", return_value=[]),
        patch("bakar.commands.build.console", console),
        patch("bakar.commands._app._PRESETS", [preset]),
        patch("bakar.commands.build._resolve_workspace", return_value=tmp_path),
        patch("bakar.commands.build._run_single_preset_release", return_value=0),
        patch("bakar.commands._build_flavors._run_doctor_gate"),
    ):
        runner.invoke(app, ["build", "--preset", "multi"])

    out = buf.getvalue()
    assert "bakar build [nxp] release 1/2" in out, out
    assert "bakar build [nxp] release 2/2" in out, out
    assert "bakar build  " not in out


def test_bbsetup_banner_keeps_literal_tag(
    runner: CliRunner, tmp_path: Path, captured: tuple[Console, io.StringIO]
) -> None:
    """The bbsetup banner prints the literal ``[bbsetup]``."""
    console, buf = captured
    setup_dir = tmp_path / "ws"
    setup_dir.mkdir()
    with (
        patch("bakar.commands._app._load_user_config_safe", return_value=UserConfig()),
        patch("bakar.commands._app._get_vendors", return_value=[]),
        patch("bakar.commands._build_flavors.console", console),
        patch("bakar.commands.build._bbsetup_workspace", return_value=setup_dir),
        patch("bakar.config.resolve", return_value=_fake_cfg(setup_dir)),
        patch("bakar.commands._build_flavors.translate_bbsetup_config", return_value={"machine": "qemux86-64"}),
        patch("bakar.commands._build_flavors.write_bbsetup_yaml"),
        patch("bakar.commands._build_flavors._run_doctor_gate"),
        patch("bakar.commands._build_common.RunLogger", _runlogger_cm()),
        patch("bakar.commands.build.step_kas.run_build", MagicMock(return_value=0)),
        patch("bakar.commands.build.step_kas.dry_run_preview_lines", return_value=[]),
    ):
        runner.invoke(app, ["build", "--dry-run"])

    out = buf.getvalue()
    assert f"bakar build [bbsetup] {setup_dir}" in out, out
