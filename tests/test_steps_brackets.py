"""Bracketed text survives the markup-on prints in steps/dispatch_stop and steps/kas_build."""

from __future__ import annotations

import io
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from rich.console import Console

import bakar.steps.kas_build as step_kas
from bakar import lock_gate
from bakar.config import BuildConfig
from bakar.observability import RunLogger
from bakar.output_mode import OutputMode
from bakar.steps import dispatch_ssh, dispatch_stop, kas_artifacts
from bakar.steps.kas_build import KasBuildContext, _PtyOutcome

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

TOKEN = "[/x] [build]"


def test_stop_remote_dispatch_lists_bracketed_unit_names(monkeypatch: pytest.MonkeyPatch) -> None:
    buf = io.StringIO()
    monkeypatch.setattr(dispatch_ssh, "console", Console(file=buf, width=300, force_terminal=False))
    units = [dispatch_stop.DispatchUnit(f"unit-{TOKEN}"), dispatch_stop.DispatchUnit("other")]
    monkeypatch.setattr(dispatch_stop, "_running_dispatch_units", lambda host: units)

    assert dispatch_stop.stop_remote_dispatch("builder", force=False, grace_seconds=1.0) is False

    assert f"unit-{TOKEN}" in buf.getvalue()


def test_run_build_exec_line_keeps_bracketed_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    buf = io.StringIO()
    cfg = BuildConfig(
        workspace=tmp_path,
        bsp_family="generic",
        machine="qemux86-64",
        distro="generic",
        image="generic",
        manifest="",
        repo_url="https://example.invalid/repo.git",
        repo_branch="",
    )
    cfg.bsp_root.mkdir(parents=True, exist_ok=True)
    kas_yaml = cfg.bsp_root / "build.yml"
    kas_yaml.write_text("header:\n  version: 14\nmachine: qemux86-64\n")
    overlay = cfg.bsp_root / "overlay.yml"
    overlay.write_text("header:\n  version: 14\n")

    monkeypatch.setattr(step_kas, "clear_stale_bitbake_locks", lambda cfg: lock_gate.LockClearOutcome(removed=[]))
    monkeypatch.setattr(step_kas.build_stop, "check_unclean_stop", lambda *a, **kw: None)
    monkeypatch.setattr(kas_artifacts, "persist_run_artifacts", lambda *a, **kw: None)
    monkeypatch.setattr(step_kas.build_scope, "wrap_build_command", lambda cmd, *a, **kw: ["echo", "[/x]", "[build]"])
    monkeypatch.setattr(step_kas, "_run_pty_with_ui", lambda *a, **kw: _PtyOutcome(rc=0))

    with RunLogger(
        runs_dir=tmp_path / "runs", render_console=Console(file=buf, width=300, force_terminal=False)
    ) as log:
        ctx = replace(
            KasBuildContext(cfg=cfg, log=log, kas_yaml=kas_yaml, overlay_source=overlay), output_mode=OutputMode.RICH
        )
        assert step_kas.run_build(ctx) == 0

    assert f"exec: echo {TOKEN}" in buf.getvalue()
