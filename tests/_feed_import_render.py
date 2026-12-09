"""A stand-in for ``bakar.feed.render_repo`` used by the import tests.

Mimics the real renderer's observed behaviour: staged RPMs are copied into
``<channel_root>/_pkgs/<aa>/<sha>.rpm`` when absent, a ``repodata/repomd.xml``
is written under ``<channel_root>/<subpath>/``, and files from an earlier
generation are never removed.
"""

from __future__ import annotations

import hashlib
import shutil
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

REPOMD = (
    '<?xml version="1.0"?>\n<repomd xmlns="http://linux.duke.edu/metadata/repo"><revision>{rev}</revision></repomd>\n'
)


class FakeRender:
    """Callable replacement for ``render_repo``; records its calls."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Path | str]] = []
        self.before_render = None

    def __call__(self, *, scripts: Path, staged: Path, channel_root: Path, subpath: str) -> None:
        self.calls.append({"scripts": scripts, "staged": staged, "channel_root": channel_root, "subpath": subpath})
        if self.before_render is not None:
            self.before_render(channel_root / subpath)
        digests = []
        for rpm in sorted(staged.glob("*.rpm")):
            sha = hashlib.sha256(rpm.read_bytes()).hexdigest()
            digests.append(sha)
            dest = channel_root / "_pkgs" / sha[:2] / f"{sha}.rpm"
            if not dest.exists():
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(rpm, dest)
        repodata = channel_root / subpath / "repodata"
        repodata.mkdir(parents=True, exist_ok=True)
        rev = hashlib.sha256("".join(digests).encode()).hexdigest()[:12]
        (repodata / "repomd.xml").write_text(REPOMD.format(rev=rev))
