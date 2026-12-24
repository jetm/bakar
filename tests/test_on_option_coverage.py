"""No command that accepts ``--on`` may silently ignore another of its options.

The commands come from the program's own command tree, so a new one is examined
without being listed here. For each, the source of its function is read: an option
counts as handled when an ``if on is not None`` branch reads it, or reads a name
assigned from it. A command that sends the typed command line forwards everything.
"""

from __future__ import annotations

import ast
import inspect
import textwrap
from types import FunctionType
from typing import TYPE_CHECKING, Any

import pytest
from typer.main import get_command

import bakar.cli

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.unit


def _commands_with_on(command: Any = None, path: tuple[str, ...] = ()) -> Iterator[tuple[str, FunctionType]]:
    command = get_command(bakar.cli.app) if command is None else command
    for name, child in getattr(command, "commands", {}).items():
        yield from _commands_with_on(child, (*path, name))
    if any("--on" in param.opts for param in command.params):
        callback = command.callback
        assert callback is not None
        function = inspect.unwrap(callback)
        assert isinstance(function, FunctionType)
        yield " ".join(path), function


def _names(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _taken_with_a_host(statement: ast.stmt) -> bool:
    """True for an ``if`` whose test holds ``on is not None``; ``on is None`` is the local path."""
    return isinstance(statement, ast.If) and any(
        isinstance(n, ast.Compare)
        and isinstance(n.left, ast.Name)
        and n.left.id == "on"
        and isinstance(n.ops[0], ast.IsNot)
        for n in ast.walk(statement.test)
    )


def _forwards_typed_line(node: ast.AST) -> bool:
    """True when ``node`` passes ``sys.argv`` on, or calls the shared query helper that does."""
    return any(
        (isinstance(n, ast.Attribute) and n.attr == "argv" and isinstance(n.value, ast.Name) and n.value.id == "sys")
        or (isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "run_query_on")
        for n in ast.walk(node)
    )


def _ignored_options(function: FunctionType) -> set[str]:
    """The parameters the ``--on`` path of ``function`` never reads."""
    definition = ast.parse(textwrap.dedent(inspect.getsource(function))).body[0]
    assert isinstance(definition, ast.FunctionDef)
    branches = [statement for statement in definition.body if _taken_with_a_host(statement)]
    assert branches, f"{function.__name__}: found no `if on is not None`; teach this check how it handles --on"
    if any(_forwards_typed_line(branch) for branch in branches):
        return set()
    read = {name for branch in branches for name in _names(branch)}
    for statement in definition.body:
        if isinstance(statement, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id in read for target in statement.targets
        ):
            read |= _names(statement.value)
    return set(inspect.signature(function).parameters) - read - {"on"}


_COMMANDS = dict(_commands_with_on())


def test_the_command_tree_is_really_walked() -> None:
    assert {"stop", "build", "wait", "layers status"} <= set(_COMMANDS)


@pytest.mark.parametrize("name", sorted(_COMMANDS))
def test_no_option_is_ignored_with_on(name: str) -> None:
    ignored = _ignored_options(_COMMANDS[name])
    assert not ignored, f"`bakar {name} --on HOST` ignores {sorted(ignored)}: carry them to the host or exit 2"


def _forgets_one(kept: str | None = None, forgotten: str | None = None, on: str | None = None) -> None:
    if on is not None:
        print(kept)


def _renames_one(run: str | None = None, on: str | None = None) -> None:
    wanted = run
    if on is not None:
        print(wanted)


def _reads_one_only_locally(everything: str | None = None, on: str | None = None) -> None:
    if everything and on is None:
        print(everything)
    if on is not None:
        print(on)


def _has_no_branch(run: str | None = None, on: str | None = None) -> None:
    print(run, on)


def test_the_check_sees_an_ignored_option() -> None:
    assert _ignored_options(_forgets_one) == {"forgotten"}
    assert _ignored_options(_reads_one_only_locally) == {"everything"}
    assert _ignored_options(_renames_one) == set()
    with pytest.raises(AssertionError, match="found no `if on is not None`"):
        _ignored_options(_has_no_branch)
