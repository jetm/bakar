"""Tests for the read-only host pin probe (``bakar.steps.pin_probe``)."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from bakar.steps import pin_probe, remote_dispatch
from bakar.steps.pin_probe import PinProbeIncomplete, parse_distances, parse_probe, probe_host, probe_script
from bakar.steps.repo_reuse import PinnedRepo, RepoFacts, gather_local_facts, pinned_entries

_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}
_MISSING_PIN = "deadbeef" * 5


def _git(cwd: Path, *args: str) -> str:
    out = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True, env=_ENV)
    return out.stdout.strip()


def _make_repo(path: Path, commits: int = 1) -> list[str]:
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    shas = []
    for i in range(commits):
        (path / "f.txt").write_text(f"v{i}\n")
        _git(path, "add", "f.txt")
        _git(path, "commit", "-q", "-m", f"c{i}")
        shas.append(_git(path, "rev-parse", "HEAD"))
    return shas


def _probe_local_raw(entries: list[PinnedRepo], *, with_distances: bool = True) -> str:
    proc = subprocess.run(
        ["bash", "-s"],
        input=probe_script(entries, with_distances=with_distances),
        capture_output=True,
        text=True,
        check=True,
        env=_ENV,
    )
    return proc.stdout


def _missing(ws: Path) -> dict:
    return {"r": {"url": "https://x/r", "commit": "abcdef1234"}}


def _clean_at_pin(ws: Path) -> dict:
    (sha,) = _make_repo(ws / "r")
    return {"r": {"url": "https://x/r", "commit": sha}}


def _off_pin_with_object(ws: Path) -> dict:
    first, _second = _make_repo(ws / "r", commits=2)
    return {"r": {"url": "https://x/r", "commit": first}}


def _off_pin_without_object(ws: Path) -> dict:
    _make_repo(ws / "r")
    return {"r": {"url": "https://x/r", "commit": _MISSING_PIN}}


def _dirty(ws: Path) -> dict:
    (sha,) = _make_repo(ws / "r")
    (ws / "r" / "untracked").write_text("x")
    return {"r": {"url": "https://x/r", "commit": sha}}


def _linked_worktree(ws: Path) -> dict:
    (sha,) = _make_repo(ws / "main-repo")
    _git(ws / "main-repo", "worktree", "add", "-q", "--detach", str(ws / "r"), sha)
    return {"r": {"url": "https://x/r", "commit": sha}}


def _side(ws: Path, dirty: bool) -> dict:
    first, _second = _make_repo(ws / "r", commits=2)
    side = ws / ".bakar" / "pins" / "r" / first[:12]
    _git(ws / "r", "worktree", "add", "-q", "--detach", str(side), first)
    if dirty:
        (side / "untracked").write_text("x")
    return {"r": {"url": "https://x/r", "commit": first}}


def _no_url(ws: Path) -> dict:
    (sha,) = _make_repo(ws / "r")
    return {"local": {"path": "layers/local"}, "r": {"url": "https://x/r", "commit": sha}}


SCENARIOS = {
    "missing": _missing,
    "clean_at_pin": _clean_at_pin,
    "off_pin_with_object": _off_pin_with_object,
    "off_pin_without_object": _off_pin_without_object,
    "dirty": _dirty,
    "linked_worktree": _linked_worktree,
    "side_clean": lambda ws: _side(ws, dirty=False),
    "side_dirty": lambda ws: _side(ws, dirty=True),
    "no_url": _no_url,
}


@pytest.mark.parametrize("scenario", list(SCENARIOS))
def test_probe_parity(tmp_path: Path, scenario: str) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    entries = pinned_entries(SCENARIOS[scenario](ws), ws)
    expected = gather_local_facts(entries)
    assert parse_probe(_probe_local_raw(entries), entries) == expected
    if scenario == "no_url":
        assert len(entries) == 1
        assert "local" not in probe_script(entries)
    if scenario == "missing":
        assert expected[0] == RepoFacts.unknown()


def test_probe_incomplete_when_done_count_short(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    entries = pinned_entries(_clean_at_pin(ws), ws)
    out = _probe_local_raw(entries)
    with pytest.raises(PinProbeIncomplete):
        parse_probe(out.replace("BAKAR_PIN_DONE\t1", "BAKAR_PIN_DONE\t0"), entries)
    with pytest.raises(PinProbeIncomplete):
        parse_probe("", entries)
    with pytest.raises(PinProbeIncomplete):
        parse_probe("BAKAR_PIN\t0\tbogus\nBAKAR_PIN_DONE\t1\n", entries)
    dup = "\n".join([*[ln for ln in out.splitlines() if ln.startswith("BAKAR_PIN\t")] * 2, "BAKAR_PIN_DONE\t1"])
    with pytest.raises(PinProbeIncomplete):
        parse_probe(dup, entries)


def test_probe_script_quotes_hostile_paths(tmp_path: Path) -> None:
    hostile = tmp_path / "a$(touch pwned) ; touch pwned2"
    entries = [PinnedRepo("r", "https://x/r", "abcdef1234", hostile, tmp_path / "side $(touch pwned3)")]
    proc = subprocess.run(
        ["bash", "-s"], input=probe_script(entries), capture_output=True, text=True, check=True, cwd=tmp_path
    )
    assert not (tmp_path / "pwned").exists()
    assert not (tmp_path / "pwned2").exists()
    assert not (tmp_path / "pwned3").exists()
    assert not list(tmp_path.glob("pwned*"))
    assert parse_probe(proc.stdout, entries) == [RepoFacts.unknown()]


def test_probe_skips_non_hex_pins(tmp_path: Path) -> None:
    entries = [
        PinnedRepo("a", "u", "main", tmp_path / "a", None),
        PinnedRepo("b", "u", "abc", tmp_path / "b", None),
        PinnedRepo("c", "u", None, tmp_path / "c", None),
        PinnedRepo("d", "u", "abcd", tmp_path / "d", None),
    ]
    script = probe_script(entries)
    out = _probe_local_raw(entries)
    assert out.count("BAKAR_PIN\t") == 1
    assert out.splitlines()[-1] == "BAKAR_PIN_DONE\t1"
    for name in "abc":
        assert f"p={tmp_path}/{name}\n" not in script
    assert f"p={tmp_path}/d\n" in script
    facts = parse_probe(out, entries)
    assert facts == [RepoFacts.unknown()] * 4


def test_probe_host_timeout_is_incomplete(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    timed_out = remote_dispatch.CaptureTimedOut(["ssh"], 255, stdout="", stderr="timed out")
    timed_out.timeout = 12.0
    monkeypatch.setattr(remote_dispatch, "_ssh_bash_capture", lambda host, script, **kw: timed_out)
    entries = [PinnedRepo("r", "u", "abcd", tmp_path / "r", None)]
    with pytest.raises(PinProbeIncomplete, match="builder"):
        probe_host("builder", entries)


def test_run_bash_local_timeout_keeps_partial_output() -> None:
    rc, out, err, timed_out = pin_probe.run_bash(
        "printf 'first\\n'; printf 'oops\\n' >&2; exec sleep 30", host=None, timeout=0.2
    )
    assert timed_out
    assert (rc, out, err) == (255, "first\n", "oops\n")


@pytest.mark.parametrize(("value", "text"), [(b"part\xff\n", "part�\n"), ("part\n", "part\n"), (None, "")])
def test_timeout_output_decodes_bytes_str_or_none(value: bytes | str | None, text: str) -> None:
    assert remote_dispatch.decode_partial(value) == text


def test_run_bash_local_timeout_with_an_escaped_descendant_still_returns(monkeypatch: pytest.MonkeyPatch) -> None:
    # setsid puts the sleep outside the killed group while it holds stdout, so
    # the drain times out and the partial output comes from the timeout itself.
    # The 0.3 s first timeout leaves bash its start-up; a 0.05 s drain keeps the 0.35 s total.
    monkeypatch.setattr(pin_probe, "_DRAIN_TIMEOUT_S", 0.05)
    rc, out, _err, timed_out = pin_probe.run_bash("setsid sleep 30 & echo $!; wait", host=None, timeout=0.3)
    escaped = int(out.split()[0])
    with contextlib.suppress(ProcessLookupError):
        os.kill(escaped, signal.SIGKILL)
    assert (rc, timed_out) == (255, True)
    assert out == f"{escaped}\n"


def _gone(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError, ProcessLookupError:
        # /proc raises ProcessLookupError, not FileNotFoundError, when the pid
        # disappears between open and read.
        return True
    # Field 3, after the parenthesised comm. A zombie (Z) awaiting reaping and a task being released (X, or x on
    # older kernels) are both dead; a killed child passes through Z then X before its entry disappears, so a caller
    # that reads twice must not see "gone" flip back to "alive" between Z and X.
    return stat.rsplit(")", 1)[1].split()[0] in ("Z", "X", "x")


def test_run_bash_local_timeout_kills_the_whole_process_group() -> None:
    # The grandchild stands in for a git fetch the script started; it must not
    # outlive the timeout once the workspace locks are dropped.
    # No drain window here, so the 0.3 s start-up margin must come from the timeout itself.
    rc, out, _err, timed_out = pin_probe.run_bash("sleep 30 & echo $!; wait", host=None, timeout=0.3)
    assert timed_out
    assert rc == 255
    grandchild = int(out.split()[0])
    deadline = time.monotonic() + 5
    while not _gone(grandchild) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _gone(grandchild)


def test_run_bash_local_drain_timeout_keeps_output_read_during_the_drain(monkeypatch: pytest.MonkeyPatch) -> None:
    # The escaped descendant prints only once its old group leader (the bash the
    # timeout killed) is dead, so the line can only arrive inside the drain window
    # and only the drain's own TimeoutExpired carries it. Waiting on that event
    # instead of a fixed 0.4 s sleep leaves the 0.4 s first timeout entirely to
    # bash starting and forking the descendant, at the same 0.8 s total.
    monkeypatch.setattr(pin_probe, "_DRAIN_TIMEOUT_S", 0.4)
    script = (
        "setsid sh -c 'while read -r l < /proc/$PPID/stat 2>/dev/null; do set -- $l; "
        "case $3 in Z|X|x) break;; esac; sleep 0.01; done; echo late; exec sleep 30' & echo $!; wait"
    )
    rc, out, _err, timed_out = pin_probe.run_bash(script, host=None, timeout=0.4)
    escaped = int(out.split()[0])
    with contextlib.suppress(ProcessLookupError):
        os.kill(escaped, signal.SIGKILL)
    assert (rc, timed_out) == (255, True)
    assert out == f"{escaped}\nlate\n"


def _live_group_members(pgid: int) -> list[int]:
    members = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
        except FileNotFoundError, ProcessLookupError:
            continue
        # Field 3 is the state, field 5 the process group.
        if fields[0] != "Z" and int(fields[2]) == pgid:
            members.append(int(entry.name))
    return members


def test_run_bash_local_interrupt_kills_the_whole_process_group(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A Ctrl-C mid-sync must not leave the script running once the caller has
    # dropped its locks; start_new_session keeps the terminal's SIGINT away from it.
    bash_pid_file, child_pid_file = tmp_path / "bash", tmp_path / "child"
    script = f"sleep 30 & echo $! >{child_pid_file}; echo $$ >{bash_pid_file}; wait"
    real_communicate = subprocess.Popen.communicate

    def interrupted(self: subprocess.Popen[str], input: str | None = None, timeout: float | None = None) -> Any:
        with contextlib.suppress(subprocess.TimeoutExpired):
            real_communicate(self, input, timeout=0.25)
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess.Popen, "communicate", interrupted)
    try:
        with pytest.raises(KeyboardInterrupt):
            pin_probe.run_bash(script, host=None, timeout=20)
        bash_pid = int(bash_pid_file.read_text())
        child_pid = int(child_pid_file.read_text())
        deadline = time.monotonic() + 5
        while not (_gone(bash_pid) and _gone(child_pid)) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _gone(bash_pid)
        assert _gone(child_pid)
        assert _live_group_members(bash_pid) == []
    finally:
        for pid_file in (child_pid_file, bash_pid_file):
            if pid_file.exists() and not _gone(int(pid_file.read_text())):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(int(pid_file.read_text()), signal.SIGKILL)


def _fake_ssh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh = bin_dir / "ssh"
    ssh.write_text(f"#!/bin/sh\n{body}\n")
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def test_run_bash_host_timeout_keeps_partial_stdout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The real producer: an ssh that has printed rows and then hangs.
    _fake_ssh(tmp_path, monkeypatch, "printf 'MOVED\\tr\\n'; printf 'warn\\n' >&2; exec sleep 30")
    assert pin_probe.run_bash("true", host="h", timeout=0.2) == (255, "MOVED\tr\n", "warn\n", True)


def test_probe_host_nonzero_exit_is_incomplete(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    failed = subprocess.CompletedProcess(["ssh"], 255, stdout="", stderr="no route")
    monkeypatch.setattr(remote_dispatch, "_ssh_bash_capture", lambda host, script, **kw: failed)
    with pytest.raises(PinProbeIncomplete, match="no route"):
        probe_host("builder", [PinnedRepo("r", "u", "abcd", tmp_path / "r", None)])


def test_run_bash_unsafe_host_is_a_failed_transport_without_starting_ssh(monkeypatch: pytest.MonkeyPatch) -> None:
    def _no_ssh(*_a: object, **_k: object) -> None:
        raise AssertionError("ssh must not start for an unsafe host")

    monkeypatch.setattr(subprocess, "run", _no_ssh)
    rc, out, err, timed_out = pin_probe.run_bash("true", host="a b", timeout=5)
    assert (rc, out, timed_out) == (255, "", False)
    assert "must not contain whitespace" in err
    with pytest.raises(PinProbeIncomplete, match="must not contain whitespace"):
        probe_host("a b", [])


def _snapshot(repo: Path) -> dict:
    git_dir = repo / ".git"
    listing = sorted(str(p.relative_to(git_dir)) for p in git_dir.rglob("*"))
    index = git_dir / "index"
    return {
        "listing": listing,
        "index_mtime": index.stat().st_mtime_ns if index.exists() else None,
        "refs": _git(repo, "for-each-ref"),
    }


def test_probe_script_is_read_only(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    entries = pinned_entries(_dirty(ws), ws)
    before = _snapshot(ws / "r")
    pin_probe_out = _probe_local_raw(entries)
    assert "BAKAR_PIN\t0\t1" in pin_probe_out
    assert _snapshot(ws / "r") == before


def test_probe_reports_distance_from_pin(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    first, _mid, newest = _make_repo(ws / "r", commits=3)
    entries = pinned_entries({"r": {"url": "https://x/r", "commit": first}}, ws)
    out = _probe_local_raw(entries)
    assert parse_distances(out) == {0: (2, 0)}
    assert parse_probe(out, entries) == gather_local_facts(entries)
    # HEAD behind the pin: the pin is the newest commit, the clone sits two back.
    _git(ws / "r", "checkout", "-q", "--detach", first)
    behind_entries = pinned_entries({"r": {"url": "https://x/r", "commit": newest}}, ws)
    assert parse_distances(_probe_local_raw(behind_entries)) == {0: (0, 2)}


def test_probe_distance_is_none_without_pin_object_or_clone(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    entries = pinned_entries(_off_pin_without_object(ws), ws)
    assert parse_distances(_probe_local_raw(entries)) == {0: None}
    missing = pinned_entries(_missing(tmp_path / "other"), tmp_path / "other")
    assert parse_distances(_probe_local_raw(missing)) == {0: None}


def test_probe_distance_takes_no_lock_and_writes_nothing(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    first, *_ = _make_repo(ws / "r", commits=3)
    entries = pinned_entries({"r": {"url": "https://x/r", "commit": first}}, ws)
    assert "--no-optional-locks rev-list" in probe_script(entries, with_distances=True)
    before = sorted(p.relative_to(ws) for p in ws.rglob("*"))
    _probe_local_raw(entries)
    assert sorted(p.relative_to(ws) for p in ws.rglob("*")) == before


def test_probe_computes_no_distance_unless_asked(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    first, *_ = _make_repo(ws / "r", commits=3)
    entries = pinned_entries({"r": {"url": "https://x/r", "commit": first}}, ws)
    assert "rev-list" not in probe_script(entries)
    out = _probe_local_raw(entries, with_distances=False)
    assert parse_distances(out) == {0: None}
    assert parse_probe(out, entries) == gather_local_facts(entries)


def test_parse_probe_accepts_nine_field_rows(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    entries = pinned_entries(_clean_at_pin(ws), ws)
    old = "\n".join(
        "\t".join(ln.split("\t")[:9]) if ln.startswith("BAKAR_PIN\t") else ln
        for ln in _probe_local_raw(entries).splitlines()
    )
    assert parse_probe(old, entries) == gather_local_facts(entries)
    assert parse_distances(old) == {}
