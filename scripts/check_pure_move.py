#!/usr/bin/env python3
"""Prove that a module split only moved code.

Compares every function, class and module-level statement under ``src/bakar``
at a base revision with the working tree, untracked modules included. Names are
matched across modules, so a verbatim move is no difference.

Ignored, because a move has to change them:

- module docstrings and every import statement, inside function bodies too
- the qualifier in ``module.attr`` when ``module`` is an imported bakar module

Every name is followed through imports, ``module.attr`` and re-exports to the
bakar module that defines it, so a call that now reaches a same-named function
elsewhere is reported. A name that stands for a bakar module itself is followed
the same way. Both sides are compared by the module a definition had at the base
revision, so moving the function that is called is no difference, and neither is
renaming a module.

Statements that run at import, which is all but imports, the docstring and
functions without a decorator or a non-constant default value, have to keep their
order when they came from one module and still share one. The one that overtook
another is reported.

Not detected: an import from outside bakar that binds the same name to something
else.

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
import re
import subprocess
import sys
from collections import Counter, defaultdict
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable, Sequence

_PACKAGE = "src/bakar"
_LABEL_WIDTH = 80

type _Function = ast.FunctionDef | ast.AsyncFunctionDef
type _Comprehension = ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp
# Name -> module defining it -> the dumps of its definitions there, in source order.
type _Index = dict[str, dict[str, tuple[str, ...]]]
# (module, name) -> the base modules the definition may come from.
type _Origins = dict[tuple[str, str], tuple[str, ...]]
# Module -> (name, which of its definitions there) -> position, for the statements that run at import.
type _Order = dict[str, dict[tuple[str, int], int]]

# Stands for a module itself where a definition's name is expected; no identifier can equal it.
_MODULE = "<module>"
# "@" cannot occur in an identifier, so a dump holds it in a name only where the normalizer put it.
_REFERENCE = re.compile(rf"(Name\(id='[^' ]+) @([\w.]+)\.(\w+|{_MODULE})'")


class CheckError(Exception):
    """The comparison could not be made."""


class _Contents(NamedTuple):
    """What one revision defines, and the order in which its modules run."""

    index: _Index
    order: _Order


class _Scope(ast.NodeVisitor):
    """The names one scope binds, without descending into nested scopes."""

    def __init__(self, *, is_class: bool = False) -> None:
        self.is_class = is_class
        self.bound: set[str] = set()
        self.globals: set[str] = set()
        self.nonlocals: set[str] = set()
        # Imported name -> dotted path of what it names.
        self.imports: dict[str, str] = {}

    def collect(self, nodes: Iterable[ast.AST]) -> _Scope:
        for node in nodes:
            self.visit(node)
        self.bound -= self.globals | self.nonlocals
        return self

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            target = alias.name if alias.asname else alias.name.partition(".")[0]
            self.imports[alias.asname or target] = target

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            self.imports[alias.asname or alias.name] = f"{node.module}.{alias.name}"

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


class _Revision:
    """Every bakar module of one revision."""

    def __init__(self, sources: dict[str, bytes]) -> None:
        self.trees: dict[str, ast.Module] = {}
        for path, source in sources.items():
            try:
                self.trees[_module_name(path)] = ast.parse(source, filename=path)
            except (SyntaxError, ValueError) as exc:
                msg = f"cannot parse {path}: {exc}"
                raise CheckError(msg) from exc
        self.scopes = {module: _Scope().collect(tree.body) for module, tree in self.trees.items()}

    def definer(self, module: str, name: str) -> str | None:
        """Return the dotted path of the definition *name* reaches in *module*, or None outside bakar.

        A name imported for a module reaches that module's ``<module>``.
        """
        seen: set[tuple[str, str]] = set()
        while (module, name) not in seen and (scope := self.scopes.get(module)) is not None:
            if name in scope.bound:
                return f"{module}.{name}"
            seen.add((module, name))
            target = scope.imports.get(name, "")
            if target in self.trees:
                return f"{target}.{_MODULE}"
            module, _, name = target.rpartition(".")
        return None


class _Normalizer(ast.NodeTransformer):
    """Drop imports and reduce ``module.attr`` to ``attr`` for bakar modules.

    Names that resolve to a local binding are marked, so ``module.value`` and a
    local variable ``value`` stay different. Names that reach a definition in
    bakar, or one of its modules, carry its dotted path.
    """

    def __init__(self, revision: _Revision, module: str) -> None:
        self._revision = revision
        self._module = module
        self._module_scope = revision.scopes[module]
        self._locals: list[_Scope] = []

    @contextmanager
    def _scope(self, nodes: Iterable[ast.AST], *, is_class: bool = False) -> Generator[None]:
        self._locals.append(_Scope(is_class=is_class).collect(nodes))
        try:
            yield
        finally:
            self._locals.pop()

    def _resolve(self, name: str) -> tuple[bool, str | None]:
        """Return whether *name* is a local variable, and the dotted path it was imported from."""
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
            target = self._resolve(node.id)[1]
            return target if target in self._revision.trees else None
        if isinstance(node, ast.Attribute):
            parent = self._module_named_by(node.value)
            if parent is not None and f"{parent}.{node.attr}" in self._revision.trees:
                return f"{parent}.{node.attr}"
        return None

    def _reference(self, label: str, module: str, name: str) -> str:
        """Return *label* with the definition that *name* reaches in *module*, if bakar has it."""
        definition = self._revision.definer(module, name)
        return label if definition is None else f"{label} @{definition}"

    def _visit_all[T: ast.AST](self, nodes: list[T]) -> list[T]:
        return [new for node in nodes if (new := self.visit(node)) is not None]

    def _drop(self, node: ast.stmt) -> None:
        return None

    visit_Import = _drop
    visit_ImportFrom = _drop

    def visit_Name(self, node: ast.Name) -> ast.expr:
        is_local, target = self._resolve(node.id)
        if is_local:
            node.id = f"{node.id} (local)"
        elif target is None:
            node.id = self._reference(node.id, self._module, node.id)
        elif target in self._revision.trees:
            node.id = f"{node.id} @{target}.{_MODULE}"
        else:
            module, _, name = target.rpartition(".")
            node.id = self._reference(node.id, module, name)
        return node

    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        if self._module_named_by(node) is None and (module := self._module_named_by(node.value)) is not None:
            if isinstance(node.ctx, ast.Load):
                return ast.Name(id=self._reference(node.attr, module, node.attr), ctx=node.ctx)
            # Assigning a module's attribute is not assigning a variable, so keep it apart.
            node.value = ast.Name(id=self._reference(_MODULE, module, node.attr), ctx=ast.Load())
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


def _is_constant(node: ast.expr) -> bool:
    try:
        ast.literal_eval(node)
    except ValueError, TypeError:
        return False
    return True


def _runs_at_import(statement: ast.stmt) -> bool:
    if not isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef):
        return True
    defaults = [*statement.args.defaults, *statement.args.kw_defaults]
    return bool(statement.decorator_list) or not all(node is None or _is_constant(node) for node in defaults)


def _definitions(revision: _Revision, module: str) -> tuple[dict[str, list[str]], dict[tuple[str, int], int]]:
    """Return the normalized dumps of each name *module* defines, in source order, and its import order.

    A name defined inside a compound statement carries the whole statement, so
    its guard is compared too. A statement that defines no name is listed under
    its own first line.
    """
    found: defaultdict[str, list[str]] = defaultdict(list)
    order: dict[tuple[str, int], int] = {}
    tree = revision.trees[module]
    normalizer = _Normalizer(revision, module)
    body = tree.body[1:] if ast.get_docstring(tree, clean=False) is not None else tree.body
    for position, statement in enumerate(body):
        if isinstance(statement, ast.Import | ast.ImportFrom) or _only_imports(statement):
            continue
        names = _Scope().collect([statement]).bound
        normalized = normalizer.visit(statement)
        dump = ast.dump(normalized)
        if not names:
            for node in ast.walk(normalized):
                if isinstance(node, ast.Name):
                    node.id = node.id.partition(" @")[0]
            names = {ast.unparse(normalized).strip().partition("\n")[0][:_LABEL_WIDTH]}
        for name in sorted(names):
            if _runs_at_import(statement):
                order[name, len(found[name])] = position
            found[name].append(dump)
    return found, order


def _module_name(path: str) -> str:
    return path.removeprefix("src/").removesuffix(".py").removesuffix("/__init__").replace("/", ".")


def index_sources(sources: dict[str, bytes]) -> _Contents:
    """Index every definition in *sources*, a mapping of repo path to content."""
    revision = _Revision(sources)
    index: defaultdict[str, dict[str, tuple[str, ...]]] = defaultdict(dict)
    order: _Order = {}
    for module in revision.trees:
        found, order[module] = _definitions(revision, module)
        for name, dumps in found.items():
            index[name][module] = tuple(dumps)
    return _Contents(index, order)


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


def _plain(index: _Index) -> _Index:
    """Return *index* without the definitions its names reach."""
    return {
        name: {module: tuple(_REFERENCE.sub(r"\1'", dump) for dump in dumps) for module, dumps in modules.items()}
        for name, modules in index.items()
    }


def _with_origins(index: _Index, origins: _Origins) -> _Index:
    """Return *index* with each reached definition named by its base module."""

    def rename(match: re.Match[str]) -> str:
        head, module, name = match.groups()
        return f"{head} @{origins.get((module, name), (module,))[0]}.{name}'"

    return {
        name: {module: tuple(_REFERENCE.sub(rename, dump) for dump in dumps) for module, dumps in modules.items()}
        for name, modules in index.items()
    }


def _first_origins(base: _Index, current: _Index) -> _Origins:
    """Map each current definition to the base modules it may come from, by its own text."""
    origins: _Origins = {}
    for name, now in current.items():
        was = base.get(name, {})
        displaced = [module for module, dumps in was.items() if now.get(module) != dumps]
        gone = [module for module in displaced if module not in now]
        for module, dumps in now.items():
            origins[module, name] = (module,)
            if was.get(module) == dumps:
                continue
            if same := tuple(source for source in displaced if was[source] == dumps):
                origins[module, name] = same
            elif module not in was and len(gone) == 1:
                # Moved and edited: the edit is reported for this name, not for its callers.
                origins[module, name] = (gone[0],)
    return origins


def _module_origins(base: _Contents, current: _Contents, origins: _Origins) -> _Origins:
    """Map each new module to the vanished base modules whose every definition it holds."""
    held: defaultdict[str, set[tuple[str, str]]] = defaultdict(set)
    for (module, name), sources in origins.items():
        held[module].update((source, name) for source in sources)
    wanted: defaultdict[str, set[tuple[str, str]]] = defaultdict(set)
    for name, modules in base.index.items():
        for source in modules.keys() - current.order.keys():
            wanted[source].add((source, name))
    found: _Origins = {}
    for module in current.order.keys() - base.order.keys():
        if sources := tuple(sorted(source for source, names in wanted.items() if names <= held[module])):
            found[module, _MODULE] = sources
    return found


def _resolve_origins(base: _Contents, current: _Contents) -> tuple[_Index, _Index, _Origins, _Origins]:
    """Return both indexes with references named by base module, and the origins used for each.

    Namesakes with one text that all moved are told apart by what they reach,
    which can tell their callers apart in turn. Those that stay alike count as
    one definition, named by the first of their modules.
    """
    origins = _first_origins(_plain(base.index), _plain(current.index))
    while True:
        reached = origins | _module_origins(base, current, origins)
        alike: _Origins = {(source, name): group for (_, name), group in reached.items() for source in group}
        before, after = _with_origins(base.index, alike), _with_origins(current.index, reached)
        narrowed = dict(origins)
        for (module, name), group in origins.items():
            if len(group) > 1:
                same = tuple(source for source in group if before[name][source] == after[name][module])
                narrowed[module, name] = same or group
        if narrowed == origins:
            return before, after, alike, origins
        origins = narrowed


def _by_origin(name: str, index: _Index, origins: _Origins) -> Counter[tuple[str, tuple[str, ...]]]:
    return Counter((origins.get((module, name), (module,))[0], dumps) for module, dumps in index[name].items())


def _moved_ahead(base: _Order, current: _Order, origins: _Origins) -> dict[str, str]:
    """Map each name that now runs before a statement it used to follow to the first such statement.

    Two statements are compared when they share a module in both trees. If their
    base module is ambiguous, the order has to be reversed in every candidate.
    """
    moved: dict[str, str] = {}
    for module, statements in current.items():
        placed = [
            (
                name,
                {
                    source: base[source][name, nth]
                    for source in origins[module, name]
                    if (name, nth) in base.get(source, {})
                },
            )
            for name, nth in statements
        ]
        for place, (name, was) in enumerate(placed):
            for other, other_was in placed[place + 1 :]:
                shared = was.keys() & other_was.keys()
                if shared and all(was[source] > other_was[source] for source in shared):
                    moved.setdefault(name, other)
                    break
    return moved


def differences(base: _Contents, current: _Contents) -> dict[str, str]:
    """Return a verdict for each base name whose definitions are not all intact and in order."""
    verdicts: dict[str, str] = {}
    plain_base, plain_current = _plain(base.index), _plain(current.index)
    resolved_base, resolved_current, base_origins, origins = _resolve_origins(base, current)
    for name, modules in plain_base.items():
        before = Counter(modules.values())
        after = Counter(plain_current.get(name, {}).values())
        if not after:
            verdicts[name] = "vanished"
        elif before - after:
            verdicts[name] = "changed"
        elif after - before:
            verdicts[name] = "extra definition"
        elif _by_origin(name, resolved_base, base_origins) != _by_origin(name, resolved_current, origins):
            verdicts[name] = "reaches another definition"
    for name, other in _moved_ahead(base.order, current.order, origins).items():
        verdict = f"moved ahead of {other}"
        verdicts[name] = f"{verdicts[name]}, {verdict}" if name in verdicts else verdict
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
    if added := sorted(current.index.keys() - base.index.keys()):
        print(f"new, not compared: {', '.join(added)}")
    print(f"{len(base.index)} names compared, {len(reported)} reported, {len(verdicts) - len(reported)} allowed")
    return 1 if reported else 0


if __name__ == "__main__":
    raise SystemExit(main())
