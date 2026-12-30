"""Tests that the retired container/host-mode config fields are gone.

Host is the only execution path, so ``BuildConfig`` carries no ``host_mode`` or
``kas_container_image`` field and ``BSPSpec`` rejects ``host_mode`` and
``container_mode``. A stale ``host_mode`` key in a workspace ``.bakar.toml``
still warns as an unknown key rather than failing the load.

The falsifier these tests defend: a removed field reappearing on the dataclass,
or a stale workspace key silently accepted.
"""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING, Any

import pytest

from bakar.config import BSPSpec, BuildConfig, ResolveRequest
from bakar.config_resolve import resolve
from bakar.user_config import UserConfig

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.unit
def test_workspace_toml_stale_host_mode_key_warns(tmp_path: Path) -> None:
    """A stale [build] host_mode key warns as unknown (no error) and resolve still works."""
    from bakar.workspace_config import load_workspace_config

    (tmp_path / "nxp").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".bakar.toml").write_text("[build]\nhost_mode = true\n", encoding="utf-8")
    with pytest.warns(UserWarning, match="unknown key 'host_mode'"):
        wc = load_workspace_config(tmp_path)

    cfg = resolve(ResolveRequest(workspace=tmp_path, bsp_family="nxp", user_config=UserConfig(), workspace_config=wc))
    assert isinstance(cfg, BuildConfig)


@pytest.mark.unit
@pytest.mark.parametrize("name", ["host_mode", "kas_container_image"])
def test_build_config_has_no_removed_field(name: str) -> None:
    """BuildConfig no longer declares the retired mode and image fields."""
    assert name not in {f.name for f in dataclasses.fields(BuildConfig)}


@pytest.mark.unit
@pytest.mark.parametrize("name", ["host_mode", "container_mode"])
def test_bsp_spec_rejects_removed_field(name: str) -> None:
    """BSPSpec raises TypeError for the retired mode keywords."""
    kwargs: dict[str, Any] = {name: True}
    with pytest.raises(TypeError):
        BSPSpec(**kwargs)
