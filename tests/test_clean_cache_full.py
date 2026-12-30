"""Tests for the ``bakar clean-cache --full`` total cold-reset path.

The full reset ports scripts/clean-all-cache.sh: it empties the shared sstate in
place (NFS-safe), wipes the per-node build dir(s), the sccache client cache, and
the local ccache dir, stops the client daemon, and resets the sccache-dist server
on PC1 (local) and each secondary over ssh.

Every subprocess call (sccache, ip, pkill, bash -c server reset, ssh) is mocked -
no real sudo, ssh, systemctl, or pkill runs. Local filesystem ops (sstate empty,
build-dir wipe, cache wipe) run for real against tmp_path, with ``HOME`` redirected
so the real ``~/.cache/sccache`` is never touched.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

import bakar.commands._cache_reset_cluster as cache_reset_cluster
import bakar.commands._cache_reset_guards as cache_reset_guards
import bakar.commands._cache_reset_wipe as cache_reset_wipe
from bakar import fsremove
from bakar.cli import app
from bakar.commands._app import console
from bakar.commands._cache_reset_wipe import _empty_dir_in_place
from bakar.commands._tree_removal import _cache_inside_reason, _clean_build_dir
from bakar.config import BuildConfig
from bakar.sccache_cluster import (
    SCCACHE_DIST_DIRS,
    _parse_dist_status_servers,
    _reset_dist_server_cmd,
    _resolve_secondaries,
)
from bakar.user_config import UserConfig

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

pytestmark = pytest.mark.unit

runner = CliRunner()


# ---------------------------------------------------------------------------
# _resolve_secondaries
# ---------------------------------------------------------------------------


def test_resolve_secondaries_env_override_splits(monkeypatch: pytest.MonkeyPatch) -> None:
    """``SECONDARY_NODES`` wins and is space-split, bypassing sccache entirely."""
    monkeypatch.setenv("SECONDARY_NODES", "host-a  host-b   host-c")

    def _boom(*_a, **_k):  # sccache/which must not be consulted
        raise AssertionError("sccache should not be invoked when SECONDARY_NODES is set")

    monkeypatch.setattr("bakar.sccache_cluster.shutil.which", _boom)

    assert _resolve_secondaries() == ["host-a", "host-b", "host-c"]


def test_resolve_secondaries_env_none_means_no_node(monkeypatch: pytest.MonkeyPatch) -> None:
    """A host without secondary nodes says so, whatever the scheduler reports."""
    monkeypatch.setenv("SECONDARY_NODES", "none")
    monkeypatch.setattr("bakar.sccache_cluster.shutil.which", lambda _name: pytest.fail("sccache consulted"))

    assert _resolve_secondaries() == []


def test_resolve_secondaries_sccache_absent_returns_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """No ``SECONDARY_NODES`` and no sccache on PATH -> []."""
    monkeypatch.delenv("SECONDARY_NODES", raising=False)
    monkeypatch.setattr("bakar.sccache_cluster.shutil.which", lambda _n: None)

    assert _resolve_secondaries() == []


def test_resolve_secondaries_parses_dist_status_filters_local(monkeypatch: pytest.MonkeyPatch) -> None:
    """A synthetic --dist-status JSON yields the remote hosts, local IPs filtered out."""
    monkeypatch.delenv("SECONDARY_NODES", raising=False)
    monkeypatch.setattr("bakar.sccache_cluster.shutil.which", lambda _n: "/usr/bin/sccache")

    status = {
        "SchedulerStatus": [
            "ok",
            {
                "servers": [
                    {"id": "192.168.8.172:10501"},  # local -> dropped
                    {"id": "10.42.0.2:10501"},  # remote -> kept
                    {"id": "10.42.0.3:10501"},  # remote -> kept
                ]
            },
        ]
    }

    def fake_run(cmd, **_kwargs):
        if cmd[:2] == ["sccache", "--dist-status"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(status), stderr="")
        if cmd[:2] == ["ip", "-o"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="1: lo    inet 127.0.0.1/8 scope host lo\n2: eth0    inet 192.168.8.172/24 scope global eth0\n",
                stderr="",
            )
        raise AssertionError(f"unexpected command {cmd}")

    monkeypatch.setattr("bakar.sccache_cluster.subprocess.run", fake_run)

    assert _resolve_secondaries() == ["10.42.0.2", "10.42.0.3"]


# ---------------------------------------------------------------------------
# _parse_dist_status_servers
# ---------------------------------------------------------------------------


def test_parse_dist_status_dedupes_and_strips_port() -> None:
    """Ports are stripped, dupes collapsed, order preserved."""
    status = json.dumps(
        {
            "SchedulerStatus": [
                None,
                {"servers": [{"id": "10.0.0.5:1"}, {"id": "10.0.0.5:2"}, {"id": "10.0.0.6:1"}]},
            ]
        }
    )
    assert _parse_dist_status_servers(status, set()) == ["10.0.0.5", "10.0.0.6"]


def test_parse_dist_status_malformed_json_returns_none() -> None:
    """Non-JSON input gives no server list, which is not an empty one."""
    assert _parse_dist_status_servers("not json", set()) is None


_LOCAL_ONLY = '{"SchedulerStatus":["ok",{"servers":[{"id":"192.168.8.172:10501"}]}]}'


def _fake_status(monkeypatch: pytest.MonkeyPatch, status: str | BaseException, other: Callable | None = None) -> None:
    """``sccache`` is installed and ``--dist-status`` gives *status*; every other command goes to *other*."""

    def _run(cmd, **kwargs):
        if cmd[:2] == ["sccache", "--dist-status"]:
            if isinstance(status, BaseException):
                raise status
            return subprocess.CompletedProcess(cmd, 0, stdout=status, stderr="")
        if cmd[:2] == ["ip", "-o"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="2: eth0 inet 192.168.8.172/24\n", stderr="")
        if other is None:
            raise AssertionError(f"unexpected command {cmd}")
        return other(cmd, **kwargs)

    monkeypatch.delenv("SECONDARY_NODES", raising=False)
    monkeypatch.setattr("bakar.sccache_cluster.shutil.which", lambda _n: "/usr/bin/sccache")
    monkeypatch.setattr("bakar.sccache_cluster.subprocess.run", _run)
    monkeypatch.setattr("bakar.sccache_cluster.time.sleep", lambda _s: None)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (subprocess.TimeoutExpired("sccache", 15), None),
        ("", None),
        ("not json", None),
        ('{"NotConnected":["http://h:10600/","connection refused"]}', None),
        ('{"SchedulerStatus":["ok",{"num_servers":2}]}', None),
        ('{"Disabled":"disabled"}', []),
        ('{"SchedulerStatus":["ok",{"servers":[]}]}', []),
        (_LOCAL_ONLY, []),
        (FileNotFoundError("sccache"), []),
    ],
    ids=["timeout", "empty", "unreadable", "not-connected", "no-list", "disabled", "no-server", "local", "gone"],
)
def test_resolve_secondaries_tells_no_list_from_no_node(
    monkeypatch: pytest.MonkeyPatch, status: str | BaseException, expected: list[str] | None
) -> None:
    _fake_status(monkeypatch, status)

    assert _resolve_secondaries() == expected


@pytest.mark.parametrize(("timeouts", "expected"), [(1, ["10.42.0.2"]), (2, ["10.42.0.2"]), (3, None)])
def test_resolve_secondaries_asks_again_after_a_timeout(
    monkeypatch: pytest.MonkeyPatch, timeouts: int, expected: list[str] | None
) -> None:
    """The first call starts the client daemon, so one slow answer is not yet an unknown cluster."""
    calls: list[list[str]] = []
    _fake_status(monkeypatch, "")
    fallback = subprocess.run

    def _run(cmd, **kwargs):
        if cmd[:2] != ["sccache", "--dist-status"]:
            return fallback(cmd, **kwargs)
        calls.append(cmd)
        if len(calls) <= timeouts:
            raise subprocess.TimeoutExpired(cmd, 15)
        return subprocess.CompletedProcess(
            cmd, 0, stdout='{"SchedulerStatus":["ok",{"servers":[{"id":"10.42.0.2:1"}]}]}'
        )

    monkeypatch.setattr("bakar.sccache_cluster.subprocess.run", _run)

    assert _resolve_secondaries() == expected
    assert len(calls) == min(timeouts + 1, 3)


@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
def test_resolve_secondaries_blank_override_is_unset(monkeypatch: pytest.MonkeyPatch, blank: str) -> None:
    """A blank value is usually an unset shell variable, so the scheduler is asked."""
    _fake_status(monkeypatch, '{"SchedulerStatus":["ok",{"servers":[{"id":"10.42.0.2:10501"}]}]}')
    monkeypatch.setenv("SECONDARY_NODES", blank)

    assert _resolve_secondaries() == ["10.42.0.2"]


# ---------------------------------------------------------------------------
# _empty_dir_in_place (NFS-safe wipe)
# ---------------------------------------------------------------------------


def test_empty_dir_in_place_keeps_root_removes_children(tmp_path: Path) -> None:
    """All children go; the root dir (and its inode) survives."""
    root = tmp_path / "sstate"
    root.mkdir()
    root_inode = root.stat().st_ino
    (root / "file.zst").write_bytes(b"x")
    sub = root / "ab"
    sub.mkdir()
    (sub / "nested.tar").write_bytes(b"y")

    _empty_dir_in_place(root)

    assert root.is_dir(), "root dir must be preserved (NFS export inode)"
    assert root.stat().st_ino == root_inode, "root inode changed - NFS mounts would break"
    assert list(root.iterdir()) == [], "root should be empty after the in-place wipe"


def test_empty_dir_in_place_creates_missing_root(tmp_path: Path) -> None:
    """A missing sstate dir is created (bakar doctor needs it to exist)."""
    root = tmp_path / "does-not-exist-yet"
    _empty_dir_in_place(root)
    assert root.is_dir()


# ---------------------------------------------------------------------------
# CliRunner: --full dry-run and real run
# ---------------------------------------------------------------------------


def _patch_no_secondaries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SECONDARY_NODES", raising=False)
    monkeypatch.setattr("bakar.commands._cache_reset_cluster.shutil.which", lambda _n: None)


def _patch_full_reset_gates(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neutralize the running-build guards and the post-reset distribution check.

    The destructive-path tests exercise the reset actions only; the guard's real
    /proc scan and the verify poll are environment-dependent, so stub both. Every
    secondary node answers that no build runs there.
    """
    monkeypatch.setattr("bakar.commands._cache_reset_guards._bitbake_build_running", lambda: (False, None))
    monkeypatch.setattr(
        "bakar.steps.dispatch_ssh._ssh_bash_capture",
        lambda host, _script, **_k: subprocess.CompletedProcess(
            ["ssh", host], 0, stdout="bakar-build: idle\n", stderr=""
        ),
    )
    monkeypatch.setattr("bakar.commands._cache_reset_cluster._verify_distribution", lambda: None)


def test_full_dry_run_prints_plan_and_runs_no_destructive_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--full --dry-run`` prints the plan and calls NO destructive subprocess.

    ``SECONDARY_NODES`` is deliberately left unset and ``sccache`` is reported as
    present on PATH: resolving secondaries would otherwise require a live
    ``sccache --dist-status`` call, which a dry-run must never trigger (P1-2).
    The plan therefore names the deferred step generically instead of printing
    resolved node names.
    """
    sstate = tmp_path / "sstate"
    sstate.mkdir()
    (sstate / "keep.zst").write_bytes(b"payload")
    monkeypatch.setenv("SSTATE_DIR", str(sstate))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SECONDARY_NODES", raising=False)
    monkeypatch.setattr("bakar.commands._cache_reset_cluster.shutil.which", lambda _n: "/usr/bin/sccache")

    calls: list[list[str]] = []
    monkeypatch.setattr(
        "bakar.commands._cache_reset.subprocess.run",
        lambda cmd, **_k: calls.append(list(cmd)),
    )

    build = tmp_path / "build-qemuarm64"
    build.mkdir()

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "Dry run" in result.output, result.output
    assert "secondary" in result.output.lower(), result.output
    assert "sccache-server" in result.output, result.output
    assert calls == [], f"dry-run must not invoke any subprocess (including sccache --dist-status): {calls}"
    assert (sstate / "keep.zst").exists(), "dry-run must not empty sstate"
    assert build.is_dir(), "dry-run must not wipe the build dir"


def test_full_dry_run_missing_sstate_dir_exits_2(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No resolvable SSTATE_DIR must error and exit 2, not silently fall back to a default path."""
    monkeypatch.delenv("SSTATE_DIR", raising=False)
    monkeypatch.setattr("bakar.commands._cache_reset._state._USER_CONFIG", None)
    monkeypatch.setenv("HOME", str(tmp_path))

    result = runner.invoke(app, ["clean-cache", "--full", "--dry-run"])

    assert result.exit_code == 2, result.output
    assert "SSTATE_DIR not set" in result.output, result.output
    assert "under [build] in" in result.output, result.output


def test_full_yes_empties_sstate_resets_server_and_ssh_secondaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--full -y`` empties sstate in place, resets the server, and ssh's each secondary."""
    sstate = tmp_path / "sstate"
    sstate.mkdir()
    sstate_inode = sstate.stat().st_ino
    (sstate / "old.zst").write_bytes(b"payload")
    monkeypatch.setenv("SSTATE_DIR", str(sstate))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SECONDARY_NODES", "10.42.0.2")
    _patch_full_reset_gates(monkeypatch)

    # A populated sccache client cache under the redirected HOME.
    cache = tmp_path / ".cache" / "sccache"
    cache.mkdir(parents=True)
    (cache / "obj").write_bytes(b"cached")

    build = tmp_path / "build-qemuarm64"
    build.mkdir()
    (build / "tmp").mkdir()

    calls: list[list[str]] = []
    monkeypatch.setattr(
        "bakar.commands._cache_reset.subprocess.run",
        lambda cmd, **_k: calls.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0),
    )

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), "-y"])

    assert result.exit_code == 0, result.output

    # NFS-safety: the sstate ROOT dir survives (same inode); its contents are gone.
    assert sstate.is_dir(), "sstate root must not be removed"
    assert sstate.stat().st_ino == sstate_inode, "sstate root inode changed - NFS regression"
    assert not (sstate / "old.zst").exists(), "sstate contents should be emptied"

    # Local wipes really happened.
    assert not build.exists(), "build dir should be wiped"
    assert not cache.exists(), "sccache client cache should be wiped"

    # Daemon stop + local server reset + secondary ssh all issued.
    assert ["pkill", "-f", "^([^ ]*/)?sccache$"] in calls, calls
    assert any(c[:2] == ["bash", "-c"] and "sccache-server" in c[2] for c in calls), calls
    ssh_calls = [c for c in calls if c[:1] == ["ssh"]]
    assert ssh_calls, f"expected an ssh reset to the secondary: {calls}"
    ssh = ssh_calls[0]
    assert "10.42.0.2" in ssh, ssh
    assert str(build) in ssh[-1], ssh  # remote wipes the per-node build dir
    assert "sccache-server" in ssh[-1], ssh


def test_full_no_secondaries_resets_pc1_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With no secondaries detected, only PC1 (local bash -c) is reset - no ssh."""
    sstate = tmp_path / "sstate"
    sstate.mkdir()
    monkeypatch.setenv("SSTATE_DIR", str(sstate))
    monkeypatch.setenv("HOME", str(tmp_path))
    _patch_no_secondaries(monkeypatch)
    _patch_full_reset_gates(monkeypatch)

    build = tmp_path / "build-x"
    build.mkdir()

    calls: list[list[str]] = []
    monkeypatch.setattr(
        "bakar.commands._cache_reset.subprocess.run",
        lambda cmd, **_k: calls.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0),
    )

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), "-y"])

    assert result.exit_code == 0, result.output
    assert not any(c[:1] == ["ssh"] for c in calls), f"no ssh expected without secondaries: {calls}"
    assert any(c[:2] == ["bash", "-c"] for c in calls), calls
    assert "reset PC1 only" in result.output, result.output


def test_full_stops_daemons_before_emptying_sstate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """hashserv/prserv are stopped before the sstate wipe runs (P1-12 ordering)."""
    sstate = tmp_path / "sstate"
    sstate.mkdir()
    (sstate / "old.zst").write_bytes(b"payload")
    monkeypatch.setenv("SSTATE_DIR", str(sstate))
    monkeypatch.setenv("HOME", str(tmp_path))
    _patch_no_secondaries(monkeypatch)
    _patch_full_reset_gates(monkeypatch)

    build = tmp_path / "build-x"
    build.mkdir()

    order: list[str] = []
    monkeypatch.setattr("bakar.hashserv.stop", lambda _state_key: order.append("hashserv") or True)
    monkeypatch.setattr(
        "bakar.prserv.stop",
        lambda _state_key, *, binary_root, bind_host="localhost": order.append("prserv") or False,
    )

    real_empty = cache_reset_wipe._empty_dir_in_place

    def _tracked_empty(path):
        order.append("empty_sstate")
        return real_empty(path)

    monkeypatch.setattr("bakar.commands._cache_reset_wipe._empty_dir_in_place", _tracked_empty)
    monkeypatch.setattr(
        "bakar.commands._cache_reset.subprocess.run",
        lambda cmd, **_k: subprocess.CompletedProcess(cmd, 0),
    )

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), "-y"])

    assert result.exit_code == 0, result.output
    assert order == ["hashserv", "prserv", "empty_sstate"], order


def test_remote_reset_cmd_shell_quotes_build_dirs() -> None:
    """Build dir paths are shell-quoted so a path with spaces/metacharacters is safe (P1-3b)."""
    import shlex
    from pathlib import Path

    from bakar.sccache_cluster import _remote_reset_cmd

    dangerous = Path("/tmp/build dir; rm -rf other")
    cmd = _remote_reset_cmd([dangerous], "echo reset")

    shell, option, script = shlex.split(cmd)
    assert (shell, option) == ("bash", "-c")
    assert script.startswith(f"dirs=({shlex.quote(str(dangerous))})\n"), script
    assert script.count(str(dangerous)) == 1
    assert script.index('rm -rf -- "${dirs[i]}" || failed=1\n') < script.index("echo reset")


def test_full_wipes_local_ccache_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``--full -y`` wipes the local ccache dir whole (not just an age-based evict)."""
    sstate = tmp_path / "sstate"
    sstate.mkdir()
    monkeypatch.setenv("SSTATE_DIR", str(sstate))
    monkeypatch.setenv("HOME", str(tmp_path))
    _patch_no_secondaries(monkeypatch)
    _patch_full_reset_gates(monkeypatch)

    ccache = tmp_path / "ws" / "ccache"
    ccache.mkdir(parents=True)
    (ccache / "0" / "abc").parent.mkdir(parents=True)
    (ccache / "0" / "abc").write_bytes(b"object")

    monkeypatch.setattr(
        "bakar.commands._cache_reset.subprocess.run",
        lambda cmd, **_k: subprocess.CompletedProcess(cmd, 0),
    )

    result = runner.invoke(app, ["clean-cache", "--full", "--ccache-dir", str(ccache), "-y"])

    assert result.exit_code == 0, result.output
    assert not ccache.exists(), "local ccache dir should be wiped whole under --full"


