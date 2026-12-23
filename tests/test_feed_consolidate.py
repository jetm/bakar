"""Tests for the rule deciding whether a delta can be published under a release and channel."""

from __future__ import annotations

import pytest

from bakar.feed_consolidate import publish_pair_refusal

pytestmark = pytest.mark.unit

_NO_BOTH = "the build declares no release and channel; request one with --release and --channel"


@pytest.mark.parametrize(
    ("declared", "typed", "expected"),
    [
        # No declared pair (null codename, or a remote run with no feed-ready record).
        ((None, None), (None, None), _NO_BOTH),
        ((None, None), ("2026", None), "the build declares no channel; request one with --channel"),
        ((None, None), (None, "local"), "the build declares no release; request one with --release"),
        ((None, None), ("2026", "local"), None),
        # A declared pair needs nothing typed.
        (("2027", "stable"), (None, None), None),
        (("2027", "stable"), ("2027", "stable"), None),
        (("2027", "stable"), (None, "dev"), None),
        (("2027", "stable"), ("2027", "dev"), None),
        # A typed release that differs is refused naming both.
        (("2027", "stable"), ("2025", None), "requested release 2025 but the build declares 2027/stable"),
        (("2027", "stable"), ("2025", "stable"), "requested release 2025 but the build declares 2027/stable"),
    ],
)
def test_publish_pair_refusal_table(
    declared: tuple[str | None, str | None], typed: tuple[str | None, str | None], expected: str | None
) -> None:
    got = publish_pair_refusal(declared[0], declared[1], typed[0], typed[1])
    if expected is None:
        assert got is None
    else:
        assert got is not None
        assert expected in got
