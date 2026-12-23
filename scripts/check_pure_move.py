#!/usr/bin/env python3
"""Prove that a module split only moved code.

Compares every function, class and module-level statement under ``src/bakar``
at a base revision with the working tree, untracked modules included. Names are
matched across modules, so a verbatim move is no difference.

Ignored, because a move has to change them:

- module docstrings and every import statement, inside function bodies too
- the qualifier in ``module.attr`` when ``module`` is an imported bakar module

Not detected as a result: a call that now reaches a same-named function in a
different bakar module, or an import that binds the same name to something else.
Also not detected: a change in the order of differently named module-level
statements, so check import-time dependencies and command registration order.

Usage (from inside the repository):
    uv run python scripts/check_pure_move.py --base HEAD [--allow NAME ...]

Exit status: 0 when nothing changed or every change is allowed, 1 when a name
changed or vanished, 2 when the comparison could not be made.
"""

# The visitor methods are named by ast.NodeVisitor.
# ruff: noqa: N815

from __future__ import annotations

import argparse
import ast
import subprocess
import sys
from collections import Counter, defaultdict
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable, Sequence

_PACKAGE = "src/bakar"
_LABEL_WIDTH = 80

type _Function = ast.FunctionDef | ast.AsyncFunctionDef
type _Comprehension = ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp
# Name -> one tuple per module defining it, holding its definitions in source order.
type _Index = dict[str, Counter[tuple[str, ...]]]


class CheckError(Exception):
    """The comparison could not be made."""


class _Scope(ast.NodeVisitor):
    """The names one scope binds, without descending into nested scopes."""

    def __init__(self, modules: frozenset[str], *, is_class: bool = False) -> None:
        self.is_class = is_class
        self.bound: set[str] = set()
        self.globals: set[str] = set()
        self.nonlocals: set[str] = set()
        # Imported name -> dotted bakar module, or None when it is anything else.
        self.imports: dict[str, str | None] = {}
        self._modules = modules

    def collect(self, nodes: Iterable[ast.AST]) -> _Scope:
        for node in nodes:
            self.visit(node)
        self.bound -= self.globals | self.nonlocals
        return self

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            target = alias.name if alias.asname else alias.name.partition(".")[0]
            self.imports[alias.asname or target] = target if target in self._modules else None

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            target = f"{node.module}.{alias.name}"
            self.imports[alias.asname or alias.name] = target if target in self._modules else None

    def visit_Name(self, node: ast.Name) -> None:
        if not isinstance(node.ctx, ast.Load):
            self.bound.add(node.id)

    def visit_arg(self, node: ast.arg) -> None:
        self.bound.add(node.arg)

    def visit_Global(self, node: ast.Global) -> None:
        self.globals.update(node.names)

    def visit_Nonlocal(self, node: ast.Nonlocal) -> None:
        self.nonlocals.update(node.names)

    def _visit_definition(self, node: _Function | ast.ClassDef) -> None:
        self.bound.add(node.name)

    visit_FunctionDef = _visit_definition
    visit_AsyncFunctionDef = _visit_definition
    visit_ClassDef = _visit_definition

    def visit_Lambda(self, node: ast.Lambda) -> None:
        pass

    def visit_comprehension(self, node: ast.comprehension) -> None:
        # The target belongs to the comprehension; a walrus in the rest does not.
        for child in (node.iter, *node.ifs):
            self.visit(child)

    def _visit_named(self, node: ast.ExceptHandler | ast.MatchAs | ast.MatchStar) -> None:
        if node.name:
            self.bound.add(node.name)
        self.generic_visit(node)

    visit_ExceptHandler = _visit_named
    visit_MatchAs = _visit_named
    visit_MatchStar = _visit_named

    def visit_MatchMapping(self, node: ast.MatchMapping) -> None:
        if node.rest:
            self.bound.add(node.rest)
        self.generic_visit(node)

    def _visit_type_param(self, node: ast.TypeVar | ast.ParamSpec | ast.TypeVarTuple) -> None:
        self.bound.add(node.name)

    visit_TypeVar = _visit_type_param
    visit_ParamSpec = _visit_type_param
    visit_TypeVarTuple = _visit_type_param


