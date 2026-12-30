"""Console prints in steps/kas_graph_capture.py must survive bracketed runtime text."""

from __future__ import annotations

import io
from typing import Any, cast

from rich.console import Console

from bakar.observability import RunLogger
from bakar.steps import kas_build, kas_graph_capture, kas_shell

TOKEN = "[/x] [build]"


def _logger(tmp_path) -> tuple[RunLogger, io.StringIO]:
    buf = io.StringIO()
    log = RunLogger(runs_dir=tmp_path / "runs", render_console=Console(file=buf, width=300, force_terminal=False))
    return log, buf


def test_multi_target_notice_prints_a_bracketed_target_verbatim(monkeypatch, tmp_path) -> None:
    def _fake_dump(_ctx, invocation):
        invocation.capture_to.write_text(f"target:\n  - '{TOKEN}'\n  - other\n")
        return 0

    monkeypatch.setattr(kas_shell, "run_kas_subcommand", _fake_dump)
    ctx: Any = type("Ctx", (), {"target": None, "kas_arg": None})()

    with _logger(tmp_path)[0] as log:
        buf = cast("io.StringIO", log.console.file)
        target = kas_graph_capture._resolve_capture_target(ctx, log)

    assert target == TOKEN
    assert "2 targets" in buf.getvalue()
    assert TOKEN in buf.getvalue()


def test_captured_notice_prints_a_bracketed_target_verbatim(monkeypatch, tmp_path) -> None:
    import os

    cfg = type(
        "Cfg",
        (),
        {
            "bsp_root": tmp_path,
            "build_dir_name": "build",
            "resolved_tmpdir": tmp_path / "build" / "tmp",
            "capture_graph": True,
        },
    )()
    ctx: Any = type("Ctx", (), {"target": TOKEN, "cfg": cfg})()
    topdir = cfg.resolved_tmpdir.parent
    topdir.mkdir(parents=True)
    start_time = 2_000_000.0

    def _fake_capture(_ctx, _cmd, _capture):
        for name in kas_build.GRAPH_ARTIFACTS:
            artifact = topdir / name
            artifact.write_text("x")
            os.utime(artifact, (start_time + 60, start_time + 60))
        return 0

    monkeypatch.setattr(kas_graph_capture, "_wait_for_cooker_idle", lambda *_a, **_k: True)
    monkeypatch.setattr(kas_shell, "run_shell_capture", _fake_capture)
    monkeypatch.setattr(kas_build.time, "time", lambda: start_time)

    with _logger(tmp_path)[0] as log:
        buf = cast("io.StringIO", log.console.file)
        result = kas_build._capture_dependency_graph(ctx, log)

    assert result is not None
    assert f"captured for {TOKEN}" in buf.getvalue()
