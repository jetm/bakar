"""Tests for the ``bakar graph`` command.

Drives the command through the Typer ``CliRunner``. Container exec is
monkeypatched via ``patch("bakar.commands.graph.run_shell_capture")`` so no
real kas-container is needed.

The fake ``run_shell_capture`` writes controlled text to each ``stdout_path``
in call order (TOPDIR resolution, ``bitbake -g``, ``task-depends.dot``,
``pn-buildlist``) and returns a configurable exit code, letting the tests
verify:

- A failing ``bitbake -g`` propagates a non-zero exit instead of printing
  empty graph data as success.
- ``--format json`` emits valid JSON carrying the ``blast_radius`` key.
- The default text output contains the package count and a cycle report.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

import bakar.commands.graph  # noqa: F401 - registers the command on app
from bakar.cli import app
from tests._fakes import make_fake_run_shell_capture as _make_fake_capture
from tests.conftest import PN_CYCLE_TASK_DAG_DOT

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner as _CliRunner

pytestmark = pytest.mark.unit

_MANIFEST = "imx-6.6.52-2.2.0.xml"
_RECIPE = "busybox"

# ---------------------------------------------------------------------------
# Fixture payloads (representative bitbake output excerpts)
# ---------------------------------------------------------------------------

_TOPDIR_OK = 'TOPDIR="/build"\n'

_BITBAKE_G_OK = "NOTE: Generating dependency graph...\n"

# Acyclic task-depends.dot: busybox depends on glibc and libc-glibc.
_TASK_DEPENDS_ACYCLIC = """\
digraph depends {
"busybox.do_compile" -> "glibc.do_populate_sysroot"
"busybox.do_compile" -> "libc-glibc.do_populate_sysroot"
"glibc.do_populate_sysroot" -> "libc-glibc.do_populate_sysroot"
}
"""

_PN_BUILDLIST_OK = """\
busybox
glibc
libc-glibc
"""

# Cyclic task-depends.dot: a -> b -> a.
_TASK_DEPENDS_CYCLE = """\
digraph depends {
"a.do_compile" -> "b.do_compile"
"b.do_compile" -> "a.do_compile"
}
"""

# PN_CYCLE_TASK_DAG_DOT (imported below from conftest.py) is a task-level
# DAG whose PN collapse is cyclic, shared with test_graph_analyze.py so the
# shape - and the property guard that protects it there - cannot drift.

_PN_BUILDLIST_AB = """\
a
b
"""

_BITBAKE_G_ERROR = "ERROR: Nothing PROVIDES 'no-such-recipe'\n"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


# Full happy path: TOPDIR, bitbake -g, task-depends.dot, pn-buildlist.
def _acyclic_payloads() -> list[tuple[str, int]]:
    return [
        (_TOPDIR_OK, 0),
        (_BITBAKE_G_OK, 0),
        (_TASK_DEPENDS_ACYCLIC, 0),
        (_PN_BUILDLIST_OK, 0),
    ]


def _cycle_payloads() -> list[tuple[str, int]]:
    return [
        (_TOPDIR_OK, 0),
        (_BITBAKE_G_OK, 0),
        (_TASK_DEPENDS_CYCLE, 0),
        (_PN_BUILDLIST_OK, 0),
    ]


def _pn_cycle_task_dag_payloads() -> list[tuple[str, int]]:
    return [
        (_TOPDIR_OK, 0),
        (_BITBAKE_G_OK, 0),
        (PN_CYCLE_TASK_DAG_DOT, 0),
        (_PN_BUILDLIST_AB, 0),
    ]


# ---------------------------------------------------------------------------
# bitbake -g failure: non-zero exit
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_bitbake_g_failure_exits_nonzero(runner: _CliRunner, nxp_workspace: Path) -> None:
    """A failing ``bitbake -g`` propagates a non-zero exit."""
    calls: list[dict] = []
    # TOPDIR resolves, but bitbake -g fails.
    fake = _make_fake_capture([(_TOPDIR_OK, 0), (_BITBAKE_G_ERROR, 1)], calls)

    with patch("bakar.commands.graph.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["graph", "no-such-recipe", "--manifest", _MANIFEST, "--workspace", str(nxp_workspace)],
        )

    assert result.exit_code != 0


@pytest.mark.unit
def test_bitbake_g_failure_surfaces_error(runner: _CliRunner, nxp_workspace: Path) -> None:
    """The bitbake error is surfaced, not swallowed, on a graph failure."""
    calls: list[dict] = []
    fake = _make_fake_capture([(_TOPDIR_OK, 0), (_BITBAKE_G_ERROR, 1)], calls)

    with patch("bakar.commands.graph.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["graph", "no-such-recipe", "--manifest", _MANIFEST, "--workspace", str(nxp_workspace)],
        )

    combined = (result.output or "").lower()
    assert "failed" in combined or "nothing provides" in combined
    # The artifact retrieval calls must not have run after the failure.
    assert len(calls) == 2


@pytest.mark.unit
def test_topdir_failure_exits_nonzero(runner: _CliRunner, nxp_workspace: Path) -> None:
    """A failing TOPDIR resolution propagates a non-zero exit."""
    calls: list[dict] = []
    fake = _make_fake_capture([("ERROR\n", 1)], calls)

    with patch("bakar.commands.graph.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["graph", _RECIPE, "--manifest", _MANIFEST, "--workspace", str(nxp_workspace)],
        )

    assert result.exit_code != 0
    assert len(calls) == 1


@pytest.mark.unit
def test_artifact_retrieval_failure_exits_nonzero(runner: _CliRunner, nxp_workspace: Path) -> None:
    """A failed ``cat task-depends.dot`` exits non-zero, not a false-success empty report."""
    calls: list[dict] = []
    # TOPDIR + bitbake -g succeed, but reading task-depends.dot fails.
    fake = _make_fake_capture(
        [
            (_TOPDIR_OK, 0),
            (_BITBAKE_G_OK, 0),
            ("cat: /build/task-depends.dot: No such file or directory\n", 1),
        ],
        calls,
    )

    with patch("bakar.commands.graph.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["graph", _RECIPE, "--manifest", _MANIFEST, "--workspace", str(nxp_workspace)],
        )

    assert result.exit_code != 0
    # pn-buildlist retrieval must not run after the dot retrieval failed.
    assert len(calls) == 3


# ---------------------------------------------------------------------------
# --format json
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_json_output_valid_with_blast_radius(runner: _CliRunner, nxp_workspace: Path) -> None:
    """``--format json`` emits valid JSON containing the blast-radius key."""
    calls: list[dict] = []
    fake = _make_fake_capture(_acyclic_payloads(), calls)

    with patch("bakar.commands.graph.run_shell_capture", fake):
        result = runner.invoke(
            app,
            [
                "graph",
                _RECIPE,
                "--manifest",
                _MANIFEST,
                "--workspace",
                str(nxp_workspace),
                "--format",
                "json",
            ],
        )

    assert result.exit_code == 0, result.output
    doc = json.loads(result.output)
    assert "blast_radius" in doc
    assert doc["target"] == _RECIPE


# ---------------------------------------------------------------------------
# default text output
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_text_output_has_package_count_and_cycle_report(runner: _CliRunner, nxp_workspace: Path) -> None:
    """Default text output contains the package count and a cycle report."""
    calls: list[dict] = []
    fake = _make_fake_capture(_acyclic_payloads(), calls)

    with patch("bakar.commands.graph.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["graph", _RECIPE, "--manifest", _MANIFEST, "--workspace", str(nxp_workspace)],
        )

    assert result.exit_code == 0, result.output
    assert "packages in scope" in result.output
    # pn-buildlist has three non-empty lines.
    assert "3" in result.output
    # Acyclic graph: cycle report reads "no cycles".
    assert "no cycles" in result.output


@pytest.mark.unit
def test_text_output_reports_seeded_cycle(runner: _CliRunner, nxp_workspace: Path) -> None:
    """A cyclic graph names the cycle in the cycle report."""
    calls: list[dict] = []
    fake = _make_fake_capture(_cycle_payloads(), calls)

    with patch("bakar.commands.graph.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["graph", _RECIPE, "--manifest", _MANIFEST, "--workspace", str(nxp_workspace)],
        )

    assert result.exit_code == 0, result.output
    assert "cycle" in result.output.lower()
    # Both seeded cycle members appear, named as task nodes, not bare recipes.
    assert "a.do_compile" in result.output and "b.do_compile" in result.output


@pytest.mark.unit
def test_json_output_genuine_cycle_uses_task_level_naming(runner: _CliRunner, nxp_workspace: Path) -> None:
    """A genuine task-level cycle serializes to JSON with exact
    ``<recipe>.do_<task>`` node names - not bare recipes, and not
    truncated or collapsed by the output layer."""
    calls: list[dict] = []
    fake = _make_fake_capture(_cycle_payloads(), calls)

    with patch("bakar.commands.graph.run_shell_capture", fake):
        result = runner.invoke(
            app,
            [
                "graph",
                _RECIPE,
                "--manifest",
                _MANIFEST,
                "--workspace",
                str(nxp_workspace),
                "--format",
                "json",
            ],
        )

    assert result.exit_code == 0, result.output
    doc = json.loads(result.output)
    assert doc["cycle"]
    assert all(re.fullmatch(r"[ab]\.do_compile", entry) for entry in doc["cycle"])


@pytest.mark.unit
def test_text_output_pn_cycle_task_dag_reports_no_cycle_and_real_chain(runner: _CliRunner, nxp_workspace: Path) -> None:
    """A graph whose task level is acyclic but whose PN collapse is
    cyclic must report "no cycles" and a non-empty task-level chain -
    not a fake cycle and not an empty chain."""
    calls: list[dict] = []
    fake = _make_fake_capture(_pn_cycle_task_dag_payloads(), calls)

    with patch("bakar.commands.graph.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["graph", "a", "--manifest", _MANIFEST, "--workspace", str(nxp_workspace)],
        )

    assert result.exit_code == 0, result.output
    assert "no cycles" in result.output
    # The longest-chain line names task nodes, not bare recipes.
    assert ".do_" in result.output


@pytest.mark.unit
def test_json_output_pn_cycle_task_dag_uses_task_level_naming(runner: _CliRunner, nxp_workspace: Path) -> None:
    """``--format json`` reports an empty cycle and a task-named chain for
    a graph that is acyclic at the task level despite a cyclic PN
    collapse."""
    calls: list[dict] = []
    fake = _make_fake_capture(_pn_cycle_task_dag_payloads(), calls)

    with patch("bakar.commands.graph.run_shell_capture", fake):
        result = runner.invoke(
            app,
            [
                "graph",
                "a",
                "--manifest",
                _MANIFEST,
                "--workspace",
                str(nxp_workspace),
                "--format",
                "json",
            ],
        )

    assert result.exit_code == 0, result.output
    doc = json.loads(result.output)
    assert doc["cycle"] == []
    assert doc["longest_chain"]
    assert all(".do_" in entry for entry in doc["longest_chain"])


# ---------------------------------------------------------------------------
# --format dot
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_dot_output_emits_raw_dot(runner: _CliRunner, nxp_workspace: Path) -> None:
    """``--format dot`` prints the raw task-depends.dot text."""
    calls: list[dict] = []
    fake = _make_fake_capture(_acyclic_payloads(), calls)

    with patch("bakar.commands.graph.run_shell_capture", fake):
        result = runner.invoke(
            app,
            [
                "graph",
                _RECIPE,
                "--manifest",
                _MANIFEST,
                "--workspace",
                str(nxp_workspace),
                "--format",
                "dot",
            ],
        )

    assert result.exit_code == 0, result.output
    assert "digraph depends" in result.output


_KAS_STARTUP = "2026-12-10 10:00:00 - INFO     - kas 5.5 started on pc2\n"


def _make_kas_noisy_capture(payloads: list[tuple[str, int]], stderr_text: str | None = None):
    """Fake ``run_shell_capture`` that, like kas, writes a startup line to stderr.

    With ``capture.stderr_path`` set the startup line goes there; without it the
    line is merged into the stdout file, as the real capture does.
    """
    payload_iter = iter(payloads)

    def fake_capture(ctx, command, capture):
        text, rc = next(payload_iter)
        capture.stdout_path.parent.mkdir(parents=True, exist_ok=True)
        noise = stderr_text if stderr_text is not None else _KAS_STARTUP
        if capture.stderr_path is not None:
            capture.stderr_path.write_text(noise)
            capture.stdout_path.write_text(text)
        else:
            capture.stdout_path.write_text(noise + text)
        return rc

    return fake_capture


def _invoke_graph(runner: _CliRunner, workspace: Path, fake, *extra: str):
    with patch("bakar.commands.graph.run_shell_capture", fake):
        return runner.invoke(
            app,
            ["graph", _RECIPE, "--manifest", _MANIFEST, "--workspace", str(workspace), *extra],
        )


@pytest.mark.unit
def test_dot_stdout_is_only_the_graph(runner: _CliRunner, nxp_workspace: Path) -> None:
    """A kas startup line never reaches stdout of ``--format dot``."""
    result = _invoke_graph(runner, nxp_workspace, _make_kas_noisy_capture(_acyclic_payloads()), "--format", "dot")

    assert result.exit_code == 0, result.output
    assert result.stdout.startswith("digraph")
    assert "INFO" not in result.stdout
    assert "kas 5.5 started" not in result.stdout


@pytest.mark.unit
def test_dot_capture_gets_its_own_stderr_file(runner: _CliRunner, nxp_workspace: Path) -> None:
    """The ``cat`` of the dot is captured with a stderr path distinct from its stdout path."""
    calls: list[dict] = []
    fake = _make_fake_capture(_acyclic_payloads(), calls)

    result = _invoke_graph(runner, nxp_workspace, fake, "--format", "dot")

    assert result.exit_code == 0, result.output
    dot_call = calls[2]
    assert dot_call["stderr_path"] is not None
    assert dot_call["stderr_path"] != dot_call["stdout_path"]


@pytest.mark.unit
def test_failed_dot_cat_shows_the_stderr_file(runner: _CliRunner, nxp_workspace: Path) -> None:
    """A failing ``cat`` of the dot names its error, which lives in the stderr file."""
    payloads = [(_TOPDIR_OK, 0), (_BITBAKE_G_OK, 0), ("", 1)]
    fake = _make_kas_noisy_capture(payloads, stderr_text="cat: /build/task-depends.dot: No such file\n")

    result = _invoke_graph(runner, nxp_workspace, fake, "--format", "dot")

    assert result.exit_code == 1
    assert "could not read /build/task-depends.dot" in result.output
    assert "cat: /build/task-depends.dot: No such file" in result.output
    assert result.stdout == ""


@pytest.mark.unit
def test_text_report_goes_to_stderr_with_empty_stdout(runner: _CliRunner, nxp_workspace: Path) -> None:
    """The default text report is a diagnostic on stderr; stdout stays empty."""
    result = _invoke_graph(runner, nxp_workspace, _make_kas_noisy_capture(_acyclic_payloads()))

    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    assert "packages in scope" in result.stderr


@pytest.mark.unit
def test_json_stdout_is_one_document_despite_startup_line(runner: _CliRunner, nxp_workspace: Path) -> None:
    """``--format json`` prints one JSON document on stdout when kas emits a startup line."""
    result = _invoke_graph(runner, nxp_workspace, _make_kas_noisy_capture(_acyclic_payloads()), "--format", "json")

    assert result.exit_code == 0, result.output
    assert "blast_radius" in json.loads(result.stdout)


# ---------------------------------------------------------------------------
# --depth honored
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_depth_flag_accepted(runner: _CliRunner, nxp_workspace: Path) -> None:
    """``--depth`` is accepted and reflected in JSON output."""
    calls: list[dict] = []
    fake = _make_fake_capture(_acyclic_payloads(), calls)

    with patch("bakar.commands.graph.run_shell_capture", fake):
        result = runner.invoke(
            app,
            [
                "graph",
                _RECIPE,
                "--manifest",
                _MANIFEST,
                "--workspace",
                str(nxp_workspace),
                "--format",
                "json",
                "--depth",
                "1",
            ],
        )

    assert result.exit_code == 0, result.output
    doc = json.loads(result.output)
    assert doc["depth"] == 1


# ---------------------------------------------------------------------------
# unparsable graphs
# ---------------------------------------------------------------------------

# Cut inside a quoted node name, as a truncated capture would be.
_TASK_DEPENDS_TRUNCATED = 'digraph depends {\n"a.do_compile" -> "b.do_compile"\n"b.do_compile" -> "c.do_'


def _payloads_with_dot(dot_text: str) -> list[tuple[str, int]]:
    return [(_TOPDIR_OK, 0), (_BITBAKE_G_OK, 0), (dot_text, 0), (_PN_BUILDLIST_OK, 0)]


@pytest.mark.unit
@pytest.mark.parametrize("output_format", ["text", "json"])
def test_truncated_task_graph_is_an_error(runner: _CliRunner, nxp_workspace: Path, output_format: str) -> None:
    """A truncated graph exits 1 with the file named on stderr and nothing on stdout."""
    fake = _make_fake_capture(_payloads_with_dot(_TASK_DEPENDS_TRUNCATED), [])

    result = _invoke_graph(runner, nxp_workspace, fake, "--format", output_format)

    assert result.exit_code == 1, result.output
    assert result.stdout == ""
    assert "could not parse /build/task-depends.dot" in result.stderr
    assert "no cycles" not in result.output


@pytest.mark.unit
@pytest.mark.parametrize("output_format", ["text", "json"])
def test_damaged_buildhistory_graph_warns_and_omits_section(
    runner: _CliRunner, nxp_workspace: Path, tmp_path: Path, output_format: str
) -> None:
    """A damaged buildhistory ``depends.dot`` costs one warning and the runtime section only."""
    bh_dot = tmp_path / "depends.dot"
    bh_dot.write_text(_TASK_DEPENDS_TRUNCATED)
    fake = _make_fake_capture(_acyclic_payloads(), [])

    with patch("bakar.commands.graph._find_buildhistory_depends_dot", return_value=bh_dot):
        result = _invoke_graph(runner, nxp_workspace, fake, "--format", output_format)

    assert result.exit_code == 0, result.output
    assert result.stderr.count(f"could not parse {bh_dot}") == 1
    assert "Top runtime packages" not in result.output
    if output_format == "json":
        doc = json.loads(result.stdout)
        assert "top_runtime_packages" not in doc
        assert doc["blast_radius"] == 2
    else:
        assert "packages in scope" in result.stderr


@pytest.mark.unit
@pytest.mark.parametrize("output_format", ["text", "json"])
@pytest.mark.parametrize("dot_text", ["", "  \n\n"], ids=["zero-byte", "whitespace"])
def test_empty_task_graph_file_is_an_error(
    runner: _CliRunner, nxp_workspace: Path, dot_text: str, output_format: str
) -> None:
    """A file that holds no graph exits 1 with the file named on stderr and nothing on stdout."""
    fake = _make_fake_capture(_payloads_with_dot(dot_text), [])

    result = _invoke_graph(runner, nxp_workspace, fake, "--format", output_format)

    assert result.exit_code == 1, result.output
    assert result.stdout == ""
    assert "could not parse /build/task-depends.dot" in result.stderr


@pytest.mark.unit
def test_empty_graph_is_not_an_error(runner: _CliRunner, nxp_workspace: Path) -> None:
    """A graph that parses and holds no dependency still reports and exits 0."""
    fake = _make_fake_capture(_payloads_with_dot("digraph depends {\n}\n"), [])

    result = _invoke_graph(runner, nxp_workspace, fake, "--format", "json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["direct_deps"] == []


# ---------------------------------------------------------------------------
# colon-joined kas stack
# ---------------------------------------------------------------------------


def _make_fake_capture_ctx(payloads: list[tuple[str, int]], calls: list[dict]):
    """Like the shared fake but also records ``ctx.extra_overlays`` per call."""
    payload_iter = iter(payloads)

    def fake_capture(ctx, command, capture):
        text, rc = next(payload_iter)
        capture.stdout_path.parent.mkdir(parents=True, exist_ok=True)
        capture.stdout_path.write_text(text)
        calls.append({"command": command, "extra_overlays": list(ctx.extra_overlays)})
        return rc

    return fake_capture


@pytest.fixture
def machine_yaml(tmp_path: Path) -> Path:
    p = tmp_path / "machine.yml"
    p.write_text("header:\n  version: 14\nmachine: imx8mp-var-dart\n", encoding="utf-8")
    return p


@pytest.fixture
def overlay_yaml(tmp_path: Path) -> Path:
    p = tmp_path / "bringup.yml"
    p.write_text("header:\n  version: 14\n", encoding="utf-8")
    return p


@pytest.mark.unit
def test_colon_stack_lands_in_extra_overlays_ahead_of_tuning(
    runner: _CliRunner,
    nxp_workspace: Path,
    machine_yaml: Path,
    overlay_yaml: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stack's overlay precedes the tuning overlays in the first capture's ctx."""
    from bakar.user_config import UserConfig

    monkeypatch.setattr("bakar.commands._app._load_user_config_safe", lambda: UserConfig(ccache=False))
    calls: list[dict] = []
    fake = _make_fake_capture_ctx(_acyclic_payloads(), calls)

    with patch("bakar.commands.graph.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["graph", _RECIPE, f"{machine_yaml}:{overlay_yaml}", "--workspace", str(nxp_workspace)],
        )

    assert result.exit_code == 0, result.output
    overlays = [o.resolve() for o in calls[0]["extra_overlays"]]
    assert overlays[0] == overlay_yaml.resolve()
    assert len(overlays) > 1


@pytest.mark.unit
def test_colon_stack_missing_segment_exits_2_without_capture(
    runner: _CliRunner,
    nxp_workspace: Path,
    machine_yaml: Path,
    tmp_path: Path,
) -> None:
    """A missing overlay segment exits 2 naming it and runs no capture."""
    missing = tmp_path / "missing-overlay.yml"
    calls: list[dict] = []
    fake = _make_fake_capture_ctx(_acyclic_payloads(), calls)

    with patch("bakar.commands.graph.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["graph", _RECIPE, f"{machine_yaml}:{missing}", "--workspace", str(nxp_workspace)],
        )

    assert result.exit_code == 2
    assert "missing-overlay.yml" in " ".join(result.output.split())
    assert calls == []
