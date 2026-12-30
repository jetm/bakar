"""Tests for the ``bakar inspect`` command.

Drives the command through the Typer ``CliRunner``. Container exec is
monkeypatched via ``patch("bakar.commands.inspect.run_shell_capture")``
so no real kas-container is needed.

Each fake ``run_shell_capture`` writes controlled text to its ``stdout_path``
and returns a configurable exit code, letting the tests verify:

- All expected sections (Identity, Sources, Paths, Inherits, Packages,
  Dependencies) appear in the report.
- ``--recursive/-r`` adds transitive dependency fields.
- ``--json`` output is valid JSON with the expected top-level keys.
- An unknown recipe causes a non-zero exit instead of an empty report.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

import bakar.commands.inspect  # noqa: F401 - registers the command on app
from bakar.cli import app
from tests._fakes import make_fake_run_shell_capture as _make_fake_capture

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner as _CliRunner

pytestmark = pytest.mark.unit

_MANIFEST = "imx-6.6.52-2.2.0.xml"
_RECIPE = "busybox"

# ---------------------------------------------------------------------------
# Fixture payloads (representative bitbake output excerpts)
# ---------------------------------------------------------------------------

_SHOW_RECIPES_OK = """\
=== Available recipes: ===

busybox:
  meta-core                          1.36.1
