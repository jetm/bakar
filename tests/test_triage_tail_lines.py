"""tail_lines collapses runs of lines that read the same once cut for output."""

from __future__ import annotations

from pathlib import Path

from bakar.log_text import MAX_LINE_CHARS
from bakar.triage import tail_lines


def test_a_run_of_lines_equal_after_the_cut_keeps_the_error_in_the_tail() -> None:
    prefix = "x" * MAX_LINE_CHARS
    link_args = [f"{prefix}{i}" for i in range(100)]
    text = "\n".join(["ld: file in wrong format", *link_args, "make: *** [all] Error 1"])
    tail = tail_lines(Path("unused"), 5, text=text)
    assert tail == ["ld: file in wrong format", link_args[0], "make: *** [all] Error 1"]


def test_distinct_lines_are_all_kept() -> None:
    text = "a\nb\na\nb"
    assert tail_lines(Path("unused"), 10, text=text) == ["a", "b", "a", "b"]
