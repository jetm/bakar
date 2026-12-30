"""Stand-ins for the programs a feed sync starts.

``FakeScripts`` replaces ``subprocess.run`` and behaves like meta-avocado's
``repo-stage-rpms.sh`` and ``render-pool-local.py`` and like ``createrepo_c``,
so a test can run a real sync with no packaging tool and no checkout. Package
metadata comes from the file name, not from the file's content.

This is a test helper module, not a test module: it holds no test functions.
"""

from __future__ import annotations

import gzip
import hashlib
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bakar.feed import selfcontained as feed_selfcontained
from bakar.feed.compose_source import primary_entries
from tests._feed_compose_src import REPO_NS, Pkg, _primary

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    import pytest


def make_rpm(  # noqa: PLR0913 - one keyword per part of the file name, plus the content
    directory: Path,
    name: str,
    *,
    version: str = "1.0",
    release: str = "r0",
    arch: str = "noarch",
    content: bytes = b"",
) -> Path:
    """Write a stand-in package file; without ``content`` it holds its file name, so no two share a checksum."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}-{version}-{release}.{arch}.rpm"
    path.write_bytes(content or path.name.encode())
    return path


def listed(repo_dir: Path) -> list[str]:
    """Return the sorted package file names a repository lists.

    The names are rebuilt from each entry, because a pooled location names the
    file by its checksum.
    """
    return sorted(f"{e.name}-{e.version}-{e.release}.{e.arch}.rpm" for e in primary_entries(repo_dir, repo_dir.name))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _pkg(rpm: Path, href: str) -> Pkg:
    stem, arch = rpm.name.removesuffix(".rpm").rsplit(".", 1)
    name, version, release = stem.rsplit("-", 2)
    return Pkg(
        name=name,
        version=version,
        release=release,
        arch=arch,
        checksum=_sha256(rpm),
        href=href,
        size=rpm.stat().st_size,
    )


def _rpms(root: Path) -> list[Path]:
    """The packages below ``root``; a link that points nowhere is skipped, as ``createrepo_c`` 1.2.6 does."""
    return sorted(p for p in root.rglob("*.rpm") if p.is_file())


def _write_repodata(repo_dir: Path, packages: Sequence[Pkg]) -> None:
    repodata = repo_dir / "repodata"
    repodata.mkdir(parents=True, exist_ok=True)
    xml = _primary(packages, pooled_depth=None)
    body = gzip.compress(xml, mtime=0)
    digest = hashlib.sha256(body).hexdigest()
    name = f"{digest}-primary.xml.gz"
    (repodata / name).write_bytes(body)
    # Last, and into the same file: the listing it names is already on disk.
    (repodata / "repomd.xml").write_text(
        f'<repomd xmlns="{REPO_NS}"><revision>1</revision>'
        f'<data type="primary"><checksum type="sha256">{digest}</checksum>'
        f'<location href="repodata/{name}"/><size>{len(body)}</size><open-size>{len(xml)}</open-size></data></repomd>',
        encoding="utf-8",
    )


def _index(repo_dir: Path, rpms: Iterable[Path]) -> None:
    """Index ``rpms`` as ``createrepo_c`` does: locations relative to ``repo_dir``, old metadata replaced."""
    packages = [_pkg(rpm, rpm.relative_to(repo_dir).as_posix()) for rpm in rpms]
    shutil.rmtree(repo_dir / "repodata", ignore_errors=True)
    _write_repodata(repo_dir, packages)


def fake_createrepo(repo_dir: Path, pkglist: Path, timeout: float) -> None:
    """Replace ``feed_selfcontained._run_createrepo``: list exactly the files in ``pkglist``."""
    _index(repo_dir, [repo_dir / line for line in pkglist.read_text().splitlines()])


class FakeScripts:
    """Callable replacement for ``subprocess.run``; records every argv in ``calls``.

    ``fail_on`` is the 1-based number of the call that fails. With ``short_pool``
    set, a failing render first leaves half a new package in the pool.
    """

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.fail_on: int | None = None
        self.short_pool = False
        self.before_render: Callable[[str, Path], None] | None = None

    def __call__(self, argv: Sequence[str | Path], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        command = [str(a) for a in argv]
        self.calls.append(command)
        failing = len(self.calls) == self.fail_on
        match Path(command[0]).name:
            case "render-pool-local.py":
                self._render(command, failing=failing)
            case "repo-stage-rpms.sh":
                if not failing:
                    self._stage(command)
            case "createrepo_c":
                if not failing:
                    self._createrepo(command)
            case _:
                raise AssertionError(f"unexpected program: {command}")
        if failing:
            raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 0, "", "")

    def _createrepo(self, command: list[str]) -> None:
        repo_dir = Path(command[-1])
        if not repo_dir.is_dir():
            raise subprocess.CalledProcessError(1, command)
        _index(repo_dir, _rpms(repo_dir))

    def _stage(self, command: list[str]) -> None:
        deploy, stage, releasever = Path(command[1]), Path(command[2]), command[3]
        repo_map = deploy / "avocado-repo.map"
        if not repo_map.is_file():
            raise subprocess.CalledProcessError(1, command)
        for line in repo_map.read_text().splitlines():
            key, _, value = line.partition("=")
            value = value.replace("$releasever", releasever)
            source = deploy / key
            if not key or not value or key == "repo" or not source.is_dir():
                continue
            target = stage / value
            target.mkdir(parents=True, exist_ok=True)
            for path in sorted(source.rglob("*")):
                dest = target / path.relative_to(source)
                if path.is_dir() and not path.is_symlink():
                    dest.mkdir(exist_ok=True)
                    continue
                # Like tar: a link is copied as a link, and an existing entry is replaced, not written through.
                dest.unlink(missing_ok=True)
                shutil.copy2(path, dest, follow_symlinks=False)

    def _render(self, command: list[str], *, failing: bool) -> None:
        options = dict(zip(command[1::2], command[2::2], strict=True))
        staged, channel = Path(options["--staged"]), Path(options["--channel-root"])
        subpath = options["--subpath"].strip("/")
        if self.before_render is not None:
            self.before_render(subpath, staged)
        if failing:
            if self.short_pool:
                self._leave_short_file(staged, channel)
            return
        if not staged.is_dir():
            raise subprocess.CalledProcessError(1, command)
        # A dead link named *.rpm still counts here, so it renders an empty listing.
        if not any(staged.rglob("*.rpm")):
            return
        up = "../" * len(subpath.split("/"))
        packages = []
        for rpm in _rpms(staged):
            digest = _sha256(rpm)
            pooled = channel / "_pkgs" / digest[:2] / f"{digest}.rpm"
            if not pooled.exists():
                pooled.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(rpm, pooled)
            packages.append(_pkg(rpm, f"{up}_pkgs/{digest[:2]}/{digest}.rpm"))
        _write_repodata(channel / subpath, packages)

    def _leave_short_file(self, staged: Path, channel: Path) -> None:
        """Leave the first half of one not yet pooled package under its final pool name."""
        for rpm in _rpms(staged):
            digest = _sha256(rpm)
            pooled = channel / "_pkgs" / digest[:2] / f"{digest}.rpm"
            if not pooled.exists():
                data = rpm.read_bytes()
                pooled.parent.mkdir(parents=True, exist_ok=True)
                pooled.write_bytes(data[: len(data) // 2])
                return


def install(monkeypatch: pytest.MonkeyPatch) -> FakeScripts:
    """Replace ``subprocess.run`` and the ``Popen``-based ``createrepo_c`` call."""
    scripts = FakeScripts()
    monkeypatch.setattr(subprocess, "run", scripts)
    monkeypatch.setattr(feed_selfcontained, "_run_createrepo", fake_createrepo)
    return scripts