class _Normalizer(ast.NodeTransformer):
    """Drop imports and reduce ``module.attr`` to ``attr`` for bakar modules.

    Names that resolve to a local binding are marked, so ``module.value`` and a
    local variable ``value`` stay different.
    """

    def __init__(self, tree: ast.Module, modules: frozenset[str]) -> None:
        self._modules = modules
        self._module_scope = _Scope(modules).collect(tree.body)
        self._locals: list[_Scope] = []

    @contextmanager
    def _scope(self, nodes: Iterable[ast.AST], *, is_class: bool = False) -> Generator[None]:
        self._locals.append(_Scope(self._modules, is_class=is_class).collect(nodes))
        try:
            yield
        finally:
            self._locals.pop()

    def _resolve(self, name: str) -> tuple[bool, str | None]:
        """Return whether *name* is a local variable, and the bakar module it names."""
        for depth, scope in enumerate(reversed(self._locals)):
            if scope.is_class and depth:
                continue
            if name in scope.globals:
                break
            if name in scope.bound:
                return True, None
            if name in scope.imports:
                return False, scope.imports[name]
        if name in self._module_scope.bound:
            return False, None
        return False, self._module_scope.imports.get(name)

    def _module_named_by(self, node: ast.expr) -> str | None:
        if isinstance(node, ast.Name):
            return self._resolve(node.id)[1]
        if isinstance(node, ast.Attribute):
            parent = self._module_named_by(node.value)
            if parent is not None and f"{parent}.{node.attr}" in self._modules:
                return f"{parent}.{node.attr}"
        return None

    def _visit_all[T: ast.AST](self, nodes: list[T]) -> list[T]:
        return [new for node in nodes if (new := self.visit(node)) is not None]

    def _drop(self, node: ast.stmt) -> None:
        return None

    visit_Import = _drop
    visit_ImportFrom = _drop

    def visit_Name(self, node: ast.Name) -> ast.expr:
        if self._resolve(node.id)[0]:
            node.id = f"{node.id} (local)"
        return node

    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        if self._module_named_by(node) is None and self._module_named_by(node.value) is not None:
            if isinstance(node.ctx, ast.Load):
                return ast.Name(id=node.attr, ctx=node.ctx)
            # Assigning a module's attribute is not assigning a variable, so keep it apart.
            node.value = ast.Name(id="<module>", ctx=ast.Load())
            return node
        return self.generic_visit(node)

    def _visit_function(self, node: _Function) -> ast.AST:
        node.decorator_list = self._visit_all(node.decorator_list)
        with self._scope(node.type_params):
            node.type_params = self._visit_all(node.type_params)
            self.visit(node.args)
            if node.returns is not None:
                node.returns = self.visit(node.returns)
            with self._scope([*_arguments(node.args), *node.body]):
                node.body = self._visit_all(node.body)
        return node

    visit_FunctionDef = _visit_function
    visit_AsyncFunctionDef = _visit_function

    def visit_Lambda(self, node: ast.Lambda) -> ast.AST:
        self.visit(node.args)
        with self._scope(_arguments(node.args)):
            node.body = self.visit(node.body)
        return node

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST:
        node.decorator_list = self._visit_all(node.decorator_list)
        with self._scope(node.type_params):
            node.type_params = self._visit_all(node.type_params)
            node.bases = self._visit_all(node.bases)
            node.keywords = self._visit_all(node.keywords)
            with self._scope(node.body, is_class=True):
                node.body = self._visit_all(node.body)
        return node

    def visit_TypeAlias(self, node: ast.TypeAlias) -> ast.AST:
        with self._scope(node.type_params):
            return self.generic_visit(node)

    def _visit_comprehension(self, node: _Comprehension) -> ast.AST:
        # The first iterable is evaluated outside the comprehension's own scope.
        first = self.visit(node.generators[0].iter)
        with self._scope([generator.target for generator in node.generators]):
            node.generators[0].iter = ast.Constant(value=None)
            self.generic_visit(node)
        node.generators[0].iter = first
        return node

    visit_ListComp = _visit_comprehension
    visit_SetComp = _visit_comprehension
    visit_GeneratorExp = _visit_comprehension
    visit_DictComp = _visit_comprehension


def _arguments(args: ast.arguments) -> list[ast.arg]:
    optional = [arg for arg in (args.vararg, args.kwarg) if arg is not None]
    return [*args.posonlyargs, *args.args, *args.kwonlyargs, *optional]


def _only_imports(statement: ast.stmt) -> bool:
    """Whether *statement* is an ``if`` block holding nothing but imports."""
    return isinstance(statement, ast.If) and all(
        isinstance(child, ast.Import | ast.ImportFrom) or _only_imports(child)
        for child in (*statement.body, *statement.orelse)
    )


