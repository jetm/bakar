"""Tests for the ``bakar setup`` runner orchestration.

The bare ``sudo`` / ``subprocess.run`` invocation lines in
:mod:`bakar.setup.runner` are ``# pragma: no cover``; the routing logic around
them is exercised here by monkeypatching ``subprocess.run`` and passing a
``confirm`` callable. Covered:

- declining at the interactive confirm runs no privileged op, no unprivileged
  op, and no config-write ``apply()``;
- a needed confirmation with no callable is refused and applies nothing;
- ``assume_yes`` with a failing ``sudo -n`` precheck raises and applies
  nothing, without blocking on a password;
- unprivileged operations run without sudo, and the config-write ``apply()`` is
  invoked last when the run was not declined.
"""

from __future__ import annotations

import io
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import typer
from rich.console import Console

from bakar.diagnostics import BuildtoolsToolchain
from bakar.setup import runner
from bakar.setup.actions.base import RunCommand, WriteFile
from bakar.setup.actions.tools import BuildtoolsConfigPersistAction, BuildtoolsInstallAction
from bakar.setup.plan import SetupPlan

if TYPE_CHECKING:
    from bakar.setup.profile import HostProfile


@dataclass
class _FakeAction:
    """A minimal Action stub returning a fixed operation list."""

    check_name: str
    needs_root: bool
    ops: list[RunCommand | WriteFile] = field(default_factory=list)

    def describe(self) -> str:
        return self.check_name

    def is_satisfied(self, _profile: HostProfile) -> bool:
        return False

    def operations(self) -> list[RunCommand | WriteFile]:
        return self.ops


@dataclass
class _FakeConfigWrite:
    """A config-write stub: no operations, records ``apply()`` calls."""

    check_name: str = "host-config-persist"
    needs_root: bool = False
    applied: int = 0

    def describe(self) -> str:
        return self.check_name

    def is_satisfied(self, _profile: HostProfile) -> bool:
        return False

    def operations(self) -> list[RunCommand | WriteFile]:
        return []

    def apply(self, path=None) -> None:
        self.applied += 1


class _Recorder:
    """Records every ``subprocess.run`` call the runner issues."""

    def __init__(self, *, sudo_n_ok: bool = True) -> None:
        self.calls: list[list[str]] = []
        self._kwargs: list[dict] = []
        self.sudo_n_ok = sudo_n_ok

    def __call__(self, argv, *args, **kwargs):
        self.calls.append(list(argv))
        self._kwargs.append(dict(kwargs))

        class _Result:
            returncode = 0 if (argv[:2] != ["sudo", "-n"] or self.sudo_n_ok) else 1

        return _Result()

    @property
    def sudo_calls(self) -> list[list[str]]:
        return [c for c in self.calls if c and c[0] == "sudo"]

    def kwargs_for(self, argv: list[str]) -> dict:
        """Return kwargs for the first call matching argv."""
        for c, k in zip(self.calls, self._kwargs, strict=False):
            if c == argv:
                return k
        return {}


def test_decline_at_confirm_applies_nothing(monkeypatch) -> None:
    """Declining the interactive confirm runs no op and no config-write apply."""
    recorder = _Recorder()
    monkeypatch.setattr(runner.subprocess, "run", recorder)
    priv = _FakeAction("sysctl", needs_root=True, ops=[RunCommand(argv=["sysctl", "--system"], needs_root=True)])
    cfg = _FakeConfigWrite()
    plan = SetupPlan(actions=[priv, cfg])

    runner.apply_plan(plan, assume_yes=False, confirm=lambda *a, **k: False)

    assert recorder.calls == []
    assert cfg.applied == 0


