"""CliRunner tests for ``--show-layers`` on the bbsetup build path.

``_run_bbsetup_build`` renders the layer-hash table by calling
``_print_layer_hashes(cfg)`` after ``write_bbsetup_yaml`` when the effective
toggle is set: either ``--show-layers`` on the command line or the persisted
``show_hashes`` user-config key. These tests drive the bbsetup dispatch
(``_bbsetup_workspace`` returning a setup dir) with every real collaborator
short-circuited so no build runs, and observe whether ``_print_layer_hashes``
is invoked.

The dispatch in ``build()`` only routes to ``_run_bbsetup_build`` when no
positional kas YAML and no ``--manifest`` are given AND ``_bbsetup_workspace``
returns a non-None setup dir, so that helper is patched to a fake path. The
doctor pre-flight gate is patched to a no-op. ``_USER_CONFIG`` is
controlled by patching ``_load_user_config_safe`` (the app callback that the
CliRunner invocation triggers) so the no-flag case has ``show_hashes=False``
and the toggle case has it True.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest

from bakar.cli import app
from bakar.user_config import UserConfig

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner

pytestmark = pytest.mark.unit


def _fake_resolve(setup_dir: Path) -> MagicMock:
    """A ``BuildConfig`` stand-in carrying only the attributes the bbsetup path reads."""
    cfg = MagicMock()
    cfg.image = "core-image-minimal"
    cfg.kas_yaml = setup_dir / "kas.yml"
    cfg.bsp_root = setup_dir
    cfg.runs_dir = setup_dir / "build" / "runs"
    cfg.resolved_tmpdir = setup_dir / "build" / "tmp"
    cfg.sstate_mirror_url = None
    cfg.sstate_dir = None
    cfg.dl_dir = None
    return cfg


def _runlogger_cm() -> MagicMock:
    """A ``RunLogger`` replacement usable as a context manager."""
    cm = MagicMock()
    log = MagicMock()
    log.run_id = "20260603-000000"
    cm.return_value.__enter__.return_value = log
    cm.return_value.__exit__.return_value = False
    return cm


def _invoke_bbsetup_build(  # noqa: PLR0913
    runner: CliRunner,
    tmp_path: Path,
    *,
    show_layers: bool,
    show_hashes: bool,
    dry_run: bool = False,
    clean: bool = False,
) -> tuple[int, MagicMock, MagicMock, str]:
    """Drive ``bakar build`` down the bbsetup path with all collaborators stubbed.

    Returns ``(exit_code, print_layer_hashes_mock, run_build_mock, output)``. The bbsetup
    dispatch is forced by patching ``_bbsetup_workspace`` to return a real
    ``tmp_path`` dir; ``resolve``, ``translate_bbsetup_config``,
    ``write_bbsetup_yaml``, ``RunLogger`` and ``step_kas.run_build`` are stubbed
    so no real build runs. ``_load_user_config_safe`` is patched so the app
    callback installs a ``UserConfig`` with the requested ``show_hashes`` value.
    """
    setup_dir = tmp_path / "ws"
    setup_dir.mkdir(exist_ok=True)

    print_layer_hashes = MagicMock()
    run_build = MagicMock(return_value=0)
    user_config = UserConfig(show_hashes=show_hashes)
    args = ["build"]
    if show_layers:
        args.append("--show-layers")
    if dry_run:
        args.append("--dry-run")
    if clean:
        args.append("--clean")

    with (
        patch("bakar.commands._app._load_user_config_safe", return_value=user_config),
        patch("bakar.commands._app._get_vendors", return_value=[]),
        patch("bakar.commands.build._bbsetup_workspace", return_value=setup_dir),
        patch("bakar.config_resolve.resolve", return_value=_fake_resolve(setup_dir)),
        patch(
            "bakar.commands._build_flavors.translate_bbsetup_config",
            return_value={"machine": "qemux86-64"},
        ),
        patch("bakar.commands._build_flavors.write_bbsetup_yaml"),
        patch("bakar.commands._build_flavors._run_doctor_gate"),
        patch("bakar.commands._build_flavors._refuse_clean_if_blocked"),
        patch("bakar.commands._build_flavors._print_layer_hashes", print_layer_hashes),
        patch("bakar.commands._build_common.RunLogger", _runlogger_cm()),
        patch("bakar.commands.build.step_kas.run_build", run_build),
        patch("bakar.steps.kas_dryrun.dry_run_preview_lines", return_value=[]),
    ):
        result = runner.invoke(app, args)

    return result.exit_code, print_layer_hashes, run_build, result.output


def test_show_layers_flag_reaches_print_layer_hashes(runner: CliRunner, tmp_path: Path) -> None:
    """``--show-layers`` on a real bbsetup build delegates to run_build's live panel."""
    exit_code, print_layer_hashes, run_build, output = _invoke_bbsetup_build(
        runner, tmp_path, show_layers=True, show_hashes=False
    )

    assert exit_code == 0, output
    # No command-level print: run_build's heartbeat renders the panel live.
    assert print_layer_hashes.call_count == 0
    assert run_build.call_args.kwargs.get("show_layers") is True


def test_no_flag_no_toggle_skips_print_layer_hashes(runner: CliRunner, tmp_path: Path) -> None:
    """Without ``--show-layers`` and with ``show_hashes`` false, the table is not rendered."""
    exit_code, print_layer_hashes, _run_build, output = _invoke_bbsetup_build(
        runner, tmp_path, show_layers=False, show_hashes=False
    )

    assert exit_code == 0, output
    assert print_layer_hashes.call_count == 0, (
        "expected _print_layer_hashes NOT to be called when neither --show-layers "
        f"nor show_hashes is set, got {print_layer_hashes.call_count} call(s)"
    )


