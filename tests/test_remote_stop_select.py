"""``bakar stop --on HOST`` stops the build that is named and no other.

The command runs for real down to the generated scripts, which run in real bash
against a fake ``systemctl``. Only the ssh hop is replaced.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from typer.testing import CliRunner

import bakar.cli
import bakar.commands.stop as stop_cmd
from bakar.steps import dispatch_ssh, dispatch_stop

pytestmark = pytest.mark.unit

A = "bakar-dispatch-20261224-140203-a1b2c3"
B = "bakar-dispatch-20261224-150000-d4e5f6"
RUN_A, RUN_A2, RUN_B = "20261224-200215-101", "20261224-210000-102", "20261224-210001-201"

FAKE_SYSTEMCTL = """#!/usr/bin/env bash
case "$2" in
  list-units) [ -e "$FAKE/broken" ] && { echo "Failed to connect to bus" >&2; exit 1; }; cat "$FAKE/units" ;;
  show)
    case "$3" in
      --property=ControlGroup) shift 4; for n in "$@"; do echo "/$n"; echo; done ;;
      --property=InvocationID) [ -e "$FAKE/dead-$5" ] || cat "$FAKE/id-$5" 2>/dev/null || echo first ;;
      *) cat "$FAKE/parts-${@: -1}" 2>/dev/null ;;
    esac
    exit 0 ;;
  kill|stop)
    [ -e "$FAKE/nobus" ] && exit 1
    # The real one stops none of several names when one of them is gone.
    [ "$2" = stop ] && [ $# -gt 3 ] && { echo "Failed to enqueue jobs: a unit is not loaded." >&2; exit 5; }
    [ "$2" = stop ] && [ -e "$FAKE/refuse-${@: -1}" ] && exit 1
    [ "$2" = stop ] && [ -e "$FAKE/dead-${@: -1}" ] && exit 5
    echo "$2 ${@: -1}" >> "$FAKE/signals"; : > "$FAKE/dead-${@: -1}" ;;
  is-active)
    [ -e "$FAKE/nobus" ] && exit 1
    # As the real one: success when at least one of the names is active.
    shift 2; [ "$1" = --quiet ] && shift
    rc=3
    for n in "$@"; do
      if [ -e "$FAKE/dead-$n" ]; then echo inactive
      elif [ -e "$FAKE/starting-$n" ]; then echo activating
      else echo active; rc=0; fi
    done
    exit $rc ;;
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
        self.printed = ""  # what the scripts print; a real stop shows it on the user's terminal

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
        done = subprocess.run(
            ["bash", "-s"], input=kwargs["input"], env=env, capture_output=True, text=True, timeout=30, check=False
        )
        self.printed += done.stdout
        return done

    @property
    def signalled(self) -> set[str]:
        log = self.fake / "signals"
        return (
            {line.split()[1].removesuffix(".service") for line in log.read_text().splitlines()}
            if log.exists()
            else set()
        )

    def links(self, unit: str, *scopes: str) -> None:
        """Tie ``scopes`` to ``unit``, as systemd lists them while the unit is loaded."""
        (self.fake / f"parts-{unit}.service").write_text(" ".join(scopes) + "\n")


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


def _events(host: Host, unit: str, index: int) -> Path:
    line = (host.runtime / f"{unit}.runs").read_text().splitlines()[index]
    return Path(json.loads(line)["run_dir"]) / "events.jsonl"


def test_only_the_last_registered_run_of_a_unit_can_be_selected(host: Host) -> None:
    host.unit(A, RUN_A, RUN_A2)
    code, out = _stop("--run", RUN_A)
    assert (code, host.signalled) == (1, set()), out
    assert "already ended" in out


def test_a_run_whose_end_cannot_be_read_does_not_select_its_unit(host: Host) -> None:
    host.unit(A, RUN_A)
    _events(host, A, 0).unlink()
    code, out = _stop("--run", RUN_A)
    assert (code, host.signalled) == (1, set()), out
    assert "could not tell" in out
    assert _stop("--run", A)[0] == 0
    assert host.signalled == {A}