def test_full_dry_run_lists_ccache_wipe_without_deleting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The ccache dir appears in the --full plan and survives a dry run."""
    sstate = tmp_path / "sstate"
    sstate.mkdir()
    monkeypatch.setenv("SSTATE_DIR", str(sstate))
    monkeypatch.setenv("HOME", str(tmp_path))
    _patch_no_secondaries(monkeypatch)

    ccache = tmp_path / "ws" / "ccache"
    ccache.mkdir(parents=True)
    (ccache / "keep").write_bytes(b"object")

    result = runner.invoke(app, ["clean-cache", "--full", "--ccache-dir", str(ccache), "-n"])

    assert result.exit_code == 0, result.output
    # Rich soft-wraps at the console width, and pytest-xdist's tmp_path names
    # carry an extra popen-gwN segment that pushes this path past the wrap
    # point - mid-word, with no space at the break. Strip ALL whitespace
    # (not just collapse it) so a wrapped path still matches as a substring.
    assert str(ccache).replace(" ", "") in "".join(result.output.split()), result.output
    assert ccache.exists() and (ccache / "keep").exists(), "dry run must not delete the ccache dir"


def test_full_refuses_when_bitbake_build_running(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """--full refuses (exit 1) with a running build and runs no destructive action."""
    sstate = tmp_path / "sstate"
    sstate.mkdir()
    (sstate / "keep.zst").write_bytes(b"payload")
    monkeypatch.setenv("SSTATE_DIR", str(sstate))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        "bakar.commands._cache_reset_guards._bitbake_build_running",
        lambda: (True, "python3 /ws/bitbake/bin/bitbake -c build core-image-minimal"),
    )

    calls: list[list[str]] = []
    monkeypatch.setattr(
        "bakar.commands._cache_reset.subprocess.run",
        lambda cmd, **_k: calls.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0),
    )

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    assert result.exit_code == 1, result.output
    assert "Refusing --full" in result.output
    assert "bitbake" in result.output
    assert calls == [], f"no destructive subprocess should run when refused: {calls}"
    assert (sstate / "keep.zst").exists(), "sstate must be untouched when refused"


def test_full_force_overrides_running_build_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """--force proceeds with the reset even when a build is detected as running."""
    sstate = tmp_path / "sstate"
    sstate.mkdir()
    monkeypatch.setenv("SSTATE_DIR", str(sstate))
    monkeypatch.setenv("HOME", str(tmp_path))
    _patch_no_secondaries(monkeypatch)
    monkeypatch.setattr("bakar.commands._cache_reset_guards._bitbake_build_running", lambda: (True, "bitbake"))
    monkeypatch.setattr("bakar.commands._cache_reset_cluster._verify_distribution", lambda: None)

    build = tmp_path / "build-x"
    build.mkdir()
    monkeypatch.setattr(
        "bakar.commands._cache_reset.subprocess.run",
        lambda cmd, **_k: subprocess.CompletedProcess(cmd, 0),
    )

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), "-y", "--force"])

    assert result.exit_code == 0, result.output
    assert not build.exists(), "with --force the reset runs and wipes the build dir"


def test_full_dry_run_not_blocked_by_running_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A dry run prints the plan even while a build runs (guard applies to real runs only)."""
    sstate = tmp_path / "sstate"
    sstate.mkdir()
    monkeypatch.setenv("SSTATE_DIR", str(sstate))
    monkeypatch.setenv("HOME", str(tmp_path))
    _patch_no_secondaries(monkeypatch)
    monkeypatch.setattr("bakar.commands._cache_reset_guards._bitbake_build_running", lambda: (True, "bitbake"))

    result = runner.invoke(app, ["clean-cache", "--full", "-n"])

    assert result.exit_code == 0, result.output
    assert "Plan:" in result.output
    assert "Refusing" not in result.output


def test_full_verifies_distribution_reports_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """After the reset, a reachable scheduler with a server logs distribution OK."""
    from types import SimpleNamespace

    sstate = tmp_path / "sstate"
    sstate.mkdir()
    monkeypatch.setenv("SSTATE_DIR", str(sstate))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SECONDARY_NODES", raising=False)
    monkeypatch.setattr("bakar.commands._cache_reset_guards._bitbake_build_running", lambda: (False, None))
    monkeypatch.setattr("bakar.commands._cache_reset_cluster.shutil.which", lambda _n: "/usr/bin/sccache")
    monkeypatch.setattr("bakar.commands._cache_reset_cluster.time.sleep", lambda *_a: None)
    monkeypatch.setattr(
        "bakar.commands._cache_reset.subprocess.run",
        lambda cmd, **_k: subprocess.CompletedProcess(cmd, 0, stdout='{"Disabled":"disabled"}'),
    )
    monkeypatch.setattr(
        "bakar.probes.probe_cluster",
        lambda *a, **k: SimpleNamespace(
            reachable=True,
            capacity=SimpleNamespace(num_servers=2, num_cpus=53, in_progress=0),
            error=None,
            disabled=False,
        ),
    )

    build = tmp_path / "build-x"
    build.mkdir()
    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), "-y"])

    assert result.exit_code == 0, result.output
    assert "distribution OK" in result.output


def test_full_verify_distribution_warns_when_no_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When the scheduler reports no server after the reset, a warning is printed."""
    from types import SimpleNamespace

    sstate = tmp_path / "sstate"
    sstate.mkdir()
    monkeypatch.setenv("SSTATE_DIR", str(sstate))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SECONDARY_NODES", raising=False)
    monkeypatch.setattr("bakar.commands._cache_reset_guards._bitbake_build_running", lambda: (False, None))
    monkeypatch.setattr("bakar.commands._cache_reset_cluster.shutil.which", lambda _n: "/usr/bin/sccache")
    monkeypatch.setattr("bakar.commands._cache_reset_cluster.time.sleep", lambda *_a: None)
    monkeypatch.setattr(
        "bakar.commands._cache_reset.subprocess.run",
        lambda cmd, **_k: subprocess.CompletedProcess(cmd, 0, stdout='{"SchedulerStatus":["ok",{"servers":[]}]}'),
    )
    monkeypatch.setattr(
        "bakar.probes.probe_cluster",
        lambda *a, **k: SimpleNamespace(reachable=False, capacity=None, error="unreachable", disabled=False),
    )

    build = tmp_path / "build-x"
    build.mkdir()
    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), "-y"])

    assert result.exit_code == 0, result.output
    assert "degraded" in result.output


def test_full_disabled_distribution_skips_verification_without_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``Disabled`` client has no server to wait for: one probe, no sleep, no warning."""
    probes_run: list[list[str]] = []
    waits: list[float] = []
    logged: list[str] = []

    def _run(cmd: list[str], **_k: object) -> subprocess.CompletedProcess[str]:
        probes_run.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout='{"Disabled":"disabled"}', stderr="")

    monkeypatch.setattr("bakar.probes.subprocess.run", _run)
    monkeypatch.setattr("bakar.commands._cache_reset_cluster.shutil.which", lambda _n: "/usr/bin/sccache")
    monkeypatch.setattr("bakar.commands._cache_reset_cluster.time.sleep", waits.append)
    monkeypatch.setattr("bakar.commands._cache_reset_guards._log", logged.append)

    with console.capture() as captured:
        cache_reset_cluster._verify_distribution()

    assert probes_run == [["sccache", "--dist-status"]]
    assert waits == []
    assert any("skipped" in line and "disabled" in line for line in logged), logged
    assert "degraded" not in captured.get()


def test_clean_cache_ctx_carries_every_flag_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every _CleanCacheCtx field equals the flag clean-cache was invoked with.

    The rest of this file asserts on printed output and filesystem effects, none
    of which would notice a field transposed or dropped while packing the ten
    parameters into the context. This one captures the context object itself and
    compares it field-by-field against a flag set where no value is the default.
    """
    import dataclasses

    import bakar.commands.clean_cache as cc

    captured: list[cc._CleanCacheCtx] = []
    monkeypatch.setattr(cc, "_clean_cache_impl", captured.append)

    sstate = tmp_path / "ctx-sstate"
    ccache = tmp_path / "ctx-ccache"
    build = tmp_path / "ctx-build"

    result = runner.invoke(
        app,
        [
            "clean-cache",
            "--older-than",
            "7",
            "--sstate-dir",
            str(sstate),
            "--ccache-dir",
            str(ccache),
            "--build-dir",
            str(build),
            "--full",
            "--no-sstate",
            "--no-ccache",
            "--yes",
            "--dry-run",
            "--force",
        ],
    )

    assert result.exit_code == 0, result.output
    assert len(captured) == 1, f"expected one ctx, got {len(captured)}"

    expected = {
        "older_than": 7,
        "sstate_dir": sstate,
        "ccache_dir": ccache,
        "build_dir": build,
        "full": True,
        "sstate": False,
        "ccache": False,
        "yes": True,
        "dry_run": True,
        "force": True,
    }
    ctx = captured[0]
    for field, want in expected.items():
        got = getattr(ctx, field)
        assert got == want, f"_CleanCacheCtx.{field}: expected {want!r}, got {got!r}"
    # Guards against a field being added to the dataclass but left unasserted.
    assert {f.name for f in dataclasses.fields(ctx)} == set(expected)


@pytest.mark.parametrize(
    ("flag", "field"),
    [
        ("--full", "full"),
        ("--no-sstate", "sstate"),
        ("--no-ccache", "ccache"),
        ("--yes", "yes"),
        ("--dry-run", "dry_run"),
        ("--force", "force"),
    ],
)
def test_clean_cache_ctx_boolean_flags_are_not_transposed(
    flag: str,
    field: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One boolean flag at a time moves exactly one _CleanCacheCtx field.

    The all-flipped test above cannot catch a transposition between two booleans,
    because flipping every one of them off its default gives them all the same
    value. Setting one flag per invocation pins each field to its own flag.
    """
    import bakar.commands.clean_cache as cc

    captured: list[cc._CleanCacheCtx] = []
    monkeypatch.setattr(cc, "_clean_cache_impl", captured.append)

    result = runner.invoke(app, ["clean-cache", flag])
    assert result.exit_code == 0, result.output

    defaults = {"full": False, "sstate": True, "ccache": True, "yes": False, "dry_run": False, "force": False}
    expected = {**defaults, field: not defaults[field]}
    ctx = captured[0]
    for name, want in expected.items():
        got = getattr(ctx, name)
        assert got == want, f"{flag} -> _CleanCacheCtx.{name}: expected {want!r}, got {got!r}"


# ---------------------------------------------------------------------------
# Leftovers: every step runs, every leftover is reported, exit 1 at the end
# ---------------------------------------------------------------------------


def _stuck_rmtree(stuck: set[Path]):
    """Fake ``parallel_rmtree``: report residue for roots in *stuck*, else really remove.

    Patching the residue (rather than chmod-ing a tree) keeps the tests valid when
    the suite runs as root, where nothing is undeletable.
    """
    import shutil

    def _fake(root: Path, description: str = "Removing"):
        if root in stuck:
            return (root / "stuck.o", OSError("Device or resource busy"))
        shutil.rmtree(root, ignore_errors=True)
        return None

    return _fake


def _full_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rcs: dict[str, int] | None = None
) -> tuple[Path, list[list[str]]]:
    """Common --full setup; returns (sstate, recorded subprocess calls).

    ``rcs`` maps a command's first argv word (``bash``, ``ssh``, ``pkill``) to its return code.
    """
    sstate = tmp_path / "sstate"
    sstate.mkdir()
    monkeypatch.setenv("SSTATE_DIR", str(sstate))
    monkeypatch.setenv("HOME", str(tmp_path))
    _patch_no_secondaries(monkeypatch)
    _patch_full_reset_gates(monkeypatch)
    calls: list[list[str]] = []
    rc_map = rcs or {}
    monkeypatch.setattr(
        "bakar.commands._cache_reset.subprocess.run",
        lambda cmd, **_k: calls.append(list(cmd)) or subprocess.CompletedProcess(cmd, rc_map.get(cmd[0], 0)),
    )
    return sstate, calls


def _flat(output: str) -> str:
    return "".join(output.split())


def test_full_reset_runs_every_step_after_a_build_dir_leftover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A build dir that cannot be fully removed does not stop the later steps."""
    _sstate, calls = _full_env(tmp_path, monkeypatch)
    build1 = tmp_path / "build-one"
    build1.mkdir()
    ccache = tmp_path / "ws" / "ccache"
    ccache.mkdir(parents=True)
    monkeypatch.setattr("bakar.fsremove.parallel_rmtree", _stuck_rmtree({build1}))

    result = runner.invoke(
        app, ["clean-cache", "--full", "--build-dir", str(build1), "--ccache-dir", str(ccache), "-y"]
    )

    assert result.exit_code == 1, result.output
    assert not ccache.exists(), "later ccache wipe must still run"
    assert ["pkill", "-f", "^([^ ]*/)?sccache$"] in calls, calls
    assert any(c[:2] == ["bash", "-c"] and "sccache-server" in c[2] for c in calls), calls
    assert "could not fully remove" in result.output


def test_full_reset_exits_one_with_leftover_after_all_steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The summary line follows the verification and names the leftover count."""
    _sstate, _calls = _full_env(tmp_path, monkeypatch)
    build = tmp_path / "build-one"
    build.mkdir()
    verified: list[str] = []
    monkeypatch.setattr("bakar.commands._cache_reset_cluster._verify_distribution", lambda: verified.append("v"))
    monkeypatch.setattr("bakar.fsremove.parallel_rmtree", _stuck_rmtree({build}))

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), "-y"])

    assert result.exit_code == 1, result.output
    assert verified == ["v"], "distribution verification must still run"
    flat = _flat(result.output)
    assert "stuck.o" in flat
    assert "cold-resetfinishedwith1leftover(s);seeabove" in flat
    assert "cold-reset:cold-resetcomplete" not in flat


def test_full_reset_reports_ccache_and_cache_leftover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ccache and sccache client cache leftovers are printed and counted, not ignored."""
    _sstate, _calls = _full_env(tmp_path, monkeypatch)
    cache = tmp_path / ".cache" / "sccache"
    cache.mkdir(parents=True)
    ccache = tmp_path / "ws" / "ccache"
    ccache.mkdir(parents=True)
    monkeypatch.setattr("bakar.fsremove.parallel_rmtree", _stuck_rmtree({cache, ccache}))

    result = runner.invoke(app, ["clean-cache", "--full", "--ccache-dir", str(ccache), "-y"])

    assert result.exit_code == 1, result.output
    flat = _flat(result.output)
    assert flat.count("couldnotfullyremove") == 2, result.output
    assert "cold-resetfinishedwith2leftover(s);seeabove" in flat
    assert cache.exists()
    assert ccache.exists()


def test_full_reset_keeps_sstate_root_with_leftover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A sstate child that cannot be removed is reported; the root survives; later steps run."""
    sstate, calls = _full_env(tmp_path, monkeypatch)
    root_inode = sstate.stat().st_ino
    stuck_child = sstate / "ab"
    stuck_child.mkdir()
    (sstate / "loose.zst").write_bytes(b"x")
    real_remove = cache_reset_wipe._remove_child
    monkeypatch.setattr(
        "bakar.commands._cache_reset_wipe._remove_child",
        lambda c: (c / "stuck.o", OSError("Device or resource busy")) if c == stuck_child else real_remove(c),
    )

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    assert result.exit_code == 1, result.output
    assert sstate.is_dir()
    assert sstate.stat().st_ino == root_inode
    assert not (sstate / "loose.zst").exists(), "removable children still go"
    flat = _flat(result.output)
    assert "couldnotfullyremove" in flat
    assert "stuck.o" in flat
    assert "sharedsstateemptied" not in flat
    assert any(c[:2] == ["bash", "-c"] for c in calls), "later steps must still run"


