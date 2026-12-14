"""Tests for the console-sink scanner in tests/_console_sinks.py."""

import textwrap
from typing import TYPE_CHECKING

import pytest

from tests import _console_sinks

if TYPE_CHECKING:
    from pathlib import Path


def _write(tmp_path: Path, body: str) -> Path:
    f = tmp_path / "snippet.py"
    f.write_text(textwrap.dedent(body))
    return f


def test_flags_unescaped_exception_fstring(tmp_path: Path) -> None:
    f = _write(tmp_path, 'def f(console, exc):\n    console.print(f"failed: {exc}")\n')
    sites = _console_sinks.find_sites(f)
    assert [line for line, _ in sites] == [2]
    assert _console_sinks.main([str(f)]) == 1


def test_flags_local_variable_built_from_fstring(tmp_path: Path) -> None:
    f = _write(
        tmp_path,
        """
        def stop(console, reason):
            msg = f"stop failed: {reason}"
            console.print(msg)
        """,
    )
    assert [line for line, _ in _console_sinks.find_sites(f)] == [4]
    assert _console_sinks.main([str(f)]) == 1


def test_flags_log_call(tmp_path: Path) -> None:
    f = _write(tmp_path, 'def f(log, exc):\n    log.warning(f"bad {exc}")\n')
    assert [line for line, _ in _console_sinks.find_sites(f)] == [2]
    assert _console_sinks.main([str(f)]) == 1


@pytest.mark.parametrize(
    "body",
    [
        'from rich.markup import escape\ndef f(console, exc):\n    console.print(f"failed: {escape(str(exc))}")\n',
        'def f(console, exc):\n    console.print(f"failed: {exc}", markup=False)\n',
        'def f(console):\n    console.print("all good")\n',
        'def f(console, count):\n    console.print(f"{count} items")\n',
    ],
    ids=["escaped", "markup-false", "plain", "int-interpolation"],
)
def test_clean_snippets_exit_zero(tmp_path: Path, body: str) -> None:
    f = _write(tmp_path, body)
    assert _console_sinks.find_sites(f) == []
    assert _console_sinks.main([str(f)]) == 0


def test_main_reports_file_line_expr(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    f = _write(tmp_path, 'def f(console, exc):\n    console.print(f"x {exc}")\n')
    assert _console_sinks.main([str(f)]) == 1
    out = capsys.readouterr().out
    assert out.startswith(f"{f}:2 ")


def test_neutralize_counts_as_escaped(tmp_path: Path) -> None:
    f = _write(tmp_path, 'def f(console, exc):\n    console.print(f"failed: {neutralize(exc)}")\n')
    assert _console_sinks.find_sites(f) == []
