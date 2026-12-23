"""The move checker accepts verbatim moves and reports anything else."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from textwrap import dedent
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable

_SCRIPT = Path(__file__).parent.parent / "scripts" / "check_pure_move.py"
_SPEC = importlib.util.spec_from_file_location("check_pure_move", _SCRIPT)
assert _SPEC is not None
assert _SPEC.loader is not None
checker = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(checker)

type Files = dict[str, str]
type Check = Callable[..., tuple[int, str]]

_FUNCTION = '''\
@cache
def moved(a: int, b: str = "x", *, c: bool = False) -> int:
    """Doc."""
    total = a + 1
    return total
'''


def _git(root: Path, *args: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "-C", str(root), *identity, *args], check=True, capture_output=True)


def _write(root: Path, files: Files) -> None:
    for name, text in files.items():
        path = root / "src" / "bakar" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dedent(text), encoding="utf-8")


@pytest.fixture
def check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Check:
    """Commit *before*, leave *after* uncommitted (new files untracked), run the checker."""

    def run(before: Files, after: Files, *extra: str) -> tuple[int, str]:
        _git(tmp_path, "init", "-q")
        _write(tmp_path, {"__init__.py": "", "steps/__init__.py": "", **before})
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-q", "--no-verify", "-m", "base")
        for name in before:
            (tmp_path / "src" / "bakar" / name).unlink()
        _write(tmp_path, after)
        monkeypatch.chdir(tmp_path)
        code = checker.main(["--base", "HEAD", *extra])
        captured = capsys.readouterr()
        return code, captured.out + captured.err

    return run


def test_unchanged_tree_passes(check: Check) -> None:
    assert check({"a.py": _FUNCTION}, {"a.py": _FUNCTION})[0] == 0


def test_verbatim_move_to_untracked_module_passes(check: Check) -> None:
    before = {"a.py": f'"""Old."""\nimport os\nLIMIT = 3\n{_FUNCTION}\nclass K:\n    x = 1\n'}
    after = {
        "a.py": '"""Old, smaller."""\nfrom bakar.steps.b import moved\n',
        "steps/b.py": f'"""New."""\nLIMIT = 3\n{_FUNCTION}\nclass K:\n    x = 1\n',
    }
    code, out = check(before, after)
    assert code == 0, out


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("a + 1", "a + 2"),
        ("a + 1", "a + 1.0"),
        ("a + 1", "a - 1"),
        ("@cache\n", ""),
        ("@cache", "@lru_cache"),
        ('b: str = "x"', 'b: str = "y"'),
        ("a: int", "a: float"),
        ("-> int", "-> float"),
        ("c: bool = False", "c: bool"),
        (", *, c", ", c"),
        ("Doc.", "Docs."),
        ("    return total\n", ""),
        ("    total = a + 1\n", "    total = a + 1\n    print(total)\n"),
        ("def moved", "async def moved"),
    ],
)
def test_changed_function_is_reported(check: Check, old: str, new: str) -> None:
    assert _FUNCTION.count(old) == 1
    code, out = check({"a.py": _FUNCTION}, {"b.py": _FUNCTION.replace(old, new)})
    assert code == 1
    assert "moved" in out


@pytest.mark.parametrize(
    ("before", "after", "name"),
    [
        ("LIMIT = 3\n", "LIMIT = 4\n", "LIMIT"),
        ("LIMIT: int = 3\n", "LIMIT: float = 3\n", "LIMIT"),
        ("A, B = 1, 2\n", "A, B = 1, 3\n", "B"),
        ("type T = int\n", "type T = str\n", "T"),
        ("ITEMS = [1]\nITEMS += [2]\n", "ITEMS = [1]\n", "ITEMS"),
        ("X = 1\nX = 2\n", "X = 2\nX = 1\n", "X"),
        ("class K:\n    def m(self):\n        return 1\n", "class K:\n    def m(self):\n        return 2\n", "K"),
        ("class K(Base):\n    pass\n", "class K:\n    pass\n", "K"),
        ("if FLAG:\n    X = 1\n", "if not FLAG:\n    X = 1\n", "X"),
        ("if FLAG:\n    X = 1\n", "X = 1\n", "X"),
        ("app.register(f)\n", "", "app.register(f)"),
    ],
)
def test_other_module_level_changes_are_reported(check: Check, before: str, after: str, name: str) -> None:
    code, out = check({"a.py": before}, {"b.py": after})
    assert code == 1
    assert name in out


def test_vanished_name_is_reported(check: Check) -> None:
    code, out = check({"a.py": f"{_FUNCTION}\nKEPT = 1\n"}, {"a.py": "KEPT = 1\n"})
    assert code == 1
    assert "moved" in out
    assert "KEPT" not in out


def test_copy_left_behind_is_reported(check: Check) -> None:
    code, out = check({"a.py": _FUNCTION}, {"a.py": _FUNCTION, "b.py": _FUNCTION})
    assert code == 1
    assert "moved" in out


def test_one_changed_definition_of_a_repeated_name_is_reported(check: Check) -> None:
    first, second = "def run():\n    return 1\n", "def run():\n    return 2\n"
    code, out = check({"a.py": first, "b.py": second}, {"a.py": first, "c.py": second.replace("2", "3")})
    assert code == 1
    assert "run" in out


def test_repeated_names_may_move(check: Check) -> None:
    first, second = "def run():\n    return 1\n", "def run():\n    return 2\n"
    assert check({"a.py": first, "b.py": second}, {"c.py": first, "d.py": second})[0] == 0


def test_new_name_is_not_a_failure(check: Check) -> None:
    code, out = check({"a.py": _FUNCTION}, {"a.py": f"{_FUNCTION}\nADDED = 1\n"})
    assert code == 0
    assert "ADDED" in out


def test_allow_covers_only_the_given_names(check: Check) -> None:
    before = {"a.py": "X = 1\nY = 1\nZ = 1\n"}
    code, out = check(before, {"a.py": "X = 2\nZ = 2\n"}, "--allow", "X", "Y", "--allow", "Q")
    assert code == 1
    assert "changed: Z" in out
    assert "changed: X" not in out
    assert "vanished: Y" not in out


def test_all_differences_allowed_passes(check: Check) -> None:
    assert check({"a.py": "X = 1\n"}, {"a.py": "X = 2\n"}, "--allow", "X")[0] == 0


@pytest.mark.parametrize(
    ("header", "use"),
    [
        ("from bakar.a import helper", "helper"),
        ("from bakar import a", "a.helper"),
        ("from bakar import a as alias", "alias.helper"),
        ("import bakar.a", "bakar.a.helper"),
        ("import bakar.a as alias", "alias.helper"),
        ("from bakar import steps", "steps.c.helper"),
    ],
)
def test_module_qualifier_is_ignored(check: Check, header: str, use: str) -> None:
    target = "def helper():\n    return 1\n"
    before = {"a.py": f"{target}\ndef caller():\n    return helper()\n", "steps/c.py": ""}
    home = "steps/c.py" if use == "steps.c.helper" else "a.py"
    after = {"a.py": "", "steps/c.py": "", "b.py": f"{header}\ndef caller():\n    return {use}()\n", home: target}
    code, out = check(before, after)
    assert code == 0, out


def test_changed_attribute_of_a_module_is_reported(check: Check) -> None:
    head = "from bakar import a\ndef caller():\n    return a."
    before = {"a.py": "", "b.py": f"{head}one()\n"}
    assert check(before, {"a.py": "", "b.py": f"{head}two()\n"})[0] == 1


def test_qualifier_of_a_foreign_module_counts(check: Check) -> None:
    before = {"a.py": "import os\ndef f():\n    return os.getcwd()\n"}
    assert check(before, {"a.py": "from os import getcwd\ndef f():\n    return getcwd()\n"})[0] == 1


def test_qualifier_of_a_local_variable_counts(check: Check) -> None:
    """A parameter that shares its name with an imported module is no module."""
    head = "from bakar import a\ndef f(a, size):\n    return "
    before = {"a.py": "", "b.py": f"{head}a.size\n"}
    assert check(before, {"a.py": "", "b.py": f"{head}size\n"})[0] == 1


def test_local_variable_named_like_a_module_survives_a_move(check: Check) -> None:
    """The old module imports ``a`` as a module, the new one does not."""
    body = "def f(a):\n    return a.size, [a.x for a in a.items], lambda a: a.y\n"
    before = {"a.py": "", "b.py": f"from bakar import a\n{body}"}
    code, out = check(before, {"a.py": "", "c.py": body})
    assert code == 0, out


def test_module_attribute_is_not_the_local_of_that_name(check: Check) -> None:
    head = "from bakar import a\ndef f():\n    value = "
    before = {"a.py": "", "b.py": f"{head}a.value\n    return value\n"}
    assert check(before, {"a.py": "", "b.py": f"{head}value\n    return value\n"})[0] == 1


def test_assignment_through_a_module_is_not_a_local_assignment(check: Check) -> None:
    head = "from bakar import a\ndef f():\n    "
    before = {"a.py": "", "b.py": f"{head}a.STATE = 1\n"}
    assert check(before, {"a.py": "", "b.py": f"{head}STATE = 1\n"})[0] == 1


def test_assignment_through_a_module_may_change_module(check: Check) -> None:
    before = {"a.py": "", "b.py": "from bakar import a\ndef f():\n    a.STATE = 1\n"}
    after = {"a.py": "", "c.py": "", "b.py": "from bakar import c\ndef f():\n    c.STATE = 1\n"}
    assert check(before, after)[0] == 0


def test_body_import_with_new_module_path_passes(check: Check) -> None:
    before = {"a.py": "", "b.py": "def f():\n    from bakar.a import helper\n    return helper()\n"}
    after = {"steps/a.py": "", "b.py": "def f():\n    from bakar.steps.a import helper\n    return helper()\n"}
    code, out = check(before, after)
    assert code == 0, out


def test_body_import_of_a_module_is_resolved(check: Check) -> None:
    before = {"a.py": "", "b.py": "def f():\n    from bakar import a as old\n    return old.helper()\n"}
    after = {"steps/c.py": "", "b.py": "def f():\n    import bakar.steps.c\n    return bakar.steps.c.helper()\n"}
    code, out = check(before, after)
    assert code == 0, out


def test_type_checking_imports_are_ignored(check: Check) -> None:
    before = {"a.py": f"if TYPE_CHECKING:\n    from x import Y\n{_FUNCTION}"}
    code, out = check(before, {"a.py": _FUNCTION})
    assert code == 0, out


def test_unknown_base_is_an_error(check: Check, capsys: pytest.CaptureFixture[str]) -> None:
    check({"a.py": _FUNCTION}, {"a.py": _FUNCTION})
    assert checker.main(["--base", "no-such-rev"]) == 2
    assert "no-such-rev" in capsys.readouterr().err


def test_base_without_modules_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "commit", "-q", "--no-verify", "--allow-empty", "-m", "base")
    _write(tmp_path, {"a.py": _FUNCTION})
    monkeypatch.chdir(tmp_path)
    assert checker.main(["--base", "HEAD"]) == 2


def test_unparsable_module_is_an_error(check: Check) -> None:
    code, out = check({"a.py": _FUNCTION}, {"a.py": "def broken(:\n"})
    assert code == 2
    assert "a.py" in out


def test_global_left_in_the_old_module_is_reported(check: Check) -> None:
    function = "def load():\n    global _CACHE\n    _CACHE = 1\n"
    code, out = check({"a.py": f"_CACHE = None\n{function}"}, {"a.py": "_CACHE = None\n", "steps/b.py": function})
    assert code == 1, out
    assert "global left behind: load" in out


def test_global_moved_with_its_function_passes(check: Check) -> None:
    source = "_CACHE = None\ndef load():\n    global _CACHE\n    _CACHE = 1\n"
    code, out = check({"a.py": source}, {"a.py": "", "steps/b.py": source})
    assert code == 0, out


_NAMESAKES = {
    "a.py": "def helper():\n    return 1\n",
    "b.py": "def helper():\n    return 2\n",
}
_CALLER = "def caller():\n    return helper()\n"


@pytest.mark.parametrize(
    "after",
    [
        f"from bakar.b import helper\n{_CALLER}",
        "from bakar import b\ndef caller():\n    return b.helper()\n",
        "def caller():\n    from bakar.b import helper\n    return helper()\n",
    ],
)
def test_call_redirected_to_a_namesake_is_reported(check: Check, after: str) -> None:
    before = {**_NAMESAKES, "c.py": f"from bakar.a import helper\n{_CALLER}"}
    code, out = check(before, {**_NAMESAKES, "d.py": after})
    assert code == 1, out
    assert "reaches another definition: caller" in out
    assert "1 reported" in out


def test_redirected_statement_without_a_name_is_reported(check: Check) -> None:
    before = {**_NAMESAKES, "c.py": "from bakar.a import helper\napp.register(helper)\n"}
    code, out = check(before, {**_NAMESAKES, "c.py": "from bakar.b import helper\napp.register(helper)\n"})
    assert code == 1
    assert "reaches another definition: app.register(helper)\n" in out


def test_state_assigned_in_another_module_is_reported(check: Check) -> None:
    state = {"a.py": "STATE = 0\n", "b.py": "STATE = 0\n"}
    before = {**state, "c.py": "from bakar import a\ndef f():\n    a.STATE = 1\n"}
    code, out = check(before, {**state, "c.py": "from bakar import b\ndef f():\n    b.STATE = 1\n"})
    assert code == 1
    assert "reaches another definition: f" in out


def test_redirected_call_can_be_allowed(check: Check) -> None:
    before = {**_NAMESAKES, "c.py": f"from bakar.a import helper\n{_CALLER}"}
    after = {**_NAMESAKES, "c.py": f"from bakar.b import helper\n{_CALLER}"}
    code, out = check(before, after, "--allow", "caller")
    assert code == 0
    assert "1 allowed" in out


def test_function_and_its_callee_may_move_to_different_modules(check: Check) -> None:
    before = {"a.py": f"{_NAMESAKES['a.py']}{_CALLER}", "b.py": _NAMESAKES["b.py"]}
    after = {
        "a.py": "",
        "b.py": _NAMESAKES["b.py"],
        "steps/c.py": _NAMESAKES["a.py"],
        "steps/d.py": f"from bakar.steps.c import helper\n{_CALLER}",
    }
    code, out = check(before, after)
    assert code == 0, out


@pytest.mark.parametrize(("source", "expected"), [("a", 0), ("b", 1)])
def test_reexport_is_followed_to_the_definition(check: Check, source: str, expected: int) -> None:
    before = {**_NAMESAKES, "c.py": f"from bakar.a import helper\n{_CALLER}"}
    after = {
        **_NAMESAKES,
        "facade.py": f"from bakar.{source} import helper as assist\n",
        "steps/__init__.py": "from bakar.facade import assist as helper\n",
        "c.py": f"from bakar.steps import helper\n{_CALLER}",
    }
    code, out = check(before, after)
    assert code == expected, out


def test_body_import_of_a_moved_definition_passes(check: Check) -> None:
    before = {**_NAMESAKES, "c.py": "def f():\n    from bakar.a import helper\n    return helper()\n"}
    after = {
        "b.py": _NAMESAKES["b.py"],
        "steps/a.py": _NAMESAKES["a.py"],
        "c.py": "def f():\n    from bakar.steps.a import helper\n    return helper()\n",
    }
    code, out = check(before, after)
    assert code == 0, out


def test_identical_namesakes_may_both_move(check: Check) -> None:
    source = "LOG = make()\ndef use():\n    return LOG\n"
    code, out = check({"a.py": source, "b.py": source}, {"steps/a.py": source, "steps/b.py": source})
    assert code == 0, out


def _run_pair(first: str, second: str) -> Files:
    """Two modules whose ``run`` has one text and calls a different ``helper``."""
    return {
        f"{first}.py": f"{_NAMESAKES['a.py']}def run():\n    return helper()\n",
        f"{second}.py": f"{_NAMESAKES['b.py']}def run():\n    return helper()\n",
    }


@pytest.mark.parametrize(("source", "expected"), [("c", 0), ("d", 1)])
def test_moved_namesakes_are_told_apart_by_what_they_reach(check: Check, source: str, expected: int) -> None:
    use = "def use():\n    return run()\n"
    before = {**_run_pair("a", "b"), "u.py": f"from bakar.a import run\n{use}"}
    after = {**_run_pair("c", "d"), "u.py": f"from bakar.{source} import run\n{use}"}
    code, out = check(before, after)
    assert code == expected, out
    assert ("reaches another definition: use" in out) is bool(expected)


def test_namesakes_that_trade_their_callees_are_reported(check: Check) -> None:
    run = "def run():\n    return helper()\n"
    head_a, head_b = "from bakar.a import helper\n", "from bakar.b import helper\n"
    before = {**_NAMESAKES, "c.py": f"{head_a}{run}", "d.py": f"{head_b}{run}"}
    code, out = check(before, {**_NAMESAKES, "c.py": f"{head_b}{run}", "d.py": f"{head_a}{run}"})
    assert code == 1
    assert "reaches another definition: run" in out


@pytest.mark.parametrize(("source", "expected"), [("b", 0), ("a", 1)])
def test_definition_that_displaced_a_namesake_keeps_its_origin(check: Check, source: str, expected: int) -> None:
    """The two ``helper`` functions trade modules, so the caller has to follow."""
    before = {**_NAMESAKES, "c.py": f"from bakar.a import helper\n{_CALLER}"}
    after = {
        "a.py": _NAMESAKES["b.py"],
        "b.py": _NAMESAKES["a.py"],
        "c.py": f"from bakar.{source} import helper\n{_CALLER}",
    }
    code, out = check(before, after)
    assert code == expected, out


def test_callers_of_an_edited_moved_definition_are_not_reported(check: Check) -> None:
    before = {"a.py": f"{_NAMESAKES['a.py']}{_CALLER}"}
    after = {"b.py": _NAMESAKES["b.py"], "a.py": f"from bakar.b import helper\n{_CALLER}"}
    code, out = check(before, after)
    assert code == 1
    assert "changed: helper" in out
    assert "caller" not in out


_REGISTERED = "@app.command()\ndef run():\n    return 1\n"


@pytest.mark.parametrize("home", ["a.py", "steps/b.py"])
@pytest.mark.parametrize(
    ("first", "second", "verdict"),
    [
        ("LOW = 1\n", "HIGH = 2\n", "moved ahead of LOW: HIGH\n"),
        ("LOW = 1\n", _REGISTERED, "moved ahead of LOW: run\n"),
        (_REGISTERED, "LOW = 1\n", "moved ahead of run: LOW\n"),
        ("LOW = 1\n", "class K:\n    x = 1\n", "moved ahead of LOW: K\n"),
        ("app.register(f)\n", "app.register(g)\n", "moved ahead of app.register(f): app.register(g)\n"),
    ],
)
def test_reversed_import_time_statements_are_reported(
    check: Check, home: str, first: str, second: str, verdict: str
) -> None:
    code, out = check({"a.py": first + second}, {"a.py": "", home: second + first})
    assert code == 1, out
    assert verdict in out
    assert "1 reported" in out


def test_statement_moved_to_the_top_is_the_only_one_reported(check: Check) -> None:
    code, out = check({"a.py": "A = 1\nB = 2\nC = 3\n"}, {"b.py": "C = 3\nA = 1\nB = 2\n"})
    assert code == 1
    assert "moved ahead of A: C\n" in out
    assert "1 reported" in out


def test_reversed_order_can_be_allowed(check: Check) -> None:
    before, after = {"a.py": "A = 1\nB = 2\n"}, {"a.py": "B = 2\nA = 1\n"}
    code, out = check(before, after, "--allow", "B")
    assert code == 0, out
    assert "1 allowed" in out


def test_changed_statement_that_also_moved_says_both(check: Check) -> None:
    code, out = check({"a.py": "A = 1\nB = 2\n"}, {"a.py": "B = 3\nA = 1\n"})
    assert code == 1
    assert "changed, moved ahead of A: B\n" in out


def test_undecorated_functions_may_change_order(check: Check) -> None:
    f, g = "def f():\n    return 1\n", "async def g():\n    return 2\n"
    code, out = check({"a.py": f"A = 1\n{f}{g}B = 2\n"}, {"b.py": f"{g}A = 1\nB = 2\n{f}"})
    assert code == 0, out


def test_reversed_statements_in_different_modules_pass(check: Check) -> None:
    """Neither pair shares a module both before and after."""
    code, out = check({"a.py": "A = 1\nB = 2\n", "b.py": "C = 3\n"}, {"c.py": "C = 3\nB = 2\n", "d.py": "A = 1\n"})
    assert code == 0, out


def test_statements_of_two_modules_may_be_merged_in_any_order(check: Check) -> None:
    code, out = check({"a.py": "A = 1\n", "b.py": "B = 2\n"}, {"c.py": "B = 2\nA = 1\n"})
    assert code == 0, out


def test_alike_namesakes_keep_their_own_order(check: Check) -> None:
    """Which module each copy came from is unknown, so an order either one had is no reversal."""
    one, two = "A = 1\nB = 2\n", "B = 2\nA = 1\n"
    code, out = check({"a.py": one, "b.py": two}, {"c.py": one, "d.py": two})
    assert code == 0, out


_MODULE_USE = "def use():\n    return inspect(m)\n"


@pytest.mark.parametrize(("source", "expected"), [("a", 0), ("b", 1)])
@pytest.mark.parametrize("header", ["from bakar import {} as m\n", "import bakar.{} as m\n"])
def test_redirected_module_reference_is_reported(check: Check, header: str, source: str, expected: int) -> None:
    before = {**_NAMESAKES, "c.py": f"from bakar import a as m\n{_MODULE_USE}"}
    code, out = check(before, {**_NAMESAKES, "d.py": f"{header.format(source)}{_MODULE_USE}"})
    assert code == expected, out
    assert ("reaches another definition: use\n" in out) is bool(expected)


@pytest.mark.parametrize(("source", "expected"), [("a", 0), ("b", 1)])
def test_module_reference_is_followed_through_a_reexport(check: Check, source: str, expected: int) -> None:
    before = {**_NAMESAKES, "c.py": f"from bakar import a as m\n{_MODULE_USE}"}
    after = {
        **_NAMESAKES,
        "facade.py": f"from bakar import {source} as inner\n",
        "c.py": f"from bakar.facade import inner as m\n{_MODULE_USE}",
    }
    code, out = check(before, after)
    assert code == expected, out


def test_redirected_module_in_a_statement_without_a_name_is_reported(check: Check) -> None:
    before = {**_NAMESAKES, "c.py": "from bakar import a as m\napp.register(m)\n"}
    code, out = check(before, {**_NAMESAKES, "c.py": "from bakar import b as m\napp.register(m)\n"})
    assert code == 1
    assert "reaches another definition: app.register(m)\n" in out


@pytest.mark.parametrize(("source", "expected"), [("a", 0), ("b", 1)])
def test_reference_to_a_renamed_module_follows_it(check: Check, source: str, expected: int) -> None:
    before = {**_NAMESAKES, "c.py": f"from bakar import a as m\n{_MODULE_USE}"}
    after = {
        "steps/a.py": _NAMESAKES["a.py"],
        "steps/b.py": _NAMESAKES["b.py"],
        "c.py": f"from bakar.steps import {source} as m\n{_MODULE_USE}",
    }
    code, out = check(before, after)
    assert code == expected, out


def test_reference_to_a_module_that_was_split_is_reported(check: Check) -> None:
    before = {"a.py": "X = 1\nY = 2\n", "c.py": f"from bakar import a as m\n{_MODULE_USE}"}
    after = {"x.py": "X = 1\n", "y.py": "Y = 2\n", "c.py": f"from bakar import x as m\n{_MODULE_USE}"}
    code, out = check(before, after)
    assert code == 1
    assert "reaches another definition: use\n" in out


def test_references_to_identical_renamed_modules_pass(check: Check) -> None:
    before = {"a.py": "X = 1\n", "b.py": "X = 1\n", "c.py": f"from bakar import b as m\n{_MODULE_USE}"}
    after = {"steps/a.py": "X = 1\n", "steps/b.py": "X = 1\n", "c.py": f"from bakar.steps import b as m\n{_MODULE_USE}"}
    code, out = check(before, after)
    assert code == 0, out


@pytest.mark.parametrize(
    "function",
    [
        "def f(x=LIMIT):\n    return x\n",
        "def f(*, x=make()):\n    return x\n",
        "async def f(x=(1, LIMIT)):\n    return x\n",
    ],
)
def test_reversed_non_constant_default_is_reported(check: Check, function: str) -> None:
    code, out = check({"a.py": f"LIMIT = 3\n{function}"}, {"b.py": f"{function}LIMIT = 3\n"})
    assert code == 1, out
    assert "moved ahead of LIMIT: f\n" in out


def test_function_with_constant_defaults_may_change_order(check: Check) -> None:
    function = "def f(a, b=-1, c=(), *, d, e=None):\n    return LIMIT\n"
    code, out = check({"a.py": f"LIMIT = 3\n{function}"}, {"b.py": f"{function}LIMIT = 3\n"})
    assert code == 0, out


def test_module_level_assignment_through_a_moved_module_passes(check: Check) -> None:
    before = {"a.py": "STATE = 0\n", "b.py": "from bakar import a\na.STATE = 1\n"}
    after = {"steps/a.py": "STATE = 0\n", "c.py": "from bakar.steps import a\na.STATE = 1\n"}
    code, out = check(before, after)
    assert code == 0, out


def test_label_keeps_the_attribute_of_a_bakar_definition(check: Check) -> None:
    code, out = check({"a.py": "app = make()\napp.register(1)\n"}, {"a.py": "app = make()\n"})
    assert code == 1
    assert "vanished: app.register(1)\n" in out


def test_redirected_module_level_assignment_is_reported(check: Check) -> None:
    state = {"a.py": "STATE = 0\n", "b.py": "STATE = 0\n"}
    before = {**state, "c.py": "from bakar import a\na.STATE = 1\n"}
    code, out = check(before, {**state, "c.py": "from bakar import b\nb.STATE = 1\n"})
    assert code == 1
    assert "reaches another definition: <module>.STATE = 1\n" in out
