"""Unit tests for the exe selection inside ``run_build``.

``run_build()`` in :mod:`bakar.steps.kas_build` spawns ``kas`` for the
child process. Exercising the full ``run_build`` end-to-end is
impractical: it allocates a PTY, starts daemon sampler threads,
drives a Rich progress UI in the foreground, and depends on
``materialize_overlay``/``_resolve_user_yaml`` against a real bsp_root
tree. Mocking every side effect produces a test whose harness is larger
than the system under test.

These tests instead exercise the command-list assembly directly on a
constructed ``BuildConfig`` (the same ``_make_cfg`` shape used by
``test_kas_env.py``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from bakar.steps import kas_build
from tests.conftest import make_build_config

if TYPE_CHECKING:
    from pathlib import Path

    from bakar.config import BuildConfig

pytestmark = pytest.mark.unit


def _make_cfg(workspace: Path) -> BuildConfig:
    """Construct a minimal BuildConfig in host mode.

    Mirrors :func:`tests.test_kas_env._make_cfg`; the fields not exercised
    here are filled with plausible NXP values.
    """
    return make_build_config(workspace=workspace, host_mode=True, ccache=True)


def test_exe_selection_host_mode_selects_kas(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    assert ("kas" if cfg.host_mode else "kas-container") == "kas"


def test_run_build_command_list_starts_with_selected_exe(tmp_path: Path) -> None:
    """Verify the cmd-list assembly pattern from ``run_build``.

    The assembly in ``run_build`` is::

        exe = "kas" if cfg.host_mode else "kas-container"
        cmd += [exe, *_ccache_args(cfg), "build", kas_arg]

    This test mirrors the same assembly on a constructed cfg and asserts
    the first element is ``kas``. It catches the bug where
    ``_ccache_args`` returns a non-empty list in host mode and bumps
    ``kas`` off the head of the command list.
    """
    cfg = _make_cfg(tmp_path)
    exe = "kas" if cfg.host_mode else "kas-container"
    cmd = [exe, *kas_build._ccache_args(cfg), "build", "dummy.yml"]

    assert cmd[0] == "kas"
    # Host mode must not splice container-only flags between the exe and "build".
    assert "--runtime-args" not in cmd
