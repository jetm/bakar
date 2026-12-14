"""Read kas YAML so every parse failure surfaces as one error type.

``yaml.safe_load`` fails with more than ``yaml.YAMLError``: an impossible
date or an oversized integer raises ``ValueError``, deep nesting raises
``RecursionError`` and a bad path raises ``OSError``. Callers catch
``KasYamlError`` and print its one-line message instead of a traceback.

Foundation-layer leaf: imports ``yaml`` and the standard library only.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import yaml

if TYPE_CHECKING:
    from pathlib import Path

_MAX_DETAIL = 200


class KasYamlError(ValueError):
    """A kas YAML source could not be read or parsed; the message is one line."""


def _one_line(source: str, exc: BaseException) -> str:
    detail = " ".join(str(exc).split())
    if len(detail) > _MAX_DETAIL:
        detail = detail[:_MAX_DETAIL] + "..."
    kind = type(exc).__name__
    return (
        f"{source}: cannot read kas YAML ({kind}: {detail})" if detail else f"{source}: cannot read kas YAML ({kind})"
    )


def parse_kas_yaml(text: str, *, source: str) -> object:
    """Return ``yaml.safe_load(text)`` or raise ``KasYamlError`` naming ``source``."""
    try:
        return yaml.safe_load(text)
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        raise KasYamlError(_one_line(source, exc)) from exc


def read_kas_yaml(path: Path) -> object:
    """Read ``path`` as UTF-8 and parse it; any failure raises ``KasYamlError``."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        raise KasYamlError(_one_line(str(path), exc)) from exc
    return parse_kas_yaml(text, source=str(path))