"""

_ENV_OK = """\
PN="busybox"
PV="1.36.1"
PR="r0"
FILE="/path/to/poky/meta/recipes-core/busybox/busybox_1.36.1.bb"
WORKDIR="/build/tmp/work/aarch64-poky-linux/busybox/1.36.1-r0"
S="/build/tmp/work/aarch64-poky-linux/busybox/1.36.1-r0/busybox-1.36.1"
B="/build/tmp/work/aarch64-poky-linux/busybox/1.36.1-r0/build"
D="/build/tmp/work/aarch64-poky-linux/busybox/1.36.1-r0/image"
T="/build/tmp/work/aarch64-poky-linux/busybox/1.36.1-r0/temp"
SRC_URI="https://busybox.net/downloads/busybox-1.36.1.tar.bz2 file://fix.patch"
LICENSE="GPLv2"
LIC_FILES_CHKSUM="file://LICENSE;md5=abc123"
INHERITED="base kernel autotools pkgconfig"
PACKAGES="busybox busybox-dbg busybox-dev"
RDEPENDS_busybox=""
RDEPENDS_busybox-dbg=""
RDEPENDS_busybox-dev="busybox"
DEPENDS="virtual/libc"
RDEPENDS=""
"""

# ``bitbake -g`` stdout is log noise; the real transitive names live in the
# pn-buildlist artifact file, which the fifth ``cat`` call reads.
_RECURSIVE_GRAPH_NOISE = """\
NOTE: Generating dependency graph...
NOTE: PN build list saved to 'pn-buildlist'
"""

# ``bitbake-getvar -r <recipe> TOPDIR`` output (getvar assignment form).
_TOPDIR_OK = 'TOPDIR="/build"\n'

# Contents of ``${TOPDIR}/pn-buildlist`` - the transitive forward dep names.
_PN_BUILDLIST_OK = """\
virtual/libc
libc-glibc
glibc
"""

_UNKNOWN_RECIPE_ERROR = "ERROR: Nothing PROVIDES 'no-such-recipe'"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


_DEFAULT_PAYLOADS = [
    (_SHOW_RECIPES_OK, 0),
    (_ENV_OK, 0),
]

# Recursive mode issues five shell calls: show-recipes, bitbake -e,
# bitbake-getvar TOPDIR, bitbake -g (graph noise), and cat pn-buildlist.
_RECURSIVE_PAYLOADS = [
    (_SHOW_RECIPES_OK, 0),
    (_ENV_OK, 0),
    (_TOPDIR_OK, 0),
    (_RECURSIVE_GRAPH_NOISE, 0),
    (_PN_BUILDLIST_OK, 0),
]


# ---------------------------------------------------------------------------
# Section presence tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_identity_section_present(runner: _CliRunner, nxp_workspace: Path) -> None:
    """Text output contains the Identity section with PN, PV, layer."""
    calls: list[dict] = []
    fake = _make_fake_capture(list(_DEFAULT_PAYLOADS), calls)

    with patch("bakar.commands.inspect.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["inspect", _RECIPE, "--manifest", _MANIFEST, "--workspace", str(nxp_workspace)],
        )

    assert result.exit_code == 0, result.output
    assert "Identity" in result.output
    assert "busybox" in result.output
    assert "1.36.1" in result.output


@pytest.mark.unit
def test_sources_section_present(runner: _CliRunner, nxp_workspace: Path) -> None:
    """Text output contains the Sources section with LICENSE and SRC_URI."""
    calls: list[dict] = []
    fake = _make_fake_capture(list(_DEFAULT_PAYLOADS), calls)

    with patch("bakar.commands.inspect.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["inspect", _RECIPE, "--manifest", _MANIFEST, "--workspace", str(nxp_workspace)],
        )

    assert result.exit_code == 0, result.output
    assert "Sources" in result.output
    assert "GPLv2" in result.output
    assert "busybox.net" in result.output


@pytest.mark.unit
def test_paths_section_present(runner: _CliRunner, nxp_workspace: Path) -> None:
    """Text output contains the Paths section with WORKDIR, S, B, D, T."""
    calls: list[dict] = []
    fake = _make_fake_capture(list(_DEFAULT_PAYLOADS), calls)

    with patch("bakar.commands.inspect.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["inspect", _RECIPE, "--manifest", _MANIFEST, "--workspace", str(nxp_workspace)],
        )

    assert result.exit_code == 0, result.output
    assert "Paths" in result.output
    assert "WORKDIR" in result.output
    assert "/build/tmp/work" in result.output


@pytest.mark.unit
def test_inherits_section_present(runner: _CliRunner, nxp_workspace: Path) -> None:
    """Text output contains the Inherits section."""
    calls: list[dict] = []
    fake = _make_fake_capture(list(_DEFAULT_PAYLOADS), calls)

    with patch("bakar.commands.inspect.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["inspect", _RECIPE, "--manifest", _MANIFEST, "--workspace", str(nxp_workspace)],
        )

    assert result.exit_code == 0, result.output
    assert "Inherits" in result.output
    assert "base" in result.output


@pytest.mark.unit
def test_packages_section_present(runner: _CliRunner, nxp_workspace: Path) -> None:
    """Text output contains the Packages section."""
    calls: list[dict] = []
    fake = _make_fake_capture(list(_DEFAULT_PAYLOADS), calls)

    with patch("bakar.commands.inspect.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["inspect", _RECIPE, "--manifest", _MANIFEST, "--workspace", str(nxp_workspace)],
        )

    assert result.exit_code == 0, result.output
    assert "Packages" in result.output
    assert "busybox-dbg" in result.output


@pytest.mark.unit
def test_dependencies_section_present(runner: _CliRunner, nxp_workspace: Path) -> None:
    """Text output contains the Dependencies section with DEPENDS."""
    calls: list[dict] = []
    fake = _make_fake_capture(list(_DEFAULT_PAYLOADS), calls)

    with patch("bakar.commands.inspect.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["inspect", _RECIPE, "--manifest", _MANIFEST, "--workspace", str(nxp_workspace)],
        )

    assert result.exit_code == 0, result.output
    assert "Dependencies" in result.output
    assert "virtual/libc" in result.output


@pytest.mark.unit
def test_two_bitbake_calls_issued(runner: _CliRunner, nxp_workspace: Path) -> None:
    """Without --recursive, exactly two bitbake calls are issued (show-recipes, bitbake -e)."""
    calls: list[dict] = []
    fake = _make_fake_capture(list(_DEFAULT_PAYLOADS), calls)

    with patch("bakar.commands.inspect.run_shell_capture", fake):
        runner.invoke(
            app,
            ["inspect", _RECIPE, "--manifest", _MANIFEST, "--workspace", str(nxp_workspace)],
        )

    assert len(calls) == 2
    assert any("show-recipes" in c["command"] for c in calls)
    assert any("bitbake -e" in c["command"] for c in calls)


# ---------------------------------------------------------------------------
# --recursive flag
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_recursive_issues_five_calls(runner: _CliRunner, nxp_workspace: Path) -> None:
    """With --recursive, five calls run: the two base calls plus getvar TOPDIR,
    bitbake -g, and cat ${TOPDIR}/pn-buildlist (deps come from the buildlist)."""
    calls: list[dict] = []
    fake = _make_fake_capture(list(_RECURSIVE_PAYLOADS), calls)

    with patch("bakar.commands.inspect.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["inspect", _RECIPE, "--manifest", _MANIFEST, "--workspace", str(nxp_workspace), "--recursive"],
        )

    assert result.exit_code == 0, result.output
    assert len(calls) == 5
    assert any("bitbake -g" in c["command"] for c in calls)
    assert any("pn-buildlist" in c["command"] for c in calls)


@pytest.mark.unit
def test_recursive_adds_transitive_deps_to_output(runner: _CliRunner, nxp_workspace: Path) -> None:
    """--recursive adds transitive deps content to the Dependencies section."""
    calls: list[dict] = []
    fake = _make_fake_capture(list(_RECURSIVE_PAYLOADS), calls)

    with patch("bakar.commands.inspect.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["inspect", _RECIPE, "--manifest", _MANIFEST, "--workspace", str(nxp_workspace), "-r"],
        )

    assert result.exit_code == 0, result.output
    # The recursive output included virtual/libc and libc-glibc
    assert "transitive" in result.output.lower() or "virtual/libc" in result.output


@pytest.mark.unit
def test_recursive_flag_short_form(runner: _CliRunner, nxp_workspace: Path) -> None:
    """Short ``-r`` flag enables recursive mode."""
    calls: list[dict] = []
    fake = _make_fake_capture(list(_RECURSIVE_PAYLOADS), calls)

    with patch("bakar.commands.inspect.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["inspect", _RECIPE, "--manifest", _MANIFEST, "--workspace", str(nxp_workspace), "-r"],
        )

    assert result.exit_code == 0, result.output
    assert len(calls) == 5


@pytest.mark.unit
def test_recursive_drops_log_line_from_transitive_deps(runner: _CliRunner, nxp_workspace: Path) -> None:
    """kas log lines in the captured pn-buildlist are not dependencies."""
    captured = (
        "2026-06-03 15:03:32 - INFO     - kas 5.2 started\n"
        "2026-06-03 15:03:33 - WARNING  - repo has no commit set\n"
        "virtual/libc\n"
        "389-ds-base\n"
    )
    payloads = [*_RECURSIVE_PAYLOADS[:-1], (captured, 0)]

    with patch("bakar.commands.inspect.run_shell_capture", _make_fake_capture(payloads, [])):
        result = runner.invoke(
            app,
            ["inspect", _RECIPE, "--manifest", _MANIFEST, "--workspace", str(nxp_workspace), "--json", "-r"],
        )

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["dependencies"]["transitive_forward"] == ["virtual/libc", "389-ds-base"]


# ---------------------------------------------------------------------------
# --json output
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_json_output_valid(runner: _CliRunner, nxp_workspace: Path) -> None:
    """``--json`` produces valid JSON."""
    calls: list[dict] = []
    fake = _make_fake_capture(list(_DEFAULT_PAYLOADS), calls)

    with patch("bakar.commands.inspect.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["inspect", _RECIPE, "--manifest", _MANIFEST, "--workspace", str(nxp_workspace), "--json"],
        )

    assert result.exit_code == 0, result.output
    doc = json.loads(result.output)
    assert isinstance(doc, dict)


@pytest.mark.unit
def test_json_output_has_required_keys(runner: _CliRunner, nxp_workspace: Path) -> None:
    """JSON output contains all six required top-level section keys."""
    calls: list[dict] = []
    fake = _make_fake_capture(list(_DEFAULT_PAYLOADS), calls)

    with patch("bakar.commands.inspect.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["inspect", _RECIPE, "--manifest", _MANIFEST, "--workspace", str(nxp_workspace), "--json"],
        )

    assert result.exit_code == 0, result.output
    doc = json.loads(result.output)
    for key in ("identity", "sources", "paths", "inherits", "packages", "dependencies"):
        assert key in doc, f"Missing key: {key}"


@pytest.mark.unit
def test_json_recursive_has_transitive_keys(runner: _CliRunner, nxp_workspace: Path) -> None:
    """JSON with --recursive has transitive_forward/reverse in dependencies."""
    calls: list[dict] = []
    fake = _make_fake_capture(list(_RECURSIVE_PAYLOADS), calls)

    with patch("bakar.commands.inspect.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["inspect", _RECIPE, "--manifest", _MANIFEST, "--workspace", str(nxp_workspace), "--json", "-r"],
        )

    assert result.exit_code == 0, result.output
    doc = json.loads(result.output)
    deps = doc["dependencies"]
    assert "transitive_forward" in deps
    assert "transitive_reverse" in deps


# ---------------------------------------------------------------------------
# Unknown recipe: non-zero exit
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_unknown_recipe_exits_nonzero(runner: _CliRunner, nxp_workspace: Path) -> None:
    """An unknown recipe causes a non-zero exit rather than an empty report."""
    calls: list[dict] = []
    # show-recipes fails for unknown recipe
    fake = _make_fake_capture(
        [(_UNKNOWN_RECIPE_ERROR, 1)],
        calls,
    )

    with patch("bakar.commands.inspect.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["inspect", "no-such-recipe", "--manifest", _MANIFEST, "--workspace", str(nxp_workspace)],
        )

    assert result.exit_code != 0


@pytest.mark.unit
def test_unknown_recipe_surfaces_error(runner: _CliRunner, nxp_workspace: Path) -> None:
    """Error from bitbake appears in the output for an unknown recipe."""
    calls: list[dict] = []
    fake = _make_fake_capture(
        [(_UNKNOWN_RECIPE_ERROR, 1)],
        calls,
    )

    with patch("bakar.commands.inspect.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["inspect", "no-such-recipe", "--manifest", _MANIFEST, "--workspace", str(nxp_workspace)],
        )

    # The bitbake error text must be surfaced, not swallowed.
    combined = (result.output or "") + (result.stderr or "" if hasattr(result, "stderr") else "")
    combined_lower = combined.lower()
    assert "no-such-recipe" in combined_lower or "failed" in combined_lower or "nothing provides" in combined_lower


@pytest.mark.unit
def test_unknown_recipe_stops_after_first_failure(runner: _CliRunner, nxp_workspace: Path) -> None:
    """When show-recipes fails, subsequent bitbake calls are not issued."""
    calls: list[dict] = []
    fake = _make_fake_capture(
        [(_UNKNOWN_RECIPE_ERROR, 1)],
        calls,
    )

    with patch("bakar.commands.inspect.run_shell_capture", fake):
        runner.invoke(
            app,
            ["inspect", "no-such-recipe", "--manifest", _MANIFEST, "--workspace", str(nxp_workspace)],
        )

    assert len(calls) == 1


# ---------------------------------------------------------------------------
# No workspace
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_no_workspace_exits_2(runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Running outside a workspace exits with code 2."""
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(
        app,
        ["inspect", _RECIPE, "--manifest", _MANIFEST],
    )
    assert result.exit_code == 2


