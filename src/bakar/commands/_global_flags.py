"""Readers of the global CLI flags, and the overrides that fold them into a config.

Each function reads ``_app._GLOBAL_OPTIONS`` at call time, after the top-level
callback has published it.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from bakar.config import BuildConfig
    from bakar.output_mode import OutputMode


def global_output_mode_override() -> OutputMode | None:
    """Return the global ``--plain``/``--ci``/``--rich`` override, or None for auto-detect.

    A late import avoids a circular dependency between ``_helpers`` and ``_app``.
    """
    import bakar.commands._app as _state
    from bakar.output_mode import OutputMode

    opts = _state._GLOBAL_OPTIONS
    if opts.plain:
        return OutputMode.PLAIN
    if opts.rich_output:
        return OutputMode.RICH
    return None


def apply_sccache_overrides(cfg: BuildConfig) -> BuildConfig:
    """Apply the global ``--sccache-scheduler`` flag to cfg.

    Now that ``--sccache-dist`` is threaded into ``resolve()`` directly via
    ``sccache_dist_override``, this only points the client at the scheduler
    URL when one is given. A no-op when the global flag is not set.
    """
    import bakar.commands._app as _state

    scheduler = _state._GLOBAL_OPTIONS.sccache_scheduler
    if scheduler is not None:
        cfg = replace(cfg, sccache_scheduler_url=scheduler)
    return cfg


def global_no_scope() -> bool:
    """Return the global ``--no-scope`` flag set on the top-level callback.

    A late import avoids a circular dependency between ``_helpers`` and ``_app``.
    """
    import bakar.commands._app as _state

    return _state._GLOBAL_OPTIONS.no_scope


def global_sccache_scheduler() -> str | None:
    """Return the global ``--sccache-scheduler`` URL, or None if not set.

    A late import avoids a circular dependency between ``_helpers`` and ``_app``.
    """
    import bakar.commands._app as _state

    return _state._GLOBAL_OPTIONS.sccache_scheduler


def global_sccache_dist_override() -> bool | None:
    """Return the global ``--sccache-dist`` override, or None if not set.

    A late import avoids a circular dependency between ``_helpers`` and ``_app``.
    """
    import bakar.commands._app as _state

    if _state._GLOBAL_OPTIONS.sccache_dist:
        return True
    return None


def apply_scope_override(cfg: BuildConfig) -> BuildConfig:
    """Fold the global ``--no-scope`` flag into cfg (disable the transient scope).

    Mirrors ``apply_sccache_overrides``/``apply_mold_overrides``: the callback
    stores the flag on ``_app``; here it clears ``cfg.scope`` so ``run_build`` /
    ``run_shell_live`` launch the build unwrapped. A no-op when the flag is
    unset - the config-resolved default (``[build] scope``) stands.
    """
    if global_no_scope():
        return replace(cfg, scope=False)
    return cfg


def apply_mold_overrides(cfg: BuildConfig) -> BuildConfig:
    """Apply the global ``--mold`` / ``--mold-baseline`` / ``--mold-global`` flags to cfg.

    Mirrors ``apply_sccache_overrides``: the callback stores the flag state in
    module globals on ``_app``; here they are folded into cfg. ``--mold-baseline``
    is the symmetric bfd measurement arm, so it enables mold in ``baseline`` mode;
    ``--mold-global`` enables the deny-list (``MOLD_EXCLUDED_PN``) arm the bbclass
    already implements but which is otherwise unreachable from any bakar surface;
    ``--mold`` enables it in the default ``list`` mode. ``--mold-global`` together
    with ``--mold-baseline`` selects ``baseline-global`` - the bfd arm at deny-list
    scope, to A/B against a ``global`` mold build. A no-op when no flag is set; the
    ``_app`` callback rejects every multi-flag combination except that one pair.
    """
    import bakar.commands._app as _state

    opts = _state._GLOBAL_OPTIONS
    if opts.mold_baseline and opts.mold_global:
        cfg = replace(cfg, mold=True, mold_mode="baseline-global")
    elif opts.mold_baseline:
        cfg = replace(cfg, mold=True, mold_mode="baseline")
    elif opts.mold_global:
        cfg = replace(cfg, mold=True, mold_mode="global")
    elif opts.mold:
        cfg = replace(cfg, mold=True, mold_mode="list")
    return cfg