def test_full_reset_clean_run_reports_no_leftover_and_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing left behind: no leftover line, verification runs, exit 0."""
    sstate, _calls = _full_env(tmp_path, monkeypatch)
    (sstate / "old.zst").write_bytes(b"x")
    (sstate / "dir").mkdir()
    build = tmp_path / "build-one"
    build.mkdir()
    verified: list[str] = []
    monkeypatch.setattr("bakar.commands._cache_reset_cluster._verify_distribution", lambda: verified.append("v"))

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), "-y"])

    assert result.exit_code == 0, result.output
    assert "could not fully remove" not in result.output
    assert "leftover" not in result.output
    assert verified == ["v"]
    assert list(sstate.iterdir()) == []
    assert not build.exists()


def test_full_reset_dry_run_plan_is_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The dry-run plan lists the same actions in the same order and removes nothing."""
    sstate, calls = _full_env(tmp_path, monkeypatch)
    (sstate / "keep.zst").write_bytes(b"x")
    build = tmp_path / "build-one"
    build.mkdir()
    ccache = tmp_path / "ws" / "ccache"
    ccache.mkdir(parents=True)

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), "--ccache-dir", str(ccache), "-n"])

    assert result.exit_code == 0, result.output
    plan = _flat(result.output.split("Plan:", 1)[1])
    expected = [
        "stophashserv/prservdaemons(ifrunning)",
        f"emptyinplace(keeproot):{sstate}",
        f"rm-rf(local):{build}",
        f"rm-rf(local):{tmp_path / '.cache' / 'sccache'}",
        f"rm-rf(localccache):{ccache}",
        "pkill-f'^([^]*/)?sccache$'",
    ]
    pos = 0
    for item in expected:
        found = plan.find(_flat(item), pos)
        assert found >= 0, f"{item!r} missing or out of order in plan: {plan}"
        pos = found + len(_flat(item))
    # The secondaries delete the build directories too, and the plan must say so.
    assert "oneachsecondarybuildserver:rm-rf/" in plan
    assert "build-one,thenresetsccache-dist" in plan
    assert calls == []
    assert (sstate / "keep.zst").exists()
    assert build.is_dir()
    assert ccache.is_dir()


# ---------------------------------------------------------------------------
# K9: unlistable root, concurrent removal, symlink swap, symlinked cache roots,
# untrusted entry names
# ---------------------------------------------------------------------------


@pytest.mark.skipif(os.geteuid() == 0, reason="root can list a mode-000 directory")
def test_full_reset_unlistable_sstate_root_runs_later_steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A mode-000 sstate root is one leftover; every later step still runs and the exit is 1."""
    sstate, calls = _full_env(tmp_path, monkeypatch)
    (sstate / "obj.zst").write_bytes(b"x")
    build = tmp_path / "build-one"
    build.mkdir()
    sstate.chmod(0)
    try:
        result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), "-y"])
    finally:
        sstate.chmod(0o755)

    assert result.exit_code == 1, result.output
    assert not build.exists(), "build-dir wipe after the sstate step must still run"
    assert ["pkill", "-f", "^([^ ]*/)?sccache$"] in calls, calls
    assert any(c[:2] == ["bash", "-c"] for c in calls), calls
    flat = _flat(result.output)
    assert "couldnotfullyremove" in flat
    assert "cold-resetfinishedwith1leftover(s);seeabove" in flat


def test_full_reset_step_raising_oserror_is_counted_and_loop_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unexpected OSError inside a step is printed, counted, and the loop goes on."""
    _sstate, calls = _full_env(tmp_path, monkeypatch)

    def _boom(_p: Path):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("bakar.commands._cache_reset_wipe._empty_dir_in_place", _boom)

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    assert result.exit_code == 1, result.output
    assert any(c[:2] == ["bash", "-c"] for c in calls), calls
    flat = _flat(result.output)
    assert "cold-resetstepfailed" in flat
    assert "cold-resetfinishedwith1leftover(s);seeabove" in flat


def test_empty_dir_in_place_concurrently_removed_child_is_not_leftover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Entries another node removed between listing and deletion are already gone, not residue."""
    root = tmp_path / "sstate"
    root.mkdir()
    (root / "gone").write_text("x")
    (root / "d").mkdir()
    (root / "d" / "obj").write_text("x")
    real_iterdir = Path.iterdir

    def _racing_iterdir(self: Path):
        items = list(real_iterdir(self))
        if self == root:
            (root / "gone").unlink()
            (root / "d" / "obj").unlink()
            (root / "d").rmdir()
        return iter(items)

    monkeypatch.setattr(Path, "iterdir", _racing_iterdir)

    assert _empty_dir_in_place(root) == []


@pytest.mark.parametrize("swapped", ["aa", "aa/bb"], ids=["top-level", "nested"])
def test_empty_dir_in_place_swapped_symlink_deletes_nothing_outside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swapped: str
) -> None:
    """A dir swapped for a symlink after listing never redirects the delete outside the tree.

    The top-level swap is seen by the child's lstat; the nested one is met by the
    descriptor walk, which unlinks the link without following it.
    """
    root = tmp_path / "sstate"
    (root / "aa" / "bb").mkdir(parents=True)
    (root / "aa" / "bb" / "obj").write_text("x")
    victim = tmp_path / "fakehome"
    (victim / "bb").mkdir(parents=True)
    (victim / "precious").write_text("keep me")
    (victim / "bb" / "precious").write_text("keep me")
    real_apply = cache_reset_wipe.parallel_apply
    target = root / swapped

    def _racing_apply(items, fn, description, **kw):
        target.rename(tmp_path / "moved")
        target.symlink_to(victim)
        return real_apply(items, fn, description, **kw)

    monkeypatch.setattr("bakar.commands._cache_reset_wipe.parallel_apply", _racing_apply)

    assert _empty_dir_in_place(root) == []

    assert (victim / "precious").read_text() == "keep me"
    assert (victim / "bb" / "precious").read_text() == "keep me"
    assert list(root.iterdir()) == []


def test_full_reset_symlinked_ccache_root_keeps_link_and_empties_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A symlinked ccache root is emptied through the link, which survives."""
    _full_env(tmp_path, monkeypatch)
    target = tmp_path / "real-ccache"
    (target / "a").mkdir(parents=True)
    (target / "a" / "obj").write_bytes(b"x")
    (target / "stats").write_bytes(b"y")
    link = tmp_path / "ccache-link"
    link.symlink_to(target)

    result = runner.invoke(app, ["clean-cache", "--full", "--ccache-dir", str(link), "-y"])

    assert result.exit_code == 0, result.output
    assert link.is_symlink()
    assert target.is_dir()
    assert list(target.iterdir()) == [], "the cache behind the link must be cold"


def test_full_reset_ccache_link_to_build_dir_ancestor_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """K12a: ``ccache -> ..`` must not empty the directory holding the build dir."""
    _full_env(tmp_path, monkeypatch)
    ws = tmp_path / "outer" / "ws"  # the sstate dir lies outside, so the reset gets as far as this step
    build = ws / "build-x"
    build.mkdir(parents=True)
    (ws / "sources.txt").write_text("keep")
    link = ws / "ccache"
    link.symlink_to("..")  # resolves to outer, an ancestor of the build dir

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), "--ccache-dir", str(link), "-y"])

    assert result.exit_code == 1, result.output
    assert (ws / "sources.txt").read_text() == "keep"
    assert _flat(str(tmp_path / "outer")) in _flat(result.output)


def test_full_reset_ccache_link_to_home_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A ccache link resolving to the home directory leaves its contents alone."""
    _full_env(tmp_path, monkeypatch)
    home = tmp_path / "home"  # the sstate dir lies outside, so the reset gets as far as this step
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    (home / "dotfile").write_text("keep")
    link = tmp_path / "elsewhere" / "ccache"
    link.parent.mkdir()
    link.symlink_to(home)

    result = runner.invoke(app, ["clean-cache", "--full", "--ccache-dir", str(link), "-y"])

    assert result.exit_code == 1, result.output
    assert (home / "dotfile").read_text() == "keep"
    assert "homedirectory" in _flat(result.output)


def test_full_reset_dry_run_plan_names_the_symlink_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The plan line shows where a symlinked ccache root really points."""
    _full_env(tmp_path, monkeypatch)
    target = tmp_path / "real-ccache"
    target.mkdir()
    link = tmp_path / "ccache-link"
    link.symlink_to(target)

    result = runner.invoke(app, ["clean-cache", "--full", "--ccache-dir", str(link), "--dry-run"])

    assert result.exit_code == 0, result.output
    assert _flat(f"rm -rf (local ccache): {link} -> {target}") in _flat(result.output)


def test_wipe_local_dir_symlinked_sccache_cache_root_empties_target(tmp_path: Path) -> None:
    """The sccache client cache step takes the same symlink-resolving path."""
    target = tmp_path / "real-sccache"
    target.mkdir()
    (target / "obj").write_bytes(b"x")
    link = tmp_path / "sccache-link"
    link.symlink_to(target)

    assert cache_reset_wipe._wipe_local_dir(link, []) == 0
    assert link.is_symlink()
    assert list(target.iterdir()) == []


def test_full_reset_escape_in_entry_name_reaches_no_terminal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An ESC in a directory name never reaches the progress description or the leftover line."""
    _full_env(tmp_path, monkeypatch)
    sstate = tmp_path / "sstate"
    evil = "evil\x1b]0;x"
    stuck = sstate / evil
    stuck.mkdir()
    descriptions: list[str] = []
    real_apply = cache_reset_wipe.parallel_apply

    def _recording_apply(items, fn, description, **kw):
        descriptions.append(description)
        return real_apply(items, fn, description, **kw)

    monkeypatch.setattr("bakar.commands._cache_reset_wipe.parallel_apply", _recording_apply)
    real_remove = cache_reset_wipe._remove_child
    monkeypatch.setattr(
        "bakar.commands._cache_reset_wipe._remove_child",
        lambda c: (c / evil, OSError("busy")) if c == stuck else real_remove(c),
    )

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    assert result.exit_code == 1, result.output
    assert descriptions, "the sstate step must go through the pool"
    assert all("\x1b" not in d for d in descriptions), descriptions
    assert "\x1b" not in result.output
    assert "couldnotfullyremove" in _flat(result.output)


def test_empty_dir_in_place_escape_in_root_name_stays_out_of_description(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Rich progress description carries the root name neutralized."""
    root = tmp_path / "evil\x1b]0;x"
    root.mkdir()
    (root / "obj").write_bytes(b"x")
    descriptions: list[str] = []
    real_apply = cache_reset_wipe.parallel_apply

    def _recording_apply(items, fn, description, **kw):
        descriptions.append(description)
        return real_apply(items, fn, description, **kw)

    monkeypatch.setattr("bakar.commands._cache_reset_wipe.parallel_apply", _recording_apply)

    assert _empty_dir_in_place(root) == []
    assert descriptions == ["Emptying evil]0;x/"], descriptions


def test_full_reset_refuses_option_shaped_secondary_node(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An option-shaped SECONDARY_NODES entry starts no ssh, prints the refusal and exits 1."""
    _sstate, calls = _full_env(tmp_path, monkeypatch)
    monkeypatch.setenv("SECONDARY_NODES", "-oProxyCommand=x")
    build = tmp_path / "build-one"
    build.mkdir()

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), "-y"])

    assert result.exit_code == 1, result.output
    assert not any(c[:1] == ["ssh"] for c in calls), calls
    assert "mustnotbeginwith" in _flat(result.output)


def test_full_reset_secondary_ssh_argv_has_double_dash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A valid secondary node is passed after ``--`` so ssh cannot read it as an option."""
    _sstate, calls = _full_env(tmp_path, monkeypatch)
    monkeypatch.setenv("SECONDARY_NODES", "10.42.0.2")
    build = tmp_path / "build-one"
    build.mkdir()

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), "-y"])

    assert result.exit_code == 0, result.output
    ssh_calls = [c for c in calls if c[:1] == ["ssh"]]
    assert len(ssh_calls) == 1, calls
    assert ssh_calls[0][:6] == ["ssh", "-t", "-o", "ConnectTimeout=15", "--", "10.42.0.2"], ssh_calls[0]


def test_full_reset_local_reset_failure_exits_one_and_later_steps_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing local server reset exits 1, names the step, and the remaining steps still run."""
    _sstate, calls = _full_env(tmp_path, monkeypatch, rcs={"bash": 1})
    monkeypatch.setenv("SECONDARY_NODES", "10.42.0.2")
    build = tmp_path / "build-one"
    build.mkdir()

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), "-y"])

    assert result.exit_code == 1, result.output
    assert "PC1" in result.output and "failed" in result.output, result.output
    assert "PC1 sccache-dist server reset + restarted" not in result.output, result.output
    assert any(c[:1] == ["ssh"] for c in calls), "the secondary reset must still run"


def test_full_reset_secondary_ssh_failure_names_node_and_exits_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A secondary whose ssh returns 255 is named, not reported as reset, and exits 1."""
    _sstate, _calls = _full_env(tmp_path, monkeypatch, rcs={"ssh": 255})
    monkeypatch.setenv("SECONDARY_NODES", "10.42.0.2")
    build = tmp_path / "build-one"
    build.mkdir()

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), "-y"])

    assert result.exit_code == 1, result.output
    assert "10.42.0.2" in result.output and "failed" in result.output, result.output
    assert "10.42.0.2 reset complete" not in result.output, result.output


def test_full_reset_pkill_finding_nothing_is_not_a_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """pkill exits 1 when no process matched; that alone leaves the reset successful."""
    _sstate, _calls = _full_env(tmp_path, monkeypatch, rcs={"pkill": 1})
    build = tmp_path / "build-one"
    build.mkdir()

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), "-y"])

    assert result.exit_code == 0, result.output


# ---------------------------------------------------------------------------
# Unsafe directories are refused before the first step
# ---------------------------------------------------------------------------


def _guard_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, list[list[str]]]:
    """``_full_env`` with a neutral cwd, a secondary node, a sentinel and recorded daemon stops."""
    sstate, calls = _full_env(tmp_path, monkeypatch)
    monkeypatch.delenv("BUILD_DIR", raising=False)
    monkeypatch.setenv("SECONDARY_NODES", "10.42.0.2")
    neutral = tmp_path / "neutral"
    neutral.mkdir()
    monkeypatch.chdir(neutral)
    monkeypatch.setattr("bakar.hashserv.stop", lambda _key: calls.append(["hashserv.stop"]))
    monkeypatch.setattr("bakar.prserv.stop", lambda _key, **_k: calls.append(["prserv.stop"]))
    (tmp_path / "sentinel").write_text("keep")
    (sstate / "sentinel").write_text("keep")
    return sstate, calls


def _workspace(root: Path, marker: str = ".bakar.toml") -> Path:
    """Create a workspace root at *root*: a ``.bakar.toml`` file, or *marker* as a directory."""
    root.mkdir(parents=True)
    if marker == ".bakar.toml":
        (root / marker).write_text("")
    else:
        (root / marker).mkdir()
    (root / "sentinel").write_text("keep")
    return root


def _assert_refused(result, calls: list[list[str]], *fragments: str) -> None:
    """Exit 2 with every fragment in the message, no plan, and nothing started."""
    flat = _flat(result.output)
    assert result.exit_code == 2, result.output
    assert "refusing--full:" in flat, result.output
    assert "nothingwasremoved" in flat, result.output
    for fragment in fragments:
        assert _flat(fragment) in flat, result.output
    assert "cold-resetstarting" not in flat, result.output
    assert "Plan:" not in flat, result.output
    assert calls == []


@pytest.mark.parametrize("mode", ["-y", "--dry-run"])
def test_full_refuses_build_dir_env_naming_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    """BUILD_DIR=$HOME is refused for a real run and a dry run; no daemon stop, no ssh, no removal."""
    sstate, calls = _guard_env(tmp_path, monkeypatch)
    monkeypatch.setenv("BUILD_DIR", str(tmp_path))

    result = runner.invoke(app, ["clean-cache", "--full", mode])

    _assert_refused(result, calls, f"BUILD_DIR {tmp_path} is the home directory")
    assert (tmp_path / "sentinel").exists()
    assert (sstate / "sentinel").exists()


@pytest.mark.parametrize("value", ["", "."])
@pytest.mark.parametrize("option", ["--build-dir", "--sstate-dir", "--ccache-dir"])
def test_full_refuses_an_empty_directory_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str, value: str
) -> None:
    """An unset shell variable must not turn the current directory into the one to delete."""
    _sstate, calls = _guard_env(tmp_path, monkeypatch)
    here = tmp_path / "project"
    here.mkdir()
    (here / "sentinel").write_text("keep")
    monkeypatch.chdir(here)

    # A dry run: a missing check must fail this test without deleting anything.
    result = runner.invoke(app, ["clean-cache", "--full", option, value, "--dry-run"])

    _assert_refused(result, calls, f"{option} is empty or '.'")
    assert (here / "sentinel").exists()


