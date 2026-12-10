"""The table of commands that refuse ``--on`` and the usage error that cites it.

The refusal is raised from ``bakar.cli.main``, so these tests drive ``main``
with a patched ``sys.argv``; ``CliRunner(app)`` bypasses that hook.
"""

from __future__ import annotations

import sys

import pytest
from typer.main import get_command

import bakar.cli
from bakar.commands._on_refusals import NOT_SUPPORTED_YET, ON_REFUSALS, on_refusal_message

pytestmark = pytest.mark.unit

# Commands whose ``--on`` form is added by later tasks of the change that
# introduced this table. Delete an entry once its command declares ``--on``.
_ON_PENDING = {"getvar", "report", "insights", "drift", "bitbake"}


def _top_level_commands() -> dict[str, object]:
    return dict(get_command(bakar.cli.app).commands)  # ty: ignore[unresolved-attribute]


def _declares_on(command: object) -> bool:
    return any("--on" in param.opts for param in command.params)  # ty: ignore[unresolved-attribute]


def test_every_top_level_command_has_on_or_a_table_entry() -> None:
    uncovered = {
        name for name, cmd in _top_level_commands().items() if not _declares_on(cmd) and name not in ON_REFUSALS
    }
    assert uncovered <= _ON_PENDING, f"add an --on option or a table entry for: {sorted(uncovered - _ON_PENDING)}"


def test_table_names_only_commands_that_exist_and_refuse_on() -> None:
    commands = _top_level_commands()
    unknown = set(ON_REFUSALS) - set(commands)
    assert unknown <= {"bitbake-override"}, sorted(unknown)
    declaring = {name for name in ON_REFUSALS if name in commands and _declares_on(commands[name])}
    assert not declaring, f"in the table but declares --on: {sorted(declaring)}"
    assert not set(ON_REFUSALS) & _ON_PENDING


def test_shell_on_exits_2_with_the_reason(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(sys, "argv", ["bakar", "shell", "kas.yml", "--on", "pc2"])
    rc = bakar.cli.main()
    out = capsys.readouterr()
    text = out.out + out.err
    assert rc == 2, text
    assert "shell stays local: it is interactive" in text
    assert "No such option" not in text


def test_group_subcommand_is_keyed_by_the_top_level_name(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["bakar", "hashserv", "status", "kas.yml", "--on", "pc2"])
    rc = bakar.cli.main()
    out = capsys.readouterr()
    assert rc == 2
    assert "hashserv stays local" in out.out + out.err


def test_deferred_command_says_not_supported_yet(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["bakar", "graph", "kas.yml", "--on", "pc2"])
    rc = bakar.cli.main()
    out = capsys.readouterr()
    assert rc == 2
    assert NOT_SUPPORTED_YET in out.out + out.err


def test_other_unknown_option_keeps_clicks_message(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["bakar", "shell", "kas.yml", "--bogus"])
    rc = bakar.cli.main()
    out = capsys.readouterr()
    assert rc == 2
    assert "No such option" in out.out + out.err


def test_message_is_none_for_a_command_without_an_entry() -> None:
    assert on_refusal_message("build") is None