def test_yes_with_failing_sudo_n_exits_nonzero(monkeypatch) -> None:
    """--yes with a failing ``sudo -n`` precheck exits non-zero, applies nothing."""
    recorder = _Recorder(sudo_n_ok=False)
    monkeypatch.setattr(runner.subprocess, "run", recorder)

    priv = _FakeAction("sysctl", needs_root=True, ops=[RunCommand(argv=["sysctl", "--system"], needs_root=True)])
    cfg = _FakeConfigWrite()
    plan = SetupPlan(actions=[priv, cfg])

    buffer = io.StringIO()
    with pytest.raises(runner.SetupApplyError):
        runner.apply_plan(plan, assume_yes=True, console=Console(file=buffer, width=400))

    assert buffer.getvalue() == (
        "Passwordless sudo unavailable: --yes needs `sudo -n true` to succeed so the privileged setup script "
        "can run without prompting. Re-run without --yes to confirm interactively, or configure passwordless sudo.\n"
    )
    # The only subprocess call was the non-blocking ``sudo -n true`` precheck;
    # no privileged script ran and the config-write apply() never fired.
    assert recorder.calls == [["sudo", "-n", "true"]]
    assert cfg.applied == 0


def test_default_console_leaves_emoji_codes_alone(monkeypatch, capsys) -> None:
    """A failed command holding ``:bug:`` is printed as written."""

    def _fail(argv, *args, **kwargs):
        raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(runner.subprocess, "run", _fail)
    command = RunCommand(argv=["a:bug:b"], needs_root=False)
    plan = SetupPlan(actions=[_FakeAction("tool", needs_root=False, ops=[command])])

    with pytest.raises(runner.SetupApplyError):
        runner.apply_plan(plan)

    assert "a:bug:b" in capsys.readouterr().err


def test_needed_confirmation_without_a_callable_applies_nothing(monkeypatch) -> None:
    """With no consent and nobody to ask, the plan is refused before any operation."""
    recorder = _Recorder()
    monkeypatch.setattr(runner.subprocess, "run", recorder)
    cfg = _FakeConfigWrite()
    plan = _ordered_plan()
    plan.actions.append(cfg)
    buffer = io.StringIO()

    with pytest.raises(runner.SetupApplyError, match="no confirmation"):
        runner.apply_plan(plan, console=Console(file=buffer, width=400))

    assert "no confirmation" in buffer.getvalue()
    assert recorder.calls == []
    assert cfg.applied == 0


def test_accepted_confirmation_runs_the_plan_once(monkeypatch) -> None:
    asked: list[tuple[str, dict]] = []
    order: list[str] = []
    monkeypatch.setattr(runner, "_run_unprivileged", lambda op: order.append(" ".join(op.argv)))
    monkeypatch.setattr(runner, "_run_privileged_script", lambda ops: order.append("script"))

    def _accept(question: str, **kwargs) -> bool:
        asked.append((question, kwargs))
        return True

    runner.apply_plan(_ordered_plan(), confirm=_accept)

    assert asked == [("Apply 1 privileged operation(s) via one sudo script?", {"err": True})]
    assert order == ["prep", "script", "after"]


def test_yes_with_passing_sudo_n_runs_script_and_persists(monkeypatch) -> None:
    """--yes with passwordless sudo pipes the script to ``sudo bash -s`` via stdin."""
    recorder = _Recorder(sudo_n_ok=True)
    monkeypatch.setattr(runner.subprocess, "run", recorder)
    rendered = "#!/usr/bin/env bash\nset -euo pipefail\nsysctl --system\n"
    monkeypatch.setattr(runner, "render_script", lambda ops: rendered)

    priv = _FakeAction("sysctl", needs_root=True, ops=[RunCommand(argv=["sysctl", "--system"], needs_root=True)])
    cfg = _FakeConfigWrite()
    plan = SetupPlan(actions=[priv, cfg])

    runner.apply_plan(plan, assume_yes=True)

    # Precheck first, then exactly one sudo bash -s piped via stdin.
    assert recorder.calls[0] == ["sudo", "-n", "true"]
    bash_calls = [c for c in recorder.sudo_calls if c[:3] == ["sudo", "bash", "-s"]]
    assert bash_calls == [["sudo", "bash", "-s"]]
    stdin_kwargs = recorder.kwargs_for(["sudo", "bash", "-s"])
    assert stdin_kwargs.get("input") == rendered
    assert stdin_kwargs.get("text") is True
    assert cfg.applied == 1


