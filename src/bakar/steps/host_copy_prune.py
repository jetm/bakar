"""Host-free builder for the bash that lists and removes the copies of bakar on another host.

This is the only module that deletes a copy, and only ``bakar dispatch prune``
may import it: a dispatch promises never to delete anything on a host.
``host_copy_script`` describes a copy and its lock.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Literal, cast, get_args

from bakar.steps.host_copy_script import COPY_LOCK_FD, COPY_MARKER, COPY_ROOT_EXPR, copy_lock_path

CopyAction = Literal["foreign", "current", "in-use", "unused", "removed", "failed"]

_KEY = "[0-9a-f]{16}"
_ROW = "BAKAR_COPY\t"
_DONE = "BAKAR_PRUNE_DONE="


@dataclass(frozen=True, slots=True)
class CopyRow:
    """One entry of the directory of the copies.

    ``foreign`` is something bakar did not create, ``unused`` a copy that a
    removal would take. Characters of ``name`` that cannot be printed are ``?``.
    ``marker`` is None for an incomplete copy; its text comes from the host.
    """

    name: str
    action: CopyAction
    size_kib: int
    marker: dict[str, Any] | None


def prune_script(keep_key: str, *, delete: bool) -> str:
    """Return the script that lists the copies and, with ``delete``, removes the unused ones.

    Copy ``keep_key`` and a copy whose lock is held always stay. Without
    ``delete`` the script changes nothing on the host. It exits 0 also when a
    removal failed; :func:`parse_prune` reads what it prints.
    """
    if not re.fullmatch(_KEY, keep_key):
        raise ValueError(f"not a copy key of 16 hex digits: {keep_key!r}")
    lock = f'"{copy_lock_path("$root/$name")}"'
    take_lock = f"{{ exec {COPY_LOCK_FD}>>{lock}; }} 2>/dev/null && flock -n -x {COPY_LOCK_FD} 2>/dev/null"
    if delete:
        # The marker goes first, so a removal that stops halfway leaves no copy
        # that looks complete. rm inherits the lock and keeps it if this shell dies.
        unused = f"""\
if rm -f -- "$entry/{COPY_MARKER}" && rm -rf -- "$entry"; then
                action=removed
            else
                action=failed
            fi"""
    else:
        unused = "action=unused"
        # Opening a missing lock file would create it, and nobody can hold it.
        take_lock = f"[ ! -e {lock} ] || {{ {take_lock}; }}"
    return f"""\
set -u
# Byte-wise matching: the ranges below are ASCII and every row is printable ASCII.
export LC_ALL=C
root={COPY_ROOT_EXPR}
rows=0
is_copy() {{ [[ $name =~ ^{_KEY}$ ]] && [ ! -L "$entry" ] && [ -d "$entry" ]; }}
take_lock() {{ {take_lock}; }}
if [ -e "$root" ] || [ -L "$root" ]; then
    if ! {{ [ -d "$root" ] && [ -r "$root" ] && [ -x "$root" ]; }}; then
        printf 'bakar: cannot list %s\\n' "$root" >&2
        exit 1
    fi
fi
shopt -s nullglob dotglob
for entry in "$root"/*; do
    name=${{entry##*/}}
    # Lock files stay: without one, two processes could lock different files of the same name.
    if [[ $name =~ ^\\.{_KEY}\\.lock$ ]] && [ -f "$entry" ]; then continue; fi
    marker=
    size=$(du -sk -- "$entry" 2>/dev/null)
    size=${{size%%[!0-9]*}}
    if ! is_copy; then
        action=foreign
    else
        if [ -f "$entry/{COPY_MARKER}" ] && [ ! -L "$entry/{COPY_MARKER}" ]; then
            marker=$(head -c 4096 -- "$entry/{COPY_MARKER}" 2>/dev/null | tr -d '\\0')
        fi
        if [ "$name" = {keep_key} ]; then
            action=current
        elif ! take_lock; then
            action=in-use
        elif ! is_copy; then
            # Taken away, or replaced, before the lock was held.
            exec {COPY_LOCK_FD}>&-
            continue
        else
            {unused}
        fi
        exec {COPY_LOCK_FD}>&-
    fi
    name=${{name//[^[:print:]]/?}}
    marker=${{marker//[^[:print:]]/ }}
    printf 'BAKAR_COPY\\t%s\\t%s\\t%s\\t%s\\n' "$name" "$action" "${{size:-0}}" "$marker"
    rows=$((rows + 1))
done
printf '{_DONE}%s\\n' "$rows"
"""


def parse_prune(stdout: str) -> list[CopyRow]:
    """Return the rows that :func:`prune_script` printed.

    Lines before the last one that are no rows are ignored, because a login file
    on the host may print some. Raises ``ValueError`` when the listing was cut
    off or a row is malformed.
    """
    *lines, last = stdout.rstrip("\n").split("\n")
    rows = [_parse_row(line) for line in lines if line.startswith(_ROW)]
    if last != f"{_DONE}{len(rows)}":
        raise ValueError(f"incomplete listing of the copies: {len(rows)} rows, then {last!r}")
    return rows


def _parse_row(line: str) -> CopyRow:
    match line.split("\t"):
        case [_, name, action, size, marker] if action in get_args(CopyAction) and re.fullmatch("[0-9]+", size):
            return CopyRow(name, cast("CopyAction", action), int(size), _parse_marker(marker))
    raise ValueError(f"unexpected row in the listing of the copies: {line!r}")


def _parse_marker(text: str) -> dict[str, Any] | None:
    try:
        marker = json.loads(text)
    except ValueError, RecursionError:
        return None
    return marker if isinstance(marker, dict) else None
