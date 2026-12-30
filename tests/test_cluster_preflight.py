"""Cluster-mode preflight: gating flag + cluster-only doctor checks.

These tests defend the cluster-off default: the `cluster` flag resolves False
when absent, and the cluster preflight checks are filtered out of `doctor`
entirely (no result row, no probe) unless it is on. When on, the central
hashserv/prserv checks classify reachable/unreachable/unset/loopback endpoints.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from bakar.cache_render import cluster_doc, daemon_doc
from bakar.commands import monitor
from bakar.config import BuildConfig, ResolveRequest
from bakar.config_resolve import resolve
from bakar.diagnostics import (
    CHECK_GROUPS,
    Severity,
    Status,
    check_central_hashserv,
    check_central_prserv,
    check_sccache_dist,
    check_shared_cache_mounts,
    run_all,
)
from bakar.probes import BuildDaemonReport, ClusterReport
from bakar.steps.kas_overlay import _derive_parallelism_plan
from bakar.user_config import UserConfig
from bakar.workspace_config import WorkspaceConfig


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Strip ambient toggles + cache-dir env overrides so each test is hermetic.

    SSTATE_DIR/DL_DIR/CCACHE_DIR would otherwise override the effective dirs the
    shared-mount check validates, pointing it at the real host caches instead of
    the test's tmp_path.
    """
    for var in ("BAKAR_CLUSTER", "KAS_CONTAINER_IMAGE", "SSTATE_DIR", "DL_DIR", "CCACHE_DIR"):
        monkeypatch.delenv(var, raising=False)


def _workspace(tmp_path: Path) -> Path:
    """A workspace path with the nxp subdir present (resolve() needs it)."""
    (tmp_path / "nxp").mkdir(parents=True, exist_ok=True)
    return tmp_path


def _cfg(**over: Any) -> BuildConfig:
    """A minimal BuildConfig for calling a check function directly."""
    base: dict[str, Any] = {
        "workspace": Path("/tmp"),
        "bsp_family": "nxp",
        "machine": "m",
        "distro": "d",
        "image": "i",
        "manifest": "x.xml",
        "repo_url": "https://example.com",
        "repo_branch": "main",
    }
    base.update(over)
    return BuildConfig(**base)


# --- Task 1: config flag ---------------------------------------------------


@pytest.mark.unit
def test_config_default_absent_key_is_non_cluster(tmp_path: Path) -> None:
    """An absent `cluster` key resolves to a non-cluster build."""
    cfg = resolve(
        ResolveRequest(
            workspace=_workspace(tmp_path),
            bsp_family="nxp",
            user_config=UserConfig(),
            workspace_config=WorkspaceConfig(),
        )
    )
    assert cfg.cluster is False


@pytest.mark.unit
def test_config_default_cluster_true_when_set(tmp_path: Path) -> None:
    """`cluster = true` resolves to a cluster build."""
    cfg = resolve(
        ResolveRequest(
            workspace=_workspace(tmp_path),
            bsp_family="nxp",
            user_config=UserConfig(cluster=True),
            workspace_config=WorkspaceConfig(),
        )
    )
    assert cfg.cluster is True


# --- Task 4: gating (filter) + central-service checks ----------------------


@pytest.mark.unit
def test_gating_central_absent_when_cluster_off(tmp_path: Path) -> None:
    """cluster=False: run_all lists no central check and probes nothing."""
    cfg = resolve(
        ResolveRequest(
            workspace=_workspace(tmp_path),
            bsp_family="nxp",
            user_config=UserConfig(cluster=False),
            workspace_config=WorkspaceConfig(),
        )
    )
    names = {r.name for r in run_all(cfg)}
    assert "central-hashserv" not in names
    assert "central-prserv" not in names


@pytest.mark.unit
def test_gating_central_present_when_cluster_on(tmp_path: Path) -> None:
    """cluster=True: the central checks appear in the diagnosis."""
    cfg = resolve(
        ResolveRequest(
            workspace=_workspace(tmp_path),
            bsp_family="nxp",
            user_config=UserConfig(cluster=True),
            workspace_config=WorkspaceConfig(),
        )
    )
    names = {r.name for r in run_all(cfg)}
    assert "central-hashserv" in names
    assert "central-prserv" in names


