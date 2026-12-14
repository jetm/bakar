"""Help guard: no help text may carry a bracketed token Rich would swallow as a style tag.

Rich's default markup mode treats ``[word]`` (first char a lowercase letter,
``#``, ``/`` or ``@``) as a tag; an unparsable tag is dropped from the output.
Backslash-escaped tokens (odd number of backslashes) are skipped.
"""

from __future__ import annotations

import inspect
import re
import sys
from typing import TYPE_CHECKING, Any

import click
import typer.main
from rich.style import Style

from bakar.cli import app, main

if TYPE_CHECKING:
    from collections.abc import Iterator

    import pytest

TAG = re.compile(r"(\\*)\[([a-z#/@][^\[\]]*?)\]")


def swallowed(text: str) -> list[str]:
    out = []
    for m in TAG.finditer(text):
        if len(m.group(1)) % 2:
            continue
        body = m.group(2)
        if body.startswith(("/", "@", "link")):
            continue
        try:
            Style.parse(body)
        except Exception:  # noqa: BLE001
            out.append(m.group(0))
    return out


def _walk(cmd: click.Command, path: list[str]) -> Iterator[tuple[list[str], click.Command]]:
    yield path, cmd
    if isinstance(cmd, click.Group):
        ctx = click.Context(cmd, info_name="bakar")
        for name in cmd.list_commands(ctx):
            sub = cmd.get_command(ctx, name)
            if sub is not None:
                yield from _walk(sub, [*path, name])


def _help_texts(root: click.Command) -> Iterator[tuple[str, str]]:
    for path, cmd in _walk(root, []):
        label = " ".join(path) or "<root>"
        items = [("command help", cmd.help)]
        items += [(f"param {p.name}", getattr(p, "help", None)) for p in cmd.params]
        for where, text in items:
            if text:
                yield f"bakar {label}: {where}", inspect.cleandoc(text)


def _offenders(root: click.Command) -> list[str]:
    return [f"{label}: {bad}" for label, text in _help_texts(root) if (bad := swallowed(text))]


def test_no_help_text_has_swallowable_brackets() -> None:
    root = typer.main.get_command(app)
    assert sum(1 for _ in _help_texts(root)) > 100
    assert _offenders(root) == []


def test_guard_flags_unescaped_and_skips_escaped() -> None:
    assert swallowed("pass [build] capture_graph") == ["[build]"]
    assert swallowed(r"pass \[build] capture_graph") == []
    assert swallowed("see [bold]x[/bold]") == []


def test_guard_catches_reintroduced_option_help() -> None:
    root = typer.main.get_command(app)
    assert isinstance(root, click.Group)
    build = root.commands["build"]
    opt = next(p for p in build.params if isinstance(p, click.Option) and p.help)
    original = opt.help
    opt.help = "[build] capture_graph"
    try:
        assert any("[build]" in o for o in _offenders(root))
    finally:
        opt.help = original


def test_top_level_error_handler_prints_brackets_verbatim(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from bakar import cli

    def boom(*_a: Any, **_k: Any) -> int:
        raise cli.BuildtoolsMissingError("missing [build] tool")

    monkeypatch.setattr(sys, "argv", ["bakar"])
    monkeypatch.setattr(cli, "app", boom)
    rc = main()
    out = capsys.readouterr()
    assert rc == 1
    assert "[build]" in " ".join((out.err + out.out).split())
