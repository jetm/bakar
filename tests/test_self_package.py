"""The running bakar as a wheel, and the key that names it."""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import io
import sys
import zipfile
from typing import TYPE_CHECKING

import pytest

import bakar
from bakar import self_package
from bakar.self_package import SelfPackage, SelfPackError, copy_key, running

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

pytestmark = pytest.mark.unit

ENTRY_POINTS = "[console_scripts]\nbakar = bakar.cli:main\n"


@pytest.fixture(autouse=True)
def fresh_cache() -> Iterator[None]:
    running.cache_clear()
    yield
    running.cache_clear()


def _package(**changes: object) -> SelfPackage:
    base = SelfPackage(
        label="bakar 1.0 (0123456789ab)",
        identity="0123456789ab",
        python="3.15",
        pins=("click==8.4", "rich==15.0"),
        dist_version="1.0",
        files=(("__init__.py", b"x = 1\n"), ("overlays/o.bbclass", b"FOO = 'a'\n")),
        metadata=b"Metadata-Version: 2.4\nName: bakar\nVersion: 1.0\n",
        entry_points=ENTRY_POINTS.encode(),
    )
    return dataclasses.replace(base, **changes)


def _install(site: Path, name: str, version: str, requires: tuple[str, ...] = ()) -> Path:
    """Write the install metadata of one distribution into ``site``."""
    info = site / f"{name.replace('-', '_')}-{version}.dist-info"
    info.mkdir(parents=True)
    lines = ["Metadata-Version: 2.4", f"Name: {name}", f"Version: {version}"]
    lines += [f"Requires-Dist: {req}" for req in requires]
    (info / "METADATA").write_text("\n".join(lines) + "\n")
    if name == "bakar":
        (info / "entry_points.txt").write_text(ENTRY_POINTS)
    return info


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An environment whose only distributions are the ones a test installs."""
    root = tmp_path / "site"
    root.mkdir()
    monkeypatch.setattr(sys, "path", [str(root)])
    return root


# --- copy_key ---------------------------------------------------------------


def test_copy_key_hashes_identity_python_and_sorted_pins() -> None:
    expected = hashlib.sha256(b"abc\n3.15\na==1\nb==2").hexdigest()[:16]

    assert copy_key("abc", "3.15", ["b==2", "a==1"]) == expected


@pytest.mark.parametrize(
    "changes",
    [
        {"identity": "ba9876543210"},
        {"python": "3.14"},
        {"pins": ("click==8.4", "rich==15.1")},
        {"pins": ("click==8.4",)},
    ],
)
def test_key_changes_with_each_input(changes: dict[str, object]) -> None:
    assert _package(**changes).key != _package().key


# --- wheel ------------------------------------------------------------------


def test_wheel_layout_and_record() -> None:
    package = _package()

    with zipfile.ZipFile(io.BytesIO(package.wheel())) as archive:
        content = {name: archive.read(name) for name in archive.namelist()}

    info = "bakar-1.0.dist-info"
    record = content.pop(f"{info}/RECORD").decode()
    assert content.keys() == {
        "bakar/__init__.py",
        "bakar/overlays/o.bbclass",
        f"{info}/METADATA",
        f"{info}/entry_points.txt",
        f"{info}/WHEEL",
    }
    assert content[f"{info}/METADATA"] == package.metadata
    assert content[f"{info}/entry_points.txt"] == package.entry_points
    wheel_lines = content[f"{info}/WHEEL"].decode().splitlines()
    assert "Root-Is-Purelib: true" in wheel_lines
    assert "Tag: py3-none-any" in wheel_lines

    expected = {f"{info}/RECORD,,"}
    for name, data in content.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        expected.add(f"{name},sha256={digest},{len(data)}")
    assert set(record.splitlines()) == expected


def test_wheel_bytes_do_not_depend_on_the_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    first = _package().wheel()
    monkeypatch.setattr("time.time", lambda: 2_000_000_000.0)

    assert _package().wheel() == first


def test_wheel_name() -> None:
    assert _package().wheel_name == "bakar-1.0-py3-none-any.whl"


def test_repr_leaves_out_the_bytes() -> None:
    text = repr(_package())

    assert "pins=" in text
    assert not any(field in text for field in ("files=", "metadata=", "entry_points="))


# --- running() on this environment -------------------------------------------


def test_running_describes_this_process() -> None:
    package = running()

    assert package.label == bakar.version_string()
    assert package.identity == bakar.package_identity()
    assert package.python == f"{sys.version_info.major}.{sys.version_info.minor}"
    assert package.key == copy_key(package.identity, package.python, package.pins)
    assert running() is package


def test_running_pins_the_runtime_packages_only() -> None:
    """This environment also holds the dev group, which must not reach the key."""
    names = {pin.partition("==")[0] for pin in running().pins}

    # markdown-it-py is required by rich only, so it proves the walk is transitive.
    assert {"typer", "rich", "click", "pyyaml", "markdown-it-py"} <= names
    assert names.isdisjoint({"bakar", "pytest", "ruff", "ty", "hypothesis", "pre-commit"})


def test_the_packed_files_have_the_running_identity() -> None:
    package = running()

    with zipfile.ZipFile(io.BytesIO(package.wheel())) as archive:
        members = [
            (name.removeprefix("bakar/"), archive.read(name))
            for name in archive.namelist()
            if name.startswith("bakar/")
        ]

    assert bakar.identity_of(members) == package.identity


# --- running() on a made environment ------------------------------------------


def test_pins_follow_requires_dist(site: Path) -> None:
    _install(
        site,
        "bakar",
        "1.0",
        ("Dep.One>=1", "absent>=1", 'tool>=1; extra == "dev"', 'marked[x] (>=1); python_version > "3"'),
    )
    _install(site, "dep-one", "1.5", ("leaf",))
    _install(site, "leaf", "2.0", ("dep_one",))
    _install(site, "marked", "3.0")
    _install(site, "tool", "4.0")
    _install(site, "pytest", "9.0")

    assert running().pins == ("dep-one==1.5", "leaf==2.0", "marked==3.0")


def test_a_later_edit_changes_neither_key_nor_wheel(site: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install(site, "bakar", "1.0")
    files = [("__init__.py", b"x = 1\n")]
    monkeypatch.setattr(bakar, "package_files", lambda: list(files))
    package = running()
    key, wheel = package.key, package.wheel()

    files[0] = ("__init__.py", b"x = 2\n")

    assert (running().key, running().wheel()) == (key, wheel)
    running.cache_clear()
    assert running().key != key


def test_no_install_metadata(site: Path) -> None:
    with pytest.raises(SelfPackError, match="no install metadata"):
        running()


@pytest.mark.parametrize("missing", ["METADATA", "entry_points.txt"])
def test_incomplete_install_metadata(site: Path, missing: str) -> None:
    (_install(site, "bakar", "1.0") / missing).unlink()

    with pytest.raises(SelfPackError, match=missing):
        running()


def test_install_metadata_without_a_version(site: Path) -> None:
    (_install(site, "bakar", "1.0") / "METADATA").write_text("Metadata-Version: 2.4\nName: bakar\n")

    with pytest.raises(SelfPackError, match="bakar"):
        running()


def test_dependency_without_metadata(site: Path) -> None:
    _install(site, "bakar", "1.0", ("dep",))
    (_install(site, "dep", "1.0") / "METADATA").unlink()

    with pytest.raises(SelfPackError, match="dep"):
        running()


def test_unreadable_package_file(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse() -> list[tuple[str, bytes]]:
        raise PermissionError(13, "Permission denied", "/pkg/x.py")

    monkeypatch.setattr(self_package.bakar, "package_files", refuse)

    with pytest.raises(SelfPackError, match=r"/pkg/x\.py"):
        running()