@pytest.mark.unit
def test_central_hashserv_reachable_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reachable central hashserv -> PASS at BLOCK."""
    monkeypatch.setattr("bakar.hashserv.central_listening", lambda *_a, **_k: True)
    result = check_central_hashserv(_cfg(cluster=True, bb_hashserve="10.42.0.1:8686"))
    assert result.status == Status.PASS
    assert result.severity == Severity.BLOCK


@pytest.mark.unit
def test_central_hashserv_unreachable_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    """A refused central hashserv -> FAIL at BLOCK."""
    monkeypatch.setattr("bakar.hashserv.central_listening", lambda *_a, **_k: False)
    result = check_central_hashserv(_cfg(cluster=True, bb_hashserve="10.42.0.1:8686"))
    assert result.status == Status.FAIL
    assert result.severity == Severity.BLOCK


@pytest.mark.unit
def test_central_hashserv_unset_warns_not_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    """cluster on with no hashserv endpoint -> FAIL at WARN (surfaced, not blocking), no probe."""

    def _boom(*_a: Any, **_k: Any) -> bool:
        raise AssertionError("probed a central endpoint that was unset")

    monkeypatch.setattr("bakar.hashserv.central_listening", _boom)
    result = check_central_hashserv(_cfg(cluster=True, bb_hashserve=None))
    assert result.status == Status.FAIL
    assert result.severity == Severity.WARN


@pytest.mark.unit
def test_central_hashserv_loopback_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    """A loopback central endpoint -> WARN (valid on the hub, breaks when reused)."""

    def _boom(*_a: Any, **_k: Any) -> bool:
        raise AssertionError("probed a loopback endpoint")

    monkeypatch.setattr("bakar.hashserv.central_listening", _boom)
    result = check_central_hashserv(_cfg(cluster=True, bb_hashserve="127.0.0.1:8686"))
    assert result.status == Status.FAIL
    assert result.severity == Severity.WARN


@pytest.mark.unit
def test_central_prserv_reachable_and_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """prserv mirrors hashserv: reachable -> PASS/BLOCK; unset -> FAIL/WARN."""
    monkeypatch.setattr("bakar.prserv.central_listening", lambda *_a, **_k: True)
    reachable = check_central_prserv(_cfg(cluster=True, prserv_host="10.42.0.1:8585"))
    assert reachable.status == Status.PASS
    assert reachable.severity == Severity.BLOCK

    unset = check_central_prserv(_cfg(cluster=True, prserv_host=None))
    assert unset.status == Status.FAIL
    assert unset.severity == Severity.WARN


@pytest.mark.unit
def test_central_checks_grouped_once() -> None:
    """The central checks land in exactly the Cluster group."""
    for cname in ("central-hashserv", "central-prserv"):
        buckets = [group for group, names in CHECK_GROUPS if cname in names]
        assert buckets == ["Cluster"], f"{cname} grouped into {buckets}"


# --- Task 5: shared-mount check --------------------------------------------

_NFS_ENTRY = ("10.42.0.1:/export/sstate", "/mnt/sstate", "nfs", "rw,hard,vers=4")


@pytest.mark.unit
def test_gating_shared_mount_absent_when_cluster_off(tmp_path: Path) -> None:
    """cluster=False: run_all lists no shared-mounts check."""
    cfg = resolve(
        ResolveRequest(
            workspace=_workspace(tmp_path),
            bsp_family="nxp",
            user_config=UserConfig(cluster=False),
            workspace_config=WorkspaceConfig(),
        )
    )
    assert "shared-mounts" not in {r.name for r in run_all(cfg)}


@pytest.mark.unit
def test_gating_shared_mount_present_when_cluster_on(tmp_path: Path) -> None:
    """cluster=True: the shared-mounts check appears."""
    cfg = resolve(
        ResolveRequest(
            workspace=_workspace(tmp_path),
            bsp_family="nxp",
            user_config=UserConfig(cluster=True),
            workspace_config=WorkspaceConfig(),
        )
    )
    assert "shared-mounts" in {r.name for r in run_all(cfg)}


@pytest.mark.unit
def test_shared_mount_nfs_writable_passes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A writable NFS-mounted shared dir -> PASS at BLOCK, message names the source."""
    monkeypatch.setattr("bakar.diagnostics._mount_entry_in", lambda *_a: _NFS_ENTRY)
    result = check_shared_cache_mounts(_cfg(cluster=True, sstate_dir=str(tmp_path), dl_dir=None, ccache=False))
    assert result.status == Status.PASS
    assert result.severity == Severity.BLOCK
    assert "10.42.0.1:/export/sstate" in result.message


