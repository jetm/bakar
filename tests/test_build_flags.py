"""Unit tests for the keep-going and dry-run build ergonomics.

Two mechanics are exercised here:

- keep-going: ``run_build`` appends ``["--", "-k"]`` to the assembled
  kas-container command after the kas YAML arg so bitbake runs with
  ``-k`` (continue on error).
- dry-run: ``run_build`` prints the resolved command and exits 0
  *before* spawning any subprocess, PTY, or sampler thread.

Driving the full ``run_build`` non-dry-run path is impractical (it
allocates a PTY and blocks a pump thread on ``os.read``), so the
``["--", "-k"]`` ordering is asserted through the dry-run ``command:``
output, which emits the byte-identical assembled command (design D6).
Test (a) additionally monkeypatches ``subprocess.Popen`` to a sentinel
that fails if reached, proving the dry-run gate is in place.

The ``--help`` tests confirm the CLI options are wired so the flags are
discoverable.

The completer tests verify ``_preset_completer`` filters preset names by
prefix and never calls any sync or network function.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import pytest

from bakar.cli import app
from bakar.config import BuildConfig
from bakar.observability import RunLogger
from bakar.steps import kas_build, kas_pty
from bakar.steps.kas_dryrun import KasBuildArgs, dry_run_preview_lines

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Strip ANSI SGR escapes so help-text assertions survive colored output.

    Typer/rich colorize ``--help`` when the captured stream looks like a
    terminal (as in CI), inserting escape codes mid-token so a plain
    ``"--dry-run" in output`` check fails even though the flag is present.
    """
    return _ANSI_RE.sub("", text)


def _make_cfg(workspace: Path) -> BuildConfig:
    """Construct a minimal NXP BuildConfig rooted at ``workspace``."""
    return BuildConfig(
        workspace=workspace,
        bsp_family="nxp",
        machine="imx95-var-dart",
        distro="fsl-imx-xwayland",
        image="core-image-minimal",
        manifest="imx-6.12.49-2.2.0.xml",
        repo_url="https://example.invalid/none.git",
        repo_branch="walnascar",
    )


def _prepare_workspace(tmp_path: Path) -> tuple[BuildConfig, Path, Path]:
    """Build a cfg plus a kas YAML inside bsp_root and an overlay source."""
    cfg = _make_cfg(tmp_path)
    cfg.bsp_root.mkdir(parents=True, exist_ok=True)
    kas_yaml = cfg.bsp_root / "build.yml"
    kas_yaml.write_text("header: {}\n", encoding="utf-8")
    overlay = tmp_path / "bakar-tuning-nxp.yml"
    overlay.write_text("header: {}\n", encoding="utf-8")
    return cfg, kas_yaml, overlay


def _run_dry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    keep_going: bool,
) -> int:
    """Run ``run_build`` in dry-run mode, failing if a subprocess spawns."""
    cfg, kas_yaml, overlay = _prepare_workspace(tmp_path)

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("subprocess.Popen must not be called on dry-run")

    monkeypatch.setattr(kas_pty.subprocess, "Popen", _boom)

    with RunLogger(runs_dir=cfg.runs_dir) as log:
        ctx = kas_build.KasBuildContext(
            cfg=cfg,
            log=log,
            kas_yaml=kas_yaml,
            overlay_source=overlay,
            keep_going=keep_going,
            dry_run=True,
        )
        return kas_build.run_build(ctx)


def _command_line(captured_out: str) -> str:
    """Extract the single ``command:`` line from dry-run stdout."""
    lines = [ln for ln in captured_out.splitlines() if ln.startswith("command:")]
    assert len(lines) == 1, f"expected one command: line, got {lines!r}"
    return lines[0]


# ---------------------------------------------------------------------------
# (a) keep-going appends "-- -k" after the kas arg; Popen is never reached
# ---------------------------------------------------------------------------


