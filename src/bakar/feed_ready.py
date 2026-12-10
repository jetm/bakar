"""Feed-ready builds: recipe names a narrowed avocado-distro build publishes.

A feed-ready build asks avocado-distro to wait on only the named recipes, so a
leaf build still writes ``avocado-repo.map`` and merges multiconfig RPMs into
the primary deploy tree. This module holds the pure pieces both the build and
the refresh side share; it imports nothing from ``bakar.commands`` or
``bakar.steps``.
"""

from __future__ import annotations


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