@pytest.mark.unit
def test_shared_mount_local_fs_blocks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A shared dir on a local (non-NFS) filesystem -> FAIL at BLOCK."""
    monkeypatch.setattr("bakar.diagnostics._mount_entry_in", lambda *_a: ("/dev/sda1", "/", "ext4", "rw"))
    result = check_shared_cache_mounts(_cfg(cluster=True, sstate_dir=str(tmp_path), dl_dir=None, ccache=False))
    assert result.status == Status.FAIL
    assert result.severity == Severity.BLOCK
    assert "not an NFS mount" in result.message


@pytest.mark.unit
def test_shared_mount_missing_blocks(tmp_path: Path) -> None:
    """A missing shared dir -> FAIL at BLOCK naming it missing."""
    result = check_shared_cache_mounts(_cfg(cluster=True, sstate_dir=str(tmp_path / "nope"), dl_dir=None, ccache=False))
    assert result.status == Status.FAIL
    assert result.severity == Severity.BLOCK
    assert "missing" in result.message


@pytest.mark.unit
@pytest.mark.skipif(os.geteuid() == 0, reason="chmod is ignored as root; write probe would succeed")
def test_shared_mount_unwritable_blocks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """An existing but unwritable shared dir -> FAIL at BLOCK, distinguished from missing."""
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    try:
        monkeypatch.setattr("bakar.diagnostics._mount_entry_in", lambda *_a: _NFS_ENTRY)
        result = check_shared_cache_mounts(_cfg(cluster=True, sstate_dir=str(ro), dl_dir=None, ccache=False))
        assert result.status == Status.FAIL
        assert result.severity == Severity.BLOCK
        assert "not writable" in result.message
    finally:
        ro.chmod(0o700)


@pytest.mark.unit
def test_shared_mount_soft_option_warns(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A plain soft-mounted shared dir -> WARN (data-integrity hazard), not a block."""
    monkeypatch.setattr(
        "bakar.diagnostics._mount_entry_in", lambda *_a: ("10.42.0.1:/e", "/mnt", "nfs", "rw,soft,vers=4")
    )
    result = check_shared_cache_mounts(_cfg(cluster=True, sstate_dir=str(tmp_path), dl_dir=None, ccache=False))
    assert result.status == Status.FAIL
    assert result.severity == Severity.WARN
    assert "soft" in result.message
    assert "softerr" in result.message


@pytest.mark.unit
def test_shared_mount_softerr_option_passes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A softerr-mounted shared dir -> PASS, no soft-mount warning."""
    monkeypatch.setattr(
        "bakar.diagnostics._mount_entry_in", lambda *_a: ("10.42.0.1:/e", "/mnt", "nfs", "rw,softerr,vers=4.2")
    )
    result = check_shared_cache_mounts(_cfg(cluster=True, sstate_dir=str(tmp_path), dl_dir=None, ccache=False))
    assert result.status == Status.PASS
    assert result.severity == Severity.BLOCK
    assert "soft mount" not in result.message


@pytest.mark.unit
def test_shared_mount_clock_skew_warns(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A large mtime-vs-local-clock delta on the shared mount -> WARN."""
    monkeypatch.setattr("bakar.diagnostics._mount_entry_in", lambda *_a: _NFS_ENTRY)
    monkeypatch.setattr("bakar.diagnostics.time.time", lambda: 10_000_000_000.0)
    result = check_shared_cache_mounts(_cfg(cluster=True, sstate_dir=str(tmp_path), dl_dir=None, ccache=False))
    assert result.status == Status.FAIL
    assert result.severity == Severity.WARN
    assert "skew" in result.message


