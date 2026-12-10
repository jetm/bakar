"""Tests for the feed-ready recipe-name parsing in ``bakar.feed_ready``."""

from __future__ import annotations

import pytest

from bakar.commands._feed_refresh import RefreshFailedError, split_multiconfig
from bakar.feed_ready import FeedReadyError, split_recipe_name


def test_plain_name_is_primary_multiconfig() -> None:
    assert split_recipe_name("htop") == (None, "htop")


def test_mc_name_splits_into_multiconfig_and_recipe() -> None:
    assert split_recipe_name("mc:jetson-l4t:linux-noble-nvidia-tegra") == (
        "jetson-l4t",
        "linux-noble-nvidia-tegra",
    )


@pytest.mark.parametrize("name", ["mc:", "mc:x", "mc::r", "mc:x:"])
def test_malformed_mc_name_is_refused(name: str) -> None:
    with pytest.raises(FeedReadyError, match=r"is not of the form mc:<multiconfig>:<recipe>"):
        split_recipe_name(name)


@pytest.mark.parametrize("name", ["mc:", "mc:x", "mc::r", "mc:x:"])
def test_split_multiconfig_keeps_refresh_error_type(name: str) -> None:
    with pytest.raises(RefreshFailedError, match=rf"recipe {name} is not of the form"):
        split_multiconfig(name)


def test_split_multiconfig_delegates_valid_names() -> None:
    assert split_multiconfig("mc:a:b") == ("a", "b")
    assert split_multiconfig("htop") == (None, "htop")
