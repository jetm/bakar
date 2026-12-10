"""tail_lines collapses runs of lines that read the same once shortened for output."""

from __future__ import annotations

from pathlib import Path

from bakar.triage import tail_lines

_LD = "/w/" + "d" * 290 + "/ld"
_START = f"= note: {_LD}: /w/librustc_llvm-0123.rlib(X86AsmParser.cpp.o): "


def test_identical_long_lines_collapse_to_one() -> None:
    line = "x" * 700
    tail = tail_lines(Path("unused"), 5, text="\n".join([line] * 100))
    assert tail == [line]


def test_distinct_messages_sharing_a_long_start_are_both_kept() -> None:
    first = _START + "Relocations in generic ELF (EM: 62)"
    second = _START + "error adding symbols: file in wrong format"
    tail = tail_lines(Path("unused"), 5, text="\n".join([first, second]))
    assert tail == [first, second]


def test_failure_shaped_log_keeps_both_linker_messages() -> None:
    relocations = _START + "Relocations in generic ELF (EM: 62)"
    wrong_format = _START + "error adding symbols: file in wrong format"
    lines = [f"Compiling crate_{i} v0.0.0 (/w/{'p' * 280})" for i in range(3)]
    lines += [relocations] * 101
    lines += [wrong_format, "collect2: error: ld returned 1 exit status"]
    lines += [f"short {i}" for i in range(25)]
    tail = tail_lines(Path("unused"), 60, text="\n".join(lines))
    assert relocations in tail
    assert wrong_format in tail


def test_distinct_lines_are_all_kept() -> None:
    text = "a\nb\na\nb"
    assert tail_lines(Path("unused"), 10, text=text) == ["a", "b", "a", "b"]