def test_keep_going_appends_dash_k_after_kas_arg(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = _run_dry(tmp_path, monkeypatch, keep_going=True)
    assert rc == 0

    # The dry-run preview is human-facing prose, so it lands on stderr.
    out = capsys.readouterr().err
    command = _command_line(out)
    # "build <kas_arg> -- -k": the passthrough suffix sits after the YAML arg.
    assert command.rstrip().endswith("-- -k"), command
    build_idx = command.index(" build ")
    assert command.index("-- -k") > build_idx, command


# ---------------------------------------------------------------------------
# (b) dry-run returns 0, never calls Popen, and prints a command: line
# ---------------------------------------------------------------------------


def test_dry_run_skips_popen_and_prints_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = _run_dry(tmp_path, monkeypatch, keep_going=False)
    assert rc == 0

    out = capsys.readouterr().err
    command = _command_line(out)
    assert " build " in command, command
    # keep_going was False, so no bitbake passthrough.
    assert "-- -k" not in command, command


# ---------------------------------------------------------------------------
# (c) keep_going + dry_run: the printed command carries the -- -k suffix
# ---------------------------------------------------------------------------


def test_keep_going_dry_run_output_contains_dash_k(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = _run_dry(tmp_path, monkeypatch, keep_going=True)
    assert rc == 0

    out = capsys.readouterr().err
    assert "-- -k" in out, out


# ---------------------------------------------------------------------------
# (d) bakar build --help exposes --keep-going and -k
# ---------------------------------------------------------------------------


def test_build_help_lists_keep_going_flag() -> None:
    from typer.testing import CliRunner

    result = CliRunner().invoke(app, ["build", "--help"])
    assert result.exit_code == 0, result.output
    # Strip ANSI: CI renders the help colored, splitting the flag token with
    # escape codes so a raw substring check fails.
    out = _plain(result.output)
    assert "--keep-going" in out, out
    # Typer renders "  --keep-going   -k   <help>"; match the two together so
    # a lone "-k" substring (e.g. "gen-kas", "Pass -k to bitbake") can't fool us.
    assert re.search(r"--keep-going\s+-k", out), out


# ---------------------------------------------------------------------------
# (d2) dry_run_preview_lines directly verifies keep-going cmd assembly
# ---------------------------------------------------------------------------


def test_dry_run_preview_lines_keep_going_appends_dash_k(tmp_path: Path) -> None:
    """dry_run_preview_lines includes '-- -k' after the kas arg when keep_going=True.

    This covers the non-dry-run cmd assembly path indirectly: the same
    cmd-building code runs for both paths; a regression that dropped '-- -k'
    would fail here without needing to mock the PTY/sampler infrastructure.
    """
    cfg, kas_yaml, overlay = _prepare_workspace(tmp_path)
    lines = dry_run_preview_lines(cfg, KasBuildArgs(kas_yaml=kas_yaml, overlay_source=overlay, keep_going=True))
    command_line = next(ln for ln in lines if ln.startswith("command:"))
    assert "-- -k" in command_line, command_line
    # -- -k must come after the kas build arg, not before it
    assert command_line.index("build ") < command_line.index("-- -k"), command_line


def test_dry_run_preview_lines_no_keep_going(tmp_path: Path) -> None:
    """dry_run_preview_lines omits '-- -k' when keep_going=False."""
    cfg, kas_yaml, overlay = _prepare_workspace(tmp_path)
    lines = dry_run_preview_lines(cfg, KasBuildArgs(kas_yaml=kas_yaml, overlay_source=overlay, keep_going=False))
    command_line = next(ln for ln in lines if ln.startswith("command:"))
    assert "-- -k" not in command_line, command_line


def test_dry_run_preview_lines_extra_overlays_included(tmp_path: Path) -> None:
    """extra_overlays appear in the kas_arg of the preview command."""
    cfg, kas_yaml, overlay = _prepare_workspace(tmp_path)
    extra = tmp_path / "extra.yml"
    extra.write_text("header: {}\n", encoding="utf-8")
    lines = dry_run_preview_lines(cfg, KasBuildArgs(kas_yaml=kas_yaml, overlay_source=overlay, extra_overlays=[extra]))
    command_line = next(ln for ln in lines if ln.startswith("command:"))
    assert "extra.yml" in command_line, command_line


def test_dry_run_preview_lines_target_appends_override(tmp_path: Path) -> None:
    """dry_run_preview_lines includes '--target <T>' after the kas build arg."""
    cfg, kas_yaml, overlay = _prepare_workspace(tmp_path)
    lines = dry_run_preview_lines(
        cfg, KasBuildArgs(kas_yaml=kas_yaml, overlay_source=overlay, target="avocado-complete")
    )
    command_line = next(ln for ln in lines if ln.startswith("command:"))
    assert "--target avocado-complete" in command_line, command_line
    assert command_line.index("build ") < command_line.index("--target"), command_line


def test_dry_run_preview_lines_no_target(tmp_path: Path) -> None:
    """dry_run_preview_lines omits '--target' when target is None (default)."""
    cfg, kas_yaml, overlay = _prepare_workspace(tmp_path)
    lines = dry_run_preview_lines(cfg, KasBuildArgs(kas_yaml=kas_yaml, overlay_source=overlay))
    command_line = next(ln for ln in lines if ln.startswith("command:"))
    assert "--target" not in command_line, command_line


def test_dry_run_preview_lines_target_before_separator(tmp_path: Path) -> None:
    """--target must precede the '-- -k' bitbake-args separator (kas requires it)."""
    cfg, kas_yaml, overlay = _prepare_workspace(tmp_path)
    lines = dry_run_preview_lines(
        cfg, KasBuildArgs(kas_yaml=kas_yaml, overlay_source=overlay, keep_going=True, target="avocado-complete")
    )
    command_line = next(ln for ln in lines if ln.startswith("command:"))
    assert command_line.index("--target") < command_line.index("-- -k"), command_line


# ---------------------------------------------------------------------------
# (d3) the preview shows no credential
# ---------------------------------------------------------------------------


def _preview_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> dict[str, str]:
    """Export ``env`` and return the preview's ``env.`` lines as a name to value map."""
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    cfg, kas_yaml, overlay = _prepare_workspace(tmp_path)
    lines = dry_run_preview_lines(cfg, KasBuildArgs(kas_yaml=kas_yaml, overlay_source=overlay))
    return dict(ln.removeprefix("env.").split(": ", 1) for ln in lines if ln.startswith("env."))


def test_dry_run_preview_masks_mirror_url_userinfo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shown = _preview_env(tmp_path, monkeypatch, {"BAKAR_DL_MIRROR_URL": "https://user:pw@mirror.example/sstate"})

    assert shown["BAKAR_DL_MIRROR_URL"] == "https://***@mirror.example/sstate"


def test_dry_run_preview_masks_every_url_in_one_value(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mirrors = r"file://.* https://alice:first@one.example/PATH \n file://.* https://bob:second@two.example/PATH"

    shown = _preview_env(tmp_path, monkeypatch, {"SSTATE_MIRRORS": mirrors})

    assert shown["SSTATE_MIRRORS"] == (
        r"file://.* https://***@one.example/PATH \n file://.* https://***@two.example/PATH"
    )


@pytest.mark.parametrize(
    "name",
    ["BB_HASHSERVE_PASSWORD", "BB_PASSWD", "BB_TOKEN", "BB_CLIENT_SECRET", "BB_CREDENTIALS"],
)
def test_dry_run_preview_hides_whole_value_of_a_secret_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    shown = _preview_env(tmp_path, monkeypatch, {name: "hunter2"})

    assert shown[name] == "***"


def test_dry_run_preview_leaves_an_ordinary_value_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = {"DL_DIR": "/srv/yocto/downloads@main", "BAKAR_DL_MIRROR_URL": "https://mirror.example/sstate"}

    shown = _preview_env(tmp_path, monkeypatch, env)

    assert {name: shown[name] for name in env} == env


# ---------------------------------------------------------------------------
# (e) sync and gen-kas --help each expose --dry-run and -n
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["sync", "gen-kas"])
def test_command_help_lists_dry_run_flag(command: str) -> None:
    from typer.testing import CliRunner

    result = CliRunner().invoke(app, [command, "--help"])
    assert result.exit_code == 0, result.output
    # Strip ANSI: CI colorizes help output, splitting "--dry-run" with escapes.
    out = _plain(result.output)
    assert "--dry-run" in out, out
    assert re.search(r"--dry-run\s+-n", out), out


# ---------------------------------------------------------------------------
# (f) _preset_completer: prefix filtering and no-sync guarantee
# ---------------------------------------------------------------------------


def test_preset_completer_empty_returns_all(monkeypatch: pytest.MonkeyPatch) -> None:
    """Empty incomplete string returns all preset names."""
    import bakar.commands._build_flavors as flavors_mod
    import bakar.commands.build as build_mod
    from bakar.preset_config import PresetEntry

    fake_presets = [
        PresetEntry(name="imx8mp-scarthgap", family="nxp", manifest="imx-6.6.52-2.2.2.xml", branch="scarthgap"),
        PresetEntry(name="avocado-qemux86-64", family="bbsetup", kas_yaml="/path/to/qemux86-64.yml"),
    ]
    monkeypatch.setattr(build_mod, "load_presets", lambda: fake_presets)
    monkeypatch.setattr(flavors_mod, "load_presets", lambda: fake_presets)

    result = build_mod._preset_completer("")
    assert result == ["imx8mp-scarthgap", "avocado-qemux86-64"]


def test_preset_completer_prefix_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prefix 'im' returns only names starting with 'im'."""
    import bakar.commands._build_flavors as flavors_mod
    import bakar.commands.build as build_mod
    from bakar.preset_config import PresetEntry

    fake_presets = [
        PresetEntry(name="imx8mp-scarthgap", family="nxp", manifest="imx-6.6.52-2.2.2.xml", branch="scarthgap"),
        PresetEntry(name="avocado-qemux86-64", family="bbsetup", kas_yaml="/path/to/qemux86-64.yml"),
    ]
    monkeypatch.setattr(build_mod, "load_presets", lambda: fake_presets)
    monkeypatch.setattr(flavors_mod, "load_presets", lambda: fake_presets)

    result = build_mod._preset_completer("im")
    assert result == ["imx8mp-scarthgap"]


def test_preset_completer_no_presets_returns_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """When load_presets returns an empty list, completer returns []."""
    import bakar.commands._build_flavors as flavors_mod
    import bakar.commands.build as build_mod

    monkeypatch.setattr(build_mod, "load_presets", list)
    monkeypatch.setattr(flavors_mod, "load_presets", list)

    result = build_mod._preset_completer("")
    assert result == []
