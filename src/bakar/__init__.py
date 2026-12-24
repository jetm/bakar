"""bakar: practical kas wrapper for Yocto BSP development."""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

__version__ = "0.47.0"

# Written last into a copy that ``--on`` installs on a host; a copy without it is not run.
COPY_MARKER = "bakar-copy.json"


def running_from_dispatch_copy() -> bool:
    """Whether this process runs from a copy that another machine installed for ``--on``.

    A copy's environment is ``<copy>/tools/bakar``. It shares the user's files
    with the host's own bakar, which may be older.
    """
    parents = Path(sys.prefix).parents
    return len(parents) > 1 and (parents[1] / COPY_MARKER).is_file()


def package_files() -> list[tuple[str, bytes]]:
    """Return ``(relative POSIX path, content)`` for each file of the bakar package.

    Covers every file under the package directory (sources plus the ``overlays/``
    tree) except Python bytecode and caches. The order is that of the sorted
    ``Path`` objects, which differs from sorting the names as strings and is part
    of the value :func:`identity_of` returns.
    """
    root = Path(__file__).parent
    return [
        (path.relative_to(root).as_posix(), path.read_bytes())
        for path in sorted(root.rglob("*"))
        if path.is_file() and not ("__pycache__" in path.parts or path.suffix == ".pyc")
    ]


def identity_of(files: list[tuple[str, bytes]]) -> str:
    """Return the short content hash of ``files``, in the order given."""
    digest = hashlib.sha256()
    for name, content in files:
        digest.update(name.encode())
        digest.update(b"\0")
        digest.update(content)
        digest.update(b"\0")
    return digest.hexdigest()[:12]


def package_identity() -> str:
    """Return a short content hash of the installed bakar package.

    Two installs with byte-identical code and overlays produce the same id.
    ``bakar build --on <host>`` compares it against the remote's to refuse a
    dispatch when the remote bakar would build with different code or overlays
    (for example a stale meta-bakar-mold) - a drift the static ``__version__``
    alone cannot detect.
    """
    return identity_of(package_files())


def version_string() -> str:
    """Return the line ``bakar --version`` prints."""
    return f"bakar {__version__} ({package_identity()})"