@pytest.mark.unit
def test_shared_mount_local_ccache_warns_not_blocks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A local (non-NFS) ccache dir is a WARN, not a BLOCK - local ccache is legitimate."""
    ccache = tmp_path / "ccache"
    ccache.mkdir()
    monkeypatch.setattr("bakar.diagnostics._mount_entry_in", lambda *_a: ("/dev/sda1", "/", "ext4", "rw"))
    result = check_shared_cache_mounts(
        _cfg(cluster=True, sstate_dir=None, dl_dir=None, ccache=True, ccache_dir=str(ccache))
    )
    assert result.severity == Severity.WARN
    assert "ccache_dir" in result.message


@pytest.mark.unit
def test_central_hashserv_bracketed_ipv6_loopback_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bracketed IPv6 loopback central endpoint is caught as loopback (WARN, no probe)."""

    def _boom(*_a: Any, **_k: Any) -> bool:
        raise AssertionError("probed a bracketed IPv6 loopback endpoint")

    monkeypatch.setattr("bakar.hashserv.central_listening", _boom)
    result = check_central_hashserv(_cfg(cluster=True, bb_hashserve="[::1]:8686"))
    assert result.status == Status.FAIL
    assert result.severity == Severity.WARN


# --- Scheduler password masking --------------------------------------------


def _sccache_dist_text(monkeypatch: pytest.MonkeyPatch, url: str, *, connect: Any, status: str | None = None) -> str:
    """Run the sccache-dist check with a faked client and socket; return all its text."""

    def _status(*_a: Any, **_k: Any) -> subprocess.CompletedProcess[str]:
        if status is None:
            raise OSError("sccache failed")
        return subprocess.CompletedProcess([], 0, stdout=status, stderr="")

    monkeypatch.setattr("bakar.diagnostics.shutil.which", lambda _n: "/usr/bin/sccache")
    monkeypatch.setattr("bakar.diagnostics.socket.create_connection", connect)
    monkeypatch.setattr("bakar.diagnostics.subprocess.run", _status)
    result = check_sccache_dist(_cfg(sccache_dist=True, sccache_scheduler_url=url))
    return f"{result.message} {result.fix_hint}"


def _cluster_warning(monkeypatch: pytest.MonkeyPatch, report: ClusterReport, url: str | None) -> str:
    """Return the one warning a build prints for a failed cluster probe."""
    monkeypatch.setattr("bakar.steps.kas_overlay.probe_cluster", lambda _url: report)
    warnings: list[str] = []
    cfg = _cfg(sccache_dist=True, sccache_scheduler_url=url)
    _derive_parallelism_plan(cfg, probe_cluster_ok=True, warn=warnings.append)
    assert len(warnings) == 1
    return warnings[0]


class _Sock:
    def close(self) -> None:
        pass


def _accept(*_a: Any, **_k: Any) -> Any:
    return _Sock()


def _refuse(*_a: Any, **_k: Any) -> Any:
    raise ConnectionRefusedError


