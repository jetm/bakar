"""The password of a cache endpoint reaches the probe but no output."""

from __future__ import annotations

import io
import json
import shlex
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from rich.console import Console

from bakar import fmt
from bakar.commands import monitor
from bakar.config import BuildConfig
from bakar.observability import RunLogger
from bakar.probes import BuildDaemonReport, ClusterReport
from bakar.steps.kas_dryrun import KasBuildArgs, dry_run_preview_lines, generate_dry_run_script

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

_ENDPOINT_NAMES = ("BB_HASHSERVE", "BB_HASHSERVE_UPSTREAM", "PRSERV_HOST", "BAKAR_SCCACHE_SCHEDULER_URL")


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BuildConfig:
    for name in _ENDPOINT_NAMES:
        monkeypatch.delenv(name, raising=False)
    return BuildConfig(
        workspace=tmp_path,
        bsp_family="bbsetup",
        machine="qemux86-64",
        distro="poky",
        image="core-image-minimal",
        manifest="",
        repo_url="https://example.invalid/none.git",
        repo_branch="main",
        ccache=False,
    )


def _build_args(cfg: BuildConfig) -> KasBuildArgs:
    cfg.bsp_root.mkdir(parents=True, exist_ok=True)
    kas_yaml = cfg.bsp_root / "build.yml"
    kas_yaml.write_text("header: {}\n", encoding="utf-8")
    overlay = cfg.workspace / "bakar-tuning.yml"
    overlay.write_text("header: {}\n", encoding="utf-8")
    return KasBuildArgs(kas_yaml=kas_yaml, overlay_source=overlay)


@pytest.mark.parametrize("name", _ENDPOINT_NAMES)
@pytest.mark.parametrize(
    ("value", "shown"),
    [
        ("user:hunter2@cache.example:8686", "***@cache.example:8686"),
        ("user:hun@ter2@cache.example:8686", "***@cache.example:8686"),
        ("ws://user:hunter2@cache.example:8686", "ws://***@cache.example:8686"),
        ("cache.example:8686", "cache.example:8686"),
        ("wss://cache.example/ws", "wss://cache.example/ws"),
        ("auto", "auto"),
        ("", ""),
    ],
)
def test_shown_value_masks_an_endpoint_without_a_scheme(name: str, value: str, shown: str) -> None:
    assert fmt.shown_value(name, value) == shown


def test_shown_value_keeps_an_at_sign_in_other_variables() -> None:
    assert fmt.shown_value("BAKAR_NOTE", "someone@example.org") == "someone@example.org"


def _with_endpoints(cfg: BuildConfig, monkeypatch: pytest.MonkeyPatch) -> BuildConfig:
    monkeypatch.setenv("BB_HASHSERVE_UPSTREAM", "user:hunter2@upstream.example:8686")
    return replace(
        cfg,
        bb_hashserve="user:hunter2@hash.example:8686",
        prserv_host="user:hunter2@pr.example:8585",
        sccache_dist=True,
        sccache_scheduler_url="user:hunter2@sched.example:10600",
        parallel_make=4,
        bb_number_threads=4,
    )


def test_dry_run_preview_masks_endpoints(cfg: BuildConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _with_endpoints(cfg, monkeypatch)
    lines = dry_run_preview_lines(cfg, _build_args(cfg))

    assert "hunter2" not in "\n".join(lines)
    assert "env.BB_HASHSERVE: ***@hash.example:8686" in lines
    assert "env.BB_HASHSERVE_UPSTREAM: ***@upstream.example:8686" in lines
    assert "env.PRSERV_HOST: ***@pr.example:8585" in lines
    assert "env.BAKAR_SCCACHE_SCHEDULER_URL: ***@sched.example:10600" in lines


def test_script_demands_endpoints_with_a_password(cfg: BuildConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _with_endpoints(cfg, monkeypatch)
    script = generate_dry_run_script(cfg, _build_args(cfg))

    assert "hunter2" not in script
    assert "***" not in script
    for name in _ENDPOINT_NAMES:
        assert f'export {name}="${{{name}:?' in script


def test_script_writes_endpoints_without_a_password(cfg: BuildConfig) -> None:
    cfg = replace(cfg, bb_hashserve="hash.example:8686")
    script = generate_dry_run_script(cfg, _build_args(cfg))

    assert f"export BB_HASHSERVE={shlex.quote('hash.example:8686')}" in script.splitlines()


def test_run_env_snapshot_masks_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ENDPOINT_NAMES:
        monkeypatch.setenv(name, "user:hunter2@cache.example:8686")
    with RunLogger(tmp_path / "runs") as log:
        content = log.env_snapshot_path.read_text(encoding="utf-8")

    assert "hunter2" not in content
    assert "BB_HASHSERVE=***@cache.example:8686" in content.splitlines()
    assert "BAKAR_SCCACHE_SCHEDULER_URL=***@cache.example:8686" in content.splitlines()


def _outputs(cfg: BuildConfig, url: str | None, run_dir: Path) -> list[str]:
    """Return the JSON, plain and Rich text of one monitor snapshot."""
    run_dir.mkdir()
    snapshot = monitor._snapshot(run_dir, cfg, url, monitor._DaemonProbe(), monitor._daemon_status(cfg))
    buf = io.StringIO()
    Console(file=buf, width=300, force_terminal=False).print(monitor._render(snapshot))
    return [json.dumps(snapshot), "\n".join(monitor._render_plain(snapshot)), buf.getvalue()]


def test_monitor_masks_endpoints_and_probes_the_raw_value(
    cfg: BuildConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probed: list[str | None] = []

    def _listening(host: str, _port: int) -> bool:
        probed.append(host)
        return True

    def _cluster(url: str | None) -> ClusterReport:
        probed.append(url)
        return ClusterReport(reachable=False, capacity=None, error="connection refused")

    monkeypatch.setattr(monitor.hashserv, "central_listening", _listening)
    monkeypatch.setattr(monitor.prserv, "central_listening", _listening)
    monkeypatch.setattr(monitor, "probe_cluster", _cluster)
    monkeypatch.setattr(monitor, "probe_build_daemon", lambda: BuildDaemonReport(running=False))
    cfg = replace(
        cfg,
        bb_hashserve="user:hunter2@hash.example:8686",
        prserv_host="user:hunter2@pr.example:8585",
        sccache_dist=True,
    )
    scheduler = "user:hunter2@sched.example:10600"

    for text in _outputs(cfg, scheduler, tmp_path / "20260101-000000"):
        assert "hunter2" not in text
        assert "***@hash.example:8686" in text
        assert "***@pr.example:8585" in text

    assert len(probed) == 3
    assert all("hunter2" in str(value) for value in probed)


def test_monitor_reports_an_over_long_host_label_as_down(cfg: BuildConfig) -> None:
    """The IDNA codec rejects such a label with an error whose text quotes the host."""
    endpoint = f"user:{'hunter2' * 10}@cache.example:8686"
    cfg = replace(cfg, bb_hashserve=endpoint, prserv_host=endpoint)

    assert monitor._daemon_status(cfg) == {
        "hashserv": {"url": "***@cache.example:8686", "running": False},
        "prserv": {"host": "***@cache.example:8686", "running": False},
    }