def test_show_layers_flag_dry_run_reaches_print_layer_hashes(runner: CliRunner, tmp_path: Path) -> None:
    """``--show-layers --dry-run`` on the bbsetup path still invokes ``_print_layer_hashes(cfg)``."""
    exit_code, print_layer_hashes, _run_build, output = _invoke_bbsetup_build(
        runner, tmp_path, show_layers=True, show_hashes=False, dry_run=True
    )

    assert exit_code == 0, output
    assert print_layer_hashes.call_count == 1, (
        f"expected _print_layer_hashes to be called once with --show-layers --dry-run, "
        f"got {print_layer_hashes.call_count} call(s)"
    )


def test_show_hashes_config_dry_run_reaches_print_layer_hashes(runner: CliRunner, tmp_path: Path) -> None:
    """The persisted ``show_hashes`` toggle renders the table even in ``--dry-run`` mode."""
    exit_code, print_layer_hashes, _run_build, output = _invoke_bbsetup_build(
        runner, tmp_path, show_layers=False, show_hashes=True, dry_run=True
    )

    assert exit_code == 0, output
    assert print_layer_hashes.call_count == 1, (
        f"expected _print_layer_hashes to be called once with show_hashes config in --dry-run, "
        f"got {print_layer_hashes.call_count} call(s)"
    )


def test_no_flag_no_toggle_dry_run_skips_print_layer_hashes(runner: CliRunner, tmp_path: Path) -> None:
    """With neither toggle set, ``--dry-run`` does not render the table."""
    exit_code, print_layer_hashes, _run_build, output = _invoke_bbsetup_build(
        runner, tmp_path, show_layers=False, show_hashes=False, dry_run=True
    )

    assert exit_code == 0, output
    assert print_layer_hashes.call_count == 0, (
        "expected _print_layer_hashes NOT to be called in --dry-run when neither "
        f"--show-layers nor show_hashes is set, got {print_layer_hashes.call_count} call(s)"
    )


def test_clean_with_undeletable_residue_fails_the_build_without_traceback(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--clean`` routes through the shared removal helper: residue is reported and exits 1."""
    tmp_dir = tmp_path / "ws" / "build" / "tmp"
    (tmp_dir / "stuck").mkdir(parents=True)
    monkeypatch.setattr(
        "bakar.fsremove.parallel_rmtree",
        lambda root, description="": (tmp_dir / "stuck" / "file", PermissionError("denied")),
    )

    exit_code, _print_layer_hashes, run_build, output = _invoke_bbsetup_build(
        runner, tmp_path, show_layers=False, show_hashes=False, clean=True
    )

    assert exit_code == 1, output
    assert "could not fully remove" in output
    assert "denied" in output
    assert run_build.call_count == 0


def test_bbsetup_clean_refuses_when_a_peer_holds_the_marker(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--clean`` on the bbsetup path takes the live-build gate before removing TMPDIR."""
    from bakar import lock_gate

    tmp_dir = tmp_path / "ws" / "build" / "tmp"
    (tmp_dir / "work").mkdir(parents=True)
    marker = tmp_path / "ws" / "build" / ".bakar-lock-marker"
    refusal = lock_gate.LockRefusal(reason="peer-held", host="pc2", marker=marker)
    monkeypatch.setattr("bakar.lock_gate.lock_mutation_guard", lambda c: refusal)

    exit_code, _print_layer_hashes, run_build, output = _invoke_bbsetup_build(
        runner, tmp_path, show_layers=False, show_hashes=False, clean=True
    )

    assert exit_code == 1, output
    assert "pc2" in output
    assert tmp_dir.is_dir()
    assert (tmp_dir / "work").is_dir()
    assert run_build.call_count == 0


def test_bbsetup_clean_sweeps_dead_pid_trash_inside_the_build_dir(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--clean`` sweeps ``.bakar-trash-<pid>-*`` left in the build dir by a killed tmp-only removal.

    The TMPDIR's parent is the build directory, which is where a run killed between
    the rename and the delete strands the trash of ``tmp``. Trash of a live pid is
    never touched, because that run may still be deleting it.
    """
    import subprocess as sp

    build_dir = tmp_path / "ws" / "build"
    proc = sp.Popen(["true"])
    proc.wait()
    dead = build_dir / f".bakar-trash-{proc.pid}-tmp"
    live = build_dir / f".bakar-trash-{os.getppid()}-tmp"
    for trash in (dead, live):
        (trash / "work").mkdir(parents=True)
    monkeypatch.setattr("bakar.lock_gate.lock_mutation_guard", lambda c: None)

    exit_code, _print_layer_hashes, run_build, output = _invoke_bbsetup_build(
        runner, tmp_path, show_layers=False, show_hashes=False, clean=True
    )

    assert exit_code == 0, output
    assert not dead.exists()
    assert live.is_dir()
    assert run_build.call_count == 1


def test_bbsetup_clean_dry_run_keeps_the_tmpdir(runner: CliRunner, tmp_path: Path) -> None:
    """``--clean --dry-run`` on the bbsetup path deletes nothing."""
    sentinel = tmp_path / "ws" / "build" / "tmp" / "keep.txt"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_text("keep")

    exit_code, _print_layer_hashes, run_build, output = _invoke_bbsetup_build(
        runner, tmp_path, show_layers=False, show_hashes=False, dry_run=True, clean=True
    )

    assert exit_code == 0, output
    assert sentinel.read_text() == "keep"
    assert run_build.call_count == 0
