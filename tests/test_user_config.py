"""Unit tests for bakar.user_config."""

from __future__ import annotations

import re
import textwrap
from typing import TYPE_CHECKING

import pytest

from bakar.settings_edit import SETTINGS_SCHEMA, set_setting
from bakar.user_config import UserConfig, load_user_config

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def test_missing_file_returns_defaults(tmp_path: Path) -> None:
    result = load_user_config(tmp_path / "nonexistent.toml")
    assert result == UserConfig()
    assert result.nxp_machine is None
    assert result.ti_manifest is None
    assert result.show_doctor_report is True
    assert result.show_hashes is False


def test_user_config_ccache_default_unset() -> None:
    """A bare ``UserConfig()`` leaves ``ccache`` unset (tri-state None)."""
    assert UserConfig().ccache is None


def test_full_file_populates_every_field(tmp_path: Path) -> None:
    toml_content = textwrap.dedent("""\
        [defaults.nxp]
        machine  = "imx8mp-var-dart"
        distro   = "fsl-imx-xwayland"
        image    = "core-image-minimal"
        manifest = "imx-6.6.52-2.2.2.xml"
        repo_url = "https://github.com/varigit/variscite-bsp-platform.git"

        [defaults.ti]
        machine  = "am62x-var-som"
        distro   = "arago"
        image    = "var-thin-image"
        manifest = "processor-sdk-scarthgap.txt"

        [build]
        show_doctor_report = false

        [layers]
        show_hashes = true
    """)
    config_file = tmp_path / "config.toml"
    config_file.write_text(toml_content)

    cfg = load_user_config(config_file)

    assert cfg.nxp_machine == "imx8mp-var-dart"
    assert cfg.nxp_distro == "fsl-imx-xwayland"
    assert cfg.nxp_image == "core-image-minimal"
    assert cfg.nxp_manifest == "imx-6.6.52-2.2.2.xml"
    assert cfg.nxp_repo_url == "https://github.com/varigit/variscite-bsp-platform.git"
    assert cfg.ti_machine == "am62x-var-som"
    assert cfg.ti_distro == "arago"
    assert cfg.ti_image == "var-thin-image"
    assert cfg.ti_manifest == "processor-sdk-scarthgap.txt"
    assert cfg.show_doctor_report is False
    assert cfg.show_hashes is True


def test_partial_file_leaves_unsupplied_fields_at_defaults(tmp_path: Path) -> None:
    toml_content = textwrap.dedent("""\
        [defaults.nxp]
        machine = "imx93-var-som"

        [layers]
        show_hashes = true
    """)
    config_file = tmp_path / "config.toml"
    config_file.write_text(toml_content)

    cfg = load_user_config(config_file)

    assert cfg.nxp_machine == "imx93-var-som"
    assert cfg.show_hashes is True
    # Everything else stays at the dataclass defaults.
    assert cfg.nxp_distro is None
    assert cfg.ti_machine is None
    assert cfg.show_doctor_report is True


def test_unknown_key_in_known_section_is_ignored(tmp_path: Path) -> None:
    toml_content = textwrap.dedent("""\
        [defaults.nxp]
        machine = "imx93-var-som"
        bogus_key = "ignored"

        [build]
        unknown = 42
        show_doctor_report = false
    """)
    config_file = tmp_path / "config.toml"
    config_file.write_text(toml_content)

    with (
        pytest.warns(UserWarning, match=r"unknown key 'bogus_key' in \[defaults\.nxp\]"),
        pytest.warns(UserWarning, match=r"unknown key 'unknown' in \[build\]"),
    ):
        cfg = load_user_config(config_file)

    assert cfg.nxp_machine == "imx93-var-som"
    assert cfg.show_doctor_report is False
    assert not hasattr(cfg, "bogus_key")
    assert not hasattr(cfg, "unknown")


