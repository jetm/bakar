"""An empty cache directory variable counts as unset for the build and the TI setup."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from bakar.steps.kas_env import _build_env
from bakar.steps.ti_layertool import _build_layertool_cmd
from tests.conftest import make_build_config

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

_NAMES = ("DL_DIR", "SSTATE_DIR")


@pytest.mark.parametrize(
    ("exported", "configured", "expected"),
    [
        ("", "/cfg/cache", "/cfg/cache"),
        ("", None, None),
        ("", "", None),
        (None, "", None),
        (None, "/cfg/cache", "/cfg/cache"),
        ("/env/cache", "/cfg/cache", "/env/cache"),
    ],
)
def test_build_env_never_carries_an_empty_cache_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exported: str | None,
    configured: str | None,
    expected: str | None,
) -> None:
    for name in _NAMES:
        if exported is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, exported)
    cfg = replace(make_build_config(workspace=tmp_path), dl_dir=configured, sstate_dir=configured)

    env = _build_env(cfg, ensure_hashserv=False)

    wanted = {} if expected is None else dict.fromkeys(_NAMES, expected)
    assert {name: env[name] for name in _NAMES if name in env} == wanted


def test_build_env_keeps_empty_sstate_mirrors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An exported empty SSTATE_MIRRORS still wins over the configured mirrors."""
    monkeypatch.setenv("SSTATE_MIRRORS", "")
    cfg = replace(make_build_config(workspace=tmp_path), sstate_mirrors="file://.* http://hub/PATH")

    assert _build_env(cfg, ensure_hashserv=False)["SSTATE_MIRRORS"] == ""


def test_ti_setup_treats_an_empty_dl_dir_as_unset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = make_build_config(workspace=tmp_path, bsp_family="ti")
    monkeypatch.delenv("DL_DIR", raising=False)
    unset = _build_layertool_cmd(cfg)

    monkeypatch.setenv("DL_DIR", "")

    assert _build_layertool_cmd(cfg) == unset
    assert unset[unset.index("-d") + 1] == "/tmp/yocto-downloads"
