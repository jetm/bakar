"""Atomic text-file replacement (standard library only, imports nothing from bakar)."""

from __future__ import annotations

import os
import uuid
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


def atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` so a reader never sees a truncated file.

    The text goes to a uniquely named temporary file in the target's directory,
    then ``os.replace`` swaps it in. The temporary file is created with mode
    0o666 so the umask applies exactly as for ``Path.write_text``
    (``tempfile.mkstemp`` would make it owner-only and change what a file
    server hands out). On any failure the temporary file is removed and the
    error re-raised.

    This survives a process crash and concurrent readers. There is no fsync,
    so it does not survive a power loss.
    """
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
