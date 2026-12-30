"""The kas_build step_fail carries the captured error line (task 3.1).

``_build_fail_error`` decides when the line is attached; ``run_build`` and
``run_shell_live`` pass it as ``error=`` and leave the key out when absent.
"""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING, Any

import pytest

from bakar import launch_record, lock_gate
from bakar.config import BuildConfig
from bakar.kas_errors import KasConfigError
from bakar.observability import RunLogger
from bakar.steps import kas_build, kas_env, kas_pty, kas_shell
from bakar.steps.kas_build import KasBuildContext, _PtyOutcome
from bakar.steps.kas_pty import _build_fail_error

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_ERROR_LINE = "ERROR: Nothing PROVIDES 'does-not-exist'"


def _make_cfg(workspace: Path) -> BuildConfig:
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


def _ctx(tmp_path: Path, log: RunLogger, cfg: BuildConfig | None = None) -> KasBuildContext:
    cfg = cfg or _make_cfg(tmp_path)
    cfg.bsp_root.mkdir(parents=True, exist_ok=True)
    kas_yaml = cfg.bsp_root / "build.yml"
    kas_yaml.write_text("header:\n  version: 14\nmachine: qemux86-64\n", encoding="utf-8")
    overlay = cfg.bsp_root / "overlay.yml"
    overlay.write_text("header:\n  version: 14\n", encoding="utf-8")
    return KasBuildContext(cfg=cfg, log=log, kas_yaml=kas_yaml, overlay_source=overlay)


def _step_fails(events_path: Path, step: str = "kas_build") -> list[dict]:
    records = [json.loads(ln) for ln in events_path.read_text().splitlines() if ln]
    return [e for e in records if e.get("event") == "step_fail" and e.get("step") == step]


@pytest.mark.unit
def test_build_fail_error_matrix() -> None:
    assert _build_fail_error(2, None, _ERROR_LINE) == _ERROR_LINE
    assert _build_fail_error(2, [], _ERROR_LINE) == _ERROR_LINE
    assert _build_fail_error(2, None, None) is None
    assert _build_fail_error(2, None, "") is None
    assert _build_fail_error(-2, ["u-boot:do_compile"], _ERROR_LINE) is None
    assert _build_fail_error(None, None, _ERROR_LINE) is None
    # Death by signal (an OOM kill is -9) keeps exit_code=-9 as the reason.
    assert _build_fail_error(-9, None, _ERROR_LINE) is None


def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, line: str | None, outcome: _PtyOutcome) -> list[dict]:
    def _fake_pty(pty_ctx: object) -> _PtyOutcome:
        if line is not None:
            # Value comes from a helper or capture typed `object`.
            pty_ctx.ui.process_line(line)  # ty: ignore[missing-attribute]
        return outcome

    monkeypatch.setattr(kas_build, "_run_pty_with_ui", _fake_pty)
    with RunLogger(runs_dir=tmp_path / "runs") as log:
        kas_build.run_build(_ctx(tmp_path, log))
        events_path = log.events_path
    return _step_fails(events_path)


@pytest.mark.unit
def test_run_build_records_error_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fails = _run(tmp_path, monkeypatch, line=_ERROR_LINE, outcome=_PtyOutcome(rc=2))
    assert len(fails) == 1
    assert fails[0]["reason"] == "exit_code=2"
    assert fails[0]["error"] == _ERROR_LINE


@pytest.mark.unit
def test_run_build_without_error_line_omits_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fails = _run(tmp_path, monkeypatch, line=None, outcome=_PtyOutcome(rc=2))
    assert len(fails) == 1
    assert fails[0]["reason"] == "exit_code=2"
    assert "error" not in fails[0]


@pytest.mark.unit
def test_run_build_stall_keeps_stall_reason_and_no_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fails = _run(
        tmp_path,
        monkeypatch,
        line=_ERROR_LINE,
        outcome=_PtyOutcome(rc=-2, stall_tasks=["u-boot:do_compile"]),
    )
    assert len(fails) == 1
    assert fails[0]["reason"] == "stall-timeout: u-boot:do_compile"
    assert "error" not in fails[0]


@pytest.mark.unit
def test_run_build_zero_exit_writes_no_step_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _run(tmp_path, monkeypatch, line=_ERROR_LINE, outcome=_PtyOutcome(rc=0)) == []


