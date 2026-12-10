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
