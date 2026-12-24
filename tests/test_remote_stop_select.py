"""``bakar stop --on HOST`` stops the build that is named and no other.

The command runs for real down to the generated scripts, which run in real bash
against a fake ``systemctl``. Only the ssh hop is replaced.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
from typing import TYPE_CHECKING, Any

import pytest
from rich.console import Console
from typer.testing import CliRunner

import bakar.cli
import bakar.commands.stop as stop_cmd
from bakar.steps import dispatch_ssh, dispatch_stop

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

A = "bakar-dispatch-20261224-140203-a1b2c3"
B = "bakar-dispatch-20261224-150000-d4e5f6"
RUN_A, RUN_A2, RUN_B = "20261224-200215-101", "20261224-210000-102", "20261224-210001-201"

FAKE_SYSTEMCTL = """#!/usr/bin/env bash
case "$2" in
  list-units) [ -e "$FAKE/broken" ] && { echo "Failed to connect to bus" >&2; exit 1; }; cat "$FAKE/units" ;;
  kill|stop) echo "$2 ${@: -1}" >> "$FAKE/signals"; : > "$FAKE/dead-${@: -1}" ;;
  is-active) [ ! -e "$FAKE/dead-${@: -1}" ] ;;
esac
"""


class Host:
    def __init__(self, root: Path) -> None:
        self.root, self.fake, self.runtime = root, root / "fake", root / "runtime"
        for d in (self.fake, self.runtime, root / "bin"):
            d.mkdir()
        (root / "bin" / "systemctl").write_text(FAKE_SYSTEMCTL)
        (root / "bin" / "systemctl").chmod(0o755)
        (self.fake / "units").write_text("")
        self.contacted = 0

    def unit(self, name: str, *runs: str, ended: tuple[str, ...] = (), active: str = "active") -> None:
        with (self.fake / "units").open("a") as fh:
            fh.write(f"{name}.service loaded {active} running bakar build active\n")
        for run in runs:
            run_dir = self.root / f"dir-{len(list(self.root.iterdir()))}"
            run_dir.mkdir()
            event = "run_end" if run in ended else "run_start"
            (run_dir / "events.jsonl").write_text(json.dumps({"event": event}) + "\n")
            with (self.runtime / f"{name}.runs").open("a") as fh:
                fh.write(json.dumps({"run_id": run, "run_dir": str(run_dir), "pid": 1}) + "\n")

    def bash(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert argv[0] == "ssh" and argv[-2:] == ["bash", "-s"]
        self.contacted += 1
        env = {
            "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}",
            "XDG_RUNTIME_DIR": str(self.runtime),
            "FAKE": str(self.fake),
            "HOME": str(self.root),
        }
        return subprocess.run(
            ["bash", "-s"], input=kwargs["input"], env=env, capture_output=True, text=True, timeout=30, check=False
        )

    @property
    def signalled(self) -> set[str]:
        log = self.fake / "signals"
        return (
            {line.split()[1].removesuffix(".service") for line in log.read_text().splitlines()}
            if log.exists()
            else set()
        )


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    made = Host(tmp_path)

    class _Subprocess:
        CompletedProcess = subprocess.CompletedProcess
        TimeoutExpired = subprocess.TimeoutExpired
        run = staticmethod(made.bash)

    monkeypatch.setattr(dispatch_ssh, "subprocess", _Subprocess)
    monkeypatch.setattr(dispatch_stop, "subprocess", _Subprocess)
    return made


def _stop(*args: str) -> tuple[int, str]:
    result = CliRunner().invoke(bakar.cli.app, ["stop", "--on", "pc2", "--timeout", "0.1", *args])
    return result.exit_code, result.output


def test_the_listing_carries_the_runs_of_each_active_unit(host: Host) -> None:
    host.unit(A, RUN_A, RUN_A2, "x; reboot", ended=(RUN_A,))
    host.unit(B, active="activating")
    host.unit("bakar-dispatch-20261224-160000-0a0b0c", RUN_B, active="inactive")
    assert dispatch_stop._running_dispatch_units("pc2") == [
        dispatch_stop.DispatchUnit(f"{A}.service", live_runs=(RUN_A2,), ended_runs=(RUN_A,)),
        dispatch_stop.DispatchUnit(f"{B}.service"),
    ]


def test_the_listing_is_none_when_the_host_cannot_be_queried(host: Host) -> None:
    (host.fake / "broken").touch()
    assert dispatch_stop._running_dispatch_units("pc2") is None


@pytest.mark.parametrize("selector", [A, f"{A}.service", RUN_A])
def test_only_the_named_build_is_stopped(host: Host, selector: str) -> None:
    host.unit(A, RUN_A)
    host.unit(B, RUN_B)
    code, out = _stop("--run", selector)
    assert (code, host.signalled) == (0, {A}), out


@pytest.mark.parametrize("selector", [B, RUN_B, f"{RUN_A}.service", "20261224-000000-1", ""])
def test_an_unrelated_build_is_left_running(host: Host, selector: str) -> None:
    host.unit(A, RUN_A)
    code, out = _stop("--run", selector)
    assert (code, host.signalled) == (1, set()), out
    assert repr(selector) in out


def test_a_run_that_ended_does_not_stop_the_run_its_unit_builds_now(host: Host) -> None:
    host.unit(A, RUN_A, RUN_A2, ended=(RUN_A,))
    code, out = _stop("--run", RUN_A)
    assert (code, host.signalled) == (1, set()), out
    assert "already ended" in out


def test_a_unit_with_several_runs_stops_whole_and_says_so(host: Host) -> None:
    host.unit(A, RUN_A, RUN_A2, ended=(RUN_A,))
    code, out = _stop("--run", RUN_A2)
    assert (code, host.signalled) == (0, {A}), out
    assert "builds several runs" in out


def test_a_starting_unit_without_a_registered_run_stops_by_name(host: Host) -> None:
    host.unit(A, active="activating")
    assert _stop("--run", A)[0] == 0
    assert host.signalled == {A}


def test_a_failed_listing_stops_nothing(host: Host) -> None:
    host.unit(A, RUN_A)
    (host.fake / "broken").touch()
    code, out = _stop("--run", A)
    assert (code, host.signalled) == (1, set())
    assert "could not query pc2" in out


def test_a_run_id_that_two_units_registered_stops_neither(host: Host) -> None:
    host.unit(A, RUN_A)
    host.unit(B, RUN_A)
    code, out = _stop("--run", RUN_A)
    assert (code, host.signalled) == (1, set()), out
    assert "matches more than one build on pc2" in out


@pytest.mark.parametrize(("selector", "signalled"), [(A, {A}), ("", set())])
def test_a_selector_wins_over_stop_all(host: Host, selector: str, signalled: set[str]) -> None:
    host.unit(A, RUN_A)
    host.unit(B, RUN_B)
    stopped = dispatch_stop.stop_remote_dispatch(
        "pc2", force=False, grace_seconds=0.1, stop_all=True, selector=selector
    )
    assert (stopped, host.signalled) == (bool(signalled), signalled)


def test_several_builds_and_no_selector_print_one_command_each(host: Host) -> None:
    host.unit(A, RUN_A)
    host.unit(B)
    code, out = _stop()
    lines = [line.strip() for line in out.splitlines()]
    assert (code, host.signalled) == (1, set())
    assert f"bakar stop --on pc2 --run {A}" in lines
    assert f"bakar stop --on pc2 --run {B}" in lines
    assert f"run {RUN_A}" in out and "no run registered yet" in out
    assert "bakar stop --on pc2 --all" in out


def test_printed_commands_survive_a_narrow_terminal(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    buffer = io.StringIO()
    monkeypatch.setattr(dispatch_ssh, "console", Console(file=buffer, width=40, force_terminal=False, emoji=False))
    host.unit(A, RUN_A)
    host.unit(B)
    assert _stop()[0] == 1
    assert f"bakar stop --on pc2 --run {A}" in [line.strip() for line in buffer.getvalue().splitlines()]


def test_a_hostile_registry_value_is_not_printed(host: Host) -> None:
    host.unit(A, "x; reboot")
    host.unit(B)
    _code, out = _stop()
    assert "reboot" not in out


def _answer(monkeypatch: pytest.MonkeyPatch, *, tty: bool, yes: bool = False) -> list[str]:
    asked: list[str] = []

    def _confirm(prompt: str, *, default: bool) -> bool:
        assert default is False
        asked.append(prompt)
        return yes

    monkeypatch.setattr(stop_cmd, "_is_tty", lambda: tty)
    monkeypatch.setattr(stop_cmd.typer, "confirm", _confirm)
    return asked


@pytest.mark.parametrize("args", [(), ("--force",)])
def test_a_lone_unnamed_build_is_refused_without_a_terminal(
    host: Host, args: tuple[str, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _answer(monkeypatch, tty=False, yes=True)
    host.unit(A, RUN_A)
    code, out = _stop(*args)
    assert (code, host.signalled, asked) == (1, set(), []), out
    lines = [line.strip() for line in out.splitlines()]
    assert "1 detached bakar build is running on pc2:" in lines
    assert f"bakar stop --on pc2 --run {A}" in lines
    assert f"not stopping {A}: no build was named." in lines


@pytest.mark.parametrize(("yes", "code", "signalled"), [(True, 0, {A}), (False, 1, set())])
def test_a_lone_unnamed_build_is_asked_about_on_a_terminal(
    host: Host, yes: bool, code: int, signalled: set[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _answer(monkeypatch, tty=True, yes=yes)
    host.unit(A, RUN_A)
    got, out = _stop("--force")
    assert (got, host.signalled, asked) == (code, signalled, [f"Stop {A}?"]), out


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize(("yes", "signalled"), [(True, {A}), (False, set())])
def test_a_lone_unnamed_build_is_stopped_only_when_the_caller_confirms(
    host: Host, force: bool, yes: bool, signalled: set[str]
) -> None:
    host.unit(A, RUN_A)
    asked: list[str] = []

    def _confirm(handle: str) -> bool:
        asked.append(handle)
        return yes

    stopped = dispatch_stop.stop_remote_dispatch("pc2", force=force, grace_seconds=0.1, confirm=_confirm)
    assert (stopped, host.signalled, asked) == (yes, signalled, [A])


@pytest.mark.parametrize(("selector", "stop_all"), [(A, False), (RUN_A, False), (None, True)])
def test_a_named_build_and_stop_all_are_not_asked_about(host: Host, selector: str | None, stop_all: bool) -> None:
    host.unit(A, RUN_A)

    def _confirm(handle: str) -> bool:
        pytest.fail(f"asked about {handle}")

    stopped = dispatch_stop.stop_remote_dispatch(
        "pc2", force=False, grace_seconds=0.1, stop_all=stop_all, selector=selector, confirm=_confirm
    )
    assert (stopped, host.signalled) == (True, {A})


def test_all_stops_every_build(host: Host) -> None:
    host.unit(A, RUN_A)
    host.unit(B, RUN_B)
    assert _stop("--all")[0] == 0
    assert host.signalled == {A, B}


def test_the_listing_script_only_reads() -> None:
    script = dispatch_stop.build_unit_listing_script()
    for word in ("kill", "systemctl --user stop", "rm ", "mv ", '> "', ">>"):
        assert word not in script
