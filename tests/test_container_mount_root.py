"""The container mount root is one value: KAS_WORK_DIR, the event-log path and
the build-UI path translator must all agree on it, for every BSP family."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from bakar.steps.kas_build import _ui_logfile_translator
from tests.conftest import make_build_config

if TYPE_CHECKING:
    from pathlib import Path

    from bakar.config import BuildConfig

pytestmark = pytest.mark.unit

_META_STEM = "avocado-x"


def _cfg(family: str, workspace: Path, *, host_mode: bool = True) -> BuildConfig:
    if family in ("nxp", "ti"):
        return make_build_config(workspace=workspace, bsp_family=family, host_mode=host_mode)
    if family == "generic":
        yml = workspace / "byo" / "my.yml"
        yml.parent.mkdir(parents=True)
        yml.write_text("header: {version: 14}\n")
    else:
        yml = workspace / "meta-avocado" / "kas" / f"{_META_STEM}.yml"
        yml.parent.mkdir(parents=True)
        yml.write_text("header: {version: 14}\n")
    return make_build_config(workspace=workspace, bsp_family="generic", kas_yaml_override=yml, host_mode=host_mode)


FAMILIES = ["nxp", "ti", "generic", "meta-avocado"]


@pytest.mark.parametrize("family", FAMILIES)
def test_kas_work_dir_root(family: str, tmp_path: Path) -> None:
    cfg = _cfg(family, tmp_path)
    if family == "meta-avocado":
        assert cfg.is_meta_avocado
        assert cfg.kas_work_dir == cfg.workspace
        assert cfg.bsp_root == tmp_path / f"build-{_META_STEM}"
    else:
        assert cfg.kas_work_dir == cfg.bsp_root
    if family in ("nxp", "ti"):
        assert cfg.runs_dir.is_relative_to(cfg.kas_work_dir)


@pytest.mark.parametrize("family", FAMILIES)
def test_host_mode_has_no_translator(family: str, tmp_path: Path) -> None:
    assert _ui_logfile_translator(_cfg(family, tmp_path, host_mode=True)) is None
