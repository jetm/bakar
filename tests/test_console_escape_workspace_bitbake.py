"""Console sinks in commands and remote dispatch survive markup-shaped text."""

from __future__ import annotations

import importlib
import io
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
import typer
from rich.console import Console

import bakar.commands.bitbake  # noqa: F401 - registers the commands on app
from bakar.cli import app
from bakar.commands import _workspace, graph
from bakar.commands._app import console as shared_console
from bakar.steps import remote_dispatch

if TYPE_CHECKING:
    from pathlib import Path

    from click.testing import Result
    from typer.testing import CliRunner as _CliRunner

pytestmark = pytest.mark.unit

HOSTILE = "[/x] [build]"


def _capture() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(file=buf, width=200, force_terminal=False), buf


def test_dispatch_bsp_unknown_manifest_prints_markup_shaped_name(monkeypatch: pytest.MonkeyPatch) -> None:
    con, buf = _capture()
    monkeypatch.setattr("bakar.commands.console", con)
    with pytest.raises(typer.Exit) as exc:
        _workspace._dispatch_bsp(f"{HOSTILE}.xml")
    assert exc.value.exit_code == 2
    assert HOSTILE in buf.getvalue()


def test_dispatch_bsp_generic_family_prints_markup_shaped_name(monkeypatch: pytest.MonkeyPatch) -> None:
    con, buf = _capture()
    monkeypatch.setattr("bakar.commands.console", con)
    monkeypatch.setattr(_workspace, "detect_bsp_family", lambda *a, **k: "generic")
    with pytest.raises(typer.Exit) as exc:
        _workspace._dispatch_bsp(f"{HOSTILE}.xml")
    assert exc.value.exit_code == 2
    assert HOSTILE in buf.getvalue()


def test_graph_text_report_prints_markup_shaped_names(monkeypatch: pytest.MonkeyPatch) -> None:
    con, buf = _capture()
    monkeypatch.setattr(graph, "console", con)
    insights = {
        "package_count": 1,
        "longest_chain": [HOSTILE, "b"],
        "cycle": [HOSTILE, "b"],
        "critical": [(HOSTILE, 3)],
        "blast_radius": 1,
    }
    graph._print_text_report("busybox", insights, [(HOSTILE, 2)])
    assert buf.getvalue().count(HOSTILE) == 4


def test_listtasks_failure_prints_markup_shaped_output(runner: _CliRunner, nxp_workspace: Path) -> None:
    def fake_capture(ctx, command, capture):
        capture.stdout_path.parent.mkdir(parents=True, exist_ok=True)
        capture.stdout_path.write_text(HOSTILE)
        return 7

    with patch("bakar.commands.bitbake.run_shell_capture", fake_capture):
        result = runner.invoke(
            app,
            [
                "bitbake",
                "busybox",
                "-c",
                "listtasks",
                "--manifest",
                "imx-6.6.52-2.2.0.xml",
                "--workspace",
                str(nxp_workspace),
            ],
        )
    assert result.exit_code == 7, result.output
    assert HOSTILE in result.stderr


CAPTURED = "[/build] [WARNING]"


def _invoke_inspect(
    monkeypatch: pytest.MonkeyPatch,
    runner: _CliRunner,
    workspace: Path,
    steps: dict[str, tuple[int, str]],
    *extra: str,
    recipe: str = "busybox",
) -> tuple[Result, str]:
    """Run ``bakar inspect`` with each capture step faked from ``steps``; unlisted steps succeed empty."""
    module = importlib.import_module("bakar.commands.inspect")
    con, buf = _capture()

    def fake_capture(ctx, command, capture):
        rc, text = steps.get(capture.step, (0, ""))
        capture.stdout_path.parent.mkdir(parents=True, exist_ok=True)
        capture.stdout_path.write_text(text)
        return rc

    monkeypatch.setattr(module, "run_shell_capture", fake_capture)
    monkeypatch.setattr(module, "console", con)
    result = runner.invoke(
        app,
        ["inspect", recipe, "--manifest", "imx-6.6.52-2.2.0.xml", "--workspace", str(workspace), *extra],
    )
    return result, buf.getvalue()