@pytest.mark.parametrize("option", ["--build-dir", "--sstate-dir", "--ccache-dir"])
@pytest.mark.parametrize(
    ("which", "reason"),
    [("root", "the filesystem root"), ("home", "the home directory"), ("above", "an ancestor of the home directory")],
)
def test_full_refuses_root_home_and_home_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str, which: str, reason: str
) -> None:
    """Each setting is held to the same path rule, and the message names the flag."""
    _sstate, calls = _guard_env(tmp_path, monkeypatch)
    home = tmp_path / "users" / "me"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    target = {"root": Path("/"), "home": home, "above": home.parent}[which]

    # A dry run: a missing check must fail this test without deleting "/".
    result = runner.invoke(app, ["clean-cache", "--full", option, str(target), "--dry-run"])

    _assert_refused(result, calls, f"{option} {target} is {reason}")


def test_full_refuses_sstate_dir_containing_the_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An SSTATE_DIR above the current workspace is refused as its ancestor."""
    _sstate, calls = _guard_env(tmp_path, monkeypatch)
    ws = _workspace(tmp_path / "outer" / "ws")
    monkeypatch.setenv("SSTATE_DIR", str(tmp_path / "outer"))
    monkeypatch.chdir(ws)

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    _assert_refused(result, calls, f"SSTATE_DIR {tmp_path / 'outer'} is an ancestor of the workspace {ws}")
    assert (ws / "sentinel").exists()


@pytest.mark.parametrize("source", ["env", "config"])
@pytest.mark.parametrize("linked", [False, True])
def test_full_refuses_a_download_dir_inside_a_build_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, *, linked: bool
) -> None:
    """The reset never means to delete downloads, so a build directory holding them is not wiped."""
    sstate, calls = _guard_env(tmp_path, monkeypatch)
    build = tmp_path / "build-qemuarm64"
    downloads = build / "downloads"
    downloads.mkdir(parents=True)
    (downloads / "keep").write_text("keep")
    value = downloads
    if linked:
        value = tmp_path / "alias"
        value.symlink_to(downloads)
    if source == "env":
        monkeypatch.setenv("DL_DIR", str(value))
    else:
        monkeypatch.setattr("bakar.commands._app._load_user_config_safe", lambda: UserConfig(dl_dir=str(value)))

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), "-y"])

    setting = "DL_DIR" if source == "env" else "dl_dir"
    _assert_refused(result, calls, f"{setting} {value} is inside {build}")
    assert (downloads / "keep").exists()
    assert sstate.is_dir()


@pytest.mark.parametrize("nested", [False, True], ids=["same", "inside"])
@pytest.mark.parametrize("linked", [None, "root", "downloads"])
@pytest.mark.parametrize("emptied", ["sstate", "ccache", ".cache/sccache", ".cache/sccache-dist-client"])
def test_full_refuses_a_download_dir_in_an_emptied_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, emptied: str, linked: str | None, *, nested: bool
) -> None:
    """Downloads in a shared directory survive, also when a link leads to that directory or to them."""
    sstate, calls = _guard_env(tmp_path, monkeypatch)
    root = tmp_path / emptied
    if linked == "root":
        real = tmp_path / "disk" / "cache"
        real.mkdir(parents=True)
        if root == sstate:
            root = tmp_path / "sstate-link"
            monkeypatch.setenv("SSTATE_DIR", str(root))
        root.parent.mkdir(exist_ok=True)
        root.symlink_to(real)
    else:
        real = root
        real.mkdir(parents=True, exist_ok=True)
    downloads = real / "a" / "downloads" if nested else real
    downloads.mkdir(parents=True, exist_ok=True)
    (downloads / "keep").write_text("keep")
    value = downloads
    if linked == "downloads":
        value = tmp_path / "alias"
        value.symlink_to(downloads)
    monkeypatch.setenv("DL_DIR", str(value))

    where = f"{root} -> {real}" if linked == "root" else str(root)
    relation = "inside" if nested else "the directory"
    for mode in ("--dry-run", "-y"):
        result = runner.invoke(app, ["clean-cache", "--full", "--ccache-dir", str(tmp_path / "ccache"), mode])
        _assert_refused(result, calls, f"DL_DIR {value} is {relation} {where}", "move the cache directory out")
    assert (downloads / "keep").exists()
    assert (sstate / "sentinel").exists()


@pytest.mark.parametrize("nested", [False, True], ids=["same", "inside"])
@pytest.mark.parametrize("linked", [None, "root", "sstate"])
@pytest.mark.parametrize("removed", ["build-a", "ccache", ".cache/sccache", ".cache/sccache-dist-client"])
def test_full_refuses_an_sstate_inside_a_removed_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, removed: str, linked: str | None, *, nested: bool
) -> None:
    """The plan keeps the sstate root, so no other step may delete it, also when a link leads there."""
    if removed == "build-a" and (linked == "root" or not nested):
        pytest.skip("a linked build dir has tests of its own; an sstate dir that is the build dir is refused earlier")
    _sstate, calls = _guard_env(tmp_path, monkeypatch)
    root = tmp_path / removed
    real = tmp_path / "disk" / "cache" if linked == "root" else root
    real.mkdir(parents=True)
    if linked == "root":
        root.parent.mkdir(exist_ok=True)
        root.symlink_to(real)
    sstate = real / "a" / "shared" if nested else real
    sstate.mkdir(parents=True, exist_ok=True)
    (sstate / "keep").write_text("keep")
    value = sstate
    if linked == "sstate":
        value = tmp_path / "alias"
        value.symlink_to(sstate)
    monkeypatch.setenv("SSTATE_DIR", str(value))
    build = tmp_path / "build-a"
    ccache = tmp_path / "ccache"

    where = f"{root} -> {real}" if linked == "root" else str(root)
    relation = "inside" if nested else "the directory"
    for mode in ("--dry-run", "-y"):
        result = runner.invoke(
            app, ["clean-cache", "--full", "--build-dir", str(build), "--ccache-dir", str(ccache), mode]
        )
        _assert_refused(result, calls, f"SSTATE_DIR {value} is {relation} {where}", "move the cache directory out")
    assert (sstate / "keep").exists()


@pytest.mark.parametrize("root", SCCACHE_DIST_DIRS, ids=lambda p: p.name)
@pytest.mark.parametrize("nested", [False, True], ids=["same", "inside"])
def test_full_refuses_an_sstate_inside_a_server_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root: Path, *, nested: bool
) -> None:
    """The server reset removes these fixed directories with sudo."""
    _sstate, calls = _guard_env(tmp_path, monkeypatch)
    value = root / "sstate" if nested else root
    monkeypatch.setenv("SSTATE_DIR", str(value))

    # A dry run: a missing check must fail this test without emptying a real directory.
    result = runner.invoke(app, ["clean-cache", "--full", "--dry-run"])

    _assert_refused(result, calls, f"SSTATE_DIR {value} is {'inside' if nested else 'the directory'} {root}")


def test_full_refuses_an_sstate_inside_a_build_dir_of_the_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BitBake's default place is refused too when the workspace's own build directories are the ones to go."""
    _sstate, calls = _guard_env(tmp_path, monkeypatch)
    ws = _workspace(tmp_path / "ws")
    (ws / "build-b").mkdir()
    sstate = ws / "build-a" / "sstate-cache"
    sstate.mkdir(parents=True)
    (sstate / "keep").write_text("keep")
    monkeypatch.setenv("SSTATE_DIR", str(sstate))
    monkeypatch.chdir(ws)

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    _assert_refused(result, calls, f"SSTATE_DIR {sstate} is inside {ws / 'build-a'}")
    assert (sstate / "keep").exists()
    assert (ws / "build-b").is_dir()


def test_full_refuses_an_sstate_link_written_inside_a_build_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The setting would name nothing once the link went with the build directory."""
    sstate, calls = _guard_env(tmp_path, monkeypatch)
    build = tmp_path / "build-a"
    build.mkdir()
    link = build / "sstate_inside"
    link.symlink_to(sstate)
    monkeypatch.setenv("SSTATE_DIR", str(link))

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), "-y"])

    _assert_refused(result, calls, f"SSTATE_DIR {link} is inside {build}")
    assert link.is_symlink()
    assert (sstate / "sentinel").exists()


@pytest.mark.parametrize("source", ["sstate_dir", "--sstate-dir"])
def test_full_judges_sstate_inside_by_the_directory_in_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """The flag wins over the variable for the check as it does for the delete."""
    outside, calls = _guard_env(tmp_path, monkeypatch)
    build = tmp_path / "build-a"
    inside = build / "sstate"
    inside.mkdir(parents=True)
    (inside / "keep").write_text("keep")
    base = ["clean-cache", "--full", "--build-dir", str(build)]
    if source == "--sstate-dir":
        refused = runner.invoke(app, [*base, "--sstate-dir", str(inside), "-y"])
    else:
        monkeypatch.delenv("SSTATE_DIR")
        monkeypatch.setattr("bakar.commands._app._load_user_config_safe", lambda: UserConfig(sstate_dir=str(inside)))
        refused = runner.invoke(app, [*base, "-y"])

    _assert_refused(refused, calls, f"{source} {inside} is inside {build}")
    assert (inside / "keep").exists()

    monkeypatch.setenv("SSTATE_DIR", str(inside))
    accepted = runner.invoke(app, [*base, "--sstate-dir", str(outside), "--dry-run"])
    assert accepted.exit_code == 0, accepted.output


def test_full_judges_the_configured_download_dir_only_without_the_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty DL_DIR leaves the configured directory in effect; a set one replaces it."""
    sstate, calls = _guard_env(tmp_path, monkeypatch)
    downloads = sstate / "downloads"
    monkeypatch.setattr("bakar.commands._app._load_user_config_safe", lambda: UserConfig(dl_dir=str(downloads)))
    monkeypatch.setenv("DL_DIR", "")

    refused = runner.invoke(app, ["clean-cache", "--full", "--dry-run"])

    _assert_refused(refused, calls, f"dl_dir {downloads} is inside {sstate}")

    monkeypatch.setenv("DL_DIR", str(tmp_path / "downloads"))
    accepted = runner.invoke(app, ["clean-cache", "--full", "--dry-run"])
    assert accepted.exit_code == 0, accepted.output


def test_full_keeps_a_download_dir_beside_the_emptied_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A sibling whose name starts like the sstate directory's is outside, and the reset runs."""
    sstate, _calls = _guard_env(tmp_path, monkeypatch)
    downloads = tmp_path / "sstate-downloads"
    downloads.mkdir()
    (downloads / "keep").write_text("keep")
    monkeypatch.setenv("DL_DIR", str(downloads))

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    assert result.exit_code == 0, result.output
    assert (downloads / "keep").exists()
    assert list(sstate.iterdir()) == []


@pytest.mark.parametrize("value", ["cache/sstate", "${TOPDIR}/../sstate-cache", "~/sstate", "/srv/${DISTRO}/sstate"])
@pytest.mark.parametrize("source", ["SSTATE_DIR", "sstate_dir", "--sstate-dir"])
def test_full_refuses_an_sstate_dir_it_cannot_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, value: str
) -> None:
    """The build expands the setting from its own directory, so the reset would create and empty another one."""
    _sstate, calls = _guard_env(tmp_path, monkeypatch)
    options: list[str] = []
    monkeypatch.delenv("SSTATE_DIR")
    if source == "SSTATE_DIR":
        monkeypatch.setenv("SSTATE_DIR", value)
    elif source == "sstate_dir":
        monkeypatch.setattr("bakar.commands._app._load_user_config_safe", lambda: UserConfig(sstate_dir=value))
    else:
        options = ["--sstate-dir", value]
    # A missing check must fail this test without creating a directory outside tmp_path.
    monkeypatch.setattr("bakar.commands._cache_reset_wipe._empty_dir_in_place", lambda p: calls.append([str(p)]) or [])

    result = runner.invoke(app, ["clean-cache", "--full", *options, "-y"])

    _assert_refused(result, calls, f"cannot tell where {source} {value} points")
    assert list((tmp_path / "neutral").iterdir()) == []


@pytest.mark.parametrize(("value", "advised"), [("inside", True), ("${TOPDIR}/downloads", False)])
def test_guard_advises_moving_only_a_cache_inside_the_tree(tmp_path: Path, value: str, *, advised: bool) -> None:
    """A setting that cannot be placed names no directory to move."""
    build = tmp_path / "build"
    setting = str(build / "downloads") if value == "inside" else value

    reason = _cache_inside_reason([build], {"DL_DIR": setting})

    assert reason is not None
    assert ("move the cache directory out" in reason) is advised


def test_guard_keeps_a_cache_in_the_target_of_a_linked_build_dir(tmp_path: Path) -> None:
    """Removing a linked tree drops the link only, while emptying a linked directory reaches its target."""
    target = tmp_path / "target"
    downloads = target / "downloads"
    downloads.mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(target)
    configured: dict[str, str | None] = {"DL_DIR": str(downloads)}

    assert _cache_inside_reason([link], configured) is None
    assert _cache_inside_reason([], configured, emptied=[link]) is not None


def test_full_refuses_dir_containing_a_qcom_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A directory holding ``qcom/`` counts as the current workspace for the ancestor rule."""
    _sstate, calls = _guard_env(tmp_path, monkeypatch)
    ws = _workspace(tmp_path / "outer" / "ws", "qcom")
    monkeypatch.chdir(ws / "qcom")

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(tmp_path / "outer"), "-y"])

    _assert_refused(result, calls, f"is an ancestor of the workspace {ws}")
    assert (ws / "sentinel").exists()


@pytest.mark.parametrize("marker", [".bakar.toml", "nxp", "ti", "qcom"])
def test_full_refuses_a_workspace_root_named_from_elsewhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marker: str
) -> None:
    """--build-dir naming a workspace root is refused from a cwd outside it."""
    _sstate, calls = _guard_env(tmp_path, monkeypatch)
    ws = _workspace(tmp_path / "other-ws", marker)

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(ws), "-y"])

    _assert_refused(result, calls, f"--build-dir {ws} is a workspace root")
    assert (ws / "sentinel").exists()


@pytest.mark.parametrize("option", ["--sstate-dir", "--ccache-dir"])
@pytest.mark.parametrize("above", [False, True], ids=["same", "ancestor"])
def test_full_refuses_cache_dir_holding_a_build_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str, above: bool
) -> None:
    """A cache directory that is a build dir, or contains one, is refused."""
    _sstate, calls = _guard_env(tmp_path, monkeypatch)
    build = tmp_path / "trees" / "build-x"
    build.mkdir(parents=True)
    (build / "sentinel").write_text("keep")
    target = build.parent if above else build

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), option, str(target), "-y"])

    _assert_refused(result, calls, f"{option} {target} is", "build directory" if not above else f"ancestor of {build}")
    assert (build / "sentinel").exists()


@pytest.mark.parametrize("mode", ["-y", "--dry-run"])
def test_full_refuses_build_dir_env_without_bitbake_conf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """A BUILD_DIR left over from another project is refused and --build-dir is named."""
    _sstate, calls = _guard_env(tmp_path, monkeypatch)
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "sentinel").write_text("keep")
    monkeypatch.setenv("BUILD_DIR", str(foreign))

    result = runner.invoke(app, ["clean-cache", "--full", mode])

    _assert_refused(result, calls, f"BUILD_DIR {foreign} is", "--build-dir")
    assert (foreign / "sentinel").exists()


@pytest.mark.parametrize(
    ("name", "files"),
    [
        ("poky", ["build/conf/bblayers.conf", "README"]),
        ("nxp-tree", ["build/conf/bblayers.conf", "sources/poky/x"]),
        ("project", ["conf/bblayers.conf", ".git/HEAD"]),
    ],
)
def test_full_refuses_build_dir_env_naming_a_source_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, files: list[str]
) -> None:
    """A checkout or BSP root also has a bblayers.conf; it must not pass for a build directory."""
    _sstate, calls = _guard_env(tmp_path, monkeypatch)
    tree = tmp_path / "trees" / name
    for rel in files:
        (tree / rel).parent.mkdir(parents=True, exist_ok=True)
        (tree / rel).write_text("keep")
    monkeypatch.setenv("BUILD_DIR", str(tree))

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    _assert_refused(result, calls, f"BUILD_DIR {tree} is", "--build-dir")
    assert all((tree / rel).exists() for rel in files)


def test_full_build_dir_flag_skips_the_content_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The same directory named with --build-dir is removed, even while BUILD_DIR names it too."""
    _guard_env(tmp_path, monkeypatch)
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "file").write_text("x")
    monkeypatch.setenv("BUILD_DIR", str(foreign))

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(foreign), "-y"])

    assert result.exit_code == 0, result.output
    assert not foreign.exists()


@pytest.mark.parametrize("layout", ["conf/bblayers.conf", "build/conf/bblayers.conf", "empty", "missing"])
def test_full_accepts_build_dir_env_that_is_safe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str) -> None:
    """A BitBake build dir in either layout, an empty dir and an absent one all pass."""
    _guard_env(tmp_path, monkeypatch)
    build = tmp_path / ("build-x" if layout == "build/conf/bblayers.conf" else "bb")
    if layout != "missing":
        build.mkdir()
    if layout.endswith(".conf"):
        (build / layout).parent.mkdir(parents=True)
        (build / layout).write_text("")
    monkeypatch.setenv("BUILD_DIR", str(build))

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    assert result.exit_code == 0, result.output
    assert not build.exists()


