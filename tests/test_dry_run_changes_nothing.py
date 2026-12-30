"""``bakar build --dry-run`` runs no sync or setup step and leaves the workspace and caches unchanged.

The commands run for real up to the process boundary: a fake ``repo``, ``kas``
and ``bash`` on ``PATH`` record every call. Only the host-dependent pre-flight
checks are left out; the ones that write to disk stay in.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
from typing import TYPE_CHECKING, Any

import pytest

import bakar.commands._app as _state
from bakar import diagnostics, mounts
from bakar.cli import app
from bakar.diagnostics import Severity, Status
from bakar.preset_config import PresetEntry
from bakar.steps import kas_lock
from bakar.user_config import UserConfig

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from typer.testing import CliRunner

pytestmark = pytest.mark.unit

_NXP = "imx-6.6.52-2.2.2.xml"
_TI = "processor-sdk-scarthgap-chromium-11.00.09.04-config_var01.txt"
_QCOM = "qcom-6.6.119-QLI.1.8-Ver.1.1_qim-product-sdk-2.3.1.xml"
_FAMILIES = {"nxp": _NXP, "ti": _TI, "qcom": _QCOM}
_BUILD_DIR = {"nxp": "nxp/build", "ti": "ti/build", "qcom": "qcom/build-qcom-wayland"}

_WRITING_CHECKS = (
    diagnostics.check_bitbake_locks,
    diagnostics.check_kas_yaml_syntax,
    diagnostics.check_shared_cache_mounts,
    diagnostics.check_uninative_dldir_links,
    diagnostics.check_uninative_cluster_consistency,
    diagnostics.check_dl_mirror_links,
)


def _tree(root: Path) -> dict[str, tuple[int, int, str]]:
    """Every entry below ``root`` with its mode, mtime and content."""
    entries: dict[str, tuple[int, int, str]] = {}
    for path in [root, *sorted(root.rglob("*"))]:
        info = path.lstat()
        content = ""
        if path.is_symlink():
            content = str(path.readlink())
        elif path.is_file():
            content = path.read_bytes().hex()
        entries[str(path.relative_to(root))] = (info.st_mode, info.st_mtime_ns, content)
    return entries


@pytest.fixture
def tool_calls(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Callable[[], list[str]]:
    """Fake ``repo``, ``kas`` and ``bash`` on ``PATH``; returns a reader of the recorded calls."""
    bin_dir = tmp_path_factory.mktemp("bin")
    record = tmp_path_factory.mktemp("calls") / "calls.txt"
    for tool in ("repo", "kas", "bash"):
        script = bin_dir / tool
        script.write_text(f'#!/bin/sh\necho "{tool} $*" >> "{record}"\n')
        script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return lambda: record.read_text().splitlines() if record.exists() else []


@pytest.fixture
def ws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool_calls: Callable[[], list[str]]) -> Path:
    """A workspace whose families all need a sync, on a confirmed-local filesystem."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".bakar.toml").write_text("")
    for family in _FAMILIES:
        build = ws / _BUILD_DIR[family]
        (build / "conf").mkdir(parents=True)
        (build / "conf" / "local.conf").write_text('DL_DIR = "/x"\n')
    configs = ws / "ti" / "oe-layertool" / "configs" / "variscite"
    configs.mkdir(parents=True)
    (configs / _TI).write_text("")
    (ws / "ti" / "oe-layertool" / "oe-layertool-setup.sh").write_text("")
    monkeypatch.chdir(ws)
    monkeypatch.setattr(mounts, "is_path_on_nfs", lambda _path: False)
    monkeypatch.setattr(diagnostics, "SHARED_CHECKS", ())
    monkeypatch.setattr(_state, "_load_user_config_safe", lambda: UserConfig(hashserv=False))
    return ws


@pytest.fixture
def no_extras(monkeypatch: pytest.MonkeyPatch) -> None:
    """Leave out the family checks, which need the real host."""
    real = diagnostics.run_all
    monkeypatch.setattr("bakar.commands._doctor_gate.run_all", lambda cfg, _bsp=None, **kw: real(cfg, None, **kw))


def _plant_stale_locks(build: Path) -> None:
    (build / "bitbake.lock").write_text("999999999\n")
    (build / "bitbake.sock").write_text("")