@pytest.mark.parametrize(
    ("step", "extra"),
    [
        ("inspect_show_recipes", ()),
        ("inspect_env", ()),
        ("inspect_topdir", ("--recursive",)),
        ("inspect_recursive", ("--recursive",)),
        ("inspect_pn_buildlist", ("--recursive",)),
    ],
)
def test_inspect_captured_output_of_failed_step_is_plain_text(
    monkeypatch: pytest.MonkeyPatch,
    runner: _CliRunner,
    nxp_workspace: Path,
    step: str,
    extra: tuple[str, ...],
) -> None:
    steps = {"inspect_topdir": (0, 'TOPDIR="/build/[/x]"\n'), step: (7, CAPTURED)}
    result, out = _invoke_inspect(monkeypatch, runner, nxp_workspace, steps, *extra, recipe="bad[/r]")
    assert result.exit_code == 7, result.exception
    assert CAPTURED in out
    assert ("/build/[/x]" if step == "inspect_pn_buildlist" else "bad[/r]") in out


def test_inspect_captured_output_of_unresolved_topdir_is_plain_text(
    monkeypatch: pytest.MonkeyPatch, runner: _CliRunner, nxp_workspace: Path
) -> None:
    # No TOPDIR= line and more than one line of text: no value can be resolved.
    steps = {"inspect_topdir": (0, f"NOTE\n{CAPTURED}")}
    result, out = _invoke_inspect(monkeypatch, runner, nxp_workspace, steps, "--recursive", recipe="bad[/r]")
    assert result.exit_code == 1, result.exception
    assert CAPTURED in out
    assert "bad[/r]" in out


def test_inspect_captured_output_values_in_report_are_plain_text(monkeypatch: pytest.MonkeyPatch) -> None:
    module = importlib.import_module("bakar.commands.inspect")
    con, buf = _capture()
    monkeypatch.setattr(module, "console", con)

    def value(name: str) -> str:
        return f"{name} {CAPTURED}"

    report = {
        "identity": {k: value(k) for k in ("PN", "PV", "PR", "layer", "recipe_file", "bbappends")},
        "sources": {k: value(k) for k in ("LICENSE", "LIC_FILES_CHKSUM")} | {"SRC_URI": "file://a[/build]"},
        "paths": {k: value(k) for k in ("WORKDIR", "S", "B", "D", "T")},
        "inherits": [value("inherit")],
        "packages": [
            {"package": value("pkg"), "rdepends": [value("pkgdep")]},
            {"package": value("lonepkg"), "rdepends": []},
        ],
        "dependencies": {k: [value(k)] for k in ("DEPENDS", "RDEPENDS", "transitive_forward", "transitive_reverse")},
    }
    module._print_report(report, output_json=False)
    out = buf.getvalue()
    names = (
        "PN",
        "PV",
        "PR",
        "layer",
        "recipe_file",
        "bbappends",
        "LICENSE",
        "LIC_FILES_CHKSUM",
        "WORKDIR",
        "S",
        "B",
        "D",
        "T",
        "inherit",
        "pkg",
        "pkgdep",
        "lonepkg",
        "DEPENDS",
        "RDEPENDS",
        "transitive_forward",
        "transitive_reverse",
    )
    for name in names:
        assert value(name) in out
    assert "file://a[/build]" in out


def test_remote_version_markup_shaped_is_printed(monkeypatch: pytest.MonkeyPatch) -> None:
    con, buf = _capture()
    monkeypatch.setattr(remote_dispatch.dispatch_ssh, "console", con)
    monkeypatch.setattr(remote_dispatch, "_local_bakar_version", lambda: "1.0 [/y]")
    assert remote_dispatch.check_versions("2.0 [/x]", assume_yes=False) is False
    assert "'1.0 [/y]'" in buf.getvalue()
    assert "'2.0 [/x]'" in buf.getvalue()


