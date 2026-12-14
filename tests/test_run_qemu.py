"""Tests for bakar.steps.run_qemu and the `bakar run` CLI command."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

if TYPE_CHECKING:
    from pathlib import Path

import pytest

from bakar.config import BuildConfig
from bakar.steps.run_qemu import _find_meta_avocado_dir, resolve_run_script

pytestmark = pytest.mark.unit

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _meta_avocado_cfg(sources: Path) -> BuildConfig:
    yaml_path = sources / "meta-avocado" / "kas" / "machine" / "qemux86-64.yml"
    return BuildConfig(
        workspace=sources,
        bsp_family="generic",
        machine="generic",
        distro="generic",
        image="generic",
        manifest="",
        repo_url="",
        repo_branch="",
        kas_yaml_override=yaml_path.resolve(),
    )


def _make_kas_yaml(sources: Path, stem: str = "qemux86-64") -> Path:
    kas_dir = sources / "meta-avocado" / "kas" / "machine"
    kas_dir.mkdir(parents=True, exist_ok=True)
    p = kas_dir / f"{stem}.yml"
    p.write_text(f"machine: avocado-{stem}\n")
    return p


# ---------------------------------------------------------------------------
# Unit: _find_meta_avocado_dir
# ---------------------------------------------------------------------------


def test_find_meta_avocado_dir(tmp_path: Path) -> None:
    sources = tmp_path / "sources"
    kas_yaml = _make_kas_yaml(sources)
    result = _find_meta_avocado_dir(kas_yaml)
    assert result == (sources / "meta-avocado").resolve()


def test_find_meta_avocado_dir_resolves_a_linked_worktree(meta_avocado_worktree_layout) -> None:
    """The worktree container is also named ``meta-avocado``; the checkout is the worktree itself."""
    lay = meta_avocado_worktree_layout
    assert _find_meta_avocado_dir(lay.kas_yaml) == lay.worktree.resolve()


def test_find_meta_avocado_dir_raises_outside_repo(tmp_path: Path) -> None:
    yaml = tmp_path / "not-avocado" / "kas" / "machine" / "qemux86-64.yml"
    yaml.parent.mkdir(parents=True)
    yaml.write_text("machine: avocado-qemux86-64\n")
    with pytest.raises(ValueError, match="not inside a meta-avocado checkout"):
        _find_meta_avocado_dir(yaml)


# ---------------------------------------------------------------------------
# Unit: resolve_run_script
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stem", ["qemux86-64", "qemuarm64"])
def test_resolve_run_script_is_the_one_runner_for_every_machine(tmp_path: Path, stem: str) -> None:
    sources = tmp_path / "sources"
    kas_yaml = _make_kas_yaml(sources, stem=stem)
    script = resolve_run_script(kas_yaml)
    expected = (sources / "meta-avocado").resolve() / "meta-avocado-qemu" / "scripts" / "run-qemu"
    assert script == expected


# ---------------------------------------------------------------------------
# Unit: run_qemu step
# ---------------------------------------------------------------------------


def test_run_qemu_raises_when_script_missing(tmp_path: Path) -> None:
    from bakar.steps.run_qemu import run_qemu

    sources = tmp_path / "sources"
    kas_yaml = _make_kas_yaml(sources)
    cfg = _meta_avocado_cfg(sources)
    (cfg.bsp_root / "build").mkdir(parents=True)

    log = MagicMock()
    with pytest.raises(FileNotFoundError, match="Run script not found"):
        run_qemu(cfg, log, swtpm=True, kas_yaml=kas_yaml)


def test_run_qemu_raises_when_build_missing(tmp_path: Path) -> None:
    from bakar.steps.run_qemu import run_qemu

    sources = tmp_path / "sources"
    kas_yaml = _make_kas_yaml(sources)
    cfg = _meta_avocado_cfg(sources)
    # Create script but no build dir
    script_dir = sources / "meta-avocado" / "meta-avocado-qemu" / "scripts"
    script_dir.mkdir(parents=True)
    (script_dir / "run-qemu").write_text("#!/bin/bash\n")

    log = MagicMock()
    with pytest.raises(RuntimeError, match="Build output not found"):
        run_qemu(cfg, log, swtpm=True, kas_yaml=kas_yaml)


def test_run_qemu_restores_termios_on_tty(tmp_path: Path) -> None:
    from bakar.steps.run_qemu import run_qemu

    sources = tmp_path / "sources"
    kas_yaml = _make_kas_yaml(sources)
    cfg = _meta_avocado_cfg(sources)

    script_dir = sources / "meta-avocado" / "meta-avocado-qemu" / "scripts"
    script_dir.mkdir(parents=True, exist_ok=True)
    (script_dir / "run-qemu").write_text("#!/bin/bash\n")
    (cfg.bsp_root / "build").mkdir(parents=True)

    log = MagicMock()
    mock_proc = MagicMock()
    mock_proc.wait.return_value = 0
    sentinel_attrs = object()

    with (
        patch("subprocess.Popen", return_value=mock_proc),
        patch("sys.stdin") as mock_stdin,
        patch("bakar.steps.run_qemu.termios") as mock_termios,
    ):
        mock_stdin.isatty.return_value = True
        mock_stdin.fileno.return_value = 0
        mock_termios.tcgetattr.return_value = sentinel_attrs

        run_qemu(cfg, log, swtpm=True, kas_yaml=kas_yaml)

    mock_termios.tcgetattr.assert_called_once_with(0)
    mock_termios.tcsetattr.assert_called_once_with(0, mock_termios.TCSADRAIN, sentinel_attrs)


def test_run_qemu_invokes_script_with_bsp_root_cwd(tmp_path: Path) -> None:
    from bakar.steps.run_qemu import run_qemu

    sources = tmp_path / "sources"
    kas_yaml = _make_kas_yaml(sources)
    cfg = _meta_avocado_cfg(sources)

    script_dir = sources / "meta-avocado" / "meta-avocado-qemu" / "scripts"
    script_dir.mkdir(parents=True)
    script = script_dir / "run-qemu"
    script.write_text("#!/bin/bash\n")
    (cfg.bsp_root / "build").mkdir(parents=True)

    log = MagicMock()
    mock_proc = MagicMock()
    mock_proc.wait.return_value = 0

    with patch("subprocess.Popen", return_value=mock_proc) as mock_popen:
        rc = run_qemu(cfg, log, swtpm=True, kas_yaml=kas_yaml)

    assert rc == 0
    mock_popen.assert_called_once_with(
        ["bash", str(script), "qemux86-64", "--tpm"],
        cwd=cfg.bsp_root,
    )


@pytest.mark.parametrize(
    ("stem", "swtpm", "expected_tail"),
    [
        ("qemux86-64", False, ["qemux86-64"]),
        ("qemuarm64", True, ["qemuarm64"]),
        ("qemuarm64", False, ["qemuarm64"]),
    ],
)
def test_run_qemu_passes_tpm_only_where_the_runner_supports_it(
    tmp_path: Path, stem: str, swtpm: bool, expected_tail: list[str]
) -> None:
    """run-qemu rejects --tpm for every machine but qemux86-64, so bakar must not send it."""
    from bakar.steps.run_qemu import run_qemu

    sources = tmp_path / "sources"
    kas_yaml = _make_kas_yaml(sources, stem=stem)
    cfg = _meta_avocado_cfg(sources)
    script_dir = sources / "meta-avocado" / "meta-avocado-qemu" / "scripts"
    script_dir.mkdir(parents=True)
    script = script_dir / "run-qemu"
    script.write_text("#!/bin/bash\n")
    (cfg.bsp_root / "build").mkdir(parents=True)

    mock_proc = MagicMock()
    mock_proc.wait.return_value = 0
    with patch("subprocess.Popen", return_value=mock_proc) as mock_popen:
        run_qemu(cfg, MagicMock(), swtpm=swtpm, kas_yaml=kas_yaml)

    mock_popen.assert_called_once_with(["bash", str(script), *expected_tail], cwd=cfg.bsp_root)


def _qemu_ready(tmp_path: Path) -> tuple[BuildConfig, Path]:
    sources = tmp_path / "sources"
    kas_yaml = _make_kas_yaml(sources)
    cfg = _meta_avocado_cfg(sources)
    script_dir = sources / "meta-avocado" / "meta-avocado-qemu" / "scripts"
    script_dir.mkdir(parents=True)
    (script_dir / "run-qemu").write_text("#!/bin/bash\n")
    (cfg.bsp_root / "build").mkdir(parents=True)
    return cfg, kas_yaml


def test_run_qemu_nonzero_exit_logs_step_fail_not_step_ok(tmp_path: Path) -> None:
    from bakar.steps.run_qemu import run_qemu

    cfg, kas_yaml = _qemu_ready(tmp_path)
    log = MagicMock()
    mock_proc = MagicMock()
    mock_proc.wait.return_value = 5
    with patch("subprocess.Popen", return_value=mock_proc):
        rc = run_qemu(cfg, log, swtpm=False, kas_yaml=kas_yaml)

    assert rc == 5
    log.step_ok.assert_not_called()
    log.step_fail.assert_called_once()
    args, kwargs = log.step_fail.call_args
    assert args[0] == "run_qemu"
    assert "5" in args[1]
    assert kwargs["exit_code"] == 5


def test_run_qemu_zero_exit_logs_step_ok_not_step_fail(tmp_path: Path) -> None:
    from bakar.steps.run_qemu import run_qemu

    cfg, kas_yaml = _qemu_ready(tmp_path)
    log = MagicMock()
    mock_proc = MagicMock()
    mock_proc.wait.return_value = 0
    with patch("subprocess.Popen", return_value=mock_proc):
        rc = run_qemu(cfg, log, swtpm=False, kas_yaml=kas_yaml)

    assert rc == 0
    log.step_fail.assert_not_called()
    log.step_ok.assert_called_once_with("run_qemu", exit_code=0)


# ---------------------------------------------------------------------------
# CLI integration: bakar run
# ---------------------------------------------------------------------------


def test_cli_run_non_meta_avocado_exits_2(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    import bakar.commands._app as cli_module
    from bakar.cli import app

    cli_module._VENDORS = None
    runner = CliRunner()

    # Create a generic (non-meta-avocado) YAML
    yaml_dir = tmp_path / "bsp" / "kas" / "machine"
    yaml_dir.mkdir(parents=True)
    kas_yaml = yaml_dir / "imx8.yml"
    kas_yaml.write_text("machine: imx8mp-var-dart\n")

    with patch("bakar.commands._app.load_vendors", return_value=[]):
        result = runner.invoke(app, ["run", str(kas_yaml)])

    assert result.exit_code == 2


def test_cli_run_missing_script_exits_2(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    import bakar.commands._app as cli_module
    from bakar.cli import app

    cli_module._VENDORS = None
    runner = CliRunner()

    sources = tmp_path / "sources"
    kas_yaml = _make_kas_yaml(sources)
    # Provide build dir but no run script
    cfg = _meta_avocado_cfg(sources)
    (cfg.bsp_root / "build").mkdir(parents=True)

    with patch("bakar.commands._app.load_vendors", return_value=[]):
        result = runner.invoke(app, ["run", str(kas_yaml)])

    assert result.exit_code == 2
    assert "Run script not found" in result.output


def _last_step_fail(runs_dir: Path) -> dict:
    import json

    events = [
        json.loads(line)
        for run in sorted(runs_dir.iterdir())
        for line in (run / "events.jsonl").read_text().splitlines()
    ]
    fails = [e for e in events if e.get("event") == "step_fail"]
    assert fails, events
    return fails[-1]


def test_cli_run_missing_script_records_step_fail(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    import bakar.commands._app as cli_module
    from bakar.cli import app

    cli_module._VENDORS = None
    sources = tmp_path / "sources"
    kas_yaml = _make_kas_yaml(sources)
    cfg = _meta_avocado_cfg(sources)
    (cfg.bsp_root / "build").mkdir(parents=True)

    with patch("bakar.commands._app.load_vendors", return_value=[]):
        result = CliRunner().invoke(app, ["run", str(kas_yaml)])

    assert result.exit_code == 2
    fail = _last_step_fail(cfg.runs_dir)
    assert fail["step"] == "run_qemu"
    assert "Run script not found" in fail["reason"]
    assert "Run script not found" in fail["error"]


def test_cli_run_runtime_error_records_step_fail(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    import bakar.commands._app as cli_module
    from bakar.cli import app

    cli_module._VENDORS = None
    sources = tmp_path / "sources"
    kas_yaml = _make_kas_yaml(sources)
    cfg = _meta_avocado_cfg(sources)
    (cfg.bsp_root / "build").mkdir(parents=True)

    with (
        patch("bakar.commands._app.load_vendors", return_value=[]),
        patch("bakar.steps.run_qemu.run_qemu", side_effect=RuntimeError("qemu exploded")),
    ):
        result = CliRunner().invoke(app, ["run", str(kas_yaml)])

    assert result.exit_code == 1
    assert "qemu exploded" in result.output
    fail = _last_step_fail(cfg.runs_dir)
    assert fail["step"] == "run_qemu"
    assert fail["error"] == "qemu exploded"


@pytest.mark.parametrize(
    ("flags", "expected"),
    [([], True), (["--swtpm"], True), (["--no-swtpm"], False)],
)
def test_cli_run_forwards_swtpm_and_kas_yaml(tmp_path: Path, flags: list[str], expected: bool) -> None:
    from typer.testing import CliRunner

    import bakar.commands._app as cli_module
    from bakar.cli import app

    cli_module._VENDORS = None
    sources = tmp_path / "sources"
    kas_yaml = _make_kas_yaml(sources)

    with (
        patch("bakar.commands._app.load_vendors", return_value=[]),
        patch("bakar.steps.run_qemu.run_qemu", return_value=0) as mock_step,
    ):
        result = CliRunner().invoke(app, ["run", str(kas_yaml), *flags])

    assert result.exit_code == 0, result.output
    mock_step.assert_called_once()
    assert mock_step.call_args.kwargs["swtpm"] is expected
    assert mock_step.call_args.kwargs["kas_yaml"] == kas_yaml


def test_cli_run_help_names_software_tpm_and_supported_machine() -> None:
    import re

    from typer.testing import CliRunner

    from bakar.cli import app

    result = CliRunner().invoke(app, ["run", "--help"])

    text = re.sub(r"\s+", " ", result.output)
    assert "software TPM" in text
    assert "qemux86-64" in text
    assert "ignored for others" in text
