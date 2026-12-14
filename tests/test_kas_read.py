"""Tests for the kas YAML reader: every parse failure becomes KasYamlError."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from bakar.kas_read import KasYamlError, parse_kas_yaml, read_kas_yaml

if TYPE_CHECKING:
    from pathlib import Path

_BAD_TEXTS = [
    pytest.param("date: 2026-02-30\n", id="impossible-date"),
    pytest.param("n: " + "9" * 5000 + "\n", id="huge-int"),
    pytest.param("{a: " * 5000, id="deep-nesting"),
    pytest.param("a: *missing\n", id="undefined-anchor"),
]


def test_valid_mapping_returned_unchanged() -> None:
    text = "header:\n  version: 14\nmachine: qemux86-64\n"
    assert parse_kas_yaml(text, source="x.yml") == {
        "header": {"version": 14},
        "machine": "qemux86-64",
    }


@pytest.mark.parametrize("text", _BAD_TEXTS)
def test_parse_failure_raises_kas_yaml_error(text: str) -> None:
    with pytest.raises(KasYamlError) as ei:
        parse_kas_yaml(text, source="bad.yml")
    msg = str(ei.value)
    assert "bad.yml" in msg
    assert "\n" not in msg
    assert ei.value.__cause__ is not None


def test_read_valid_file(tmp_path: Path) -> None:
    p = tmp_path / "ok.yml"
    p.write_text("a: 1\n", encoding="utf-8")
    assert read_kas_yaml(p) == {"a": 1}


def test_read_invalid_utf8(tmp_path: Path) -> None:
    p = tmp_path / "bin.yml"
    p.write_bytes(b"a: \xff\xfe\n")
    with pytest.raises(KasYamlError) as ei:
        read_kas_yaml(p)
    assert str(p) in str(ei.value)
    assert "\n" not in str(ei.value)
    assert ei.value.__cause__ is not None


def test_read_directory(tmp_path: Path) -> None:
    with pytest.raises(KasYamlError) as ei:
        read_kas_yaml(tmp_path)
    assert str(tmp_path) in str(ei.value)
    assert "\n" not in str(ei.value)
    assert ei.value.__cause__ is not None


def test_read_missing_file(tmp_path: Path) -> None:
    p = tmp_path / "nope.yml"
    with pytest.raises(KasYamlError) as ei:
        read_kas_yaml(p)
    assert str(p) in str(ei.value)
    assert "\n" not in str(ei.value)
    assert ei.value.__cause__ is not None


def test_read_bad_yaml_file_names_path(tmp_path: Path) -> None:
    p = tmp_path / "d.yml"
    p.write_text("date: 2026-02-30\n", encoding="utf-8")
    with pytest.raises(KasYamlError) as ei:
        read_kas_yaml(p)
    assert str(p) in str(ei.value)
    assert "\n" not in str(ei.value)
