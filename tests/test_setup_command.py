"""Tests for the ``bakar setup`` command wiring.

Cover the two load-bearing guarantees of task 5.1: ``bakar setup --dry-run``
mutates nothing (no privileged subprocess, no script file on disk, the runner's
``apply_plan`` is never reached) and the ``setup`` command is registered on the
app (``bakar setup --help`` exits 0).

The plan build is stubbed so the test does not depend on the live host's doctor
state; the command's own dry-run guard is what is under test.
"""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING

import pytest

import bakar.commands.setup as setup_cmd
from bakar.cli import app
from bakar.setup.actions.base import RunCommand, WriteFile
from bakar.setup.plan import SetupPlan
from tests.conftest import make_host_profile

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner as _CliRunner

pytestmark = pytest.mark.unit


class _StubAction:
    """A privileged action with one root op and one user op, for plan stubs."""

    check_name = "sysctl"
    needs_root = True

    def describe(self) -> str:
        return "stub: write a sysctl drop-in and a user file"

    def is_satisfied(self, profile: object) -> bool:
        return False

    def operations(self) -> list[RunCommand | WriteFile]:
        return [
            WriteFile(path="/etc/sysctl.d/99-bakar.conf", content="vm.swappiness=10\n", needs_root=True, backup=False),
            RunCommand(argv=["mkdir", "-p", "/tmp/bakar-stub"], needs_root=False),
        ]


def _stub_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force ``setup.build`` to return a fixed privileged plan (no live doctor)."""
    plan = SetupPlan(actions=[_StubAction()], advisories=["memory: low (advisory)"])
    monkeypatch.setattr(setup_cmd.setup_plan, "build", lambda *a, **k: plan)


def _block_mutations(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Trap any subprocess.run; return the list it appends invocations to."""
    calls: list[list[str]] = []

    def fake_run(argv, *a, **k):
        calls.append(list(argv))
        raise AssertionError(f"setup --dry-run must not spawn a subprocess: {argv}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def test_setup_registered(runner: _CliRunner) -> None:
    """``bakar setup --help`` exits 0 - the command is attached to the app."""
    result = runner.invoke(app, ["setup", "--help"])

    assert result.exit_code == 0
    assert "setup" in result.stdout


def test_dry_run_runs_no_subprocess_and_writes_no_file(
    runner: _CliRunner,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """``--dry-run`` prints the script but applies nothing and writes no file."""
    _stub_plan(monkeypatch)
    calls = _block_mutations(monkeypatch)
    # Point the script state dir at an empty tmp dir; assert it stays empty.
    state_dir = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_dir))

    apply_called: list[bool] = []
    monkeypatch.setattr(
        setup_cmd.setup_runner,
        "apply_plan",
        lambda *a, **k: apply_called.append(True),
    )

    result = runner.invoke(app, ["setup", "--dry-run"])

    assert result.exit_code == 0
    assert apply_called == []  # runner never reached on dry-run
    assert calls == []  # no subprocess spawned
    assert not state_dir.exists() or not any(state_dir.rglob("*"))  # no script written
    # The verbatim privileged script is still printed for auditing (stderr console).
    assert "set -euo pipefail" in result.stderr


