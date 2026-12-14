"""Help text carries no RST markup, and the angle-bracket placeholders survive."""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location("_rst_census", Path(__file__).with_name("_rst_census.py"))
assert _SPEC is not None and _SPEC.loader is not None
census = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(census)

_SRC_BAKAR = Path(__file__).resolve().parents[1] / "src" / "bakar"
_FIXTURE = Path(__file__).with_name("fixtures") / "help_placeholders.txt"
_MIN_FUNCTIONS = 70


def _is_command(node: ast.AST) -> bool:
    if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        return False
    return any(
        isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr in ("command", "callback")
        for d in node.decorator_list
    )


def _command_count(path: Path) -> int:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return sum(1 for node in ast.walk(tree) if _is_command(node))


def test_docstring_census_finds_no_markup() -> None:
    files = sorted(_SRC_BAKAR.rglob("*.py"))
    assert files, f"no sources found under {_SRC_BAKAR}"
    assert sum(_command_count(f) for f in files) >= _MIN_FUNCTIONS
    offenders = [
        f"{f.relative_to(_SRC_BAKAR.parent.parent)}: {line.strip()}"
        for f in files
        for line in census.docstring_lines(f)
    ]
    assert not offenders, "RST markup in docstrings:\n" + "\n".join(offenders)


def test_rendered_screens_carry_no_markup() -> None:
    rendered = census.screens()
    assert len(rendered) >= _MIN_FUNCTIONS
    offenders = [
        f"{name}:{no}: {line.strip()}"
        for name, text in rendered.items()
        for no, line in enumerate(text.splitlines(), 1)
        if "``" in line or "**" in line
    ]
    assert not offenders, "RST markup in rendered help:\n" + "\n".join(offenders)


def test_recorded_placeholders_still_present() -> None:
    expected: dict[str, list[str]] = {}
    for raw in _FIXTURE.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        name, *tokens = raw.split("\t")
        expected[name] = tokens
    assert expected
    actual = census.placeholders(census.screens())
    missing = [
        f"{name}: {token}" for name, tokens in expected.items() for token in tokens if token not in actual.get(name, [])
    ]
    assert not missing, "placeholders lost from help:\n" + "\n".join(missing)