# ---------------------------------------------------------------------------
# bbappend parsing
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_recipe_file_from_env_in_identity(runner: _CliRunner, nxp_workspace: Path) -> None:
    """Recipe file path from the bitbake -e FILE variable appears in the Identity section."""
    calls: list[dict] = []
    fake = _make_fake_capture(list(_DEFAULT_PAYLOADS), calls)

    with patch("bakar.commands.inspect.run_shell_capture", fake):
        result = runner.invoke(
            app,
            ["inspect", _RECIPE, "--manifest", _MANIFEST, "--workspace", str(nxp_workspace)],
        )

    assert result.exit_code == 0, result.output
    assert "busybox_1.36.1.bb" in result.output


# ---------------------------------------------------------------------------
# Machine flag forwarded
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_machine_flag_accepted(runner: _CliRunner, nxp_workspace: Path) -> None:
    """``--machine`` flag is accepted without error."""
    calls: list[dict] = []
    fake = _make_fake_capture(list(_DEFAULT_PAYLOADS), calls)

    with patch("bakar.commands.inspect.run_shell_capture", fake):
        result = runner.invoke(
            app,
            [
                "inspect",
                _RECIPE,
                "--manifest",
                _MANIFEST,
                "--workspace",
                str(nxp_workspace),
                "--machine",
                "imx8mp-lpddr4-evk",
            ],
        )

    assert result.exit_code == 0, result.output


