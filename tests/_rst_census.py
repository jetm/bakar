"""Census of RST markup and angle-bracket placeholders in bakar's help screens.

Modes (run from the repo root, ``uv run python tests/_rst_census.py <mode> ...``):

- ``check <files>``: exit 1 when a command or callback docstring in any file
  holds double backticks or ``**``.
- ``snapshot <dir>``: render every help screen and write one text file each.
  Refuses a directory that already exists, so a baseline is never overwritten.
- ``compare <dir>``: exit 1 unless every rendered screen equals its snapshot
  after ``normalise`` on both sides. Passes in any rewrite state, fails when
  anything but the markup changed or a snapshot file is missing.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

HELP_ENV = {"COLUMNS": "200", "TERM": "dumb", "NO_COLOR": "1"}
_PLACEHOLDER_RE = re.compile(r"<[^<>\n]+>")


def docstring_lines(path: str | Path) -> list[str]:
    """Docstring lines with ``\\`\\``` or ``**`` in `.command()`/`.callback()` functions."""
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        is_cmd = any(
            isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr in ("command", "callback")
            for d in node.decorator_list
        )
        if not is_cmd:
            continue
        doc = ast.get_docstring(node, clean=False) or ""
        found.extend(line for line in doc.splitlines() if "``" in line or "**" in line)
    return found


def _walk(cmd, path: tuple[str, ...] = ()):
    import click

    yield path
    if isinstance(cmd, click.Group):
        for name, sub in sorted(cmd.commands.items()):
            yield from _walk(sub, (*path, name))


def screens(env: dict[str, str] | None = None) -> dict[str, str]:
    """Render every help screen through the real app, keyed by file stem."""
    import typer.main
    from typer.testing import CliRunner

    from bakar.cli import app

    runner = CliRunner()
    out: dict[str, str] = {}
    for path in _walk(typer.main.get_command(app)):
        res = runner.invoke(app, [*path, "--help"], env=env or HELP_ENV)
        if res.exit_code != 0:
            raise RuntimeError(f"--help failed for {path}: {res.output[:200]}")
        out["bakar" + "".join(f"_{p}" for p in path)] = res.output
    return out


def placeholders(rendered: dict[str, str]) -> dict[str, list[str]]:
    """Sorted set of ``<...>`` tokens per screen; screens with none are omitted."""
    result: dict[str, list[str]] = {}
    for name, text in sorted(rendered.items()):
        tokens = sorted(set(_PLACEHOLDER_RE.findall(text)))
        if tokens:
            result[name] = tokens
    return result


def normalise(text: str) -> str:
    """Collapse whitespace, turn double backticks into single, delete ``**``."""
    text = text.replace("``", "`").replace("**", "")
    return " ".join(text.split())


def _check(files: list[str]) -> int:
    bad = 0
    for f in files:
        for line in docstring_lines(f):
            print(f"{f}: {line.strip()}")
            bad += 1
    print(f"markup lines: {bad}", file=sys.stderr)
    return 1 if bad else 0


def _snapshot(directory: str) -> int:
    target = Path(directory)
    if target.exists():
        print(f"refusing to overwrite existing directory: {target}", file=sys.stderr)
        return 2
    rendered = screens()
    target.mkdir(parents=True)
    for name, text in rendered.items():
        (target / f"{name}.txt").write_text(text, encoding="utf-8")
    print(f"snapshot: {len(rendered)} screens", file=sys.stderr)
    return 0


def _compare(directory: str) -> int:
    base = Path(directory)
    rendered = screens()
    bad = 0
    for name, text in rendered.items():
        snap = base / f"{name}.txt"
        if not snap.is_file():
            print(f"missing snapshot: {name}")
            bad += 1
        elif normalise(snap.read_text(encoding="utf-8")) != normalise(text):
            print(f"differs: {name}")
            bad += 1
    print(f"compared {len(rendered)} screens, {bad} bad", file=sys.stderr)
    return 1 if bad else 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args or args[0] not in ("check", "snapshot", "compare"):
        print("usage: _rst_census.py check <files> | snapshot <dir> | compare <dir>", file=sys.stderr)
        return 2
    mode, rest = args[0], args[1:]
    if mode == "check":
        return _check(rest)
    if len(rest) != 1:
        print(f"{mode} takes exactly one directory", file=sys.stderr)
        return 2
    return _snapshot(rest[0]) if mode == "snapshot" else _compare(rest[0])


if __name__ == "__main__":
    sys.exit(main())
