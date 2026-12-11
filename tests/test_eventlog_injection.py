"""Unit tests for BB_DEFAULT_EVENTLOG injection in bakar.steps.kas_build.

``_build_env`` adds ``BB_DEFAULT_EVENTLOG`` only when an ``eventlog_path`` is
supplied; env-rendering-only call sites that pass nothing keep the key absent.

Direct calls only - no kas is invoked. Mirrors tests/test_kas_env.py
for the BuildConfig fixture style.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from bakar.steps.kas_build import _build_env
from tests.conftest import make_build_config

if TYPE_CHECKING:
    from pathlib import Path

    from bakar.config import BuildConfig

pytestmark = pytest.mark.unit


def _make_cfg(workspace: Path, bsp_family: str = "nxp", *, host_mode: bool = False) -> BuildConfig:
    cfg = make_build_config(workspace=workspace, bsp_family=bsp_family, host_mode=host_mode)
    cfg.bitbake_bin_path.mkdir(parents=True, exist_ok=True)
    return cfg


def test_build_env_injects_bb_default_eventlog_when_path_given(tmp_path: Path) -> None:
    """When eventlog_path is supplied, BB_DEFAULT_EVENTLOG carries it verbatim."""
    cfg = _make_cfg(tmp_path)
    path = "/work/build/runs/x/bitbake_eventlog.json"

    env = _build_env(cfg, eventlog_path=path)

    assert env["BB_DEFAULT_EVENTLOG"] == path


def test_build_env_omits_bb_default_eventlog_when_no_path(tmp_path: Path) -> None:
    """The env-rendering-only sites pass no path; the key must be absent."""
    cfg = _make_cfg(tmp_path)

    env = _build_env(cfg)

    assert "BB_DEFAULT_EVENTLOG" not in env
