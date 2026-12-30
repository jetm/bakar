"""``_run_byo_build`` proves the feed-ready narrowing before it starts kas."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import MagicMock, patch

import pytest
import typer

from bakar.commands import _build_flavors as flavors
from bakar.commands._feed_ready_build import NarrowingResult
from bakar.feed.ready import select
from bakar.steps.kas_build import KasBuildContext

if TYPE_CHECKING:
    from pathlib import Path

    from bakar.config import BuildConfig

pytestmark = pytest.mark.unit


def _ctx(tmp_path: Path, *, selection, dry_run: bool = False) -> flavors._BuildCtx:
    return flavors._BuildCtx(
        overlay_source=tmp_path / "overlay.yml",
        extra_overlays=[tmp_path / "feed-ready.yml"],
        bsp=None,
        family="generic",
        effective_show_layers=False,
        dry_run=dry_run,
        keep_going=False,
        skip_sync=False,
        feed_selection=selection,
    )


def _run(tmp_path: Path, ctx, narrowing: NarrowingResult):
    cfg = cast("BuildConfig", SimpleNamespace(kas_yaml=tmp_path / "m.yml", machine="m"))
    # A real dataclass, because the probe context is derived from it with replace().
    kas_ctx = KasBuildContext(cfg, MagicMock(), cfg.kas_yaml, ctx.overlay_source)
    with (
        patch("bakar.commands._doctor_gate._run_doctor_gate"),
        patch.object(flavors, "_make_kas_ctx", return_value=kas_ctx),
        patch.object(flavors, "_finish_build"),
        patch.object(flavors, "verify_narrowing", return_value=narrowing) as probe,
        patch.object(flavors.step_kas, "run_build", return_value=0) as run_build,
        patch.object(flavors.step_artifacts, "persist_run_artifacts") as persist,
    ):
        try:
            flavors._run_byo_build(cfg, MagicMock(), ctx)
            exit_code = None
        except typer.Exit as exc:
            exit_code = exc.exit_code
    return SimpleNamespace(probe=probe, run_build=run_build, persist=persist), exit_code


def test_refusal_exits_one_without_building(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, selection=select(["curl"]))
    mocks, code = _run(tmp_path, ctx, NarrowingResult("nope", None))
    assert code == 1
    mocks.probe.assert_called_once()
    mocks.run_build.assert_not_called()
    mocks.persist.assert_called_once()


def test_pass_keeps_overlays_and_builds(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, selection=select(["curl"]))
    mocks, code = _run(tmp_path, ctx, NarrowingResult(None, "scarthgap"))
    assert code is None
    assert mocks.probe.call_args.args[0].extra_overlays == ctx.extra_overlays
    assert mocks.run_build.call_args.kwargs["extra_overlays"] == ctx.extra_overlays
    mocks.persist.assert_not_called()


def test_dry_run_never_probes(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, selection=select(["curl"]), dry_run=True)
    mocks, _ = _run(tmp_path, ctx, NarrowingResult("nope", None))
    mocks.probe.assert_not_called()
    mocks.run_build.assert_called_once()


def test_no_selection_never_probes(tmp_path: Path) -> None:
    mocks, _ = _run(tmp_path, _ctx(tmp_path, selection=None), NarrowingResult("nope", None))
    mocks.probe.assert_not_called()
    mocks.run_build.assert_called_once()
