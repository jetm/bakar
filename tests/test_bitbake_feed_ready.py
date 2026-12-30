"""Tests for ``build_targets`` with a ``feed_selection``.

The narrowing overlay joins the kas overlays last, ``verify_narrowing`` runs
before bitbake, and a refusal returns without ever reaching ``run_shell_live``.
No build ever starts: ``run_shell_live`` and ``verify_narrowing`` are
stubbed.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from rich.console import Console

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


def _terminal(run_id: str, workspace: Path) -> tuple[dict, int | None]:
    """The run's terminal event and the exit code ``bakar wait`` reads from it."""
    from bakar.commands.status import _terminal_exit_code
    from bakar.run_records import last_run_event

    runs = [p for p in workspace.rglob(run_id) if (p / "events.jsonl").is_file()]
    assert len(runs) == 1
    rec = last_run_event(runs[0] / "events.jsonl", lambda r: r.get("event") in ("run_end", "run_error"))
    assert rec is not None
    return rec, _terminal_exit_code(runs[0])


def test_refused_narrowing_ends_the_run_failed(nxp_workspace: Path) -> None:
    with (
        patch("bakar.commands.bitbake.run_shell_live", MagicMock(return_value=0)),
        patch("bakar.commands.bitbake.verify_narrowing", return_value=NarrowingResult("probe failed", None)),
        patch("bakar.commands.bitbake.persist_run_artifacts"),
    ):
        result = _build(nxp_workspace, feed_selection=_SELECTION)

    rec, wait_code = _terminal(result.run_id, nxp_workspace)
    assert rec["exit_code"] == 1
    assert wait_code == 1


def test_failing_bitbake_ends_the_run_with_its_status(nxp_workspace: Path) -> None:
    with (
        patch("bakar.commands.bitbake.run_shell_live", MagicMock(return_value=3)),
        patch("bakar.commands.bitbake.verify_narrowing", return_value=NarrowingResult(None, "scarthgap")),
        patch("bakar.commands.bitbake.persist_run_artifacts"),
    ):
        result = _build(nxp_workspace, feed_selection=_SELECTION)

    rec, wait_code = _terminal(result.run_id, nxp_workspace)
    assert result.exit_code == 3
    assert rec["exit_code"] == 3
    assert wait_code == 3


def test_passing_run_ends_with_zero(nxp_workspace: Path) -> None:
    with (
        patch("bakar.commands.bitbake.run_shell_live", MagicMock(return_value=0)),
        patch("bakar.commands.bitbake.verify_narrowing", return_value=NarrowingResult(None, "scarthgap")),
        patch("bakar.commands.bitbake.persist_run_artifacts"),
    ):
        result = _build(nxp_workspace, feed_selection=_SELECTION)

    rec, wait_code = _terminal(result.run_id, nxp_workspace)
    assert rec["event"] == "run_end"
    assert rec["exit_code"] == 0
    assert wait_code == 0


def _passing_verify():
    return patch("bakar.commands.bitbake.verify_narrowing", return_value=NarrowingResult(None, "scarthgap"))


def _events(run_id: str, workspace: Path) -> list[dict]:
    import json

    runs = [p for p in workspace.rglob(run_id) if (p / "events.jsonl").is_file()]
    assert len(runs) == 1
    return [json.loads(line) for line in (runs[0] / "events.jsonl").read_text().splitlines() if line.strip()]


def test_refusing_pair_check_never_starts_bitbake_and_fails_the_step(nxp_workspace: Path) -> None:
    live = MagicMock(return_value=0)
    seen: list[str] = []

    def refuse(codename: str) -> str:
        seen.append(codename)
        return "publish pair refused: wrynose"

    with (
        patch("bakar.commands.bitbake.run_shell_live", live),
        _passing_verify(),
        patch("bakar.commands.bitbake.persist_run_artifacts") as persist,
    ):
        result = _build(nxp_workspace, feed_selection=_SELECTION, pair_check=refuse)

    live.assert_not_called()
    persist.assert_called_once()
    assert seen == ["scarthgap"]
    assert result.exit_code == 1
    assert result.refusal == "publish pair refused: wrynose"
    events = [e for e in _events(result.run_id, nxp_workspace) if e.get("step") == "feed_ready"]
    assert [e["event"] for e in events].count("step_fail") == 1
    fail = next(e for e in events if e["event"] == "step_fail")
    assert fail["reason"] == "publish pair refused"
    # The probe's output files hold the codename the refusal rests on, so the error names them.
    assert fail["error"].startswith("publish pair refused: wrynose (see ")
    assert "feed-ready-probe.log" in fail["error"]
    assert "feed-ready-probe.err" in fail["error"]
    rec, wait_code = _terminal(result.run_id, nxp_workspace)
    assert rec["exit_code"] == 1
    assert wait_code == 1


def test_passing_pair_check_starts_bitbake(nxp_workspace: Path) -> None:
    calls: list[dict] = []
    with (
        patch("bakar.commands.bitbake.run_shell_live", _live(calls)),
        _passing_verify(),
        patch("bakar.commands.bitbake.persist_run_artifacts"),
    ):
        result = _build(nxp_workspace, feed_selection=_SELECTION, pair_check=lambda codename: None)

    assert len(calls) == 1
    assert result.exit_code == 0
    assert result.refusal is None
    assert result.codename == "scarthgap"


def test_pair_check_runs_and_can_refuse_when_the_probe_reports_no_usable_codename(nxp_workspace: Path) -> None:
    # parse_probe reports an unusable DISTRO_CODENAME as None; that must not skip the check.
    live = MagicMock(return_value=0)
    seen: list[str | None] = []

    def refuse(codename: str | None) -> str:
        seen.append(codename)
        return "the build declares no release and channel; request one with --release and --channel"

    with (
        patch("bakar.commands.bitbake.run_shell_live", live),
        patch("bakar.commands.bitbake.verify_narrowing", return_value=NarrowingResult(None, None)),
        patch("bakar.commands.bitbake.persist_run_artifacts"),
    ):
        result = _build(nxp_workspace, feed_selection=_SELECTION, pair_check=refuse)

    live.assert_not_called()
    assert seen == [None]
    assert result.exit_code == 1
    assert result.refusal is not None
    assert result.refusal.startswith("the build declares no release and channel")


def test_pair_check_is_not_called_after_a_narrowing_refusal(nxp_workspace: Path) -> None:
    check = MagicMock(return_value=None)
    with (
        patch("bakar.commands.bitbake.run_shell_live", MagicMock(return_value=0)),
        patch("bakar.commands.bitbake.verify_narrowing", return_value=NarrowingResult("probe failed", None)),
        patch("bakar.commands.bitbake.persist_run_artifacts"),
    ):
        result = _build(nxp_workspace, feed_selection=_SELECTION, pair_check=check)

    check.assert_not_called()
    assert result.refusal == "probe failed"


def test_narrowing_refusal_with_markup_is_printed_verbatim(
    nxp_workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hostile = "lock held [/x] [build]"
    with (
        patch("bakar.commands.bitbake.console", Console(width=200)),
        patch("bakar.commands.bitbake.verify_narrowing", return_value=NarrowingResult(hostile, None)),
        patch("bakar.commands.bitbake.persist_run_artifacts"),
    ):
        result = _build(nxp_workspace, feed_selection=_SELECTION)

    assert result.refusal == hostile
    assert hostile in capsys.readouterr().out
