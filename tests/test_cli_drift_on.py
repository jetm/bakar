"""``bakar drift KAS --on HOST``: the same report, read from a host's release workspace.

The host is stood in for by running the probe script through local ``bash -s``
(the ssh seam is ``dispatch_ssh._ssh_bash_capture``); the workspace check is
stubbed the way the ``sync --on`` tests stub it.
"""

from __future__ import annotations

import json
import subprocess
from typing import TYPE_CHECKING, Any

import pytest

from bakar.commands import app

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner

from tests.test_cli_sync import _git, _norm, _patch_pins, _pinned_clone

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _stub_doctor_checks(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("bakar.commands._doctor_gate.run_all", lambda *a, **k: [])


def _host(monkeypatch: pytest.MonkeyPatch, ws: Path) -> list[str]:
    """Route ``--on`` to a local bash; returns the scripts the 'host' ran."""
    from bakar.steps import dispatch_ssh, remote_dispatch
    from bakar.user_config import UserConfig

    cfg = UserConfig(workspaces_releases={"wrynose": str(ws)})
    monkeypatch.setattr("bakar.commands._app.load_user_config", lambda *a, **k: cfg)
    monkeypatch.setattr(remote_dispatch, "check_remote_workspace", lambda *a: None)
    scripts: list[str] = []

    def fake_ssh(host: str, script: str, **_kw) -> subprocess.CompletedProcess:
        scripts.append(script)
        return subprocess.run(["bash", "-s"], input=script, capture_output=True, text=True, check=False)

    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", fake_ssh)
    return scripts


def _commit(repo: Path, name: str) -> None:
    (repo / "f").write_text(name)
    _git("-C", str(repo), "commit", "-q", "-am", name)


def test_drift_on_reports_a_clone_behind_its_pin_and_leaves_it_alone(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    lay = meta_avocado_worktree_layout
    repo, old, pin = _pinned_clone(lay.ws)
    _patch_pins(monkeypatch, pin)
    scripts = _host(monkeypatch, lay.ws)

    result = runner.invoke(app, ["drift", str(lay.kas_yaml), "--on", "pc2"])

    assert result.exit_code == 1, result.output
    text = _norm(result.output)
    assert "repo-a" in text
    assert pin[:8] in text
    assert old[:8] in text
    assert "-1" in text
    assert "DRIFTED" in text
    assert len(scripts) == 1
    assert _git("-C", str(repo), "rev-parse", "HEAD") == old


def test_drift_on_counts_a_clone_ahead_of_its_pin_positive(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    lay = meta_avocado_worktree_layout
    repo, old, _pin = _pinned_clone(lay.ws)
    _patch_pins(monkeypatch, old)
    _git("-C", str(repo), "checkout", "-q", "main")
    _host(monkeypatch, lay.ws)

    result = runner.invoke(app, ["drift", str(lay.kas_yaml), "--on", "pc2", "--json"])

    assert result.exit_code == 1, result.output
    rows = json.loads(result.stdout)
    assert [r["distance"] for r in rows] == [1]
    assert rows[0]["drifted"] is True


def test_drift_on_exits_0_when_every_clone_is_on_its_pin(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    lay = meta_avocado_worktree_layout
    repo, _old, pin = _pinned_clone(lay.ws)
    _git("-C", str(repo), "checkout", "-q", "--detach", pin)
    _patch_pins(monkeypatch, pin)
    _host(monkeypatch, lay.ws)

    result = runner.invoke(app, ["drift", str(lay.kas_yaml), "--on", "pc2", "--all", "--json"])

    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)
    assert [(r["source"], r["distance"], r["drifted"]) for r in rows] == [("repo-a", 0, False)]


@pytest.mark.parametrize(
    "extra",
    [["-w", "/tmp/x"], ["--manifest", "x.xml"]],
)
def test_drift_on_refuses_conflicting_flags(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch, extra: list[str]
) -> None:
    lay = meta_avocado_worktree_layout
    _patch_pins(monkeypatch, "0" * 40)
    scripts = _host(monkeypatch, lay.ws)

    result = runner.invoke(app, ["drift", str(lay.kas_yaml), "--on", "pc2", *extra])

    assert result.exit_code == 2, result.output
    assert scripts == []


def test_drift_on_without_a_kas_file_is_refused(runner: CliRunner) -> None:
    result = runner.invoke(app, ["drift", "--on", "pc2"])

    assert result.exit_code == 2, result.output
    assert "needs a kas file" in _norm(result.output)


def test_drift_on_refuses_a_colon_joined_kas_argument(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    lay = meta_avocado_worktree_layout
    result = runner.invoke(app, ["drift", f"{lay.kas_yaml}:other.yml", "--on", "pc2"])

    assert result.exit_code == 2, result.output


def test_drift_on_refuses_a_kas_file_that_is_not_meta_avocado(runner: CliRunner, tmp_path: Path) -> None:
    kas = tmp_path / "other" / "my.yml"
    kas.parent.mkdir()
    kas.write_text("header:\n  version: 14\nmachine: qemux86-64\n")

    result = runner.invoke(app, ["drift", str(kas), "--on", "pc2"])

    assert result.exit_code == 2, result.output
    assert "meta-avocado release workspaces only" in _norm(result.output)


def test_drift_on_unreachable_host_exits_2(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bakar.steps import dispatch_ssh

    lay = meta_avocado_worktree_layout
    _patch_pins(monkeypatch, "0" * 40)
    scripts = _host(monkeypatch, lay.ws)
    monkeypatch.undo()  # drop the stubs, then rebuild only the config and an ssh that fails
    _patch_pins(monkeypatch, "0" * 40)
    from bakar.user_config import UserConfig

    cfg = UserConfig(workspaces_releases={"wrynose": str(lay.ws)})
    monkeypatch.setattr("bakar.commands._app.load_user_config", lambda *a, **k: cfg)
    monkeypatch.setattr("bakar.commands._doctor_gate.run_all", lambda *a, **k: [])
    monkeypatch.setattr(
        dispatch_ssh,
        "_ssh_bash_capture",
        lambda *a, **k: subprocess.CompletedProcess(["ssh"], 255, "", "no route"),
    )

    result = runner.invoke(app, ["drift", str(lay.kas_yaml), "--on", "pc2"])

    assert result.exit_code == 2, result.output
    assert "no route" in _norm(result.output)
    assert scripts == []


def test_drift_on_missing_workspace_exits_2(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bakar.steps import remote_dispatch

    lay = meta_avocado_worktree_layout
    _patch_pins(monkeypatch, "0" * 40)
    _host(monkeypatch, lay.ws)

    def missing(host: str, workspace: str, release: str) -> None:
        raise remote_dispatch.DispatchError(f"the release workspace {workspace} does not exist on {host}")

    monkeypatch.setattr(remote_dispatch, "check_remote_workspace", missing)

    result = runner.invoke(app, ["drift", str(lay.kas_yaml), "--on", "pc2"])

    assert result.exit_code == 2, result.output
    assert "does not exist on pc2" in _norm(result.output)


def test_drift_on_marks_a_pin_absent_from_the_clone(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    lay = meta_avocado_worktree_layout
    _pinned_clone(lay.ws)
    _patch_pins(monkeypatch, "f" * 40)
    _host(monkeypatch, lay.ws)

    text = _norm(runner.invoke(app, ["drift", str(lay.kas_yaml), "--on", "pc2"]).output)
    result = runner.invoke(app, ["drift", str(lay.kas_yaml), "--on", "pc2", "--json"])

    assert "absent" in text
    assert "?" not in text.split("Status", 1)[1]
    rows = json.loads(result.stdout)
    assert rows[0]["distance"] is None
    assert rows[0]["pin_in_clone"] is False


def test_drift_on_omits_pin_in_clone_when_the_pin_is_present(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    lay = meta_avocado_worktree_layout
    _repo, _old, pin = _pinned_clone(lay.ws)
    _patch_pins(monkeypatch, pin)
    _host(monkeypatch, lay.ws)

    rows = json.loads(runner.invoke(app, ["drift", str(lay.kas_yaml), "--on", "pc2", "--json"]).stdout)

    assert rows[0]["distance"] == -1
    assert "pin_in_clone" not in rows[0]


def test_drift_on_nine_field_probe_output_keeps_the_question_mark(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bakar.steps import pin_probe

    lay = meta_avocado_worktree_layout
    _repo, _old, pin = _pinned_clone(lay.ws)
    _patch_pins(monkeypatch, pin)
    _host(monkeypatch, lay.ws)
    monkeypatch.setattr(pin_probe, "parse_distances", lambda _out: {})

    text = _norm(runner.invoke(app, ["drift", str(lay.kas_yaml), "--on", "pc2"]).output)

    assert "?" in text.split("Status", 1)[1]
    assert "absent" not in text


def test_drift_on_whitespace_host_is_a_one_line_refusal_without_ssh(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bakar.user_config import UserConfig

    lay = meta_avocado_worktree_layout
    _patch_pins(monkeypatch, "0" * 40)
    cfg = UserConfig(workspaces_releases={"wrynose": str(lay.ws)})
    monkeypatch.setattr("bakar.commands._app.load_user_config", lambda *a, **k: cfg)

    real_run = subprocess.run

    def guarded(argv: Any, *a: Any, **k: Any) -> Any:
        if argv and argv[0] == "ssh":
            raise AssertionError("ssh was started for an unsafe host")
        return real_run(argv, *a, **k)

    monkeypatch.setattr(subprocess, "run", guarded)

    result = runner.invoke(app, ["drift", str(lay.kas_yaml), "--on", "a b"])

    assert result.exit_code == 2, result.output
    assert isinstance(result.exception, SystemExit)
    assert "whitespace" in _norm(result.output)
    assert "Traceback" not in result.output
