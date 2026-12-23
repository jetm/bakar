"""The content id and the version line have one source in ``bakar/__init__.py``."""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

import click
import pytest
from typer.testing import CliRunner

import bakar
from bakar.cli import app

PACKAGE_DIR = Path(bakar.__file__).parent


def _old_identity(root: Path) -> str:
    """Independent copy of the loop ``package_identity()`` used to inline."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_dir() or "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()[:12]


@pytest.fixture
def fake_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the ``bakar`` module at a small tree with every case the walk handles."""
    root = tmp_path / "pkg"
    files = {
        "__init__.py": b"x = 1\n",
        # Path order puts a/x before a.b; string order would reverse them.
        "a/x": b"nested\n",
        "a.b": b"dotted\n",
        "overlays/o.bbclass": b"FOO = 'a'\n",
        "stray.pyc": b"skip",
        "__pycache__/m.cpython.pyc": b"skip",
        "a/__pycache__/deep/note.txt": b"skip",
    }
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    (root / "empty").mkdir()
    monkeypatch.setattr(bakar, "__file__", str(root / "__init__.py"))
    return root


def test_package_files_lists_relative_posix_names_in_path_order(fake_package: Path) -> None:
    assert bakar.package_files() == [
        ("__init__.py", b"x = 1\n"),
        ("a/x", b"nested\n"),
        ("a.b", b"dotted\n"),
        ("overlays/o.bbclass", b"FOO = 'a'\n"),
    ]


def test_package_files_skips_a_link_that_points_nowhere(fake_package: Path) -> None:
    """An editor's lock link (``.#build.py``) must not end an ``--on`` command in a traceback."""
    before = bakar.package_identity()
    (fake_package / ".#cli.py").symlink_to("someone@host.123")

    assert bakar.package_identity() == before


def test_identity_of_hashes_name_and_content_with_nul_separators() -> None:
    expected = hashlib.sha256(b"a\x001\0b\x002\0").hexdigest()[:12]

    assert bakar.identity_of([("a", b"1"), ("b", b"2")]) == expected


def test_package_identity_matches_the_old_loop_on_a_fake_tree(fake_package: Path) -> None:
    assert bakar.package_identity() == _old_identity(fake_package)


def test_package_identity_matches_the_old_loop_on_the_real_package() -> None:
    assert bakar.package_identity() == _old_identity(PACKAGE_DIR)


def test_version_string_holds_version_and_identity() -> None:
    assert bakar.version_string() == f"bakar {bakar.__version__} ({bakar.package_identity()})"


def test_version_flag_prints_version_string(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bakar.commands._app.version_string", lambda: "bakar 9.9.9 (0123456789ab)")

    result = CliRunner().invoke(app, ["--version"])

    assert result.exit_code == 0, result.output
    assert click.unstyle(result.output) == "bakar 9.9.9 (0123456789ab)\n"


def test_import_bakar_opens_no_package_file(tmp_path: Path) -> None:
    """Only the import system's own read of ``__init__`` is allowed."""
    script = (
        "import os, sys\n"
        "package = sys.argv[1]\n"
        "opened = []\n"
        "def hook(event, args):\n"
        "    if event in ('open', 'os.scandir', 'os.listdir') and isinstance(args[0], str):\n"
        "        if args[0] == package or args[0].startswith(package + os.sep):\n"
        "            opened.append((event, args[0]))\n"
        "sys.addaudithook(hook)\n"
        "import bakar\n"
        "assert os.path.dirname(bakar.__file__) == package, bakar.__file__\n"
        "for event, path in opened:\n"
        "    if event == 'open' and not os.path.basename(path).startswith('__init__.'):\n"
        "        print(event, path)\n"
    )
    log = tmp_path / "out.txt"
    with log.open("w") as out:
        proc = subprocess.run(
            [sys.executable, "-c", script, str(PACKAGE_DIR)],
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            timeout=20,
            check=False,
        )

    assert proc.returncode == 0, log.read_text()
    assert log.read_text() == ""