@pytest.mark.unit
@pytest.mark.parametrize(
    "url",
    [
        "http://u:hunter#x@host:1",  # the port read raises
        "http://u:99999#hunter@host:1",  # port out of range
        "http://u:[hunter@host:1",  # urlparse raises
        "u:hunter@host:1",  # no scheme, so no host
    ],
)
def test_sccache_dist_malformed_url_hides_password(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    text = _sccache_dist_text(monkeypatch, url, connect=_refuse)
    assert "has no host:port to probe" in text
    assert "***@host:1" in text
    assert "hunter" not in text
    assert "99999" not in text


@pytest.mark.unit
@pytest.mark.parametrize(
    ("connect", "status"),
    [(_refuse, None), (_accept, None), (_accept, "{}")],
    ids=["unreachable", "status-error", "reachable"],
)
def test_sccache_dist_password_parsed_as_port_is_hidden(
    monkeypatch: pytest.MonkeyPatch, connect: Any, status: str | None
) -> None:
    text = _sccache_dist_text(monkeypatch, "http://u:1234#x@host:1", connect=connect, status=status)
    assert "http://***@host:1" in text
    assert "1234" not in text
    assert "#x" not in text


@pytest.mark.unit
def test_sccache_dist_unencodable_host_label_hides_password(monkeypatch: pytest.MonkeyPatch) -> None:
    """The resolver raises UnicodeError, not OSError, for a label it cannot encode."""

    def _encode(address: tuple[str, int], **_k: Any) -> Any:
        address[0].encode("idna")
        raise AssertionError("the label was accepted")

    text = _sccache_dist_text(monkeypatch, f"http://{'u' * 70}:1234#x@host:1", connect=_encode)
    assert "scheduler unreachable at http://***@host:1" in text
    assert "1234" not in text


@pytest.mark.unit
def test_sccache_dist_url_without_credential_shows_host_and_port(monkeypatch: pytest.MonkeyPatch) -> None:
    text = _sccache_dist_text(monkeypatch, "http://host:10600", connect=_refuse)
    assert "scheduler unreachable at host:10600" in text


@pytest.mark.unit
@pytest.mark.parametrize("password", ["hunter", "hunter" * 400], ids=["short", "cut-by-length-bound"])
def test_cluster_unreachable_warning_hides_password(monkeypatch: pytest.MonkeyPatch, password: str) -> None:
    report = ClusterReport(reachable=False, error=f"no route to http://u:{password}@host:1/status")
    text = _cluster_warning(monkeypatch, report, None)
    assert "http://***@host:1/status" in text
    assert "hunter" not in text


@pytest.mark.unit
def test_cluster_unreachable_warning_quoting_url_without_scheme_hides_password(monkeypatch: pytest.MonkeyPatch) -> None:
    report = ClusterReport(reachable=False, error="invalid scheduler url u:hunter@host:1")
    text = _cluster_warning(monkeypatch, report, "u:hunter@host:1")
    assert "invalid scheduler url ***@host:1" in text
    assert "hunter" not in text


@pytest.mark.unit
@pytest.mark.parametrize("url", ["u:hunter@host:1", "u:hunter@host:1/"], ids=["same", "configured-with-slash"])
def test_cluster_doc_error_quoting_url_without_scheme_hides_password(url: str) -> None:
    doc = cluster_doc(ClusterReport(reachable=False, error="invalid scheduler url u:hunter@host:1"), url)
    assert doc["error"] == "invalid scheduler url ***@host:1"


@pytest.mark.unit
def test_daemon_doc_error_hides_password() -> None:
    doc = daemon_doc(BuildDaemonReport(running=True, error="stats query failed: http://u:hunter@host:1 refused"))
    assert doc is not None
    assert doc["error"] == "stats query failed: http://***@host:1 refused"


@pytest.mark.unit
def test_cluster_doc_url_without_scheme_hides_password() -> None:
    doc = cluster_doc(ClusterReport(reachable=False), "u:hunter@host:1")
    assert doc["scheduler_url"] == "***@host:1"


@pytest.mark.unit
def test_monitor_error_quoting_url_without_scheme_hides_password(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    probed: list[str | None] = []

    def _probe(url: str | None) -> ClusterReport:
        probed.append(url)
        return ClusterReport(reachable=False, error=f"invalid scheduler url {url}")

    monkeypatch.setattr(monitor, "probe_cluster", _probe)
    monkeypatch.setattr(monitor, "probe_build_daemon", lambda: BuildDaemonReport(running=False))
    cfg = _cfg(sccache_dist=True)

    doc = monitor._snapshot(tmp_path, cfg, "u:hunter@host:1", monitor._DaemonProbe(), {})

    assert probed == ["u:hunter@host:1"]
    assert doc["cluster"]["scheduler_url"] == "***@host:1"
    assert doc["cluster"]["error"] == "invalid scheduler url ***@host:1"
    assert "hunter" not in json.dumps(doc)
