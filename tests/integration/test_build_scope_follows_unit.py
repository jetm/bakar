"""A build's scope ends with the unit it was started in, against the real systemd user manager.

Skips where no user manager is reachable. Run explicitly with:

    uv run pytest tests/integration/test_build_scope_follows_unit.py -v --no-cov

Every unit started here runs a shell loop, carries a random name and is stopped in teardown.
"""

from __future__ import annotations

import contextlib
import os
import secrets
import signal
import subprocess
import time
from typing import TYPE_CHECKING

import pytest

from bakar import build_scope, detach_records
from bakar.steps import dispatch_stop
from tests.test_build_scope import _cfg, _FakeLog

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

pytestmark = [pytest.mark.integration, pytest.mark.real_home]

# Ends on SIGKILL only, as bitbake's server does for its first 30 seconds. It
# gives up after about two minutes, so a leaked copy cannot hold up a shutdown.
_STUBBORN = ["bash", "-c", "trap '' TERM; for _ in {1..1200}; do sleep 0.1; done"]


def _systemctl(*args: str) -> str:
    done = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=20, check=False)
    return done.stdout.strip()


def _state(name: str) -> str:
    return _systemctl("is-active", name)


def _wait_for(condition: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail(f"timed out waiting for {what}")
        time.sleep(0.05)


@pytest.fixture
def linked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, str]]:
    """A running unit whose front end has started a stubborn build; yields (unit, scope)."""
    if not build_scope.systemd_run_available():
        pytest.skip("no systemd user manager is reachable")
    unit = detach_records.new_unit_name()
    monkeypatch.setitem(detach_records._state, "unit", unit)
    # The name of the scope comes from the workspace, so this one is not shared with any build.
    argv = build_scope.wrap_build_command(
        _STUBBORN, _cfg(tmp_path / secrets.token_hex(4)), _FakeLog(), unit_suffix="build"
    )
    scope = build_scope.unit_from_command(argv)
    assert scope is not None
    front_end = ["bash", "-c", 'setsid "$@" & wait', "front-end", *argv]
    subprocess.run(
        ["systemd-run", "--user", "--quiet", "--collect", f"--unit={unit}", "--property=Type=exec", "--", *front_end],
        check=True,
        timeout=20,
    )
    try:
        _wait_for(lambda: _state(scope) == "active", "the build's scope")
        yield unit, scope
    finally:
        for name in (f"{unit}.service", scope):
            _systemctl("kill", "--signal=SIGKILL", name)
            _systemctl("stop", name)


def test_the_remote_stop_script_returns_when_the_build_is_gone(linked: tuple[str, str]) -> None:
    unit, scope = linked
    script = dispatch_stop.build_stop_units_script([f"{unit}.service"], force=True, grace_seconds=0)
    started = time.monotonic()
    done = subprocess.run(["bash", "-s"], input=script, capture_output=True, text=True, timeout=25, check=False)
    assert (done.returncode, _state(f"{unit}.service"), _state(scope)) == (0, "inactive", "inactive"), done
    assert time.monotonic() - started < 15


def test_a_unit_that_ends_by_itself_leaves_its_build_running(linked: tuple[str, str]) -> None:
    unit, scope = linked
    _systemctl("kill", "--signal=SIGKILL", f"{unit}.service")
    _wait_for(lambda: _state(f"{unit}.service") != "active", "the front end to end")
    time.sleep(0.5)
    assert _state(scope) == "active"


def test_processes_that_survive_the_stop_are_reported(tmp_path: Path) -> None:
    """``KillMode=none`` stands in for a process that ignores SIGKILL: the stop succeeds and it lives on."""
    if not build_scope.systemd_run_available():
        pytest.skip("no systemd user manager is reachable")
    unit = detach_records.new_unit_name()
    scope = f"bakar-test-{secrets.token_hex(6)}.scope"
    pid_file = tmp_path / "pid"
    # In a file, because systemd-run rewrites "$$" in its arguments.
    survivor = tmp_path / "survivor.sh"
    survivor.write_text(f"echo $$ > {pid_file}\nexec sleep 60\n")
    subprocess.run(
        ["systemd-run", "--user", "--quiet", "--collect", f"--unit={unit}", "--property=Type=exec", "--",
         "bash", "-c", 'setsid "$@" & wait', "front-end",
         "systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={scope}",
         f"--property=PartOf={unit}.service", "--property=KillMode=none", "--",
         "bash", str(survivor)],
        check=True, timeout=20,
    )  # fmt: skip
    try:
        _wait_for(lambda: _state(scope) == "active" and pid_file.is_file() and pid_file.stat().st_size > 0, "the scope")
        script = dispatch_stop.build_stop_units_script([f"{unit}.service"], force=True, grace_seconds=0)
        done = subprocess.run(["bash", "-s"], input=script, capture_output=True, text=True, timeout=25, check=False)
        assert (done.returncode, f"{scope} is still running." in done.stdout) == (1, True), done
    finally:
        if pid_file.is_file() and pid_file.stat().st_size > 0:
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
        for name in (f"{unit}.service", scope):
            _systemctl("stop", name)
