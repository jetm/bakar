"""Tests for the ``bakar monitor`` command.

Drives the command through the Typer ``CliRunner``. Both heavy probes
(``probe_cluster`` and ``probe_build_daemon``) are monkeypatched on the
command module so no real ``sccache``/``docker`` subprocess runs, and the
bitbake event-log reader (``normalize``) is patched to return synthetic task
data so a base64-pickled raw log is not needed. The throttle test exercises the
``_DaemonProbe`` window in isolation.

Workspace shape mirrors ``test_cli_log.py``: tests build
``<tmp_path>/nxp/build/runs/<run-id>/`` so workspace detection picks NXP and
``cfg.runs_dir`` (= ``workspace/nxp/build/runs``) finds the run.
"""

from __future__ import annotations

import base64
import json
import pickle
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from rich.console import Console

import bakar.commands.monitor as monitor_module
import bakar.eventlog_normalize as eventlog_normalize_module
from bakar import eventlog
from bakar.cli import app
from bakar.diagnostics import BuildDaemonReport, CcacheReport, ClusterReport
from bakar.probes import ClusterCapacity

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner as _CliRunner

pytestmark = pytest.mark.unit

_RUN_ID = "20260601-120000"


@pytest.fixture
def nxp_workspace_with_run(tmp_path: Path) -> Path:
    """NXP workspace with one run dir at the NXP layout (no raw event log)."""
    run = tmp_path / "nxp" / "build" / "runs" / _RUN_ID
    run.mkdir(parents=True)
    return tmp_path


def _reachable_cluster() -> ClusterReport:
    return ClusterReport(
        reachable=True,
        capacity=ClusterCapacity(num_servers=2, num_cpus=64, in_progress=7, servers=None),
    )


def _running_daemon() -> BuildDaemonReport:
    return BuildDaemonReport(
        running=True,
        cache_hits=10,
        cache_misses=4,
        distributed=4,
        dist_errors=0,
        per_node=(("10.42.0.2:10501", 4),),
    )


def _synthetic_artifact() -> dict[str, Any]:
    """A normalized event-log artifact with one running, one done, one failed task."""
    return {
        "schema_version": 1,
        "build": {
            "started": None,
            "completed": None,
            "outcome": "unknown",
            "tasks_total": 100,
            "tasks_completed": 60,
            "tasks_active": 1,
        },
        "tasks": [
            {"recipe": "busybox-1.36.1-r0", "task": "do_compile", "outcome": "succeeded", "started": 1.0},
            {"recipe": "zlib-1.3-r0", "task": "do_configure", "outcome": None, "started": 2.0},
            {"recipe": "linux-imx-6.12-r0", "task": "do_compile", "outcome": "failed", "started": 3.0},
            {
                "recipe": "glibc-locale-2.39-r0",
                "task": "do_packagedata_setscene",
                "outcome": "failed_silent",
                "started": 4.0,
            },
        ],
        "setscene": {"covered": 0, "notcovered": 0, "total": 0, "per_recipe": []},
        "failures": [{"recipe": "linux-imx-6.12-r0", "task": "do_compile", "logfile": "/x/log", "errprinted": True}],
    }


def _synthetic_artifact_classified() -> dict[str, Any]:
    """Sibling of :func:`_synthetic_artifact` whose running task carries a classified backend.

    Same shape, but the running ``zlib-1.3-r0``/``do_configure`` task's row
    also has ``cache_backend`` set to ``"sccache"``, matching the classified
    state ``eventlog.running_from_rows`` passes through verbatim.
    """
    artifact = _synthetic_artifact()
    for row in artifact["tasks"]:
        if row["recipe"] == "zlib-1.3-r0" and row["task"] == "do_configure":
            row["cache_backend"] = "sccache"
    return artifact