@pytest.mark.unit
def test_run_build_through_real_pty_pump_records_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Drive the real _run_pty_with_ui so the streaming seam itself is covered."""
    monkeypatch.setattr(launch_record, "write_pid", lambda run_dir, pgid: None)
    monkeypatch.setattr(launch_record, "remove_pid", lambda run_dir: None)
    monkeypatch.setattr(kas_build.build_stop, "check_unclean_stop", lambda *a, **kw: None)
    monkeypatch.setattr(kas_build, "clear_stale_bitbake_locks", lambda cfg: lock_gate.LockClearOutcome(removed=[]))
    monkeypatch.setattr(kas_shell, "cache_mount_refusal", lambda cfg, **_kw: None)
    monkeypatch.setattr(kas_env, "_build_env", lambda cfg, **_kw: {})

    class _FakeProc:
        pid = 424242

        def wait(self, timeout: float | None = None) -> int:
            return 2

        def poll(self) -> int:
            return 2

    def _fake_popen(*_args: Any, **kw: Any) -> _FakeProc:
        os.write(kw["stdout"], b"ERROR: boom\r\n")
        return _FakeProc()

    monkeypatch.setattr(kas_pty.subprocess, "Popen", _fake_popen)

    with RunLogger(runs_dir=tmp_path / "runs") as log:
        rc = kas_build.run_build(_ctx(tmp_path, log))
        events_path = log.events_path

    assert rc == 2
    fails = _step_fails(events_path)
    assert len(fails) == 1
    assert fails[0]["reason"] == "exit_code=2"
    assert fails[0]["error"] == "ERROR: boom"


@pytest.mark.unit
def test_run_shell_live_through_real_pty_pump_records_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The live-shell fallback step_fail carries the captured line the same way."""
    monkeypatch.setattr(launch_record, "write_pid", lambda run_dir, pgid: None)
    monkeypatch.setattr(launch_record, "remove_pid", lambda run_dir: None)
    monkeypatch.setattr(kas_build.build_stop, "check_unclean_stop", lambda *a, **kw: None)
    monkeypatch.setattr(kas_build, "clear_stale_bitbake_locks", lambda cfg: lock_gate.LockClearOutcome(removed=[]))
    monkeypatch.setattr(kas_shell, "cache_mount_refusal", lambda cfg, **_kw: None)
    monkeypatch.setattr(kas_env, "_build_env", lambda cfg, **_kw: {})

    class _FakeProc:
        pid = 424243

        def wait(self, timeout: float | None = None) -> int:
            return 3

        def poll(self) -> int:
            return 3

    def _fake_popen(*_args: Any, **kw: Any) -> _FakeProc:
        os.write(kw["stdout"], b"ERROR: shell boom\r\n")
        return _FakeProc()

    monkeypatch.setattr(kas_pty.subprocess, "Popen", _fake_popen)

    with RunLogger(runs_dir=tmp_path / "runs") as log:
        rc = kas_build.run_shell_live(_ctx(tmp_path, log), "bitbake -e")
        events_path = log.events_path

    assert rc == 3
    fails = _step_fails(events_path, step="kas_shell_live")
    assert len(fails) == 1
    assert fails[0]["reason"] == "exit_code=3"
    assert fails[0]["error"] == "ERROR: shell boom"


def _raising_pty(exc: Exception):
    def _raise(pty_ctx: object) -> _PtyOutcome:
        raise exc

    return _raise


def _all_step_fails(events_path: Path) -> list[dict]:
    records = [json.loads(ln) for ln in events_path.read_text().splitlines() if ln]
    return [e for e in records if e.get("event") == "step_fail"]


_MISSING_BIN = "host build requires the bundled bitbake bin directory ... does not exist: /w/bitbake/bin"


@pytest.mark.unit
def test_run_build_records_host_prerequisite_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exc = kas_env.BitbakeBinMissingError(_MISSING_BIN)
    monkeypatch.setattr(kas_build, "_run_pty_with_ui", _raising_pty(exc))
    with RunLogger(runs_dir=tmp_path / "runs") as log:
        with pytest.raises(kas_env.BitbakeBinMissingError) as raised:
            kas_build.run_build(_ctx(tmp_path, log))
        events_path = log.events_path
    assert raised.value is exc
    fails = _all_step_fails(events_path)
    assert len(fails) == 1
    assert fails[0]["step"] == "kas_build"
    assert fails[0]["reason"] == "host-prerequisite"
    assert fails[0]["exit_code"] == 1
    assert "/w/bitbake/bin" in fails[0]["error"]
    assert not any(f["reason"] == "wrapper-crash" for f in fails)