def test_unprivileged_ops_run_without_sudo(monkeypatch) -> None:
    """A plan with only unprivileged ops issues no sudo and persists config last."""
    recorder = _Recorder()
    monkeypatch.setattr(runner.subprocess, "run", recorder)

    unpriv = _FakeAction(
        "cache-dirs",
        needs_root=False,
        ops=[RunCommand(argv=["mkdir", "-p", "/home/u/.cache"], needs_root=False)],
    )
    cfg = _FakeConfigWrite()
    plan = SetupPlan(actions=[unpriv, cfg])

    runner.apply_plan(plan, assume_yes=False)

    assert recorder.sudo_calls == []
    assert recorder.calls == [["mkdir", "-p", "/home/u/.cache"]]
    assert cfg.applied == 1


def test_unprivileged_writefile_writes_inline_with_backup(monkeypatch, tmp_path) -> None:
    """An unprivileged WriteFile op writes inline and backs up a pre-existing file."""
    recorder = _Recorder()
    monkeypatch.setattr(runner.subprocess, "run", recorder)

    target = tmp_path / "user.conf"
    target.write_text("old\n", encoding="utf-8")
    write_op = WriteFile(path=str(target), content="new", needs_root=False, backup=True)
    action = _FakeAction("git-global-config", needs_root=False, ops=[write_op])
    plan = SetupPlan(actions=[action])

    runner.apply_plan(plan, assume_yes=False)

    assert target.read_text(encoding="utf-8") == "new\n"
    assert (tmp_path / "user.conf.bak").read_text(encoding="utf-8") == "old\n"
    assert recorder.sudo_calls == []


def test_no_privileged_ops_skips_confirm(monkeypatch) -> None:
    """With no privileged ops, no confirm is asked and no sudo precheck runs."""
    recorder = _Recorder()
    monkeypatch.setattr(runner.subprocess, "run", recorder)

    def _fail_confirm(*_a, **_k):
        raise AssertionError("confirm must not be called when no privileged ops exist")

    unpriv = _FakeAction(
        "cache-dirs",
        needs_root=False,
        ops=[RunCommand(argv=["mkdir", "-p", "/home/u/.cache"], needs_root=False)],
    )
    plan = SetupPlan(actions=[unpriv])

    runner.apply_plan(plan, assume_yes=True, confirm=_fail_confirm)
    runner.apply_plan(plan, confirm=_fail_confirm)

    assert recorder.sudo_calls == []


# ---------------------------------------------------------------------------
# Failure-surfacing for buildtools provisioning
#
# A failed or partial install must NOT leave a dead ``[build] buildtools_dir``
# in the global config. Two failure modes:
#   (a) ``install-buildtools`` exits non-zero  -> the runner's ``check=True``
#       raises, aborting the plan before the persist action's ``apply()`` runs.
#   (b) ``install-buildtools`` exits 0 but the toolchain is still undetectable
#       -> the persist action re-checks ``detect_buildtools`` and writes nothing.
# ---------------------------------------------------------------------------


def _install_argv() -> list[str]:
    """The argv the install action runs, naming buildtools-extended via the script."""
    return ["/ws/openembedded-core/scripts/install-buildtools", "-d", "/opt/bakar/buildtools"]