def test_a_hung_run_directory_does_not_block_stopping_another_build(host: Host) -> None:
    host.unit(A, RUN_A)
    host.unit(B, RUN_B)
    events = _events(host, A, 0)
    events.unlink()
    os.mkfifo(events)
    code, out = _stop("--run", B)
    assert (code, host.signalled) == (0, {B}), out


def test_a_build_that_ends_while_the_question_is_open_is_not_reported_stopped(host: Host) -> None:
    host.unit(A, RUN_A)

    def _ends_then_yes(handle: str) -> bool:
        (host.fake / f"dead-{handle}.service").touch()
        return True

    stopped = dispatch_stop.stop_remote_dispatch("pc2", force=False, grace_seconds=0.1, confirm=_ends_then_yes)
    assert (stopped, host.signalled) == (False, set())


def _stop_after(yes_after: Any) -> bool:
    """Stop the lone unnamed build, doing ``yes_after`` while the question is open."""

    def _confirm(_handle: str) -> bool:
        yes_after()
        return True

    return dispatch_stop.stop_remote_dispatch("pc2", force=False, grace_seconds=0.1, confirm=_confirm)


def test_a_host_that_stops_answering_is_not_reported_stopped(host: Host) -> None:
    host.unit(A, RUN_A)
    assert (_stop_after((host.fake / "nobus").touch), host.signalled) == (False, set())


def test_a_unit_still_starting_is_stopped_by_force(host: Host) -> None:
    host.unit(A, active="activating")
    (host.fake / f"starting-{A}.service").touch()
    code, out = _stop("--run", A, "--force")
    assert (code, host.signalled) == (0, {A}), out


def test_a_hung_write_does_not_hold_back_the_signal(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dispatch_stop, "_REQUEST_BOUND_SECONDS", 1)
    (host.root / "bin" / "mv").write_text("#!/usr/bin/env bash\nsleep 25\n")
    (host.root / "bin" / "mv").chmod(0o755)
    host.unit(A, RUN_A)
    code, out = _stop("--run", A)
    assert (code, host.signalled) == (0, {A}), out


def test_a_closed_connection_does_not_skip_the_remaining_units(host: Host) -> None:
    host.unit(B, RUN_B)
    (host.fake / f"dead-{A}.service").touch()
    script = dispatch_stop.build_stop_units_script([f"{A}.service", f"{B}.service"], force=True, grace_seconds=0.1)
    read_end, write_end = os.pipe()
    os.close(read_end)
    env = {"PATH": f"{host.root / 'bin'}:{os.environ['PATH']}", "XDG_RUNTIME_DIR": str(host.runtime)}
    env |= {"FAKE": str(host.fake), "HOME": str(host.root)}
    with os.fdopen(write_end, "wb") as gone:
        subprocess.run(["bash", "-s"], input=script.encode(), env=env, stdout=gone, timeout=20, check=False)
    assert host.signalled == {B}


def test_one_failed_stop_among_several_fails_the_command(host: Host) -> None:
    host.unit(A, RUN_A)
    host.unit(B, RUN_B)
    (host.fake / f"refuse-{A}.service").touch()
    code, out = _stop("--all", "--force")
    assert (code, host.signalled) == (1, {B}), out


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


def test_a_unit_with_several_runs_stops_whole(host: Host) -> None:
    host.unit(A, RUN_A, RUN_A2, ended=(RUN_A,))
    code, out = _stop("--run", RUN_A2)
    assert (code, host.signalled) == (0, {A}), out


@pytest.mark.parametrize("args", [("--run", A), ("--run", RUN_A), ("--all",)])
def test_every_stop_says_that_the_whole_unit_stops(host: Host, args: tuple[str, ...]) -> None:
    """One registered run says nothing about the releases the unit still has to build."""
    host.unit(A, RUN_A)
    host.unit(B, RUN_B)
    stopped = {A, B} if args == ("--all",) else {A}
    code, out = _stop(*args)
    assert (code, host.signalled) == (0, stopped), out
    assert {unit for unit in (A, B) if f"stopping {unit} stops the whole unit" in out} == stopped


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