@pytest.fixture
def patched_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch both heavy probes and the event-log reader on the monitor module."""
    # sccache_dist defaults False (BuildConfig), so force it on - these tests
    # exercise the cluster/sccache-daemon branch of _snapshot's cache split.
    monkeypatch.setenv("BAKAR_SCCACHE_DIST", "1")
    monkeypatch.setattr(monitor_module, "probe_cluster", lambda _url: _reachable_cluster())
    monkeypatch.setattr(monitor_module, "probe_build_daemon", _running_daemon)
    monkeypatch.setattr(monitor_module, "_progress_artifact", lambda _path: _synthetic_artifact())
    # running_tasks re-reads the log via eventlog_normalize.normalize, so patch it there too.
    monkeypatch.setattr(eventlog_normalize_module, "normalize", lambda _path: _synthetic_artifact())
    # is_build_running shells out to /proc; force a deterministic "finished".
    monkeypatch.setattr(monitor_module, "is_build_running", lambda _run_dir: (False, None, False))


def test_monitor_is_registered(runner: _CliRunner) -> None:
    result = runner.invoke(app, ["monitor", "--help"])

    assert result.exit_code == 0
    assert "monitor" in result.output


def test_json_once_emits_cluster_and_build(
    runner: _CliRunner,
    nxp_workspace_with_run: Path,
    patched_probes: None,
) -> None:
    """``--json --once`` writes one valid JSON doc carrying cluster + build keys."""
    result = runner.invoke(
        app,
        ["monitor", "--json", "--once", "--workspace", str(nxp_workspace_with_run)],
    )

    assert result.exit_code == 0, result.stderr
    doc = json.loads(result.stdout)
    assert doc["run"] == _RUN_ID
    assert doc["cluster"]["capacity"] == {
        "num_servers": 2,
        "num_cpus": 64,
        "in_progress": 7,
        "servers": None,
    }
    assert doc["build_daemon"]["verdict"] == "DISTRIBUTING"
    build = doc["build"]
    # Runqueue progress comes from the synthetic stats: 60 of 100, 40 left.
    assert build["tasks_total"] == 100
    assert build["tasks_done"] == 60
    assert build["tasks_remaining"] == 40
    # Only the real do_compile failure counts as failed; the failed_silent
    # setscene rejection is a recovered cache miss, reported separately.
    assert build["tasks_failed"] == 1
    assert build["tasks_setscene_rerun"] == 1
    assert build["tasks_running"] == 1
    assert build["running"] == [
        {"recipe": "zlib-1.3-r0", "task": "do_configure", "cache_backend": None, "started": 2.0}
    ]
    # The running entry's start time is the fixture zlib task's TaskStarted time.
    assert build["running"][0]["started"] == 2.0
    assert build["live"] is False
    # Elapsed starts from the run-dir name (BuildStarted carries no time), but
    # this run is not live and its fixture dir holds no events.jsonl, so there is
    # no end to measure to and it reports null rather than growing with the clock.
    assert build["elapsed_seconds"] is None


def test_json_once_unparseable_run_id_reports_null_elapsed(
    runner: _CliRunner,
    tmp_path: Path,
    patched_probes: None,
) -> None:
    """An unparseable run-dir name (no leading 15-char timestamp) yields a
    null ``elapsed_seconds`` rather than raising - covers ``_run_started_epoch``
    returning ``None`` after its move to ``commands/_run_roots.py``. None of the
    other fixtures in this file use an unparseable run-id name, so this is the
    only coverage of that branch through the promoted helper."""
    run = tmp_path / "nxp" / "build" / "runs" / "not-a-timestamp"
    run.mkdir(parents=True)

    result = runner.invoke(
        app,
        ["monitor", "--json", "--once", "--workspace", str(tmp_path)],
    )

    assert result.exit_code == 0, result.stderr
    build = json.loads(result.stdout)["build"]
    assert build["elapsed_seconds"] is None


def test_json_once_omits_decoration_on_stdout(
    runner: _CliRunner,
    nxp_workspace_with_run: Path,
    patched_probes: None,
) -> None:
    """stdout is pure JSON; nothing else is written there in --json mode."""
    result = runner.invoke(
        app,
        ["monitor", "--json", "--once", "--workspace", str(nxp_workspace_with_run)],
    )

    assert result.exit_code == 0
    # The whole stdout must parse as a single JSON document.
    json.loads(result.stdout)


def test_progress_falls_back_before_runqueue_total_known(
    runner: _CliRunner,
    nxp_workspace_with_run: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before the runqueue total is known (no runQueueTaskStarted yet), done
    falls back to the succeeded-task count and remaining is null."""
    artifact = _synthetic_artifact()
    artifact["build"]["tasks_total"] = None
    artifact["build"]["tasks_completed"] = None
    artifact["build"]["tasks_active"] = None
    monkeypatch.setenv("BAKAR_SCCACHE_DIST", "1")
    monkeypatch.setattr(monitor_module, "probe_cluster", lambda _url: _reachable_cluster())
    monkeypatch.setattr(monitor_module, "probe_build_daemon", _running_daemon)
    monkeypatch.setattr(monitor_module, "_progress_artifact", lambda _path: artifact)
    monkeypatch.setattr(eventlog_normalize_module, "normalize", lambda _path: artifact)
    monkeypatch.setattr(monitor_module, "is_build_running", lambda _run_dir: (False, None, False))

    result = runner.invoke(
        app,
        ["monitor", "--json", "--once", "--workspace", str(nxp_workspace_with_run)],
    )

    assert result.exit_code == 0, result.stderr
    build = json.loads(result.stdout)["build"]
    assert build["tasks_total"] is None
    assert build["tasks_done"] == 1  # fallback: one succeeded task seen
    assert build["tasks_remaining"] is None