@pytest.mark.unit
@pytest.mark.parametrize(
    "exc",
    [
        kas_env.BuildtoolsMissingError("no buildtools"),
        kas_shell.hashserv.NetworkStateDirError("bad state dir"),
        kas_shell.ReleaseRoutingError("bad routing"),
    ],
)
def test_run_build_records_each_host_prerequisite_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: Exception
) -> None:
    monkeypatch.setattr(kas_build, "_run_pty_with_ui", _raising_pty(exc))
    with RunLogger(runs_dir=tmp_path / "runs") as log:
        with pytest.raises(type(exc)):
            kas_build.run_build(_ctx(tmp_path, log))
        events_path = log.events_path
    fails = _all_step_fails(events_path)
    assert [f["reason"] for f in fails] == ["host-prerequisite"]
    assert fails[0]["error"] == str(exc)


@pytest.mark.unit
def test_run_build_pty_runtime_error_still_wrapper_crash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kas_build, "_run_pty_with_ui", _raising_pty(RuntimeError("pty broke")))
    with RunLogger(runs_dir=tmp_path / "runs") as log:
        with pytest.raises(RuntimeError, match="pty broke"):
            kas_build.run_build(_ctx(tmp_path, log))
        events_path = log.events_path
    fails = _all_step_fails(events_path)
    assert [f["reason"] for f in fails] == ["wrapper-crash"]


@pytest.mark.unit
def test_run_shell_live_records_host_prerequisite_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exc = kas_env.BitbakeBinMissingError(_MISSING_BIN)
    monkeypatch.setattr(kas_build, "_run_pty_with_ui", _raising_pty(exc))
    with RunLogger(runs_dir=tmp_path / "runs") as log:
        with pytest.raises(kas_env.BitbakeBinMissingError):
            kas_build.run_shell_live(_ctx(tmp_path, log), "bitbake -e")
        events_path = log.events_path
    fails = _all_step_fails(events_path)
    assert len(fails) == 1
    assert fails[0]["step"] == "kas_shell_live"
    assert fails[0]["reason"] == "host-prerequisite"
    assert "/w/bitbake/bin" in fails[0]["error"]


@pytest.mark.unit
def test_run_shell_live_pty_runtime_error_still_wrapper_crash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kas_build, "_run_pty_with_ui", _raising_pty(RuntimeError("pty broke")))
    with RunLogger(runs_dir=tmp_path / "runs") as log:
        with pytest.raises(RuntimeError, match="pty broke"):
            kas_build.run_shell_live(_ctx(tmp_path, log), "bitbake -e")
        events_path = log.events_path
    assert [f["reason"] for f in _all_step_fails(events_path)] == ["wrapper-crash"]


def _capture(tmp_path: Path, ctx: KasBuildContext, *, emit: bool = True) -> int:
    capture = kas_shell.ShellCapture(stdout_path=tmp_path / "out.log", step="my_capture", emit_events=emit)
    return kas_shell.run_shell_capture(ctx, "true", capture)


# Each launcher with the step it must fail.
_LAUNCHERS: dict[str, tuple[str, Callable[[Path, KasBuildContext], int]]] = {
    "run_build": ("kas_build", lambda _tmp, ctx: kas_build.run_build(ctx)),
    "run_shell_live": ("kas_shell_live", lambda _tmp, ctx: kas_build.run_shell_live(ctx, "true")),
    "run_shell": ("kas_shell", lambda _tmp, ctx: kas_shell.run_shell(ctx, [], "true")),
    "run_shell_capture": ("my_capture", _capture),
    "run_kas_subcommand": (
        "my_subcommand",
        lambda _tmp, ctx: kas_shell.run_kas_subcommand(
            ctx, kas_shell.KasSubcommand(subcommand="dump", extra_args=[], step="my_subcommand")
        ),
    ),
}


def _open_the_gates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kas_build.build_stop, "check_unclean_stop", lambda *a, **kw: None)
    # run_build and run_shell_live look the gate up in kas_build, the other launchers in kas_shell.
    for module in (kas_build, kas_shell):
        monkeypatch.setattr(module, "clear_stale_bitbake_locks", lambda cfg: lock_gate.LockClearOutcome(removed=[]))
    monkeypatch.setattr(kas_shell, "cache_mount_refusal", lambda cfg, **_kw: None)


def _raise(exc: Exception) -> Callable[..., Any]:
    def _raiser(*_args: Any, **_kwargs: Any) -> Any:
        raise exc

    return _raiser


def _launch_raising(tmp_path: Path, call: Callable[[Path, KasBuildContext], int], exc: Exception) -> list[dict]:
    with RunLogger(runs_dir=tmp_path / "runs") as log:
        with pytest.raises(type(exc)) as raised:
            call(tmp_path, _ctx(tmp_path, log))
        events_path = log.events_path
    assert raised.value is exc
    return _all_step_fails(events_path)


