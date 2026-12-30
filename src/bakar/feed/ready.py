"""Feed-ready builds: recipe names a narrowed avocado-distro build publishes.

A feed-ready build asks avocado-distro to wait on only the named recipes, so a
leaf build still writes ``avocado-repo.map`` and merges multiconfig RPMs into
the primary deploy tree. This module holds the pure pieces both the build and
the refresh side share; it imports nothing from ``bakar.commands`` or
``bakar.steps``.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from bakar.feed_consolidate import release_channel_of

if TYPE_CHECKING:
    from collections.abc import Iterable

TARGET = "avocado-distro"
_PN = f":pn-{TARGET}"
_PROBE_VAR = "BAKAR_FEED_READY_PROBE"
# Recipe and multiconfig names are written inside a quoted bitbake assignment, so a
# quote, newline or space would end the value or start another assignment.
_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
# Toolchain recipes the layer adds as sysroot dependencies: ``*-native``, ``*-cross`` and
# the target-suffixed form ``binutils-cross-aarch64`` observed on a real probe.
_TOOLCHAIN_RECIPE = re.compile(r"-(?:native|crosssdk|cross(?:-[A-Za-z0-9_.+]+)?)$")
_PROBE_EXPR = (
    "${@' '.join(sorted(set(e for t in (d.getVar('__BBTASKS', False) or []) "
    "for f in ('depends', 'mcdepends', 'rdepends') "
    "for e in (d.getVarFlag(t, f) or '').split())))}|${DISTRO_CODENAME}"
)


class FeedReadyError(ValueError):
    """A feed-ready input is malformed; the message names the offending value."""


def split_recipe_name(name: str) -> tuple[str | None, str]:
    """Split ``mc:<multiconfig>:<recipe>`` into its multiconfig and bare recipe name.

    A name without the ``mc:`` prefix belongs to the primary multiconfig, so its
    multiconfig is None. A malformed ``mc:`` name is refused rather than read as
    a recipe called ``mc``.
    """
    if not name.startswith("mc:"):
        return None, name
    parts = name.split(":", 2)
    if len(parts) != 3 or not parts[1] or not parts[2]:
        raise FeedReadyError(f"recipe {name} is not of the form mc:<multiconfig>:<recipe>")
    return parts[1], parts[2]


def _check_word(word: str, name: str) -> None:
    """Refuse a name part that could change the bitbake assignment it is written into."""
    if not _WORD.fullmatch(word):
        raise FeedReadyError(f"recipe {name!r} has {word!r}, which is not a plain recipe or multiconfig name")


@dataclass(frozen=True)
class FeedSelection:
    """The recipes a feed-ready build waits on, split by multiconfig."""

    names: tuple[str, ...]
    plain: tuple[str, ...]
    multiconfig: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class ProbeFacts:
    """What the probe variable reported: dependency entries and the codename."""

    entries: frozenset[str]
    codename: str | None


def select(names: Iterable[str]) -> FeedSelection:
    """Dedupe ``names`` in first-given order and split them by multiconfig."""
    unique = tuple(dict.fromkeys(names))
    if not unique:
        raise FeedReadyError("name at least one recipe")
    plain: list[str] = []
    multiconfig: list[tuple[str, str]] = []
    for name in unique:
        mc, recipe = split_recipe_name(name)
        # Checked here, not in split_recipe_name: only the overlay writes names into a bitbake assignment.
        for word in (recipe,) if mc is None else (mc, recipe):
            _check_word(word, name)
        # BitBake refuses a multiconfig name that starts with a digit when it parses the configuration.
        if mc is not None and mc[0].isdigit():
            raise FeedReadyError(f"multiconfig {mc!r} in {name!r} cannot start with a digit; BitBake refuses it")
        # Waiting on the narrowed recipe from inside its own narrowing would make its do_compile depend on its do_build.
        if recipe == TARGET:
            raise FeedReadyError(
                f"{name} is the recipe being narrowed and cannot be named; name the recipes it should wait on"
            )
        if mc is None:
            plain.append(recipe)
        else:
            multiconfig.append((mc, recipe))
    return FeedSelection(unique, tuple(plain), tuple(multiconfig))


def overlay_text(selection: FeedSelection) -> str:
    """Return the kas overlay that narrows avocado-distro to ``selection``.

    ``AVOCADO_ADDON_FEEDS`` is emptied and then has ``${BBMULTICONFIG}`` removed:
    a layer or feature that sets ``AVOCADO_ADDON_FEEDS:append:<machine>`` survives
    the empty override because bitbake applies appends after it, but ``:remove``
    runs after appends and every add-on must be in ``BBMULTICONFIG``.
    """
    tasks = " ".join(f"{r}:do_build" for r in selection.plain)
    mc_recipes = " ".join(f"{mc}:{r}" for mc, r in selection.multiconfig)
    lines = (
        f'AVOCADO_DISTRO_FEED_TASKS{_PN} = "{tasks}"',
        f'AVOCADO_MULTIKERNEL_MC_RECIPES{_PN} = "{mc_recipes}"',
        f'AVOCADO_ADDON_FEEDS{_PN} = ""',
        f'AVOCADO_ADDON_FEEDS:remove{_PN} = "${{BBMULTICONFIG}}"',
        f'{_PROBE_VAR} = "{_PROBE_EXPR}"',
    )
    body = "\n".join(f"      {line}" for line in lines)
    return f"header:\n  version: 16\nlocal_conf_header:\n  bakar-feed-ready: |\n{body}\n"


def overlay_name(selection: FeedSelection) -> str:
    """Return an overlay file name unique to ``selection``'s overlay text."""
    digest = hashlib.sha256(overlay_text(selection).encode()).hexdigest()[:8]
    return f"avocado-feed-ready-{digest}.yml"


