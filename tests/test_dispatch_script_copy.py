"""The build and query scripts of an ``--on`` dispatch, when they run a copy of bakar.

Each script runs through ``bash -s``, as ssh delivers it, against stand-ins for the
copy, for the host's own bakar and for ``systemd-run``. The last one starts a unit
as the user manager does: detached, with only the variables it was given and
without any descriptor of the script.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

import bakar
from bakar.steps.dispatch_script import (
    _NO_UNIT_EXIT,
    _NO_UNIT_MARKER,
    RemoteScriptSpec,
    build_query_script,
    build_remote_script,
)
from bakar.steps.host_copy_script import COPY_MARKER, EXIT_COPY_GONE, HOST_OWN, HostBakar, copy_lock_path

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(shutil.which("flock") is None, reason="needs flock"),
]

UNIT = "bakar-dispatch-20260716-120000-aabbcc"
FORMS = ("unit", "fallback", "query")
BUILD_STATUS = 7

# Logs what it sees at each call: the check for a usable manager, then the launch.
FAKE_SYSTEMD_RUN = f"""\
#!{sys.executable}
import json, os, subprocess, sys

options, command = sys.argv[1:], []
if "--" in options:
    split = options.index("--")
    options, command = options[:split], options[split + 1:]
with open(os.environ["CALLS"], "a") as calls:
    calls.write(json.dumps({{
        "command": command,
        "path": os.environ["PATH"].split(":")[0],
        "lock_open": os.path.exists("/proc/self/fd/6"),
        "lock_file": os.path.exists(os.environ["COPY_LOCK"]),
    }}) + "\\n")
if os.environ.get("NO_MANAGER"):
    sys.exit(1)
