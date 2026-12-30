"""``build --detach`` end to end: the printed handle drives wait, status and triage."""

from __future__ import annotations

import functools
import json
import os
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from bakar import build_scope, detach, detach_records
from bakar.cli import app
from bakar.commands import status as status_cmd
from bakar.observability import RunLogger

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner

pytestmark = pytest.mark.unit


@pytest.fixture
def launched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Fake ``systemd-run`` and isolate the runtime directory; return the launched argvs."""
    runtime = tmp_path / "run"
    runtime.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setitem(detach_records._state, "unit", None)
    monkeypatch.setattr(detach.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(build_scope, "systemd_run_available", lambda: True)
    monkeypatch.setattr(detach, "_setenv_by_name_works", lambda: True)
    monkeypatch.setattr(detach, "linger_enabled", lambda: True)
    monkeypatch.setattr(status_cmd, "_unit_active", lambda unit: False)

    calls: list[list[str]] = []

    def fake_systemd_run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    # ``launch`` binds its runner at definition time, so it is passed in here.
    # bound=0: nothing registers until the test plays the front end.
    monkeypatch.setattr(detach, "launch", functools.partial(detach.launch, runner=fake_systemd_run, bound=0.0))
    return calls


def _front_end(monkeypatch: pytest.MonkeyPatch, unit: str, run_id: str, runs_dir: Path, exit_code: int) -> RunLogger:
    """Do what the unit's front end does: consume the unit name, log a run, leave the sentinel."""
    monkeypatch.setenv(detach_records.REGISTRATION_ENV, unit)
    detach_records.consume_registration_env()
    with RunLogger(runs_dir, run_id=run_id) as log:
        log.step_start("kas_build")
        if exit_code:
            log.step_fail("kas_build", "bitbake exploded")
        else:
            log.step_ok("kas_build")
        log.exit_status = exit_code
    detach_records.unit_paths(unit).sentinel.write_text(f"{exit_code}\n")
    return log


def test_detach_handle_is_accepted_by_wait_status_and_triage(
    runner: CliRunner, launched: list[list[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kas = tmp_path / "k.yml"
    kas.write_text("header:\n  version: 14\nmachine: qemux86-64\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["bakar", "build", str(kas), "--detach"])

    built = runner.invoke(app, ["build", str(kas), "--detach"])

    assert built.exit_code == 0, built.output
    handle = json.loads(built.stdout)
    unit = handle["unit"]
    assert f"--unit={unit}" in launched[0]

    # A run id is a second and a pid; both front ends live in this process, so give each its own.
    run = _front_end(monkeypatch, unit, "20260101-000000-1", tmp_path / "ws" / "build" / "runs", exit_code=1)
    # A newer successful unit: a command that ignored the handle would report this one.
    decoy_unit = detach_records.new_unit_name()
    decoy_runs = tmp_path / "decoy" / "build" / "runs"
    decoy = _front_end(monkeypatch, decoy_unit, "20260101-000001-2", decoy_runs, exit_code=0)
    newer = detach_records.unit_paths(unit).registry.stat().st_mtime + 60
    for path in (detach_records.unit_paths(decoy_unit).registry, detach_records.unit_paths(decoy_unit).sentinel):
        os.utime(path, (newer, newer))
    assert detach_records.newest_unit() == decoy_unit
    assert decoy.run_dir != run.run_dir
    assert run.run_dir.resolve().is_relative_to(tmp_path.resolve())

    waited = runner.invoke(app, ["wait", unit, "--json"])
    assert waited.exit_code == 1, waited.output
    status = runner.invoke(app, ["status", unit, "--json"])
    assert status.exit_code == 0, status.output
    triaged = runner.invoke(app, ["triage", unit, "--json"])
    assert triaged.exit_code == 0, triaged.output

    for result in (waited, status):
        record = json.loads(result.stdout)
        assert (record["unit"], record["run_id"], record["run_dir"]) == (unit, run.run_id, str(run.run_dir))
        assert (record["state"], record["exit_code"]) == ("failed", 1)
    triage_doc = json.loads(triaged.stdout)
    assert (triage_doc["run_id"], triage_doc["failing_step"]) == (run.run_id, "kas_build")
