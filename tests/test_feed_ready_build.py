"""Tests for ``bakar.commands._feed_ready_build``: refusals, overlay location, narrowing probe."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
import typer

from bakar.commands import _feed_ready_build as mod
from bakar.feed_ready import overlay_name, select
from bakar.kas_errors import KasConfigError
from bakar.steps import kas_yaml as step_yaml

if TYPE_CHECKING:
    from pathlib import Path

    from bakar.config import BuildConfig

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
    assert "publish it as a delta with `bakar feed refresh`" in msg


@pytest.mark.parametrize("task", [None, "", "build"])
def test_no_refusal_for_plain_build(task) -> None:
    assert mod.feed_recipe_refusal(**{**_OK, "kas_task": task}) is None


def test_write_overlay_goes_beside_kas_files(tmp_path: Path) -> None:
    sel = select(["htop"])
    cfg = SimpleNamespace(bsp_root=tmp_path)
    path = mod.write_overlay(cast("BuildConfig", cfg), sel)
    assert path == tmp_path / overlay_name(sel)
    assert ".bakar" not in path.parts
    assert "AVOCADO_DISTRO_FEED_TASKS" in path.read_text()


def test_write_overlay_creates_a_missing_build_directory(tmp_path: Path) -> None:
    # The first build of a machine or of a new linked worktree has no build-<stem> yet.
    sel = select(["htop"])
    build_dir = tmp_path / "ws" / "build-qemux86-64"
    assert not build_dir.exists()
    path = mod.write_overlay(cast("BuildConfig", SimpleNamespace(bsp_root=build_dir)), sel)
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
    assert cap.emit_events is False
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


@pytest.mark.parametrize(
    ("exc", "recorded_cause"),
    [
        (RuntimeError("workspace is locked\n  held by pid 7\n"), "RuntimeError: workspace is locked held by pid 7"),
        (
            KasConfigError("dump failed\nfatal: bad ref\nlong tail", summary="dump failed: fatal: bad ref"),
            "KasConfigError: dump failed: fatal: bad ref",
        ),
        (
            KasConfigError("repair these:\n- meta-a\n- meta-b", whole=True),
            "KasConfigError: repair these: - meta-a - meta-b",
        ),
    ],
    ids=["multi-line", "summary", "whole-summary"],
)
def test_failed_step_records_the_cause_on_one_line(tmp_path: Path, exc, recorded_cause) -> None:
    ctx = _ctx(tmp_path)
    res = mod.verify_narrowing(ctx, select(["htop"]), runner=_runner(raises=exc))
    recorded = ctx.log.events[-1][3]["error"]
    captured = f"see {tmp_path / 'feed-ready-probe.log'} and {tmp_path / 'feed-ready-probe.err'}"
    assert recorded == f"{recorded_cause} ({captured})"
    # The console keeps the whole text; only the run record is collapsed.
    assert res.refusal is not None
    assert str(exc) in res.refusal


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


# --- one failed step, as the real emitters write it ---------------------------------


class _FakePopen:
    """Writes the probe's output to the redirected files and exits as told."""

    code = 0
    hang = False
    text = "htop:do_build|2026-wrynose/local\n"

    def __init__(self, cmd, *, stdout, stderr, **_kw) -> None:
        self.pid = 4242
        self.returncode: int | None = None
        stdout.write(type(self).text.encode())

    def wait(self, timeout=None) -> int:
        if type(self).hang and self.returncode is None:
            self.returncode = -9
            raise subprocess.TimeoutExpired("kas", timeout or 0.0)
        self.returncode = type(self).code
        return self.returncode


def _real_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    code: int = 0,
    hang: bool = False,
    cache_refusal: str | None = None,
):
    """Run verify_narrowing with the real run_shell_capture and a real RunLogger."""
    from contextlib import nullcontext

    from bakar.observability import RunLogger
    from bakar.steps import kas_build, kas_env, kas_shell

    cfg: Any = SimpleNamespace(bsp_root=tmp_path, workspace=tmp_path)
    monkeypatch.setattr(kas_shell, "cache_mount_refusal", lambda _cfg: cache_refusal)
    monkeypatch.setattr(kas_shell, "clear_stale_bitbake_locks", lambda _cfg: SimpleNamespace(removed=[], refusal=None))
    monkeypatch.setattr(step_yaml, "_build_kas_arg", lambda *_a, **_k: "kas.yml")
    monkeypatch.setattr(kas_env, "_build_env", lambda *_a, **_k: {})
    monkeypatch.setattr(kas_shell, "lock_owner_marker", lambda *_a, **_k: nullcontext())
    monkeypatch.setattr(kas_shell.repo_reuse, "keep_in_use_until_exit", lambda *_a, **_k: None)
    monkeypatch.setattr(kas_shell.build_stop, "escalate_process_tree", lambda *_a, **_k: None)
    monkeypatch.setattr(kas_shell.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(_FakePopen, "code", code)
    monkeypatch.setattr(_FakePopen, "hang", hang)
    with RunLogger(runs_dir=tmp_path / "runs") as log:
        ctx = kas_build.KasBuildContext(cfg=cfg, log=log, kas_yaml=tmp_path / "k.yml", overlay_source=tmp_path)
        res = mod.verify_narrowing(ctx, select(["htop"]), timeout=5.0)
        run_dir = log.run_dir
    return res, run_dir


def _events(run_dir: Path) -> list[dict]:
    import json

    return [json.loads(line) for line in (run_dir / "events.jsonl").read_text().splitlines() if line]


def _step_events(run_dir: Path, kind: str) -> list[dict]:
    return [e for e in _events(run_dir) if e.get("event") == kind]


@pytest.mark.parametrize("mode", ["exit2", "timeout"])
def test_failed_probe_leaves_one_failed_feed_ready_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from bakar import triage
    from bakar.commands import status

    res, run_dir = _real_probe(tmp_path, monkeypatch, code=2, hang=mode == "timeout")
    assert res.refusal is not None
    fails = _step_events(run_dir, "step_fail")
    assert [e["step"] for e in fails] == ["feed_ready"]
    assert "feed-ready-probe.log" in fails[0]["error"]
    assert "feed-ready-probe.err" in fails[0]["error"]

    reported = status._event_failure(run_dir)
    assert reported is not None
    assert reported["step"] == "feed_ready"
    report = triage.analyse(run_dir, tmp_path)
    assert report.failing_step == "feed_ready"
    assert report.fail_reason == reported["error"] == fails[0]["error"]


def test_a_refusal_before_the_probe_starts_keeps_its_cause_in_the_failed_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bakar import triage
    from bakar.commands import status

    cause = "cache mount /srv/sstate is unresponsive"
    res, run_dir = _real_probe(tmp_path, monkeypatch, cache_refusal=cause)
    assert res.refusal is not None
    assert cause in res.refusal
    fails = _step_events(run_dir, "step_fail")
    assert [e["step"] for e in fails] == ["feed_ready"]
    assert cause in fails[0]["error"]
    reported = status._event_failure(run_dir)
    assert reported is not None
    assert cause in str(reported["error"])
    assert cause in str(triage.analyse(run_dir, tmp_path).fail_reason)


def test_passing_probe_logs_one_step_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    res, run_dir = _real_probe(tmp_path, monkeypatch)
    assert res.refusal is None
    assert [e["step"] for e in _step_events(run_dir, "step_ok")] == ["feed_ready"]
    assert _step_events(run_dir, "step_fail") == []
    assert [e["step"] for e in _step_events(run_dir, "step_start")] == ["feed_ready"]
