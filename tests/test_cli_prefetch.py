"""Tests for the ``bakar prefetch`` command.

Drives the command through the Typer ``CliRunner``, monkeypatching
``run_shell`` so no real kas/kas-container invocation happens. The prefetch
command calls ``kas_shell.run_shell(...)`` where ``kas_shell`` is the imported
``bakar.steps.kas_shell`` module, so the stub is installed on
``prefetch_module.kas_shell`` (the attribute the command actually looks up).

The stub captures the ``command=`` kwarg and the resolved ``cfg`` so the tests
can assert on the fetch command string and the resolved machine.

The prefetch console may write to stderr; CliRunner mixes both streams into
``result.output`` (asserting against ``result.stdout`` would miss stderr).
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

import bakar.commands.prefetch as prefetch_module
from bakar.cli import app
from bakar.steps import kas_shell

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner as _CliRunner

    from bakar.config import BuildConfig

pytestmark = pytest.mark.unit


class _ShellStub:
    """Records the ``cfg`` and ``command=`` from each ``run_shell`` call."""

    def __init__(self, rc: int = 0) -> None:
        self.rc = rc
        self.cfg: BuildConfig | None = None
        self.command: str | None = None
        self.called = False
        self.take_lock_marker: bool | None = None

    def __call__(self, ctx, args, *, command=None, take_lock_marker=False) -> int:
        self.called = True
        self.cfg = ctx.cfg
        self.command = command
        self.take_lock_marker = take_lock_marker
        return self.rc


# Minimal valid bitbake-setup config (subset of the shape checked by
# ``is_bbsetup_workspace`` - both ``data`` and ``bitbake-config`` must be
# present as top-level keys). Mirrors test_cli_gen_kas.py's
# ``_VALID_BBSETUP_CONFIG``.
_VALID_BBSETUP_CONFIG: dict = {
    "type": "registry",
    "name": "oe-nodistro-wrynose",
    "data": {
        "sources": {
            "openembedded-core": {
                "git-remote": {
                    "uri": "https://git.openembedded.org/openembedded-core",
                    "branch": "wrynose",
                }
            }
        }
    },
    "bitbake-config": {
        "name": "nodistro",
        "bb-layers": ["openembedded-core/meta"],
    },
}


@pytest.fixture
def bbsetup_workspace(tmp_path: Path) -> Path:
    """A tmp dir laid out like an initialized ``bitbake-setup`` workspace."""
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "config-upstream.json").write_text(json.dumps(_VALID_BBSETUP_CONFIG), encoding="utf-8")
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "init-build-env").write_text("", encoding="utf-8")
    return tmp_path


@pytest.fixture
def generic_yaml(tmp_path: Path) -> Path:
    """Write a minimal generic/BYO kas YAML (qemu machine, no NXP/TI markers)."""
    yaml_path = tmp_path / "my.yml"
    yaml_path.write_text("header:\n  version: 14\nmachine: qemux86-64\n")
    return yaml_path


@pytest.mark.unit
def test_prefetch_invokes_runall_fetch_with_image(
    runner: _CliRunner, nxp_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """prefetch calls run_shell with a ``bitbake --runall=fetch <image>`` command."""
    stub = _ShellStub(rc=0)
    monkeypatch.setattr(prefetch_module.kas_shell, "run_shell", stub)
    result = runner.invoke(app, ["prefetch", "--workspace", str(nxp_workspace)])
    assert result.exit_code == 0, result.output
    assert stub.called
    assert stub.command is not None
    assert "bitbake --runall=fetch" in stub.command
    # The resolved image must appear in the fetch command string.
    assert stub.cfg is not None
    assert stub.cfg.image in stub.command


@pytest.mark.unit
def test_prefetch_machine_override_reaches_invocation(
    runner: _CliRunner, nxp_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``-m imx95-var-dart`` makes the resolved cfg.machine reach run_shell."""
    stub = _ShellStub(rc=0)
    monkeypatch.setattr(prefetch_module.kas_shell, "run_shell", stub)
    result = runner.invoke(
        app,
        ["prefetch", "-m", "imx95-var-dart", "--workspace", str(nxp_workspace)],
    )
    assert result.exit_code == 0, result.output
    assert stub.cfg is not None
    assert stub.cfg.machine == "imx95-var-dart"


