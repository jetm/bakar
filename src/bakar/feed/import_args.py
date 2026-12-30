"""Argument checks and the single error type for ``bakar feed import``.

Every import module raises :class:`ImportRefused` for an expected failure, so the
command can print one line and exit without a traceback. The repository path
reuses the mirror's confinement checks and only adds the form an import accepts.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from bakar.feed.layout import EXT_SUFFIX, TARGET_DIR
from bakar.feed_mirror_paths import UnsafePathError, validate_repo_path

if TYPE_CHECKING:
    from pathlib import Path

_REPO_FORM = f"{TARGET_DIR}/<machine>{EXT_SUFFIX}"
_LABEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

LAYOUTS = ("pooled", "self-contained")
DEFAULT_LAYOUT = "pooled"


class ImportRefused(Exception):  # noqa: N818 - the name is the import's specified error type
    """An import cannot proceed; the message is the one-line reason."""


def validate_repo(repo: str) -> str:
    """Return ``repo`` when it is a safe path of the form ``target/<machine>-ext``."""
    try:
        validate_repo_path(repo, origin="operator")
    except UnsafePathError as exc:
        raise ImportRefused(str(exc)) from exc
    segments = repo.split("/")
    machine = segments[1][: -len(EXT_SUFFIX)] if len(segments) == 2 else ""
    if len(segments) != 2 or segments[0] != TARGET_DIR or not segments[1].endswith(EXT_SUFFIX) or not machine:
        raise ImportRefused(f"repository path {repo!r} is not of the accepted form {_REPO_FORM}")
    return repo


def validate_segment(value: str, *, what: str) -> str:
    """Return ``value`` when it is one safe directory name, such as a release or a channel.

    Both are joined onto the feed root, so a ``/``, an absolute path or a ``..`` would
    send the import outside it.
    """
    if not _SEGMENT_RE.fullmatch(value):
        raise ImportRefused(
            f"{what} {value!r} must be one directory name starting with a letter or digit "
            "and holding only letters, digits, '.', '_' and '-'"
        )
    return value


def validate_layout(layout: str) -> str:
    """Return ``layout`` when it is one of :data:`LAYOUTS`."""
    if layout not in LAYOUTS:
        raise ImportRefused(f"layout {layout!r} must be one of pooled, self-contained")
    return layout


def resolve_label(source_dir: Path, label: str | None) -> str:
    """Return ``label``, or the source directory's name when none was given."""
    # Resolved so `.`, `..` and a trailing slash name the real directory, not an empty or `..` label.
    value = source_dir.resolve().name if label is None else label
    if not _LABEL_RE.fullmatch(value):
        raise ImportRefused(f"label {value!r} must be 1-64 characters from A-Z a-z 0-9 . _ -; pass a label option")
    return value
