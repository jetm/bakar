"""Tests for ``bakar build`` resolution and KAS_CONTAINER_IMAGE being ignored.

Covers CLI parsing only: invoking ``bakar build <yaml>`` resolves exactly one
config, and ``KAS_CONTAINER_IMAGE`` in the environment has no effect on it.

The actual kas invocation is short-circuited via
``--dry-run`` so these tests stay at the argument-parsing layer, mirroring
the pattern in ``tests/test_cli_build_yaml.py``. An autouse fixture stubs the
doctor ``run_all`` to an empty pass list so it never blocks.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

import bakar.commands._app as cli_module
from bakar.cli import app
from bakar.config_resolve import resolve as real_resolve

if TYPE_CHECKING:
    from pathlib import Path

    from bakar.config import BuildConfig, ResolveRequest

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _stub_doctor_checks():
    """Doctor always runs now; stub ``run_all`` to an empty (all-pass) list so these
    tests stay host-independent - real checks BLOCK on disk-free / git config."""
    with patch("bakar.commands._doctor_gate.run_all", return_value=[]):
        yield


@pytest.fixture(autouse=True)
def _isolate_user_config(tmp_path_factory, monkeypatch):
    """Isolate resolution from the developer's real environment.

    ``resolve()`` reads ``~/.config/bakar/config.toml`` (via ``Path.home()``).
    Point HOME at an empty dir so the real config cannot influence the
    resolved config.
    """
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))


def _make_generic_yaml(tmp_path: Path) -> Path:
    """Write a minimal generic kas YAML and return its path."""
    pilots = tmp_path / "pilot"
    pilots.mkdir()
    kas_yaml = pilots / "kas.yml"
    kas_yaml.write_text("machine: qemux86-64\n")
    return kas_yaml


def _capturing_resolve(captured: list[BuildConfig]):
    """Build a resolve wrapper that records the produced BuildConfig."""

    def _wrapper(request: ResolveRequest) -> BuildConfig:
        cfg = real_resolve(request)
        captured.append(cfg)
        return cfg

    return _wrapper


@pytest.fixture(autouse=True)
def _reset_vendors() -> None:
    """Vendor cache leaks across tests; reset it before each run."""
    cli_module._VENDORS = None


def test_build_dry_run_resolves_one_config(tmp_path: Path) -> None:
    """``bakar build <yaml> --dry-run`` resolves exactly one config."""
    kas_yaml = _make_generic_yaml(tmp_path)
    captured: list[BuildConfig] = []
    runner = CliRunner()

    with (
        patch("bakar.commands._app.load_vendors", return_value=[]),
        patch("bakar.config_resolve.resolve", side_effect=_capturing_resolve(captured)),
    ):
        result = runner.invoke(
            app,
            ["build", str(kas_yaml), "--dry-run"],
        )

    assert result.exit_code == 0, result.output
    assert len(captured) == 1


def test_build_ignores_kas_image_env(tmp_path: Path, monkeypatch) -> None:
    """``KAS_CONTAINER_IMAGE`` in the environment leaves the resolved config unchanged."""
    kas_yaml = _make_generic_yaml(tmp_path)
    resolved: dict[str, list[BuildConfig]] = {"unset": [], "set": []}
    runner = CliRunner()

    for label in ("unset", "set"):
        if label == "set":
            monkeypatch.setenv("KAS_CONTAINER_IMAGE", "test/kas-image:latest")
        else:
            monkeypatch.delenv("KAS_CONTAINER_IMAGE", raising=False)
        with (
            patch("bakar.commands._app.load_vendors", return_value=[]),
            patch("bakar.config_resolve.resolve", side_effect=_capturing_resolve(resolved[label])),
        ):
            result = runner.invoke(app, ["build", str(kas_yaml), "--dry-run"])
        assert result.exit_code == 0, result.output
        assert len(resolved[label]) == 1

    assert resolved["set"][0] == resolved["unset"][0]