if command != ["true"]:
    names = [option.removeprefix("--setenv=") for option in options if option.startswith("--setenv=")]
    env = dict(name.split("=", 1) if "=" in name else (name, os.environ[name]) for name in names)
    subprocess.Popen(
        [word.replace("$$", "$") for word in command],
        env=env, start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
"""

# Starts a program that outlives it, as a build starts a daemon, and ends when told to.
COPY_BAKAR = f"""\
#!{sys.executable}
import json, os, pathlib, subprocess, sys, time

here = pathlib.Path({{here!r}})
child = subprocess.Popen(
    ["sleep", "60"], start_new_session=True,
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
print("copy ran", *sys.argv[1:], flush=True)
(here / "started.tmp").write_text(json.dumps({{{{"child": child.pid, "cwd": os.getcwd()}}}}))
(here / "started.tmp").rename(here / "started")
deadline = time.monotonic() + 30
while not (here / "finish").exists() and time.monotonic() < deadline:
    time.sleep(0.02)
sys.exit({BUILD_STATUS})
"""


def _program(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


def _wait_for(condition: Callable[[], object], what: str) -> None:
    deadline = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.02)


class Host:
    """A host with its own bakar and a ready copy, below ``tmp``."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        # Quotes, blanks and a dollar sign, which systemd-run would expand.
        self.copy = tmp / "it's $HOME data" / "0.46.0-abc"
        self.lock = copy_lock_path(str(self.copy))
        self.build_lock = str(tmp / "build.lock")
        self.log = tmp / f"{UNIT}.log"
        self.rc = tmp / f"{UNIT}.log.rc"
        self.output = tmp / "output"
        self.processes: list[subprocess.Popen[bytes]] = []
        _program(self.copy / "bin" / "bakar", COPY_BAKAR.format(here=str(tmp)))
        _program(self.copy / "tools/bakar/bin/python", "#!/bin/sh\n")
        (self.copy / COPY_MARKER).write_text("{}")
        _program(tmp / "bin" / "bakar", "#!/bin/sh\necho the host\\'s own ran\n")
        _program(tmp / "bin" / "systemd-run", FAKE_SYSTEMD_RUN)
        _program(tmp / "bin" / "loginctl", "#!/bin/sh\necho yes\n")

    def spec(self) -> RemoteScriptSpec:
        guard = shlex.join(["bash", "-c", 'exec 9>>"$0"; flock -s 9; exec "$@"', self.build_lock])
        return RemoteScriptSpec(
            remote_argv=["build", "100% $x"],
            cwd=self.tmp,
            env_vars={},
            sccache_off=True,
            guard=guard,
            host_bakar=HostBakar(str(self.copy)),
        )

    def start(self, form: str, spec: RemoteScriptSpec | None = None) -> subprocess.Popen[bytes]:
        spec = spec or self.spec()
        script = build_query_script(spec) if form == "query" else build_remote_script(spec, unit=UNIT)
        script_file = self.tmp / "script"
        script_file.write_text(script)
        env = {
            "PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}",
            "HOME": str(self.tmp),
            "USER": "someone",
            "XDG_RUNTIME_DIR": str(self.tmp),
            "CALLS": str(self.tmp / "calls"),
            "COPY_LOCK": self.lock,
            **({"NO_MANAGER": "1"} if form == "fallback" else {}),
        }
        with script_file.open("rb") as stdin, self.output.open("wb") as output:
            process = subprocess.Popen(
                ["bash", "-s"], stdin=stdin, stdout=output, stderr=subprocess.STDOUT, env=env, start_new_session=True
            )
        self.processes.append(process)
        return process

    def status(self, form: str, process: subprocess.Popen[bytes]) -> int:
        """Return the status of the command: the script's own, or the one the unit recorded."""
        returncode = process.wait(timeout=30)
        if form != "unit":
            return returncode
        assert returncode == 0, self.output.read_text()
        _wait_for(lambda: self.rc.exists() and self.rc.read_text(), "the unit's status file")
        return int(self.rc.read_text())

    def printed(self, form: str) -> str:
        return (self.log if form == "unit" else self.output).read_text()

    def calls(self) -> list[dict]:
        return [json.loads(line) for line in (self.tmp / "calls").read_text().splitlines()]

    def child(self) -> int:
        return json.loads((self.tmp / "started").read_text())["child"]

    def close(self) -> None:
        (self.tmp / "finish").touch()
        for process in self.processes:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        if (self.tmp / "started").exists():
            os.killpg(self.child(), signal.SIGKILL)


@pytest.fixture
def host(tmp_path: Path) -> Iterator[Host]:
    host = Host(tmp_path)
    yield host
    host.close()


def _is_free(lock: str) -> bool:
    return subprocess.run(["flock", "-n", "-x", lock, "true"], check=False, timeout=30).returncode == 0


@pytest.mark.parametrize("form", FORMS)
def test_the_copy_is_locked_exactly_as_long_as_its_bakar_runs(host: Host, form: str) -> None:
    process = host.start(form)
    _wait_for((host.tmp / "started").exists, "the copy's bakar")
    assert not _is_free(host.lock)
    assert not _is_free(host.build_lock)

    (host.tmp / "finish").touch()
    assert host.status(form, process) == BUILD_STATUS
    assert "copy ran build 100% $x\n" in host.printed(form)
    assert "own ran" not in host.printed(form)
    # The program it started is still there and holds neither lock.
    os.kill(host.child(), 0)
    assert _is_free(host.lock)
    assert _is_free(host.build_lock)


@pytest.mark.parametrize("form", FORMS)
def test_a_copy_that_is_gone_ends_the_command_with_its_own_status(host: Host, form: str) -> None:
    (host.copy / COPY_MARKER).unlink()
    process = host.start(form)
    assert host.status(form, process) == EXIT_COPY_GONE
    assert f"bakar: the copy {host.copy} is gone" in host.printed(form)
    assert "ran" not in host.printed(form)
    assert not (host.tmp / "started").exists()


def test_the_launch_part_sets_the_path_and_never_opens_the_lock(host: Host) -> None:
    (host.tmp / "finish").touch()
    assert host.status("unit", host.start("unit")) == BUILD_STATUS
    check, launch = host.calls()
    assert check["command"] == ["true"]
    assert launch["command"][:2] == ["bash", "-c"]
    # systemd-run expands a single dollar sign in the payload.
    assert "$" not in launch["command"][2].replace("$$", "")
    for call in (check, launch):
        assert call["path"] == f"{host.copy}/bin"
        assert not call["lock_open"]
        assert not call["lock_file"]


def test_a_detached_dispatch_without_a_user_manager_takes_no_lock(host: Host) -> None:
    process = host.start("fallback", replace(host.spec(), detach=True))
    assert process.wait(timeout=30) == _NO_UNIT_EXIT
    assert _NO_UNIT_MARKER in host.output.read_text()
    assert not Path(host.lock).exists()
    assert not (host.tmp / "started").exists()


def test_the_scripts_for_the_hosts_own_bakar_are_unchanged() -> None:
    spec = RemoteScriptSpec(
        remote_argv=["build", "a b"], cwd=Path("/ws"), env_vars={"KAS_X": "1"}, sccache_off=False, guard="nice"
    )
    assert spec.host_bakar == HOST_OWN
    assert build_query_script(spec) == "cd /ws || exit 1\nexport KAS_X=1 || exit 1\nexec nice bakar build 'a b'"

    lines = build_remote_script(spec, unit="u").splitlines()
    assert lines[:3] == [
        "cd /ws || exit 1",
        'echo "BAKAR_DISPATCH_START=$(date -u +%Y%m%d-%H%M%S)"',
        "export KAS_X=1 || exit 1",
    ]
    assert lines[3].startswith("if command -v systemd-run ")
    assert lines[-2:] == ["fi", "exec nice bakar build 'a b'"]
    log = '"$$XDG_RUNTIME_DIR"/u.log'
    payload = f"nice bakar build 'a b' >{log} 2>&1; rc=$$?; printf '%s\\n' \"$$rc\" >{log}.rc; exit $$rc"
    assert lines[-3].endswith(f" -- bash -c {shlex.quote(payload)}")


def test_no_code_of_bakar_hands_its_descriptors_to_a_program_it_starts() -> None:
    """``subprocess`` closes the copy lock in a child unless it is told not to; these calls would keep it open."""
    leaks = []
    for path in Path(bakar.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call):
                continue
            keeps = any(
                word.arg == "close_fds" and not (isinstance(word.value, ast.Constant) and word.value.value is True)
                for word in node.keywords
            )
            if keeps or re.fullmatch(r"os\.(system|fork|forkpty|spawn\w+|posix_spawnp?)", ast.unparse(node.func)):
                leaks.append(f"{path}:{node.lineno}")
    assert leaks == []
