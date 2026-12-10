"""Argument checks for ``bakar feed import`` (``bakar.feed_import_args``)."""

from __future__ import annotations

from pathlib import Path

import pytest

from bakar.feed_import_args import (
    DEFAULT_LAYOUT,
    ImportRefused,
    resolve_label,
    validate_layout,
    validate_repo,
    validate_segment,
)


def test_validate_repo_accepts_target_machine_ext() -> None:
    assert validate_repo("target/jetson-agx-thor-ext") == "target/jetson-agx-thor-ext"


@pytest.mark.parametrize(
    "repo",
    [
        "target/jetson-agx-thor",
        "sdk/all",
        "target/-ext",
        "/abs/x-ext",
        "target/../x-ext",
        "target//x-ext",
    ],
)
def test_validate_repo_refuses(repo: str) -> None:
    with pytest.raises(ImportRefused):
        validate_repo(repo)


def test_resolve_label_defaults_to_final_component() -> None:
    assert resolve_label(Path("/some/where/jetson-agx-thor-rpms"), None) == "jetson-agx-thor-rpms"


def test_resolve_label_returns_explicit_label() -> None:
    assert resolve_label(Path("/x/y"), "my.label_1") == "my.label_1"


def test_resolve_label_names_the_real_directory_for_dot_and_dotdot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    here = tmp_path / "rpm-set"
    here.mkdir()
    monkeypatch.chdir(here)
    assert resolve_label(Path("."), None) == "rpm-set"
    assert resolve_label(Path("../rpm-set/."), None) == "rpm-set"
    assert resolve_label(here / "..", None) == tmp_path.name


@pytest.mark.parametrize("value", ["2026", "private", "next-1.2", "a_b"])
def test_validate_segment_accepts_one_directory_name(value: str) -> None:
    assert validate_segment(value, what="channel") == value


@pytest.mark.parametrize("value", ["", ".", "..", "../..", "/tmp/x", "a/b", "a\\b", "a\x00b", ".hidden", "a b"])
def test_validate_segment_refuses_anything_that_could_leave_the_feed_root(value: str) -> None:
    with pytest.raises(ImportRefused, match="release"):
        validate_segment(value, what="release")


@pytest.mark.parametrize("label", ["", "a" * 65, "a b", "a/b"])
def test_resolve_label_refuses(label: str) -> None:
    with pytest.raises(ImportRefused, match="label"):
        resolve_label(Path("/x/y"), label)


@pytest.mark.parametrize("layout", ["pooled", "self-contained"])
def test_validate_layout_accepts(layout: str) -> None:
    assert validate_layout(layout) == layout


def test_default_layout_is_pooled() -> None:
    assert DEFAULT_LAYOUT == "pooled"


@pytest.mark.parametrize("layout", ["flat", "", "Pooled"])
def test_validate_layout_refuses(layout: str) -> None:
    with pytest.raises(ImportRefused, match="pooled, self-contained"):
        validate_layout(layout)
