"""Tests for the BAKAR_DL_MIRROR_URL build-environment passthrough."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from bakar.config import BuildConfig
from bakar.steps import kas_build as kas_build_mod

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def _cfg(tmp_path: Path, *, dl_mirror_url: str | None = None) -> BuildConfig:
    return BuildConfig(
        workspace=tmp_path,
        bsp_family="nxp",
        machine="m",
        distro="d",
        image="i",
        manifest="x.xml",
        repo_url="https://example.com",
        repo_branch="main",
        kas_container_image="img:latest",
        dl_mirror_url=dl_mirror_url,
    )


def test_env_carries_configured_dl_mirror_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BAKAR_DL_MIRROR_URL", raising=False)
    env = kas_build_mod._build_env(
        _cfg(tmp_path, dl_mirror_url="https://hub.example.com/downloads"), ensure_hashserv=False
    )
    assert env["BAKAR_DL_MIRROR_URL"] == "https://hub.example.com/downloads"


def test_existing_env_value_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BAKAR_DL_MIRROR_URL", "https://from-env.example.com")
    env = kas_build_mod._build_env(
        _cfg(tmp_path, dl_mirror_url="https://hub.example.com/downloads"), ensure_hashserv=False
    )
    assert env["BAKAR_DL_MIRROR_URL"] == "https://from-env.example.com"


def test_key_absent_when_unset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BAKAR_DL_MIRROR_URL", raising=False)
    env = kas_build_mod._build_env(_cfg(tmp_path), ensure_hashserv=False)
    assert "BAKAR_DL_MIRROR_URL" not in env


def test_empty_env_value_is_treated_as_unset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BAKAR_DL_MIRROR_URL", "")
    env = kas_build_mod._build_env(
        _cfg(tmp_path, dl_mirror_url="https://hub.example.com/downloads"), ensure_hashserv=False
    )
    assert env["BAKAR_DL_MIRROR_URL"] == "https://hub.example.com/downloads"


def test_empty_env_value_without_config_is_dropped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BAKAR_DL_MIRROR_URL", "")
    env = kas_build_mod._build_env(_cfg(tmp_path), ensure_hashserv=False)
    assert "BAKAR_DL_MIRROR_URL" not in env
