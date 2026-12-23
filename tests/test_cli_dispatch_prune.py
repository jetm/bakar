"""``bakar dispatch prune HOST``.

A stand-in ``ssh``, first on PATH, runs the script it receives in the test's own
home, so the real transport, the real script and real directories are used.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from bakar import self_package
from bakar.commands._app import app
from bakar.steps import dispatch_ssh
from bakar.steps.host_copy_prune import prune_script
from bakar.steps.host_copy_script import COPY_MARKER, copy_lock_path

if TYPE_CHECKING:
    from click.testing import Result
    from typer.testing import CliRunner

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(shutil.which("flock") is None, reason="needs flock"),
]

HOST = "builder.invalid"
OLD = "0123456789abcdef"
OLDER = "f" * 16


@dataclass
class Host:
    """The pretend build host: its copies and what its ``ssh`` does."""

    bin: Path
    runner: CliRunner

    @property
    def root(self) -> Path:
        return Path.home() / ".local/share/bakar/dispatch"

    @property
    def calls(self) -> Path:
        return self.bin / "calls"

    def ssh(self, body: str) -> None:
        path = self.bin / "ssh"
        path.write_text(f'#!/bin/bash\nprintf "%s\\n" "$*" >> {self.calls}\n{body}\n')
        path.chmod(0o755)

    def copy(self, key: str, **marker: object) -> Path:
        path = self.root / key
        path.mkdir(parents=True)
        (path / "wheel").write_bytes(os.urandom(4096))
        if marker:
            (path / COPY_MARKER).write_text(json.dumps(marker))
        return path

    def prune(self, *args: str) -> Result:
        return self.runner.invoke(app, ["dispatch", "prune", *args])


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner: CliRunner) -> Host:
    bin_dir = tmp_path / "ssh-bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    found = Host(bin_dir, runner)
    found.ssh("exec bash -s")
    return found


def _line(result: Result, name: str) -> str:
    [line] = [line for line in result.stderr.splitlines() if name in line]
    return line


def test_a_preview_lists_every_copy_and_removes_nothing(host: Host) -> None:
    current = host.copy(self_package.running().key, label="bakar 2.0 (bbb)", installed_at="2026-02-02T00:00:00+00:00")
    old = host.copy(OLD, label="bakar 1.0 (aaa)", installed_at="2026-01-01T00:00:00+00:00")
    incomplete = host.copy(OLDER)

    result = host.prune(HOST)

    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    assert "bakar 2.0 (bbb)" in _line(result, current.name)
    assert _line(result, current.name).endswith("kept, current")
    old_line = _line(result, OLD)
    assert "bakar 1.0 (aaa)" in old_line
    assert "2026-01-01T00:00:00+00:00" in old_line
    assert "KiB" in old_line
    assert old_line.endswith("would be removed")
    assert "incomplete" in _line(result, OLDER)
    assert result.stderr.splitlines()[-1].endswith(f"bakar dispatch prune {HOST} --yes")
    assert current.is_dir()
    assert (old / COPY_MARKER).is_file()
    assert incomplete.is_dir()


@pytest.mark.parametrize(("args", "delete"), [((), False), (("--yes",), True), (("-y",), True)])
def test_only_yes_sends_the_script_that_deletes(
    host: Host, monkeypatch: pytest.MonkeyPatch, args: tuple[str, ...], delete: bool
) -> None:
    sent = []

    def capture(name: str, script: str, *, timeout: float) -> subprocess.CompletedProcess[str]:
        sent.append((name, script, timeout))
        return subprocess.CompletedProcess([], 0, "BAKAR_PRUNE_DONE=0\n", "")

    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", capture)

    assert host.prune(HOST, *args).exit_code == 0
    assert sent == [(HOST, prune_script(self_package.running().key, delete=delete), 600)]


def test_yes_removes_only_the_unused_copies(host: Host) -> None:
    current = host.copy(self_package.running().key, label="bakar 2.0")
    old = host.copy(OLD, label="bakar 1.0")
    used = host.copy(OLDER, label="bakar 0.9")
    other = host.root / "notes"
    other.mkdir()
    link = host.root / ("a" * 16)
    link.symlink_to(other)
    with Path(copy_lock_path(str(used))).open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        result = host.prune(HOST, "--yes")

    assert result.exit_code == 0, result.output
    assert _line(result, OLD).endswith("  removed")
    assert _line(result, OLDER).endswith("kept, in use")
    assert _line(result, "notes").endswith("left alone, not a copy")
    assert _line(result, link.name).endswith("left alone, not a copy")
    assert "incomplete" not in _line(result, "notes")
    assert "--yes" not in result.stderr
    assert not old.exists()
    assert current.is_dir()
    assert used.is_dir()
    assert other.is_dir()
    assert link.is_symlink()


@pytest.mark.parametrize("foreign", [False, True])
def test_a_host_without_copies_is_said_so(host: Host, foreign: bool) -> None:
    if foreign:
        (host.root / "notes").mkdir(parents=True)

    result = host.prune(HOST)

    assert result.exit_code == 0
    assert f"no copies of bakar on {HOST}" in result.stderr
    assert ("notes" in result.stderr) is foreign


def test_a_preview_without_unused_copies_offers_no_removal(host: Host) -> None:
    host.copy(self_package.running().key, label="bakar 2.0")

    result = host.prune(HOST)

    assert result.exit_code == 0
    assert "--yes" not in result.stderr


def test_a_failed_removal_exits_1_and_names_the_copy(host: Host) -> None:
    host.copy(OLD, label="bakar 1.0")
    gone = host.copy(OLDER, label="bakar 0.9")
    # The removal of OLD fails; every other rm is the real one.
    rm = shutil.which("rm")
    fake = host.bin / "rm"
    fake.write_text(f'#!/bin/sh\ncase "$*" in *{OLD}*) echo "rm: \033[31mbusy" >&2; exit 1;; esac\nexec {rm} "$@"\n')
    fake.chmod(0o755)

    result = host.prune(HOST, "--yes")

    assert result.exit_code == 1
    assert _line(result, OLD).endswith("could not be removed")
    assert _line(result, OLDER).endswith("  removed")
    assert "rm: busy" in result.stderr
    assert "\x1b" not in result.stderr
    assert not gone.exists()


def test_marker_text_from_the_host_cannot_reach_the_terminal_raw(host: Host) -> None:
    host.copy(OLD, label="bakar\x1b[31m 1.0\x07 [bold]x[/bold] :bug:\n\x9b2J", installed_at="\x1b]0;title\x07now" * 90)
    host.copy(OLDER, label=["\x1b[2J"], installed_at=None)

    result = host.prune(HOST)

    assert result.exit_code == 0, result.output
    assert not [ch for ch in result.stderr if ch != "\n" and not ch.isprintable()]
    assert "bakar 1.0 [bold]x[/bold] :bug:2J" in _line(result, OLD)
    assert "title" not in result.stderr
    assert len(_line(result, OLD)) < 600
    assert _line(result, OLDER).endswith("would be removed")


@pytest.mark.parametrize("args", [(), ("--yes",)])
@pytest.mark.parametrize(
    "body",
    [
        "echo 'connect: \033[31mrefused' >&2; exit 255",
        # Cut off while listing, with and without ssh noticing it.
        f"printf 'BAKAR_COPY\\t{OLD}\\tunused\\t4\\t\\n'; exit 255",
        f"printf 'BAKAR_COPY\\t{OLD}\\tunused\\t4\\t\\n'",
        "printf 'BAKAR_PRUNE_DONE=0\\n'; exit 255",
        "exit 0",
    ],
)
def test_an_unreachable_host_or_a_cut_off_answer_exits_2(host: Host, body: str, args: tuple[str, ...]) -> None:
    host.ssh(f"cat >/dev/null\n{body}")

    result = host.prune(HOST, *args)

    assert result.exit_code == 2, result.output
    assert HOST in result.stderr
    assert "\x1b" not in result.stderr
    assert "no copies" not in result.stderr
    assert ("may already be removed" in result.stderr) is bool(args)


def test_a_directory_that_cannot_be_listed_exits_2(host: Host) -> None:
    host.root.parent.mkdir(parents=True)
    host.root.write_text("")

    result = host.prune(HOST)

    assert result.exit_code == 2
    assert "cannot list" in result.stderr


def test_a_timeout_exits_2(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    def capture(*_args: object, timeout: float) -> subprocess.CompletedProcess[str]:
        result = dispatch_ssh.CaptureTimedOut([], 255, stdout="BAKAR_PRUNE_DONE=0\n", stderr="could not reach it")
        result.timeout = timeout
        return result

    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", capture)

    result = host.prune(HOST, "--yes")

    assert result.exit_code == 2
    assert f"{HOST} did not finish within 600 s" in result.stderr
    assert "could not reach" not in result.stderr


def test_no_ssh_program_exits_2(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    self_package.running()
    monkeypatch.setenv("PATH", str(host.root))

    result = host.prune(HOST)

    assert result.exit_code == 2
    assert HOST in result.stderr


@pytest.mark.parametrize("name", ["-oProxyCommand=touch x", "a b", "", "a\x1b[31m"])
def test_an_unsafe_host_is_refused_before_ssh_starts(host: Host, name: str) -> None:
    result = host.prune("--yes", "--", name)

    assert result.exit_code == 2
    assert "invalid host" in result.stderr
    assert "\x1b" not in result.stderr
    assert not host.calls.exists()


def test_a_bakar_that_cannot_be_identified_exits_2_before_ssh_starts(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail() -> None:
        raise self_package.SelfPackError("no install metadata")

    monkeypatch.setattr(self_package, "running", fail)

    result = host.prune(HOST, "--yes")

    assert result.exit_code == 2
    assert "no install metadata" in result.stderr
    assert not host.calls.exists()