def _invoke_query(
    monkeypatch: pytest.MonkeyPatch,
    runner: _CliRunner,
    workspace: Path,
    argv: tuple[str, ...],
    steps: dict[str, tuple[int, str]],
) -> tuple[Result, str]:
    """Run ``bakar graph`` or ``diffsigs`` with each capture step faked from ``steps``."""
    module = importlib.import_module(f"bakar.commands.{argv[0]}")
    con, buf = _capture()

    def fake_capture(ctx, cmd, capture):
        rc, text = steps.get(capture.step, (0, ""))
        capture.stdout_path.parent.mkdir(parents=True, exist_ok=True)
        capture.stdout_path.write_text(text)
        return rc

    monkeypatch.setattr(module, "run_shell_capture", fake_capture)
    monkeypatch.setattr(module, "console", con)
    result = runner.invoke(
        app,
        [*argv, "--manifest", "imx-6.6.52-2.2.0.xml", "--workspace", str(workspace)],
    )
    return result, buf.getvalue()


@pytest.mark.parametrize(
    "case",
    [
        ("graph_topdir", 7, CAPTURED, "bad[/r]"),
        ("graph_topdir", 0, f"NOTE\n{CAPTURED}", "bad[/r]"),
        ("graph_generate", 7, CAPTURED, "bad[/r]"),
        ("graph_task_depends", 7, CAPTURED, "/build/[/x]"),
        ("graph_pn_buildlist", 7, CAPTURED, "/build/[/x]"),
    ],
)
def test_graph_captured_output_of_failed_step_is_plain_text(
    monkeypatch: pytest.MonkeyPatch,
    runner: _CliRunner,
    nxp_workspace: Path,
    case: tuple[str, int, str, str],
) -> None:
    step, rc, text, named = case
    steps = {"graph_topdir": (0, 'TOPDIR="/build/[/x]"\n'), step: (rc, text)}
    result, out = _invoke_query(monkeypatch, runner, nxp_workspace, ("graph", "bad[/r]"), steps)
    assert result.exit_code == (rc or 1), result.exception
    assert CAPTURED in out
    assert named in out


@pytest.mark.parametrize(
    "case",
    [
        ("diffsigs_printdiff", CAPTURED, (CAPTURED, "bad[/r]")),
        ("diffsigs_render", CAPTURED, (CAPTURED,)),
        ("diffsigs_render", "No such file [/build]", ("bad[/r]:do[/t]",)),
    ],
)
def test_diffsigs_captured_output_of_failed_step_is_plain_text(
    monkeypatch: pytest.MonkeyPatch,
    runner: _CliRunner,
    nxp_workspace: Path,
    case: tuple[str, str, tuple[str, ...]],
) -> None:
    step, text, expected = case
    result, out = _invoke_query(
        monkeypatch, runner, nxp_workspace, ("diffsigs", "bad[/r]", "do[/t]"), {step: (7, text)}
    )
    assert result.exit_code == 7, result.exception
    for part in expected:
        assert part in out


def test_diffsigs_captured_output_parsed_lines_are_plain_text(monkeypatch: pytest.MonkeyPatch) -> None:
    module = importlib.import_module("bakar.commands.diffsigs")
    con, buf = _capture()
    monkeypatch.setattr(module, "console", con)
    module._render_diffsigs(
        "Dependency on variable A[/build] was changed\n"
        "Hash for task dependency a[/x]:do_compile changed\n"
        "  Hash for task dependency m[/y]:do_fetch changed\n"
        "    Hash for task dependency z[/z]:do_patch changed\n"
        "Task dependencies changed from: ['gone[/g]'] to: ['new[/n]']\n"
    )
    out = buf.getvalue()
    for part in ("A[/build]", "a[/x]:do_compile", "m[/y]:do_fetch", "z[/z]:do_patch", "z[/z] → a[/x]"):
        assert part in out
    assert "+ new[/n]" in out
    assert "- gone[/g]" in out


def test_diffsigs_captured_output_without_structure_is_plain_text(monkeypatch: pytest.MonkeyPatch) -> None:
    module = importlib.import_module("bakar.commands.diffsigs")
    con, buf = _capture()
    monkeypatch.setattr(module, "console", con)
    module._render_diffsigs(CAPTURED)
    assert CAPTURED in buf.getvalue()


def test_shared_console_leaves_emoji_codes_alone() -> None:
    with shared_console.capture() as captured:
        shared_console.print("mc:key:busybox:do_compile", markup=False, highlight=False)

    assert "mc:key:busybox:do_compile" in captured.get()
