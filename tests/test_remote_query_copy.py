"""The ``--on`` query commands run a copy of this bakar on the host, or say why they cannot."""

from __future__ import annotations

import shlex
import shutil
import subprocess
from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from bakar.cli import app
from bakar.steps import dispatch_ssh, host_copy
from bakar.steps import remote_dispatch as rd
from bakar.steps.host_copy import CopyProbe, probe
from bakar.steps.host_copy_script import EXIT_COPY_GONE, EXIT_NO_COPY_LOCK, HostBakar
from tests.test_host_copy_script import Host

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

runner = CliRunner()

LOCAL = "bakar 0.39.0 (bbbbbbbbbbbb)"
COPY = "/home/me/.local/share/bakar/dispatch/0123456789abcdef"
READY = CopyProbe(host="pc2", state="ready", copy_dir=COPY)
INSTALLABLE = CopyProbe(host="pc2", state="installable", copy_dir=COPY)
UNAVAILABLE = CopyProbe(host="pc2", state="unavailable", reason="pc2 has no [uv]")
NO_COPY = "bakar could not use a copy of itself on pc2: pc2 has no [uv]\n"
RECORD = '{"state": "succeeded"}\n'

QUERIES = {
    "status": ["status", "run1", "--json"],
    "wait": ["wait", "run1", "--json"],
    "ps": ["ps", "--json"],
    "triage": ["triage", "run1"],
    "report": ["report", "run1"],
    "insights": ["insights", "run1"],
}


def _proc(code: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=code, stdout=out, stderr=err)


def _words(command: str) -> list[str]:
    """The command line of a query; ``log`` takes no positional run."""
    return ["log"] if command == "log" else [command, "run1"]


