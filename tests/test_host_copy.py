"""Which bakar an ``--on`` command runs on the host: the look, the install and the fallback.

ssh is replaced by a function that records each script and gives a prepared answer.
"""

from __future__ import annotations

import io
import json
import shlex
import shutil
import socket
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from rich.console import Console

from bakar import self_package
from bakar.self_package import SelfPackage, SelfPackError
from bakar.steps import dispatch_ssh, host_copy
from bakar.steps.host_copy import CopyProbe, install, plan_line, probe, settle, stopped_before_start
from bakar.steps.host_copy_script import HOST_OWN, HostBakar, install_script, probe_script

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

PACKAGE = SelfPackage(
    label="bakar 1.0 (0123456789ab)",
    identity="0123456789ab",
    python="3.15",
    pins=("click==8.4",),
    dist_version="1.0",
    files=(("__init__.py", b"x = 1\n"),),
    metadata=b"Metadata-Version: 2.4\nName: bakar\nVersion: 1.0\n",
    entry_points=b"[console_scripts]\nbakar = bakar.cli:main\n",
)
ROOT = "/home/me/.local/share/bakar/dispatch"
COPY = f"{ROOT}/{PACKAGE.key}"
READY = CopyProbe(host="pc2", state="ready", copy_dir=COPY)
INSTALLABLE = CopyProbe(host="pc2", state="installable", copy_dir=COPY)
UNAVAILABLE = CopyProbe(host="pc2", state="unavailable", reason="pc2 has no uv")
UNREACHABLE = CopyProbe(host="pc2", state="unreachable", reason="ssh: no route\nto host")


