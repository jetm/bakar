"""Guard that the removed kas-container surface stays removed.

Scans executable string constants and identifiers in every ``src/bakar``
module, a plain-text scan of every python, yaml and bbclass file (comments and
docstrings included) in the package and of every test file, every command help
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


SRC_SUFFIXES = frozenset({".py", ".yaml", ".yml", ".bbclass"})
TESTS = SRC.parent.parent / "tests"
REPO = SRC.parent.parent

SOURCE_TOKENS = (
    "kas-container",
    "container_image",
    "container_mode",
    "host_mode",
    "DEFAULT_CONTAINER_IMAGE",
    "BAKAR_CONTAINER",
    "BAKAR_HOST_MODE",
    "--container",
    "docker_installed",
    "podman",
    "detect_runtime",
)
TEST_TOKENS = ("host_mode", "container_mode", "kas_container_image", "DEFAULT_CONTAINER_IMAGE")

# Files that handle the removal (migration, warn lists, env filter) and so must
# still name a removed token. Each entry lists the tokens that file may keep.
SOURCE_ALLOWLIST: dict[str, frozenset[str]] = {
    "src/bakar/user_config.py": frozenset({"kas-container", "container_image", "host_mode"}),
    "src/bakar/vendor_config.py": frozenset({"kas-container", "container_image"}),
    "src/bakar/preset_config.py": frozenset({"kas-container", "container_image"}),
    "src/bakar/detach_records.py": frozenset({"kas-container"}),
}

# Tests that assert a removal and so must still name a removed identifier.
TEST_ALLOWLIST: dict[str, frozenset[str]] = {
    "tests/test_removed_container_surface.py": frozenset(TEST_TOKENS),
    "tests/test_config_removed_fields.py": frozenset({"host_mode", "container_mode", "kas_container_image"}),
    "tests/test_global_container_flag.py": frozenset({"host_mode", "container_mode"}),
    "tests/test_user_config_migration.py": frozenset({"host_mode", "kas_container_image"}),
    "tests/test_settings_store.py": frozenset({"host_mode", "kas_container_image"}),
    "tests/test_vendor_config.py": frozenset({"kas_container_image"}),
    "tests/test_env_precedence.py": frozenset({"kas_container_image"}),
    "tests/test_show.py": frozenset({"kas_container_image"}),
    "tests/test_e2e_cli.py": frozenset({"kas_container_image"}),
    "tests/test_kas_build_paths_event.py": frozenset({"host_mode"}),
}


def _source_files() -> list[Path]:
    return sorted(p for p in SRC.rglob("*") if p.is_file() and p.suffix in SRC_SUFFIXES)


def _test_files() -> list[Path]:
    return sorted(TESTS.rglob("*.py"))


def _tokens_in(path: Path, tokens: tuple[str, ...]) -> dict[str, int]:
    """Map each token the file names to the first line naming it."""
    found: dict[str, int] = {}
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        for tok in tokens:
            if tok in line:
                found.setdefault(tok, lineno)
    return found


def _text_hits(files: list[Path], tokens: tuple[str, ...], allowlist: dict[str, frozenset[str]]) -> list[str]:
    hits: list[str] = []
    for path in files:
        rel = path.relative_to(REPO).as_posix()
        allowed = allowlist.get(rel, frozenset())
        hits.extend(f"{rel}:{line} {tok}" for tok, line in _tokens_in(path, tokens).items() if tok not in allowed)
    return hits


def test_scan_covers_python_yaml_and_bbclass_sources() -> None:
    suffixes = {p.suffix for p in _source_files()}
    assert ".py" in suffixes
    assert suffixes & {".yaml", ".yml"}
    assert ".bbclass" in suffixes


def test_source_text_names_no_removed_token_outside_allowlist() -> None:
    hits = _text_hits(_source_files(), SOURCE_TOKENS, SOURCE_ALLOWLIST)
    assert not hits, "removed container names in package source:\n" + "\n".join(hits)


def test_test_text_names_no_removed_identifier_outside_allowlist() -> None:
    hits = _text_hits(_test_files(), TEST_TOKENS, TEST_ALLOWLIST)
    assert not hits, "removed field identifiers in tests:\n" + "\n".join(hits)


@pytest.mark.parametrize(
    ("allowlist", "tokens"),
    [(SOURCE_ALLOWLIST, SOURCE_TOKENS), (TEST_ALLOWLIST, TEST_TOKENS)],
    ids=["source", "tests"],
)
def test_every_allowlisted_file_still_names_its_tokens(
    allowlist: dict[str, frozenset[str]], tokens: tuple[str, ...]
) -> None:
    stale: list[str] = []
    for rel, allowed in sorted(allowlist.items()):
        path = REPO / rel
        if not path.is_file():
            stale.append(f"{rel}: file is gone")
            continue
        named = _tokens_in(path, tokens)
        stale.extend(f"{rel}: no longer names {tok}" for tok in sorted(allowed) if tok not in named)
    assert not stale, "stale allowlist entries:\n" + "\n".join(stale)


def test_stale_allowlist_entry_is_detected(tmp_path: Path) -> None:
    clean = tmp_path / "clean.py"
    clean.write_text("x = 1\n", encoding="utf-8")
    assert _tokens_in(clean, SOURCE_TOKENS) == {}
    dirty = tmp_path / "dirty.py"
    dirty.write_text("# kas-container\n", encoding="utf-8")
    assert _tokens_in(dirty, SOURCE_TOKENS) == {"kas-container": 1}
