"""Tests for ``build_targets`` with a ``feed_selection``.

The narrowing overlay joins the kas overlays last, ``verify_narrowing`` runs
before bitbake, and a refusal returns without ever reaching ``run_shell_live``.
The container is never started: ``run_shell_live`` and ``verify_narrowing`` are
stubbed.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from bakar.commands._feed_ready_build import NarrowingResult
from bakar.commands.bitbake import BuildResult, build_targets
from bakar.feed_ready import FeedSelection

pytestmark = pytest.mark.unit

_MANIFEST = "imx-6.6.52-2.2.0.xml"
_SELECTION = FeedSelection(names=("htop",), plain=("htop",), multiconfig=())


def _build(workspace: Path, **kwargs) -> BuildResult:
    return build_targets(["htop"], manifest=_MANIFEST, workspace=workspace, **kwargs)


def _live(calls: list[dict]):
    def fake_live(ctx, command):
        calls.append({"command": command, "overlays": list(ctx.extra_overlays)})
        return 0

    return fake_live


def test_overlay_is_last_extra_overlay_and_codename_propagates(nxp_workspace: Path) -> None:
    calls: list[dict] = []
    seen: dict = {}

    def fake_verify(ctx, selection):
        seen["overlays"] = list(ctx.extra_overlays)
        return NarrowingResult(None, "scarthgap")

    with (
        patch("bakar.commands.bitbake.run_shell_live", _live(calls)),
        patch("bakar.commands.bitbake.verify_narrowing", fake_verify),
        patch("bakar.commands.bitbake.persist_run_artifacts"),
    ):
        result = _build(nxp_workspace, feed_selection=_SELECTION)

    overlay = seen["overlays"][-1]
    assert Path(overlay).name.startswith("avocado-feed-ready-")
    assert calls[0]["overlays"][-1] == overlay
    assert calls[0]["command"] == "bitbake htop"
    assert result.codename == "scarthgap"
    assert result.refusal is None
    assert result.exit_code == 0


def test_refusal_never_reaches_run_shell_live(nxp_workspace: Path) -> None:
    live = MagicMock(return_value=0)
    persist = MagicMock()
    with (
        patch("bakar.commands.bitbake.run_shell_live", live),
        patch("bakar.commands.bitbake.verify_narrowing", return_value=NarrowingResult("probe failed", None)),
        patch("bakar.commands.bitbake.persist_run_artifacts", persist),
    ):
        result = _build(nxp_workspace, feed_selection=_SELECTION)

    live.assert_not_called()
    persist.assert_called_once()
    assert result.exit_code == 1
    assert result.refusal == "probe failed"
    assert result.codename is None
    assert result.run_id


def test_without_selection_command_and_result_are_unchanged(nxp_workspace: Path) -> None:
    calls: list[dict] = []
    verify = MagicMock()
    with (
        patch("bakar.commands.bitbake.run_shell_live", _live(calls)),
        patch("bakar.commands.bitbake.verify_narrowing", verify),
    ):
        result = _build(nxp_workspace)

    verify.assert_not_called()
    assert calls[0]["command"] == "bitbake htop"
    assert not any(Path(o).name.startswith("avocado-feed-ready-") for o in calls[0]["overlays"])
    assert result.codename is None
    assert result.refusal is None
