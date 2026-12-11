"""Tests for build-mode resolution: host is the structural default.

Mode resolves through ``config.resolve()``. The ``host_mode`` toggle is
retained as a no-op back-compat alias: it only ever forced host, which is the
default, so an existing config carrying ``host_mode = true`` keeps working
unchanged. A configured ``KAS_CONTAINER_IMAGE`` does not change the mode.

The falsifier these tests defend: an unset config must select host, and a
configured image must STILL select host.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from bakar.config import ResolveRequest, resolve
from bakar.user_config import UserConfig
from bakar.workspace_config import WorkspaceConfig

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Strip ambient mode env vars so each test controls them explicitly."""
    monkeypatch.delenv("KAS_CONTAINER_IMAGE", raising=False)


def _workspace(tmp_path: Path) -> Path:
    """Return a workspace path with the nxp subdir present (resolve() needs it)."""
    (tmp_path / "nxp").mkdir(parents=True, exist_ok=True)
    return tmp_path


def _with_image() -> UserConfig:
    """A user config that configures a container image (no longer auto-detected)."""
    return UserConfig(kas_container_image="some/image:latest")


# --- Host is the structural default ---------------------------------------


@pytest.mark.unit
def test_unset_config_selects_host(tmp_path: Path) -> None:
    """No toggle anywhere selects host - the structural default, no config needed."""
    cfg = resolve(
        ResolveRequest(
            workspace=_workspace(tmp_path),
            bsp_family="nxp",
            user_config=UserConfig(),
            workspace_config=WorkspaceConfig(),
        )
    )
    assert cfg.host_mode is True


@pytest.mark.unit
def test_configured_image_alone_still_selects_host(tmp_path: Path) -> None:
    """A configured KAS_CONTAINER_IMAGE no longer auto-selects the container.

    Direct falsifier guard: the old auto-detect (image present -> container) is
    gone, so an image without an explicit container opt-in must select host.
    """
    cfg = resolve(
        ResolveRequest(
            workspace=_workspace(tmp_path),
            bsp_family="nxp",
            user_config=_with_image(),
            workspace_config=WorkspaceConfig(),
        )
    )
    assert cfg.host_mode is True


@pytest.mark.unit
def test_host_mode_toggle_is_noop_alias(tmp_path: Path) -> None:
    """The retained host_mode toggle only ever forces host; False does NOT mean container."""
    cfg = resolve(
        ResolveRequest(
            workspace=_workspace(tmp_path),
            bsp_family="nxp",
            user_config=UserConfig(host_mode=False),
            workspace_config=WorkspaceConfig(host_mode=False),
        )
    )
    assert cfg.host_mode is True


# --- Workspace .bakar.toml parsing -----------------------------------------


@pytest.mark.unit
def test_workspace_toml_still_parses_host_mode_key(tmp_path: Path) -> None:
    """The retained [build] host_mode key still parses (back-compat, no error)."""
    from bakar.workspace_config import load_workspace_config

    (tmp_path / "nxp").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".bakar.toml").write_text("[build]\nhost_mode = true\n", encoding="utf-8")
    wc = load_workspace_config(tmp_path)
    assert wc.host_mode is True

    cfg = resolve(ResolveRequest(workspace=tmp_path, bsp_family="nxp", user_config=UserConfig(), workspace_config=wc))
    assert cfg.host_mode is True


@pytest.mark.unit
def test_dataclass_default_matches_resolver_default(tmp_path: Path) -> None:
    """A BuildConfig built without naming a mode agrees with resolve()'s default.

    The two defaults drifted apart once host became the structural default:
    resolve() returned host while the dataclass field still defaulted to
    container, so any direct BuildConfig(...) silently got the opt-in path. Pin
    them together - a future edit to either default now has to move both.
    """
    from bakar.config import BuildConfig

    direct = BuildConfig(
        workspace=tmp_path,
        bsp_family="nxp",
        machine="imx8mp-var-dart",
        distro="fsl-imx-xwayland",
        image="core-image-minimal",
        manifest="imx-6.6.52-2.2.2.xml",
        repo_url="https://example.invalid/repo.git",
        repo_branch="imx-6.6.52-2.2.2",
        kas_container_image="jetm/kas-build-env:latest",
    )
    resolved = resolve(
        ResolveRequest(
            workspace=_workspace(tmp_path),
            bsp_family="nxp",
            user_config=UserConfig(),
            workspace_config=WorkspaceConfig(),
        )
    )
    assert direct.host_mode is resolved.host_mode is True