def test_full_refuses_build_dir_link_to_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A build dir link is judged by its target, which the message names."""
    _sstate, calls = _guard_env(tmp_path, monkeypatch)
    link = tmp_path / "neutral" / "build-link"
    link.symlink_to(tmp_path)

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(link), "-y"])

    _assert_refused(result, calls, f"--build-dir {link} -> {tmp_path} is the home directory")
    assert link.is_symlink()
    assert (tmp_path / "sentinel").exists()


def test_full_refusal_neutralizes_the_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Escape bytes and markup in a refused path do not reach the terminal as such."""
    _sstate, calls = _guard_env(tmp_path, monkeypatch)
    evil = _workspace(tmp_path / "evil\x1b]0;x[bold]")

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(evil), "-y"])

    _assert_refused(result, calls, "evil]0;x[bold] is a workspace root")
    assert "\x1b" not in result.output


def test_full_relative_build_dir_is_absolute_in_plan_and_ssh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A secondary node gets the absolute path, never one relative to its login directory."""
    _sstate, calls = _guard_env(tmp_path, monkeypatch)
    build = tmp_path / "neutral" / "build-x"
    build.mkdir()

    dry = runner.invoke(app, ["clean-cache", "--full", "--build-dir", "build-x", "--dry-run"])
    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", "build-x", "-y"])

    assert dry.exit_code == 0, dry.output
    assert _flat(f"rm -rf (local): {build}") in _flat(dry.output)
    assert result.exit_code == 0, result.output
    ssh = next(c for c in calls if c[0] == "ssh")
    assert ssh[-1].startswith("bash -c "), ssh
    assert f"dirs=({build})\n" in ssh[-1], ssh


def test_full_prompt_follows_the_plan_and_declining_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every path is on screen before the question; answering no removes and runs nothing."""
    sstate, calls = _guard_env(tmp_path, monkeypatch)
    ws = _workspace(tmp_path / "ws")
    builds = [ws / "build-a", ws / "build-b"]
    ccache = ws / "ccache"
    for d in [*builds, ccache]:
        d.mkdir()
        (d / "sentinel").write_text("keep")
    monkeypatch.chdir(ws)

    dry = runner.invoke(app, ["clean-cache", "--full", "--dry-run"])
    result = runner.invoke(app, ["clean-cache", "--full"], input="n\n")

    assert result.exit_code == 0, result.output
    flat = _flat(result.output)
    before, sep, _after = flat.partition("[y/N]")
    assert sep, result.output
    dry_plan = _flat(dry.output.split("Plan:", 1)[1])
    assert dry_plan in before, "the prompt must follow the same steps the dry run prints"
    for path in [sstate, *builds, ccache]:
        assert _flat(str(path)) in dry_plan, dry.output
    assert "Aborted." in result.output
    assert calls == []
    for d in [sstate, *builds, ccache]:
        assert (d / "sentinel").exists()


# ---------------------------------------------------------------------------
# A running build on this host or on a secondary node
# ---------------------------------------------------------------------------

_IDLE = "bakar-build: idle\n"
_BUSY = "bakar-build: running python3 /ws/bitbake/bin/bitbake-server decafbad\n"


def _nodes_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answers: dict[str, tuple[int, str, str] | OSError],
    rcs: dict[str, int] | None = None,
) -> tuple[Path, list[list[str]], list[str]]:
    """``--full`` setup where each node answers the probe as told; returns (build, calls, asked).

    An answer is ``(ssh status, stdout, stderr)`` or the error that starting ssh raises.
    """
    from bakar.sccache_cluster import build_probe_script

    sstate, calls = _full_env(tmp_path, monkeypatch, rcs=rcs)
    (sstate / "sentinel").write_text("keep")
    build = tmp_path / "build-one"
    build.mkdir()
    (build / "sentinel").write_text("keep")
    monkeypatch.setenv("SECONDARY_NODES", " ".join(answers))
    monkeypatch.setenv("BUILD_DIR", "")
    monkeypatch.setattr("bakar.hashserv.stop", lambda _key: calls.append(["hashserv.stop"]))
    monkeypatch.setattr("bakar.prserv.stop", lambda _key, **_k: calls.append(["prserv.stop"]))
    asked: list[str] = []

    def _capture(
        host: str, script: str, *, batch_mode: bool = True, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        assert script == build_probe_script()
        assert batch_mode is False, "the reset itself may ask for a password, so the question may too"
        assert timeout == 300, "a password prompt and a slow /proc scan need more than a short probe's bound"
        asked.append(host)
        answer = answers[host]
        if isinstance(answer, OSError):
            raise answer
        return subprocess.CompletedProcess(["ssh", host], answer[0], stdout=answer[1], stderr=answer[2])

    monkeypatch.setattr("bakar.steps.dispatch_ssh._ssh_bash_capture", _capture)
    return build, calls, asked


def _reset_nodes(calls: list[list[str]]) -> list[str]:
    """The nodes a reset command was sent to, in order."""
    return [c[c.index("--") + 1] for c in calls if c[0] == "ssh"]


def _invoke_full(build: Path, *options: str, answer: str | None = None):
    return runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), *options], input=answer)


def _assert_nothing_done(tmp_path: Path, build: Path, calls: list[list[str]]) -> None:
    assert calls == [], "no daemon stop and no reset command may run on any host"
    assert (tmp_path / "sstate" / "sentinel").exists()
    assert (build / "sentinel").exists()


def test_full_refuses_while_secondary_nodes_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every building node is named with its command line, and no host is touched."""
    evil = "bakar-build: running bitbake [bold]x[/]\x1b]0;t\n"
    build, calls, asked = _nodes_env(
        tmp_path, monkeypatch, {"node-a": (0, _BUSY, ""), "node-b": (0, _IDLE, ""), "node-c": (0, evil, "")}
    )

    result = _invoke_full(build, "-y")

    assert result.exit_code == 1, result.output
    _assert_nothing_done(tmp_path, build, calls)
    assert asked == ["node-a", "node-b", "node-c"]
    flat = _flat(result.output)
    assert "runningonnode-a" in flat, result.output
    assert "runningonnode-c" in flat, result.output
    assert "runningonnode-b" not in flat, result.output
    assert "python3/ws/bitbake/bin/bitbake-serverdecafbad" in flat, result.output
    assert "bitbake[bold]x[/]" in flat, result.output
    assert "\x1b" not in result.output
    assert "bakarstop" in flat and "--force" in flat, result.output


def test_full_refuses_when_ssh_fails_after_the_node_said_it_builds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A connection that drops after a ``running`` answer does not take the answer back."""
    build, calls, _asked = _nodes_env(tmp_path, monkeypatch, {"node-a": (255, _BUSY, "Connection reset")})

    result = _invoke_full(build, "-y")

    assert result.exit_code == 1, result.output
    _assert_nothing_done(tmp_path, build, calls)


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ((255, "", "banner\nssh: connect to host node-a port 22: No route to host\n"), "No route to host"),
        ((255, _IDLE, ""), "ssh exit 255"),
        ((0, "bakar-build: unknown\n", ""), "no clear answer"),
        ((0, "", ""), "no clear answer"),
        ((0, "Welcome\n", ""), "no clear answer"),
        (FileNotFoundError(2, "No such file or directory", "ssh"), "No such file or directory"),
    ],
    ids=["unreachable", "idle-but-failed", "unknown", "empty", "garbled", "no-ssh"],
)
def test_full_refuses_a_node_without_a_clear_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: tuple[int, str, str] | OSError, reason: str
) -> None:
    """The node is named, nothing is removed on any host, and ``--force`` is offered."""
    build, calls, asked = _nodes_env(tmp_path, monkeypatch, {"node-a": answer, "node-b": (0, _IDLE, "")})

    result = _invoke_full(build, answer="y\n")

    assert result.exit_code == 1, result.output
    assert asked == ["node-a", "node-b"]
    _assert_nothing_done(tmp_path, build, calls)
    flat = _flat(result.output)
    assert "couldnottellwhetherabuildrunsonnode-a" in flat, result.output
    assert _flat(reason) in flat, result.output
    assert "nothingwasremoved" in flat and "SECONDARY_NODES" in flat and "--force" in flat, result.output
    assert "Proceedwiththecoldreset?" not in flat


def test_full_forced_with_only_a_bad_node_name_is_not_a_missing_cluster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cluster whose only node is left out is not reported as having no secondary at all."""
    build, calls, _asked = _nodes_env(tmp_path, monkeypatch, {"-oProxyCommand=x": (0, _IDLE, "")})

    result = _invoke_full(build, "-y", "--force")

    assert result.exit_code == 1, result.output
    assert _reset_nodes(calls) == []
    assert "no secondary build servers detected" not in result.output
    assert "--force" not in result.output


def test_full_forced_bad_node_name_does_not_stop_the_others(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An option-shaped name is one failure; the valid node after it is still reset."""
    build, calls, asked = _nodes_env(
        tmp_path, monkeypatch, {"-oProxyCommand=x": (0, _IDLE, ""), "node-b": (0, _IDLE, "")}
    )

    result = _invoke_full(build, "-y", "--force")

    assert result.exit_code == 1, result.output
    assert asked == []
    assert _reset_nodes(calls) == ["node-b"], calls
    assert "finishedwith1leftover(s)" in _flat(result.output)