@pytest.mark.unit
@pytest.mark.parametrize("name", _LAUNCHERS)
def test_kas_config_error_fails_the_launcher_step_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    step, call = _LAUNCHERS[name]
    exc = KasConfigError("kas dump failed (exit 2):\nERROR - broken", summary="kas dump failed (exit 2)")
    _open_the_gates(monkeypatch)
    monkeypatch.setattr(kas_shell.step_yaml, "_build_kas_arg", _raise(exc))
    fails = _launch_raising(tmp_path, call, exc)
    assert [(f["step"], f["reason"], f["exit_code"], f["error"]) for f in fails] == [
        (step, "kas-config", 1, "kas dump failed (exit 2)")
    ]


@pytest.mark.unit
def test_kas_config_error_records_nothing_when_the_caller_owns_the_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exc = KasConfigError("broken")
    _open_the_gates(monkeypatch)
    monkeypatch.setattr(kas_shell.step_yaml, "_build_kas_arg", _raise(exc))
    assert _launch_raising(tmp_path, lambda tmp, ctx: _capture(tmp, ctx, emit=False), exc) == []


@pytest.mark.unit
@pytest.mark.parametrize("name", _LAUNCHERS)
def test_other_runtime_error_is_not_recorded_as_kas_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    exc = RuntimeError("something else")
    _open_the_gates(monkeypatch)
    monkeypatch.setattr(kas_shell.step_yaml, "_build_kas_arg", _raise(exc))
    fails = _launch_raising(tmp_path, _LAUNCHERS[name][1], exc)
    assert not any(f["reason"] == "kas-config" for f in fails)


_UNRECORDED = ("run_shell", "run_shell_capture", "run_kas_subcommand")


@pytest.mark.unit
@pytest.mark.parametrize("name", _UNRECORDED)
def test_kas_config_stage_records_buildtools_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    step, call = _LAUNCHERS[name]
    exc = kas_env.BuildtoolsMissingError("no buildtools")
    _open_the_gates(monkeypatch)
    monkeypatch.setattr(kas_shell.step_yaml, "_build_kas_arg", lambda *_a, **_kw: "kas.yml")
    monkeypatch.setattr(kas_env, "_build_env", _raise(exc))
    fails = _launch_raising(tmp_path, call, exc)
    assert [(f["step"], f["reason"], f["exit_code"], f["error"]) for f in fails] == [
        (step, "host-prerequisite", 1, "no buildtools")
    ]


@pytest.mark.unit
def test_kas_config_stage_buildtools_missing_without_events(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exc = kas_env.BuildtoolsMissingError("no buildtools")
    _open_the_gates(monkeypatch)
    monkeypatch.setattr(kas_shell.step_yaml, "_build_kas_arg", lambda *_a, **_kw: "kas.yml")
    monkeypatch.setattr(kas_env, "_build_env", _raise(exc))
    assert _launch_raising(tmp_path, lambda tmp, ctx: _capture(tmp, ctx, emit=False), exc) == []


@pytest.mark.unit
def test_failing_kas_dump_keeps_url_credential_out_of_the_run_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_kas = bin_dir / "kas"
    fake_kas.write_text("#!/bin/sh\necho 'fatal: https://user:s3cret@host/x.git' >&2\nexit 1\n", encoding="utf-8")
    fake_kas.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    kas_dir = tmp_path / "sources" / "meta-avocado" / "kas" / "machine"
    kas_dir.mkdir(parents=True)
    kas_yaml = kas_dir / "qemux86-64.yml"
    kas_yaml.write_text("header:\n  version: 16\n", encoding="utf-8")
    cfg = BuildConfig(
        workspace=tmp_path,
        bsp_family="generic",
        machine="generic",
        distro="generic",
        image="generic",
        manifest="",
        repo_url="",
        repo_branch="",
        kas_yaml_override=kas_yaml,
    )
    cfg.bsp_root.mkdir(parents=True, exist_ok=True)
    overlay = tmp_path / "overlay.yml"
    overlay.write_text("header:\n  version: 16\n", encoding="utf-8")

    with pytest.raises(KasConfigError), RunLogger(runs_dir=tmp_path / "runs") as log:
        ctx = KasBuildContext(cfg=cfg, log=log, kas_yaml=kas_yaml, overlay_source=overlay)
        _LAUNCHERS["run_kas_subcommand"][1](tmp_path, ctx)

    assert "s3cret" not in log.events_path.read_text()
    assert "@host/x.git" in log.console_path.read_text()
    assert not [p for p in log.run_dir.rglob("*") if p.is_file() and b"s3cret" in p.read_bytes()]
