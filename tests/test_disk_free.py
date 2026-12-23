"""Unit tests for bakar.diagnostics.check_disk_free and the threshold config field."""

from __future__ import annotations

import os
import re
import textwrap
from collections import namedtuple
from typing import TYPE_CHECKING, Any

import pytest

from bakar import diagnostics
from bakar.commands.graph import _find_buildhistory_depends_dot
from bakar.config import BuildConfig
from bakar.diagnostics import Severity, Status, check_disk_free
from bakar.report import _parse_buildhistory
from bakar.user_config import load_user_config

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

_Usage = namedtuple("_Usage", "total used free")
_GiB = 1024**3

# Bound at import time so it survives monkeypatching of os.stat (diagnostics.os
# is the same module object as os, so patching one patches both).
_REAL_STAT = os.stat


def _stat_with_dev(dev: int) -> os.stat_result:
    """A stat_result mirroring this test file but with st_dev forced to ``dev``."""
    st = _REAL_STAT(__file__)
    return os.stat_result((*tuple(st)[:2], dev, *tuple(st)[3:]))


def _build_cfg(workspace: Path, **overrides: Any) -> BuildConfig:
    """Minimal NXP BuildConfig rooted at ``workspace`` for disk-free tests."""
    base: dict[str, Any] = {
        "workspace": workspace,
        "bsp_family": "nxp",
        "machine": "imx8mp-var-dart",
        "distro": "fsl-imx-xwayland",
        "image": "core-image-minimal",
        "manifest": "imx-6.6.52-2.2.2.xml",
        "repo_url": "https://example.com/bsp.git",
        "repo_branch": "main",
    }
    base.update(overrides)
    return BuildConfig(**base)


def _patch_disk(monkeypatch: pytest.MonkeyPatch, free_gb: float) -> None:
    """Make every disk_usage call report ``free_gb`` free."""
    monkeypatch.setattr(
        diagnostics.shutil,
        "disk_usage",
        lambda _path: _Usage(total=1000 * _GiB, used=0, free=int(free_gb * _GiB)),
    )


