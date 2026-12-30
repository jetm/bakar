"""Tests for RunLogger's optional per-instance render console (plain mode support)."""

from __future__ import annotations

from io import StringIO

from rich.console import Console

import bakar.observability as observability
from bakar.observability import RunLogger


def test_default_console_is_module_singleton(tmp_path) -> None:
    log = RunLogger(runs_dir=tmp_path)
    assert log.console is observability.console


def test_render_console_override_is_used(tmp_path) -> None:
    plain = Console(no_color=True, force_terminal=False, stderr=True)
    log = RunLogger(runs_dir=tmp_path, render_console=plain)
    assert log.console is plain
    assert log.console.no_color is True


def test_log_handler_leaves_emoji_codes_alone(tmp_path) -> None:
    buf = StringIO()
    # A console with Rich's default emoji replacement, as plain mode may supply.
    render = Console(file=buf, width=200, force_terminal=False)
    with RunLogger(runs_dir=tmp_path, render_console=render) as log:
        log.info("mc:key:task")
        log.step_fail("mc:bug:do_compile", "see a:smiley:b")

    out = buf.getvalue()
    assert "mc:key:task" in out
    assert "mc:bug:do_compile: see a:smiley:b" in out


def test_shared_console_leaves_emoji_codes_alone() -> None:
    assert observability.console.render_str("mc:key:task").plain == "mc:key:task"