def test_full_bad_node_name_is_refused_before_the_question(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A node that cannot be asked stops the reset."""
    build, calls, asked = _nodes_env(
        tmp_path, monkeypatch, {"-oProxyCommand=x": (0, _IDLE, ""), "node-b": (0, _IDLE, "")}
    )

    result = _invoke_full(build, answer="y\n")

    assert result.exit_code == 1, result.output
    assert asked == ["node-b"]
    flat = _flat(result.output)
    assert "mustnotbeginwith" in flat, result.output
    assert "-oProxyCommand=x" in flat and "SECONDARY_NODES" in flat and "--force" in flat, result.output
    assert "Proceedwiththecoldreset?" not in flat
    _assert_nothing_done(tmp_path, build, calls)


@pytest.mark.parametrize(
    ("status", "reason"), [(75, "a bitbake build started there"), (76, "could not tell")], ids=["busy", "unknown"]
)
def test_full_node_that_refuses_its_own_reset_is_not_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int, reason: str
) -> None:
    """The second look on the node ends with its own exit status, which is named as such."""
    build, _calls, _asked = _nodes_env(tmp_path, monkeypatch, {"node-a": (0, _IDLE, "")}, rcs={"ssh": status})

    result = _invoke_full(build, "-y")

    assert result.exit_code == 1, result.output
    flat = _flat(result.output)
    assert "node-awasnotreset" in flat, result.output
    assert _flat(reason) in flat, result.output
    assert "node-aresetcomplete" not in flat, result.output


def test_full_guards_the_node_reset_and_force_does_not_ask(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A checked reset sends the guarded command; ``--force`` asks nobody and sends the plain one."""
    from bakar.sccache_cluster import _remote_reset_cmd

    build, calls, asked = _nodes_env(tmp_path, monkeypatch, {"node-a": (0, _IDLE, ""), "node-b": (0, _BUSY, "")})
    reset_cmd = _reset_dist_server_cmd()

    forced = _invoke_full(build, "-y", "--force")

    assert forced.exit_code == 0, forced.output
    assert asked == []
    assert _reset_nodes(calls) == ["node-a", "node-b"]
    caches = [Path(os.environ["SSTATE_DIR"])]
    assert {c[-1] for c in calls if c[0] == "ssh"} == {_remote_reset_cmd([build], reset_cmd, caches=caches)}

    calls.clear()
    monkeypatch.setenv("SECONDARY_NODES", "node-a")
    checked = _invoke_full(build, "-y")

    assert checked.exit_code == 0, checked.output
    assert asked == ["node-a"]
    guarded = _remote_reset_cmd([build], reset_cmd, guarded=True, caches=caches)
    assert [c[-1] for c in calls if c[0] == "ssh"] == [guarded]


def test_full_resolves_the_nodes_once_and_never_in_a_dry_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The nodes that are reset are the ones that were asked, not a second listing."""
    build, calls, asked = _nodes_env(tmp_path, monkeypatch, {"node-a": (0, _IDLE, ""), "node-b": (0, _IDLE, "")})
    listings = [["node-a"], ["node-b"]]
    # The checks list the nodes in one module, and a second listing by the reset itself would read the other.
    for reader in ("_cache_reset_cluster", "_cache_reset"):
        monkeypatch.setattr(f"bakar.commands.{reader}._resolve_secondaries", lambda: listings.pop(0))

    dry = _invoke_full(build, "--dry-run")

    assert dry.exit_code == 0, dry.output
    assert len(listings) == 2, "a dry run must not resolve the nodes"
    assert asked == []

    result = _invoke_full(build, "-y")

    assert result.exit_code == 0, result.output
    assert asked == ["node-a"]
    assert _reset_nodes(calls) == ["node-a"]


def _fake_proc(root: Path, *cmdlines: bytes | None) -> Path:
    """A process directory with one entry per command line; None leaves it without one."""
    root.mkdir()
    (root / "meminfo").write_text("")
    for pid, cmdline in enumerate(cmdlines, start=100):
        (root / str(pid)).mkdir()
        if cmdline is not None:
            (root / str(pid) / "cmdline").write_bytes(cmdline)
    # Process 1, which every user can read unless /proc hides other users' processes.
    if any(cmdline is not None for cmdline in cmdlines):
        (root / "1").mkdir()
        (root / "1" / "cmdline").write_bytes(b"/sbin/init\0")
    return root


def test_local_check_is_unknown_when_other_users_are_hidden(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without process 1 an empty result says nothing about another user's build."""
    proc = _fake_proc(tmp_path / "proc", b"bash\0")
    (proc / "1" / "cmdline").unlink()
    monkeypatch.setattr("bakar.commands._cache_reset_guards._PROC", proc)

    with pytest.raises(OSError):
        cache_reset_guards._bitbake_build_running()


@pytest.mark.parametrize("case", ["missing", "no-command-line"])
def test_full_refuses_when_local_processes_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A scan that saw no process is not an idle host; ``--force`` still resets."""
    real_check = cache_reset_guards._bitbake_build_running
    build, calls, asked = _nodes_env(tmp_path, monkeypatch, {"node-a": (0, _IDLE, "")})
    monkeypatch.setattr("bakar.commands._cache_reset_guards._bitbake_build_running", real_check)
    proc = tmp_path / "proc"
    if case == "no-command-line":
        _fake_proc(proc, None, None)
    monkeypatch.setattr("bakar.commands._cache_reset_guards._PROC", proc)

    result = _invoke_full(build, "-y")

    assert result.exit_code == 1, result.output
    _assert_nothing_done(tmp_path, build, calls)
    assert asked == []
    flat = _flat(result.output)
    assert "couldnotcheck" in flat and "--force" in flat, result.output

    assert _invoke_full(build, "-y", "--force").exit_code == 0
    assert not build.exists()


@pytest.mark.parametrize(
    ("cmdline", "running"),
    [
        (b"python3\0/ws/bitbake/bin/bitbake\0core-image-minimal\0", True),
        (b"vim\0/ws/bitbake/bin/bitbake\0", False),
        (b"git\0log\0bitbake\0", False),
        (b"", False),
    ],
    ids=["build", "editor", "git", "kernel-thread"],
)
def test_local_check_counts_only_a_program_that_is_bitbake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cmdline: bytes, running: bool
) -> None:
    """A BitBake path in an argument is not a build."""
    monkeypatch.setattr("bakar.commands._cache_reset_guards._PROC", _fake_proc(tmp_path / "proc", None, cmdline))

    found, evidence = cache_reset_guards._bitbake_build_running()

    assert found is running
    assert evidence == ("python3 /ws/bitbake/bin/bitbake core-image-minimal" if running else None)


def test_full_local_refusal_neutralizes_the_command_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Markup and escape bytes in the local build's command line print as plain text."""
    build, calls, _asked = _nodes_env(tmp_path, monkeypatch, {})
    monkeypatch.setattr(
        "bakar.commands._cache_reset_guards._bitbake_build_running", lambda: (True, "bitbake [bold]x[/]\x1b]0;t")
    )

    result = _invoke_full(build, "-y")

    assert result.exit_code == 1, result.output
    _assert_nothing_done(tmp_path, build, calls)
    assert "bitbake[bold]x[/]" in _flat(result.output), result.output
    assert "\x1b" not in result.output


# ---------------------------------------------------------------------------
# The checks run again after the confirmation
# ---------------------------------------------------------------------------


def _while_the_question_is_open(monkeypatch: pytest.MonkeyPatch, happens: Callable[[], None]) -> None:
    """Answer yes to the confirmation, after *happens* changed the world."""

    def _confirm(*_a, **_k) -> bool:
        happens()
        return True

    monkeypatch.setattr("bakar.commands._cache_reset.typer.confirm", _confirm)


def test_full_refuses_a_local_build_started_while_the_question_was_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The local check is repeated after the answer; nothing is removed or stopped."""
    build, calls, _asked = _nodes_env(tmp_path, monkeypatch, {"node-a": (0, _IDLE, "")})
    running: list[str] = []
    monkeypatch.setattr(
        "bakar.commands._cache_reset_guards._bitbake_build_running",
        lambda: (True, running[0]) if running else (False, None),
    )
    _while_the_question_is_open(monkeypatch, lambda: running.append("bitbake core-image-minimal"))

    result = _invoke_full(build)

    assert result.exit_code == 1, result.output
    assert "Refusing --full: a bitbake build is running" in result.output
    _assert_nothing_done(tmp_path, build, calls)


def test_full_refuses_a_node_build_started_while_the_question_was_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The nodes are asked again after the answer; a build there stops the whole reset."""
    answers: dict[str, tuple[int, str, str] | OSError] = {"node-a": (0, _IDLE, "")}
    build, calls, asked = _nodes_env(tmp_path, monkeypatch, answers)
    _while_the_question_is_open(monkeypatch, lambda: answers.update({"node-a": (0, _BUSY, "")}))

    result = _invoke_full(build)

    assert result.exit_code == 1, result.output
    assert asked == ["node-a", "node-a"]
    assert "runningonnode-a" in _flat(result.output), result.output
    _assert_nothing_done(tmp_path, build, calls)


def test_full_second_round_refuses_a_node_that_stopped_answering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A node that answered before the question and not after it stops the whole reset."""
    answers: dict[str, tuple[int, str, str] | OSError] = {"node-a": (0, _IDLE, ""), "node-b": (0, _IDLE, "")}
    build, calls, asked = _nodes_env(tmp_path, monkeypatch, answers)
    _while_the_question_is_open(monkeypatch, lambda: answers.update({"node-b": (255, "", "")}))

    result = _invoke_full(build)

    assert result.exit_code == 1, result.output
    assert asked == ["node-a", "node-b", "node-a", "node-b"]
    assert "couldnottellwhetherabuildrunsonnode-b" in _flat(result.output), result.output
    _assert_nothing_done(tmp_path, build, calls)


@pytest.mark.parametrize(
    ("option", "rounds", "scans"),
    # One scan before the nodes are asked, then one before each local step: the daemons, sstate,
    # the build dir, the two client cache dirs, the sccache client, the server and the secondaries.
    [("--yes", 1, 9), ("--force", 0, 0)],
    ids=["yes", "forced"],
)
def test_full_without_a_checked_question_has_no_second_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str, rounds: int, scans: int
) -> None:
    """``--yes`` asks each node once; ``--force`` asks nobody and never scans, question or not."""
    monkeypatch.chdir(tmp_path)
    build, calls, asked = _nodes_env(tmp_path, monkeypatch, {"node-a": (0, _IDLE, "")})
    local: list[str] = []

    def _local_check() -> tuple[bool, str | None]:
        local.append("checked")
        return (False, None)

    monkeypatch.setattr("bakar.commands._cache_reset_guards._bitbake_build_running", _local_check)

    result = _invoke_full(build, option, answer="y\n")

    assert result.exit_code == 0, result.output
    assert len(local) == scans
    assert asked == ["node-a"] * rounds
    assert _reset_nodes(calls) == ["node-a"]


# ---------------------------------------------------------------------------
# A local build that starts during the reset
# ---------------------------------------------------------------------------


def _scan_finds_a_build_when(
    monkeypatch: pytest.MonkeyPatch, started: Callable[[], bool], error: OSError | None = None
) -> None:
    """The local scan finds a build, or raises *error*, from the moment *started* is true."""

    def _scan() -> tuple[bool, str | None]:
        if not started():
            return (False, None)
        if error is not None:
            raise error
        return (True, "bitbake [bold]late-image[/]")

    monkeypatch.setattr("bakar.commands._cache_reset_guards._bitbake_build_running", _scan)


@pytest.mark.parametrize("error", [None, OSError("proc is gone")], ids=["build", "scan-fails"])
def test_full_refuses_a_local_build_started_while_the_nodes_are_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: OSError | None
) -> None:
    """The scan before the first step refuses the whole reset, daemon stop included."""
    build, calls, asked = _nodes_env(tmp_path, monkeypatch, {"node-a": (0, _IDLE, "")})
    _scan_finds_a_build_when(monkeypatch, lambda: bool(asked), error)

    result = _invoke_full(build, "-y")

    assert result.exit_code == 1, result.output
    assert asked == ["node-a"]
    assert "Refusing --full" in result.output
    _assert_nothing_done(tmp_path, build, calls)


# The local steps in order, each named by what shows that it ran.
_LOCAL_STEPS = ["daemons", "sstate", "build-a", "build-b", "client-cache", "ccache", "client", "server"]


@pytest.mark.parametrize("error", [None, OSError("proc is gone")], ids=["build", "scan-fails"])
@pytest.mark.parametrize("during", _LOCAL_STEPS[:-1])
def test_full_stops_before_the_next_step_once_a_local_build_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during: str, error: OSError | None
) -> None:
    """A build that starts during one step keeps everything that the later steps would take."""
    _build, calls, _asked = _nodes_env(tmp_path, monkeypatch, {"node-a": (0, _IDLE, "")})
    ws = _workspace(tmp_path / "ws")
    monkeypatch.chdir(ws)
    kept = {
        "sstate": tmp_path / "sstate" / "sentinel",
        "build-a": ws / "build-a" / "sentinel",
        "build-b": ws / "build-b" / "sentinel",
        "client-cache": tmp_path / "client-cache" / "sentinel",
        "ccache": ws / "ccache" / "sentinel",
    }
    for sentinel in kept.values():
        sentinel.parent.mkdir(exist_ok=True)
        sentinel.write_text("keep")
    monkeypatch.setattr("bakar.commands._cache_reset._sccache_client_cache_dirs", lambda: [tmp_path / "client-cache"])
    verified: list[str] = []
    monkeypatch.setattr("bakar.commands._cache_reset_cluster._verify_distribution", lambda: verified.append("v"))

    def _ran() -> list[str]:
        programs = {c[0] for c in calls}
        shown = {name for name, sentinel in kept.items() if not sentinel.exists()}
        shown |= {
            n for n, prog in (("daemons", "prserv.stop"), ("client", "pkill"), ("server", "bash")) if prog in programs
        }
        return [n for n in _LOCAL_STEPS if n in shown]

    _scan_finds_a_build_when(monkeypatch, lambda: during in _ran(), error)

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    done = _LOCAL_STEPS[: _LOCAL_STEPS.index(during) + 1]
    assert result.exit_code == 1, result.output
    assert _ran() == done, result.output
    assert _reset_nodes(calls) == []
    assert verified == [], "no server was restarted, so there is nothing to wait for"
    flat = _flat(result.output)
    assert _flat("bitbake [bold]late-image[/]" if error is None else "proc is gone") in flat, result.output
    # Every skipped local step and the secondaries.
    skipped = len(_LOCAL_STEPS) - len(done) + 1
    assert flat.count("cold-reset:skipped:") == skipped, result.output
    assert f"finishedwith{skipped}leftover(s)" in flat, result.output


# ---------------------------------------------------------------------------
# A live process that holds a build directory's ownership marker
# ---------------------------------------------------------------------------

_HOLDER_SCRIPT = """\
import sys
from pathlib import Path
from types import SimpleNamespace

from bakar.steps.lock_marker import lock_owner_marker

topdir = Path(sys.argv[1])
cfg = SimpleNamespace(bsp_root=topdir.parent, build_dir_name=topdir.name)
log = SimpleNamespace(warn=lambda message: print(message, file=sys.stderr))
with lock_owner_marker(cfg, log):
    print("held", flush=True)
    sys.stdin.readline()
"""


@pytest.fixture
def hold_marker() -> Iterator[Callable[[Path], int]]:
    """Hold a TOPDIR's marker from another process until the test ends; returns that process's pid."""
    children: list[subprocess.Popen[str]] = []
    # Tests stub subprocess.run, never Popen.
    popen = subprocess.Popen

    def _hold(topdir: Path) -> int:
        child = popen(
            [sys.executable, "-c", _HOLDER_SCRIPT, str(topdir)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            cwd="/",
            start_new_session=True,
        )
        children.append(child)
        assert child.stdout is not None
        assert child.stdout.readline() == "held\n"
        return child.pid

    yield _hold
    for child in children:
        try:
            child.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()


def _marker_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, list[list[str]]]:
    """A workspace as the cwd with a filled ``build-a``; the process scan finds no build."""
    _sstate, calls = _guard_env(tmp_path, monkeypatch)
    ws = _workspace(tmp_path / "ws")
    (ws / "build-a" / "build").mkdir(parents=True)
    (ws / "build-a" / "sentinel").write_text("keep")
    monkeypatch.chdir(ws)
    return ws, calls


def _assert_held(result, topdir: Path, pid: int) -> None:
    assert result.exit_code == 1, result.output
    assert _flat(f"process {pid} holds the build directory {topdir}") in _flat(result.output), result.output


@pytest.mark.parametrize(
    "where",
    [
        "build-a/build",
        "build-a",
        "build",
        "nxp/build",
        "qcom/build-poky",
        # Preset outputs.
        "build/myboard/build",
        "build/myboard/nxp/build",
        "build/myboard/build-x/build",
        "build/myboard/qcom/build-poky",
    ],
)
def test_marker_holder_refuses_the_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hold_marker: Callable[[Path], int], where: str
) -> None:
    """A holder counts as a build before bitbake starts, wherever the workspace builds."""
    ws, calls = _marker_env(tmp_path, monkeypatch)
    pid = hold_marker(ws / where)

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    _assert_held(result, ws / where, pid)
    assert "Refusing --full" in result.output
    _assert_nothing_done(tmp_path, ws / "build-a", calls)
    assert (ws / where / ".bakar-lock-host").exists()


@pytest.mark.parametrize("where", ["kas/build", "kas/sub/build", "kas/sub/deep/build"])
def test_marker_holder_of_a_kas_file_build_in_a_subdirectory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hold_marker: Callable[[Path], int], where: str
) -> None:
    ws, calls = _marker_env(tmp_path, monkeypatch)
    pid = hold_marker(ws / where)

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    _assert_held(result, ws / where, pid)
    _assert_nothing_done(tmp_path, ws / "build-a", calls)


@pytest.mark.parametrize("where", ["qcom/build-poky", "build/myboard/qcom/build-poky", "a/b/c/build"])
def test_marker_holder_below_a_nearer_qcom_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hold_marker: Callable[[Path], int], where: str
) -> None:
    """The build directories come from the outer workspace, but a build can run under the nearer ``qcom/``."""
    ws, calls = _marker_env(tmp_path, monkeypatch)
    nearer = _workspace(ws / "sub", "qcom")
    pid = hold_marker(nearer / where)
    monkeypatch.chdir(nearer)

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    _assert_held(result, nearer / where, pid)
    _assert_nothing_done(tmp_path, ws / "build-a", calls)


@pytest.mark.parametrize("below", [".", "build"])
def test_marker_holder_in_a_named_build_dir_outside_a_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hold_marker: Callable[[Path], int], below: str
) -> None:
    """``--build-dir`` from outside any workspace still looks at the directory it removes."""
    _sstate, calls = _guard_env(tmp_path, monkeypatch)
    build = tmp_path / "elsewhere"
    build.mkdir()
    (build / "sentinel").write_text("keep")
    pid = hold_marker(build / below)

    result = _invoke_full(build, "-y")

    _assert_held(result, build / below, pid)
    _assert_nothing_done(tmp_path, build, calls)


def test_marker_holder_that_appears_after_the_first_step_skips_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hold_marker: Callable[[Path], int]
) -> None:
    ws, calls = _marker_env(tmp_path, monkeypatch)
    pids: list[int] = []
    # The first step stops the daemons.
    monkeypatch.setattr("bakar.hashserv.stop", lambda _key: pids.append(hold_marker(ws / "build-a" / "build")))

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    _assert_held(result, ws / "build-a" / "build", pids[0])
    assert "cold-reset stopped:" in result.output
    assert "skipped:" in result.output
    assert calls == [["prserv.stop"]], "only the first step ran"
    assert (tmp_path / "sstate" / "sentinel").exists()
    assert (ws / "build-a" / "sentinel").exists()


def test_marker_holder_is_found_after_the_reset_removed_the_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hold_marker: Callable[[Path], int]
) -> None:
    """The check between two steps knows the workspace without reading the current directory."""
    ws, calls = _marker_env(tmp_path, monkeypatch)
    (ws / "build-b").mkdir()
    monkeypatch.chdir(ws / "build-a")
    pids: list[int] = []

    def _scan() -> tuple[bool, str | None]:
        if not (ws / "build-a").exists() and not pids:
            pids.append(hold_marker(ws / "kas" / "sub" / "build"))
        return (False, None)

    monkeypatch.setattr("bakar.commands._cache_reset_guards._bitbake_build_running", _scan)

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    _assert_held(result, ws / "kas" / "sub" / "build", pids[0])
    assert (ws / "build-b").is_dir()
    assert not [c for c in calls if c[0] in ("bash", "pkill", "ssh")]


def test_marker_holder_does_not_stop_a_forced_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hold_marker: Callable[[Path], int]
) -> None:
    ws, calls = _marker_env(tmp_path, monkeypatch)
    hold_marker(ws / "kas" / "build")

    result = runner.invoke(app, ["clean-cache", "--full", "-y", "--force"])

    assert result.exit_code == 0, result.output
    assert not (ws / "build-a").exists()
    assert "bash" in {c[0] for c in calls}


def test_marker_holder_that_is_gone_does_not_stop_the_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A marker and a holder file that no live process has locked are leftovers of a crash."""
    ws, _calls = _marker_env(tmp_path, monkeypatch)
    build = ws / "build-a" / "build"
    host = os.uname().nodename
    (build / ".bakar-lock-host").write_text(host)
    (build / ".bakar-holders").mkdir()
    (build / ".bakar-holders" / f"{os.getppid()}.0badcafe.{host}").touch()

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    assert result.exit_code == 0, result.output
    assert not (ws / "build-a").exists()


def _unlisted_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str | BaseException):
    """A --full run on a host with sccache whose status is *status*; return (sstate, build, calls)."""
    sstate, calls = _full_env(tmp_path, monkeypatch)
    (sstate / "old.zst").write_bytes(b"payload")
    _fake_status(
        monkeypatch,
        status,
        other=lambda cmd, **_k: calls.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0),
    )
    build = tmp_path / "build-one"
    build.mkdir()
    return sstate, build, calls


@pytest.mark.parametrize("options", [("-y",), ()], ids=["yes", "ask"])
def test_full_refuses_when_the_nodes_cannot_be_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: tuple[str, ...]
) -> None:
    """An unknown node list leaves the shared sstate to whoever may be building from it."""
    sstate, build, calls = _unlisted_env(tmp_path, monkeypatch, subprocess.TimeoutExpired("sccache", 15))

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), *options], input="y\n")

    assert result.exit_code == 1, result.output
    out = _flat(result.output)
    assert "couldnotlistthesecondarybuildservers" in out, result.output
    assert "nothingwasremoved" in out and "SECONDARY_NODES" in out and "--force" in out, result.output
    assert "Proceedwiththecoldreset?" not in out
    assert calls == []
    assert (sstate / "old.zst").exists()
    assert build.is_dir()


@pytest.mark.parametrize("options", [("--force", "-y"), ("--force",)], ids=["yes", "ask"])
def test_full_forced_with_an_unknown_node_list_resets_this_host_and_exits_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: tuple[str, ...]
) -> None:
    sstate, build, calls = _unlisted_env(tmp_path, monkeypatch, subprocess.TimeoutExpired("sccache", 15))

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), *options], input="y\n")

    assert result.exit_code == 1, result.output
    out = _flat(result.output)
    assert out.count("couldnotlistthesecondarybuildservers") == 1, result.output
    assert "nonewillbereset" in out
    assert "--force" not in out, "the option that was given must not be offered"
    assert "nosecondarybuildserversdetected" not in out
    assert "finishedwith1leftover(s)" in out
    assert not any(c[:1] == ["ssh"] for c in calls), calls
    assert any(c[:2] == ["bash", "-c"] for c in calls), calls
    assert not (sstate / "old.zst").exists()
    assert not build.exists()


def test_full_with_distribution_disabled_exits_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _sstate, build, calls = _unlisted_env(tmp_path, monkeypatch, '{"Disabled":"disabled"}')

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), "-y"])

    assert result.exit_code == 0, result.output
    assert "reset PC1 only" in result.output
    assert not any(c[:1] == ["ssh"] for c in calls), calls


def test_parse_dist_status_takes_the_brackets_off_an_ipv6_server() -> None:
    status = json.dumps({"SchedulerStatus": [None, {"servers": [{"id": "[fd00::1]:1"}, {"id": "[fd00::2]:1"}]}]})

    assert _parse_dist_status_servers(status, {"fd00::1"}) == ["fd00::2"]