def test_failed_install_surfaces_and_leaves_buildtools_dir_unset(monkeypatch) -> None:
    """A non-zero install exit is reported (naming buildtools) and never persists the dir."""
    install_argv = _install_argv()

    def _run(argv, *_a, **_k):
        if argv == install_argv:
            raise subprocess.CalledProcessError(returncode=1, cmd=argv)

        class _Result:
            returncode = 0

        return _Result()

    monkeypatch.setattr(runner.subprocess, "run", _run)

    persisted: list[tuple[str, str, Path | None]] = []
    monkeypatch.setattr(
        "bakar.setup.actions.tools.set_setting",
        lambda key, value, path=None: persisted.append((key, value, path)),
    )
    # Even if the guard were reached, detection reports absent.
    monkeypatch.setattr(
        "bakar.setup.actions.tools.detect_buildtools",
        lambda: BuildtoolsToolchain(present=False, detail="absent"),
    )

    install = BuildtoolsInstallAction(
        install_buildtools=install_argv[0],
        install_dir=Path(install_argv[2]),
    )
    persist = BuildtoolsConfigPersistAction(install_dir=Path(install_argv[2]))
    plan = SetupPlan(actions=[install, persist])

    buffer = io.StringIO()
    with pytest.raises(runner.SetupApplyError) as excinfo:
        runner.apply_plan(plan, assume_yes=True, console=Console(file=buffer, width=40))

    # The failure names the buildtools-extended installer, so the user sees what broke.
    assert buffer.getvalue() == (
        f"Setup failed at command `{' '.join(install_argv)}`: exit status 1. The steps before it stay applied.\n"
    )
    assert isinstance(excinfo.value.__cause__, subprocess.CalledProcessError)
    # The plan aborted before persistence: no dead config path recorded.
    assert persisted == []


def test_install_exit_zero_but_still_absent_persists_nothing(monkeypatch, tmp_path) -> None:
    """An install that exits 0 yet drops no env-setup script raises and writes no config."""
    empty_dir = tmp_path / "buildtools"
    empty_dir.mkdir()  # exists but carries no environment-setup-* script
    install_argv = ["/ws/openembedded-core/scripts/install-buildtools", "-d", str(empty_dir)]
    recorder = _Recorder()
    monkeypatch.setattr(runner.subprocess, "run", recorder)

    persisted: list[tuple[str, str, Path | None]] = []
    monkeypatch.setattr(
        "bakar.setup.actions.tools.set_setting",
        lambda key, value, path=None: persisted.append((key, value, path)),
    )

    install = BuildtoolsInstallAction(install_buildtools=install_argv[0], install_dir=empty_dir)
    persist = BuildtoolsConfigPersistAction(install_dir=empty_dir)
    plan = SetupPlan(actions=[install, persist])

    buffer = io.StringIO()
    with pytest.raises(runner.SetupApplyError, match="buildtools-extended"):
        runner.apply_plan(plan, assume_yes=True, console=Console(file=buffer, width=40))

    assert "buildtools-extended install left no" in buffer.getvalue()
    assert buffer.getvalue().count("\n") == 1

    # The install op ran, but the persist guard found no env-setup script and
    # raised to surface the still-missing toolchain - never recording a dead path.
    assert recorder.calls == [install_argv]
    assert persisted == []


def test_install_succeeds_persists_buildtools_dir(monkeypatch, tmp_path) -> None:
    """A successful install (env-setup script present) persists the dir to the global config.

    Regression guard: the persist guard must probe ``install_dir`` directly. The
    env/config-driven ``detect_buildtools`` cannot see a freshly installed dir at
    apply time (env var unset, the config key is what we are about to write, and
    the install ran in a child process), so guarding on it silently skipped every
    real install.
    """
    install_dir = tmp_path / "buildtools"
    install_dir.mkdir()
    (install_dir / "environment-setup-x86_64-pokysdk-linux").write_text("# env\n")
    install_argv = ["/ws/openembedded-core/scripts/install-buildtools", "-d", str(install_dir)]
    recorder = _Recorder()
    monkeypatch.setattr(runner.subprocess, "run", recorder)

    persisted: list[tuple[str, str, Path | None]] = []
    monkeypatch.setattr(
        "bakar.setup.actions.tools.set_setting",
        lambda key, value, path=None: persisted.append((key, value, path)),
    )

    install = BuildtoolsInstallAction(install_buildtools=install_argv[0], install_dir=install_dir)
    persist = BuildtoolsConfigPersistAction(install_dir=install_dir)
    plan = SetupPlan(actions=[install, persist])

    runner.apply_plan(plan, assume_yes=True)

    # The dir is persisted to the user-global config (path=None) - the round-trip
    # the old env/config-driven guard silently skipped.
    assert recorder.calls == [install_argv]
    assert persisted == [("build.buildtools_dir", str(install_dir), None)]


