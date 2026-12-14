"""Tests for the atomic_write leaf module."""

from __future__ import annotations

import ast
import os
from pathlib import Path

import pytest

from bakar import atomic_write as aw
from bakar.atomic_write import atomic_write_text


def test_creates_new_file(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    atomic_write_text(target, "hello\n")
    assert target.read_text(encoding="utf-8") == "hello\n"
    assert list(tmp_path.iterdir()) == [target]


def test_overwrites_existing_file(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    target.write_text("old", encoding="utf-8")
    atomic_write_text(target, "new")
    assert target.read_text(encoding="utf-8") == "new"
    assert list(tmp_path.iterdir()) == [target]


def test_writes_utf8(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    atomic_write_text(target, "café")
    assert target.read_bytes() == "café".encode()


def test_mode_follows_umask(tmp_path: Path) -> None:
    old = os.umask(0o022)
    try:
        target = tmp_path / "state.json"
        atomic_write_text(target, "x")
    finally:
        os.umask(old)
    assert (target.stat().st_mode & 0o777) == (0o666 & ~0o022)


def test_failed_replace_keeps_original_and_removes_temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "state.json"
    target.write_bytes(b"original")

    def boom(src: object, dst: object) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(aw.os, "replace", boom)
    with pytest.raises(OSError, match="replace failed"):
        atomic_write_text(target, "replacement")
    assert target.read_bytes() == b"original"
    assert list(tmp_path.iterdir()) == [target]


def test_target_intact_when_replace_is_called(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "state.json"
    target.write_bytes(b"original")
    real_replace = os.replace
    seen: list[bytes] = []

    def spy(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        seen.append(Path(dst).read_bytes())
        assert Path(src).read_bytes() == b"replacement"
        real_replace(src, dst)

    monkeypatch.setattr(aw.os, "replace", spy)
    atomic_write_text(target, "replacement")
    assert seen == [b"original"]
    assert target.read_bytes() == b"replacement"


def test_failed_write_removes_temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "state.json"

    def bad_fdopen(fd: int, *args: object, **kwargs: object) -> object:
        os.close(fd)
        raise OSError("fdopen failed")

    monkeypatch.setattr(aw.os, "fdopen", bad_fdopen)
    with pytest.raises(OSError, match="fdopen failed"):
        atomic_write_text(target, "x")
    assert list(tmp_path.iterdir()) == []


def test_imports_nothing_from_bakar() -> None:
    tree = ast.parse(Path(aw.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("bakar")
            assert node.level == 0
        elif isinstance(node, ast.Import):
            assert all(not a.name.startswith("bakar") for a in node.names)