def test_a_build_starting_after_the_last_local_step_skips_the_secondaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A node sees only its own processes, so this host is scanned again before the nodes are reset."""
    monkeypatch.chdir(tmp_path)
    build, calls, _asked = _nodes_env(tmp_path, monkeypatch, {"node-a": (0, _IDLE, "")})
    scans: list[None] = []

    def _started() -> bool:
        scans.append(None)
        return len(scans) == 9

    _scan_finds_a_build_when(monkeypatch, _started)
    verified: list[None] = []
    monkeypatch.setattr("bakar.commands._cache_reset_cluster._verify_distribution", lambda: verified.append(None))

    result = _invoke_full(build, "--yes", answer="y\n")

    assert result.exit_code == 1, result.output
    assert _reset_nodes(calls) == []
    assert verified == [None], "the server was restarted before the build was found"


@pytest.mark.parametrize("root", SCCACHE_DIST_DIRS, ids=lambda p: p.name)
@pytest.mark.parametrize("nested", [False, True], ids=["same", "inside"])
def test_full_refuses_a_download_dir_in_a_server_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root: Path, *, nested: bool
) -> None:
    """The server reset empties these fixed directories, so downloads there would go too."""
    sstate, calls = _guard_env(tmp_path, monkeypatch)
    downloads = root / "downloads" if nested else root
    monkeypatch.setenv("DL_DIR", str(downloads))

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    relation = "inside" if nested else "the directory"
    _assert_refused(result, calls, f"DL_DIR {downloads} is {relation} {root}")
    assert (sstate / "sentinel").exists()


def test_server_reset_command_names_exactly_the_checked_dirs(monkeypatch: pytest.MonkeyPatch) -> None:
    """The refusal check and the command share one list, so neither can cover less than the other."""

    def _paths() -> list[Path]:
        first_step = _reset_dist_server_cmd().split(" && ")[0]
        return [Path(word) for word in first_step.split() if word.startswith("/")]

    assert _paths() == list(SCCACHE_DIST_DIRS)

    moved = (Path("/srv/a"), Path("/srv/b"))
    monkeypatch.setattr("bakar.sccache_cluster.SCCACHE_DIST_DIRS", moved)
    assert _paths() == list(moved)


# ---------------------------------------------------------------------------
# The age prune refuses a setting it cannot place
# ---------------------------------------------------------------------------


def _stale_file(directory: Path) -> Path:
    """Create *directory* with one 60-day-old sstate file."""
    directory.mkdir(parents=True)
    stale = directory / "sstate-old.tar.zst"
    stale.write_text("old")
    then = time.time() - 60 * 86_400
    os.utime(stale, (then, then))
    return stale


@pytest.mark.parametrize("exists", [True, False], ids=["exists", "absent"])
@pytest.mark.parametrize("value", ["cache/sstate", "${TOPDIR}/sstate", "{tmp}/${DISTRO}/sstate"])
@pytest.mark.parametrize("source", ["SSTATE_DIR", "sstate_dir"])
def test_prune_refuses_an_sstate_setting_it_cannot_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, value: str, *, exists: bool
) -> None:
    """The build resolves the setting elsewhere, so a matching directory here is not its cache."""
    monkeypatch.setenv("HOME", str(tmp_path))
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    value = value.replace("{tmp}", str(tmp_path))
    if source == "SSTATE_DIR":
        monkeypatch.setenv("SSTATE_DIR", value)
    else:
        monkeypatch.delenv("SSTATE_DIR", raising=False)
        monkeypatch.setattr("bakar.commands._app._load_user_config_safe", lambda: UserConfig(sstate_dir=value))
    stale = _stale_file(cwd / value) if exists else None

    # The ccache half must not run either.
    evicted: list[object] = []
    ccache = tmp_path / "ccache"
    ccache.mkdir()
    monkeypatch.setattr("bakar.commands.clean_cache.shutil.which", lambda _n: "/usr/bin/ccache")
    monkeypatch.setattr("bakar.commands._cache_prune._ccache_size_kib", lambda _d: 1)
    monkeypatch.setattr("bakar.commands._cache_prune._ccache_evict", lambda *a: evicted.append(a))

    result = runner.invoke(app, ["clean-cache", "--ccache-dir", str(ccache), "--yes"])

    assert result.exit_code == 2, result.output
    assert _flat(f"refusing to prune: cannot tell where {source} {value} points") in _flat(result.output)
    assert "nothingwasremoved" in _flat(result.output)
    assert stale is None or stale.exists()
    assert evicted == []


def test_prune_accepts_a_typed_relative_sstate_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A path typed on the command line is relative to the shell, whatever the setting holds."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SSTATE_DIR", "${TOPDIR}/sstate")
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    stale = _stale_file(cwd / "cache" / "sstate")

    result = runner.invoke(app, ["clean-cache", "--no-ccache", "--sstate-dir", "cache/sstate", "--yes"])

    assert result.exit_code == 0, result.output
    assert not stale.exists()


def test_relative_ccache_setting_refuses_the_full_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Called directly: the refusal only reads, so no reset step can run from this test."""
    monkeypatch.chdir(tmp_path)

    reason = cache_reset_guards._full_reset_refusal(
        sstate=("SSTATE_DIR", tmp_path / "sstate"),
        build=("build directory", []),
        ccache=("ccache_dir", Path("ccache")),
        client_caches=[],
    )

    assert reason is not None
    assert "ccache_dir ccache" in reason


def test_relative_ccache_setting_is_refused_by_the_age_prune(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A relative ``ccache_dir`` would name a directory under wherever the command runs."""
    victim = tmp_path / "ccache" / "keep"
    victim.parent.mkdir()
    victim.write_text("data")
    sstate = tmp_path / "sstate"
    sstate.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SSTATE_DIR", str(sstate))
    monkeypatch.setattr("bakar.commands._app.load_user_config", lambda *_a, **_k: UserConfig(ccache_dir="ccache"))

    result = runner.invoke(app, ["clean-cache", "--yes"])

    assert result.exit_code == 2, result.output
    assert "ccache_dir ccache" in " ".join((result.output + result.stderr).split())
    assert victim.read_text() == "data"


# ---------------------------------------------------------------------------
# Linked build directories, and a start from inside a removed one
# ---------------------------------------------------------------------------


def _linked_build(tmp_path: Path, conf: str | None = "conf/bblayers.conf") -> tuple[Path, Path]:
    """A ``build-a`` link in a workspace and its non-empty target, with *conf* inside when given."""
    ws = _workspace(tmp_path / "ws")
    real = tmp_path / "disk" / "tree"
    (real / "tmp").mkdir(parents=True)
    (real / "tmp" / "obj").write_text("warm")
    if conf is not None:
        (real / conf).parent.mkdir(parents=True)
        (real / conf).write_text("")
    link = ws / "build-a"
    link.symlink_to(real)
    return link, real


@pytest.mark.parametrize("conf", ["conf/bblayers.conf", "build/conf/bblayers.conf"])
@pytest.mark.parametrize("named", [False, True], ids=["found", "flag"])
def test_full_linked_build_dir_is_emptied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, conf: str, *, named: bool
) -> None:
    """The target's content goes and the link stays, whether the directory was named or found."""
    _guard_env(tmp_path, monkeypatch)
    link, real = _linked_build(tmp_path, conf)
    if named:
        options = ["--build-dir", str(link)]
    else:
        options = []
        monkeypatch.chdir(link.parent)

    dry = runner.invoke(app, ["clean-cache", "--full", *options, "--dry-run"])

    assert dry.exit_code == 0, dry.output
    assert _flat(f"empty in place (keep the link): {link} -> {real}") in _flat(dry.output)
    assert (real / "tmp" / "obj").exists()

    result = runner.invoke(app, ["clean-cache", "--full", *options, "-y"])

    assert result.exit_code == 0, result.output
    assert link.is_symlink()
    assert list(real.iterdir()) == []

    again = runner.invoke(app, ["clean-cache", "--full", *options, "--dry-run"])
    rerun = runner.invoke(app, ["clean-cache", "--full", *options, "-y"])

    assert _flat(f"nothing to empty (already empty): {link} -> {real}") in _flat(again.output)
    assert rerun.exit_code == 0, rerun.output
    assert link.is_symlink()
    assert real.is_dir()


def test_full_linked_build_dir_filled_after_the_plan_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A target that was empty in the plan is judged again at its step, and never emptied without a build."""
    _guard_env(tmp_path, monkeypatch)
    link, real = _linked_build(tmp_path, None)
    (real / "tmp" / "obj").unlink()
    (real / "tmp").rmdir()
    monkeypatch.setattr("bakar.hashserv.stop", lambda _key: (real / "file").write_text("keep"))

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(link), "-y"])

    assert result.exit_code == 1, result.output
    assert (real / "file").exists()


@pytest.mark.parametrize("marker", [None, ".git", ".repo", "sources"])
def test_full_linked_build_dir_without_a_build_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marker: str | None
) -> None:
    """A link to something else, a source checkout included, loses nothing and counts as a leftover."""
    _guard_env(tmp_path, monkeypatch)
    link, real = _linked_build(tmp_path, None if marker is None else "build/conf/bblayers.conf")
    if marker is not None:
        (real / marker).mkdir()

    dry = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(link), "--dry-run"])
    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(link), "-y"])

    assert _flat(f"keep (no BitBake configuration there): {link} -> {real}") in _flat(dry.output)
    assert result.exit_code == 1, result.output
    assert _flat(f"kept {link} -> {real}") in _flat(result.output)
    assert "1leftover(s)" in _flat(result.output)
    assert link.is_symlink()
    assert (real / "tmp" / "obj").exists()


@pytest.mark.parametrize("clone", ["poky", "layers/poky"])
def test_full_linked_kas_work_dir_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clone: str) -> None:
    """A kas work directory has ``build/conf`` beside its layer checkouts, which must survive."""
    _guard_env(tmp_path, monkeypatch)
    link, real = _linked_build(tmp_path, "build/conf/bblayers.conf")
    (real / clone / ".git").mkdir(parents=True)

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(link), "-y"])

    assert result.exit_code == 1, result.output
    assert (real / clone / ".git").is_dir()
    assert (real / "tmp" / "obj").exists()


def test_full_dangling_build_dir_link_says_the_target_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _guard_env(tmp_path, monkeypatch)
    link = _workspace(tmp_path / "ws") / "build-gone"
    link.symlink_to(tmp_path / "deleted")

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(link), "-y"])

    assert result.exit_code == 1, result.output
    assert _flat("the target does not exist") in _flat(result.output)


def test_full_link_to_another_build_dir_of_the_reset_is_no_leftover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The target is gone when the link's turn comes, which leaves nothing warm."""
    _guard_env(tmp_path, monkeypatch)
    ws = _workspace(tmp_path / "ws")
    conf = ws / "build-a" / "conf" / "bblayers.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text("")
    link = ws / "build-latest"
    link.symlink_to("build-a")
    monkeypatch.chdir(ws)

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    assert result.exit_code == 0, result.output
    assert link.is_symlink()
    assert not (ws / "build-a").exists()


def test_dangling_linked_build_dir_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A link found in the workspace whose target is gone, an unmounted disk, never passes for complete."""
    _sstate, calls = _guard_env(tmp_path, monkeypatch)
    ws = _workspace(tmp_path / "ws")
    target = tmp_path / "unmounted" / "tree"
    link = ws / "build-x"
    link.symlink_to(target)
    monkeypatch.chdir(ws)

    dry = runner.invoke(app, ["clean-cache", "--full", "--dry-run"])

    assert dry.exit_code == 0, dry.output
    assert _flat(f"keep (no BitBake configuration there): {link} -> {target}") in _flat(dry.output)
    assert calls == []

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    assert result.exit_code == 1, result.output
    assert _flat(f"kept {link} -> {target}: the target does not exist") in _flat(result.output)
    assert "1leftover(s)" in _flat(result.output)
    assert link.readlink() == target
    assert not target.parent.exists()
    # The secondary node gets the link too, and applies its own rule to it.
    assert str(link) in " ".join(next(c for c in calls if c[0] == "ssh"))


@pytest.mark.parametrize(
    "target",
    [
        "{tmp}/elsewhere/build-a",
        "{ws}/gone",
        "{ws}/sub/build-a",
        "build-a/build",
        "build-x",
    ],
    ids=["outside", "other-name", "below", "inside-a-sibling", "loop"],
)
def test_dangling_linked_build_dir_that_is_no_sibling_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    """Only a missing ``build-*`` path directly in the workspace is known to hold nothing."""
    _guard_env(tmp_path, monkeypatch)
    ws = _workspace(tmp_path / "ws")
    link = ws / "build-x"
    link.symlink_to(target.format(tmp=tmp_path, ws=ws))
    monkeypatch.chdir(ws)

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    assert result.exit_code == 1, result.output
    assert _flat(f"kept {link} -> ") in _flat(result.output)
    assert link.is_symlink()


@pytest.mark.parametrize("written", ["build-a", "{ws}/build-a", "build-middle"], ids=["relative", "absolute", "chain"])
def test_link_to_a_removed_sibling_build_dir_is_no_leftover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: str
) -> None:
    """``build-latest -> build-a`` holds nothing once an earlier reset removed ``build-a``."""
    _guard_env(tmp_path, monkeypatch)
    ws = _workspace(tmp_path / "ws")
    conf = ws / "build-a" / "conf" / "bblayers.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text("")
    if written == "build-middle":
        (ws / "build-middle").symlink_to("build-a")
    link = ws / "build-latest"
    link.symlink_to(written.format(ws=ws))
    monkeypatch.chdir(ws)

    first = runner.invoke(app, ["clean-cache", "--full", "-y"])
    second = runner.invoke(app, ["clean-cache", "--full", "-y"])

    assert first.exit_code == 0, first.output
    assert not (ws / "build-a").exists()
    assert second.exit_code == 0, second.output
    assert "leftover" not in second.output
    assert "kept" not in second.output
    assert link.is_symlink()


@pytest.mark.parametrize("sibling", ["build-a", "build-wrynose"], ids=["link-sorts-after", "link-sorts-before"])
@pytest.mark.parametrize("content", [None, "runs"], ids=["empty", "runs-only"])
def test_link_to_a_sibling_this_reset_removes_is_no_leftover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str | None, sibling: str
) -> None:
    """A sibling without a BitBake configuration is still removed, which leaves the link naming nothing."""
    _guard_env(tmp_path, monkeypatch)
    ws = _workspace(tmp_path / "ws")
    build = ws / sibling
    build.mkdir()
    if content is not None:
        (build / content).mkdir()
    link = ws / "build-latest"
    link.symlink_to(sibling)
    monkeypatch.chdir(ws)

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    assert result.exit_code == 0, result.output
    assert not build.exists()
    assert "leftover" not in result.output
    assert link.is_symlink()


def test_link_below_a_sibling_that_sorts_after_it_is_no_leftover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty directory inside a sibling is judged before that sibling goes."""
    _guard_env(tmp_path, monkeypatch)
    ws = _workspace(tmp_path / "ws")
    (ws / "build-wrynose" / "out").mkdir(parents=True)
    link = ws / "build-latest"
    link.symlink_to("build-wrynose/out")
    monkeypatch.chdir(ws)

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    assert result.exit_code == 0, result.output
    assert not (ws / "build-wrynose").exists()
    assert "leftover" not in result.output


def test_build_link_to_a_file_stays_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _guard_env(tmp_path, monkeypatch)
    ws = _workspace(tmp_path / "ws")
    note = tmp_path / "disk" / "note"
    note.parent.mkdir()
    note.write_text("keep")
    link = ws / "build-note"
    link.symlink_to(note)
    monkeypatch.chdir(ws)

    dry = runner.invoke(app, ["clean-cache", "--full", "--dry-run"])
    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    assert "build-note" not in dry.output
    assert result.exit_code == 0, result.output
    assert link.is_symlink()
    assert note.read_text() == "keep"


def test_full_linked_build_dir_holding_another_build_dir_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the emptied target itself leaves the protected set, not the other build directories."""
    _guard_env(tmp_path, monkeypatch)
    link, real = _linked_build(tmp_path)
    (real / "nested").mkdir()
    (link.parent / "build-b").symlink_to(real / "nested")
    monkeypatch.chdir(link.parent)

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    assert result.exit_code == 1, result.output
    assert (real / "tmp" / "obj").exists()


def _run_node_reset(
    tmp_path: Path, dirs: list[Path], *, home: Path | None = None, caches: tuple[Path, ...] = ()
) -> subprocess.CompletedProcess[str]:
    """Really run the node's reset command here, with a harmless server reset, on paths in *tmp_path* only."""
    from bakar.sccache_cluster import _remote_reset_cmd

    root = tmp_path.resolve()
    for path in dirs:
        assert path.is_absolute()
        assert root in path.parent.resolve().parents, f"{path} is outside {root}"
        assert root in path.resolve().parents, f"{path} leads outside {root}"
    home = home or tmp_path / "home"
    home.mkdir(exist_ok=True)
    done = tmp_path / "server-reset"
    out = subprocess.run(
        ["bash", "-c", _remote_reset_cmd(dirs, f"touch {done}", caches=caches)],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
        cwd=tmp_path,
        env=os.environ | {"HOME": str(home)},
    )
    assert done.exists(), "the server reset runs in any case"
    return out


@pytest.mark.parametrize("conf", ["conf/bblayers.conf", "build/conf/bblayers.conf"])
def test_remote_link_to_a_build_is_emptied(tmp_path: Path, conf: str) -> None:
    """The target's content goes, hidden and oddly named files too; what it links to and the link stay."""
    link, real = _linked_build(tmp_path, conf)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    (real / "to-outside").symlink_to(outside)
    (real / ".hidden").write_text("")
    (real / "a b\nc").write_text("")

    out = _run_node_reset(tmp_path, [link])

    assert (out.returncode, out.stderr) == (0, "")
    assert link.is_symlink()
    assert list(real.iterdir()) == []
    assert (outside / "keep").exists()

    again = _run_node_reset(tmp_path, [link])

    assert (again.returncode, again.stderr) == (0, ""), "an empty target is already clean"
    assert link.is_symlink()
    assert real.is_dir()


@pytest.mark.parametrize("marker", [None, ".git", ".repo", "sources"])
def test_remote_link_without_a_build_is_kept(tmp_path: Path, marker: str | None) -> None:
    link, real = _linked_build(tmp_path, None if marker is None else "build/conf/bblayers.conf")
    if marker is not None:
        (real / marker).mkdir()
    plain = link.parent / "build-plain"
    plain.mkdir()

    out = _run_node_reset(tmp_path, [link, plain])

    assert out.returncode == 1
    assert "holds no BitBake configuration" in out.stdout
    assert str(real) in out.stdout
    assert link.is_symlink()
    assert (real / "tmp" / "obj").exists()
    assert not plain.exists(), "the other directories are still removed"


def test_remote_link_rule_agrees_with_this_host(tmp_path: Path) -> None:
    """One table for both sides, so that neither rule can change alone."""
    for number, (link_name, target_name, files) in enumerate(
        (link_name, target_name, files)
        for link_name in ("build-a", "out")
        for target_name in ("build-x", "tree")
        for files in (
            ["file"],
            ["conf/bblayers.conf"],
            ["build/conf/bblayers.conf"],
            ["conf/bblayers.conf", ".git"],
            ["build/conf/bblayers.conf", "sources"],
            ["conf/bblayers.conf/file"],
        )
    ):
        case = tmp_path / str(number)
        real = case / "disk" / target_name
        for name in files:
            (real / name).parent.mkdir(parents=True, exist_ok=True)
            (real / name).write_text("")
        link = case / "ws" / link_name
        link.parent.mkdir()
        link.symlink_to(real)
        emptied = cache_reset_guards._is_emptied_link(link)

        out = _run_node_reset(tmp_path, [link])

        shown = (link_name, target_name, files)
        assert out.returncode == (0 if emptied else 1), shown
        assert (list(real.iterdir()) == []) is emptied, shown
        assert link.is_symlink(), shown


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
@pytest.mark.parametrize("mode", [0o000, 0o300])
def test_remote_link_to_an_unlistable_directory_is_a_leftover(tmp_path: Path, mode: int) -> None:
    """Nothing says that such a target is empty."""
    link, real = _linked_build(tmp_path, None)
    real.chmod(mode)
    try:
        out = _run_node_reset(tmp_path, [link])
    finally:
        real.chmod(0o700)

    assert out.returncode == 1
    assert link.is_symlink()
    assert (real / "tmp" / "obj").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_remote_link_that_cannot_be_emptied_fails(tmp_path: Path) -> None:
    link, real = _linked_build(tmp_path)
    (real / "tmp").chmod(0o500)
    try:
        out = _run_node_reset(tmp_path, [link])
    finally:
        (real / "tmp").chmod(0o700)

    assert out.returncode == 1
    assert (real / "tmp" / "obj").exists()


@pytest.mark.parametrize("link_first", [False, True])
def test_remote_link_to_another_build_dir_of_the_reset_is_no_leftover(tmp_path: Path, *, link_first: bool) -> None:
    ws = _workspace(tmp_path / "ws")
    build = ws / "build-a"
    (build / "conf").mkdir(parents=True)
    (build / "conf" / "bblayers.conf").write_text("")
    link = ws / "build-latest"
    link.symlink_to("build-a")

    out = _run_node_reset(tmp_path, [link, build] if link_first else [build, link])

    assert (out.returncode, out.stderr) == (0, "")
    assert link.is_symlink()
    assert not build.exists()


@pytest.mark.parametrize("link_first", [False, True], ids=["dir-first", "link-first"])
@pytest.mark.parametrize("there", [True, False], ids=["removed-by-this-run", "already-gone"])
def test_remote_link_to_a_removed_sibling_is_no_leftover(tmp_path: Path, *, there: bool, link_first: bool) -> None:
    """``build-latest -> build-a`` holds nothing on a node once ``build-a`` is gone."""
    ws = _workspace(tmp_path / "ws")
    build = ws / "build-a"
    if there:
        build.mkdir()
    link = ws / "build-latest"
    link.symlink_to("build-a")

    out = _run_node_reset(tmp_path, [link, build] if link_first else [build, link])

    assert (out.returncode, out.stderr) == (0, "")
    assert link.is_symlink()
    assert not build.exists()


def test_remote_link_that_dangles_is_a_leftover(tmp_path: Path) -> None:
    """The target may be on a disk that is not mounted, so nothing says that it is clean."""
    link = _workspace(tmp_path / "ws") / "build-a"
    link.symlink_to(tmp_path / "disk" / "gone")

    out = _run_node_reset(tmp_path, [link])

    assert out.returncode == 1
    assert link.is_symlink()


@pytest.mark.parametrize(
    "case", ["home", "above-home", "workspace", "above-link", "other-build", "nxp", "ti", "qcom", "bbsetup"]
)
def test_remote_link_to_a_protected_directory_is_refused(tmp_path: Path, case: str) -> None:
    """The node refuses the targets that ``_refused_wipe_target`` refuses here."""
    link, real = _linked_build(tmp_path)
    dirs, home = [link], None
    if case == "home":
        home = real
    elif case == "above-home":
        home = real / "user"
    elif case == "workspace":
        (real / ".bakar.toml").write_text("")
    elif case == "above-link":
        link = real / "ws" / "build-a"
        link.parent.mkdir()
        link.symlink_to(real)
        dirs = [link]
    elif case == "other-build":
        (real / "nested").mkdir()
        other = link.parent / "build-b"
        other.symlink_to(real / "nested")
        dirs.append(other)
    elif case == "bbsetup":
        for name in ("config/config-upstream.json", "build/init-build-env"):
            (real / name).parent.mkdir(exist_ok=True)
            (real / name).write_text("")
    else:
        (real / case).mkdir()

    out = _run_node_reset(tmp_path, dirs, home=home)

    assert out.returncode == 1
    assert "refusing to empty" in out.stdout
    assert link.is_symlink()
    assert (real / "tmp" / "obj").exists()


@pytest.mark.parametrize("case", ["target", "inside", "via-link", "alias", "written", "missing", "locked"])
def test_remote_link_to_a_tree_holding_a_cache_is_kept(tmp_path: Path, case: str) -> None:
    """The sstate and download directories are judged as written and as they resolve on the node."""
    link, real = _linked_build(tmp_path)
    shared = real / "shared"
    if case not in ("written", "missing"):
        shared.mkdir()
    cache = shared
    if case == "target":
        cache = real
    elif case == "via-link":
        cache = link / "shared"
    elif case == "alias":
        cache = tmp_path / "it's a $HOME alias"
        cache.symlink_to(shared)
    elif case == "written":
        (tmp_path / "elsewhere").mkdir()
        shared.symlink_to(tmp_path / "elsewhere")
    elif case == "missing":
        cache = link / "shared" / "deep"
    elif case == "locked":
        cache = link / "shared"
        shared.chmod(0o000)

    try:
        out = _run_node_reset(tmp_path, [link], caches=(tmp_path / "other", cache))
    finally:
        if case == "locked":
            shared.chmod(0o700)

    assert out.returncode == 1
    assert "refusing to empty" in out.stdout
    assert "sstate or download directory" in out.stdout
    assert link.is_symlink()
    assert (real / "tmp" / "obj").exists()


def test_remote_link_is_emptied_when_the_caches_lie_elsewhere(tmp_path: Path) -> None:
    """A sibling whose name only starts alike is not inside the target."""
    link, real = _linked_build(tmp_path)
    sibling = real.parent / f"{real.name}-shared"
    sibling.mkdir()

    out = _run_node_reset(tmp_path, [link], caches=(sibling, tmp_path / "gone"))

    assert (out.returncode, out.stderr) == (0, "")
    assert list(real.iterdir()) == []
    assert sibling.is_dir()


@pytest.mark.parametrize("source", ["env", "config", "unset"])
def test_remote_link_check_gets_the_caches_in_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    from bakar.sccache_cluster import _remote_reset_cmd

    build, calls, _asked = _nodes_env(tmp_path, monkeypatch, {"node-a": (0, _IDLE, "")})
    env, configured = tmp_path / "dl-env", tmp_path / "dl-config"
    monkeypatch.delenv("DL_DIR", raising=False)
    if source == "env":
        monkeypatch.setenv("DL_DIR", str(env))
    if source != "unset":
        monkeypatch.setattr(
            "bakar.commands._app.load_user_config", lambda *_a, **_k: UserConfig(dl_dir=str(configured))
        )
    caches = [Path(os.environ["SSTATE_DIR"]), *{"env": [env], "config": [configured], "unset": []}[source]]

    result = _invoke_full(build, "-y")

    assert result.exit_code == 0, result.output
    expected = _remote_reset_cmd([build], _reset_dist_server_cmd(), guarded=True, caches=caches)
    assert [c[-1] for c in calls if c[0] == "ssh"] == [expected]


def test_remote_link_message_holds_no_control_character(tmp_path: Path) -> None:
    ws = _workspace(tmp_path / "ws")
    real = tmp_path / "disk" / "x\x1b[31m\nred"
    real.mkdir(parents=True)
    (real / "file").write_text("")
    link = ws / "build-\x1b[2J"
    link.symlink_to(real)

    out = _run_node_reset(tmp_path, [link])

    assert out.returncode == 1
    assert "kept" in out.stdout
    assert "\x1b" not in out.stdout + out.stderr


def test_remote_link_rule_is_in_the_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _guard_env(tmp_path, monkeypatch)
    link, _real = _linked_build(tmp_path)

    dry = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(link), "--dry-run"])

    assert dry.exit_code == 0, dry.output
    assert _flat("a link there is kept and only a build directory behind it is emptied") in _flat(dry.output)


