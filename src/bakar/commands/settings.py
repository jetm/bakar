"""bakar settings subcommand - read and write ~/.config/bakar/config.toml."""

from __future__ import annotations

from typing import Annotated

import typer
from rich.markup import escape

from bakar import user_config
from bakar.commands._app import app, console
from bakar.settings_edit import (
    get_setting,
    list_settings,
    set_setting,
    unset_setting,
)

settings_app = typer.Typer(help="Read and write recognized bakar settings.", no_args_is_help=True)

_UNSET_MARKER = "(unset)"


def _write_failed(exc: OSError) -> typer.Exit:
    """Report that the config file could not be written and return the exit to raise."""
    # ``exc.filename`` can be the lock or a temp file, so name the config itself.
    path = user_config.user_config_path()
    console.print(f"[red]Cannot write {escape(str(path))}: {escape(exc.strerror or str(exc))}[/]", soft_wrap=True)
    return typer.Exit(code=1)


@settings_app.command("list")
def list() -> None:
    """Print every recognized setting key with its current value or an unset marker."""
    try:
        values = list_settings()
    except ValueError as exc:
        console.print(f"[red]{escape(str(exc))}[/]")
        raise typer.Exit(code=2) from exc
    for key, value in values.items():
        if value is None:
            typer.echo(f"{key} = {_UNSET_MARKER}")
        else:
            typer.echo(f"{key} = {value!r}")


@settings_app.command("get")
def get(
    key: Annotated[str, typer.Argument(help="Dotted setting key, e.g. defaults.nxp.machine")],
) -> None:
    """Print the current value of one recognized setting key."""
    try:
        value = get_setting(key)
    except ValueError as exc:
        console.print(f"[red]{escape(str(exc))}[/]")
        raise typer.Exit(code=2) from exc
    if value is None:
        typer.echo(_UNSET_MARKER)
    else:
        typer.echo(repr(value))


@settings_app.command("set")
def set(
    key: Annotated[str, typer.Argument(help="Dotted setting key, e.g. defaults.nxp.machine")],
    value: Annotated[str, typer.Argument(help="Value to store; bool keys accept true/false/1/0")],
) -> None:
    """Validate, coerce, and write a recognized setting key to the config file."""
    try:
        set_setting(key, value)
    except ValueError as exc:
        console.print(f"[red]{escape(str(exc))}[/]")
        raise typer.Exit(code=2) from exc
    except OSError as exc:
        raise _write_failed(exc) from exc


@settings_app.command("unset")
def unset(
    key: Annotated[str, typer.Argument(help="Dotted setting key, e.g. defaults.nxp.machine")],
) -> None:
    """Remove a recognized setting key from the config file."""
    try:
        unset_setting(key)
    except ValueError as exc:
        console.print(f"[red]{escape(str(exc))}[/]")
        raise typer.Exit(code=2) from exc
    except OSError as exc:
        raise _write_failed(exc) from exc


app.add_typer(settings_app, name="settings")
