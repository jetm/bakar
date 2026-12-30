"""Tests for the ``bakar stop`` command.

Each test sets up a tmp workspace with a ``.bakar.toml`` marker so
``_workspace_from_cwd`` finds the workspace, then monkeypatches
``build_stop.stop_build`` on the command module with a recording function
so no real build is signaled. The ``stop`` command resolves the BSP family
via ``_bsp_from_cwd``, which keys off cwd being inside ``workspace/nxp/`` -
so the fixture chdirs into ``<workspace>/nxp/`` and ``cfg.bsp_root`` is
``<workspace>/nxp``.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
from typing import TYPE_CHECKING, Any

import pytest

import bakar.commands.stop as stop_cmd
from bakar import run_discovery
from bakar.cli import app
from tests.conftest import make_build_config

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from typer.testing import CliRunner as _CliRunner

    type _Start = Callable[..., subprocess.Popen[bytes]]

pytestmark = pytest.mark.unit

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Strip ANSI SGR escapes so CLI-output assertions survive colored rendering."""
    return _ANSI_RE.sub("", text)


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A tmp workspace with a ``.bakar.toml`` marker; chdir into ``nxp/``.

    The marker file is what ``_workspace_from_cwd`` keys off first (walking up
    from cwd). Chdir-ing into the ``nxp/`` subdirectory makes ``_bsp_from_cwd``
    auto-detect the NXP family, so the resolved ``cfg.bsp_root`` points at
    ``<workspace>/nxp/``.
    """
    (tmp_path / ".bakar.toml").write_text("")
    (tmp_path / "nxp").mkdir()
    (tmp_path / "nxp" / "build" / "runs" / "20260617-120000").mkdir(parents=True)
    monkeypatch.chdir(tmp_path / "nxp")
    return tmp_path


def test_stop_no_args(runner: _CliRunner, workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``stop`` with no args exits 0 and calls stop_build once with force=False."""
    calls: list[tuple[Path, bool]] = []

    def _rec(bsp_root: Path, cfg: object = None, *, force: bool = False, grace_seconds: float = 0) -> bool:
        calls.append((bsp_root, force))
        return True

    monkeypatch.setattr(stop_cmd.build_stop, "stop_build", _rec)

    result = runner.invoke(app, ["stop"])

    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert calls[0] == (workspace / "nxp", False)


