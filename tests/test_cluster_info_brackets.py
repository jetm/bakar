"""cluster-info keeps bracketed and lowercase-leading text through Rich markup."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

import bakar.commands.cluster_info as cluster_info_module
from bakar.cli import app
from bakar.diagnostics import BuildDaemonReport, ClusterReport
from bakar.probes import ClusterCapacity

if TYPE_CHECKING:
    from typer.testing import CliRunner as _CliRunner

pytestmark = pytest.mark.unit


def _reachable() -> ClusterReport:
    return ClusterReport(
        reachable=True, capacity=ClusterCapacity(num_servers=1, num_cpus=8, in_progress=0, servers=None)
    )


def _daemon(**kw: Any) -> BuildDaemonReport:
    return BuildDaemonReport(running=True, **kw)


@pytest.mark.parametrize("addr", ["node1:10501", "10.42.0.2:10501"])
def test_dist_line_keeps_address(runner: _CliRunner, monkeypatch: pytest.MonkeyPatch, addr: str) -> None:
    monkeypatch.setattr(cluster_info_module, "probe_cluster", lambda _url: _reachable())
    monkeypatch.setattr(cluster_info_module, "probe_build_daemon", lambda: _daemon(per_node=((addr, 3),)))

    result = runner.invoke(app, ["cluster-info"])

    assert result.exit_code == 0
    assert f"dist[{addr}]: 3" in result.output


def test_unreachable_error_with_closing_tag_does_not_crash(runner: _CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    report = ClusterReport(reachable=False, capacity=None, error="bad [/x] [build]")
    monkeypatch.setattr(cluster_info_module, "probe_cluster", lambda _url: report)
    monkeypatch.setattr(cluster_info_module, "probe_build_daemon", lambda: BuildDaemonReport(running=False))

    result = runner.invoke(app, ["cluster-info"])

    assert result.exit_code == 1
    assert "bad [/x] [build]" in result.output


def test_daemon_error_with_closing_tag_does_not_crash(runner: _CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cluster_info_module, "probe_cluster", lambda _url: _reachable())
    monkeypatch.setattr(cluster_info_module, "probe_build_daemon", lambda: _daemon(error="oops [/x] [build]"))

    result = runner.invoke(app, ["cluster-info"])

    assert result.exit_code == 0
    assert "oops [/x] [build]" in result.output