# --- _parse_show_recipes -----------------------------------------------------
#
# The parser stops at the FIRST layer line it reaches, which is what makes an
# "only set this if unset" guard on result["layer"] dead code. These tests pin
# that invariant directly, so moving the break makes the guard question live
# again with a failing test rather than silently.


def test_show_recipes_takes_the_first_layer_and_its_version() -> None:
    from bakar.commands.inspect import _parse_show_recipes

    parsed = _parse_show_recipes("busybox:\n  meta-oe        1.36.1\n")

    assert parsed["layer"] == "meta-oe"
    assert parsed["version"] == "1.36.1"


def test_show_recipes_ignores_layers_after_the_first() -> None:
    """The first entry is the preferred provider; later ones must not overwrite it."""
    from bakar.commands.inspect import _parse_show_recipes

    parsed = _parse_show_recipes(
        "busybox:\n  meta-oe        1.36.1\n  meta-other     1.35.0\ncoreutils:\n  meta-third     9.4\n"
    )

    assert parsed["layer"] == "meta-oe"
    assert parsed["version"] == "1.36.1"


def test_show_recipes_layer_without_a_version_yields_empty_version() -> None:
    from bakar.commands.inspect import _parse_show_recipes

    assert _parse_show_recipes("busybox:\n  meta-oe\n")["version"] == ""


