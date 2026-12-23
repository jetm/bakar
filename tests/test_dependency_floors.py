"""Dependency floors declared in pyproject.toml and resolved in uv.lock."""

from __future__ import annotations

import ast
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYYAML_FLOOR = (6, 0, 5)


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split(".")[:3])


def test_declared_pyyaml_floor_is_at_least_6_0_5() -> None:
    deps = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    pins = [d for d in deps if d.lower().startswith("pyyaml")]
    assert len(pins) == 1, pins
    assert pins[0].replace(" ", "").startswith("pyyaml>=")
    floor = pins[0].replace(" ", "").removeprefix("pyyaml>=").split(",")[0]
    assert _version(floor) >= PYYAML_FLOOR


def test_locked_pyyaml_is_at_least_6_0_5() -> None:
    packages = tomllib.loads((ROOT / "uv.lock").read_text())["package"]
    locked = [p["version"] for p in packages if p["name"] == "pyyaml"]
    assert len(locked) == 1, locked
    assert _version(locked[0]) >= PYYAML_FLOOR


def test_build_backend_is_uv_build_0_14() -> None:
    requires = tomllib.loads((ROOT / "pyproject.toml").read_text())["build-system"]["requires"]
    assert [r.replace(" ", "") for r in requires] == ["uv_build>=0.14,<0.15"]


def _click_pin() -> str:
    deps = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    pins = [d.replace(" ", "") for d in deps if d.lower().startswith("click")]
    assert len(pins) == 1, pins
    return pins[0]


def test_click_is_declared_with_upper_bound_below_8_5() -> None:
    pin = _click_pin()
    assert ",<8.5" in pin, pin
    assert pin.startswith("click>="), pin


def test_locked_click_is_below_8_5() -> None:
    packages = tomllib.loads((ROOT / "uv.lock").read_text())["package"]
    locked = [p["version"] for p in packages if p["name"] == "click"]
    assert len(locked) == 1, locked
    assert _version(locked[0]) < (8, 5, 0)


def test_typer_argument_keeps_help() -> None:
    from typer.core import TyperArgument

    assert TyperArgument(param_decls=["x"], help="h").help == "h"


def test_getvar_help_shows_var_argument_description(monkeypatch) -> None:
    import re

    from typer.testing import CliRunner

    from bakar.cli import app

    monkeypatch.setenv("COLUMNS", "500")
    result = CliRunner().invoke(app, ["getvar", "--help"])
    assert result.exit_code == 0, result.output
    flat = re.sub(r"\s+", " ", result.output)
    assert "BitBake variable name to resolve" in flat, flat


def test_no_module_outside_cli_imports_click() -> None:
    offenders: list[str] = []
    for path in sorted((ROOT / "src" / "bakar").rglob("*.py")):
        if path == ROOT / "src" / "bakar" / "cli.py":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else []
            if isinstance(node, ast.ImportFrom) and node.module:
                names.append(node.module)
            if any(n == "click" or n.startswith("click.") for n in names):
                offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert not offenders, offenders