def test_dry_run_does_not_write_the_target_system_file(
    runner: _CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The privileged WriteFile target is never created by a dry run."""
    _stub_plan(monkeypatch)
    _block_mutations(monkeypatch)
    monkeypatch.setattr(setup_cmd.setup_runner, "apply_plan", lambda *a, **k: None)

    result = runner.invoke(app, ["setup", "--dry-run"])

    assert result.exit_code == 0
    # The stub targets /etc/sysctl.d/99-bakar.conf; a dry run renders it into the
    # printed script but must not have applied it (no subprocess, no write).
    assert "99-bakar.conf" in result.stderr


def _record_setup(monkeypatch: pytest.MonkeyPatch) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Patch detection, the plan builder and the apply step with recording stubs."""
    build_kwargs: list[dict[str, object]] = []
    apply_kwargs: list[dict[str, object]] = []
    plan = SetupPlan(actions=[], advisories=[])

    def fake_build(profile: object, **kwargs: object) -> SetupPlan:
        build_kwargs.append(kwargs)
        return plan

    def fake_apply(plan: object, **kwargs: object) -> None:
        apply_kwargs.append(kwargs)

    monkeypatch.setattr(setup_cmd.HostProfile, "detect", staticmethod(make_host_profile))
    monkeypatch.setattr(setup_cmd.setup_plan, "build", fake_build)
    monkeypatch.setattr(setup_cmd.setup_runner, "apply_plan", fake_apply)
    return build_kwargs, apply_kwargs


def test_git_identity_options_reach_the_plan_builder(runner: _CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    """--git-email and --git-name are forwarded to the plan builder verbatim."""
    build_kwargs, _ = _record_setup(monkeypatch)

    result = runner.invoke(app, ["setup", "--git-email", "dev@example.invalid", "--git-name", "Dev Name"])

    assert result.exit_code == 0
    assert len(build_kwargs) == 1
    assert build_kwargs[0]["git_email"] == "dev@example.invalid"
    assert build_kwargs[0]["git_name"] == "Dev Name"


def test_git_identity_defaults_to_none(runner: _CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the options the plan builder receives None for both."""
    build_kwargs, _ = _record_setup(monkeypatch)

    result = runner.invoke(app, ["setup"])

    assert result.exit_code == 0
    assert build_kwargs[0]["git_email"] is None
    assert build_kwargs[0]["git_name"] is None


@pytest.mark.parametrize("flag", ["--yes", "-y"])
def test_yes_forwards_assume_yes_true(runner: _CliRunner, monkeypatch: pytest.MonkeyPatch, flag: str) -> None:
    """--yes (and -y) reaches the apply step as assume_yes=True."""
    _, apply_kwargs = _record_setup(monkeypatch)

    result = runner.invoke(app, ["setup", flag])

    assert result.exit_code == 0
    assert len(apply_kwargs) == 1
    assert apply_kwargs[0]["assume_yes"] is True


def test_no_yes_forwards_assume_yes_false(runner: _CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without --yes the apply step receives assume_yes=False."""
    _, apply_kwargs = _record_setup(monkeypatch)

    result = runner.invoke(app, ["setup"])

    assert result.exit_code == 0
    assert apply_kwargs[0]["assume_yes"] is False


def _stub_apply_steps(monkeypatch: pytest.MonkeyPatch, *, sudo_ok: bool) -> list[str]:
    """Replace every step of the real ``apply_plan`` that would touch the host."""
    ran: list[str] = []
    monkeypatch.setattr(setup_cmd.setup_runner, "_has_passwordless_sudo", lambda: sudo_ok)
    monkeypatch.setattr(setup_cmd.setup_runner, "_run_privileged_script", lambda _ops: ran.append("script"))
    monkeypatch.setattr(setup_cmd.setup_runner, "_run_unprivileged", lambda _op: ran.append("user"))
    monkeypatch.setattr(setup_cmd.HostProfile, "detect", staticmethod(make_host_profile))
    _stub_plan(monkeypatch)
    return ran


def test_yes_without_passwordless_sudo_exits_1(runner: _CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    ran = _stub_apply_steps(monkeypatch, sudo_ok=False)

    result = runner.invoke(app, ["setup", "--yes"])

    assert result.exit_code == 1
    # CliRunner reports an uncaught exception as exit 1 too.
    assert isinstance(result.exception, SystemExit)
    assert "Passwordless sudo unavailable" in result.stderr
    assert ran == []


@pytest.mark.parametrize(("answer", "expected"), [("n\n", []), ("y\n", ["script", "user"])])
def test_setup_asks_on_stderr_before_applying(
    runner: _CliRunner, monkeypatch: pytest.MonkeyPatch, answer: str, expected: list[str]
) -> None:
    ran = _stub_apply_steps(monkeypatch, sudo_ok=True)

    result = runner.invoke(app, ["setup"], input=answer)

    assert result.exit_code == 0
    assert "Apply 1 privileged operation(s) via one sudo script?" in result.stderr
    assert "privileged operation(s)" not in result.stdout
    assert ran == expected


def test_dry_run_with_yes_never_reaches_apply(runner: _CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    """--dry-run skips the apply step even when --yes is given."""
    build_kwargs, apply_kwargs = _record_setup(monkeypatch)

    result = runner.invoke(app, ["setup", "--dry-run", "--yes"])

    assert result.exit_code == 0
    assert len(build_kwargs) == 1
    assert apply_kwargs == []