def test_invalid_toml_raises_valueerror_with_path(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text("not valid toml [[[[\n")

    with pytest.raises(ValueError, match=re.escape(str(config_file))):
        load_user_config(config_file)


def test_type_mismatch_raises_valueerror_with_path(tmp_path: Path) -> None:
    toml_content = textwrap.dedent("""\
        [defaults.nxp]
        machine = 123
    """)
    config_file = tmp_path / "config.toml"
    config_file.write_text(toml_content)

    with pytest.raises(ValueError, match=re.escape(str(config_file))):
        load_user_config(config_file)


def test_build_tuning_keys_valid_types(tmp_path: Path) -> None:
    toml_content = textwrap.dedent("""\
        [build]
        dl_dir           = "/data/dl"
        sstate_dir       = "/data/sstate"
        sstate_mirrors   = "file:///mirror/sstate PATH"
        scheduler        = "completion"
        pressure_max_cpu = 60
        pressure_max_io  = 45
        pressure_max_memory = 20
    """)
    config_file = tmp_path / "config.toml"
    config_file.write_text(toml_content)

    cfg = load_user_config(config_file)

    assert cfg.dl_dir == "/data/dl"
    assert isinstance(cfg.dl_dir, str)
    assert cfg.sstate_dir == "/data/sstate"
    assert isinstance(cfg.sstate_dir, str)
    assert cfg.sstate_mirrors == "file:///mirror/sstate PATH"
    assert isinstance(cfg.sstate_mirrors, str)
    assert cfg.scheduler == "completion"
    assert isinstance(cfg.scheduler, str)
    assert cfg.pressure_max_cpu == 60
    assert isinstance(cfg.pressure_max_cpu, int)
    assert cfg.pressure_max_io == 45
    assert isinstance(cfg.pressure_max_io, int)
    assert cfg.pressure_max_memory == 20
    assert isinstance(cfg.pressure_max_memory, int)


def test_build_tuning_keys_absent_yields_none_defaults(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text("[build]\ndoctor = true\n")

    cfg = load_user_config(config_file)

    assert cfg.dl_dir is None
    assert cfg.sstate_dir is None
    assert cfg.sstate_mirrors is None
    assert cfg.scheduler is None
    assert cfg.pressure_max_cpu is None
    assert cfg.pressure_max_io is None
    assert cfg.pressure_max_memory is None


def test_pressure_key_string_value_raises_with_path(tmp_path: Path) -> None:
    toml_content = textwrap.dedent("""\
        [build]
        pressure_max_cpu = "high"
    """)
    config_file = tmp_path / "config.toml"
    config_file.write_text(toml_content)

    with pytest.raises(ValueError, match=re.escape(str(config_file))):
        load_user_config(config_file)


def test_pressure_key_bool_value_raises_with_path(tmp_path: Path) -> None:
    toml_content = textwrap.dedent("""\
        [build]
        pressure_max_cpu = true
    """)
    config_file = tmp_path / "config.toml"
    config_file.write_text(toml_content)

    with pytest.raises(ValueError, match=re.escape(str(config_file))):
        load_user_config(config_file)


def test_set_then_load_pressure_key_round_trip(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"
    set_setting("build.pressure_max_cpu", "55", path=config_file)

    cfg = load_user_config(config_file)

    assert cfg.pressure_max_cpu == 55
    assert isinstance(cfg.pressure_max_cpu, (int, float))


def test_load_user_config_hashserv_default_false(tmp_path: Path) -> None:
    """`hashserv` defaults to False when the `[build]` table omits it."""
    config_file = tmp_path / "config.toml"
    config_file.write_text("[build]\ndoctor = true\n")

    cfg = load_user_config(config_file)

    assert cfg.hashserv is False
    assert isinstance(cfg.hashserv, bool)


def test_load_user_config_hashserv_true_loads(tmp_path: Path) -> None:
    """`[build] hashserv = true` loads as a real boolean True."""
    config_file = tmp_path / "config.toml"
    config_file.write_text("[build]\nhashserv = true\n")

    cfg = load_user_config(config_file)

    assert cfg.hashserv is True
    assert isinstance(cfg.hashserv, bool)


def test_load_user_config_hashserv_type_mismatch_raises(tmp_path: Path) -> None:
    """A non-bool value for `hashserv` raises ValueError mentioning the field."""
    toml_content = textwrap.dedent("""\
        [build]
        hashserv = "yes"
    """)
    config_file = tmp_path / "config.toml"
    config_file.write_text(toml_content)

    with pytest.raises(ValueError, match="hashserv"):
        load_user_config(config_file)


def test_set_setting_build_hashserv_round_trip(tmp_path: Path) -> None:
    """`set_setting('build.hashserv', 'true')` round-trips through load_user_config."""
    config_file = tmp_path / "config.toml"
    set_setting("build.hashserv", "true", path=config_file)

    cfg = load_user_config(config_file)

    assert cfg.hashserv is True
    assert isinstance(cfg.hashserv, bool)


def test_set_setting_build_ccache_shared_round_trip(tmp_path: Path) -> None:
    """`set_setting('build.ccache_shared', 'true')` round-trips as a bool."""
    config_file = tmp_path / "config.toml"
    set_setting("build.ccache_shared", "true", path=config_file)

    cfg = load_user_config(config_file)

    assert cfg.ccache_shared is True
    assert isinstance(cfg.ccache_shared, bool)


def test_set_setting_build_ccache_dir_round_trip(tmp_path: Path) -> None:
    """`set_setting('build.ccache_dir', ...)` round-trips as a string path."""
    config_file = tmp_path / "config.toml"
    set_setting("build.ccache_dir", "/mnt/cache/cc", path=config_file)

    cfg = load_user_config(config_file)

    assert cfg.ccache_dir == "/mnt/cache/cc"


def test_host_defaults_equal_diagnostics_literals() -> None:
    """An unset [host] section yields the exact thresholds diagnostics.py hardcoded."""
    cfg = UserConfig()
    assert cfg.host_inotify_instances == 4096
    assert cfg.host_inotify_watches == 524288
    assert cfg.host_swappiness_max == 20
    assert cfg.host_mem_min_gb == 16.0
    assert isinstance(cfg.host_mem_min_gb, float)


def test_host_table_loads_into_fields(tmp_path: Path) -> None:
    """A top-level [host] table populates the host_* fields with their typed values."""
    toml_content = textwrap.dedent("""\
        [host]
        inotify_instances = 8192
        inotify_watches   = 1048576
        swappiness_max    = 10
        mem_min_gb        = 32.0
    """)
    config_file = tmp_path / "config.toml"
    config_file.write_text(toml_content)

    cfg = load_user_config(config_file)

    assert cfg.host_inotify_instances == 8192
    assert isinstance(cfg.host_inotify_instances, int) and not isinstance(cfg.host_inotify_instances, bool)
    assert cfg.host_inotify_watches == 1048576
    assert cfg.host_swappiness_max == 10
    assert cfg.host_mem_min_gb == 32.0
    assert isinstance(cfg.host_mem_min_gb, float)


def test_host_table_absent_leaves_defaults(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text("[build]\ndoctor = true\n")

    cfg = load_user_config(config_file)

    assert cfg.host_inotify_instances == 4096
    assert cfg.host_mem_min_gb == 16.0


@pytest.mark.parametrize(
    "field",
    ["inotify_instances", "inotify_watches", "swappiness_max"],
)
def test_host_int_field_non_integer_raises_naming_field(tmp_path: Path, field: str) -> None:
    """A non-integer value for an int host field raises ValueError naming the field."""
    config_file = tmp_path / "config.toml"
    config_file.write_text(f"[host]\n{field} = 8.5\n")

    with pytest.raises(ValueError, match=f"host_{field}"):
        load_user_config(config_file)


@pytest.mark.parametrize(
    "field",
    ["inotify_instances", "inotify_watches", "swappiness_max", "mem_min_gb"],
)
def test_host_field_non_positive_raises_naming_field(tmp_path: Path, field: str) -> None:
    """A zero or negative value for any host field raises ValueError naming the field."""
    config_file = tmp_path / "config.toml"
    config_file.write_text(f"[host]\n{field} = 0\n")

    with pytest.raises(ValueError, match=f"host_{field}"):
        load_user_config(config_file)


def test_host_mem_min_gb_non_numeric_raises_naming_field(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text('[host]\nmem_min_gb = "lots"\n')

    with pytest.raises(ValueError, match="host_mem_min_gb"):
        load_user_config(config_file)


@pytest.mark.parametrize(
    "dotted",
    [
        "host.inotify_instances",
        "host.inotify_watches",
        "host.swappiness_max",
        "host.mem_min_gb",
    ],
)
def test_host_keys_present_in_settings_schema(dotted: str) -> None:
    assert dotted in SETTINGS_SCHEMA


@pytest.mark.parametrize(
    "dotted",
    [
        "host.inotify_instances",
        "host.swappiness_max",
        "host.nofile_soft",
    ],
)
def test_set_host_int_key_non_positive_raises(tmp_path: Path, dotted: str) -> None:
    """settings-set rejects a non-positive value for an int host key naming the key."""
    config_file = tmp_path / "config.toml"
    key = dotted.split(".", 1)[1]
    with pytest.raises(ValueError, match=key):
        set_setting(dotted, "0", path=config_file)
    assert not config_file.exists()


def test_set_host_mem_min_gb_round_trip(tmp_path: Path) -> None:
    """settings-set host.mem_min_gb coerces to a float, not a string."""
    config_file = tmp_path / "config.toml"
    set_setting("host.mem_min_gb", "24.0", path=config_file)

    cfg = load_user_config(config_file)

    assert cfg.host_mem_min_gb == 24.0
    assert isinstance(cfg.host_mem_min_gb, float)


def test_set_host_mem_min_gb_non_positive_raises(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"
    with pytest.raises(ValueError, match="mem_min_gb"):
        set_setting("host.mem_min_gb", "0", path=config_file)
    assert not config_file.exists()


# ---------------------------------------------------------------------------
# Per-release buildtools_dirs - keyed by an oe-core release identifier so a
# scarthgap-built toolchain and a wrynose-built one can coexist without one
# silently masking the other.
# ---------------------------------------------------------------------------


def test_buildtools_dirs_accumulate_across_releases(tmp_path: Path) -> None:
    from bakar.settings_edit import set_buildtools_dir_for_release

    config_file = tmp_path / "config.toml"
    assert load_user_config(config_file).buildtools_dirs is None

    set_buildtools_dir_for_release("wrynose-abc123", "/opt/bt/wrynose", config_file)
    assert load_user_config(config_file).buildtools_dirs == {"wrynose-abc123": "/opt/bt/wrynose"}

    # A second release key coexists without clobbering the first.
    set_buildtools_dir_for_release("scarthgap-def456", "/opt/bt/scarthgap", config_file)
    assert load_user_config(config_file).buildtools_dirs == {
        "wrynose-abc123": "/opt/bt/wrynose",
        "scarthgap-def456": "/opt/bt/scarthgap",
    }


def test_load_user_config_parses_buildtools_dirs_table(tmp_path: Path) -> None:
    toml_content = textwrap.dedent("""\
        [build.buildtools_dirs]
        wrynose-abc123 = "/opt/bt/wrynose"
        scarthgap-def456 = "/opt/bt/scarthgap"
    """)
    config_file = tmp_path / "config.toml"
    config_file.write_text(toml_content)

    cfg = load_user_config(config_file)

    assert cfg.buildtools_dirs == {
        "wrynose-abc123": "/opt/bt/wrynose",
        "scarthgap-def456": "/opt/bt/scarthgap",
    }


def test_missing_file_buildtools_dirs_defaults_to_none(tmp_path: Path) -> None:
    result = load_user_config(tmp_path / "nonexistent.toml")
    assert result.buildtools_dirs is None


def test_removed_local_tmpdir_base_key_warns_and_is_ignored(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text('[build]\nlocal_tmpdir_base = "/x"\n')

    with pytest.warns(UserWarning, match=r"unknown key 'local_tmpdir_base' in \[build\]"):
        cfg = load_user_config(config_file)

    assert not hasattr(cfg, "local_tmpdir_base")


def test_capture_graph_defaults_on_and_loads_from_build_table(tmp_path: Path) -> None:
    """``[build] capture_graph`` is registered at all three points in this module.

    Registration is easy to half-finish: a dataclass field with no ``_BUILD_KEYS``
    entry parses to the default forever, and a ``_BUILD_KEYS`` entry with no
    ``_BOOL_FIELDS`` entry accepts a string. Both are asserted below.
    """
    assert UserConfig().capture_graph is True
    assert "build.capture_graph" in SETTINGS_SCHEMA
    assert SETTINGS_SCHEMA["build.capture_graph"].is_bool is True

    path = tmp_path / "config.toml"
    path.write_text("[build]\ncapture_graph = false\n")
    assert load_user_config(path).capture_graph is False


def test_capture_graph_non_boolean_raises_naming_field(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('[build]\ncapture_graph = "no"\n')
    with pytest.raises(ValueError, match="capture_graph"):
        load_user_config(path)


def test_set_setting_build_capture_graph_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    set_setting("build.capture_graph", "false", path)
    assert load_user_config(path).capture_graph is False


def _warnings_for(path: Path) -> list[str]:
    import warnings

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        load_user_config(path)
    return [str(w.message) for w in caught if issubclass(w.category, UserWarning)]


def test_scalar_known_section_raises_naming_file_and_section(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('config_version = 3\nbuild = "x"\n')
    with pytest.raises(ValueError, match=r"config\.toml.*\[build\]"):
        load_user_config(path)


def test_unknown_key_in_known_section_warns_and_loads(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("config_version = 3\n[build]\nrm_work = true\nbogus_key = 1\n")
    msgs = _warnings_for(path)
    assert len(msgs) == 1
    assert "bogus_key" in msgs[0]
    assert "[build]" in msgs[0]
    with pytest.warns(UserWarning, match=r"unknown key 'bogus_key' in \[build\]"):
        assert load_user_config(path).rm_work is True


def test_unknown_key_warning_is_an_error_by_default(user_config_file: Path) -> None:
    user_config_file.write_text("config_version = 3\n[build]\nbogus_key = 1\n")
    with pytest.raises(UserWarning, match="unknown key 'bogus_key'"):
        load_user_config(user_config_file)


def test_unknown_top_level_section_warns_naming_recognized(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("config_version = 3\n[mystery]\nx = 1\n")
    msgs = _warnings_for(path)
    assert len(msgs) == 1
    assert "mystery" in msgs[0]
    assert "workspaces" in msgs[0]


def test_workspaces_dispatch_and_presets_do_not_warn(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        textwrap.dedent(
            """\
            config_version = 3
            [workspaces]
            template = "/ws/{release}"
            [workspaces.releases]
            wrynose = "/ws/wrynose"
            [dispatch]
            worktree_root = "/srv/wt"
            [build.buildtools_dirs]
            wrynose = "/bt"
            [[presets]]
            name = "p"
            """
        )
    )
    assert _warnings_for(path) == []


def test_recognized_only_file_warns_nothing(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        'config_version = 3\n[defaults.nxp]\nmachine = "m"\n[defaults.ti]\nimage = "i"\n'
        "[layers]\nshow_hashes = true\n[host]\ninotify_instances = 5\n"
    )
    assert _warnings_for(path) == []


@pytest.mark.parametrize(
    ("dotted", "raw"),
    [
        ("build.mold_mode", "typo"),
        ("build.pressure_max_cpu", "nan"),
        ("build.pressure_max_io", "inf"),
        ("build.disk_free_threshold_gb", "nan"),
        ("host.mem_min_gb", "inf"),
        ("build.worktree_build_dir", "out/{stem}-{worktree}"),
        ("build.worktree_build_dir", ".."),
        ("build.dl_dir", "downloads"),
        ("build.sstate_dir", "~/sstate"),
        ("build.ccache_dir", "cache/ccache"),
    ],
)
def test_set_unusable_value_is_refused_and_writes_nothing(tmp_path: Path, dotted: str, raw: str) -> None:
    config_file = tmp_path / "config.toml"

    with pytest.raises(ValueError, match=re.escape(dotted.rpartition(".")[2])):
        set_setting(dotted, raw, path=config_file)

    assert not config_file.exists()


@pytest.mark.parametrize(
    "line",
    [
        'mold_mode = "typo"',
        "pressure_max_memory = inf",
        "bb_hashserve = 8686",
        "prserv_host = true",
        'worktree_build_dir = "a/{stem}"',
        'sstate_dir = "sstate"',
    ],
)
def test_load_unusable_value_is_refused(tmp_path: Path, line: str) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text(f"[build]\n{line}\n")

    with pytest.raises(ValueError, match=re.escape(str(config_file))):
        load_user_config(config_file)


@pytest.mark.parametrize(
    ("dotted", "raw"),
    [
        ("build.mold_mode", "baseline-global"),
        ("build.dl_dir", "/srv/downloads"),
        ("build.sstate_dir", "${TOPDIR}/../sstate"),
        ("build.ccache_dir", "~/ccache"),
        ("build.worktree_build_dir", "build-{worktree}"),
        # Empty counts as unset for the build, so it is not an unusable value.
        ("build.dl_dir", ""),
        ("build.mold_mode", ""),
        ("build.worktree_build_dir", ""),
    ],
)
def test_usable_value_is_not_refused_as_unusable_value(tmp_path: Path, dotted: str, raw: str) -> None:
    config_file = tmp_path / "config.toml"

    set_setting(dotted, raw, path=config_file)

    load_user_config(config_file)