def test_no_active_run_json_exits_nonzero(
    runner: _CliRunner,
    tmp_path: Path,
) -> None:
    """No build/runs dir: --json exits 1 with a machine-readable error doc."""
    (tmp_path / "nxp").mkdir()

    result = runner.invoke(app, ["monitor", "--json", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    doc = json.loads(result.stdout)
    assert "no runs" in doc["error"]


def test_no_active_run_human_exits_nonzero(
    runner: _CliRunner,
    tmp_path: Path,
) -> None:
    """No build/runs dir: the human path exits 1 with a clear stderr message."""
    (tmp_path / "nxp").mkdir()

    result = runner.invoke(app, ["monitor", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    assert "no runs yet" in result.stderr


def test_watch_requires_json(runner: _CliRunner, nxp_workspace_with_run: Path) -> None:
    """``--watch`` without ``--json`` exits 2 (it is NDJSON-only)."""
    result = runner.invoke(
        app,
        ["monitor", "--watch", "--workspace", str(nxp_workspace_with_run)],
    )

    assert result.exit_code == 2
    assert "--watch is only meaningful with --json" in result.stderr


def test_watch_emits_ndjson_and_stops_when_finished(
    runner: _CliRunner,
    nxp_workspace_with_run: Path,
    patched_probes: None,
) -> None:
    """``--json --watch`` emits one compact NDJSON line then stops (build finished)."""
    result = runner.invoke(
        app,
        ["monitor", "--json", "--watch", "--workspace", str(nxp_workspace_with_run)],
    )

    assert result.exit_code == 0, result.stderr
    lines = [ln for ln in result.stdout.splitlines() if ln.strip()]
    # The synthetic build reports live=False on the first probe, so the watch
    # loop emits exactly one snapshot and returns.
    assert len(lines) == 1
    doc = json.loads(lines[0])
    # Compact: json.dumps(obj) has no indentation.
    assert lines[0] == json.dumps(doc)


def test_json_once_includes_cache_backend_for_classified_task(
    runner: _CliRunner,
    nxp_workspace_with_run: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A running task with a classified cache backend carries it in the JSON doc."""
    artifact = _synthetic_artifact_classified()
    monkeypatch.setenv("BAKAR_SCCACHE_DIST", "1")
    monkeypatch.setattr(monitor_module, "probe_cluster", lambda _url: _reachable_cluster())
    monkeypatch.setattr(monitor_module, "probe_build_daemon", _running_daemon)
    monkeypatch.setattr(monitor_module, "_progress_artifact", lambda _path: artifact)
    monkeypatch.setattr(eventlog_normalize_module, "normalize", lambda _path: artifact)
    monkeypatch.setattr(monitor_module, "is_build_running", lambda _run_dir: (False, None, False))

    result = runner.invoke(
        app,
        ["monitor", "--json", "--once", "--workspace", str(nxp_workspace_with_run)],
    )

    assert result.exit_code == 0, result.stderr
    build = json.loads(result.stdout)["build"]
    assert build["running"] == [
        {"recipe": "zlib-1.3-r0", "task": "do_configure", "cache_backend": "sccache", "started": 2.0}
    ]


def test_watch_ndjson_lines_include_cache_backend_for_classified_task(
    runner: _CliRunner,
    nxp_workspace_with_run: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--json --watch``'s NDJSON output carries ``cache_backend`` on running-task entries.

    The ``--json``-only test above only exercises the single-snapshot path;
    ``_run_watch`` builds its own doc via a separate loop, so this covers that
    code path explicitly rather than assuming it matches.
    """
    artifact = _synthetic_artifact_classified()
    monkeypatch.setenv("BAKAR_SCCACHE_DIST", "1")
    monkeypatch.setattr(monitor_module, "probe_cluster", lambda _url: _reachable_cluster())
    monkeypatch.setattr(monitor_module, "probe_build_daemon", _running_daemon)
    monkeypatch.setattr(monitor_module, "_progress_artifact", lambda _path: artifact)
    monkeypatch.setattr(eventlog_normalize_module, "normalize", lambda _path: artifact)
    monkeypatch.setattr(monitor_module, "is_build_running", lambda _run_dir: (False, None, False))

    result = runner.invoke(
        app,
        ["monitor", "--json", "--watch", "--workspace", str(nxp_workspace_with_run)],
    )

    assert result.exit_code == 0, result.stderr
    lines = [ln for ln in result.stdout.splitlines() if ln.strip()]
    assert len(lines) == 1
    doc = json.loads(lines[0])
    assert doc["build"]["running"] == [
        {"recipe": "zlib-1.3-r0", "task": "do_configure", "cache_backend": "sccache", "started": 2.0}
    ]


def test_plain_render_unclassified_task_has_no_badge_and_no_error(
    runner: _CliRunner,
    nxp_workspace_with_run: Path,
    patched_probes: None,
) -> None:
    """A running task with no cache-backend classification renders with no badge.

    ``patched_probes`` supplies the default synthetic artifact, whose running
    task has no ``cache_backend`` key (unclassified). Under the CliRunner,
    stderr is not a TTY, so ``monitor --once`` (no ``--json``) takes the plain
    ``_render_plain`` path and must render the task row without a ``cache=``
    suffix and without raising.
    """
    result = runner.invoke(
        app,
        ["monitor", "--once", "--workspace", str(nxp_workspace_with_run)],
    )

    assert result.exit_code == 0, result.stderr
    assert "do_configure" in result.stderr
    assert "cache=" not in result.stderr


def test_daemon_probe_throttle_caches_within_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_DaemonProbe`` calls the heavy probe at most once inside its window."""
    calls = {"n": 0}

    def _count() -> BuildDaemonReport:
        calls["n"] += 1
        return BuildDaemonReport(running=False)

    monkeypatch.setattr(monitor_module, "probe_build_daemon", _count)

    fake_now = {"t": 100.0}
    monkeypatch.setattr(monitor_module.time, "monotonic", lambda: fake_now["t"])

    probe = monitor_module._DaemonProbe(throttle=3.0)
    probe.get()
    probe.get()
    fake_now["t"] = 102.0  # still inside the 3s window
    probe.get()

    assert calls["n"] == 1, "probe_build_daemon called more than once within the throttle window"

    fake_now["t"] = 104.0  # past the window
    probe.get()
    assert calls["n"] == 2, "probe_build_daemon should re-probe once the window elapses"


def test_unreachable_cluster_does_not_crash_json(
    runner: _CliRunner,
    nxp_workspace_with_run: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreachable scheduler is reported in the doc, not raised."""
    monkeypatch.setenv("BAKAR_SCCACHE_DIST", "1")
    monkeypatch.setattr(
        monitor_module,
        "probe_cluster",
        lambda _url: ClusterReport(reachable=False, error="scheduler unreachable"),
    )
    monkeypatch.setattr(monitor_module, "probe_build_daemon", lambda: BuildDaemonReport(running=False))
    monkeypatch.setattr(monitor_module, "_progress_artifact", lambda _path: _synthetic_artifact())
    monkeypatch.setattr(eventlog_normalize_module, "normalize", lambda _path: _synthetic_artifact())
    monkeypatch.setattr(monitor_module, "is_build_running", lambda _run_dir: (False, None, False))

    result = runner.invoke(
        app,
        ["monitor", "--json", "--once", "--workspace", str(nxp_workspace_with_run)],
    )

    assert result.exit_code == 0, result.stderr
    doc = json.loads(result.stdout)
    assert doc["cluster"]["reachable"] is False
    assert doc["cluster"]["capacity"] is None
    assert "unreachable" in doc["cluster"]["error"]
    assert doc["build_daemon"] is None


def _host_cfg_stub(
    *,
    bind_host: str | None,
    bb_hashserve: str | None = None,
    prserv_host: str | None = None,
) -> Any:
    """Minimal cfg stand-in carrying only the fields ``_daemon_status`` reads."""
    from pathlib import Path
    from types import SimpleNamespace

    return SimpleNamespace(
        cluster_bind_host=bind_host,
        hashserv_state_key=Path("/sstate"),
        prserv_state_key=Path("/sstate"),
        bb_hashserve=bb_hashserve,
        prserv_host=prserv_host,
    )


def test_daemon_status_central_tier_takes_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    """When the central tier is configured, report its endpoints, not the per-workspace ports."""
    monkeypatch.setattr(monitor_module.hashserv, "central_listening", lambda _h, _p, **_k: True)
    monkeypatch.setattr(monitor_module.prserv, "central_listening", lambda _h, _p, **_k: True)

    def _must_not_probe(*_a, **_k):
        raise AssertionError("per-workspace daemon probe used while central tier is configured")

    monkeypatch.setattr(monitor_module.hashserv, "is_running", _must_not_probe)
    monkeypatch.setattr(monitor_module.prserv, "is_running", _must_not_probe)

    status = monitor_module._daemon_status(
        _host_cfg_stub(bind_host="10.42.0.1", bb_hashserve="10.42.0.1:8686", prserv_host="10.42.0.1:8585")
    )

    assert status == {
        "hashserv": {"url": "10.42.0.1:8686", "running": True},
        "prserv": {"host": "10.42.0.1:8585", "running": True},
    }


def test_daemon_status_central_tier_reports_down_when_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    """A configured-but-unreachable central endpoint shows running False, not the stale port up."""
    monkeypatch.setattr(monitor_module.hashserv, "central_listening", lambda _h, _p, **_k: False)
    monkeypatch.setattr(monitor_module.prserv, "central_listening", lambda _h, _p, **_k: False)

    status = monitor_module._daemon_status(
        _host_cfg_stub(bind_host="10.42.0.1", bb_hashserve="10.42.0.1:8686", prserv_host="10.42.0.1:8585")
    )

    assert status["hashserv"] == {"url": "10.42.0.1:8686", "running": False}
    assert status["prserv"] == {"host": "10.42.0.1:8585", "running": False}


@pytest.mark.parametrize("central", ["prserv", "hashserv"])
def test_daemon_status_central_prserv_or_hashserv_alone_keeps_the_local_one(
    monkeypatch: pytest.MonkeyPatch,
    central: str,
) -> None:
    """With one service central, the other is still reported from its per-workspace daemon."""
    monkeypatch.setattr(monitor_module.hashserv, "central_listening", lambda _h, _p, **_k: True)
    monkeypatch.setattr(monitor_module.prserv, "central_listening", lambda _h, _p, **_k: True)
    monkeypatch.setattr(monitor_module.hashserv, "_workspace_port", lambda _k: 60701)
    monkeypatch.setattr(monitor_module.prserv, "_workspace_port", lambda _k: 57423)
    monkeypatch.setattr(monitor_module.hashserv, "is_running", lambda _k: False)
    monkeypatch.setattr(monitor_module.prserv, "is_running", lambda _k, bind_host="localhost": False)
    cfg = _host_cfg_stub(
        bind_host="10.42.0.1",
        bb_hashserve="central:8686" if central == "hashserv" else None,
        prserv_host="central:8585" if central == "prserv" else None,
    )

    status = monitor_module._daemon_status(cfg)

    if central == "prserv":
        assert status == {
            "hashserv": {"url": "ws://10.42.0.1:60701", "running": False},
            "prserv": {"host": "central:8585", "running": True},
        }
    else:
        assert status == {
            "hashserv": {"url": "central:8686", "running": True},
            "prserv": {"host": "10.42.0.1:57423", "running": False},
        }


def test_daemon_status_returns_addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_daemon_status`` reports both daemon addresses + liveness."""
    monkeypatch.setattr(monitor_module.hashserv, "_workspace_port", lambda _k: 60701)
    monkeypatch.setattr(monitor_module.prserv, "_workspace_port", lambda _k: 57423)
    monkeypatch.setattr(monitor_module.hashserv, "is_running", lambda _k: True)
    monkeypatch.setattr(monitor_module.prserv, "is_running", lambda _k, bind_host="localhost": True)

    status = monitor_module._daemon_status(_host_cfg_stub(bind_host="10.42.0.1"))

    assert status == {
        "hashserv": {"url": "ws://10.42.0.1:60701", "running": True},
        "prserv": {"host": "10.42.0.1:57423", "running": True},
    }


def test_daemon_status_defaults_bind_host_to_localhost(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unset cluster_bind_host falls back to localhost (the daemon default)."""
    monkeypatch.setattr(monitor_module.hashserv, "_workspace_port", lambda _k: 60701)
    monkeypatch.setattr(monitor_module.prserv, "_workspace_port", lambda _k: 57423)
    monkeypatch.setattr(monitor_module.hashserv, "is_running", lambda _k: False)
    monkeypatch.setattr(monitor_module.prserv, "is_running", lambda _k, bind_host="localhost": False)

    status = monitor_module._daemon_status(_host_cfg_stub(bind_host=None))

    assert status["hashserv"]["url"] == "ws://localhost:60701"
    assert status["prserv"]["host"] == "localhost:57423"


@pytest.mark.parametrize(
    ("running", "port_file", "expected"),
    [
        pytest.param(True, "50123\n", 50123, id="running_uses_recorded"),
        pytest.param(False, "50123\n", 60701, id="stopped_uses_derived"),
        pytest.param(True, None, 60701, id="running_without_port_file_uses_derived"),
        pytest.param(True, "garbage\n", 60701, id="running_with_unreadable_port_uses_derived"),
    ],
)
def test_daemon_status_recorded_port(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    running: bool,
    port_file: str | None,
    expected: int,
) -> None:
    """The hashserv address follows the port file only while the daemon runs."""
    (tmp_path / ".bakar").mkdir()
    (tmp_path / ".bakar" / "hashserv.pid").write_text("4242\n")
    if port_file is not None:
        (tmp_path / ".bakar" / "hashserv.port").write_text(port_file)
    monkeypatch.setattr(monitor_module.hashserv, "_workspace_port", lambda _k: 60701)
    monkeypatch.setattr(monitor_module.hashserv, "is_running", lambda _k: running)
    monkeypatch.setattr(monitor_module.prserv, "is_running", lambda _k, bind_host="localhost": False)
    cfg = _host_cfg_stub(bind_host="10.42.0.1")
    cfg.hashserv_state_key = tmp_path

    status = monitor_module._daemon_status(cfg)

    assert status["hashserv"] == {"url": f"ws://10.42.0.1:{expected}", "running": running}


def test_render_daemons_shows_addresses_and_state() -> None:
    """``_render_daemons`` renders bare host:port plus an up/down marker per daemon."""
    line = monitor_module._render_daemons(
        {
            "hashserv": {"url": "ws://10.42.0.1:60701", "running": True},
            "prserv": {"host": "10.42.0.1:57423", "running": False},
        }
    )

    assert line is not None
    text = line.plain
    assert "hashserv 10.42.0.1:60701" in text
    assert "prserv 10.42.0.1:57423" in text
    assert "up" in text  # hashserv is up
    assert "down" in text  # prserv is down


def test_render_daemons_empty_returns_none() -> None:
    """No managed daemons (non-host build): the daemon line is suppressed entirely."""
    assert monitor_module._render_daemons({}) is None


def test_json_once_includes_daemons(
    runner: _CliRunner,
    nxp_workspace_with_run: Path,
    patched_probes: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The snapshot doc carries the resolved ``daemons`` block on the JSON path."""
    sentinel = {
        "hashserv": {"url": "ws://10.42.0.1:60701", "running": True},
        "prserv": {"host": "10.42.0.1:57423", "running": True},
    }
    monkeypatch.setattr(monitor_module, "_daemon_status", lambda _cfg: sentinel)

    result = runner.invoke(
        app,
        ["monitor", "--json", "--once", "--workspace", str(nxp_workspace_with_run)],
    )

    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout)["daemons"] == sentinel


def _running_daemon_with_langs() -> BuildDaemonReport:
    return BuildDaemonReport(
        running=True,
        cache_hits=152,
        cache_misses=50,
        distributed=40,
        dist_errors=1,
        per_node=(("10.42.0.2:10501", 40),),
        cache_hits_by_lang={"C/C++": 100, "Rust": 52},
        cache_misses_by_lang={"C/C++": 40, "Rust": 10},
    )


def test_json_once_build_daemon_carries_per_language(
    runner: _CliRunner,
    nxp_workspace_with_run: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--json`` surfaces the per-language breakdown under ``build_daemon`` and
    keeps every existing top-level snapshot key."""
    monkeypatch.setenv("BAKAR_SCCACHE_DIST", "1")
    monkeypatch.setattr(monitor_module, "probe_cluster", lambda _url: _reachable_cluster())
    monkeypatch.setattr(monitor_module, "probe_build_daemon", _running_daemon_with_langs)
    monkeypatch.setattr(monitor_module, "_progress_artifact", lambda _path: _synthetic_artifact())
    monkeypatch.setattr(eventlog_normalize_module, "normalize", lambda _path: _synthetic_artifact())
    monkeypatch.setattr(monitor_module, "is_build_running", lambda _run_dir: (False, None, False))

    result = runner.invoke(
        app,
        ["monitor", "--json", "--once", "--workspace", str(nxp_workspace_with_run)],
    )

    assert result.exit_code == 0, result.stderr
    doc = json.loads(result.stdout)
    # The pre-existing top-level contract is preserved.
    assert set(doc) >= {"run", "cluster", "build_daemon", "build", "daemons"}
    build_daemon = doc["build_daemon"]
    assert build_daemon["hits_by_lang"] == {"C/C++": 100, "Rust": 52}
    assert build_daemon["misses_by_lang"] == {"C/C++": 40, "Rust": 10}


def _available_ccache() -> CcacheReport:
    return CcacheReport(available=True, cache_hits=120, cache_misses=30)


def test_json_once_defaults_to_ccache_branch(
    runner: _CliRunner,
    nxp_workspace_with_run: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With sccache-dist off (the ``BuildConfig`` default), the snapshot reports
    ccache stats instead of cluster/build_daemon. Mirrors the mutually-exclusive
    split ``steps/kas_build.py``'s live-UI cache probe already applies.

    Forces ``BAKAR_SCCACHE_DIST=0`` so the assertion holds regardless of the
    executing machine's real ``~/.config/bakar/config.toml`` - the env tier
    outranks user config in ``resolve()``'s four-level stack (mirrors
    ``test_config.py::test_resolve_sccache_dist_env_disables_over_user_config``).
    Without this, a developer machine with ``[build] sccache_dist = true``
    genuinely configured (e.g. for real sccache-dist-cluster use) fails this
    test through no fault of the code under test.
    """
    monkeypatch.setenv("BAKAR_SCCACHE_DIST", "0")
    # Force ccache ON too: the env tier outranks user config, so a dev machine
    # with `[build] ccache = false` genuinely configured does not skip the ccache
    # branch and fail this test through no fault of the code under test (mirrors
    # the BAKAR_SCCACHE_DIST=0 guard above).
    monkeypatch.setenv("BAKAR_CCACHE", "1")

    def _must_not_probe_cluster(*_a: Any, **_k: Any) -> None:
        raise AssertionError("probe_cluster called while sccache-dist is off")

    monkeypatch.setattr(monitor_module, "probe_cluster", _must_not_probe_cluster)
    monkeypatch.setattr(monitor_module, "probe_ccache", lambda _dir: _available_ccache())
    monkeypatch.setattr(monitor_module, "_progress_artifact", lambda _path: _synthetic_artifact())
    monkeypatch.setattr(eventlog_normalize_module, "normalize", lambda _path: _synthetic_artifact())
    monkeypatch.setattr(monitor_module, "is_build_running", lambda _run_dir: (False, None, False))

    result = runner.invoke(
        app,
        ["monitor", "--json", "--once", "--workspace", str(nxp_workspace_with_run)],
    )

    assert result.exit_code == 0, result.stderr
    doc = json.loads(result.stdout)
    assert doc["cluster"] is None
    assert doc["build_daemon"] is None
    assert doc["ccache"] == {"cache_hits": 120, "cache_misses": 30, "hit_rate": 80.0}


def test_json_once_ccache_unavailable_is_none(
    runner: _CliRunner,
    nxp_workspace_with_run: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unavailable ccache (binary missing, dir absent) reports ``ccache: null``, not a crash."""
    monkeypatch.setattr(monitor_module, "probe_cluster", lambda _url: _reachable_cluster())
    monkeypatch.setattr(
        monitor_module,
        "probe_ccache",
        lambda _dir: CcacheReport(available=False, error="ccache binary not on PATH"),
    )
    monkeypatch.setattr(monitor_module, "_progress_artifact", lambda _path: _synthetic_artifact())
    monkeypatch.setattr(eventlog_normalize_module, "normalize", lambda _path: _synthetic_artifact())
    monkeypatch.setattr(monitor_module, "is_build_running", lambda _run_dir: (False, None, False))

    result = runner.invoke(
        app,
        ["monitor", "--json", "--once", "--workspace", str(nxp_workspace_with_run)],
    )

    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout)["ccache"] is None


def test_progress_artifact_matches_full_normalize_over_growing_log(tmp_path: Path) -> None:
    """Incremental progress equals a full normalize after each append."""
    from pathlib import Path as _Path

    fixture = _Path(__file__).parent / "fixtures" / "bitbake_eventlog.json"
    lines = [ln for ln in fixture.read_text(encoding="utf-8").splitlines() if ln.strip()]
    log = tmp_path / "bitbake_eventlog.json"
    log.write_text("", encoding="utf-8")
    third = max(1, len(lines) // 3)
    for stop in (third, 2 * third, len(lines)):
        written = log.read_text(encoding="utf-8").count("\n")
        with log.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines[written:stop]) + "\n")
        assert monitor_module._progress_artifact(log) == eventlog_normalize_module.normalize(log)


def test_progress_artifact_does_not_call_full_normalize(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "bitbake_eventlog.json"
    log.write_text("", encoding="utf-8")

    def _boom(_path: Path) -> dict[str, Any]:
        raise AssertionError("monitor must not re-normalize the whole log")

    monkeypatch.setattr(eventlog_normalize_module, "normalize", _boom)
    monitor_module._progress_artifact(log)
    monitor_module._progress_artifact(log)


def _full_recent_errors(text: str, limit: int = 5) -> list[str]:
    hits: list[str] = []
    for line in text.splitlines()[-monitor_module._KAS_TAIL_LINES :]:
        m = monitor_module.SEVERITY_PASSTHROUGH.search(line)
        if m and m.group(1) in ("ERROR", "FATAL"):
            hits.append(line.strip())
    return hits[-limit:]


def test_recent_kas_errors_tail_read_equals_full_read(tmp_path: Path) -> None:
    """A log far larger than the tail window yields the same errors as a full read."""
    kas_log = tmp_path / "kas.log"
    filler = "NOTE: " + "x" * 120 + "\n"
    body = filler * 6000 + "".join(f"ERROR: failure {i}\n" for i in range(8)) + filler * 50
    assert len(body.encode()) > monitor_module._KAS_TAIL_BYTES
    kas_log.write_text(body, encoding="utf-8")
    assert monitor_module._recent_kas_errors(kas_log) == _full_recent_errors(body)
    assert monitor_module._recent_kas_errors(kas_log)[-1] == "ERROR: failure 7"


def test_recent_kas_errors_small_and_missing_log(tmp_path: Path) -> None:
    kas_log = tmp_path / "kas.log"
    assert monitor_module._recent_kas_errors(kas_log) == []
    kas_log.write_text("ERROR: boom\nNOTE: ok\nFATAL: dead\n", encoding="utf-8")
    assert monitor_module._recent_kas_errors(kas_log) == ["ERROR: boom", "FATAL: dead"]


def test_run_option_reaches_run_selection(
    runner: _CliRunner,
    nxp_workspace_with_run: Path,
    patched_probes: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--run <id>`` is handed to run selection, which then picks that run over the newer one."""
    newer = nxp_workspace_with_run / "nxp" / "build" / "runs" / "20260602-120000"
    newer.mkdir()
    seen: list[tuple[Path, str | None]] = []
    real = monitor_module._resolve_run_dir

    def _spy(runs_dir: Path, run: str | None) -> Path:
        chosen = real(runs_dir, run)
        seen.append((chosen, run))
        return chosen

    monkeypatch.setattr(monitor_module, "_resolve_run_dir", _spy)

    result = runner.invoke(
        app,
        ["monitor", "--json", "--run", _RUN_ID, "--workspace", str(nxp_workspace_with_run)],
    )

    assert result.exit_code == 0, result.stderr
    assert [(chosen.name, run) for chosen, run in seen] == [(_RUN_ID, _RUN_ID)]


def test_scheduler_option_reaches_the_cluster_query(
    runner: _CliRunner,
    nxp_workspace_with_run: Path,
    patched_probes: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--scheduler URL`` is the URL ``probe_cluster`` is asked about, ahead of any configured default."""
    queried: list[str | None] = []

    def _probe(url: str | None) -> ClusterReport:
        queried.append(url)
        return _reachable_cluster()

    monkeypatch.setattr(monitor_module, "probe_cluster", _probe)

    result = runner.invoke(
        app,
        [
            "monitor",
            "--json",
            "--scheduler",
            "http://sched.invalid:10600",
            "--workspace",
            str(nxp_workspace_with_run),
        ],
    )

    assert result.exit_code == 0, result.stderr
    assert queried == ["http://sched.invalid:10600"]


def test_watch_sleeps_for_the_requested_interval(
    runner: _CliRunner,
    nxp_workspace_with_run: Path,
    patched_probes: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--json --watch -n 0.01`` sleeps 0.01s between a live snapshot and the final one."""
    states = iter([(True, 1234, True), (False, None, False)])
    monkeypatch.setattr(monitor_module, "is_build_running", lambda _run_dir: next(states))
    slept: list[float] = []
    test_thread = threading.get_ident()

    def record_sleep(seconds: float) -> None:
        if threading.get_ident() == test_thread:
            slept.append(seconds)

    monkeypatch.setattr(monitor_module.time, "sleep", record_sleep)

    result = runner.invoke(
        app,
        ["monitor", "--json", "--watch", "-n", "0.01", "--workspace", str(nxp_workspace_with_run)],
    )

    assert result.exit_code == 0, result.stderr
    lines = [ln for ln in result.stdout.splitlines() if ln.strip()]
    assert [json.loads(ln)["build"]["live"] for ln in lines] == [True, False]
    assert slept == [0.01]


def test_recent_kas_errors_long_lines_tail_equals_full_read(tmp_path: Path) -> None:
    """400 lines longer than the first read window still yield every error a full read shows."""
    kas_log = tmp_path / "kas.log"
    long_line = "| Running rustc " + "y" * 800 + "\n"
    errors = "ERROR: task failed\n" + "".join(f"ERROR: Logfile of failure stored in: /x/log.{i}\n" for i in range(4))
    body = long_line * 600 + errors + long_line * 395
    assert len(long_line.encode()) * 395 > monitor_module._KAS_TAIL_BYTES
    kas_log.write_text(body, encoding="utf-8")
    expected = _full_recent_errors(body)
    assert len(expected) == 5
    assert monitor_module._recent_kas_errors(kas_log) == expected


def test_recent_kas_errors_split_multibyte_first_line_reads_each_byte_once(tmp_path: Path) -> None:
    """Every window start lands mid-character; the result still equals a full read.

    The doubling reads only the bytes in front of what it already holds, so the
    bytes read total the final window, not the sum of every window tried.
    """
    import io

    euro_line = "€" * 1000 + "\n"  # 3001 bytes, so 400 lines overflow two doublings
    errors = "".join(f"ERROR: failure {i}\n" for i in range(6))
    head = euro_line * 1000
    tail = euro_line * 300 + errors + euro_line * 98
    windows: list[int] = []
    w = monitor_module._KAS_TAIL_BYTES
    while w < monitor_module._KAS_TAIL_MAX_BYTES:
        windows.append(w)
        w *= 2
    windows.append(monitor_module._KAS_TAIL_MAX_BYTES)
    # Encode the 4 MB prefix once. Padding is ASCII, so a window start at or past
    # len(prefix) cannot be mid-character; every window exceeds the 3002 pads tried,
    # so each start falls inside the prefix and its byte is read straight from it.
    assert min(windows) > 3002
    prefix = (head + tail).encode()
    for pad in range(3001):
        total = len(prefix) + pad + 1
        starts = [total - w for w in windows if total - w > 0]
        if all(s < len(prefix) and prefix[s] & 0xC0 == 0x80 for s in starts):
            break
    else:
        pytest.fail("no padding puts every window start mid-character")
    body = head + tail + "a" * pad + "\n"
    raw = body.encode()
    kas_log = tmp_path / "kas.log"
    kas_log.write_bytes(raw)
    read_bytes = 0

    class _CountingReader(io.BufferedReader):
        def read(self, size: int | None = -1) -> bytes:
            nonlocal read_bytes
            chunk = super().read(size)
            read_bytes += len(chunk)
            return chunk

    # The base class is computed at runtime with type().
    class _CountingPath(type(kas_log)):  # ty: ignore[unsupported-base]
        def open(self, *_a, **_kw):
            return _CountingReader(io.FileIO(str(self), "rb"))

    expected = _full_recent_errors(body)
    assert len(expected) == 5
    assert monitor_module._recent_kas_errors(_CountingPath(kas_log)) == expected
    final_window = next(w for w in windows if raw[len(raw) - w :].count(b"\n") > monitor_module._KAS_TAIL_LINES)
    assert final_window > monitor_module._KAS_TAIL_BYTES, "the doubling path must run"
    assert read_bytes == final_window


# ---------------------------------------------------------------------------
# Event-log lines the reader could not fold
# ---------------------------------------------------------------------------
# The failure is injected: whether real input makes the parser raise (deeply nested
# JSON and RecursionError) depends on the C stack size of the host.
_UNFOLDABLE_LINE = "unfoldable\n"
_SKIP_NOTICE = "event line(s) could not be read"


def _monitor_over_event_log(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_text: str,
    *flags: str,
) -> Any:
    """Run ``monitor`` with stubbed probes and the real event-log reader."""
    real_line = eventlog._recognized_line

    def recognized_line(line: str, *args: Any) -> Any:
        if line == _UNFOLDABLE_LINE:
            raise TypeError("bad field")
        return real_line(line, *args)

    monkeypatch.setattr(eventlog, "_recognized_line", recognized_line)
    monkeypatch.setattr(monitor_module, "probe_cluster", lambda _url: _reachable_cluster())
    monkeypatch.setattr(monitor_module, "probe_build_daemon", _running_daemon)
    monkeypatch.setattr(monitor_module, "is_build_running", lambda _run_dir: (False, None, False))
    log = workspace / "nxp" / "build" / "runs" / _RUN_ID / "bitbake_eventlog.json"
    log.write_text(log_text, encoding="utf-8")
    result = runner.invoke(app, ["monitor", "--once", "--workspace", str(workspace), *flags])
    assert result.exit_code == 0, result.stderr
    return result


@pytest.mark.parametrize(("log_text", "expected"), [(_UNFOLDABLE_LINE, 1), ("", 0)])
def test_json_reports_skipped_lines(
    runner: _CliRunner,
    nxp_workspace_with_run: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_text: str,
    expected: int,
) -> None:
    result = _monitor_over_event_log(runner, nxp_workspace_with_run, monkeypatch, log_text, "--json")

    assert json.loads(result.stdout)["build"]["skipped_lines"] == expected


def test_plain_view_names_skipped_lines(
    runner: _CliRunner,
    nxp_workspace_with_run: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _monitor_over_event_log(runner, nxp_workspace_with_run, monkeypatch, _UNFOLDABLE_LINE)

    assert f"1 {_SKIP_NOTICE}" in result.stderr


def test_plain_view_of_healthy_log_has_no_skipped_lines_notice(
    runner: _CliRunner,
    nxp_workspace_with_run: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pathlib import Path as _Path

    healthy = (_Path(__file__).parent / "fixtures" / "bitbake_eventlog.json").read_text(encoding="utf-8")

    result = _monitor_over_event_log(runner, nxp_workspace_with_run, monkeypatch, healthy)

    assert _SKIP_NOTICE not in result.stderr


def _event_line(class_name: str, **fields: object) -> str:
    """One raw event-log line; the reader's unpickler maps any class to its stub."""
    # Reproduces bitbake's own wire format from a value built here; nothing untrusted is loaded.
    # nosemgrep: python.lang.security.deserialization.pickle.avoid-pickle
    payload = base64.b64encode(pickle.dumps(SimpleNamespace(**fields))).decode("ascii")
    return json.dumps({"class": class_name, "vars": payload}) + "\n"


def test_every_view_shows_an_interrupted_build(
    runner: _CliRunner, nxp_workspace_with_run: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stats = SimpleNamespace(total=10, completed=4, active=0)
    log_text = _event_line("bb.runqueue.runQueueTaskCompleted", stats=stats)
    log_text += _event_line("bb.event.BuildCompleted", _failures=0, _interrupted=1)
    shown = "build: [interrupted] 4/10 tasks (6 left)"

    plain = _monitor_over_event_log(runner, nxp_workspace_with_run, monkeypatch, log_text)
    as_json = _monitor_over_event_log(runner, nxp_workspace_with_run, monkeypatch, log_text, "--json")
    build = json.loads(as_json.stdout)["build"]
    console = Console(width=200)
    with console.capture() as rich_view:
        console.print(monitor_module._render({"cluster": None, "ccache": None, "build": build}))

    assert (build["outcome"], build["tasks_done"], build["tasks_remaining"]) == ("interrupted", 4, 6)
    assert shown in plain.stderr
    assert shown in rich_view.get()


@pytest.mark.parametrize(("skipped", "shown"), [(2, True), (0, False)])
def test_rich_view_names_skipped_lines(skipped: int, shown: bool) -> None:
    build = {
        "live": False,
        "outcome": "unknown",
        "elapsed_seconds": None,
        "tasks_done": 0,
        "tasks_total": None,
        "tasks_remaining": None,
        "tasks_running": 0,
        "tasks_failed": 0,
        "running": [],
        "failures": [],
        "skipped_lines": skipped,
    }
    console = Console(width=200)

    with console.capture() as capture:
        console.print(monitor_module._render({"cluster": None, "ccache": None, "build": build}))

    assert (f"{skipped} {_SKIP_NOTICE}" in capture.get()) is shown
