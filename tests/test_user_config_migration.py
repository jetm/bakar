"""Unit tests for versioned config-schema forward migration in bakar.user_config."""

from __future__ import annotations

import os
import textwrap
import tomllib
from typing import TYPE_CHECKING, Any

import pytest

from bakar.user_config import (
    CURRENT_CONFIG_VERSION,
    UserConfig,
    _migrate_config,
    load_user_config,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def _write(path: Path, content: str) -> Path:
    path.write_text(textwrap.dedent(content))
    return path


def test_missing_file_is_current_version(tmp_path: Path) -> None:
    cfg = load_user_config(tmp_path / "absent.toml")
    assert cfg == UserConfig()
    assert cfg.config_version == CURRENT_CONFIG_VERSION


def test_legacy_config_without_version_migrates_to_current(tmp_path: Path) -> None:
    config_file = _write(
        tmp_path / "config.toml",
        """\
        [defaults.nxp]
        machine = "imx8mp-var-dart"
        """,
    )

    cfg = load_user_config(config_file)

    assert cfg.nxp_machine == "imx8mp-var-dart"
    assert cfg.config_version == CURRENT_CONFIG_VERSION


def test_legacy_config_migration_persists_version_to_disk(tmp_path: Path) -> None:
    config_file = _write(
        tmp_path / "config.toml",
        """\
        [build]
        dl_dir = "/data/dl"
        """,
    )

    load_user_config(config_file)

    with config_file.open("rb") as f:
        on_disk = tomllib.load(f)
    assert on_disk["config_version"] == CURRENT_CONFIG_VERSION
    # Pre-existing keys survive the rewrite.
    assert on_disk["build"]["dl_dir"] == "/data/dl"


def test_a_dispatch_copy_migrates_in_memory_and_leaves_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host's own, possibly older bakar reads the same file and would refuse a newer version."""
    copy = tmp_path / "dispatch" / "0123456789abcdef"
    (copy / "tools" / "bakar").mkdir(parents=True)
    (copy / "bakar-copy.json").write_text("{}\n")
    monkeypatch.setattr("sys.prefix", str(copy / "tools" / "bakar"))
    config_file = _write(
        tmp_path / "config.toml",
        """\
        [build]
        doctor = false
        """,
    )
    before = config_file.read_bytes()

    cfg = load_user_config(config_file)

    assert cfg.config_version == CURRENT_CONFIG_VERSION
    assert cfg.show_doctor_report is False
    assert config_file.read_bytes() == before


def test_v1_to_v2_migrates_doctor_false_to_show_doctor_report(tmp_path: Path) -> None:
    config_file = _write(
        tmp_path / "config.toml",
        """\
        config_version = 1

        [build]
        doctor = false
        """,
    )

    cfg = load_user_config(config_file)

    assert cfg.show_doctor_report is False
    assert cfg.config_version == CURRENT_CONFIG_VERSION
    with config_file.open("rb") as f:
        on_disk = tomllib.load(f)
    assert on_disk["build"]["show_doctor_report"] is False
    assert "doctor" not in on_disk["build"]


def test_v1_to_v2_drops_doctor_true_without_setting_show_doctor_report(tmp_path: Path) -> None:
    config_file = _write(
        tmp_path / "config.toml",
        """\
        config_version = 1

        [build]
        doctor = true
        """,
    )

    cfg = load_user_config(config_file)

    # doctor=true matched the default-on case; it just drops, leaving show_doctor_report
    # at its True default rather than writing a redundant key.
    assert cfg.show_doctor_report is True
    with config_file.open("rb") as f:
        on_disk = tomllib.load(f)
    assert "doctor" not in on_disk.get("build", {})
    assert "show_doctor_report" not in on_disk.get("build", {})


def test_current_version_loads_unchanged(tmp_path: Path) -> None:
    config_file = _write(
        tmp_path / "config.toml",
        f"""\
        config_version = {CURRENT_CONFIG_VERSION}

        [defaults.ti]
        machine = "am62x-var-som"
        """,
    )
    before = config_file.read_bytes()

    cfg = load_user_config(config_file)

    assert cfg.ti_machine == "am62x-var-som"
    assert cfg.config_version == CURRENT_CONFIG_VERSION
    # An already-current config is not rewritten.
    assert config_file.read_bytes() == before


def test_future_version_raises_naming_version(tmp_path: Path) -> None:
    future = CURRENT_CONFIG_VERSION + 7
    config_file = _write(
        tmp_path / "config.toml",
        f"""\
        config_version = {future}
        """,
    )

    with pytest.raises(ValueError, match=str(future)):
        load_user_config(config_file)


def test_future_version_does_not_rewrite_file(tmp_path: Path) -> None:
    config_file = _write(
        tmp_path / "config.toml",
        f"""\
        config_version = {CURRENT_CONFIG_VERSION + 1}
        """,
    )
    before = config_file.read_bytes()

    with pytest.raises(ValueError):
        load_user_config(config_file)

    assert config_file.read_bytes() == before


def test_non_integer_version_raises(tmp_path: Path) -> None:
    config_file = _write(
        tmp_path / "config.toml",
        """\
        config_version = "1"
        """,
    )

    with pytest.raises(ValueError, match="config_version"):
        load_user_config(config_file)


def test_bool_version_rejected(tmp_path: Path) -> None:
    config_file = _write(
        tmp_path / "config.toml",
        """\
        config_version = true
        """,
    )

    with pytest.raises(ValueError, match="config_version"):
        load_user_config(config_file)


def test_migrate_config_stamps_current_version_from_zero() -> None:
    raw: dict[str, Any] = {"build": {"dl_dir": "/data/dl"}}
    out = _migrate_config(raw, 0)
    assert out["config_version"] == CURRENT_CONFIG_VERSION
    assert out["build"] == {"dl_dir": "/data/dl"}


def test_v3_to_v4_drops_removed_container_keys() -> None:
    raw: dict[str, Any] = {
        "build": {
            "container": True,
            "host_mode": True,
            "kas_container_image": "x/kas:1",
            "container_image": "old/kas:1",
            "dl_dir": "/data/dl",
        },
        "host": {"nofile_soft": 4096, "inotify_instances": 1024},
    }
    out = _migrate_config(raw, 3)
    assert out["config_version"] == 4
    assert out["build"] == {"dl_dir": "/data/dl"}
    assert out["host"] == {"inotify_instances": 1024}


def test_v3_to_v4_no_op_when_keys_absent() -> None:
    raw: dict[str, Any] = {"build": {"dl_dir": "/data/dl"}}
    out = _migrate_config(raw, 3)
    assert out["config_version"] == 4
    assert out["build"] == {"dl_dir": "/data/dl"}


def test_v2_config_container_image_is_dropped() -> None:
    raw: dict[str, Any] = {"build": {"container_image": "custom/kas:4.7"}}
    out = _migrate_config(raw, 2)
    assert out["config_version"] == CURRENT_CONFIG_VERSION
    assert out["build"] == {}


def test_v3_file_with_removed_keys_loads_silently_and_rewrites_once(
    tmp_path: Path, recwarn: pytest.WarningsRecorder, capsys: pytest.CaptureFixture[str]
) -> None:
    config_file = _write(
        tmp_path / "config.toml",
        """\
        config_version = 3

        [build]
        container = true
        host_mode = true
        kas_container_image = "x/kas:1"
        dl_dir = "/data/dl"

        [host]
        nofile_soft = 4096
        """,
    )

    cfg = load_user_config(config_file)

    assert cfg.dl_dir == "/data/dl"
    captured = capsys.readouterr()
    assert captured.err == ""
    assert not recwarn.list
    with config_file.open("rb") as f:
        on_disk = tomllib.load(f)
    assert on_disk["config_version"] == 4
    assert on_disk["build"] == {"dl_dir": "/data/dl"}
    assert "nofile_soft" not in on_disk.get("host", {})

    # Second load: already v4, not rewritten.
    after_first = config_file.read_bytes()
    load_user_config(config_file)
    assert config_file.read_bytes() == after_first


def test_v3_to_v4_drops_removed_preset_keys() -> None:
    raw: dict[str, Any] = {
        "presets": [
            {"name": "p1", "family": "nxp", "container_image": "x/kas:1", "tuning_overlay": "o.yml"},
            {"name": "p2", "family": "ti"},
            "not-a-table",
        ],
    }
    out = _migrate_config(raw, 3)
    assert out["presets"] == [{"name": "p1", "family": "nxp"}, {"name": "p2", "family": "ti"}, "not-a-table"]


def test_v3_file_with_stale_preset_keys_is_cleaned_once(tmp_path: Path, recwarn: pytest.WarningsRecorder) -> None:
    config_file = _write(
        tmp_path / "config.toml",
        """\
        config_version = 3

        [[presets]]
        name = "p1"
        family = "nxp"
        container_image = "x/kas:1"
        tuning_overlay = "o.yml"
        """,
    )

    load_user_config(config_file)

    assert not recwarn.list
    with config_file.open("rb") as f:
        on_disk = tomllib.load(f)
    assert on_disk["config_version"] == 4
    assert on_disk["presets"] == [{"name": "p1", "family": "nxp"}]


def test_v3_file_failing_validation_is_not_rewritten(tmp_path: Path) -> None:
    config_file = _write(tmp_path / "config.toml", 'config_version = 3\nbuild = "x"\n')
    before = config_file.read_bytes()

    with pytest.raises(ValueError, match="must be a table"):
        load_user_config(config_file)

    assert config_file.read_bytes() == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_unwritable_config_directory_warns_and_loads_migrated_data(tmp_path: Path) -> None:
    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    config_file = _write(config_dir / "config.toml", 'config_version = 3\n[build]\ndl_dir = "/data/dl"\n')
    before = config_file.read_bytes()
    config_dir.chmod(0o555)
    try:
        with pytest.warns(UserWarning, match="could not write the migrated config"):
            cfg = load_user_config(config_file)
    finally:
        config_dir.chmod(0o755)

    assert cfg.dl_dir == "/data/dl"
    assert cfg.config_version == CURRENT_CONFIG_VERSION
    assert config_file.read_bytes() == before


def test_symlinked_config_is_migrated_through_the_link(tmp_path: Path) -> None:
    real = _write(tmp_path / "real.toml", 'config_version = 3\n[build]\ndl_dir = "/data/dl"\n')
    link = tmp_path / "config.toml"
    link.symlink_to(real)

    load_user_config(link)

    assert link.is_symlink()
    with real.open("rb") as f:
        assert tomllib.load(f)["config_version"] == CURRENT_CONFIG_VERSION


def test_migrate_config_no_op_at_current_version() -> None:
    raw: dict[str, Any] = {"config_version": CURRENT_CONFIG_VERSION}
    out = _migrate_config(raw, CURRENT_CONFIG_VERSION)
    assert out["config_version"] == CURRENT_CONFIG_VERSION