@pytest.mark.parametrize("setting", ["SSTATE_DIR", "DL_DIR"])
@pytest.mark.parametrize("written", ["target", "link"])
def test_full_refuses_a_cache_inside_the_target_of_a_linked_build_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str, written: str
) -> None:
    """The target is emptied, so a cache in it would go too."""
    _sstate, calls = _guard_env(tmp_path, monkeypatch)
    link, real = _linked_build(tmp_path)
    (real / "shared").mkdir()
    (real / "shared" / "keep").write_text("keep")
    value = (real if written == "target" else link) / "shared"
    monkeypatch.setenv(setting, str(value))

    for mode in ("--dry-run", "-y"):
        result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(link), mode])
        _assert_refused(result, calls, f"{setting} {value} is inside {link}")
    assert (real / "shared" / "keep").exists()


@pytest.mark.parametrize("linked", [False, True], ids=["dir", "link"])
def test_full_from_inside_a_build_dir_empties_the_linked_client_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, linked: bool
) -> None:
    """The start directory is gone by then, so the step must not look at it."""
    _guard_env(tmp_path, monkeypatch)
    options: list[str] = []
    if linked:
        link, _real = _linked_build(tmp_path)
        start = link / "tmp"
        options = ["--build-dir", str(link)]
    else:
        start = _workspace(tmp_path / "ws") / "build-a" / "tmp"
        start.mkdir(parents=True)
    cache = tmp_path / "disk" / "sccache"
    cache.mkdir(parents=True)
    (cache / "obj").write_text("warm")
    client = tmp_path / ".cache" / "sccache"
    client.parent.mkdir()
    client.symlink_to(cache)
    monkeypatch.chdir(start)

    result = runner.invoke(app, ["clean-cache", "--full", *options, "-y"])

    assert not start.exists()
    assert "step failed" not in result.output, result.output
    assert result.exit_code == 0, result.output
    assert client.is_symlink()
    assert list(cache.iterdir()) == []


# ---------------------------------------------------------------------------
# The client daemon at any path, and the server config the reset expects
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("command_line", "stopped"),
    [
        ("/usr/bin/sccache", True),
        ("/usr/local/bin/sccache", True),
        ("/home/me/.cargo/bin/sccache", True),
        ("sccache", True),
        ("/usr/bin/sccache gcc -c t.c", False),
        ("/usr/bin/sccache-dist server --config /etc/sccache/server.toml", False),
        ("/usr/bin/vim /usr/bin/sccache", False),
        ("/usr/bin/not-sccache", False),
    ],
)
def test_full_reset_stops_a_bare_daemon_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command_line: str, *, stopped: bool
) -> None:
    """A daemon started from any install path is stopped; a compile or the server is left alone."""
    _sstate, calls = _full_env(tmp_path, monkeypatch)

    result = runner.invoke(app, ["clean-cache", "--full", "-y"])

    assert result.exit_code == 0, result.output
    pattern = next(c[-1] for c in calls if c[0] == "pkill")
    assert (re.search(pattern, command_line) is not None) is stopped, pattern


def test_sccache_dist_doc_server_config_names_the_reset_dirs() -> None:
    """The documented server directories are the ones the reset wipes and recreates."""
    doc = (Path(__file__).parents[1] / "docs" / "sccache-dist.md").read_text()
    toolchains, build = SCCACHE_DIST_DIRS

    assert re.findall(r'^cache_dir = "(.*)"$', doc, re.MULTILINE) == [str(toolchains)]
    assert re.findall(r'^build_dir = "(.*)"$', doc, re.MULTILINE) == [str(build)]
    assert f"sudo mkdir -p {toolchains} {build}/toolchains" in doc


def test_full_reset_prints_no_control_characters_from_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A progress line naming a path drops its control characters and keeps its brackets."""
    _full_env(tmp_path, monkeypatch)
    build = tmp_path / "build-\x1b]0;x\x9b[red]"
    build.mkdir()

    result = runner.invoke(app, ["clean-cache", "--full", "--dry-run", "--build-dir", str(build)])

    assert result.exit_code == 0, result.output
    assert "\x1b" not in result.output, repr(result.output)
    assert "\x9b" not in result.output, repr(result.output)
    progress = _flat(result.output.split("Dry run", 1)[0])
    assert "build-]0;x[red]" in progress, progress


_EVIL = "x\x1b]0;t[red]"


def _record_rmtree(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    descriptions: list[str] = []
    real_rmtree = fsremove.parallel_rmtree

    def _recording(root, description="Removing"):
        descriptions.append(description)
        return real_rmtree(root, description=description)

    monkeypatch.setattr("bakar.fsremove.parallel_rmtree", _recording)
    return descriptions


def test_full_reset_build_dir_description_is_neutralized(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _full_env(tmp_path, monkeypatch)
    build = tmp_path / f"build-{_EVIL}"
    build.mkdir()
    descriptions = _record_rmtree(monkeypatch)

    result = runner.invoke(app, ["clean-cache", "--full", "--build-dir", str(build), "-y"])

    assert result.exit_code == 0, result.output
    assert "Removing build-x]0;t\\[red]/" in descriptions, descriptions


def test_sweep_and_clean_build_dir_descriptions_are_neutralized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The qcom layout names its build directory after the distro.
    cfg = BuildConfig(
        workspace=tmp_path,
        bsp_family="qcom",
        machine="qcs6490-rb3gen2-vision-kit",
        distro=_EVIL,
        image="core-image-minimal",
        manifest="",
        repo_url="",
        repo_branch="scarthgap",
    )
    (cfg.bsp_root / cfg.build_dir_name).mkdir(parents=True)
    (cfg.bsp_root / f".bakar-trash-999999999-{_EVIL}").mkdir()
    descriptions = _record_rmtree(monkeypatch)
    monkeypatch.setattr("bakar.proc_tree.pid_alive", lambda _pid: False)

    _clean_build_dir(cfg, gated=True)

    assert descriptions == [
        "Sweeping .bakar-trash-999999999-x]0;t\\[red]/",
        "Removing build-x]0;t\\[red]/",
    ], descriptions


def test_clean_cache_missing_dir_prints_are_neutralized(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    missing = tmp_path / _EVIL

    result = runner.invoke(app, ["clean-cache", "--sstate-dir", str(missing), "--ccache-dir", str(missing), "-n"])

    assert result.exit_code == 2, result.output
    assert "\x1b" not in result.output, repr(result.output)
    assert _flat(result.output).count("x]0;t[red]") == 2, result.output


def test_clean_cache_found_dir_prints_are_neutralized(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    cache = tmp_path / _EVIL
    cache.mkdir()
    monkeypatch.setattr("bakar.commands.clean_cache.shutil.which", lambda _name: "/usr/bin/ccache")
    monkeypatch.setattr("bakar.commands._cache_prune._ccache_size_kib", lambda _dir: None)

    result = runner.invoke(app, ["clean-cache", "--sstate-dir", str(cache), "--ccache-dir", str(cache), "-n"])

    assert result.exit_code == 0, result.output
    assert "\x1b" not in result.output, repr(result.output)
    assert _flat(result.output).count("x]0;t[red]") == 2, result.output
