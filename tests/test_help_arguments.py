"""Guard: positional argument descriptions reach the rendered ``--help`` screen.

Walks the real click tree and checks every positional argument that declares
help text. Typer renders argument descriptions in an "Arguments" panel; a
description that is declared but not shown, or one that leaks an internal
``_name``, fails here.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, cast

import click
import pytest
import typer.core
import typer.main

import bakar.cli  # noqa: F401 - registers all subcommands on the shared app
from bakar.commands._app import app

if TYPE_CHECKING:
    from typer.testing import CliRunner

_WORDS = 6


def _walk(cmd: click.Command, path: tuple[str, ...]):
    yield path, cmd
    if isinstance(cmd, click.Group):
        for name, sub in sorted(cmd.commands.items()):
            yield from _walk(sub, (*path, name))


def _described_arguments() -> list[tuple[tuple[str, ...], str, str]]:
    root = typer.main.get_command(app)
    found = []
    for path, cmd in _walk(root, ()):
        for param in cmd.params:
            help_text = getattr(param, "help", None)
            if isinstance(param, click.Argument) and help_text:
                found.append((path, param.name or "", help_text))
    return found


ARGUMENTS = _described_arguments()


def _norm(text: str) -> str:
    return " ".join(text.split())


def _leading(text: str) -> str:
    return " ".join(_norm(text).split()[:_WORDS])


def _screen(runner: CliRunner, path: tuple[str, ...]) -> str:
    result = runner.invoke(app, [*path, "--help"], terminal_width=200)
    assert result.exit_code == 0, (path, result.output)
    return _norm(re.sub(r"[│╭╰╮╯─┃┏┗┓┛━]", " ", result.output))


def test_walker_covers_both_kas_yaml_arguments() -> None:
    """The build and feed ``KasYamlArgument`` declarations are separate entries."""
    owners = {path for path, name, _ in ARGUMENTS if name == "kas_yaml"}
    assert ("build",) in owners
    assert any(p[0] == "feed" for p in owners)
    assert len(ARGUMENTS) > 5


@pytest.mark.parametrize(
    ("path", "name", "help_text"),
    ARGUMENTS,
    ids=[f"{' '.join(p)}:{n}" for p, n, _ in ARGUMENTS],
)
def test_argument_description_in_help_screen(
    runner: CliRunner, path: tuple[str, ...], name: str, help_text: str
) -> None:
    screen = _screen(runner, path)
    assert _leading(help_text) in screen, f"{' '.join(path)} --help does not show the description of {name}"


def test_no_argument_description_names_an_internal_symbol() -> None:
    """A word starting with an underscore and letters is an internal name."""
    leaks = [
        (" ".join(path), name, word)
        for path, name, help_text in ARGUMENTS
        for word in help_text.split()
        if re.match(r"_[A-Za-z]", word.strip("`'\"([,.;:"))
    ]
    assert not leaks, leaks


def test_getvar_help_shows_var_description(runner: CliRunner) -> None:
    root = cast("click.Group", typer.main.get_command(app))
    getvar = root.commands["getvar"]
    var_help = next(p.help for p in getvar.params if isinstance(p, typer.core.TyperArgument) and p.name == "var")
    assert var_help
    assert _leading(var_help) in _screen(runner, ("getvar",))
