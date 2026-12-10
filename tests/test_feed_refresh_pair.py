from __future__ import annotations

import pytest

from bakar.commands._feed_refresh import RefreshFailedError, resolve_publish_pair


def test_equal_pair_has_no_warning() -> None:
    assert resolve_publish_pair("r1", "stable", "r1", "stable") == ("r1", "stable", ())


def test_different_channel_is_kept_with_warning() -> None:
    release, channel, warnings = resolve_publish_pair("r1", "stable", "r1", "dev")
    assert (release, channel) == ("r1", "dev")
    assert len(warnings) == 1
    assert "r1/stable" in warnings[0]
    assert "consumers must name this delta's path" in warnings[0]


def test_different_release_is_refused() -> None:
    with pytest.raises(RefreshFailedError) as exc:
        resolve_publish_pair("r1", "stable", "r2", "stable")
    msg = str(exc.value)
    assert "requested release r2 but the build declares r1/stable" in msg
    assert "separate per release" in msg
    assert "the previous delta is untouched" in msg


def test_nothing_requested_uses_declared() -> None:
    assert resolve_publish_pair("r1", "stable", None, None) == ("r1", "stable", ())


@pytest.mark.parametrize("value", ["", ".", "..", "../x", "a/b", "a\\b", "a\0b"])
@pytest.mark.parametrize("which", ["release", "channel"])
def test_requested_values_must_be_single_directory_names(which: str, value: str) -> None:
    release, channel = (value, None) if which == "release" else (None, value)
    with pytest.raises(RefreshFailedError, match=rf"requested {which} .* single directory name"):
        resolve_publish_pair(None, None, release, channel)


def test_nothing_declared_uses_requested_then_none() -> None:
    assert resolve_publish_pair(None, None, "r2", "dev") == ("r2", "dev", ())
    assert resolve_publish_pair(None, None, None, None) == (None, None, ())