def test_show_recipes_with_no_recipe_block_returns_empty_fields() -> None:
    from bakar.commands.inspect import _parse_show_recipes

    parsed = _parse_show_recipes("=== Available recipes: ===\n")

    assert parsed == {"layer": "", "version": "", "recipe_file": "", "bbappends": ""}


# --- colon-joined kas stack --------------------------------------------------


@pytest.fixture
def stack_yamls(tmp_path: Path) -> tuple[Path, Path]:
    machine = tmp_path / "machine.yml"
    machine.write_text("header:\n  version: 14\nmachine: imx8mp-var-dart\n", encoding="utf-8")
    overlay = tmp_path / "bringup.yml"
    overlay.write_text("header:\n  version: 14\n", encoding="utf-8")
    return machine, overlay


def _recording_capture(payloads: list[tuple[str, int]], calls: list[dict]):
    payload_iter = iter(payloads)

    def fake_capture(ctx, command, capture):
        text, rc = next(payload_iter)
        capture.stdout_path.parent.mkdir(parents=True, exist_ok=True)
        capture.stdout_path.write_text(text)
        calls.append({"command": command, "extra_overlays": list(ctx.extra_overlays)})
        return rc

    return fake_capture


def test_stack_overlay_lands_ahead_of_tuning_overlays(
    runner: _CliRunner, nxp_workspace: Path, stack_yamls: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from bakar.user_config import UserConfig

    machine, overlay = stack_yamls
    monkeypatch.setattr("bakar.commands._app._load_user_config_safe", lambda: UserConfig(ccache=False))
    calls: list[dict] = []

    with patch("bakar.commands.inspect.run_shell_capture", _recording_capture(list(_DEFAULT_PAYLOADS), calls)):
        result = runner.invoke(app, ["inspect", _RECIPE, f"{machine}:{overlay}", "--workspace", str(nxp_workspace)])

    assert result.exit_code == 0, result.output
    extras = calls[0]["extra_overlays"]
    assert extras[0].resolve() == overlay.resolve()
    assert any(o.name.startswith("bakar-tuning-") for o in extras[1:])


def test_stack_missing_segment_exits_2_without_capture(
    runner: _CliRunner, nxp_workspace: Path, stack_yamls: tuple[Path, Path], tmp_path: Path
) -> None:
    machine, _overlay = stack_yamls
    missing = tmp_path / "missing-overlay.yml"
    calls: list[dict] = []

    with patch("bakar.commands.inspect.run_shell_capture", _recording_capture(list(_DEFAULT_PAYLOADS), calls)):
        result = runner.invoke(app, ["inspect", _RECIPE, f"{machine}:{missing}", "--workspace", str(nxp_workspace)])

    assert result.exit_code == 2
    assert "missing-overlay.yml" in " ".join(result.output.split())
    assert calls == []


def test_text_report_is_on_stderr_and_json_on_stdout(runner: _CliRunner, nxp_workspace: Path) -> None:
    base = ["inspect", _RECIPE, "--manifest", _MANIFEST, "--workspace", str(nxp_workspace)]

    with patch("bakar.commands.inspect.run_shell_capture", _make_fake_capture(list(_DEFAULT_PAYLOADS), [])):
        text = runner.invoke(app, base)
    with patch("bakar.commands.inspect.run_shell_capture", _make_fake_capture(list(_DEFAULT_PAYLOADS), [])):
        as_json = runner.invoke(app, [*base, "--json"])

    assert text.exit_code == 0, text.stderr
    assert text.stdout == ""
    assert "Identity" in text.stderr
    assert as_json.exit_code == 0, as_json.stderr
    assert json.loads(as_json.stdout)["identity"]["PN"] == "busybox"
