"""The table of commands that refuse ``--on`` and the usage error that cites it.

The refusal is raised from ``bakar.cli.main``, so these tests drive ``main``
with a patched ``sys.argv``; ``CliRunner(app)`` bypasses that hook.
"""

from __future__ import annotations

import sys

import pytest
from typer.main import get_command

import bakar.cli
from bakar.commands._on_refusals import ON_REFUSALS, on_refusal_message

pytestmark = pytest.mark.unit


def _top_level_commands() -> dict[str, object]:
    return dict(get_command(bakar.cli.app).commands)  # ty: ignore[missing-attribute]


def _declares_on(command: object) -> bool:
    return any("--on" in param.opts for param in command.params)  # ty: ignore[missing-attribute]


def test_every_top_level_command_has_on_or_a_table_entry() -> None:
    uncovered = {
        name for name, cmd in _top_level_commands().items() if not _declares_on(cmd) and name not in ON_REFUSALS
    }
    assert not uncovered, f"add an --on option or a table entry for: {sorted(uncovered)}"


def test_table_names_only_commands_that_exist_and_refuse_on() -> None:
    commands = _top_level_commands()
    unknown = set(ON_REFUSALS) - set(commands)
    assert unknown <= {"bitbake-override"}, sorted(unknown)
    declaring = {name for name in ON_REFUSALS if name in commands and _declares_on(commands[name])}
    assert not declaring, f"in the table but declares --on: {sorted(declaring)}"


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


_FORMERLY_DEFERRED = {
    "prefetch": "prefetch stays local: it downloads into the host's shared download directory",
    "doctor": "doctor stays local: it checks and repairs the machine it runs on",
    "layers": "layers stays local: the bare form reads this machine's layers; use `layers inspect KAS --on HOST`",
}


@pytest.mark.parametrize("command", sorted(_FORMERLY_DEFERRED))
def test_formerly_deferred_command_prints_its_reason(
    command: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["bakar", command, "--on", "pc2"])
    rc = bakar.cli.main()
    out = capsys.readouterr()
    text = " ".join((out.out + out.err).split())
    assert rc == 2, text
    assert _FORMERLY_DEFERRED[command] in text
    assert "No such option" not in text


def test_no_message_says_not_supported_yet() -> None:
    for command in ON_REFUSALS:
        message = on_refusal_message(command)
        assert message is not None
        assert "not supported yet" not in message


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
