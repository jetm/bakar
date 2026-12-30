"""Build configuration resolution shared by ``bakar feed refresh`` and ``feed describe``."""

from __future__ import annotations

from typing import TYPE_CHECKING

from bakar.commands._helpers import resolve_global_config
from bakar.commands._workspace import _normalize_dispatch, _resolve_workspace

if TYPE_CHECKING:
    from pathlib import Path


def _resolve_refresh_cfg(workspace: Path | None, kas_yaml: Path):
    """Resolve the build config with the global flags applied.

    ``refresh`` launches kas, unlike the other feed verbs, so it cannot use
    ``_resolve_daemon_cfg`` (plain ``resolve``).
    """
    import bakar.commands._app as _state
    from bakar.config import ResolveRequest

    family, _bsp, dispatched_yaml, _manifest = _normalize_dispatch(kas_yaml, None)
    ws = _resolve_workspace(workspace, kas_yaml=dispatched_yaml, family=family)
    return resolve_global_config(
        ResolveRequest(workspace=ws, bsp_family=family, kas_yaml=dispatched_yaml, user_config=_state._USER_CONFIG)
    )