def test_stop_force(runner: _CliRunner, workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``stop --force`` calls stop_build with force=True."""
    calls: list[tuple[Path, bool]] = []

    def _rec(bsp_root: Path, cfg: object = None, *, force: bool = False, grace_seconds: float = 0) -> bool:
        calls.append((bsp_root, force))
        return True

    monkeypatch.setattr(stop_cmd.build_stop, "stop_build", _rec)

    result = runner.invoke(app, ["stop", "--force"])

    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert calls[0] == (workspace / "nxp", True)


def test_stop_explicit_workspace(
    runner: _CliRunner,
    workspace: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``stop --workspace WS`` resolves the bsp_root from the flag, not cwd.

    Cwd sits outside any workspace; an NXP ``--manifest`` drives the family so
    ``_bsp_from_cwd`` is bypassed, and the resolved ``cfg.bsp_root`` must be
    derived from the explicit ``--workspace`` (``<workspace>/nxp``).
    """
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    calls: list[tuple[Path, bool]] = []

    def _rec(bsp_root: Path, cfg: object = None, *, force: bool = False, grace_seconds: float = 0) -> bool:
        calls.append((bsp_root, force))
        return True

    monkeypatch.setattr(stop_cmd.build_stop, "stop_build", _rec)

    result = runner.invoke(
        app,
        ["stop", "--workspace", str(workspace), "--manifest", "imx-6.6.52-2.2.2.xml"],
    )

    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert calls[0] == (workspace / "nxp", False)


def test_stop_byo_positional_yaml(
    runner: _CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``bakar stop my.yml`` resolves bsp_root from the YAML's dir (BYO/generic).

    A generic kas YAML (no NXP/TI markers) is dispatched via
    ``_dispatch_from_yaml`` -> ``generic``, and the workspace is the YAML's
    parent dir - cwd is irrelevant, so this runs from outside any workspace.
    """
    yaml = tmp_path / "kas-generic.yml"
    yaml.write_text("header:\n  version: 21\nmachine: qemux86-64\ndistro: nodistro\ntarget: core-image-minimal\n")
    (tmp_path / "build" / "runs" / "20260617-120000").mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    calls: list[tuple[Path, bool]] = []

    def _rec(bsp_root: Path, cfg: object = None, *, force: bool = False, grace_seconds: float = 0) -> bool:
        calls.append((bsp_root, force))
        return True

    monkeypatch.setattr(stop_cmd.build_stop, "stop_build", _rec)

    result = runner.invoke(app, ["stop", str(yaml)])

    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert calls[0] == (tmp_path, False)


def test_stop_yaml_and_manifest_conflict(
    runner: _CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Passing both a positional YAML and ``--manifest`` is rejected with exit 2."""
    yaml = tmp_path / "kas-generic.yml"
    yaml.write_text("header:\n  version: 21\nmachine: qemux86-64\n")

    calls: list[tuple[Path, bool]] = []
    monkeypatch.setattr(
        stop_cmd.build_stop,
        "stop_build",
        lambda bsp_root, cfg=None, *, force=False, grace_seconds=0: calls.append((bsp_root, force)),
    )

    result = runner.invoke(app, ["stop", str(yaml), "--manifest", "imx-6.6.52-2.2.2.xml"])

    assert result.exit_code == 2
    assert calls == []


def test_stop_returns_false_exits_nonzero(
    runner: _CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ``stop_build`` returns False (nothing to stop), the command exits 1."""
    yaml = tmp_path / "kas-generic.yml"
    yaml.write_text("header:\n  version: 21\nmachine: qemux86-64\ndistro: nodistro\ntarget: core-image-minimal\n")
    (tmp_path / "build" / "runs" / "20260617-120000").mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    monkeypatch.setattr(
        stop_cmd.build_stop, "stop_build", lambda bsp_root, cfg=None, *, force=False, grace_seconds=0: False
    )

    result = runner.invoke(app, ["stop", str(yaml)])

    assert result.exit_code == 1, result.output


def test_stop_returns_true_exits_zero(
    runner: _CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ``stop_build`` returns True (a build was signaled), the command exits 0."""
    yaml = tmp_path / "kas-generic.yml"
    yaml.write_text("header:\n  version: 21\nmachine: qemux86-64\ndistro: nodistro\ntarget: core-image-minimal\n")
    (tmp_path / "build" / "runs" / "20260617-120000").mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    monkeypatch.setattr(
        stop_cmd.build_stop, "stop_build", lambda bsp_root, cfg=None, *, force=False, grace_seconds=0: True
    )

    result = runner.invoke(app, ["stop", str(yaml)])

    assert result.exit_code == 0, result.output


def test_stop_force_returns_false_exits_nonzero(
    runner: _CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``stop --force`` still exits 1 when ``stop_build`` finds nothing to stop.

    ``--force`` skips the grace wait but does not manufacture a target: when no
    live/targetable build exists ``stop_build`` returns False and the command
    must still exit 1. Also proves ``force=True`` is threaded through to
    ``stop_build``.
    """
    yaml = tmp_path / "kas-generic.yml"
    yaml.write_text("header:\n  version: 21\nmachine: qemux86-64\ndistro: nodistro\ntarget: core-image-minimal\n")
    (tmp_path / "build" / "runs" / "20260617-120000").mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    calls: list[tuple[Path, bool]] = []

    def _rec(bsp_root: Path, cfg: object = None, *, force: bool = False, grace_seconds: float = 0) -> bool:
        calls.append((bsp_root, force))
        return False

    monkeypatch.setattr(stop_cmd.build_stop, "stop_build", _rec)

    result = runner.invoke(app, ["stop", "--force", str(yaml)])

    assert result.exit_code == 1, result.output
    assert calls == [(tmp_path, True)]


def test_stop_timeout_overrides_config_default(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``stop --timeout 45`` threads grace_seconds=45 to stop_build regardless of config."""
    calls: list[tuple[Path, bool, float]] = []

    def _rec(bsp_root: Path, cfg: object = None, *, force: bool = False, grace_seconds: float = 0) -> bool:
        calls.append((bsp_root, force, grace_seconds))
        return True

    monkeypatch.setattr(stop_cmd.build_stop, "stop_build", _rec)

    result = runner.invoke(app, ["stop", "--timeout", "45"])

    assert result.exit_code == 0, result.output
    assert calls == [(workspace / "nxp", False, 45.0)]


def test_stop_no_timeout_falls_back_to_config_stop_grace_seconds(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without ``--timeout``, grace_seconds comes from [build] stop_grace_seconds.

    The app callback writes ``_state._USER_CONFIG = _load_user_config_safe()``
    on every invocation, so monkeypatching the loader (not the module-level
    variable directly) is the only stable way to plant a fixed value before
    the CLI reaches the stop subcommand.
    """
    import bakar.commands._app as _state
    from bakar.user_config import UserConfig

    monkeypatch.setattr(_state, "_load_user_config_safe", lambda: UserConfig(stop_grace_seconds=30))

    calls: list[tuple[Path, bool, float]] = []

    def _rec(bsp_root: Path, cfg: object = None, *, force: bool = False, grace_seconds: float = 0) -> bool:
        calls.append((bsp_root, force, grace_seconds))
        return True

    monkeypatch.setattr(stop_cmd.build_stop, "stop_build", _rec)

    result = runner.invoke(app, ["stop"])

    assert result.exit_code == 0, result.output
    assert calls == [(workspace / "nxp", False, 30)]


def test_stop_on_host_stops_the_remote_dispatch(runner: _CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    """``stop --on <host>`` stops the detached build on that host, not a local one."""
    calls: list[tuple[str, bool, float]] = []

    def _rec(host: str, *, force: bool = False, grace_seconds: float = 0, stop_all: bool = False, **_kw: Any) -> bool:
        calls.append((host, force, grace_seconds))
        return True

    monkeypatch.setattr(stop_cmd.dispatch_stop, "stop_remote_dispatch", _rec)

    def _boom(*a: Any, **k: Any) -> bool:
        raise AssertionError("--on must not signal a local build")

    monkeypatch.setattr(stop_cmd.build_stop, "stop_build", _boom)

    result = runner.invoke(app, ["stop", "--on", "pc2", "--timeout", "45"])

    assert result.exit_code == 0, result.output
    assert calls == [("pc2", False, 45.0)]


def test_stop_on_host_needs_no_workspace(runner: _CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A remote stop resolves nothing locally: the build is on the other host.

    Run from a directory that is not a bakar workspace at all - which is exactly
    where someone reaches for it, having lost the terminal that dispatched.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(stop_cmd.dispatch_stop, "stop_remote_dispatch", lambda host, **k: True)

    result = runner.invoke(app, ["stop", "--on", "pc2"])

    assert result.exit_code == 0, result.output


def test_stop_on_host_exits_nonzero_when_nothing_was_running(
    runner: _CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(stop_cmd.dispatch_stop, "stop_remote_dispatch", lambda host, **k: False)

    result = runner.invoke(app, ["stop", "--on", "pc2"])

    assert result.exit_code == 1


def test_stop_on_host_forwards_force(runner: _CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[tuple[str, bool, float]] = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        stop_cmd.dispatch_stop,
        "stop_remote_dispatch",
        lambda host, *, force=False, grace_seconds=0, stop_all=False, **_kw: (
            calls.append((host, force, grace_seconds)),
            True,
        )[1],
    )

    result = runner.invoke(app, ["stop", "--on", "pc2", "--force"])

    assert result.exit_code == 0, result.output
    assert calls == [("pc2", True, 30)]


def test_stop_on_host_defaults_to_a_single_build(runner: _CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without ``--all`` the remote stop must not opt into killing every build.

    On a shared builder the other running dispatch units are someone else's
    in-flight build, so the default has to be the conservative one.
    """
    seen: list[bool] = []
    monkeypatch.setattr(
        stop_cmd.dispatch_stop,
        "stop_remote_dispatch",
        lambda host, *, force=False, grace_seconds=0, stop_all=False, **_kw: (seen.append(stop_all), True)[1],
    )

    assert runner.invoke(app, ["stop", "--on", "pc2"]).exit_code == 0
    assert runner.invoke(app, ["stop", "--on", "pc2", "--all"]).exit_code == 0
    assert seen == [False, True]


def test_run_option_errors_on_unmatched_id(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """``stop --run <id>`` with no matching run directory anywhere exits nonzero.

    Nothing under any family root is named ``does-not-exist``, so this must be
    told apart from a match that simply is not live.
    """
    nfs_probe(False)

    result = runner.invoke(app, ["stop", "--run", "does-not-exist"])

    assert result.exit_code != 0
    assert "does-not-exist" in result.output


def test_run_option_unmatched_id_surfaces_peer_held_root(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """``stop --run <id>`` with no matching run ANYWHERE also surfaces any
    root the NFS lock-ownership gate refused - the id may live on exactly
    that root, which "no match" alone cannot tell apart from "no such id
    anywhere in this workspace"."""
    nfs_probe(False)

    ti_root = run_discovery.RunRoot(
        bsp_root=workspace / "ti", family="ti", resolve_workspace=workspace, resolve_family="ti"
    )
    refusal = stop_cmd.lock_gate.LockRefusal(reason="peer-held", host="pc2")
    skipped_root = run_discovery.SkippedRoot(root=ti_root, refusal=refusal)

    monkeypatch.setattr(
        run_discovery,
        "enumerate_workspace_runs",
        lambda _path, **_kw: run_discovery.RunScan(candidates=[], skipped=[skipped_root]),
    )

    result = runner.invoke(app, ["stop", "--run", "maybe-on-ti"])

    assert result.exit_code != 0
    flat_output = " ".join(result.output.split())
    assert "owned by pc2" in flat_output
    assert str(workspace / "ti") in flat_output
    assert "no run matching" in flat_output


def test_run_option_errors_on_matched_but_not_live_run(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """A ``--run`` id matching a real, non-live run directory must be told

    apart from "no match anywhere": it exits nonzero, states the run is not
    currently live, and must not send any signal.
    """
    nfs_probe(False)
    calls: list[Path] = []
    monkeypatch.setattr(
        stop_cmd.build_stop,
        "stop_run",
        lambda run_dir, cfg=None, *, force=False, grace_seconds=0: (calls.append(run_dir), True)[1],
    )

    # `workspace` fixture already created nxp/build/runs/20260617-120000 with
    # no launch record, so it is a candidate but never live.
    result = runner.invoke(app, ["stop", "--run", "20260617-120000"])

    assert result.exit_code != 0
    assert "not currently live" in result.output
    assert calls == []


def test_run_option_stops_matched_live_run_directly(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """A ``--run`` id matching a live run calls ``stop_run`` directly on it,

    without ever constructing the multi-build listing.
    """
    nfs_probe(False)

    run_dir = workspace / "nxp" / "build" / "runs" / "20260617-120000"
    stop_cmd.launch_record.write_launch_record(run_dir, pgid=4242, mode="host")
    monkeypatch.setattr(stop_cmd.launch_record, "is_build_running", lambda _rd: (True, 4242, True))

    calls: list[tuple[Path, bool, float]] = []

    def _rec(run_dir: Path, cfg: object = None, *, force: bool = False, grace_seconds: float = 0) -> bool:
        calls.append((run_dir, force, grace_seconds))
        return True

    monkeypatch.setattr(stop_cmd.build_stop, "stop_run", _rec)

    result = runner.invoke(app, ["stop", "--run", "20260617-120000"])

    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert calls[0][0] == run_dir


def test_stop_no_args_single_live_build_stops_it_directly(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """With exactly one live build, a bare ``stop`` calls ``stop_run`` on it

    directly - no listing, no prompt. This is the common case and must be a
    no-op change from the caller's perspective.
    """
    nfs_probe(False)

    run_dir = workspace / "nxp" / "build" / "runs" / "20260617-120000"
    stop_cmd.launch_record.write_launch_record(run_dir, pgid=4242, mode="host")
    monkeypatch.setattr(stop_cmd.launch_record, "is_build_running", lambda _rd: (True, 4242, True))

    calls: list[tuple[Path, bool, float]] = []

    def _rec(run_dir: Path, cfg: object = None, *, force: bool = False, grace_seconds: float = 0) -> bool:
        calls.append((run_dir, force, grace_seconds))
        return True

    monkeypatch.setattr(stop_cmd.build_stop, "stop_run", _rec)

    def _boom(*a: Any, **k: Any) -> bool:
        raise AssertionError("a single live build must not fall back to stop_build")

    monkeypatch.setattr(stop_cmd.build_stop, "stop_build", _boom)

    result = runner.invoke(app, ["stop"])

    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert calls[0][0] == run_dir
    assert "live builds are running" not in result.output


def test_stop_no_args_single_live_build_honors_user_config_stop_grace_seconds(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """The workspace-wide discovery path resolves each root's BuildConfig
    with the CLI layer's user_config, exactly like the legacy single-root
    path already does - so a configured [build] stop_grace_seconds is
    honored by the no-argument single-live-build fast path too, not
    silently replaced by the hardcoded 30s default."""
    import bakar.commands._app as _state
    from bakar.user_config import UserConfig

    monkeypatch.setattr(_state, "_load_user_config_safe", lambda: UserConfig(stop_grace_seconds=300))
    nfs_probe(False)

    run_dir = workspace / "nxp" / "build" / "runs" / "20260617-120000"
    stop_cmd.launch_record.write_launch_record(run_dir, pgid=4242, mode="host")
    monkeypatch.setattr(stop_cmd.launch_record, "is_build_running", lambda _rd: (True, 4242, True))

    calls: list[tuple[Path, float]] = []

    def _rec(run_dir: Path, cfg: object = None, *, force: bool = False, grace_seconds: float = 0) -> bool:
        calls.append((run_dir, grace_seconds))
        return True

    monkeypatch.setattr(stop_cmd.build_stop, "stop_run", _rec)

    result = runner.invoke(app, ["stop"])

    assert result.exit_code == 0, result.output
    assert calls == [(run_dir, 300)]


def test_stop_no_args_peer_held_root_surfaced_before_falling_through(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """A root the NFS lock-ownership gate refuses is surfaced by name and
    reason, even when discovery finds zero live builds elsewhere - so a
    peer-held root's build is never indistinguishable from a workspace with
    genuinely nothing running."""
    nfs_probe(False)

    ti_root = run_discovery.RunRoot(
        bsp_root=workspace / "ti", family="ti", resolve_workspace=workspace, resolve_family="ti"
    )
    refusal = stop_cmd.lock_gate.LockRefusal(reason="peer-held", host="pc2")
    skipped_root = run_discovery.SkippedRoot(root=ti_root, refusal=refusal)

    monkeypatch.setattr(
        run_discovery,
        "enumerate_workspace_runs",
        lambda _path, **_kw: run_discovery.RunScan(candidates=[], skipped=[skipped_root]),
    )
    monkeypatch.setattr(run_discovery, "live_workspace_runs", lambda _path, **_kw: [])
    monkeypatch.setattr(stop_cmd.build_stop, "stop_build", lambda *_a, **_k: True)

    result = runner.invoke(app, ["stop"])

    # Rich may wrap the message across lines under the test runner's narrow
    # default width, so match against whitespace-normalized output.
    flat_output = " ".join(result.output.split())
    assert "owned by pc2" in flat_output
    assert str(workspace / "ti") in flat_output


def test_stop_no_args_two_live_builds_refuses_and_lists(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """Two or more live builds with no ``--run`` refuse to stop anything.

    Every live build is listed by run id, family, machine, and elapsed time,
    and the operator is told to pass ``--run <id>`` - mirroring
    ``stop_remote_dispatch``'s multi-unit refusal shape.
    """
    nfs_probe(False)

    run_a = workspace / "nxp" / "build" / "runs" / "20260617-120000"
    run_b = workspace / "nxp" / "build" / "runs" / "20260617-130000"
    run_b.mkdir(parents=True)
    stop_cmd.launch_record.write_launch_record(run_a, pgid=111, mode="host")
    stop_cmd.launch_record.write_launch_record(run_b, pgid=222, mode="host")
    monkeypatch.setattr(stop_cmd.launch_record, "is_build_running", lambda _rd: (True, 111, True))

    def _boom(*a: Any, **k: Any) -> bool:
        raise AssertionError("two or more live builds must not be auto-stopped")

    monkeypatch.setattr(stop_cmd.build_stop, "stop_build", _boom)
    monkeypatch.setattr(stop_cmd.build_stop, "stop_run", _boom)

    result = runner.invoke(app, ["stop"])

    assert result.exit_code != 0
    assert "20260617-120000" in result.output
    assert "20260617-130000" in result.output
    assert "nxp" in result.output
    assert "--run" in result.output


def test_stop_no_args_two_live_builds_tty_prompts_and_stops_chosen(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """On an interactive terminal, two or more live builds get a numbered

    prompt instead of a refusal. Picking an index dispatches through
    ``stop_run`` on the chosen candidate - the same call the non-interactive
    ``--run`` path makes, not a second stop-dispatch code path.
    """
    nfs_probe(False)
    monkeypatch.setattr(stop_cmd, "_is_tty", lambda: True)

    run_a = workspace / "nxp" / "build" / "runs" / "20260617-120000"
    run_b = workspace / "nxp" / "build" / "runs" / "20260617-130000"
    run_b.mkdir(parents=True)
    stop_cmd.launch_record.write_launch_record(run_a, pgid=111, mode="host")
    stop_cmd.launch_record.write_launch_record(run_b, pgid=222, mode="host")
    monkeypatch.setattr(stop_cmd.launch_record, "is_build_running", lambda _rd: (True, 111, True))

    calls: list[tuple[Path, bool, float]] = []

    def _rec(run_dir: Path, cfg: object = None, *, force: bool = False, grace_seconds: float = 0) -> bool:
        calls.append((run_dir, force, grace_seconds))
        return True

    monkeypatch.setattr(stop_cmd.build_stop, "stop_run", _rec)

    def _boom(*a: Any, **k: Any) -> bool:
        raise AssertionError("interactive pick must not fall back to stop_build")

    monkeypatch.setattr(stop_cmd.build_stop, "stop_build", _boom)
    monkeypatch.setattr(stop_cmd.typer, "prompt", lambda *a, **k: 2)

    result = runner.invoke(app, ["stop"])

    assert result.exit_code == 0, result.output
    assert "[1]" in result.output
    assert "[2]" in result.output
    assert len(calls) == 1
    assert calls[0][0] == run_b


def test_stop_no_args_two_live_builds_tty_invalid_choice_exits_nonzero(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """An out-of-range interactive pick exits nonzero without stopping anything."""
    nfs_probe(False)
    monkeypatch.setattr(stop_cmd, "_is_tty", lambda: True)

    run_a = workspace / "nxp" / "build" / "runs" / "20260617-120000"
    run_b = workspace / "nxp" / "build" / "runs" / "20260617-130000"
    run_b.mkdir(parents=True)
    stop_cmd.launch_record.write_launch_record(run_a, pgid=111, mode="host")
    stop_cmd.launch_record.write_launch_record(run_b, pgid=222, mode="host")
    monkeypatch.setattr(stop_cmd.launch_record, "is_build_running", lambda _rd: (True, 111, True))

    def _boom(*a: Any, **k: Any) -> bool:
        raise AssertionError("an invalid choice must not stop any build")

    monkeypatch.setattr(stop_cmd.build_stop, "stop_build", _boom)
    monkeypatch.setattr(stop_cmd.build_stop, "stop_run", _boom)
    monkeypatch.setattr(stop_cmd.typer, "prompt", lambda *a, **k: 5)

    result = runner.invoke(app, ["stop"])

    assert result.exit_code != 0
    assert "not a valid choice" in result.output


def _snapshot_run_dir(run_dir: Path) -> dict[str, bytes]:
    """Map every file under ``run_dir`` (relative path -> bytes) for later comparison."""
    return {str(p.relative_to(run_dir)): p.read_bytes() for p in sorted(run_dir.rglob("*")) if p.is_file()}


def test_no_bulk_stop_and_isolation_between_concurrent_builds(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """Two negative tests the design deliberately keeps out of scope.

    1. ``--all`` means every build dispatched to a host, so without ``--on`` it
       is refused before any local build is looked up, never a bulk stop.
       ``stop_build`` and ``stop_run`` are both wired to raise, proving neither
       is reached.
    2. With three live builds and one targeted via ``--run``, the other two
       must be provably untouched: their launch records/pid files are
       byte-identical before and after, and ``stop_run`` is never called with
       their run directories.
    """
    nfs_probe(False)

    def _boom(*a: Any, **k: Any) -> bool:
        raise AssertionError("no invocation form may stop more than one live build")

    # --- Part 1: `--all` without `--on` must not become a bulk-stop path. ---
    run_a = workspace / "nxp" / "build" / "runs" / "20260617-120000"
    run_b = workspace / "nxp" / "build" / "runs" / "20260617-130000"
    run_b.mkdir(parents=True)
    stop_cmd.launch_record.write_launch_record(run_a, pgid=111, mode="host")
    stop_cmd.launch_record.write_launch_record(run_b, pgid=222, mode="host")
    monkeypatch.setattr(stop_cmd.launch_record, "is_build_running", lambda _rd: (True, 111, True))
    monkeypatch.setattr(stop_cmd.build_stop, "stop_build", _boom)
    monkeypatch.setattr(stop_cmd.build_stop, "stop_run", _boom)

    result = runner.invoke(app, ["stop", "--all"])

    assert result.exit_code == 2, result.output
    assert "--on" in result.output

    # --- Part 2: stopping one of three live builds leaves the other two alone. ---
    run_c = workspace / "nxp" / "build" / "runs" / "20260617-140000"
    run_c.mkdir(parents=True)
    stop_cmd.launch_record.write_launch_record(run_c, pgid=333, mode="host")
    monkeypatch.setattr(stop_cmd.launch_record, "is_build_running", lambda _rd: (True, 111, True))

    before_b = _snapshot_run_dir(run_b)
    before_c = _snapshot_run_dir(run_c)

    calls: list[Path] = []

    def _rec(run_dir: Path, cfg: object = None, *, force: bool = False, grace_seconds: float = 0) -> bool:
        calls.append(run_dir)
        return True

    monkeypatch.setattr(stop_cmd.build_stop, "stop_run", _rec)
    monkeypatch.setattr(stop_cmd.build_stop, "stop_build", _boom)

    result = runner.invoke(app, ["stop", "--run", "20260617-120000"])

    assert result.exit_code == 0, result.output
    assert calls == [run_a]

    after_b = _snapshot_run_dir(run_b)
    after_c = _snapshot_run_dir(run_c)
    assert after_b == before_b
    assert after_c == before_c


@pytest.mark.parametrize(
    ("args", "named"),
    [
        (("my.yml",), "kas YAML"),
        (("-f", "imx.xml"), "--manifest"),
        (("-w", "."), "--workspace"),
        (("--run", "bakar-dispatch-x", "--all"), "--all"),
        (("--run", "", "--all"), "--all"),
    ],
)
def test_what_cannot_apply_is_refused_before_the_host_is_contacted(
    runner: _CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, args: tuple[str, ...], named: str
) -> None:
    def _boom(*a: Any, **k: Any) -> bool:
        raise AssertionError("a refused combination must not reach the host")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(stop_cmd.dispatch_stop, "stop_remote_dispatch", _boom)

    result = runner.invoke(app, ["stop", "--on", "pc2", *args])

    assert result.exit_code == 2, result.output
    assert len(result.output.strip().splitlines()) == 1, result.output
    assert named in result.output


def _make_candidate(workspace: Path, run_dir: Path) -> run_discovery.RunCandidate:
    """A minimal ``RunCandidate`` for exercising ``_confirm_host_wide`` directly."""
    run_dir.mkdir(parents=True, exist_ok=True)
    root = run_discovery.RunRoot(
        bsp_root=workspace / "nxp", family="nxp", resolve_workspace=workspace, resolve_family="nxp"
    )
    cfg = make_build_config(workspace=workspace, machine="imx8mp-var-dart")
    return run_discovery.RunCandidate(run_dir=run_dir, root=root, cfg=cfg)


def test_confirm_host_wide_no_tty_refuses_without_prompting(
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a non-interactive terminal, the row is printed but ``typer.confirm``

    is never called - the helper refuses outright rather than blocking on
    input it has no way to receive.
    """
    run_dir = workspace / "nxp" / "build" / "runs" / "20260617-120000"
    candidate = _make_candidate(workspace, run_dir)
    monkeypatch.setattr(stop_cmd, "_is_tty", lambda: False)

    def _boom(*a: Any, **k: Any) -> bool:
        raise AssertionError("typer.confirm must not be called without a TTY")

    monkeypatch.setattr(stop_cmd.typer, "confirm", _boom)

    result = stop_cmd._confirm_host_wide(candidate)

    assert result is False


def test_confirm_host_wide_tty_prints_row_and_returns_confirm_result(
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """On an interactive terminal, the identifying row is printed and the

    helper's return value is exactly what ``typer.confirm`` returns.
    """
    run_dir = workspace / "nxp" / "build" / "runs" / "20260617-120000"
    candidate = _make_candidate(workspace, run_dir)
    monkeypatch.setattr(stop_cmd, "_is_tty", lambda: True)

    calls: list[tuple[str, bool]] = []

    def _confirm(prompt: str, *, default: bool = True) -> bool:
        calls.append((prompt, default))
        return True

    monkeypatch.setattr(stop_cmd.typer, "confirm", _confirm)

    result = stop_cmd._confirm_host_wide(candidate)

    assert result is True
    assert calls == [("Stop 20260617-120000?", False)]
    printed = capsys.readouterr().err
    assert "20260617-120000" in printed
    assert "family=nxp" in printed
    assert "machine=imx8mp-var-dart" in printed


def test_confirm_host_wide_tty_returns_false_when_confirm_declines(
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A declined confirmation propagates as ``False``, not ``True``."""
    run_dir = workspace / "nxp" / "build" / "runs" / "20260617-120000"
    candidate = _make_candidate(workspace, run_dir)
    monkeypatch.setattr(stop_cmd, "_is_tty", lambda: True)
    monkeypatch.setattr(stop_cmd.typer, "confirm", lambda *a, **k: False)

    result = stop_cmd._confirm_host_wide(candidate)

    assert result is False


def test_confirm_host_wide_uses_module_is_tty_not_sys_stdin(
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The helper consults the module's ``_is_tty``, not ``sys.stdin.isatty()``

    directly - monkeypatching ``sys.stdin.isatty`` alone must not affect it.
    """
    run_dir = workspace / "nxp" / "build" / "runs" / "20260617-120000"
    candidate = _make_candidate(workspace, run_dir)

    # Force real stdin.isatty() to True (unlikely under a test runner, but
    # this asserts the helper doesn't call it at all) while _is_tty says False.
    monkeypatch.setattr(stop_cmd.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(stop_cmd, "_is_tty", lambda: False)

    def _boom(*a: Any, **k: Any) -> bool:
        raise AssertionError("typer.confirm must not be called when module _is_tty is False")

    monkeypatch.setattr(stop_cmd.typer, "confirm", _boom)

    result = stop_cmd._confirm_host_wide(candidate)

    assert result is False


# ---------------------------------------------------------------------------
# _host_wide_fallback_applies
# ---------------------------------------------------------------------------


def test_host_wide_fallback_applies_true_when_no_workspace_signal_anywhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No ``--workspace``, no kas file, and no cwd match: True."""
    monkeypatch.setattr(stop_cmd, "_find_workspace_from_cwd", lambda: None)

    assert stop_cmd._host_wide_fallback_applies(None, None) is True


def test_host_wide_fallback_applies_false_with_explicit_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit ``--workspace`` short-circuits before the cwd walk runs."""

    def _boom() -> Path | None:
        raise AssertionError("_find_workspace_from_cwd must not be called when workspace is given")

    monkeypatch.setattr(stop_cmd, "_find_workspace_from_cwd", _boom)

    assert stop_cmd._host_wide_fallback_applies(tmp_path, None) is False


def test_host_wide_fallback_applies_false_for_a_kas_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A named kas file limits the stop to its build directory, so it must
    never fall through to the host-wide search."""

    def _boom() -> Path | None:
        raise AssertionError("_find_workspace_from_cwd must not be called when a kas file is named")

    monkeypatch.setattr(stop_cmd, "_find_workspace_from_cwd", _boom)

    assert stop_cmd._host_wide_fallback_applies(None, tmp_path / "my.yml") is False


def test_host_wide_fallback_applies_false_when_cwd_walk_finds_a_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A workspace found by the cwd walk means the ordinary path applies."""
    monkeypatch.setattr(stop_cmd, "_find_workspace_from_cwd", lambda: tmp_path)

    assert stop_cmd._host_wide_fallback_applies(None, None) is False


# ---------------------------------------------------------------------------
# _host_wide_candidates
# ---------------------------------------------------------------------------


def test_host_wide_candidates_combines_topdirs_and_filters_mode_and_liveness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Combines every discovered topdir's candidates, keeping only entries
    that are both live and host-mode."""
    topdir_a = tmp_path / "peer-a"
    topdir_b = tmp_path / "peer-b"
    (topdir_a / "runs").mkdir(parents=True)
    (topdir_b / "runs").mkdir(parents=True)

    monkeypatch.setattr(
        stop_cmd.proc_tree,
        "_discover_host_cookers",
        lambda: {topdir_a: frozenset({111}), topdir_b: frozenset({222})},
    )

    root_a = run_discovery.RunRoot(
        bsp_root=topdir_a, family="generic", resolve_workspace=topdir_a, resolve_family="bbsetup"
    )
    root_b = run_discovery.RunRoot(
        bsp_root=topdir_b, family="generic", resolve_workspace=topdir_b, resolve_family="bbsetup"
    )
    cfg_a = make_build_config(workspace=topdir_a, machine="imx8mp-var-dart")
    cfg_b = make_build_config(workspace=topdir_b, machine="imx8mp-var-dart")

    live_host = run_discovery.RunCandidate(run_dir=topdir_a / "runs" / "host-run", root=root_a, cfg=cfg_a)
    dead_host = run_discovery.RunCandidate(run_dir=topdir_a / "runs" / "dead-run", root=root_a, cfg=cfg_a)
    live_host_b = run_discovery.RunCandidate(run_dir=topdir_b / "runs" / "host-run-b", root=root_b, cfg=cfg_b)
    skipped_root = run_discovery.SkippedRoot(
        root=root_b, refusal=stop_cmd.lock_gate.LockRefusal(reason="peer-held", host="pc2")
    )

    def _fake_enumerate(path: Path, **_kw: Any) -> run_discovery.RunScan:
        if path == topdir_a / "runs":
            return run_discovery.RunScan(candidates=[live_host, dead_host], skipped=[])
        return run_discovery.RunScan(candidates=[live_host_b], skipped=[skipped_root])

    monkeypatch.setattr(run_discovery, "enumerate_workspace_runs", _fake_enumerate)
    live_set = {live_host.run_dir, live_host_b.run_dir}
    monkeypatch.setattr(run_discovery, "is_candidate_live", lambda c: c.run_dir in live_set)

    records = {
        live_host.run_dir: stop_cmd.launch_record.LaunchRecord(pgid=0, mode="host"),
        dead_host.run_dir: stop_cmd.launch_record.LaunchRecord(pgid=0, mode="host"),
        live_host_b.run_dir: stop_cmd.launch_record.LaunchRecord(pgid=0, mode="host"),
    }
    monkeypatch.setattr(stop_cmd.launch_record, "read_launch_record", lambda rd: records[rd])

    candidates, skipped = stop_cmd._host_wide_candidates()

    assert candidates == [live_host, live_host_b]
    assert skipped == [skipped_root]


# ---------------------------------------------------------------------------
# stop --run, host-wide fallback (no workspace at all)
# ---------------------------------------------------------------------------


@pytest.fixture
def no_workspace_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Chdir into a directory with no ``.bakar.toml``, no ``nxp``/``ti``, and
    no bbsetup markers, so ``_find_workspace_from_cwd`` returns ``None``."""
    outside = tmp_path / "not-a-workspace"
    outside.mkdir()
    monkeypatch.chdir(outside)
    return outside


def _stage_host_wide_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
    *,
    run_id: str = "20260617-150000",
) -> Path:
    """Discover one live host-mode run on a peer topdir via the host-wide path."""
    topdir = tmp_path / "peer-workspace" / "nxp"
    run_dir = topdir / "build" / "runs" / run_id
    run_dir.mkdir(parents=True)
    stop_cmd.launch_record.write_launch_record(run_dir, pgid=4242, mode="host")
    monkeypatch.setattr(stop_cmd.launch_record, "is_build_running", lambda _rd: (True, 4242, True))
    monkeypatch.setattr(
        stop_cmd.proc_tree,
        "_discover_host_cookers",
        lambda: {topdir / "build": frozenset({4242})},
    )
    nfs_probe(False)
    return run_dir


def test_run_option_host_wide_fallback_force_stops_without_confirmation(
    runner: _CliRunner,
    tmp_path: Path,
    no_workspace_cwd: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """``--force --run <id>`` from outside any workspace stops the discovered
    host-wide run directly, without ever calling the confirmation prompt."""
    run_id = "20260617-150000"
    run_dir = _stage_host_wide_run(tmp_path, monkeypatch, nfs_probe, run_id=run_id)

    def _boom(_candidate: object) -> bool:
        raise AssertionError("confirm must not be called when --force is passed")

    monkeypatch.setattr(stop_cmd, "_confirm_host_wide", _boom)

    calls: list[Path] = []
    monkeypatch.setattr(
        stop_cmd.build_stop,
        "stop_run",
        lambda rd, cfg=None, *, force=False, grace_seconds=0: (calls.append(rd), True)[1],
    )

    result = runner.invoke(app, ["stop", "--force", "--run", run_id])

    assert result.exit_code == 0, result.output
    assert calls == [run_dir]


def test_run_option_host_wide_fallback_without_force_requires_confirmation(
    runner: _CliRunner,
    tmp_path: Path,
    no_workspace_cwd: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """Without ``--force``, a non-interactive terminal refuses rather than
    signalling - ``_confirm_host_wide`` returns False with no TTY, and the
    build must not be stopped."""
    run_id = "20260617-150000"
    _stage_host_wide_run(tmp_path, monkeypatch, nfs_probe, run_id=run_id)
    monkeypatch.setattr(stop_cmd, "_is_tty", lambda: False)

    def _boom(*a: Any, **k: Any) -> bool:
        raise AssertionError("stop_run must not be called without confirmation")

    monkeypatch.setattr(stop_cmd.build_stop, "stop_run", _boom)

    result = runner.invoke(app, ["stop", "--run", run_id])

    assert result.exit_code != 0
    assert f"not stopping {run_id}" in result.output


def test_run_option_host_wide_fallback_exits_2_when_explicit_workspace_given(
    runner: _CliRunner,
    tmp_path: Path,
    no_workspace_cwd: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """An explicit ``--workspace`` bypasses the host-wide fallback entirely,
    so a run id that only exists host-wide (not under that workspace) surfaces
    the ordinary "Not inside a BSP workspace" behaviour is not triggered, but
    the id is not found under the given workspace either."""
    run_id = "20260617-150000"
    _stage_host_wide_run(tmp_path, monkeypatch, nfs_probe, run_id=run_id)
    ws = tmp_path / "explicit-ws"
    (ws / "nxp" / "build" / "runs").mkdir(parents=True)

    def _boom() -> dict[Path, frozenset[int]]:
        raise AssertionError("_discover_host_cookers must not run when --workspace is given")

    monkeypatch.setattr(stop_cmd.proc_tree, "_discover_host_cookers", _boom)

    result = runner.invoke(app, ["stop", "--workspace", str(ws), "--run", run_id])

    assert result.exit_code != 0
    assert f"no run matching {run_id!r}" in result.output


def test_run_option_host_wide_fallback_surfaces_peer_held_root(
    runner: _CliRunner,
    tmp_path: Path,
    no_workspace_cwd: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """A peer-held root discovered host-wide contributes zero candidates, so
    a named ``--run`` id can never match it - the ownership warning must
    still surface via ``_stop_matched_run``'s existing no-match branch."""
    nfs_probe(False)
    topdir = tmp_path / "peer-workspace" / "nxp"
    (topdir / "build" / "runs").mkdir(parents=True)
    monkeypatch.setattr(
        stop_cmd.proc_tree,
        "_discover_host_cookers",
        lambda: {topdir / "build": frozenset({4242})},
    )

    root = run_discovery.RunRoot(bsp_root=topdir, family="nxp", resolve_workspace=topdir.parent, resolve_family="nxp")
    refusal = stop_cmd.lock_gate.LockRefusal(reason="peer-held", host="pc2")
    skipped_root = run_discovery.SkippedRoot(root=root, refusal=refusal)
    monkeypatch.setattr(
        run_discovery,
        "enumerate_workspace_runs",
        lambda _path, **_kw: run_discovery.RunScan(candidates=[], skipped=[skipped_root]),
    )

    result = runner.invoke(app, ["stop", "--force", "--run", "maybe-on-peer"])

    assert result.exit_code != 0
    flat_output = " ".join(result.output.split())
    assert "owned by pc2" in flat_output
    assert "among live builds on this host" in flat_output


def test_run_option_host_wide_fallback_never_calls_correlate_host_discoveries(
    runner: _CliRunner,
    tmp_path: Path,
    no_workspace_cwd: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """The host-wide helper must scan each topdir directly, never through
    ``correlate_host_discoveries`` - that function discards the skipped-root
    list this fallback needs to diagnose a peer-held build."""
    run_id = "20260617-150000"
    run_dir = _stage_host_wide_run(tmp_path, monkeypatch, nfs_probe, run_id=run_id)

    def _boom(*a: Any, **k: Any) -> list[object]:
        raise AssertionError("correlate_host_discoveries must not be called")

    monkeypatch.setattr(run_discovery, "correlate_host_discoveries", _boom)

    calls: list[Path] = []
    monkeypatch.setattr(
        stop_cmd.build_stop,
        "stop_run",
        lambda rd, cfg=None, *, force=False, grace_seconds=0: (calls.append(rd), True)[1],
    )

    result = runner.invoke(app, ["stop", "--force", "--run", run_id])

    assert result.exit_code == 0, result.output
    assert calls == [run_dir]


# ---------------------------------------------------------------------------
# stop, no --run, host-wide fallback (no workspace at all)
# ---------------------------------------------------------------------------


def test_no_run_host_wide_fallback_zero_candidates_reports_no_running_build(
    runner: _CliRunner,
    tmp_path: Path,
    no_workspace_cwd: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bare ``stop`` from outside any workspace, with nothing live anywhere on
    the host: ``no running build found``, not the missing-workspace error, and
    the workspace-scoped stale-lock cleanup path must not run."""
    monkeypatch.setattr(stop_cmd.proc_tree, "_discover_host_cookers", dict)

    def _boom(*a: Any, **k: Any) -> Any:
        raise AssertionError("stop_build must not run on the zero-candidate host-wide path")

    monkeypatch.setattr(stop_cmd.build_stop, "stop_build", _boom)

    result = runner.invoke(app, ["stop"])

    assert result.exit_code == 1
    assert "no running build found" in result.output
    assert "Not inside a BSP workspace" not in result.output


def test_no_run_host_wide_fallback_peer_held_root_is_diagnosed_not_dropped(
    runner: _CliRunner,
    tmp_path: Path,
    no_workspace_cwd: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """A peer-held root discovered host-wide must be diagnosed via its
    ownership warning on the bare no-selector path too - not silently
    dropped so it reads identically to ``no running build found`` above.
    Mirrors ``test_run_option_host_wide_fallback_surfaces_peer_held_root``
    for the ``--run`` case, but exercises the bare-stop branch and proves no
    signal reaches the peer-held root's own process."""
    nfs_probe(False)
    bsp_root = tmp_path / "peer-workspace" / "nxp"
    build_dir = bsp_root / "build"
    (build_dir / "runs").mkdir(parents=True)

    # A real process stands in for the peer-held root's cooker so "no signal
    # was sent to it" is provable by observing it is still alive afterward,
    # not merely by the absence of a recorded call.
    proc = subprocess.Popen(["sleep", "5"])
    # os.kill is patched below on the shared os module; keep the real one so
    # cleanup can signal the stand-in instead of waiting out its sleep.
    real_kill = os.kill
    try:
        sock = build_dir / "bitbake.sock"

        def _pids() -> list[int]:
            return [proc.pid]

        def _cmdline(pid: int) -> str:
            return f"python bitbake-server decafbad 7 8 {sock} idle" if pid == proc.pid else ""

        # Real _discover_host_cookers, driven through its own injectable
        # pids_reader/cmdline_reader - not a stand-in dict - so the topdir is
        # genuinely recovered from argv, the same discovery path production
        # code takes. Capture the original before patching the module
        # attribute, since the patched name would otherwise resolve to
        # itself once replaced.
        real_discover_host_cookers = stop_cmd.proc_tree._discover_host_cookers
        monkeypatch.setattr(
            stop_cmd.proc_tree,
            "_discover_host_cookers",
            lambda: real_discover_host_cookers(pids_reader=_pids, cmdline_reader=_cmdline),
        )

        root = run_discovery.RunRoot(
            bsp_root=bsp_root, family="nxp", resolve_workspace=bsp_root.parent, resolve_family="nxp"
        )
        refusal = stop_cmd.lock_gate.LockRefusal(reason="peer-held", host="pc2")
        skipped_root = run_discovery.SkippedRoot(root=root, refusal=refusal)
        monkeypatch.setattr(
            run_discovery,
            "enumerate_workspace_runs",
            lambda _path, **_kw: run_discovery.RunScan(candidates=[], skipped=[skipped_root]),
        )

        kill_calls: list[tuple[int, int]] = []
        killpg_calls: list[tuple[int, int]] = []
        monkeypatch.setattr(stop_cmd.build_stop.os, "kill", lambda pid, sig: kill_calls.append((pid, sig)))
        monkeypatch.setattr(stop_cmd.build_stop.os, "killpg", lambda pgid, sig: killpg_calls.append((pgid, sig)))
        # Wide enough that the tmp_path-derived bsp_root never wraps mid-word -
        # a wrapped line would otherwise defeat the literal message match below.
        monkeypatch.setenv("COLUMNS", "500")

        result = runner.invoke(app, ["stop", "--force"])

        assert result.exit_code == 1, result.output
        flat_output = " ".join(result.output.split())
        assert f"{bsp_root} is owned by pc2; run `bakar stop` there to check for a live build" in flat_output

        candidates, skipped = stop_cmd._host_wide_candidates()
        assert not any(c.root.bsp_root == bsp_root for c in candidates)
        assert any(s.root.bsp_root == bsp_root for s in skipped)

        assert kill_calls == []
        assert killpg_calls == []
        assert proc.poll() is None
    finally:
        real_kill(proc.pid, signal.SIGTERM)
        proc.wait()


def test_no_run_host_wide_fallback_single_candidate_confirms_before_stopping(
    runner: _CliRunner,
    tmp_path: Path,
    no_workspace_cwd: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """Exactly one live build found host-wide: confirm before stopping,
    unlike the workspace-scoped sole-live-build path which stops with no
    prompt. A declined confirmation must not call ``stop_run``."""
    run_id = "20260617-150000"
    _stage_host_wide_run(tmp_path, monkeypatch, nfs_probe, run_id=run_id)
    monkeypatch.setattr(stop_cmd, "_is_tty", lambda: False)

    def _boom(*a: Any, **k: Any) -> bool:
        raise AssertionError("stop_run must not be called without confirmation")

    monkeypatch.setattr(stop_cmd.build_stop, "stop_run", _boom)

    result = runner.invoke(app, ["stop"])

    assert result.exit_code == 1
    assert f"not stopping {run_id}" in result.output


def test_no_run_host_wide_fallback_single_candidate_force_still_confirms(
    runner: _CliRunner,
    tmp_path: Path,
    no_workspace_cwd: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """``--force`` never bypasses confirmation on the no-selector host-wide
    path - there is no explicit ``--run`` id the operator already committed
    to, so a sole live build still requires confirmation even with
    ``--force``."""
    run_id = "20260617-150000"
    _stage_host_wide_run(tmp_path, monkeypatch, nfs_probe, run_id=run_id)
    monkeypatch.setattr(stop_cmd, "_is_tty", lambda: False)

    def _boom(*a: Any, **k: Any) -> bool:
        raise AssertionError("stop_run must not be called without confirmation, even with --force")

    monkeypatch.setattr(stop_cmd.build_stop, "stop_run", _boom)

    result = runner.invoke(app, ["stop", "--force"])

    assert result.exit_code == 1
    assert f"not stopping {run_id}" in result.output


def test_no_run_host_wide_fallback_single_candidate_confirmed_stops_with_real_config(
    runner: _CliRunner,
    tmp_path: Path,
    no_workspace_cwd: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """A confirmed sole candidate is stopped via ``stop_run`` with the
    candidate's own resolved config - never ``None``."""
    run_id = "20260617-150000"
    run_dir = _stage_host_wide_run(tmp_path, monkeypatch, nfs_probe, run_id=run_id)
    monkeypatch.setattr(stop_cmd, "_confirm_host_wide", lambda _candidate: True)

    calls: list[tuple[Path, object]] = []

    def _rec(rd: Path, cfg: object = None, *, force: bool = False, grace_seconds: float = 0) -> bool:
        calls.append((rd, cfg))
        return True

    monkeypatch.setattr(stop_cmd.build_stop, "stop_run", _rec)

    result = runner.invoke(app, ["stop"])

    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert calls[0][0] == run_dir
    assert calls[0][1] is not None


def test_no_run_host_wide_fallback_multiple_candidates_non_interactive_lists_and_exits(
    runner: _CliRunner,
    tmp_path: Path,
    no_workspace_cwd: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """Two or more live builds found host-wide, no TTY: list every candidate
    under the host-wide header (distinct wording from the workspace-scoped
    "in this workspace" header) and exit 1 without prompting or stopping
    anything."""
    topdir_a = tmp_path / "peer-a" / "nxp" / "build"
    topdir_b = tmp_path / "peer-b" / "nxp" / "build"
    run_a = topdir_a / "runs" / "20260617-150000"
    run_b = topdir_b / "runs" / "20260617-160000"
    run_a.mkdir(parents=True)
    run_b.mkdir(parents=True)
    stop_cmd.launch_record.write_launch_record(run_a, pgid=111, mode="host")
    stop_cmd.launch_record.write_launch_record(run_b, pgid=222, mode="host")
    monkeypatch.setattr(stop_cmd.launch_record, "is_build_running", lambda _rd: (True, 4242, True))
    monkeypatch.setattr(
        stop_cmd.proc_tree,
        "_discover_host_cookers",
        lambda: {topdir_a: frozenset({111}), topdir_b: frozenset({222})},
    )
    nfs_probe(False)
    monkeypatch.setattr(stop_cmd, "_is_tty", lambda: False)

    def _boom(*a: Any, **k: Any) -> bool:
        raise AssertionError("stop_run must not be called on the non-interactive multi-candidate path")

    monkeypatch.setattr(stop_cmd.build_stop, "stop_run", _boom)

    result = runner.invoke(app, ["stop"])

    assert result.exit_code == 1
    flat_output = " ".join(result.output.split())
    assert "live builds are running on this host" in flat_output
    assert "20260617-150000" in flat_output
    assert "20260617-160000" in flat_output
    assert "bakar stop --run <id>" in flat_output


def test_no_run_host_wide_fallback_multiple_candidates_interactive_confirms_pick(
    runner: _CliRunner,
    tmp_path: Path,
    no_workspace_cwd: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """Two or more live builds host-wide on an interactive terminal: present a
    numbered pick, then confirm the chosen candidate before dispatching -
    exactly like the sole-candidate case, never bypassed by ``--force``."""
    topdir_a = tmp_path / "peer-a" / "nxp" / "build"
    topdir_b = tmp_path / "peer-b" / "nxp" / "build"
    run_a = topdir_a / "runs" / "20260617-150000"
    run_b = topdir_b / "runs" / "20260617-160000"
    run_a.mkdir(parents=True)
    run_b.mkdir(parents=True)
    stop_cmd.launch_record.write_launch_record(run_a, pgid=111, mode="host")
    stop_cmd.launch_record.write_launch_record(run_b, pgid=222, mode="host")
    monkeypatch.setattr(stop_cmd.launch_record, "is_build_running", lambda _rd: (True, 4242, True))
    monkeypatch.setattr(
        stop_cmd.proc_tree,
        "_discover_host_cookers",
        lambda: {topdir_a: frozenset({111}), topdir_b: frozenset({222})},
    )
    nfs_probe(False)
    monkeypatch.setattr(stop_cmd, "_is_tty", lambda: True)
    monkeypatch.setattr(stop_cmd.typer, "prompt", lambda *a, **k: 1)

    confirm_calls: list[Path] = []

    def _confirm(candidate: run_discovery.RunCandidate) -> bool:
        confirm_calls.append(candidate.run_dir)
        return True

    monkeypatch.setattr(stop_cmd, "_confirm_host_wide", _confirm)

    calls: list[Path] = []

    def _rec(rd: Path, cfg: object = None, *, force: bool = False, grace_seconds: float = 0) -> bool:
        calls.append(rd)
        return True

    monkeypatch.setattr(stop_cmd.build_stop, "stop_run", _rec)

    result = runner.invoke(app, ["stop", "--force"])

    assert result.exit_code == 0, result.output
    assert len(confirm_calls) == 1
    assert calls == confirm_calls


def test_no_run_host_wide_fallback_surfaces_peer_held_root_on_zero_candidates(
    runner: _CliRunner,
    tmp_path: Path,
    no_workspace_cwd: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """A peer-held root discovered host-wide contributes zero candidates, so
    the zero-candidate ``no running build found`` path still surfaces its
    ownership warning first."""
    nfs_probe(False)
    topdir = tmp_path / "peer-workspace" / "nxp"
    (topdir / "build" / "runs").mkdir(parents=True)
    monkeypatch.setattr(
        stop_cmd.proc_tree,
        "_discover_host_cookers",
        lambda: {topdir / "build": frozenset({4242})},
    )

    root = run_discovery.RunRoot(bsp_root=topdir, family="nxp", resolve_workspace=topdir.parent, resolve_family="nxp")
    refusal = stop_cmd.lock_gate.LockRefusal(reason="peer-held", host="pc2")
    skipped_root = run_discovery.SkippedRoot(root=root, refusal=refusal)
    monkeypatch.setattr(
        run_discovery,
        "enumerate_workspace_runs",
        lambda _path, **_kw: run_discovery.RunScan(candidates=[], skipped=[skipped_root]),
    )

    result = runner.invoke(app, ["stop"])

    assert result.exit_code == 1
    flat_output = " ".join(result.output.split())
    assert "owned by pc2" in flat_output
    assert "no running build found" in flat_output


def _squash(text: str) -> str:
    """Drop all whitespace so Rich's line wrapping cannot split an assertion."""
    return "".join(text.split())


def _assert_names_marker_and_manual_clear(output: str, marker: Path) -> None:
    flat = _squash(output)
    assert _squash(str(marker)) in flat
    assert "byhand" in flat


@pytest.mark.parametrize("reason", ["peer-held", "unattributable"])
def test_run_option_unmatched_id_peer_held_refusal_names_marker(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
    reason: str,
) -> None:
    """The ``--run`` no-match path appends the marker path and manual-clear sentence."""
    nfs_probe(False)
    ti_root = run_discovery.RunRoot(
        bsp_root=workspace / "ti", family="ti", resolve_workspace=workspace, resolve_family="ti"
    )
    marker = workspace / "ti" / "build" / ".bakar-build-owner"
    # Parametrized str passed where a Literal is declared.
    refusal = stop_cmd.lock_gate.LockRefusal(reason=reason, host="pc2", marker=marker)  # ty: ignore[invalid-argument-type]
    skipped_root = run_discovery.SkippedRoot(root=ti_root, refusal=refusal)
    monkeypatch.setattr(
        run_discovery,
        "enumerate_workspace_runs",
        lambda _path, **_kw: run_discovery.RunScan(candidates=[], skipped=[skipped_root]),
    )

    result = runner.invoke(app, ["stop", "--run", "maybe-on-ti"])

    assert result.exit_code != 0
    _assert_names_marker_and_manual_clear(result.output, marker)


def test_stop_no_args_peer_held_refusal_names_marker(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """The workspace-scoped no-selector path appends the marker path and manual-clear sentence."""
    nfs_probe(False)
    ti_root = run_discovery.RunRoot(
        bsp_root=workspace / "ti", family="ti", resolve_workspace=workspace, resolve_family="ti"
    )
    marker = workspace / "ti" / "build" / ".bakar-build-owner"
    refusal = stop_cmd.lock_gate.LockRefusal(reason="peer-held", host="pc2", marker=marker)
    skipped_root = run_discovery.SkippedRoot(root=ti_root, refusal=refusal)
    monkeypatch.setattr(
        run_discovery,
        "enumerate_workspace_runs",
        lambda _path, **_kw: run_discovery.RunScan(candidates=[], skipped=[skipped_root]),
    )
    monkeypatch.setattr(run_discovery, "live_workspace_runs", lambda _path, **_kw: [])
    monkeypatch.setattr(stop_cmd.build_stop, "stop_build", lambda *_a, **_k: True)

    result = runner.invoke(app, ["stop"])

    _assert_names_marker_and_manual_clear(result.output, marker)


def test_no_run_host_wide_fallback_peer_held_refusal_names_marker(
    runner: _CliRunner,
    tmp_path: Path,
    no_workspace_cwd: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """The host-wide no-selector path appends the marker path and manual-clear sentence."""
    nfs_probe(False)
    topdir = tmp_path / "peer-workspace" / "nxp"
    (topdir / "build" / "runs").mkdir(parents=True)
    monkeypatch.setattr(
        stop_cmd.proc_tree,
        "_discover_host_cookers",
        lambda: {topdir / "build": frozenset({4242})},
    )
    root = run_discovery.RunRoot(bsp_root=topdir, family="nxp", resolve_workspace=topdir.parent, resolve_family="nxp")
    marker = topdir / "build" / ".bakar-build-owner"
    refusal = stop_cmd.lock_gate.LockRefusal(reason="peer-held", host="pc2", marker=marker)
    skipped_root = run_discovery.SkippedRoot(root=root, refusal=refusal)
    monkeypatch.setattr(
        run_discovery,
        "enumerate_workspace_runs",
        lambda _path, **_kw: run_discovery.RunScan(candidates=[], skipped=[skipped_root]),
    )

    result = runner.invoke(app, ["stop"])

    assert result.exit_code == 1
    _assert_names_marker_and_manual_clear(result.output, marker)


# ---------------------------------------------------------------------------
# stop -w/--workspace, explicit-workspace contract vs. host-wide discovery
# ---------------------------------------------------------------------------


def test_stop_invalid_explicit_workspace_exits_2_before_host_wide_discovery(
    runner: _CliRunner,
    tmp_path: Path,
    no_workspace_cwd: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``-w`` naming a path that does not exist fails fast with exit 2 naming
    ``--workspace``, before the command body - and therefore the host-wide
    fallback - ever runs. The ``-w`` validation lives in the eager
    ``_workspace_callback`` (``_enter_workspace`` in ``commands/_workspace.py``),
    which raises ``typer.BadParameter`` ahead of ``_host_wide_fallback_applies``
    and ``_host_wide_candidates`` entirely - so ``_discover_host_cookers`` must
    never be called on this path.
    """
    missing = tmp_path / "does-not-exist"

    def _boom() -> dict[Path, frozenset[int]]:
        raise AssertionError("_discover_host_cookers must not run for an invalid --workspace")

    monkeypatch.setattr(stop_cmd.proc_tree, "_discover_host_cookers", _boom)

    result = runner.invoke(app, ["stop", "-w", str(missing)])

    assert result.exit_code == 2, result.output
    assert "--workspace" in _plain(result.output)


def test_stop_workspace_path_that_is_a_file_exits_2_before_host_wide_discovery(
    runner: _CliRunner,
    tmp_path: Path,
    no_workspace_cwd: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``-w`` naming a path that exists but is not a directory (a plain file)
    is rejected the same way as a missing path - exit 2 naming ``--workspace``,
    never reaching host-wide discovery."""
    not_a_dir = tmp_path / "just-a-file"
    not_a_dir.write_text("")

    def _boom() -> dict[Path, frozenset[int]]:
        raise AssertionError("_discover_host_cookers must not run for a non-directory --workspace")

    monkeypatch.setattr(stop_cmd.proc_tree, "_discover_host_cookers", _boom)

    result = runner.invoke(app, ["stop", "-w", str(not_a_dir)])

    assert result.exit_code == 2, result.output
    assert "--workspace" in _plain(result.output)


def test_stop_explicit_workspace_scopes_discovery_even_with_a_live_build_elsewhere(
    runner: _CliRunner,
    workspace: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """``stop -w WS`` with no live build in WS falls through to the ordinary
    single-root ``stop_build`` path scoped to WS - it must never widen to a
    host-wide search, even though a live host-mode build exists elsewhere on
    the host. Regression guard for the workspace-flag contract:
    ``_host_wide_fallback_applies`` returns False whenever ``workspace is not
    None``, so the peer build discovered by ``_discover_host_cookers`` must
    stay invisible to this invocation and ``stop_build`` must be called with
    WS's own ``bsp_root``, not the peer's.
    """
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    peer_topdir = tmp_path / "peer-workspace" / "nxp"
    peer_run_dir = peer_topdir / "build" / "runs" / "20260617-150000"
    peer_run_dir.mkdir(parents=True)
    stop_cmd.launch_record.write_launch_record(peer_run_dir, pgid=4242, mode="host")
    monkeypatch.setattr(stop_cmd.launch_record, "is_build_running", lambda _rd: (True, 4242, True))
    nfs_probe(False)

    def _boom() -> dict[Path, frozenset[int]]:
        raise AssertionError("_discover_host_cookers must not run when --workspace is given")

    monkeypatch.setattr(stop_cmd.proc_tree, "_discover_host_cookers", _boom)

    calls: list[tuple[Path, bool]] = []

    def _rec(bsp_root: Path, cfg: object = None, *, force: bool = False, grace_seconds: float = 0) -> bool:
        calls.append((bsp_root, force))
        return True

    monkeypatch.setattr(stop_cmd.build_stop, "stop_build", _rec)

    result = runner.invoke(
        app,
        ["stop", "--workspace", str(workspace), "--manifest", "imx-6.6.52-2.2.2.xml"],
    )

    assert result.exit_code == 0, result.output
    assert calls == [(workspace / "nxp", False)]


def test_stop_no_args_workspace_scoped_sole_live_build_unchanged_by_host_wide_change(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """Guard the proposal's "preserve every existing workspace-scoped

    behavior unchanged" item for the bare no-selector, no-`-w` invocation:
    from a workspace root with exactly one live build, ``bakar stop`` must
    still stop that build directly, with no host-wide confirmation prompt,
    no multi-build listing header, and no call into ``_host_wide_candidates``
    at all - because ``_host_wide_fallback_applies`` is False here (a
    workspace resolves from cwd), so the host-wide machinery this change
    added must never engage on this path.
    """
    nfs_probe(False)

    run_dir = workspace / "nxp" / "build" / "runs" / "20260617-120000"
    stop_cmd.launch_record.write_launch_record(run_dir, pgid=4242, mode="host")
    monkeypatch.setattr(stop_cmd.launch_record, "is_build_running", lambda _rd: (True, 4242, True))

    def _boom_candidates() -> Any:
        raise AssertionError("workspace-scoped sole-live-build path must not call _host_wide_candidates")

    monkeypatch.setattr(stop_cmd, "_host_wide_candidates", _boom_candidates)

    def _boom_confirm(candidate: object) -> bool:
        raise AssertionError("workspace-scoped sole-live-build path must not prompt for confirmation")

    monkeypatch.setattr(stop_cmd, "_confirm_host_wide", _boom_confirm)

    calls: list[tuple[Path, bool, float]] = []

    def _rec(run_dir: Path, cfg: object = None, *, force: bool = False, grace_seconds: float = 0) -> bool:
        calls.append((run_dir, force, grace_seconds))
        return True

    monkeypatch.setattr(stop_cmd.build_stop, "stop_run", _rec)

    def _boom_stop_build(*a: Any, **k: Any) -> bool:
        raise AssertionError("a single live build must not fall back to stop_build")

    monkeypatch.setattr(stop_cmd.build_stop, "stop_build", _boom_stop_build)

    result = runner.invoke(app, ["stop"])

    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert calls[0][0] == run_dir
    assert "live builds are running" not in result.output
    assert "Stop which build" not in result.output


def test_run_option_host_wide_fallback_refuses_ambiguous_match(
    runner: _CliRunner,
    tmp_path: Path,
    no_workspace_cwd: Path,
    monkeypatch: pytest.MonkeyPatch,
    nfs_probe: Callable[[bool | None], None],
) -> None:
    """Two independently-discovered topdirs each holding a live host-mode run
    with the identical run directory name must refuse rather than silently
    stopping whichever one the candidate list happened to list first."""
    nfs_probe(False)
    run_id = "20260617-150000-4242"

    topdir_a = tmp_path / "workspace-a" / "nxp" / "build"
    topdir_b = tmp_path / "workspace-b" / "ti" / "build"
    run_dir_a = topdir_a / "runs" / run_id
    run_dir_b = topdir_b / "runs" / run_id
    run_dir_a.mkdir(parents=True)
    run_dir_b.mkdir(parents=True)
    stop_cmd.launch_record.write_launch_record(run_dir_a, pgid=4242, mode="host")
    stop_cmd.launch_record.write_launch_record(run_dir_b, pgid=5252, mode="host")
    monkeypatch.setattr(stop_cmd.launch_record, "is_build_running", lambda _rd: (True, 4242, True))
    monkeypatch.setattr(
        stop_cmd.proc_tree,
        "_discover_host_cookers",
        lambda: {topdir_a: frozenset({4242}), topdir_b: frozenset({5252})},
    )

    def _boom(*a: Any, **k: Any) -> bool:
        raise AssertionError("an ambiguous match must never be dispatched to stop_run")

    monkeypatch.setattr(stop_cmd.build_stop, "stop_run", _boom)

    result = runner.invoke(app, ["stop", "--force", "--run", run_id])

    assert result.exit_code != 0
    assert "matched more than one build" in result.output


def _capture_console(monkeypatch: pytest.MonkeyPatch, width: int = 80):
    import io

    from rich.console import Console

    buf = io.StringIO()
    monkeypatch.setattr(stop_cmd, "console", Console(file=buf, width=width, force_terminal=False))
    return buf


def test_print_skipped_root_refusal_prints_bracketed_host_and_root_verbatim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A marker host of ``pc2[/]`` and a root of ``/ws/[wip]/nxp`` print without MarkupError."""
    buf = _capture_console(monkeypatch, width=400)
    root = run_discovery.RunRoot(
        bsp_root=tmp_path / "[wip]" / "nxp", family="nxp", resolve_workspace=tmp_path, resolve_family="nxp"
    )
    refusal = stop_cmd.lock_gate.LockRefusal(reason="peer-held", host="pc2[/]", marker=tmp_path / "m")
    stop_cmd._print_skipped_root(run_discovery.SkippedRoot(root=root, refusal=refusal))
    out = buf.getvalue()
    assert f"{tmp_path}/[wip]/nxp" in out
    assert "pc2[/]" in out


def test_print_skipped_root_shared_inaction_prints_no_manual_clear_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shared-inaction refusal must not suggest deleting the marker."""
    buf = _capture_console(monkeypatch, width=400)
    root = run_discovery.RunRoot(bsp_root=tmp_path, family="nxp", resolve_workspace=tmp_path, resolve_family="nxp")
    refusal = stop_cmd.lock_gate.LockRefusal(reason="shared-inaction", marker=tmp_path / "m")
    stop_cmd._print_skipped_root(run_discovery.SkippedRoot(root=root, refusal=refusal))
    assert "by hand" not in buf.getvalue()


def test_print_skipped_root_long_marker_path_not_wrapped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A 110-character marker path stays on one line at 80 columns on a non-TTY."""
    buf = _capture_console(monkeypatch, width=80)
    marker = tmp_path / ("d" * 100) / ".marker"
    assert len(str(marker)) >= 108
    root = run_discovery.RunRoot(bsp_root=tmp_path, family="nxp", resolve_workspace=tmp_path, resolve_family="nxp")
    refusal = stop_cmd.lock_gate.LockRefusal(reason="peer-held", host="pc2", marker=marker)
    stop_cmd._print_skipped_root(run_discovery.SkippedRoot(root=root, refusal=refusal))
    assert str(marker) in buf.getvalue()


@pytest.mark.parametrize("reason", ["peer-held", "unattributable"])
def test_print_skipped_root_prints_bracketed_names_verbatim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    import io

    from rich.console import Console

    buf = io.StringIO()
    monkeypatch.setattr(stop_cmd, "console", Console(file=buf, width=200, force_terminal=False))
    root = run_discovery.RunRoot(
        bsp_root=__import__("pathlib").Path("/ws/[/x]/bsp"),
        family="ti",
        resolve_workspace=tmp_path,
        resolve_family="ti",
    )
    # Parametrized str passed where a Literal is declared.
    refusal = stop_cmd.lock_gate.LockRefusal(reason=reason, host="pc[/x]")  # ty: ignore[invalid-argument-type]
    stop_cmd._print_skipped_root(run_discovery.SkippedRoot(root=root, refusal=refusal))
    out = buf.getvalue()
    assert "/ws/[/x]/bsp" in out.replace("\n", "")
    assert "\\" not in out
    if reason == "peer-held":
        assert "pc[/x]" in out


# ---------------------------------------------------------------------------
# survivors of an incomplete stop, and a named kas file
# ---------------------------------------------------------------------------


@pytest.fixture
def start_survivor(monkeypatch: pytest.MonkeyPatch, nfs_probe: Callable[[bool | None], None]) -> Iterator[_Start]:
    """Start a real process that looks like the bitbake server a run recorded before its leader died."""
    nfs_probe(False)
    monkeypatch.setattr(stop_cmd.build_stop, "_STOP_TERM_SECONDS", 0.3)
    monkeypatch.setattr(stop_cmd.build_stop, "_SURVIVOR_GRACE_SECONDS", 0.3)
    started: list[subprocess.Popen[bytes]] = []

    def _start(*run_dirs: Path) -> subprocess.Popen[bytes]:
        lock = run_dirs[0].parent.parent / "bitbake.lock"
        proc = subprocess.Popen(
            ["/x/bin/bitbake-server", "-c", "read -r _", "/x/bin/bitbake-server", str(lock)],
            executable=shutil.which("bash"),
            stdin=subprocess.PIPE,
            start_new_session=True,
        )
        started.append(proc)
        for run_dir in run_dirs:
            run_dir.mkdir(parents=True, exist_ok=True)
            # No process can have this number, so the leader reads as gone.
            stop_cmd.launch_record.write_launch_record(run_dir, pgid=2**30, mode="host")
            assert stop_cmd.launch_record.record_procs(run_dir, [proc.pid])
        return proc

    yield _start
    for proc in started:
        proc.kill()
        proc.wait()
        assert proc.stdin is not None
        proc.stdin.close()


_SURVIVOR_ID = "20260618-090000-77"


@pytest.mark.parametrize("build", ["build-imx93-frdm/build", "qcom/build-poky-altcfg"])
@pytest.mark.parametrize("selector", [[], ["--run", _SURVIVOR_ID]])
def test_survivor_is_stopped_whatever_its_build_directory(
    runner: _CliRunner, workspace: Path, start_survivor: _Start, build: str, selector: list[str]
) -> None:
    server = start_survivor(workspace / build / "runs" / _SURVIVOR_ID)

    result = runner.invoke(app, ["stop", "--timeout", "0.2", *selector])

    assert result.exit_code == 0, result.output
    server.wait(timeout=5)


def test_survivor_is_listed_beside_a_live_build(
    runner: _CliRunner, workspace: Path, start_survivor: _Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live build elsewhere makes a bare stop ambiguous: nothing is signalled."""
    server = start_survivor(workspace / "build-a" / "build" / "runs" / _SURVIVOR_ID)
    live = workspace / "nxp" / "build" / "runs" / "20260617-120000"
    stop_cmd.launch_record.write_launch_record(live, pgid=4242, mode="host")
    monkeypatch.setattr(stop_cmd.launch_record, "is_build_running", lambda rd: (rd == live, 4242, rd == live))

    result = runner.invoke(app, ["stop"])

    assert result.exit_code == 1
    assert result.output.index(live.name) < result.output.index(_SURVIVOR_ID)
    assert server.poll() is None


@pytest.mark.parametrize("selector", [[], ["--run", _SURVIVOR_ID]])
def test_survivor_in_the_directory_of_a_live_build_is_left_out(
    runner: _CliRunner,
    workspace: Path,
    start_survivor: _Start,
    monkeypatch: pytest.MonkeyPatch,
    selector: list[str],
) -> None:
    """The live build can use the same bitbake server."""
    runs = workspace / "build-a" / "build" / "runs"
    start_survivor(runs / _SURVIVOR_ID)
    live = runs / "20260617-120000"
    live.mkdir()
    stop_cmd.launch_record.write_launch_record(live, pgid=4242, mode="host")
    monkeypatch.setattr(stop_cmd.launch_record, "is_build_running", lambda rd: (rd == live, 4242, rd == live))
    stopped: list[Path] = []
    monkeypatch.setattr(stop_cmd.build_stop, "stop_run", lambda rd, *_a, **_k: stopped.append(rd) or True)

    result = runner.invoke(app, ["stop", *selector])

    assert stopped == ([] if selector else [live])
    assert result.exit_code == (1 if selector else 0)


@pytest.mark.parametrize(
    "case",
    [
        ("build-a/build", []),
        ("build-a/build", ["--run", _SURVIVOR_ID]),
        # The directory that a bare stop falls back to.
        ("nxp/build", []),
        ("nxp/build", ["--run", _SURVIVOR_ID]),
    ],
)
def test_survivor_in_a_held_directory_is_not_signalled(
    runner: _CliRunner,
    workspace: Path,
    start_survivor: _Start,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[str, list[str]],
) -> None:
    """A command that holds the directory, such as a query, can use the recorded server."""
    build, selector = case
    server = start_survivor(workspace / build / "runs" / _SURVIVOR_ID)
    monkeypatch.setattr(
        stop_cmd.lock_marker,
        "other_marker_holder",
        lambda marker: 4343 if marker.parent == workspace / build else None,
    )

    result = runner.invoke(app, ["stop", "--force", *selector])

    assert result.exit_code == 1
    assert "pid 4343" in " ".join(_plain(result.output).split())
    assert server.poll() is None


def test_survivor_recorded_by_two_runs_is_one_build_and_either_id_names_it(
    runner: _CliRunner, workspace: Path, start_survivor: _Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = workspace / "build-a" / "build" / "runs"
    older, newer = runs / _SURVIVOR_ID, runs / "20260618-100000-78"
    start_survivor(older, newer)
    stopped: list[Path] = []
    monkeypatch.setattr(stop_cmd.build_stop, "stop_run", lambda rd, *_a, **_k: stopped.append(rd) or True)

    assert runner.invoke(app, ["stop"]).exit_code == 0
    assert runner.invoke(app, ["stop", "--run", older.name]).exit_code == 0

    assert stopped == [newer, older]


@pytest.mark.parametrize("args", [["--force", "--run", _SURVIVOR_ID], ["--force"]])
def test_survivor_is_found_host_wide(
    runner: _CliRunner,
    no_workspace_cwd: Path,
    start_survivor: _Start,
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
) -> None:
    topdir = no_workspace_cwd.parent / "other" / "build-a" / "build"
    server = start_survivor(topdir / "runs" / _SURVIVOR_ID)
    monkeypatch.setattr(stop_cmd.proc_tree, "_discover_host_cookers", lambda: {topdir: frozenset({server.pid})})
    asked: list[str] = []
    monkeypatch.setattr(stop_cmd, "_confirm_host_wide", lambda c: asked.append(c.run_dir.name) or True)

    result = runner.invoke(app, ["stop", *args])

    assert result.exit_code == 0, result.output
    server.wait(timeout=5)
    assert asked == ([] if "--run" in args else [_SURVIVOR_ID])


@pytest.fixture
def two_kas_builds(workspace: Path, nfs_probe: Callable[[bool | None], None]) -> tuple[Path, Path]:
    """The kas files of two meta-avocado builds of the workspace."""
    nfs_probe(False)
    kas = workspace / "meta-avocado" / "kas" / "machine"
    kas.mkdir(parents=True)
    files = kas / "a.yml", kas / "b.yml"
    for path in files:
        path.write_text(f"machine: avocado-{path.stem}\n")
        (workspace / f"build-{path.stem}" / "build" / "runs").mkdir(parents=True)
    return files


@pytest.mark.parametrize("selector", [[], ["--run", "20260617-120000"]])
def test_named_kas_file_leaves_the_only_live_build_elsewhere_alone(
    runner: _CliRunner,
    workspace: Path,
    two_kas_builds: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    selector: list[str],
) -> None:
    run_a = workspace / "build-a" / "build" / "runs" / "20260617-120000"
    run_a.mkdir()
    stop_cmd.launch_record.write_launch_record(run_a, pgid=4242, mode="host")
    monkeypatch.setattr(stop_cmd.launch_record, "is_build_running", lambda rd: (rd == run_a, 4242, rd == run_a))
    stopped: list[Path] = []
    monkeypatch.setattr(stop_cmd.build_stop, "stop_run", lambda rd, *_a, **_k: stopped.append(rd) or True)

    other = runner.invoke(app, ["stop", str(two_kas_builds[1]), *selector])
    assert other.exit_code == 1, other.output
    assert stopped == []

    own = runner.invoke(app, ["stop", str(two_kas_builds[0]), *selector])
    assert own.exit_code == 0, own.output
    assert stopped == [run_a]


def test_named_kas_file_outside_a_workspace_never_searches_the_host(
    runner: _CliRunner, no_workspace_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kas = no_workspace_cwd / "vendor.yml"
    kas.write_text("machine: imx8mp-var-dart\n")

    def _boom() -> dict[Path, frozenset[int]]:
        raise AssertionError("a named kas file must not reach the host-wide search")

    monkeypatch.setattr(stop_cmd, "_normalize_dispatch", lambda *_a: ("nxp", None, kas, None))
    monkeypatch.setattr(stop_cmd.proc_tree, "_discover_host_cookers", _boom)

    result = runner.invoke(app, ["stop", str(kas)])

    assert result.exit_code == 2, result.output


_AMBIGUOUS_RUN = "20260101-000000-1"


@pytest.fixture
def ambiguous_layer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    """A layer file with two url-less repos, and a ``-w`` workspace holding meta-avocado.

    The meta-avocado directory is what makes ``bsp_root`` route the file
    strictly. Returns ``(kas_yaml, workspace, run_dir)``; the brackets in the
    checkout name catch a refusal escaped twice or printed as markup.
    """
    monkeypatch.delenv("BAKAR_REPO_POLICY", raising=False)
    checkout = tmp_path / "co[red]"
    (checkout / "kas").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(checkout)], check=True, capture_output=True)
    kas = checkout / "kas" / "m.yml"
    kas.write_text(
        "header:\n  version: 16\nrepos:\n  meta-a:\n    path: .\n  meta-b:\n    path: .\n"
        "  meta-avocado:\n    url: https://example.invalid/meta-avocado.git\n    branch: main\n"
    )
    ws = tmp_path / "ws"
    (ws / "meta-avocado").mkdir(parents=True)
    run_dir = ws / "build-m" / "build" / "runs" / _AMBIGUOUS_RUN
    run_dir.mkdir(parents=True)
    (run_dir / "kas.log").write_text("ambiguous run output\n")
    monkeypatch.chdir(ws)
    return kas, ws, run_dir


def _forbid_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_a: object, **_kw: object) -> bool:
        raise AssertionError("nothing may be signalled when the kas file names no build directory")

    monkeypatch.setattr(stop_cmd.build_stop, "stop_build", _boom)
    monkeypatch.setattr(stop_cmd.build_stop, "stop_run", _boom)


def _unwrapped(text: str) -> str:
    return _plain(text).replace("\n", "")


def test_stop_ambiguous_layer_file_signals_nothing_and_asks_for_a_run_id(
    runner: _CliRunner, ambiguous_layer: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    kas, ws, _run_dir = ambiguous_layer
    _forbid_stop(monkeypatch)

    result = runner.invoke(app, ["stop", str(kas), "-w", str(ws)])

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert str(kas) in _unwrapped(result.output)
    assert "--run" in result.output


def test_stop_run_with_ambiguous_layer_file_searches_the_workspace(
    runner: _CliRunner, ambiguous_layer: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    kas, ws, _run_dir = ambiguous_layer
    _forbid_stop(monkeypatch)

    result = runner.invoke(app, ["stop", str(kas), "-w", str(ws), "--run", _AMBIGUOUS_RUN])

    assert result.exit_code == 1, result.output
    assert "not currently live" in result.output


def test_log_run_with_ambiguous_layer_file_prints_the_workspace_run(
    runner: _CliRunner, ambiguous_layer: tuple[Path, Path, Path]
) -> None:
    kas, ws, _run_dir = ambiguous_layer

    result = runner.invoke(app, ["log", str(kas), "-w", str(ws), "--run", _AMBIGUOUS_RUN, "--no-follow"])

    assert result.exit_code == 0, result.output
    assert "ambiguous run output" in result.output
    assert str(kas) in _unwrapped(result.output)


@pytest.mark.parametrize(("args", "wanted"), [([], "--run"), (["--run", "20990101-000000-9"], "no run matching")])
def test_log_ambiguous_layer_file_without_a_matching_run_exits_cleanly(
    runner: _CliRunner, ambiguous_layer: tuple[Path, Path, Path], args: list[str], wanted: str
) -> None:
    kas, ws, _run_dir = ambiguous_layer

    result = runner.invoke(app, ["log", str(kas), "-w", str(ws), "--no-follow", *args])

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert wanted in result.output
    assert "ambiguous run output" not in result.output
