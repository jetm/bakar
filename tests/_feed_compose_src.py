"""A hand-written source channel for ``feed_compose_source`` tests.

This is a test helper module, not a test module: it holds no test functions.
The primary XML is written by hand rather than through ``tests._feed_upstream``
because the reader needs NEVRA, ``xml:base`` and arbitrary hrefs, none of which
that writer expresses.
"""

from __future__ import annotations

import gzip
import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

COMMON_NS = "http://linux.duke.edu/metadata/common"
REPO_NS = "http://linux.duke.edu/metadata/repo"


@dataclass(frozen=True, slots=True, kw_only=True)
class Pkg:
    """One package. ``href`` overrides the listed location; ``store`` False skips writing the file."""

    name: str
    version: str = "1.0"
    release: str = "r0"
    arch: str = "noarch"
    epoch: str = "0"
    content: bytes = b""
    href: str | None = None
    base: str | None = None
    store: bool = True
    checksum: str | None = None
    size: int | None = None

    @property
    def filename(self) -> str:
        return f"{self.name}-{self.version}-{self.release}.{self.arch}.rpm"

    @property
    def digest(self) -> str:
        return self.checksum or hashlib.sha256(self.content or self.name.encode()).hexdigest()


def _primary(packages: Sequence[Pkg], *, pooled_depth: int | None) -> bytes:
    lines = [f'<metadata xmlns="{COMMON_NS}" packages="{len(packages)}">']
    for pkg in packages:
        if pkg.href is not None:
            href = pkg.href
        elif pooled_depth is not None:
            href = "../" * pooled_depth + f"_pkgs/{pkg.digest[:2]}/{pkg.filename}"
        else:
            href = f"Packages/{pkg.filename}"
        base = f' xml:base="{pkg.base}"' if pkg.base else ""
        size = f'<size package="{pkg.size}"/>' if pkg.size is not None else ""
        lines.append(
            f'<package type="rpm"><name>{pkg.name}</name><arch>{pkg.arch}</arch>'
            f'<version epoch="{pkg.epoch}" ver="{pkg.version}" rel="{pkg.release}"/>'
            f'<checksum type="sha256" pkgid="YES">{pkg.digest}</checksum>'
            f'<location href="{href}"{base}/>{size}</package>'
        )
    lines.append("</metadata>")
    return "\n".join(lines).encode()


def write_repo(
    channel: Path,
    repo: str,
    packages: Sequence[Pkg],
    *,
    pooled: bool = True,
    compress: bool = True,
) -> Path:
    """Write ``channel/repo`` with a primary listing and, per package, its file; return the repo dir."""
    repo_dir = channel / repo
    repodata = repo_dir / "repodata"
    repodata.mkdir(parents=True)
    xml = _primary(packages, pooled_depth=len(repo.split("/")) if pooled else None)
    name, body = ("primary.xml.gz", gzip.compress(xml)) if compress else ("primary.xml", xml)
    (repodata / name).write_bytes(body)
    (repodata / "repomd.xml").write_text(
        f'<repomd xmlns="{REPO_NS}"><revision>1</revision>'
        f'<data type="primary"><checksum type="sha256">{hashlib.sha256(body).hexdigest()}</checksum>'
        f'<location href="repodata/{name}"/><size>{len(body)}</size><open-size>{len(xml)}</open-size></data></repomd>',
        encoding="utf-8",
    )
    for pkg in packages:
        if not pkg.store or pkg.href is not None:
            continue
        dest = channel / "_pkgs" / pkg.digest[:2] / pkg.filename if pooled else repo_dir / "Packages" / pkg.filename
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(pkg.content or pkg.name.encode())
    return repo_dir


def snapshot_tree(root: Path) -> dict[str, tuple[str, bytes | str]]:
    """Map every path under ``root`` (links included) to its kind and content or target."""
    out: dict[str, tuple[str, bytes | str]] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            out[rel] = ("link", str(path.readlink()))
        elif path.is_dir():
            out[rel] = ("dir", b"")
        else:
            out[rel] = ("file", path.read_bytes())
    return out