def _ordered_plan() -> SetupPlan:
    early = RunCommand(argv=["prep"], needs_root=False, before_privileged=True)
    late = RunCommand(argv=["after"], needs_root=False)
    priv = RunCommand(argv=["enable-units"], needs_root=True)
    return SetupPlan(actions=[_FakeAction("tier", needs_root=False, ops=[early, priv, late])])


def test_before_privileged_op_runs_ahead_of_the_script_and_once(monkeypatch) -> None:
    order: list[str] = []
    monkeypatch.setattr(runner, "_run_unprivileged", lambda op: order.append(" ".join(op.argv)))
    monkeypatch.setattr(runner, "_run_privileged_script", lambda ops: order.append("script"))

    runner.apply_plan(_ordered_plan(), confirmed=True)

    assert order == ["prep", "script", "after"]


def test_before_privileged_op_runs_once_without_a_privileged_op(monkeypatch) -> None:
    order: list[str] = []
    monkeypatch.setattr(runner, "_run_unprivileged", lambda op: order.append(" ".join(op.argv)))
    monkeypatch.setattr(runner, "_run_privileged_script", lambda ops: order.append("script"))
    early = RunCommand(argv=["prep"], needs_root=False, before_privileged=True)

    runner.apply_plan(SetupPlan(actions=[_FakeAction("tier", needs_root=False, ops=[early])]), confirmed=True)

    assert order == ["prep"]


def test_declined_plan_runs_no_before_privileged_op(monkeypatch) -> None:
    order: list[str] = []
    monkeypatch.setattr(runner, "_run_unprivileged", lambda op: order.append(" ".join(op.argv)))
    monkeypatch.setattr(runner, "_run_privileged_script", lambda ops: order.append("script"))

    runner.apply_plan(_ordered_plan(), assume_yes=False, confirm=lambda *a, **k: False)

    assert order == []


@pytest.mark.parametrize(
    "error",
    [
        (subprocess.CalledProcessError(returncode=3, cmd=["x"]), "exit status 3"),
        (FileNotFoundError(2, "No such file or directory", "prog"), "[Errno 2] No such file or directory: 'prog'"),
        (PermissionError(13, "Permission denied", "prog"), "[Errno 13] Permission denied: 'prog'"),
    ],
)
@pytest.mark.parametrize(
    "step",
    [
        (["prep"], "command `prep`", [["prep"]]),
        (["sudo", "bash", "-s"], "the privileged script", [["prep"], ["sudo", "bash", "-s"]]),
        (["after"], "command `after`", [["prep"], ["sudo", "bash", "-s"], ["after"]]),
    ],
)
def test_failed_step_is_one_line_and_ends_the_plan(monkeypatch, step, error) -> None:
    failing, named, ran = step
    failure, reason = error
    calls: list[list[str]] = []

    def _run(argv, *_a, **_k):
        calls.append(list(argv))
        if argv == failing:
            raise failure

    monkeypatch.setattr(runner.subprocess, "run", _run)
    cfg = _FakeConfigWrite()
    plan = _ordered_plan()
    plan.actions.append(cfg)
    buffer = io.StringIO()

    with pytest.raises(runner.SetupApplyError) as excinfo:
        runner.apply_plan(plan, confirmed=True, console=Console(file=buffer, width=40))

    message = f"Setup failed at {named}: {reason}. The steps before it stay applied."
    # Only a script that ran and exited nonzero can be half applied.
    if named == "the privileged script" and isinstance(failure, subprocess.CalledProcessError):
        message += " Part of the script may already be applied."
    assert buffer.getvalue() == f"{message}\n"
    assert excinfo.value.__cause__ is failure
    assert calls == ran
    assert cfg.applied == 0