def test_a_lone_unit_is_said_to_stop_whole_before_the_question(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    _answer(monkeypatch, tty=True, yes=False)
    host.unit(A, RUN_A)
    code, out = _stop()
    assert (code, host.signalled) == (1, set()), out
    assert out.index("stops the whole unit") < out.index("not stopping")


def test_all_stops_every_build(host: Host) -> None:
    host.unit(A, RUN_A)
    host.unit(B, RUN_B)
    assert _stop("--all")[0] == 0
    assert host.signalled == {A, B}


def test_the_listing_script_only_reads() -> None:
    script = dispatch_stop.build_unit_listing_script()
    for word in ("kill", "systemctl --user stop", "rm ", "mv ", '> "', ">>"):
        assert word not in script


SCOPE, SCOPE_2 = "bakar-build-0123456789.scope", "bakar-build-9876543210.scope"


@pytest.mark.parametrize("args", [("--force",), ()])
def test_a_stop_ends_the_build_beside_its_unit(host: Host, args: tuple[str, ...]) -> None:
    host.unit(A, RUN_A)
    host.unit(B, RUN_B)
    host.links(A, SCOPE)
    host.links(B, SCOPE_2)
    code, out = _stop("--run", A, *args)
    assert (code, host.signalled) == (0, {A, SCOPE}), out


def test_a_scope_that_is_already_gone_does_not_hold_back_the_stop(host: Host) -> None:
    """An earlier release's scope can end between the listing and the stop."""
    host.unit(A, RUN_A)
    host.links(A, SCOPE_2, SCOPE)
    (host.fake / f"dead-{SCOPE_2}").touch()
    code, out = _stop("--run", A, "--force")
    assert (code, host.signalled) == (0, {A, SCOPE}), out


def test_a_build_that_survives_the_stop_fails_it_by_name(host: Host) -> None:
    host.unit(A, RUN_A)
    host.links(A, SCOPE)
    (host.fake / f"refuse-{SCOPE}").touch()
    code, out = _stop("--run", A, "--force")
    assert code == 1, out
    assert host.printed.count(f"{SCOPE} is still running.") == 1
    assert "stop failed on pc2" in out


def test_a_scope_that_outlives_a_drained_unit_is_stopped(host: Host) -> None:
    """The unit is gone after the interrupt, and with it systemd's list of its scopes."""
    host.unit(A, RUN_A)
    host.links(A, SCOPE)
    script = dispatch_stop.build_stop_units_script([f"{A}.service"], force=False, grace_seconds=0.1)
    kill = 'systemctl --user kill --signal=SIGINT "$unit" 2>/dev/null'
    assert script.count(kill) == 1
    drained = script.replace(kill, kill + f'; mv "$FAKE/parts-{A}.service" "$FAKE/collected"')
    assert host.bash(["ssh", "pc2", "bash", "-s"], input=drained).returncode == 0
    assert SCOPE in host.signalled


def test_a_scope_that_appears_during_the_grace_period_is_stopped(host: Host) -> None:
    host.unit(A, RUN_A)
    script = dispatch_stop.build_stop_units_script([f"{A}.service"], force=False, grace_seconds=0.1)
    kill = 'systemctl --user kill --signal=SIGINT "$unit" 2>/dev/null'
    late = script.replace(kill, f'echo {SCOPE} > "$FAKE/parts-{A}.service"')
    assert host.bash(["ssh", "pc2", "bash", "-s"], input=late).returncode == 0
    assert host.signalled == {A, SCOPE}


_KILL = 'systemctl --user kill --signal=SIGINT "$unit" 2>/dev/null'


@pytest.mark.parametrize("survivor", [SCOPE, f"{A}.service"])
def test_processes_that_outlive_a_successful_stop_fail_it(
    host: Host, monkeypatch: pytest.MonkeyPatch, survivor: str
) -> None:
    """systemd gives up on a process in uninterruptible sleep and calls the unit ``failed``."""
    monkeypatch.setattr(dispatch_stop, "_CGROUP_ROOT", str(host.root / "cgroup"))
    (host.root / "cgroup" / survivor).mkdir(parents=True)
    (host.root / "cgroup" / survivor / "cgroup.events").write_text("populated 1\nfrozen 0\n")
    host.unit(A, RUN_A)
    host.links(A, SCOPE)
    code, out = _stop("--run", A, "--force")
    assert code == 1, out
    assert host.printed.count(f"{survivor.removesuffix('.service')} is still running.") == 1
    assert "stop failed on pc2" in out


def test_an_emptied_cgroup_is_not_a_survivor(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dispatch_stop, "_CGROUP_ROOT", str(host.root / "cgroup"))
    (host.root / "cgroup" / SCOPE).mkdir(parents=True)
    (host.root / "cgroup" / SCOPE / "cgroup.events").write_text("populated 0\nfrozen 0\n")
    host.unit(A, RUN_A)
    host.links(A, SCOPE)
    code, out = _stop("--run", A, "--force")
    assert (code, "still running" in host.printed) == (0, False), out


def test_a_later_build_under_the_same_scope_name_is_left_alone(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    """Scope names are stable per directory and machine, so the next build takes the one that just ended."""
    monkeypatch.setattr(dispatch_stop, "_CGROUP_ROOT", str(host.root / "cgroup"))
    (host.root / "cgroup" / SCOPE).mkdir(parents=True)
    (host.root / "cgroup" / SCOPE / "cgroup.events").write_text("populated 1\n")
    host.unit(A, RUN_A)
    host.links(A, SCOPE)
    script = dispatch_stop.build_stop_units_script([f"{A}.service"], force=False, grace_seconds=3)
    # The later build's scope is not part of this unit, so systemd no longer lists one under it.
    reused = script.replace(_KILL, _KILL + f'; echo second > "$FAKE/id-{SCOPE}"; : > "$FAKE/parts-{A}.service"')
    assert host.bash(["ssh", "pc2", "bash", "-s"], input=reused).returncode == 0
    assert SCOPE not in host.signalled
    assert "still running" not in host.printed


def test_a_scope_listed_before_its_id_can_be_read_is_still_stopped(host: Host) -> None:
    """systemd lists a scope under its unit before the scope has started."""
    host.unit(A, RUN_A)
    host.links(A, SCOPE)
    (host.fake / f"id-{SCOPE}").write_text("")
    script = dispatch_stop.build_stop_units_script([f"{A}.service"], force=False, grace_seconds=0.1)
    assert script.count(_KILL) == 1
    # By the time the unit has drained its list is gone, and the scope has an ID.
    started = script.replace(_KILL, _KILL + f'; echo late > "$FAKE/id-{SCOPE}"; : > "$FAKE/parts-{A}.service"')
    assert host.bash(["ssh", "pc2", "bash", "-s"], input=started).returncode == 0
    assert SCOPE in host.signalled


def test_an_unbounded_grace_stops_nothing_while_the_unit_runs(host: Host) -> None:
    host.unit(A, RUN_A)
    host.links(A, SCOPE)
    script = dispatch_stop.build_stop_units_script([f"{A}.service"], force=False, grace_seconds=0)
    assert script.count(_KILL) == 1
    # The unit outlives the interrupt for a moment, then records whether anything was stopped meanwhile.
    drains = script.replace(
        _KILL,
        f'(sleep 0.5; grep -c stop "$FAKE/signals" > "$FAKE/early"; : > "$FAKE/dead-{A}.service") >/dev/null 2>&1 &',
    )
    assert host.bash(["ssh", "pc2", "bash", "-s"], input=drains).returncode == 0
    assert (host.fake / "early").read_text().strip() in ("", "0")
    assert SCOPE in host.signalled
