"""Dependency floors declared in pyproject.toml and resolved in uv.lock."""

from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYYAML_FLOOR = (6, 0, 4)


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split(".")[:3])


def test_declared_pyyaml_floor_is_at_least_6_0_4() -> None:
    deps = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    pins = [d for d in deps if d.lower().startswith("pyyaml")]
    assert len(pins) == 1, pins
    assert pins[0].replace(" ", "").startswith("pyyaml>=")
    floor = pins[0].replace(" ", "").removeprefix("pyyaml>=").split(",")[0]
    assert _version(floor) >= PYYAML_FLOOR


def test_locked_pyyaml_is_at_least_6_0_4() -> None:
    packages = tomllib.loads((ROOT / "uv.lock").read_text())["package"]
    locked = [p["version"] for p in packages if p["name"] == "pyyaml"]
    assert len(locked) == 1, locked
    assert _version(locked[0]) >= PYYAML_FLOOR
