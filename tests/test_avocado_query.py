"""Tests for ``avocado_dispatch.dispatch_query``, with every ssh, git and subprocess call faked."""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING, Any

import pytest

from bakar.steps import avocado_dispatch as ad
from bakar.steps import dispatch_ssh
from tests.test_avocado_dispatch import HOST, WORKSPACE, Recorder

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

KAS = "kas/machine/m.yml"


class Host:
    """What the faked host answers to the query script, layered over the dispatch recorder."""

    def __init__(self, rec: Recorder, monkeypatch: pytest.MonkeyPatch) -> None:
        self.rec = rec
        self.script = ""
        self.timeout: float | None = None
        self.result: subprocess.CompletedProcess[str] | type[BaseException] = subprocess.CompletedProcess(
            ["ssh"], 0, "value\n", "warn\n"
        )
        delivery_capture = dispatch_ssh._ssh_bash_capture

        def capture(host: str, script: str, **kw: Any) -> subprocess.CompletedProcess[str]:
            if script.startswith("cd "):
                rec.calls.append(("query", host))
                self.script = script
                self.timeout = kw.get("timeout")
                if isinstance(self.result, type):
                    raise self.result()
                return self.result
            return delivery_capture(host, script, **kw)

        monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", capture)


@pytest.fixture
def rec(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    return Recorder(monkeypatch)


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    co = tmp_path / "wt" / "feature-x"
    (co / "kas" / "machine").mkdir(parents=True)
    (co / "kas" / "machine" / "m.yml").write_text("header: {version: 14}\n")
    return co


@pytest.fixture
def host(rec: Recorder, monkeypatch: pytest.MonkeyPatch) -> Host:
    return Host(rec, monkeypatch)


def _request(checkout: Path, **overrides: Any) -> ad.AvocadoDispatchRequest:
    kwargs: dict[str, Any] = {
        "workspace": WORKSPACE,
        "checkout": checkout,
        "worktree": None,
        "kas_yaml": checkout / "kas" / "machine" / "m.yml",
        "kas_arg": KAS,
        "local_args": ["getvar", KAS, "--on", HOST, "FOO"],
        "release": "scarthgap",
        "worktree_root": None,
        "build_dir_template": None,
        "cap_mb": 64,
        "invoking_cwd": checkout,
        "pinned_repos": {},
    }
    kwargs.update(overrides)
    return ad.AvocadoDispatchRequest(**kwargs)


def test_query_delivers_then_runs_and_returns_host_output(rec: Recorder, host: Host, checkout: Path) -> None:
    outcome = ad.dispatch_query(HOST, _request(checkout))
    assert outcome == ad.QueryOutcome(kind="ran", rc=0, stdout="value\n", stderr="warn\n")
    assert rec.names() == [
        "delivered_name",
        "snapshot",
        "preflight",
        "local_version",
        "capability",
        "check_workspace",
        "push",
        "ensure",
        "query",
    ]
    assert "stream" not in rec.names()
    assert host.timeout == 900


def test_query_script_runs_the_rewritten_argv_in_the_worktree_without_a_unit(
    rec: Recorder,
    host: Host,
    checkout: Path,
) -> None:
    ad.dispatch_query(HOST, _request(checkout))
    lines = host.script.splitlines()
    assert lines[0].startswith("cd ")
    assert "feature-x/meta-avocado" in lines[0]
    assert " bakar getvar " in lines[-1]
    assert "--on" not in lines[-1]
    assert "systemd-run" not in host.script
    assert "BAKAR_DISPATCH_START" not in host.script


def test_host_exit_status_passes_through(rec: Recorder, host: Host, checkout: Path) -> None:
    host.result = subprocess.CompletedProcess(["ssh"], 3, "", "bad var\n")
    outcome = ad.dispatch_query(HOST, _request(checkout))
    assert outcome == ad.QueryOutcome(kind="ran", rc=3, stdout="", stderr="bad var\n")


def test_ssh_failure_is_transport(rec: Recorder, host: Host, checkout: Path) -> None:
    host.result = subprocess.CompletedProcess(["ssh"], 255, "", "Connection reset\n")
    outcome = ad.dispatch_query(HOST, _request(checkout))
    assert outcome.kind == "transport"
    assert outcome.rc == 255


def test_capture_timeout_is_timeout_naming_the_bound(rec: Recorder, host: Host, checkout: Path) -> None:
    timed_out = dispatch_ssh.CaptureTimedOut(["ssh"], 255, stdout="partial", stderr="could not reach")
    timed_out.timeout = 900.0
    host.result = timed_out
    outcome = ad.dispatch_query(HOST, _request(checkout))
    assert outcome.kind == "timeout"
    assert outcome.rc == 255
    assert "900" in outcome.stderr
    assert outcome.stdout == "partial"


def test_hash_only_version_difference_warns_and_proceeds(
    rec: Recorder,
    host: Host,
    checkout: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rec.local_version = "bakar 1.0 (aaaaaaaaaaaa)"
    rec.preflight = (True, "bakar 1.0 (bbbbbbbbbbbb)")
    outcome = ad.dispatch_query(HOST, _request(checkout))
    assert outcome.kind == "ran"
    assert "same version, different build" in " ".join(capsys.readouterr().err.split())


def test_base_version_difference_refuses_before_any_write(
    rec: Recorder,
    host: Host,
    checkout: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rec.local_version = "bakar 1.0 (aaaaaaaaaaaa)"
    rec.preflight = (True, "bakar 2.0 (aaaaaaaaaaaa)")
    outcome = ad.dispatch_query(HOST, _request(checkout))
    assert outcome == ad.QueryOutcome(kind="preflight", rc=2)
    assert "bakar mismatch" in capsys.readouterr().err
    assert not {"push", "ensure", "query"} & set(rec.names())


def test_unreachable_host_at_the_preflight_is_preflight_class_and_prints_once(
    rec: Recorder,
    host: Host,
    checkout: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rec.preflight = (False, "ssh: connect to host pc2 port 22: Connection refused\nsecond line\n")
    outcome = ad.dispatch_query(HOST, _request(checkout))
    assert outcome == ad.QueryOutcome(kind="preflight", rc=2)
    err = capsys.readouterr().err
    assert err.count("\n") == 1
    assert HOST in err
    assert "Connection refused" in err
    assert "second line" not in err
    assert not {"push", "ensure", "query"} & set(rec.names())


def test_dirty_delivered_worktree_is_refused_not_queried(
    rec: Recorder,
    host: Host,
    checkout: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rec.ensure_rc = layer_exit_dirty()
    outcome = ad.dispatch_query(HOST, _request(checkout))
    # The script's own status would read as the queried command's; a refusal exits 1.
    assert outcome == ad.QueryOutcome(kind="refused", rc=1)
    assert "could not place the worktree" in capsys.readouterr().err
    assert "query" not in rec.names()


def layer_exit_dirty() -> int:
    from bakar.steps import layer_delivery_remote

    return layer_delivery_remote.EXIT_DIRTY


def test_pre_push_refusal_leaves_nothing_and_prints_no_plan(
    rec: Recorder,
    host: Host,
    checkout: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rec.workspace_error = "release mismatch"
    outcome = ad.dispatch_query(HOST, _request(checkout))
    assert outcome == ad.QueryOutcome(kind="refused", rc=1)
    assert not {"push", "ensure", "query"} & set(rec.names())
    assert "dispatch plan" not in capsys.readouterr().out.lower()


def test_shared_clone_off_its_pin_refuses_with_exit_1_and_sync_hint(
    rec: Recorder,
    host: Host,
    checkout: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bakar.steps import repo_reuse

    class Blocking:
        state = "off"
        blocking = "off its pin"

    monkeypatch.setattr(repo_reuse, "pinned_entries", lambda repos, ws: [object()])
    monkeypatch.setattr(ad.pin_probe, "probe_host", lambda h, entries: [])
    monkeypatch.setattr(repo_reuse, "classify_facts", lambda *a, **kw: [Blocking()])
    monkeypatch.setattr(repo_reuse, "render_refusal", lambda states, repair: f"off pin; run {repair}")
    outcome = ad.dispatch_query(HOST, _request(checkout, pinned_repos={"r": {}}))
    assert outcome == ad.QueryOutcome(kind="refused", rc=1)
    assert "bakar sync" in capsys.readouterr().err
    assert not {"push", "ensure", "query"} & set(rec.names())


def test_query_prints_none_of_the_host_output(
    rec: Recorder,
    host: Host,
    checkout: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ad.dispatch_query(HOST, _request(checkout))
    captured = capsys.readouterr()
    assert "value" not in captured.out + captured.err
    assert "warn" not in captured.out + captured.err


def _stray(checkout: Path, count: int) -> list[str]:
    names = [f"kas/stray{i:02d}.yml" for i in range(count)]
    for name in names:
        (checkout / name).write_text("header: {version: 14}\n")
    return names


def test_query_names_held_back_kas_files_in_one_stderr_line(
    rec: Recorder, host: Host, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rec.untracked = _stray(checkout, 23)
    rec.snapshot = True
    ad.dispatch_query(HOST, _request(checkout))
    captured = capsys.readouterr()
    lines = [ln for ln in captured.err.splitlines() if "not delivered" in ln]
    assert len(lines) == 1
    assert "kas/stray19.yml" in captured.err
    assert "kas/stray20.yml" not in captured.err
    assert "and 3 more" in captured.err
    assert "not delivered" not in captured.out
    assert "dispatch plan" not in captured.err.lower()


def test_query_with_nothing_held_back_prints_no_extra_line(
    rec: Recorder, host: Host, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rec.snapshot = True
    rec.untracked = ["notes.txt"]
    ad.dispatch_query(HOST, _request(checkout))
    captured = capsys.readouterr()
    assert "not delivered" not in captured.err + captured.out
