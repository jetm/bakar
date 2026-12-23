"""Tests for the feed-ready recipe-name parsing in ``bakar.feed_ready``."""

from __future__ import annotations

import pytest

from bakar.feed_ready import FeedReadyError, split_recipe_name
from bakar.feed_refresh import RefreshFailedError
from bakar.feed_refresh_recipes import split_multiconfig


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


def test_overlay_per_selection_kind() -> None:
    import yaml

    from bakar.feed_ready import TARGET, overlay_name, overlay_text, select

    sels = [select(["htop"]), select(["mc:a:b"]), select(["htop", "mc:a:b", "htop"])]
    assert len({overlay_name(s) for s in sels}) == 3
    for sel in sels:
        doc = yaml.safe_load(overlay_text(sel))
        assert doc["header"]["version"] == 16
        lines = doc["local_conf_header"]["bakar-feed-ready"].strip().splitlines()
        assert len(lines) == 5
        for line in lines:
            assert f":pn-{TARGET}" in line or line.startswith("BAKAR_FEED_READY_PROBE")
        assert any(ln.startswith("AVOCADO_ADDON_FEEDS:remove:pn-avocado-distro") for ln in lines)
        assert "{" not in lines[4].split("${@", 1)[1].split("}|", 1)[0]
    assert select(["htop", "mc:a:b", "htop"]).names == ("htop", "mc:a:b")
    first = yaml.safe_load(overlay_text(sels[0]))["local_conf_header"]["bakar-feed-ready"]
    assert 'AVOCADO_DISTRO_FEED_TASKS:pn-avocado-distro = "htop:do_build"' in first
    assert 'AVOCADO_MULTIKERNEL_MC_RECIPES:pn-avocado-distro = ""' in first


def test_overlay_writes_multiconfig_pairs_and_empty_addon_feeds() -> None:
    import yaml

    from bakar.feed_ready import overlay_text, select

    sel = select(["mc:jetson-l4t:linux-noble-nvidia-tegra", "htop"])
    lines = yaml.safe_load(overlay_text(sel))["local_conf_header"]["bakar-feed-ready"].splitlines()
    assert 'AVOCADO_MULTIKERNEL_MC_RECIPES:pn-avocado-distro = "jetson-l4t:linux-noble-nvidia-tegra"' in lines
    assert 'AVOCADO_ADDON_FEEDS:pn-avocado-distro = ""' in lines


def test_select_empty_refused() -> None:
    from bakar.feed_ready import select

    with pytest.raises(FeedReadyError, match="name at least one recipe"):
        select([])


def test_parse_probe_skips_note_and_validates_codename() -> None:
    from bakar.feed_ready import parse_probe

    facts = parse_probe("NOTE: parsing\nhtop:do_build mc::a:b:do_build|2026/edge\n")
    assert facts.entries == {"htop:do_build", "mc::a:b:do_build"}
    assert facts.codename == "2026/edge"
    assert parse_probe("x:do_build|nonsense").codename is None
    with pytest.raises(FeedReadyError):
        parse_probe("htop:do_build")


def test_judge_cases() -> None:
    from bakar.feed_ready import judge, parse_probe, select

    sel = select(["htop", "mc:a:b"])
    base = "htop:do_build mc::a:b:do_build"
    ok = parse_probe(f"{base} gcc-cross:do_build zlib-native:do_build|2026/edge")
    assert judge(sel, ok) is None
    for extra in ("avocado-core:do_build", "foo:do_image_complete"):
        msg = judge(sel, parse_probe(f"{base} {extra}|2026/edge"))
        assert msg is not None and extra in msg and "\n" not in msg
        assert "no longer honors" in msg and "nothing was built" in msg
    missing = judge(sel, parse_probe("htop:do_build|2026/edge"))
    assert missing is not None and "mc::a:b:do_build" in missing


@pytest.mark.parametrize("name", ["avocado-distro", "mc:jetson:avocado-distro"])
def test_the_narrowed_recipe_itself_is_refused(name: str) -> None:
    from bakar.feed_ready import FeedReadyError, select

    with pytest.raises(FeedReadyError, match="recipe being narrowed"):
        select(["htop", name])


def test_judge_ignores_target_suffixed_cross_toolchain_from_a_real_probe() -> None:
    from bakar.feed_ready import judge, parse_probe, select

    sel = select(["mc:jetson-l4t:linux-noble-nvidia-tegra", "mc:jetson-l4t:nvidia-kernel-oot"])
    entries = (
        "binutils-cross-aarch64:do_populate_sysroot dwarfsrcfiles-native:do_populate_sysroot "
        "mc::jetson-l4t:linux-noble-nvidia-tegra:do_build mc::jetson-l4t:nvidia-kernel-oot:do_build "
        "virtual/fakeroot-native:do_populate_sysroot"
    )
    assert judge(sel, parse_probe(f"{entries}|2026-wrynose/local")) is None
    # A non-toolchain recipe that merely contains "cross" in its name is still unexpected.
    assert judge(sel, parse_probe(f"{entries} crossfire:do_build|2026-wrynose/local")) is not None


def test_judge_checks_a_toolchain_recipe_the_user_named() -> None:
    from bakar.feed_ready import judge, parse_probe, select

    sel = select(["foo-cross"])
    assert judge(sel, parse_probe("foo-cross:do_build|2026/edge")) is None
    msg = judge(sel, parse_probe("|2026/edge"))
    assert msg is not None and "foo-cross:do_build" in msg


@pytest.mark.parametrize(
    "name",
    ['x"', "a b", "x\nFOO", 'a"\nDISTRO_FEATURES = "x', "mc:a b:r", 'mc:m:r"x', "-x", "mc:-m:r", "x$y"],
)
def test_names_that_could_change_the_assignment_are_refused(name: str) -> None:
    from bakar.feed_ready import select

    with pytest.raises(FeedReadyError):
        select([name])


@pytest.mark.parametrize("name", ["gtk+3", "linux-noble-nvidia-tegra", "python3-3.12.1", "mc:jetson-l4t:glibc_2.39"])
def test_ordinary_recipe_names_are_accepted(name: str) -> None:
    from bakar.feed_ready import select

    assert select([name]).names == (name,)


def test_multiconfig_starting_with_a_digit_is_refused_naming_it() -> None:
    from bakar.feed_ready import select

    with pytest.raises(FeedReadyError, match=r"multiconfig '1board'.*cannot start with a digit"):
        select(["mc:1board:linux"])


@pytest.mark.parametrize("name", ["7zip", "mc:foo_bar.v+1:linux", "mc:board1:7zip"])
def test_digit_leading_recipe_and_symbol_multiconfig_names_are_accepted(name: str) -> None:
    from bakar.feed_ready import select

    assert select([name]).names == (name,)


def test_split_recipe_name_itself_stays_permissive_for_refresh() -> None:
    assert split_recipe_name("it's odd") == (None, "it's odd")