@dataclass
class Ssh:
    """Stands in for ``dispatch_ssh._ssh_bash_capture``."""

    returncode: int = 0
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    calls: list[tuple[str, str, float | None]] = field(default_factory=list)

    def __call__(
        self, host: str, script: str, *, batch_mode: bool = True, timeout: float | None = 60
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append((host, script, timeout))
        if self.timed_out:
            result = dispatch_ssh.CaptureTimedOut(["ssh"], 255, "", "could not reach pc2")
            result.timeout = float(timeout or 0)
            return result
        return subprocess.CompletedProcess(["ssh"], self.returncode, self.stdout, self.stderr)


@pytest.fixture
def ssh(monkeypatch: pytest.MonkeyPatch) -> Ssh:
    fake = Ssh()
    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", fake)
    monkeypatch.setattr(self_package, "running", lambda: PACKAGE)
    return fake


@pytest.fixture
def printed(monkeypatch: pytest.MonkeyPatch) -> io.StringIO:
    out = io.StringIO()
    monkeypatch.setattr(dispatch_ssh, "console", Console(file=out, width=40))
    return out


def _answer(state: str, *missing: str, root: str = ROOT) -> str:
    lines = [f"BAKAR_COPY_ROOT={root}", f"BAKAR_COPY={state}", *(f"BAKAR_MISSING={name}" for name in missing)]
    return "\n".join(lines) + "\n"


def test_probe_ready(ssh: Ssh) -> None:
    ssh.stdout = _answer("ready")

    assert probe("pc2") == READY
    assert ssh.calls == [("pc2", probe_script(PACKAGE.key, "3.15"), 60)]


def test_probe_installable(ssh: Ssh) -> None:
    ssh.stdout = _answer("absent")

    assert probe("pc2") == INSTALLABLE


def test_probe_accepts_output_of_a_login_shell_before_the_answer(ssh: Ssh) -> None:
    ssh.stdout = "welcome to pc2\n" + _answer("ready")

    assert probe("pc2") == READY


def test_probe_missing_tools(ssh: Ssh) -> None:
    ssh.stdout = _answer("absent", "uv", "flock")

    found = probe("pc2")

    assert found == CopyProbe(host="pc2", state="unavailable", reason="pc2 has no uv and no flock")


def test_probe_reads_what_the_real_script_prints(ssh: Ssh, tmp_path: Path) -> None:
    bash = shutil.which("bash")
    assert bash is not None
    script = probe_script(PACKAGE.key, PACKAGE.python)
    # An empty PATH: the script finds none of the tools an install needs.
    env = {"XDG_DATA_HOME": "/data", "PATH": str(tmp_path)}
    ssh.stdout = subprocess.run(
        [bash, "-s"], input=script, env=env, capture_output=True, text=True, check=True, start_new_session=True
    ).stdout

    assert probe("pc2").reason == "pc2 has no uv and no flock and no base64"


def test_probe_missing_python_names_the_command_that_installs_it(ssh: Ssh) -> None:
    ssh.stdout = _answer("absent", "base64", "python3.15")

    found = probe("pc2")

    assert found.state == "unavailable"
    assert found.copy_dir is None
    assert "no base64" in found.reason
    assert "no Python 3.15" in found.reason
    assert "uv python install 3.15" in found.reason


@pytest.mark.parametrize("host", ["-x", "", "a b", "-oProxyCommand=touch /tmp/x"])
def test_probe_starts_no_process_for_an_unsafe_host(monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("a process was started")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(self_package, "running", forbidden)

    found = probe(host)

    assert found.state == "unavailable"
    assert "invalid host" in found.reason


def test_probe_a_bakar_that_cannot_be_packed(ssh: Ssh, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> SelfPackage:
        raise SelfPackError("the running bakar has no install metadata")

    monkeypatch.setattr(self_package, "running", broken)

    found = probe("pc2")

    assert (found.state, found.reason) == ("unavailable", "the running bakar has no install metadata")
    assert ssh.calls == []


def test_probe_unreachable(ssh: Ssh) -> None:
    ssh.returncode = 255
    ssh.stderr = "ssh: connect to host pc2: No route to host\n"

    found = probe("pc2")

    assert (found.state, found.reason) == ("unreachable", "ssh: connect to host pc2: No route to host")


@pytest.mark.parametrize(
    "stdout",
    [
        "",
        "hello\n",
        f"BAKAR_COPY_ROOT={ROOT}\n",
        f"BAKAR_COPY_ROOT={ROOT}\nBAKAR_COPY=rea",
        f"BAKAR_COPY_ROOT={ROOT}\nBAKAR_COPY=ready",
        f"BAKAR_COPY_ROOT={ROOT}\nBAKAR_COPY=absent\nBAKAR_MISS",
        f"BAKAR_COPY_ROOT={ROOT}\nBAKAR_COPY=absent\nBAKAR_MISSING=u",
        "BAKAR_COPY=ready\n",
        f"BAKAR_COPY_ROOT={ROOT}\nnoise\nBAKAR_COPY=ready\n",
        _answer("ready", "uv"),
        _answer("perhaps"),
        _answer("absent", "something"),
        _answer("absent", "python3.99"),
    ],
)
def test_probe_unexpected_answer(ssh: Ssh, stdout: str) -> None:
    ssh.stdout = stdout

    found = probe("pc2")

    assert (found.state, found.copy_dir) == ("unavailable", None)
    assert "unexpected answer" in found.reason


def test_probe_an_answer_with_a_failing_status_does_not_count(ssh: Ssh) -> None:
    ssh.stdout = _answer("ready")
    ssh.stderr = "bash: broken\n"
    ssh.returncode = 1

    found = probe("pc2")

    assert found.state == "unavailable"
    assert "exit status 1: bash: broken" in found.reason


@pytest.mark.parametrize("root", ["/x; reboot", "/x y", "/$(id)", "relative/x", "", "/", "/x\r", "/x\nfoo", "/é"])
@pytest.mark.parametrize("state", ["ready", "absent"])
def test_probe_refuses_a_root_a_shell_would_read(ssh: Ssh, root: str, state: str) -> None:
    ssh.stdout = _answer(state, root=root)

    found = probe("pc2")

    assert (found.state, found.copy_dir) == ("unavailable", None)
    assert "unexpected answer" in found.reason


def test_install_sends_the_script_with_its_limits(ssh: Ssh, printed: io.StringIO) -> None:
    before = datetime.now(UTC) - timedelta(seconds=1)

    assert install(INSTALLABLE) is None

    assert printed.getvalue() == f"installing {PACKAGE.label} on pc2\n"
    [(host, script, timeout)] = ssh.calls
    assert (host, timeout) == ("pc2", 600)
    assert "flock -w 540 -x" in script
    [marker] = [
        word
        for line in script.splitlines()
        if line.endswith('> "$marker.tmp"')
        for word in shlex.split(line)
        if word.startswith("{")
    ]
    assert script == install_script(COPY, PACKAGE, marker, lock_wait_seconds=540)
    assert "\n" not in marker
    record = json.loads(marker)
    installed_at = datetime.fromisoformat(record.pop("installed_at"))
    assert installed_at.utcoffset() == timedelta(0)
    assert before <= installed_at <= datetime.now(UTC)
    assert record == {
        "key": PACKAGE.key,
        "label": PACKAGE.label,
        "identity": PACKAGE.identity,
        "python": "3.15",
        "source_host": socket.gethostname(),
    }


def test_install_timeout_says_it_may_still_run(ssh: Ssh, printed: io.StringIO) -> None:
    ssh.timed_out = True

    reason = install(INSTALLABLE)

    assert reason is not None
    assert "600 s" in reason
    assert "may still be running on pc2" in reason


@pytest.mark.parametrize(
    ("status", "stderr", "expected"),
    [
        (13, "bakar: the copy /x is locked by another install or a prune; waited 540 s\n", "waited 540 s"),
        (
            14,
            "a warning\nbakar: the installed copy differs: click 8.3, expected 8.4\n",
            "the installed copy differs: click 8.3, expected 8.4",
        ),
        (14, "Traceback\n", "Traceback"),
        (1, "", "exit status 1"),
        (255, "Connection closed\n", "Connection closed"),
    ],
)
def test_install_failure_reason(ssh: Ssh, printed: io.StringIO, status: int, stderr: str, expected: str) -> None:
    ssh.returncode = status
    ssh.stderr = stderr

    reason = install(INSTALLABLE)

    assert reason is not None
    assert expected in reason
    assert "a warning" not in reason


def test_install_failure_gives_the_first_five_lines_of_uv(ssh: Ssh, printed: io.StringIO) -> None:
    ssh.returncode = 1
    ssh.stderr = "\x1b[31merror\x1b[0m: l1\n\n  l2\nl3\nl4\nl5\nl6\n"

    reason = install(INSTALLABLE)

    assert reason is not None
    assert reason.endswith("error: l1 l2 l3 l4 l5")


def _never(reason: str) -> bool:
    raise AssertionError(f"own_ok was called: {reason}")


def test_settle_ready_installs_nothing(ssh: Ssh) -> None:
    assert settle(READY, _never) == HostBakar(COPY)
    assert ssh.calls == []


def test_settle_installs_a_missing_copy(ssh: Ssh, printed: io.StringIO) -> None:
    assert settle(INSTALLABLE, _never) == HostBakar(COPY)
    assert len(ssh.calls) == 1


def test_settle_unreachable_asks_nobody(ssh: Ssh) -> None:
    assert settle(UNREACHABLE, _never) is None
    assert ssh.calls == []


@pytest.mark.parametrize(("own_ok", "expected"), [(True, HOST_OWN), (False, None)])
def test_settle_unavailable_leaves_it_to_own_ok(
    ssh: Ssh, printed: io.StringIO, own_ok: bool, expected: HostBakar | None
) -> None:
    reasons: list[str] = []

    def answer(reason: str) -> bool:
        reasons.append(reason)
        return own_ok

    assert settle(UNAVAILABLE, answer) == expected
    assert reasons == ["pc2 has no uv"]
    assert ssh.calls == []
    assert printed.getvalue() == ""


@pytest.mark.parametrize(("own_ok", "expected"), [(True, HOST_OWN), (False, None)])
def test_settle_after_a_failed_install(
    ssh: Ssh, printed: io.StringIO, own_ok: bool, expected: HostBakar | None
) -> None:
    ssh.returncode = 1
    ssh.stderr = "error: [red]no solution\n"
    reasons: list[str] = []

    def answer(reason: str) -> bool:
        reasons.append(reason)
        return own_ok

    assert settle(INSTALLABLE, answer) == expected

    [reason] = reasons
    assert "error: [red]no solution" in reason
    said = f"bakar: pc2 runs its own bakar, because {reason}\n"
    assert printed.getvalue() == f"installing {PACKAGE.label} on pc2\n" + (said if own_ok else "")


def test_settle_passes_an_exception_through(ssh: Ssh) -> None:
    def answer(reason: str) -> bool:
        raise RuntimeError(reason)

    with pytest.raises(RuntimeError, match="pc2 has no uv"):
        settle(UNAVAILABLE, answer)


def test_plan_line(ssh: Ssh) -> None:
    ready, installable = plan_line(READY), plan_line(INSTALLABLE)

    for line in (ready, installable):
        assert PACKAGE.label in line
        assert COPY in line
    assert "to be installed" not in ready
    assert "to be installed" in installable
    assert "the host's own bakar stays unchanged" in installable
    assert plan_line(UNAVAILABLE) == "the host's own bakar, because pc2 has no uv"
    assert plan_line(UNREACHABLE) == "the host's own bakar, because ssh: no route to host"


@pytest.mark.parametrize("status", [11, 12])
def test_stopped_before_start(status: int) -> None:
    line = f"bakar: the copy {COPY} is gone; run the command again"
    result = subprocess.CompletedProcess(["ssh"], status, "", f"a banner\n{line}\n")

    assert stopped_before_start(result, HostBakar(COPY)) == line
    assert stopped_before_start(result, HOST_OWN) is None


def test_stopped_before_start_without_its_line_still_names_the_copy() -> None:
    line = stopped_before_start(subprocess.CompletedProcess(["ssh"], 11, "", ""), HostBakar(COPY))

    assert line is not None
    assert COPY in line
    assert "run the command again" in line


@pytest.mark.parametrize("status", [0, 1, 13, 255])
def test_a_command_that_started(status: int) -> None:
    result = subprocess.CompletedProcess(["ssh"], status, "", "bakar: the copy x\n")

    assert stopped_before_start(result, HostBakar(COPY)) is None


def test_the_suite_answers_for_every_host(monkeypatch: pytest.MonkeyPatch) -> None:
    # What a test of another module gets, also after it undid its own patches.
    monkeypatch.undo()

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("a process was started")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(subprocess, "Popen", forbidden)
        found = host_copy.probe("pc2")

    assert (found.host, found.state) == ("pc2", "unavailable")
    assert found.reason
