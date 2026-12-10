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


def _steps(first: int, last: int) -> list[str]:
    return [f"step {i}" for i in range(first, last + 1)]


def _kept(lines: list[str], n: int = 60) -> list[str]:
    return tail_lines(Path("unused"), n, keep_errors=10, text="\n".join(lines))


def test_an_error_line_before_a_long_run_of_progress_is_kept_first() -> None:
    result = _kept(["error: x", *_steps(0, 199)])
    assert result == ["error: x", *_steps(141, 199)]
    assert len(result) == 60


def test_only_the_last_ten_earlier_error_lines_are_kept() -> None:
    errors = [f"error: e{i}" for i in range(30)]
    result = _kept([*errors, *_steps(0, 199)])
    assert result == [*errors[20:], *_steps(150, 199)]


def test_a_log_without_error_lines_returns_the_plain_tail() -> None:
    text = "\n".join(_steps(0, 199))
    kept = tail_lines(Path("unused"), 60, keep_errors=10, text=text)
    assert kept == tail_lines(Path("unused"), 60, keep_errors=0, text=text)
    assert kept == _steps(140, 199)


def test_an_error_line_inside_the_last_lines_appears_once() -> None:
    lines = [*_steps(0, 99), "error: late", *_steps(100, 119)]
    result = _kept(lines)
    assert result == lines[-60:]
    assert result.count("error: late") == 1


def test_an_error_just_outside_the_last_lines_leaves_the_window_full() -> None:
    lines = [*_steps(0, 144), "error: edge", *_steps(145, 198)]
    assert len(lines) == 200
    result = _kept(lines)
    assert len(result) == 60
    assert result == lines[-60:]
    assert result.count("error: edge") == 1


def test_keep_errors_never_exceeds_the_line_bound() -> None:
    errors = [f"error: e{i}" for i in range(30)]
    result = tail_lines(Path("unused"), 5, keep_errors=10, text="\n".join([*errors, *_steps(0, 9)]))
    assert len(result) == 5


def test_a_tail_without_the_preference_ignores_error_lines() -> None:
    lines = ["error: early", *_steps(0, 199)]
    assert tail_lines(Path("unused"), 60, text="\n".join(lines)) == _steps(140, 199)


def test_a_repeated_error_message_fills_one_slot_at_its_last_position() -> None:
    lines = ["error: same" if i % 3 == 0 else f"noise {i}" for i in range(100)]
    lines += _steps(0, 99)
    result = _kept(lines)
    assert result.count("error: same") == 1
    assert result[0] == "error: same"
    assert result[1:] == lines[-59:]


def test_error_look_alikes_do_not_match() -> None:
    lines = ["gcc -Werror=format -c x.c", "error.c:12: note: here", "/w/error_log.txt", *_steps(0, 199)]
    assert _kept(lines) == _steps(140, 199)


def test_each_error_pattern_matches() -> None:
    for line in (
        "undefined reference to foo",
        "ld: file in wrong format",
        "Traceback (most recent call last):",
        "fatal: bad object",
        "ERROR: Task failed",
    ):
        assert _kept([line, *_steps(0, 199)])[0] == line