def _definitions(tree: ast.Module, modules: frozenset[str]) -> dict[str, list[str]]:
    """Return the normalized dumps of each name *tree* defines, in source order.

    A name defined inside a compound statement carries the whole statement, so
    its guard is compared too. A statement that defines no name is listed under
    its own first line.
    """
    found: defaultdict[str, list[str]] = defaultdict(list)
    normalizer = _Normalizer(tree, modules)
    body = tree.body[1:] if ast.get_docstring(tree, clean=False) is not None else tree.body
    for statement in body:
        if isinstance(statement, ast.Import | ast.ImportFrom) or _only_imports(statement):
            continue
        names = _Scope(modules).collect([statement]).bound
        normalized = normalizer.visit(statement)
        dump = ast.dump(normalized)
        for name in names or {ast.unparse(normalized).strip().partition("\n")[0][:_LABEL_WIDTH]}:
            found[name].append(dump)
    return found


def _module_name(path: str) -> str:
    return path.removeprefix("src/").removesuffix(".py").removesuffix("/__init__").replace("/", ".")


def index_sources(sources: dict[str, bytes]) -> _Index:
    """Index every definition in *sources*, a mapping of repo path to content."""
    modules = frozenset(_module_name(path) for path in sources)
    index: defaultdict[str, Counter[tuple[str, ...]]] = defaultdict(Counter)
    for path, source in sources.items():
        try:
            tree = ast.parse(source, filename=path)
        except (SyntaxError, ValueError) as exc:
            msg = f"cannot parse {path}: {exc}"
            raise CheckError(msg) from exc
        for name, dumps in _definitions(tree, modules).items():
            index[name][tuple(dumps)] += 1
    return index


def _git(root: Path, *args: str) -> bytes:
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=False)
    if result.returncode != 0:
        msg = f"git {' '.join(args)}: {result.stderr.decode(errors='replace').strip()}"
        raise CheckError(msg)
    return result.stdout


def _base_sources(root: Path, rev: str) -> dict[str, bytes]:
    commit = _git(root, "rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}").decode().strip()
    listing = _git(root, "ls-tree", "-r", "-z", "--name-only", commit, "--", _PACKAGE).decode()
    paths = [path for path in listing.split("\0") if path.endswith(".py")]
    if not paths:
        msg = f"no module under {_PACKAGE} at {rev}"
        raise CheckError(msg)
    return {path: _git(root, "show", f"{commit}:{path}") for path in paths}


def _working_sources(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in sorted((root / _PACKAGE).rglob("*.py"))}


def stranded_globals(sources: dict[str, bytes]) -> set[str]:
    """Return the functions declaring a ``global`` their module never assigns at top level."""
    stranded: set[str] = set()
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    for path, source in sources.items():
        tree = ast.parse(source, filename=path)
        top = {
            node.id
            for statement in tree.body
            if not isinstance(statement, (*functions, ast.ClassDef))
            for node in ast.walk(statement)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
        }
        for node in ast.walk(tree):
            if isinstance(node, functions) and any(
                isinstance(child, ast.Global) and set(child.names) - top for child in ast.walk(node)
            ):
                stranded.add(node.name)
    return stranded


def differences(base: _Index, current: _Index) -> dict[str, str]:
    """Return a verdict for each base name whose definitions are not all intact."""
    verdicts: dict[str, str] = {}
    for name, before in base.items():
        after = current.get(name)
        if not after:
            verdicts[name] = "vanished"
        elif before - after:
            verdicts[name] = "changed"
        elif after - before:
            verdicts[name] = "extra definition"
    return verdicts


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report every bakar definition that did more than move.")
    parser.add_argument("--base", required=True, metavar="REV", help="revision to compare the working tree with")
    parser.add_argument(
        "--allow", nargs="+", action="extend", default=[], metavar="NAME", help="names meant to change or vanish"
    )
    args = parser.parse_args(argv)
    try:
        root = Path(_git(Path.cwd(), "rev-parse", "--show-toplevel").decode().rstrip("\n"))
        base_sources = _base_sources(root, args.base)
        working_sources = _working_sources(root)
        base = index_sources(base_sources)
        current = index_sources(working_sources)
    except CheckError as exc:
        print(f"check_pure_move: {exc}", file=sys.stderr)
        return 2

    verdicts = differences(base, current)
    stranded = stranded_globals(working_sources) - stranded_globals(base_sources)
    verdicts |= dict.fromkeys(stranded, "global left behind")
    reported = sorted(verdicts.keys() - set(args.allow))
    for name in reported:
        print(f"{verdicts[name]}: {name}")
    if added := sorted(current.keys() - base.keys()):
        print(f"new, not compared: {', '.join(added)}")
    print(f"{len(base)} names compared, {len(reported)} reported, {len(verdicts) - len(reported)} allowed")
    return 1 if reported else 0


if __name__ == "__main__":
    raise SystemExit(main())
