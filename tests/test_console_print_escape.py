"""Guard: no console print or log call in src/bakar interpolates unescaped runtime text."""

from __future__ import annotations

from pathlib import Path

from tests._console_sinks import find_sites

_ROOT = Path(__file__).resolve().parent.parent
_SRC = _ROOT / "src" / "bakar"


def test_no_unescaped_console_sinks() -> None:
    offenders: list[str] = []
    for path in sorted(_SRC.rglob("*.py")):
        offenders.extend(f"{path.relative_to(_ROOT)}:{line} {expr}" for line, expr in find_sites(path))
    assert not offenders, "unescaped runtime text in console print or log call:\n" + "\n".join(offenders)