@pytest.mark.unit
def test_prefetch_nonzero_return_propagates(
    runner: _CliRunner, nxp_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-zero run_shell return makes the command exit non-zero."""
    stub = _ShellStub(rc=3)
    monkeypatch.setattr(prefetch_module.kas_shell, "run_shell", stub)
    result = runner.invoke(app, ["prefetch", "--workspace", str(nxp_workspace)])
    assert result.exit_code != 0, result.output


def _run_end_exit_code(workspace: Path) -> tuple[Path, int]:
    """Return the run dir and the ``exit_code`` of its ``run_end`` record."""
    event_files = sorted(workspace.rglob("events.jsonl"))
    assert len(event_files) == 1, event_files
    records = [json.loads(line) for line in event_files[0].read_text(encoding="utf-8").splitlines() if line]
    ends = [r for r in records if r.get("event") == "run_end"]
    assert len(ends) == 1, records
    return event_files[0].parent, ends[0]["exit_code"]


@pytest.mark.unit
@pytest.mark.parametrize(("rc", "state"), [(3, "failed"), (0, "succeeded")])
def test_prefetch_records_its_exit_code(
    runner: _CliRunner,
    nxp_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    rc: int,
    state: str,
) -> None:
    """The terminal record carries the fetch rc, so ``bakar status`` reports the real outcome."""
    import bakar.commands.status as status_cmd

    monkeypatch.setattr(prefetch_module.kas_shell, "run_shell", _ShellStub(rc=rc))
    result = runner.invoke(app, ["prefetch", "--workspace", str(nxp_workspace)])
    assert result.exit_code == rc, result.output

    run_dir, recorded = _run_end_exit_code(nxp_workspace)
    assert recorded == rc

    monkeypatch.setattr(status_cmd, "_unit_active", lambda _u: False)
    monkeypatch.setattr(status_cmd, "is_build_running", lambda _rd: (False, None, False))
    monkeypatch.setattr(status_cmd, "_frontend_alive", lambda _rd: False)
    rec = status_cmd.compute_status(run_dir.name, workspace=nxp_workspace)
    assert rec is not None
    assert rec.state == state


@pytest.mark.unit
def test_prefetch_takes_the_lock_marker(
    runner: _CliRunner, nxp_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """prefetch runs a full bitbake, so it opts in to the stale-lock gate and marker."""
    stub = _ShellStub(rc=0)
    monkeypatch.setattr(prefetch_module.kas_shell, "run_shell", stub)
    result = runner.invoke(app, ["prefetch", "--workspace", str(nxp_workspace)])
    assert result.exit_code == 0, result.output
    assert stub.take_lock_marker is True


@pytest.mark.unit
def test_prefetch_exits_nonzero_when_the_launcher_refuses(
    runner: _CliRunner, nxp_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused launch (run_shell returns 1 for a live peer lock) exits non-zero."""
    stub = _ShellStub(rc=1)
    monkeypatch.setattr(prefetch_module.kas_shell, "run_shell", stub)
    result = runner.invoke(app, ["prefetch", "--workspace", str(nxp_workspace)])
    assert stub.take_lock_marker is True
    assert result.exit_code == 1, result.output


@pytest.mark.unit
def test_prefetch_bbsetup_workspace_defaults_to_core_image_minimal(
    runner: _CliRunner, bbsetup_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """bbsetup workspace, no ``--image``: fetch target is core-image-minimal, never generic."""
    stub = _ShellStub(rc=0)
    monkeypatch.setattr(prefetch_module.kas_shell, "run_shell", stub)
    result = runner.invoke(
        app,
        ["prefetch", "--workspace", str(bbsetup_workspace), "-m", "qemux86-64"],
    )
    assert result.exit_code == 0, result.output
    assert stub.called
    assert stub.command is not None
    assert "bitbake --runall=fetch core-image-minimal" in stub.command
    assert "generic" not in stub.command


@pytest.mark.unit
def test_prefetch_bbsetup_workspace_image_overrides_target(
    runner: _CliRunner, bbsetup_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """bbsetup workspace with an explicit ``--image`` overrides the fetch target."""
    stub = _ShellStub(rc=0)
    monkeypatch.setattr(prefetch_module.kas_shell, "run_shell", stub)
    result = runner.invoke(
        app,
        [
            "prefetch",
            "--workspace",
            str(bbsetup_workspace),
            "--image",
            "my-custom-image",
            "-m",
            "qemux86-64",
        ],
    )
    assert result.exit_code == 0, result.output
    assert stub.command is not None
    assert "bitbake --runall=fetch my-custom-image" in stub.command


@pytest.mark.unit
def test_prefetch_byo_generic_yaml_defaults_to_core_image_minimal(
    runner: _CliRunner, generic_yaml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BYO/generic kas YAML, no ``--image``: regression test for the reported bug.

    Before the fix, this path sent the literal sentinel string ``"generic"``
    to bitbake as the fetch target, producing ``Nothing PROVIDES 'generic'``.
    The existing NXP-only ``test_prefetch_invokes_runall_fetch_with_image``
    test never caught this because it only exercises ``nxp_workspace``.
    """
    stub = _ShellStub(rc=0)
    monkeypatch.setattr(prefetch_module.kas_shell, "run_shell", stub)
    result = runner.invoke(app, ["prefetch", str(generic_yaml)])
    assert result.exit_code == 0, result.output
    assert stub.called
    assert stub.command is not None
    assert "bitbake --runall=fetch core-image-minimal" in stub.command
    assert "generic" not in stub.command


@pytest.mark.unit
def test_prefetch_bbsetup_no_machine_exits_cleanly(
    runner: _CliRunner, bbsetup_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """bbsetup workspace with no machine fragment and no ``-m``: clean exit 2, not a traceback.

    Regression test: ``write_bbsetup_yaml`` (via ``translate_bbsetup_config``) raises
    ``ValueError`` when no machine can be resolved. Before this fix that exception
    was uncaught and escaped as a raw traceback instead of the friendly
    ``bitbake-setup config error`` exit ``build.py`` already gives for this input.
    """
    stub = _ShellStub(rc=0)
    monkeypatch.setattr(prefetch_module.kas_shell, "run_shell", stub)
    result = runner.invoke(app, ["prefetch", "--workspace", str(bbsetup_workspace)])
    assert result.exit_code == 2, result.output
    assert "bitbake-setup config error" in result.output
    assert not stub.called


@pytest.mark.unit
def test_prefetch_bbsetup_honors_bakar_image_env(
    runner: _CliRunner, bbsetup_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """bbsetup workspace, no ``--image`` flag but ``BAKAR_IMAGE`` set: env var wins.

    Regression test: the bbsetup branch used to compute its fetch target from
    the CLI flag alone (``image or "core-image-minimal"``), silently ignoring
    BAKAR_IMAGE/preset/workspace-config overrides that ``bakar build`` honors
    via ``cfg.image``. Now both prefetch and build resolve through the same
    value-guarded ``cfg.image``.
    """
    monkeypatch.setenv("BAKAR_IMAGE", "my-env-image")
    stub = _ShellStub(rc=0)
    monkeypatch.setattr(prefetch_module.kas_shell, "run_shell", stub)
    result = runner.invoke(
        app,
        ["prefetch", "--workspace", str(bbsetup_workspace), "-m", "qemux86-64"],
    )
    assert result.exit_code == 0, result.output
    assert stub.command is not None
    assert "bitbake --runall=fetch my-env-image" in stub.command


@pytest.mark.unit
def test_prefetch_with_a_refused_cache_mount_starts_no_bitbake(
    runner: _CliRunner, nxp_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The opt-in lock branch of run_shell checks the cache mount like the other launchers."""
    popen_calls: list[object] = []
    monkeypatch.setattr(kas_shell.subprocess, "Popen", lambda *a, **k: popen_calls.append(a))
    monkeypatch.setattr(kas_shell, "cache_mount_refusal", lambda _cfg: "cache mount wedged")
    gate_calls: list[object] = []
    monkeypatch.setattr(kas_shell, "clear_stale_bitbake_locks", gate_calls.append)

    result = runner.invoke(app, ["prefetch", "--workspace", str(nxp_workspace)])

    assert result.exit_code != 0, result.output
    assert popen_calls == []
    assert gate_calls == []
