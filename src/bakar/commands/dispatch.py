"""bakar dispatch subcommand - look after the copies of bakar that ``--on`` commands leave on a host."""

from __future__ import annotations

import shlex
from typing import TYPE_CHECKING, Annotated, Any, NoReturn

import typer

from bakar import self_package
from bakar.commands._app import app, console
from bakar.fmt import fmt_bytes_iec
from bakar.log_text import clean_line
from bakar.ssh_host import require_ssh_host
from bakar.steps import dispatch_ssh
from bakar.steps.host_copy_prune import parse_prune, prune_script

if TYPE_CHECKING:
    from bakar.steps.host_copy_prune import CopyAction, CopyRow

_LIMIT_SECONDS = 600
_STDERR_LINES = 5

_VERDICTS: dict[CopyAction, str] = {
    "current": "kept, current",
    "in-use": "kept, in use",
    "unused": "would be removed",
    "removed": "removed",
    "failed": "could not be removed",
    "foreign": "left alone, not a copy",
}

dispatch_app = typer.Typer(
    help="Look after the copies of bakar that `--on HOST` commands install on a build host.",
    no_args_is_help=True,
)


@dispatch_app.command("prune")
def prune(
    host: Annotated[str, typer.Argument(metavar="HOST", help="Build host to look at, as you would name it to ssh")],
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Remove the unused copies; without it they are only listed"),
    ] = False,
) -> None:
    """List the copies of bakar on HOST and, with --yes, remove the unused ones.

    The copy this bakar would use and a copy that a command is running from always stay.

    Exit codes: 0 listed, or every unused copy removed; 1 a copy could not be removed;
    2 HOST was refused or not reached, or its answer is incomplete.
    """
    try:
        require_ssh_host(host)
        script = prune_script(self_package.running().key, delete=yes)
    except (ValueError, self_package.SelfPackError) as exc:
        _refuse(str(exc))
    rows = _run(host, script, delete=yes)
    for row in rows:
        _say(_row_line(row))
    actions = {row.action for row in rows}
    if actions <= {"foreign"}:
        _say(f"no copies of bakar on {host}")
    if "unused" in actions:
        _say(f"to remove the unused copies: bakar dispatch prune {shlex.quote(host)} --yes")
    if "failed" in actions:
        raise typer.Exit(code=1)


def _run(host: str, script: str, *, delete: bool) -> list[CopyRow]:
    """Return the rows ``host`` answered with, or exit 2 when it gave no complete answer."""
    # A lost connection does not undo what the script did before it.
    aftermath = "; some copies may already be removed" if delete else ""
    try:
        result = dispatch_ssh._ssh_bash_capture(host, script, timeout=_LIMIT_SECONDS)
    except OSError as exc:
        _refuse(f"cannot run ssh to {host}: {exc}")
    if isinstance(result, dispatch_ssh.CaptureTimedOut):
        _say_stderr(result.child_stderr)
        _refuse(f"{host} did not finish within {_LIMIT_SECONDS} s{aftermath}")
    if result.returncode != 0:
        _say_stderr(result.stderr)
        _refuse(f"listing the copies on {host} failed (ssh exit status {result.returncode}){aftermath}")
    try:
        rows = parse_prune(result.stdout)
    except ValueError as exc:
        _say_stderr(result.stderr)
        _refuse(f"the answer of {host} is unusable{aftermath}: {clean_line(str(exc))}")
    if any(row.action == "failed" for row in rows):
        _say_stderr(result.stderr)
    return rows


def _row_line(row: CopyRow) -> str:
    fields = [clean_line(row.name)]
    if row.marker is not None:
        fields += [_marker_text(row.marker, "label"), _marker_text(row.marker, "installed_at")]
    elif row.action != "foreign":
        fields.append("incomplete")
    return "  ".join([*fields, fmt_bytes_iec(row.size_kib * 1024), _VERDICTS[row.action]])


def _marker_text(marker: dict[str, Any], field: str) -> str:
    # The host wrote the marker, so a field can be missing or of any type.
    value = marker.get(field)
    return (clean_line(value) if isinstance(value, str) else "") or "unknown"


def _say(text: str) -> None:
    # emoji: Rich replaces ":name:" codes even with markup off.
    console.print(text, markup=False, highlight=False, emoji=False, soft_wrap=True)


def _say_stderr(text: str) -> None:
    lines = [line for raw in text.split("\n") if (line := clean_line(raw))]
    for line in lines[-_STDERR_LINES:]:
        _say(line)


def _refuse(message: str) -> NoReturn:
    _say(f"bakar: {message}")
    raise typer.Exit(code=2)


app.add_typer(dispatch_app, name="dispatch")
