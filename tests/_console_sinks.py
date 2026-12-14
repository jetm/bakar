"""Scan source files for rich-markup sinks that print unescaped runtime text.

A site is a call, without ``markup=False``, to ``.print`` on a console-like
name or to a log method on a log-like name, whose first argument is an
f-string formatting a risky name outside ``escape``/``markup_safe``/``neutralize``/``_plain``,
or a bare name assigned from such an f-string in the same file.

Usage: python tests/_console_sinks.py [PATH ...]
With no paths it scans src/bakar. Prints ``file:line expr`` per site; exits 1
when any site exists, 0 when none.
"""

import ast
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent

_PRINT = {"console", "err", "out", "err_console", "stderr_console"}
_LOG = {"log", "logger", "_log"}
_LOG_METHODS = {"info", "warning", "error", "debug", "log", "exception", "critical"}
_RISKY = {
    "exc",
    "e",
    "err",
    "error",
    "msg",
    "message",
    "detail",
    "reason",
    "host",
    "pattern",
    "text",
    "line",
    "output",
    "stderr",
    "stdout",
    "warning",
    "problem",
    "hint",
    "note",
    "why",
    "cause",
    "family",
    "addr",
    "label",
    "target_desc",
    "command",
    "cmd",
    "key",
    "value",
    "target",
    "name",
}
_SAFE = {"escape", "markup_safe", "neutralize", "_plain"}


def _names(expr: ast.AST) -> set[str]:
    found = {n.id for n in ast.walk(expr) if isinstance(n, ast.Name)}
    found |= {n.attr for n in ast.walk(expr) if isinstance(n, ast.Attribute)}
    return found


def _risky_fstring(node: ast.AST) -> bool:
    if not isinstance(node, ast.JoinedStr):
        return False
    for part in node.values:
        if not isinstance(part, ast.FormattedValue):
            continue
        expr = part.value
        if isinstance(expr, ast.Call):
            func = expr.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name in _SAFE:
                continue
        if _names(expr) & _RISKY:
            return True
    return False


def _is_sink(call: ast.Call) -> bool:
    func = call.func
    if not isinstance(func, ast.Attribute) or not call.args:
        return False
    base = func.value
    base_name = base.id if isinstance(base, ast.Name) else getattr(base, "attr", "")
    is_print = func.attr == "print" and base_name in _PRINT
    is_log = func.attr in _LOG_METHODS and base_name in _LOG
    if not (is_print or is_log):
        return False
    return not any(kw.arg == "markup" and getattr(kw.value, "value", None) is False for kw in call.keywords)


def find_sites(path: str | Path) -> list[tuple[int, str]]:
    """Return sorted ``(line, expr)`` pairs for every flagged call in ``path``."""
    tree = ast.parse(Path(path).read_text())
    sites: dict[int, str] = {}
    for scope in ast.walk(tree):
        if not isinstance(scope, ast.FunctionDef | ast.AsyncFunctionDef | ast.Module):
            continue
        tainted: set[str] = set()
        for node in ast.walk(scope):
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and _risky_fstring(node.value)
            ):
                tainted.add(node.targets[0].id)
            elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name) and _risky_fstring(node.value):
                tainted.add(node.target.id)
        for node in ast.walk(scope):
            if not (isinstance(node, ast.Call) and _is_sink(node)):
                continue
            arg = node.args[0]
            if _risky_fstring(arg) or (isinstance(arg, ast.Name) and arg.id in tainted):
                sites.setdefault(node.lineno, ast.unparse(arg))
    return sorted(sites.items())


def _expand(paths: list[str]) -> list[Path]:
    files: list[Path] = []
    for raw in paths:
        p = Path(raw)
        files.extend(sorted(p.rglob("*.py")) if p.is_dir() else [p])
    return files


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        args = [str(_ROOT / "src" / "bakar")]
    total = 0
    for path in _expand(args):
        try:
            shown = path.resolve().relative_to(_ROOT)
        except ValueError:
            shown = path
        for line, expr in find_sites(path):
            print(f"{shown}:{line} {expr}")
            total += 1
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())
