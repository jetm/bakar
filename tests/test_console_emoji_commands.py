"""The command consoles print ``:name:`` codes as typed, never as emoji."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

from bakar import bsp_detect, worktree
from bakar.commands import _build_common, _build_dispatch, _query_on
from bakar.output_mode import OutputMode
from bakar.release_workspace import ReleaseRoutingError
from bakar.steps import kas_pins

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

# A bitbake task name; Rich reads ``:bug:`` as an emoji code.
TASK = "mc:bug:do_compile"


def test_plain_render_console_leaves_emoji_codes_alone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(_build_common, "_output_mode", lambda: OutputMode.PLAIN)

    console = _build_common._plain_render_console()

    assert console is not None
    console.print(TASK)
    assert TASK in capsys.readouterr().err


def test_query_refusal_leaves_emoji_codes_alone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    def fail_routing(*_args: object) -> None:
        raise ReleaseRoutingError(TASK)

    user_config = SimpleNamespace(workspaces_template="template", workspaces_releases=None)
    monkeypatch.setattr(bsp_detect, "is_meta_avocado_yaml", lambda _path: True)
    monkeypatch.setattr(worktree, "meta_avocado_checkout", lambda _path: tmp_path)
    monkeypatch.setattr(_build_dispatch, "_dispatch_user_config", lambda: user_config)
    monkeypatch.setattr(kas_pins, "probe_pins", fail_routing)

    kas_file = tmp_path / "machine.yml"
    kas_file.touch()

    status = _query_on.run_delivered_query("lab", str(kas_file), ["getvar"], name="getvar")

    assert status == 2
    assert TASK in capsys.readouterr().err
