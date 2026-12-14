"""Tests for the shared ssh destination check."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from bakar import ssh_host
from bakar.ssh_host import require_ssh_host


@pytest.mark.parametrize("host", ["pc2", "10.42.0.2", "user@build-host"])
def test_safe_destination_returned_unchanged(host: str) -> None:
    assert require_ssh_host(host) == host


@pytest.mark.parametrize(
    "host",
    ["-oProxyCommand=x", "-", "--", " ", "a b", "a\tb", "a\nb", "a\x00b", ""],
    ids=["option", "dash", "double-dash", "space", "inner-space", "tab", "newline", "nul", "empty"],
)
def test_unsafe_destination_refused(host: str) -> None:
    with pytest.raises(ValueError) as excinfo:
        require_ssh_host(host)
    assert "\n" not in str(excinfo.value)


def test_leading_hyphen_message_keeps_phrase_and_repr() -> None:
    with pytest.raises(ValueError, match=r"must not begin with '-'") as excinfo:
        require_ssh_host("-oProxyCommand=x")
    assert repr("-oProxyCommand=x") in str(excinfo.value)


def test_what_names_the_value_kind() -> None:
    with pytest.raises(ValueError, match="invalid remote 'a b'"):
        require_ssh_host("a b", what="remote")


def test_module_imports_nothing_from_bakar() -> None:
    tree = ast.parse(Path(ssh_host.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0
            assert not (node.module or "").startswith("bakar")
        elif isinstance(node, ast.Import):
            assert not any(alias.name.startswith("bakar") for alias in node.names)
