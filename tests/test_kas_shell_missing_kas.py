"""A missing ``kas`` is a recorded prerequisite failure, and a failed dump keeps its target."""

from __future__ import annotations

import errno
import threading
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from bakar import cli
from bakar.commands import dump as dump_module
from bakar.observability import RunLogger
from bakar.steps import kas_env, kas_pty, kas_shell
from bakar.steps.build_ui import BuildUIState
from bakar.steps.kas_build import KasBuildContext

if TYPE_CHECKING:
    from collections.abc import Callable


class _Log:
    """Records the step events a kas launch logs."""

    def __init__(self, run_dir: Path) -> None:
        self.run_dir = run_dir
        self.eventlog_path = run_dir / "events"
        self.failed: list[tuple[str, str, str]] = []

    def step_start(self, step: str, **_fields: Any) -> None:
        pass

    def step_ok(self, step: str, **_fields: Any) -> None:
        pass

    def step_fail(self, step: str, reason: str = "", **fields: Any) -> None:
        self.failed.append((step, reason, str(fields.get("error", ""))))

    def warn(self, _message: str) -> None:
        pass


@pytest.fixture
def ctx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A launch context whose PATH holds no ``kas``; the gates before the spawn pass."""
    empty = tmp_path / "bin"
    empty.mkdir()
    monkeypatch.setattr(kas_env, "_build_env", lambda _cfg, **_kw: {"PATH": str(empty)})
    monkeypatch.setattr(kas_shell, "_kas_arg_for_step", lambda *_a: "kas.yml")
    monkeypatch.setattr(kas_shell, "cache_mount_refusal", lambda _cfg: None)
    monkeypatch.setattr(kas_shell, "clear_stale_bitbake_locks", lambda _cfg: SimpleNamespace(removed=[], refusal=None))
    monkeypatch.setattr(kas_shell, "lock_owner_marker", lambda _cfg, _log: nullcontext())
    cfg: Any = SimpleNamespace(bsp_root=tmp_path, workspace=tmp_path)
    log: Any = _Log(tmp_path)
    return KasBuildContext(cfg, log, tmp_path / "kas.yml", tmp_path / "overlay.yml")


def _subcommand(context: Any, target: Path | None = None) -> int:
    invocation = kas_shell.KasSubcommand(subcommand="dump", extra_args=[], step="s", capture_to=target)
    return kas_shell.run_kas_subcommand(context, invocation)


_LAUNCHERS: dict[str, tuple[str, Callable[[Any, Path], object]]] = {
    "shell": ("kas_shell", lambda context, _tmp: kas_shell.run_shell(context, [])),
    "capture": (
        "s",
        lambda context, tmp: kas_shell.run_shell_capture(
            context, "true", kas_shell.ShellCapture(stdout_path=tmp / "out", step="s")
        ),
    ),
    "subcommand": ("s", lambda context, _tmp: _subcommand(context)),
}


@pytest.mark.parametrize("launcher", _LAUNCHERS)
def test_missing_kas_fails_the_step_once(ctx: Any, tmp_path: Path, launcher: str) -> None:
    step, launch = _LAUNCHERS[launcher]

    with pytest.raises(kas_env.KasMissingError) as raised:
        launch(ctx, tmp_path)

    assert ctx.log.failed == [(step, "host-prerequisite", str(raised.value))]
    assert "kas not found" in str(raised.value)


def test_capture_leaves_the_step_to_its_caller(ctx: Any, tmp_path: Path) -> None:
    capture = kas_shell.ShellCapture(stdout_path=tmp_path / "out", step="s", emit_events=False)

    with pytest.raises(kas_env.KasMissingError):
        kas_shell.run_shell_capture(ctx, "true", capture)

    assert ctx.log.failed == []


def test_missing_working_directory_is_not_a_missing_kas(ctx: Any, tmp_path: Path) -> None:
    ctx.cfg.bsp_root = tmp_path / "gone"

    with pytest.raises(FileNotFoundError) as raised:
        kas_shell.run_shell(ctx, [])

    assert not isinstance(raised.value, kas_env.KasMissingError)


def test_pty_launch_raises_the_prerequisite_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def popen(*_a: Any, **_kw: Any) -> None:
        raise FileNotFoundError(errno.ENOENT, "No such file or directory", "kas")

    monkeypatch.setattr(kas_env, "_build_env", lambda _cfg, **_kw: {})
    monkeypatch.setattr(kas_pty.subprocess, "Popen", popen)
    cfg: Any = SimpleNamespace(bsp_root=tmp_path, workspace=tmp_path, scope=False)
    stop_event = threading.Event()

    with RunLogger(runs_dir=tmp_path / "runs") as log:
        launch = kas_pty._PtyCtx(
            cmd=["kas"], cfg=cfg, log=log, ui=BuildUIState(start_monotonic=1.0), stop_event=stop_event
        )
        try:
            with pytest.raises(kas_env.KasMissingError):
                kas_pty._run_pty_with_ui(launch)
        finally:
            stop_event.set()


def test_main_prints_missing_kas_without_a_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def app(**_kw: Any) -> None:
        raise kas_env.KasMissingError

    monkeypatch.setattr(cli, "app", app)

    assert cli.main() == 1
    assert "Error: kas not found" in capsys.readouterr().err


def _fake_kas(monkeypatch: pytest.MonkeyPatch, rc: int, output: bytes) -> None:
    def run(_cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        kwargs["stdout"].write(output)
        return SimpleNamespace(returncode=rc)

    monkeypatch.setattr(kas_shell.subprocess, "run", run)


@pytest.mark.parametrize(("rc", "kept"), [(1, b"old"), (0, b"new")])
def test_dump_replaces_the_target_only_on_success(
    ctx: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rc: int, kept: bytes
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    target = out / "resolved.yml"
    target.write_bytes(b"old")
    target.chmod(0o640)
    _fake_kas(monkeypatch, rc, b"new")

    assert _subcommand(ctx, target) == rc

    assert target.read_bytes() == kept
    assert target.stat().st_mode & 0o777 == 0o640
    assert list(out.iterdir()) == [target]


def test_dump_writes_through_a_symlink(ctx: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = tmp_path / "real.yml"
    real.write_bytes(b"old")
    link = tmp_path / "link.yml"
    link.symlink_to(real)
    _fake_kas(monkeypatch, 0, b"new")

    _subcommand(ctx, link)

    assert link.is_symlink()
    assert real.read_bytes() == b"new"


def test_dump_writes_a_non_regular_target_directly(ctx: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def run(_cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        seen.append(kwargs["stdout"].name)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(kas_shell.subprocess, "run", run)

    _subcommand(ctx, Path("/dev/null"))

    assert seen == ["/dev/null"]


def test_dump_to_a_directory_is_an_error_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = SimpleNamespace(cfg=SimpleNamespace(kas_yaml=None), overlay_source=None, extra_overlays=[])
    monkeypatch.setattr(dump_module, "resolve_query_target", lambda *_a: target)

    def run(*_a: Any) -> int:
        raise IsADirectoryError(errno.EISDIR, "Is a directory", str(tmp_path))

    monkeypatch.setattr(kas_shell, "run_kas_subcommand", run)

    with pytest.raises(dump_module.typer.Exit) as raised:
        dump_module.dump(output=tmp_path)

    assert raised.value.exit_code == 2
    assert "Is a directory" in capsys.readouterr().err
