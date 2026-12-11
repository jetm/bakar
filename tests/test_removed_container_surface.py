"""Guard that the removed kas-container surface stays removed.

Scans executable string constants and identifiers in every ``src/bakar``
module (docstrings and comments are out of scope), every command help
screen, and the removed global flags.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import TYPE_CHECKING

import click
import pytest
import typer.main

if TYPE_CHECKING:
    from typer.testing import CliRunner

pytestmark = pytest.mark.unit

SRC = Path(__file__).resolve().parent.parent / "src" / "bakar"

REMOVED_STRINGS = ("kas-container", "BAKAR_CONTAINER", "BAKAR_HOST_MODE", "detect_runtime", "stop_container")
REMOVED_IDENTIFIERS = frozenset({"detect_runtime", "stop_container"})


def _docstring_nodes(tree: ast.AST) -> set[int]:
    """ids of the Constant nodes that are module/class/function docstrings."""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = node.body
        if body and isinstance(body[0], ast.Expr):
            val = body[0].value
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                ids.add(id(val))
    return ids


def _hits(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    docstrings = _docstring_nodes(tree)
    rel = path.relative_to(SRC.parent.parent)
    found: list[str] = []
    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            found.extend(f"{rel}:{line} string {tok!r}" for tok in REMOVED_STRINGS if tok in node.value)
        elif isinstance(node, ast.Name) and node.id in REMOVED_IDENTIFIERS:
            found.append(f"{rel}:{line} name {node.id}")
        elif isinstance(node, ast.Attribute) and node.attr in REMOVED_IDENTIFIERS:
            found.append(f"{rel}:{line} attribute {node.attr}")
        elif isinstance(node, ast.alias) and node.name.split(".")[-1] in REMOVED_IDENTIFIERS:
            found.append(f"{rel}:{line} import {node.name}")
        elif (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name in REMOVED_IDENTIFIERS
        ):
            found.append(f"{rel}:{line} definition {node.name}")
    return found


def test_no_executable_reference_to_removed_container_tokens() -> None:
    modules = sorted(SRC.rglob("*.py"))
    assert modules, "no modules found under src/bakar"
    hits = [hit for path in modules for hit in _hits(path)]
    assert not hits, "removed container tokens in executable code:\n" + "\n".join(hits)


def _walk_commands(cmd: click.Command, path: tuple[str, ...]) -> list[tuple[str, ...]]:
    paths = [path]
    if isinstance(cmd, click.Group):
        for name, sub in sorted(cmd.commands.items()):
            paths.extend(_walk_commands(sub, (*path, name)))
    return paths


def _help_paths() -> list[tuple[str, ...]]:
    from bakar.cli import app

    return _walk_commands(typer.main.get_command(app), ())


@pytest.mark.parametrize("path", _help_paths(), ids=lambda p: " ".join(p) or "<root>")
def test_help_screen_never_names_kas_container(path: tuple[str, ...], runner: CliRunner) -> None:
    from bakar.cli import app

    result = runner.invoke(app, [*path, "--help"])

    assert result.exit_code == 0, result.output
    assert "kas-container" not in result.output.lower()


@pytest.mark.parametrize("flag", ["--container", "--host"])
def test_removed_global_flags_exit_2(flag: str, runner: CliRunner) -> None:
    from bakar.cli import app

    result = runner.invoke(app, [flag, "build", "--help"])

    assert result.exit_code == 2
    assert "No such option" in result.output