def _patch_stat_distinct(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give each distinct path its own st_dev so no dedup occurs."""
    devs: dict[str, int] = {}

    def fake_stat(path, *args, **kwargs):
        key = str(path)
        devs.setdefault(key, len(devs) + 1)
        return _stat_with_dev(devs[key])

    monkeypatch.setattr(diagnostics.os, "stat", fake_stat)


@pytest.mark.unit
def test_cfg_sstate_sourced_when_env_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """cfg.sstate_dir is measured even when the SSTATE_DIR env var is unset."""
    monkeypatch.delenv("SSTATE_DIR", raising=False)
    monkeypatch.delenv("DL_DIR", raising=False)
    sstate = tmp_path / "sstate"
    sstate.mkdir()

    cfg = _build_cfg(tmp_path, sstate_dir=str(sstate))
    _patch_stat_distinct(monkeypatch)
    _patch_disk(monkeypatch, free_gb=10.0)  # below default 50G threshold

    result = check_disk_free(cfg)

    assert result.status is Status.FAIL
    assert str(sstate) in result.message
    assert "sstate@" in result.message


@pytest.mark.unit
def test_env_sstate_used_when_cfg_field_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """SSTATE_DIR env is the fallback when cfg.sstate_dir is None."""
    env_sstate = tmp_path / "env-sstate"
    env_sstate.mkdir()
    monkeypatch.setenv("SSTATE_DIR", str(env_sstate))
    monkeypatch.delenv("DL_DIR", raising=False)

    cfg = _build_cfg(tmp_path, sstate_dir=None)
    _patch_stat_distinct(monkeypatch)
    _patch_disk(monkeypatch, free_gb=5.0)

    result = check_disk_free(cfg)

    assert result.status is Status.FAIL
    assert str(env_sstate) in result.message


@pytest.mark.unit
@pytest.mark.parametrize(
    ("env_name", "field", "label"),
    [("SSTATE_DIR", "sstate_dir", "sstate"), ("DL_DIR", "dl_dir", "downloads")],
)
def test_exported_cache_dir_wins_over_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_name: str, field: str, label: str
) -> None:
    """A non-empty SSTATE_DIR / DL_DIR is measured instead of the configured directory, as the build uses it."""
    monkeypatch.delenv("SSTATE_DIR", raising=False)
    monkeypatch.delenv("DL_DIR", raising=False)
    configured = tmp_path / "configured"
    configured.mkdir()
    exported = tmp_path / "exported"
    exported.mkdir()
    monkeypatch.setenv(env_name, str(exported))

    cfg = _build_cfg(tmp_path, **{field: str(configured)})
    _patch_stat_distinct(monkeypatch)
    _patch_disk(monkeypatch, free_gb=5.0)

    result = check_disk_free(cfg)

    assert f"{label}@{exported}" in result.message
    assert str(configured) not in result.message


@pytest.mark.unit
@pytest.mark.parametrize(
    ("env_name", "field", "label"),
    [("SSTATE_DIR", "sstate_dir", "sstate"), ("DL_DIR", "dl_dir", "downloads")],
)
def test_empty_exported_cache_dir_falls_back_to_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_name: str, field: str, label: str
) -> None:
    """An exported but empty SSTATE_DIR / DL_DIR leaves the configured directory measured."""
    monkeypatch.delenv("SSTATE_DIR", raising=False)
    monkeypatch.delenv("DL_DIR", raising=False)
    monkeypatch.setenv(env_name, "")
    configured = tmp_path / "configured"
    configured.mkdir()

    cfg = _build_cfg(tmp_path, **{field: str(configured)})
    _patch_stat_distinct(monkeypatch)
    _patch_disk(monkeypatch, free_gb=5.0)

    result = check_disk_free(cfg)

    assert f"{label}@{configured}" in result.message


@pytest.mark.unit
def test_same_device_paths_deduplicated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Workspace and sstate_dir on one device produce a single measurement, not two."""
    monkeypatch.delenv("SSTATE_DIR", raising=False)
    monkeypatch.delenv("DL_DIR", raising=False)
    sstate = tmp_path / "sstate"
    sstate.mkdir()
    cfg = _build_cfg(tmp_path, sstate_dir=str(sstate))

    # Force every path onto the same st_dev so dedup must fire.
    monkeypatch.setattr(diagnostics.os, "stat", lambda *_a, **_k: _stat_with_dev(42))

    calls: list[object] = []

    def counting_usage(path):
        calls.append(path)
        return _Usage(total=1000 * _GiB, used=0, free=5 * _GiB)

    monkeypatch.setattr(diagnostics.shutil, "disk_usage", counting_usage)

    result = check_disk_free(cfg)

    assert len(calls) == 1
    # Only one FAIL entry despite two candidate paths sharing the device.
    assert result.message.count("@") == 1


@pytest.mark.unit
def test_custom_threshold_used_in_comparison(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A 100.0G threshold flags a mount with 60G free that 50G default would pass."""
    monkeypatch.delenv("SSTATE_DIR", raising=False)
    monkeypatch.delenv("DL_DIR", raising=False)
    cfg = _build_cfg(tmp_path, disk_free_threshold_gb=100.0)
    _patch_stat_distinct(monkeypatch)
    _patch_disk(monkeypatch, free_gb=60.0)

    result = check_disk_free(cfg)

    assert result.status is Status.FAIL
    assert result.severity is Severity.BLOCK
    assert "workspace@" in result.message


@pytest.mark.unit
def test_threshold_pass_above_custom_threshold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The custom threshold appears in the PASS message and gates correctly."""
    monkeypatch.delenv("SSTATE_DIR", raising=False)
    monkeypatch.delenv("DL_DIR", raising=False)
    cfg = _build_cfg(tmp_path, disk_free_threshold_gb=30.0)
    _patch_stat_distinct(monkeypatch)
    _patch_disk(monkeypatch, free_gb=40.0)

    result = check_disk_free(cfg)

    assert result.status is Status.PASS
    assert "30G" in result.message


@pytest.mark.unit
def test_threshold_in_message_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """45.0G free under the default 50G threshold names both numbers."""
    monkeypatch.delenv("SSTATE_DIR", raising=False)
    monkeypatch.delenv("DL_DIR", raising=False)
    cfg = _build_cfg(tmp_path)
    _patch_stat_distinct(monkeypatch)
    _patch_disk(monkeypatch, free_gb=45.0)

    result = check_disk_free(cfg)

    assert result.status is Status.FAIL
    assert "45.0G" in result.message
    assert "50G" in result.message


@pytest.mark.unit
def test_threshold_in_message_custom(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A custom 100G threshold is named, not the 50G default."""
    monkeypatch.delenv("SSTATE_DIR", raising=False)
    monkeypatch.delenv("DL_DIR", raising=False)
    cfg = _build_cfg(tmp_path, disk_free_threshold_gb=100)
    _patch_stat_distinct(monkeypatch)
    _patch_disk(monkeypatch, free_gb=80.0)

    result = check_disk_free(cfg)

    assert result.status is Status.FAIL
    assert "80.0G" in result.message
    assert "100G" in result.message
    assert "50G" not in result.message


@pytest.mark.unit
def test_threshold_in_message_keeps_a_fractional_threshold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """50.3G free is below a 50.5G threshold; rounding the threshold to 50G would say otherwise."""
    monkeypatch.delenv("SSTATE_DIR", raising=False)
    monkeypatch.delenv("DL_DIR", raising=False)
    cfg = _build_cfg(tmp_path, disk_free_threshold_gb=50.5)
    _patch_stat_distinct(monkeypatch)
    _patch_disk(monkeypatch, free_gb=50.3)

    result = check_disk_free(cfg)

    assert result.status is Status.FAIL
    assert "50.3G" in result.message
    assert "< 50.5G threshold" in result.message


@pytest.mark.unit
def test_threshold_in_message_pass_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A passing check states the threshold once, as ``>= NG free``, and lists no per-path entries."""
    monkeypatch.delenv("SSTATE_DIR", raising=False)
    monkeypatch.delenv("DL_DIR", raising=False)
    cfg = _build_cfg(tmp_path)
    _patch_stat_distinct(monkeypatch)
    _patch_disk(monkeypatch, free_gb=200.0)

    result = check_disk_free(cfg)

    assert result.status is Status.PASS
    assert result.message == ">= 50G free on each checked mount"


def _check_before_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build: str | None, sstate: str | None, *, linked: bool = False
) -> diagnostics.CheckResult:
    """Check a full sstate and a full build directory, both 1000G, before the build directory is removed.

    ``build`` and ``sstate`` are the ``source fstype`` of their mounts. None for
    ``sstate`` leaves it out of the table; None for ``build`` makes the table unreadable.
    """
    monkeypatch.delenv("DL_DIR", raising=False)
    sstate_dir = tmp_path / "sstate"
    sstate_dir.mkdir()
    monkeypatch.setenv("SSTATE_DIR", str(sstate_dir))
    tree = tmp_path / "build"
    real_tree = tmp_path / "target" if linked else tree
    real_tree.mkdir()
    if linked:
        tree.symlink_to(real_tree)

    rows = [(build, real_tree), (sstate, sstate_dir)]
    table = "".join(
        f"{mount.split()[0]} {path.resolve()} {mount.split()[1]} rw 0 0\n" for mount, path in rows if mount is not None
    )
    real_read_text = type(tmp_path).read_text

    def read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if str(self) != "/proc/mounts":
            return real_read_text(self, *args, **kwargs)
        if build is None:
            raise PermissionError(str(self))
        return table

    monkeypatch.setattr(type(tmp_path), "read_text", read_text)
    _patch_stat_distinct(monkeypatch)
    monkeypatch.setattr(
        diagnostics.shutil,
        "disk_usage",
        lambda path: _Usage(total=1000 * _GiB, used=0, free=1000 * _GiB if path == tmp_path else 0),
    )
    return check_disk_free(_build_cfg(tmp_path), removed_tree=tree)


def test_btrfs_pool_of_the_removed_tree_is_not_judged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Subvolumes have their own st_dev but share the space the removal frees."""
    result = _check_before_removal(tmp_path, monkeypatch, "/dev/sda2 btrfs", "/dev/sda2 btrfs")

    assert result.status is Status.PASS


@pytest.mark.parametrize(
    ("build", "sstate"),
    [
        pytest.param("/dev/sda2 btrfs", "/dev/sdb1 btrfs", id="two-pools-of-equal-size"),
        pytest.param("/dev/sda2 ext4", "/dev/sda2 ext4", id="not-btrfs"),
        pytest.param("/dev/sda2 btrfs", "/dev/sda2 ext4", id="one-btrfs"),
        pytest.param("/dev/sda2 btrfs", None, id="sstate-not-in-table"),
        pytest.param(None, None, id="table-unreadable"),
    ],
)
def test_other_full_mount_is_judged_before_a_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build: str | None, sstate: str | None
) -> None:
    result = _check_before_removal(tmp_path, monkeypatch, build, sstate)

    assert (result.status, result.severity) == (Status.FAIL, Severity.BLOCK)
    assert "sstate@" in result.message


def test_linked_removed_tree_frees_nothing_on_its_btrfs_pool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _check_before_removal(tmp_path, monkeypatch, "/dev/sda2 btrfs", "/dev/sda2 btrfs", linked=True)

    assert result.status is Status.FAIL
    assert "sstate@" in result.message


@pytest.mark.unit
def test_user_config_rejects_zero_threshold(tmp_path: Path) -> None:
    """load_user_config raises ValueError when disk_free_threshold_gb = 0."""
    toml_content = textwrap.dedent("""\
        [build]
        disk_free_threshold_gb = 0
    """)
    config_file = tmp_path / "config.toml"
    config_file.write_text(toml_content)

    with pytest.raises(ValueError, match=re.escape(str(config_file))):
        load_user_config(config_file)


def _qcom_cfg(workspace: Path, **overrides: Any) -> BuildConfig:
    return _build_cfg(workspace, bsp_family="qcom", distro="qcom-wayland", machine="qcs6490", **overrides)


def _seed_build_dirs(cfg: BuildConfig, relative: str, text: str) -> None:
    """Write ``text`` to ``relative`` under the configured build directory only."""
    target = cfg.bsp_root / cfg.build_dir_name / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)


def test_qcom_disk_check_measures_qcom_directory_when_no_cache_dir_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A qcom/ mounted on its own full disk is judged, not the roomy workspace above it."""
    monkeypatch.delenv("SSTATE_DIR", raising=False)
    monkeypatch.delenv("DL_DIR", raising=False)
    cfg = _qcom_cfg(tmp_path)
    cfg.bsp_root.mkdir()
    _patch_stat_distinct(monkeypatch)
    monkeypatch.setattr(
        diagnostics.shutil,
        "disk_usage",
        lambda path: _Usage(total=1000 * _GiB, used=0, free=1000 * _GiB if path == tmp_path else 0),
    )

    result = check_disk_free(cfg)

    assert result.status is Status.FAIL
    assert f"@{cfg.bsp_root} " in result.message


def test_qcom_disk_check_measures_the_workspace_before_the_first_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SSTATE_DIR", raising=False)
    monkeypatch.delenv("DL_DIR", raising=False)
    _patch_disk(monkeypatch, free_gb=1.0)

    result = check_disk_free(_qcom_cfg(tmp_path))

    assert result.status is Status.FAIL
    assert f"@{tmp_path} " in result.message


def test_qcom_thread_count_reads_the_distro_build_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _qcom_cfg(tmp_path)
    _seed_build_dirs(cfg, "conf/local.conf", 'BB_NUMBER_THREADS = "3"\n')

    result = diagnostics.check_nproc(cfg)

    assert "3 (local.conf override) bitbake tasks" in result.message


def test_qcom_hash_leak_scans_the_distro_build_directory(tmp_path: Path) -> None:
    cfg = _qcom_cfg(tmp_path)
    _seed_build_dirs(cfg, "conf/local.conf", 'FOO = "bar"\n')
    _seed_build_dirs(cfg, "conf/extra.inc", 'DATETIME = "20260101"\n')

    result = diagnostics.check_sstate_hash_leak(cfg)

    assert result.status is Status.FAIL
    assert "DATETIME" in result.message


def test_qcom_report_parses_buildhistory_of_the_distro_build_directory(tmp_path: Path) -> None:
    cfg = _qcom_cfg(tmp_path)
    _seed_build_dirs(cfg, "buildhistory/metadata-revs", "meta = scarthgap:abc123\n")

    assert _parse_buildhistory(cfg) is not None


def test_qcom_graph_finds_buildhistory_of_the_distro_build_directory(tmp_path: Path) -> None:
    cfg = _qcom_cfg(tmp_path)
    _seed_build_dirs(cfg, "buildhistory/images/depends.dot", "digraph depends {}\n")

    found = _find_buildhistory_depends_dot(cfg)

    assert found == cfg.bsp_root / "build-qcom-wayland" / "buildhistory" / "images" / "depends.dot"