def expected_entries(selection: FeedSelection) -> frozenset[str]:
    """Return the dependency entries the narrowed build should wait on."""
    plain = {f"{r}:do_build" for r in selection.plain}
    mc = {f"mc::{m}:{r}:do_build" for m, r in selection.multiconfig}
    return frozenset(plain | mc)


def probe_command() -> str:
    """Return the bitbake-getvar command that prints the probe variable."""
    return f"bitbake-getvar --value -r {TARGET} {_PROBE_VAR}"


def parse_probe(text: str) -> ProbeFacts:
    """Parse the probe's last non-empty line, ignoring NOTE lines before it."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines or "|" not in lines[-1]:
        raise FeedReadyError(f"{_PROBE_VAR} output has no '|' separator: {text.strip()!r}")
    entries, codename = lines[-1].rsplit("|", 1)
    release, channel = release_channel_of(codename)
    kept = codename if release is not None and channel is not None else None
    return ProbeFacts(frozenset(entries.split()), kept)


def _is_toolchain_entry(entry: str) -> bool:
    parts = entry.split(":")
    recipe = parts[-2] if len(parts) >= 2 else parts[0]
    return _TOOLCHAIN_RECIPE.search(recipe) is not None


def judge(selection: FeedSelection, facts: ProbeFacts) -> str | None:
    """Return None when the probe matches the selection, else a one-line reason."""
    expected = expected_entries(selection)
    # Toolchain entries the layer adds are ignored, but one the user named is still checked.
    actual = frozenset(e for e in facts.entries if e in expected or not _is_toolchain_entry(e))
    if expected == actual:
        return None
    missing = ", ".join(sorted(expected - actual)) or "none"
    unexpected = ", ".join(sorted(actual - expected)) or "none"
    return (
        f"{TARGET} waits on different entries than requested (missing: {missing}; "
        f"unexpected: {unexpected}): the layer no longer honors the narrowed variables "
        f"for {TARGET}, so nothing was built"
    )
