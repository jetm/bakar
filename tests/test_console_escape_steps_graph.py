"""Console prints in steps/kas_graph_capture.py must survive bracketed runtime text."""

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import Any, cast

import pytest
import typer
from rich.console import Console

from bakar.commands import diffsigs as diffsigs_cmd
from bakar.commands import graph as graph_cmd
from bakar.commands import show as show_cmd
from bakar.observability import RunLogger
from bakar.steps import kas_build, kas_graph_capture, kas_shell

TOKEN = "[/x] [build]"
LONG_TOKEN = f"{TOKEN} " + "segment-" * 8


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


def _narrow() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(file=buf, width=40, force_terminal=False), buf


def test_show_format_value_is_printed_verbatim(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    con, buf = _narrow()
    monkeypatch.setattr(show_cmd, "console", con)
    target = SimpleNamespace(
        cfg=SimpleNamespace(
            machine="m", distro="d", image="i", bsp_family="nxp", dl_dir=None, sstate_dir=None, kas_yaml="k.yml"
        ),
        overlay_source=tmp_path / "overlay.yml",
        extra_overlays=[],
    )
    monkeypatch.setattr(show_cmd, "resolve_query_target", lambda *a, **k: target)
    monkeypatch.setattr(show_cmd, "collect_layer_hashes", lambda cfg: [])
    monkeypatch.setattr(show_cmd, "discover_source_repos", lambda cfg: [])

    with pytest.raises(typer.Exit) as exc:
        show_cmd.show(None, None, None, False, LONG_TOKEN, None)

    assert exc.value.exit_code == 2
    assert f"'{LONG_TOKEN}'" in buf.getvalue()


def test_graph_report_header_is_printed_verbatim(monkeypatch: pytest.MonkeyPatch) -> None:
    con, buf = _narrow()
    monkeypatch.setattr(graph_cmd, "console", con)

    graph_cmd._print_text_report(LONG_TOKEN, {"package_count": 0, "blast_radius": 0}, [])

    assert f"Dependency graph for {LONG_TOKEN}" in buf.getvalue()


def test_diffsigs_report_header_is_printed_verbatim(monkeypatch: pytest.MonkeyPatch) -> None:
    con, buf = _narrow()
    monkeypatch.setattr(diffsigs_cmd, "console", con)
    target = SimpleNamespace(cfg=SimpleNamespace(kas_yaml="k.yml"), overlay_source=None, extra_overlays=[])
    monkeypatch.setattr(diffsigs_cmd, "resolve_query_target", lambda *a, **k: target)
    monkeypatch.setattr(
        "bakar.commands._query_context.KasBuildContext", lambda cfg, log, *a, **k: SimpleNamespace(log=log)
    )
    monkeypatch.setattr(diffsigs_cmd, "run_shell_capture", lambda *a, **k: 0)

    diffsigs_cmd.diffsigs(LONG_TOKEN, LONG_TOKEN, None, None, None, None, True, None)

    assert f"diffsigs: {LONG_TOKEN} {LONG_TOKEN}" in buf.getvalue()