class Remote:
    """What the look for a copy finds, and the prepared answers of the ssh calls after it."""

    def __init__(self) -> None:
        self.found = READY
        self.install_failure: str | None = None
        self.installs = 0
        self.answers: list[subprocess.CompletedProcess[str]] = []
        self.scripts: list[str] = []
        self.timeouts: list[object] = []
        self.stream_status = 0

    def probe(self, host: str) -> CopyProbe:
        assert host == "pc2"
        return self.found

    def install(self, found: CopyProbe) -> str | None:
        self.installs += 1
        return self.install_failure

    def capture(self, host: str, script: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.scripts.append(script)
        self.timeouts.append(kwargs.get("timeout"))
        return self.answers.pop(0)

    def stream(self, host: str, script: str) -> int:
        self.scripts.append(script)
        return self.stream_status


@pytest.fixture
def remote(monkeypatch: pytest.MonkeyPatch) -> Remote:
    fake = Remote()
    monkeypatch.setattr(host_copy, "probe", fake.probe)
    monkeypatch.setattr(host_copy, "install", fake.install)
    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", fake.capture)
    monkeypatch.setattr(dispatch_ssh, "stream_bash_script", fake.stream)
    monkeypatch.setattr(rd, "_local_bakar_version", lambda: LOCAL)
    return fake


@pytest.mark.parametrize("command", QUERIES)
def test_query_runs_from_the_copy_without_asking_for_the_hosts_own_bakar(remote: Remote, command: str) -> None:
    remote.answers = [_proc(0, RECORD)]

    result = runner.invoke(app, [*QUERIES[command], "--on", "pc2"])

    assert (result.exit_code, result.stderr) == (0, "")
    (script,) = remote.scripts
    head, _, last = script.rstrip("\n").rpartition("\n")
    assert f"{head}\n" == HostBakar(COPY).script("").removesuffix("\n")
    assert last.startswith(f"bakar {command}")


def test_log_streams_from_the_copy(remote: Remote) -> None:
    result = runner.invoke(app, ["log", "--on", "pc2"])

    assert result.exit_code == 0
    (script,) = remote.scripts
    assert script.startswith(HostBakar(COPY).path_lines()[0])
    assert "\nbakar log" in script


def test_missing_copy_is_installed_first(remote: Remote) -> None:
    remote.found = INSTALLABLE
    remote.answers = [_proc(0, RECORD)]

    result = runner.invoke(app, ["status", "run1", "--json", "--on", "pc2"])

    assert (result.exit_code, result.stdout, remote.installs) == (0, RECORD, 1)
    assert remote.scripts == [HostBakar(COPY).script("bakar status --json -- run1")]


def test_unavailable_copy_and_same_bakar_on_the_host_says_nothing(remote: Remote) -> None:
    remote.found = UNAVAILABLE
    remote.answers = [_proc(0, f"{LOCAL}\n"), _proc(0, RECORD)]

    result = runner.invoke(app, ["status", "run1", "--json", "--on", "pc2"])

    assert (result.exit_code, result.stdout, result.stderr) == (0, RECORD, "")
    assert remote.scripts[1] == "bakar status --json -- run1\n"


def test_warning_about_another_build_gives_the_reason(remote: Remote) -> None:
    remote.found = UNAVAILABLE
    remote.answers = [_proc(0, "bakar 0.39.0 (aaaaaaaaaaaa)\n"), _proc(0, RECORD)]

    result = runner.invoke(app, ["status", "run1", "--json", "--on", "pc2"])

    assert (result.exit_code, result.stdout) == (0, RECORD)
    assert "same version, different build" in result.stderr
    assert result.stderr.endswith(NO_COPY)


@pytest.mark.parametrize(
    ("own", "message"),
    [
        (_proc(127), "bakar is not installed"),
        (_proc(1, "", "boom"), "the remote probe failed (ssh exit status 1)"),
        (_proc(0, "bakar 9.9.9 (aaaaaaaaaaaa)\n"), "version mismatch"),
    ],
)
@pytest.mark.parametrize("command", ["status", "wait", "log"])
def test_refusal_gives_the_reason(
    remote: Remote, command: str, own: subprocess.CompletedProcess[str], message: str
) -> None:
    remote.found = UNAVAILABLE
    remote.answers = [own]

    result = runner.invoke(app, [*_words(command), "--on", "pc2"])

    assert (result.exit_code, result.stdout, len(remote.scripts)) == (2, "", 1)
    assert message in result.stderr
    assert result.stderr.endswith(NO_COPY)


def test_failed_install_falls_back_to_the_same_bakar_with_one_line(remote: Remote) -> None:
    remote.found = INSTALLABLE
    remote.install_failure = "the install on pc2 failed with exit status 2: no [solution]"
    remote.answers = [_proc(0, f"{LOCAL}\n"), _proc(0, RECORD)]

    result = runner.invoke(app, ["status", "run1", "--json", "--on", "pc2"])

    assert (result.exit_code, result.stdout) == (0, RECORD)
    assert remote.scripts[1] == "bakar status --json -- run1\n"
    assert result.stderr == f"bakar: pc2 runs its own bakar, because {remote.install_failure}\n"


def test_failed_install_and_another_version_refuses_with_the_reason(remote: Remote) -> None:
    remote.found = INSTALLABLE
    remote.install_failure = "the install on pc2 failed with exit status 2"
    remote.answers = [_proc(0, "bakar 9.9.9 (aaaaaaaaaaaa)\n")]

    result = runner.invoke(app, ["wait", "run1", "--on", "pc2"])

    assert result.exit_code == 2
    assert result.stderr.endswith(f"bakar could not use a copy of itself on pc2: {remote.install_failure}\n")


@pytest.mark.parametrize(("command", "code"), [("status", 2), ("wait", 3), ("log", 2)])
@pytest.mark.parametrize("reason", ["", "ssh: no route\nto host"])
def test_unreachable_host_is_a_transport_failure(remote: Remote, command: str, code: int, reason: str) -> None:
    remote.found = CopyProbe(host="pc2", state="unreachable", reason=reason)

    result = runner.invoke(app, [*_words(command), "--on", "pc2"])

    assert (result.exit_code, result.stdout, remote.scripts) == (code, "", [])
    shown = f"{reason}\n" if reason else ""
    assert result.stderr == f"{shown}ssh to pc2 failed (ssh exit status 255)\n"


def test_host_lost_during_the_check_of_its_own_bakar_is_a_transport_failure(remote: Remote) -> None:
    remote.found = UNAVAILABLE
    remote.answers = [_proc(255, "", "ssh: gone\n")]

    result = runner.invoke(app, ["wait", "run1", "--on", "pc2"])

    assert result.exit_code == 3
    assert result.stderr == "ssh: gone\nssh to pc2 failed (ssh exit status 255)\n"


@pytest.mark.parametrize(("command", "code"), [("status", 2), ("wait", 3)])
@pytest.mark.parametrize("status", [EXIT_COPY_GONE, EXIT_NO_COPY_LOCK])
def test_copy_that_went_away_is_an_unknown_outcome(remote: Remote, command: str, code: int, status: int) -> None:
    line = f"bakar: the copy {COPY} is gone; run the command again\n"
    remote.answers = [_proc(status, "", line)]

    result = runner.invoke(app, [command, "run1", "--json", "--on", "pc2"])

    assert (result.exit_code, result.stdout, result.stderr) == (code, "", line)


@pytest.mark.parametrize("status", [EXIT_COPY_GONE, EXIT_NO_COPY_LOCK])
def test_stream_from_a_copy_that_went_away(remote: Remote, status: int) -> None:
    remote.stream_status = status

    result = runner.invoke(app, ["log", "--on", "pc2"])

    assert result.exit_code == 2


def test_stream_from_the_hosts_own_bakar_keeps_its_status(remote: Remote) -> None:
    remote.found = UNAVAILABLE
    remote.answers = [_proc(0, f"{LOCAL}\n")]
    remote.stream_status = EXIT_COPY_GONE

    assert runner.invoke(app, ["log", "--on", "pc2"]).exit_code == EXIT_COPY_GONE


@pytest.mark.skipif(shutil.which("flock") is None, reason="needs flock")
def test_ps_installs_the_copy_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host = Host(tmp_path)
    # Its default home has a quote in the path, which a copy does not accept.
    home = tmp_path / "home"
    home.mkdir()
    host.env["HOME"] = str(home)
    local_bin = tmp_path / "local-bin"
    local_bin.mkdir()
    env = shlex.join(f"{name}={value}" for name, value in host.env.items())
    ssh = local_bin / "ssh"
    ssh.write_text(f"#!/bin/sh\nexec {shutil.which('env')} -i {env} {shutil.which('bash')} -s\n")
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", str(local_bin))
    monkeypatch.setattr(host_copy, "probe", probe)

    first = runner.invoke(app, ["ps", "--on", "pc2"])
    second = runner.invoke(app, ["ps", "--on", "pc2"])

    assert (first.exit_code, first.stdout) == (0, "copy bakar\n"), first.stderr
    assert first.stderr.startswith("installing bakar ")
    assert (second.exit_code, second.stdout, second.stderr) == (0, "copy bakar\n", "")
    assert len(host.uv_calls("tool", "install")) == 1


def _timed_out() -> subprocess.CompletedProcess[str]:
    result = dispatch_ssh.CaptureTimedOut(["ssh"], 255, "", "could not reach pc2: no response within 60s")
    result.timeout = 60.0
    return result


@pytest.mark.parametrize(("found", "limit"), [(READY, 90.0), (UNAVAILABLE, 30.0)])
def test_a_query_from_a_copy_outlasts_the_wait_for_its_lock(remote: Remote, found: CopyProbe, limit: float) -> None:
    remote.found = found
    remote.answers = [_proc(0, RECORD)] if found is READY else [_proc(0, f"{LOCAL}\n"), _proc(0, RECORD)]

    result = runner.invoke(app, ["status", "run1", "--json", "--on", "pc2"])

    assert result.exit_code == 0
    assert remote.timeouts[-1] == limit


def test_a_slow_look_for_a_copy_is_not_called_an_ssh_failure(remote: Remote, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_copy, "probe", probe)
    remote.answers = [_timed_out()]

    result = runner.invoke(app, ["status", "run1", "--on", "pc2"])

    assert result.exit_code == 2
    assert result.stderr == "pc2 did not answer the look for a copy of bakar within 60s\n"


def test_a_slow_check_of_the_hosts_own_bakar_is_not_called_an_ssh_failure(remote: Remote) -> None:
    remote.found = UNAVAILABLE
    remote.answers = [_timed_out()]

    result = runner.invoke(app, ["status", "run1", "--on", "pc2"])

    assert result.exit_code == 2
    assert result.stderr == "pc2 did not answer the check of its bakar within 60s\n"
