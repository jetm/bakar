"""Tests for ``bakar.commands._feed_ready_build``: refusals, overlay location, narrowing probe."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import typer

from bakar.commands import _feed_ready_build as mod
from bakar.feed_ready import overlay_name, select

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

_OK: dict[str, Any] = {
    "feed": False,
    "cve": False,
    "sbom": False,
    "target": None,
    "image": None,
    "dry_run_script": False,
    "multi_release_preset": False,
    "kas_task": None,
    "avocado_build": True,
}


class FakeLog:
    def __init__(self, run_dir: Path, *, feed_ready_error: OSError | None = None) -> None:
        self.run_dir = run_dir
        self.events: list[tuple] = []
        self._err = feed_ready_error

    def step_start(self, step, **f):
        self.events.append(("start", step, f))

    def step_ok(self, step, **f):
        self.events.append(("ok", step, f))

    def step_fail(self, step, reason, **f):
        self.events.append(("fail", step, reason, f))

    def feed_ready(self, recipes, codename):
        if self._err:
            raise self._err
        self.events.append(("feed_ready", tuple(recipes), codename))


def _ctx(tmp_path: Path, **kw) -> Any:
    # Stands in for KasBuildContext; verify_narrowing only reads ``.log``.
    return SimpleNamespace(log=FakeLog(tmp_path, **kw))


def _runner(text: str = "", code: int = 0, err: str = "", raises: BaseException | None = None):
    seen: dict = {}

    def run(ctx, command, capture):
        seen["command"], seen["capture"] = command, capture
        if raises:
            raise raises
        capture.stdout_path.write_text(text)
        capture.stderr_path.write_text(err)
        return code

    run.seen = seen  # ty: ignore[missing-attribute]
    return run


def _kinds(ctx) -> list[str]:
    return [e[0] for e in ctx.log.events]


@pytest.mark.parametrize(
    ("override", "needle"),
    [
        ({"feed": True}, "--feed"),
        ({"cve": True}, "--cve"),
        ({"sbom": True}, "--sbom"),
        ({"target": "x"}, "--target"),
        ({"image": "x"}, "--image"),
        ({"dry_run_script": True}, "--dry-run-script"),
        ({"multi_release_preset": True}, "multi-release"),
        ({"kas_task": "shell"}, "KAS_TASK=shell"),
        ({"avocado_build": False}, "meta-avocado"),
    ],
)
def test_each_refusal_names_its_option(override, needle) -> None:
    msg = mod.feed_recipe_refusal(**{**_OK, **override})
    assert msg is not None
    assert needle in msg


def test_feed_refusal_gives_reason() -> None:
    override: dict[str, Any] = {"feed": True}
    msg = mod.feed_recipe_refusal(**{**_OK, **override})
    assert msg is not None
    assert "partial package set" in msg


@pytest.mark.parametrize("task", [None, "", "build"])
def test_no_refusal_for_plain_build(task) -> None:
    assert mod.feed_recipe_refusal(**{**_OK, "kas_task": task}) is None


def test_write_overlay_goes_beside_kas_files(tmp_path: Path) -> None:
    sel = select(["htop"])
    cfg = SimpleNamespace(bsp_root=tmp_path)
    path = mod.write_overlay(cfg, sel)
    assert path == tmp_path / overlay_name(sel)
    assert ".bakar" not in path.parts
    assert "AVOCADO_DISTRO_FEED_TASKS" in path.read_text()


def test_write_overlay_creates_a_missing_build_directory(tmp_path: Path) -> None:
    # The first build of a machine or of a new linked worktree has no build-<stem> yet.
    sel = select(["htop"])
    build_dir = tmp_path / "ws" / "build-qemux86-64"
    assert not build_dir.exists()
    path = mod.write_overlay(SimpleNamespace(bsp_root=build_dir), sel)
    assert path == build_dir / overlay_name(sel)
    assert path.is_file()


def test_match_records_feed_ready(tmp_path: Path) -> None:
    sel = select(["htop", "mc:jetson:krn"])
    ctx = _ctx(tmp_path)
    run = _runner("NOTE: x\nhtop:do_build mc::jetson:krn:do_build gcc-native:do_build|2026-wrynose/local\n")
    res = mod.verify_narrowing(ctx, sel, runner=run, timeout=5.0)
    assert res.refusal is None
    assert res.codename == "2026-wrynose/local"
    assert ("feed_ready", ("htop", "mc:jetson:krn"), "2026-wrynose/local") in ctx.log.events
    assert _kinds(ctx) == ["start", "feed_ready", "ok"]
    cap = run.seen["capture"]
    assert cap.stdout_path.parent == tmp_path
    assert cap.stderr_path != cap.stdout_path
    assert cap.step == "feed_ready_probe"
    assert cap.env_overrides == {"SHELL": "/bin/bash"}
    assert cap.timeout == 5.0
    assert cap.isolate_process_group is True


def test_mismatch_refuses_and_records_nothing(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    run = _runner("htop:do_build avocado-image:do_build|2026-wrynose/local\n")
    res = mod.verify_narrowing(ctx, select(["htop"]), runner=run)
    assert res.refusal is not None
    assert "avocado-image:do_build" in res.refusal
    assert "feed-ready-probe.log" in res.refusal
    assert "feed_ready" not in _kinds(ctx)
    assert _kinds(ctx) == ["start", "fail"]
    assert ctx.log.events[-1][2] == "narrowing check failed"
    # The run record, not only the console, names the capture files, so status and triage can point at them.
    recorded = ctx.log.events[-1][3]["error"]
    assert "avocado-image:do_build" in recorded
    assert str(tmp_path / "feed-ready-probe.log") in recorded
    assert str(tmp_path / "feed-ready-probe.err") in recorded


def test_timeout_refuses(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    run = _runner(raises=subprocess.TimeoutExpired("kas", 1))
    res = mod.verify_narrowing(ctx, select(["htop"]), runner=run)
    assert res.refusal is not None
    assert "TimeoutExpired" in res.refusal
    assert _kinds(ctx) == ["start", "fail"]


@pytest.mark.parametrize("exc", [OSError("boom"), RuntimeError("locked"), typer.Exit(1)])
def test_runner_failures_refuse(tmp_path: Path, exc) -> None:
    ctx = _ctx(tmp_path)
    res = mod.verify_narrowing(ctx, select(["htop"]), runner=_runner(raises=exc))
    assert res.refusal is not None
    assert "feed_ready" not in _kinds(ctx)


def test_nonzero_exit_refuses(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    res = mod.verify_narrowing(ctx, select(["htop"]), runner=_runner("htop:do_build|x", code=2))
    assert res.refusal is not None
    assert "status 2" in res.refusal


def test_malformed_output_refuses(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    res = mod.verify_narrowing(ctx, select(["htop"]), runner=_runner("no separator\n"))
    assert res.refusal is not None
    assert "'|'" in res.refusal


def test_record_write_failure_refuses(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, feed_ready_error=OSError("disk full"))
    res = mod.verify_narrowing(ctx, select(["htop"]), runner=_runner("htop:do_build|2026-wrynose/local\n"))
    assert res.refusal is not None
    assert "disk full" in res.refusal
    assert _kinds(ctx) == ["start", "fail"]