@pytest.mark.usefixtures("no_extras")
@pytest.mark.parametrize("family", list(_FAMILIES))
def test_manifest_dry_run_runs_no_tool_and_changes_no_file(
    runner: CliRunner, ws: Path, tool_calls: Callable[[], list[str]], monkeypatch: pytest.MonkeyPatch, family: str
) -> None:
    monkeypatch.setattr(diagnostics, "SHARED_CHECKS", (diagnostics.check_bitbake_locks,))
    _plant_stale_locks(ws / _BUILD_DIR[family])
    before = _tree(ws)

    result = runner.invoke(app, ["build", "-f", _FAMILIES[family], "--dry-run"])

    assert result.exit_code == 0, result.output
    assert tool_calls() == []
    assert _tree(ws) == before
    step = "ti_layertool" if family == "ti" else "repo_sync"
    assert f"{step} (dry run, would run:)" in result.output
    assert ("oe-layertool-setup.sh" if family == "ti" else "repo sync -j") in result.output
    assert "setup_env (dry run, would " in result.output
    assert "build succeeded" not in result.output


@pytest.mark.usefixtures("no_extras")
def test_dry_run_masks_the_repo_url(runner: CliRunner, ws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BAKAR_REPO_URL", "https://user:hunter2@git.example/m.git")

    result = runner.invoke(app, ["build", "-f", _NXP, "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "repo init -u https://***@git.example/m.git" in result.output
    assert "hunter2" not in result.output


@pytest.mark.usefixtures("no_extras")
@pytest.mark.parametrize("family", list(_FAMILIES))
def test_dry_run_with_skip_sync_claims_no_sync(
    runner: CliRunner, ws: Path, tool_calls: Callable[[], list[str]], family: str
) -> None:
    result = runner.invoke(app, ["build", "-f", _FAMILIES[family], "--dry-run", "--skip-sync"])

    assert result.exit_code == 0, result.output
    assert tool_calls() == []
    assert "user skipped" in result.output
    assert "repo sync" not in result.output
    assert "oe-layertool-setup.sh" not in result.output


@pytest.mark.usefixtures("no_extras")
def test_dry_run_creates_no_build_directory(runner: CliRunner, ws: Path) -> None:
    shutil.rmtree(ws / "nxp")
    before = _tree(ws)

    result = runner.invoke(app, ["build", "-f", _NXP, "--dry-run"])

    assert result.exit_code == 0, result.output
    assert _tree(ws) == before


@pytest.mark.usefixtures("no_extras")
def test_multi_release_dry_run_runs_no_tool_and_changes_no_file(
    runner: CliRunner, ws: Path, tool_calls: Callable[[], list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    preset = PresetEntry(
        name="two",
        family="nxp",
        manifests=[_NXP, "imx-6.12.49-2.2.0.xml"],
        branches=["scarthgap", "walnascar"],
    )
    monkeypatch.setattr(_state, "_load_presets_safe", lambda: None)
    monkeypatch.setattr(_state, "_PRESETS", [preset])
    before = _tree(ws)

    result = runner.invoke(app, ["build", "--preset", "two", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert tool_calls() == []
    assert _tree(ws) == before
    assert result.output.count("repo_sync (dry run, would run:)") == 2


@pytest.mark.usefixtures("no_extras")
def test_dry_run_of_a_synced_workspace_says_so(
    runner: CliRunner, ws: Path, tool_calls: Callable[[], list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    poky = ws / "ti" / "sources" / "oe-core"
    poky.mkdir(parents=True)
    (poky / "oe-init-build-env").write_text("")
    (ws / "ti" / "build" / "conf" / "bblayers.conf").write_text("")

    result = runner.invoke(app, ["build", "-f", _TI, "--dry-run"])

    assert result.exit_code == 0, result.output
    assert tool_calls() == []
    assert "ti_layertool (already synced)" in result.output
    assert "setup_env (bblayers.conf present)" in result.output


@pytest.mark.usefixtures("no_extras")
def test_real_build_still_syncs(runner: CliRunner, ws: Path, tool_calls: Callable[[], list[str]]) -> None:
    """The fakes stand where the real tools do: without ``--dry-run`` they are reached."""
    runner.invoke(app, ["build", "-f", _NXP])

    assert any(call.startswith("repo sync") for call in tool_calls())
    assert (ws / "nxp" / "build" / "runs").is_dir()


@pytest.fixture
def cluster_caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Shared sstate, download and ccache directories that every writing check would touch."""
    paths = {name: tmp_path / name for name in ("sstate", "dl", "ccache", "mirror")}
    for path in paths.values():
        path.mkdir()
    entry = paths["dl"] / "uninative" / "abc"
    entry.mkdir(parents=True)
    (entry / "u.tar.xz").symlink_to(tmp_path / "gone")
    (entry / "u.tar.xz.done").write_text("")
    fragment = tmp_path / "yocto-uninative.inc"
    fragment.write_text(
        'UNINATIVE_MAXGLIBCVERSION = "2.43"\nUNINATIVE_VERSION = "5.1"\n'
        'UNINATIVE_URL = "file:///mirror/"\n'
        f'UNINATIVE_CHECKSUM[aarch64] = "{"a" * 64}"\nUNINATIVE_CHECKSUM[x86_64] = "{"b" * 64}"\n'
    )
    monkeypatch.setattr(diagnostics, "_host_is_arch_like", lambda: True)
    monkeypatch.setattr(diagnostics, "_UNINATIVE_FRAGMENT", fragment)
    monkeypatch.setattr(
        diagnostics, "_mount_entry_in", lambda *_a: ("server:/x", str(tmp_path), "nfs4", "rw,hard,vers=4.2")
    )
    monkeypatch.setenv("SSTATE_DIR", str(paths["sstate"]))
    monkeypatch.setenv("DL_DIR", str(paths["dl"]))
    return paths


@pytest.mark.usefixtures("no_extras")
@pytest.mark.parametrize("cluster", [False, True])
def test_dry_run_gate_writes_nothing_to_the_caches(
    runner: CliRunner, ws: Path, cluster_caches: dict[str, Path], monkeypatch: pytest.MonkeyPatch, cluster: bool
) -> None:
    config = UserConfig(hashserv=False, cluster=cluster, uninative=True, ccache=False)
    monkeypatch.setattr(_state, "_load_user_config_safe", lambda: config)
    monkeypatch.setattr(diagnostics, "SHARED_CHECKS", _WRITING_CHECKS)
    _plant_stale_locks(ws / "nxp" / "build")
    before = {name: _tree(path) for name, path in cluster_caches.items()} | {"ws": _tree(ws)}

    result = runner.invoke(app, ["build", "-f", _NXP, "--dry-run"])

    # The dangling link of a shared cache blocks in cluster mode, as in a real build.
    assert result.exit_code == (2 if cluster else 0), result.output
    assert "uninative-dldir-links" in result.output
    after = {name: _tree(path) for name, path in cluster_caches.items()} | {"ws": _tree(ws)}
    assert after == before


def _cfg(ws: Path, **config: Any) -> Any:
    from bakar.config import ResolveRequest
    from bakar.config_resolve import resolve

    return resolve(ResolveRequest(workspace=ws, bsp_family="nxp", user_config=UserConfig(**config)))


def _run(cfg: Any, check: Any, monkeypatch: pytest.MonkeyPatch, *, read_only: bool) -> diagnostics.CheckResult:
    monkeypatch.setattr(diagnostics, "SHARED_CHECKS", (check,))
    (result,) = diagnostics.run_all(cfg, None, read_only=read_only)
    return result


def test_read_only_mount_check_says_write_access_was_not_tested(
    ws: Path, cluster_caches: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(ws, cluster=True, ccache=False)
    before = _tree(cluster_caches["sstate"])

    result = _run(cfg, diagnostics.check_shared_cache_mounts, monkeypatch, read_only=True)

    assert (result.status, result.severity) == (Status.PASS, Severity.BLOCK), result.message
    assert "write access not tested" in result.message
    assert _tree(cluster_caches["sstate"]) == before
    _run(cfg, diagnostics.check_shared_cache_mounts, monkeypatch, read_only=False)
    assert _tree(cluster_caches["sstate"]) != before


def test_read_only_mount_check_still_blocks_on_a_missing_directory(
    ws: Path, cluster_caches: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster_caches["sstate"].rmdir()

    cfg = _cfg(ws, cluster=True, ccache=False)
    result = diagnostics.check_shared_cache_mounts(cfg, read_only=True)

    assert (result.status, result.severity) == (Status.FAIL, Severity.BLOCK)
    assert "is missing" in result.message


def test_read_only_ceiling_check_compares_without_publishing(
    ws: Path, cluster_caches: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(ws, cluster=True, uninative=True, ccache=False)
    root = diagnostics._uninative_ceiling_root(cfg)
    assert root is not None
    root.mkdir()
    (root / "peer.json").write_text(json.dumps({"node": "peer", "ceiling": "2.40"}))

    result = _run(cfg, diagnostics.check_uninative_cluster_consistency, monkeypatch, read_only=True)

    assert (result.status, result.severity) == (Status.FAIL, Severity.BLOCK), result.message
    assert "peer reports 2.40" in result.message
    assert [p.name for p in root.iterdir()] == ["peer.json"]


def test_read_only_keeps_the_disk_check_strict(ws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A dry run removes no tree, so the disk check must not be told that one goes."""
    seen: list[Any] = []

    def disk(_cfg: Any, *, removed_tree: Path | None = None) -> diagnostics.CheckResult:
        seen.append(removed_tree)
        return diagnostics.CheckResult(name="disk-free", severity=Severity.BLOCK, status=Status.PASS, message="")

    monkeypatch.setattr(diagnostics, "check_disk_free", disk)
    _run(_cfg(ws), disk, monkeypatch, read_only=True)

    assert seen == [None]


def test_read_only_lock_check_leaves_stale_files(ws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    build = ws / "nxp" / "build"
    _plant_stale_locks(build)
    before = _tree(build)

    result = _run(_cfg(ws), diagnostics.check_bitbake_locks, monkeypatch, read_only=True)

    assert result.status is Status.PASS
    assert _tree(build) == before


@pytest.mark.parametrize("held_by", ["local", "peer", "unattributable"])
def test_read_only_lock_check_still_blocks_on_a_held_lock(
    ws: Path, monkeypatch: pytest.MonkeyPatch, held_by: str
) -> None:
    build = ws / "nxp" / "build"
    _plant_stale_locks(build)
    if held_by == "local":
        (build / "bitbake.lock").write_text("4242\n")
        monkeypatch.setattr(kas_lock, "_lock_pid_is_live_bitbake", lambda _pid: True)
        monkeypatch.setattr(kas_lock, "_lock_holder_has_activity", lambda _build: True)
    elif held_by == "peer":
        (build / ".bakar-lock-host").write_text(f"not-{socket.gethostname()}\n")
    else:
        monkeypatch.setattr(mounts, "is_path_on_nfs", lambda _path: True)
    before = _tree(build)

    result = _run(_cfg(ws), diagnostics.check_bitbake_locks, monkeypatch, read_only=True)

    assert (result.status, result.severity) == (Status.FAIL, Severity.BLOCK), result.message
    assert _tree(build) == before


@pytest.mark.usefixtures("no_extras")
def test_kas_file_dry_run_lets_kas_check_out_nothing(
    runner: CliRunner, ws: Path, tool_calls: Callable[[], list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain ``kas dump`` clones and checks out the repositories the file names."""
    monkeypatch.setattr(diagnostics, "SHARED_CHECKS", (diagnostics.check_kas_yaml_syntax,))
    kas_yaml = ws / "my.yml"
    kas_yaml.write_text("header:\n  version: 14\nmachine: qemux86-64\n")
    before = _tree(ws)

    result = runner.invoke(app, ["build", str(kas_yaml), "--dry-run"])

    assert result.exit_code == 0, result.output
    (dump,) = tool_calls()
    for step in ("repo_setup_loop", "finish_setup_repos", "repos_checkout"):
        assert f"--skip {step}" in dump
    assert _tree(ws) == before


@pytest.mark.skipif(shutil.which("kas") is None, reason="needs kas")
def test_read_only_kas_check_clones_nothing_with_the_real_kas(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    origin = tmp_path / "origin"
    subprocess.run(["git", "init", "-q", "-b", "main", str(origin)], check=True)
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "-C", str(origin), *identity, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    ws = tmp_path / "ws"
    ws.mkdir()
    kas_yaml = ws / "my.yml"
    kas_yaml.write_text(
        "header:\n  version: 14\nmachine: qemux86-64\n"
        f"repos:\n  other:\n    url: file://{origin}\n    branch: main\n    path: other\n"
    )
    from dataclasses import replace

    cfg = replace(_cfg(ws), bsp_family="generic", kas_yaml_override=kas_yaml)

    result = diagnostics.check_kas_yaml_syntax(cfg, read_only=True)

    assert result.status is Status.PASS, result.message
    assert not (ws / "other").exists()
    kas_yaml.write_text("header:\n  version: 14\nbogus: 1\n")
    assert diagnostics.check_kas_yaml_syntax(cfg, read_only=True).status is Status.FAIL