def test_failed_file_write_names_the_file_without_markup(tmp_path) -> None:
    target = tmp_path / "[red]x" / "user.conf"  # the parent does not exist
    write_op = WriteFile(path=str(target), content="new", needs_root=False, backup=False)
    later = _FakeConfigWrite()
    plan = SetupPlan(actions=[_FakeAction("conf", needs_root=False, ops=[write_op]), later])
    buffer = io.StringIO()

    with pytest.raises(runner.SetupApplyError):
        runner.apply_plan(plan, console=Console(file=buffer, width=40))

    assert buffer.getvalue().startswith(f"Setup failed at file {target}: [Errno 2]")
    assert buffer.getvalue().count("\n") == 1
    assert later.applied == 0


@pytest.mark.parametrize("failure", [RuntimeError("boom"), OSError("boom"), ValueError("boom")])
def test_failed_config_write_stops_the_later_ones(failure) -> None:
    class _Failing(_FakeConfigWrite):
        def apply(self, path=None) -> None:
            raise failure

    later = _FakeConfigWrite()
    buffer = io.StringIO()

    with pytest.raises(runner.SetupApplyError) as excinfo:
        runner.apply_plan(SetupPlan(actions=[_Failing(), later]), console=Console(file=buffer, width=400))

    assert buffer.getvalue() == "Setup failed at host-config-persist: boom. The steps before it stay applied.\n"
    assert excinfo.value.__cause__ is failure
    assert later.applied == 0


def test_setup_apply_error_from_a_step_passes_unchanged() -> None:
    error = runner.SetupApplyError("already reported")

    class _Failing(_FakeConfigWrite):
        def apply(self, path=None) -> None:
            raise error

    buffer = io.StringIO()

    with pytest.raises(runner.SetupApplyError) as excinfo:
        runner.apply_plan(SetupPlan(actions=[_Failing()]), console=Console(file=buffer))

    assert excinfo.value is error
    assert buffer.getvalue() == ""


@pytest.mark.parametrize("failure", [FileNotFoundError(2, "sudo"), PermissionError(13, "sudo")])
def test_yes_without_a_startable_sudo_reports_no_passwordless_sudo(monkeypatch, failure) -> None:
    def _run(*_a, **_k):
        raise failure

    monkeypatch.setattr(runner.subprocess, "run", _run)
    buffer = io.StringIO()

    with pytest.raises(runner.SetupApplyError, match="passwordless sudo unavailable"):
        runner.apply_plan(_declinable_plan(), assume_yes=True, console=Console(file=buffer, width=400))

    assert buffer.getvalue().startswith("Passwordless sudo unavailable:")


def _declinable_plan() -> SetupPlan:
    op = RunCommand(argv=["sysctl", "--system"], needs_root=True)
    return SetupPlan(actions=[_FakeAction("sysctl", needs_root=True, ops=[op])])


def test_declined_plan_without_console_leaves_stdout_empty(monkeypatch, capsys) -> None:
    """Stdout is reserved for payloads: both the prompt and the message go to stderr."""
    monkeypatch.setattr(runner.subprocess, "run", _Recorder())
    monkeypatch.setattr("sys.stdin", io.StringIO("n\n"))

    runner.apply_plan(_declinable_plan(), confirm=typer.confirm)

    captured = capsys.readouterr()
    assert "Declined - no changes made." in captured.err
    assert "privileged operation(s)" in captured.err
    assert captured.out.strip() == ""


def test_declined_plan_uses_the_caller_console(monkeypatch, capsys) -> None:
    buffer = io.StringIO()

    runner.apply_plan(_declinable_plan(), confirm=lambda *a, **k: False, console=Console(file=buffer))

    assert "Declined - no changes made." in buffer.getvalue()
    assert capsys.readouterr().err == ""
