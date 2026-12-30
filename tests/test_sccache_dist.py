"""Tests for sccache-dist distributed-compile support.

Task 1.1 covers config plumbing in ``bakar.user_config``: the ``sccache_dist``
bool and ``sccache_scheduler_url`` string keys parse from ``[build]``, default
to their unset values, and a non-bool ``sccache_dist`` raises a typed error
naming the field. The ``config`` keyword groups these tests for the task's
verify command.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import sys
import textwrap
import types
from typing import TYPE_CHECKING, Any

import pytest

from bakar.settings_edit import SETTINGS_SCHEMA
from bakar.user_config import (
    _BUILD_KEYS,
    UserConfig,
    load_user_config,
)
from bakar.user_config_validate import _BOOL_FIELDS, _STR_FIELDS

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


@pytest.mark.unit
def test_config_sccache_fields_default_unset() -> None:
    """An all-defaults UserConfig has sccache disabled and no scheduler URL."""
    cfg = UserConfig()
    assert cfg.sccache_dist is False
    assert isinstance(cfg.sccache_dist, bool)
    assert cfg.sccache_scheduler_url is None


@pytest.mark.unit
def test_config_sccache_fields_absent_yield_defaults(tmp_path: Path) -> None:
    """A [build] table omitting both keys leaves the defaults in place."""
    config_file = tmp_path / "config.toml"
    config_file.write_text("[build]\ndoctor = true\n")

    cfg = load_user_config(config_file)

    assert cfg.sccache_dist is False
    assert cfg.sccache_scheduler_url is None


@pytest.mark.unit
def test_config_sccache_dist_true_loads_as_bool(tmp_path: Path) -> None:
    """`[build] sccache_dist = true` loads as a real boolean True."""
    config_file = tmp_path / "config.toml"
    config_file.write_text("[build]\nsccache_dist = true\n")

    cfg = load_user_config(config_file)

    assert cfg.sccache_dist is True
    assert isinstance(cfg.sccache_dist, bool)


@pytest.mark.unit
def test_config_sccache_scheduler_url_loads_as_str(tmp_path: Path) -> None:
    """A valid scheduler URL parses to a non-None string (falsifier guard)."""
    config_file = tmp_path / "config.toml"
    config_file.write_text('[build]\nsccache_dist = true\nsccache_scheduler_url = "http://localhost:10600"\n')

    cfg = load_user_config(config_file)

    assert cfg.sccache_scheduler_url == "http://localhost:10600"
    assert isinstance(cfg.sccache_scheduler_url, str)


@pytest.mark.unit
def test_config_sccache_dist_non_bool_raises_naming_field(tmp_path: Path) -> None:
    """A non-bool value for `sccache_dist` raises ValueError naming the field."""
    toml_content = textwrap.dedent("""\
        [build]
        sccache_dist = "yes"
    """)
    config_file = tmp_path / "config.toml"
    config_file.write_text(toml_content)

    with pytest.raises(ValueError, match="sccache_dist"):
        load_user_config(config_file)


@pytest.mark.unit
def test_config_sccache_scheduler_url_non_str_raises_naming_field(tmp_path: Path) -> None:
    """A non-string value for `sccache_scheduler_url` raises naming the field."""
    config_file = tmp_path / "config.toml"
    config_file.write_text("[build]\nsccache_scheduler_url = 10600\n")

    with pytest.raises(ValueError, match="sccache_scheduler_url"):
        load_user_config(config_file)


@pytest.mark.unit
def test_config_sccache_fields_registered_in_type_sets() -> None:
    """The two fields belong to the correct type registries and the build map."""
    assert "sccache_dist" in _BOOL_FIELDS
    assert "sccache_scheduler_url" in _STR_FIELDS
    assert _BUILD_KEYS["sccache_dist"] == "sccache_dist"
    assert _BUILD_KEYS["sccache_scheduler_url"] == "sccache_scheduler_url"


@pytest.mark.unit
def test_config_sccache_keys_present_in_settings_schema() -> None:
    """Both dotted keys are recognized by the settings schema."""
    assert "build.sccache_dist" in SETTINGS_SCHEMA
    assert "build.sccache_scheduler_url" in SETTINGS_SCHEMA
    assert SETTINGS_SCHEMA["build.sccache_dist"].is_bool is True
    assert SETTINGS_SCHEMA["build.sccache_scheduler_url"].is_bool is False


# ---------------------------------------------------------------------------
# Task 1.2: BuildConfig fields, resolution, use_sccache_dist property, and
# the --sccache-dist / --sccache-scheduler CLI options. The ``resolve``
# keyword groups these tests for the task's verify command.
# ---------------------------------------------------------------------------


def _nxp_workspace(tmp_path: Path) -> Path:
    """Return a workspace path with the nxp subdir present (resolve() needs it)."""
    (tmp_path / "nxp").mkdir(parents=True, exist_ok=True)
    return tmp_path


@pytest.mark.unit
def test_resolve_use_sccache_dist_true_when_dist_set() -> None:
    """use_sccache_dist is True when sccache_dist is set (mirrors use_shared_cache)."""
    from pathlib import Path

    from bakar.config import BuildConfig

    cfg = BuildConfig(
        workspace=Path("/tmp"),
        bsp_family="nxp",
        machine="m",
        distro="d",
        image="i",
        manifest="x.xml",
        repo_url="https://example.com",
        repo_branch="main",
        sccache_dist=True,
    )
    assert cfg.use_sccache_dist is True


@pytest.mark.unit
def test_resolve_use_sccache_dist_false_by_default() -> None:
    """use_sccache_dist is False when sccache_dist defaults to False (falsifier)."""
    from pathlib import Path

    from bakar.config import BuildConfig

    cfg = BuildConfig(
        workspace=Path("/tmp"),
        bsp_family="nxp",
        machine="m",
        distro="d",
        image="i",
        manifest="x.xml",
        repo_url="https://example.com",
        repo_branch="main",
    )
    assert cfg.use_sccache_dist is False


@pytest.mark.unit
def test_resolve_threads_sccache_dist_from_user_config_true(tmp_path: Path) -> None:
    """UserConfig(sccache_dist=True) threads to cfg.sccache_dist is True."""
    from bakar.config import ResolveRequest
    from bakar.config_resolve import resolve

    uc = UserConfig(sccache_dist=True, sccache_scheduler_url="http://localhost:10600")

    cfg = resolve(ResolveRequest(workspace=_nxp_workspace(tmp_path), bsp_family="nxp", user_config=uc))

    assert cfg.sccache_dist is True
    assert cfg.sccache_scheduler_url == "http://localhost:10600"
    assert cfg.use_sccache_dist is True


@pytest.mark.unit
def test_resolve_sccache_dist_default_false_without_user_config(tmp_path: Path) -> None:
    """Without a user_config, sccache_dist resolves to False and url to None."""
    from bakar.config import ResolveRequest
    from bakar.config_resolve import resolve

    cfg = resolve(ResolveRequest(workspace=_nxp_workspace(tmp_path), bsp_family="nxp"))

    assert cfg.sccache_dist is False
    assert cfg.sccache_scheduler_url is None
    assert cfg.use_sccache_dist is False


@pytest.mark.unit
def test_resolve_cli_scheduler_overrides_config(tmp_path: Path) -> None:
    """The --sccache-scheduler CLI value overrides a config-set scheduler URL.

    Mirrors the replace(cfg, sccache_scheduler_url=...) sites in build.py: the
    CLI flag wins over the value resolved from UserConfig. This is the task's
    falsifier guard - a config-set scheduler URL must NOT survive a CLI flag.
    """
    from dataclasses import replace

    from bakar.config import ResolveRequest
    from bakar.config_resolve import resolve

    uc = UserConfig(sccache_dist=True, sccache_scheduler_url="http://config-host:10600")
    cfg = resolve(ResolveRequest(workspace=_nxp_workspace(tmp_path), bsp_family="nxp", user_config=uc))

    cli_scheduler = "http://cli-host:10600"
    cfg = replace(cfg, sccache_scheduler_url=cli_scheduler)

    assert cfg.sccache_scheduler_url == cli_scheduler


@pytest.mark.unit
def test_resolve_top_level_help_shows_sccache_options() -> None:
    """`bakar --help` must expose the global --sccache-dist and --sccache-scheduler.

    These are global callback options (passed before the subcommand), so they
    appear on the top-level help, not on `bakar build --help`.
    """
    import re

    from typer.testing import CliRunner

    from bakar.cli import app

    runner = CliRunner()
    result = runner.invoke(app, ["--help"])

    assert result.exit_code == 0, result.output
    plain = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    assert "--sccache-dist" in plain
    assert "--sccache-scheduler" in plain


# ---------------------------------------------------------------------------
# Task 3.1: host-mode build-env passthrough. When cfg.use_sccache_dist, the
# scheduler URL is exported into the build env (BAKAR_SCCACHE_SCHEDULER_URL,
# mirroring BAKAR_SSTATE_MIRROR_URL) for the sccache overlay to consume; no key
# is emitted when disabled. This is the host-mode path only - no container
# mounts or host-gateway rewrite here. The ``host_env`` keyword groups these
# tests for the task's verify command.
# ---------------------------------------------------------------------------


def _sccache_build_cfg(
    workspace: Path,
    *,
    sccache_dist: bool = False,
    sccache_scheduler_url: str | None = None,
) -> Any:
    """Return a host-mode BuildConfig with the sccache knobs set."""
    from bakar.config import BuildConfig

    cfg = BuildConfig(
        workspace=workspace,
        bsp_family="nxp",
        machine="imx8mp-var-dart",
        distro="fsl-imx-xwayland",
        image="core-image-minimal",
        manifest="imx-6.6.52-2.2.2.xml",
        repo_url="https://example.invalid/repo.git",
        repo_branch="imx-6.6.52-2.2.2",
        sccache_dist=sccache_dist,
        sccache_scheduler_url=sccache_scheduler_url,
    )
    # Host-mode _build_env now requires the bundled bitbake bin on the launch PATH.
    cfg.bitbake_bin_path.mkdir(parents=True, exist_ok=True)
    return cfg


@pytest.mark.unit
def test_host_env_carries_scheduler_when_enabled(tmp_path: Path) -> None:
    """When sccache_dist is enabled, the scheduler URL lands in the build env."""
    from bakar.steps.kas_env import _build_env

    cfg = _sccache_build_cfg(
        tmp_path,
        sccache_dist=True,
        sccache_scheduler_url="http://localhost:10600",
    )

    env = _build_env(cfg, ensure_hashserv=False)

    assert env["BAKAR_SCCACHE_SCHEDULER_URL"] == "http://localhost:10600"


@pytest.mark.unit
def test_host_env_omits_sccache_when_disabled(tmp_path: Path) -> None:
    """When sccache_dist is disabled, no sccache key is emitted (falsifier guard)."""
    from bakar.steps.kas_env import _build_env

    cfg = _sccache_build_cfg(
        tmp_path,
        sccache_dist=False,
        sccache_scheduler_url="http://localhost:10600",
    )

    env = _build_env(cfg, ensure_hashserv=False)

    assert "BAKAR_SCCACHE_SCHEDULER_URL" not in env


@pytest.mark.unit
def test_host_sccache_build_starts_persistent_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A real host-mode sccache build pre-starts the persistent server with the scheduler.

    Without it the first bitbake task's auto-started server dies with that task,
    churning fallbacks and poisoning the cache (the recurring -fPIC link error).
    """
    from bakar import sccache_server
    from bakar.steps import kas_env

    calls: list[tuple[str | None, str | None]] = []

    def fake_ensure(url=None, *, uds_path=None):
        calls.append((url, uds_path))
        return True

    monkeypatch.setattr(kas_env.sccache_server, "ensure_running", fake_ensure)
    cfg = _sccache_build_cfg(tmp_path, sccache_dist=True, sccache_scheduler_url="http://localhost:10600")

    kas_env._build_env(cfg, ensure_hashserv=True)

    assert calls == [("http://localhost:10600", str(sccache_server.default_uds_path()))]


@pytest.mark.unit
def test_dry_run_env_does_not_start_sccache_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Script-gen / dry-run (ensure_hashserv=False) never spawns a daemon (falsifier)."""
    from bakar.steps import kas_env

    calls: list[str | None] = []
    monkeypatch.setattr(kas_env.sccache_server, "ensure_running", lambda url=None, **kw: calls.append(url) or True)
    cfg = _sccache_build_cfg(tmp_path, sccache_dist=True, sccache_scheduler_url="http://localhost:10600")

    kas_env._build_env(cfg, ensure_hashserv=False)

    assert calls == []


# ---------------------------------------------------------------------------
# Task 2.1: the sccache tuning overlay and its append helper. When
# cfg.use_sccache_dist, _sccache_extra_overlays() returns the
# bakar-tuning-sccache.yml path and _tuning_extra_overlays() includes it;
# both yield nothing when disabled. Under the hybrid the ccache overlay is
# co-selected alongside sccache (ccache for the non-allowlisted tail, sccache
# for the allowlisted heavy recipes); the sccache overlay inherits sccache after
# ccache with no INHERIT:remove. The ``overlay`` keyword groups these tests for
# the task's verify command.
# ---------------------------------------------------------------------------


def _overlay_cfg(*, sccache_dist: bool = False, ccache: bool = True) -> Any:
    """Return a minimal BuildConfig for the overlay helper tests."""
    from pathlib import Path

    from bakar.config import BuildConfig

    return BuildConfig(
        workspace=Path("/tmp"),
        bsp_family="nxp",
        machine="m",
        distro="d",
        image="i",
        manifest="x.xml",
        repo_url="https://example.com",
        repo_branch="main",
        sccache_dist=sccache_dist,
        ccache=ccache,
    )


@pytest.mark.unit
def test_overlay_sccache_extra_overlays_returns_path_when_enabled() -> None:
    """When use_sccache_dist is True the helper returns the sccache overlay path."""
    from bakar.commands._overlays import _sccache_extra_overlays

    cfg = _overlay_cfg(sccache_dist=True)
    result = _sccache_extra_overlays(cfg)

    assert len(result) == 1
    assert result[0].name == "bakar-tuning-sccache.yml"
    assert result[0].is_file(), "overlay file must exist in the installed overlays/ dir"


@pytest.mark.unit
def test_overlay_sccache_extra_overlays_returns_empty_when_disabled() -> None:
    """When use_sccache_dist is False the helper returns an empty list (falsifier)."""
    from bakar.commands._overlays import _sccache_extra_overlays

    cfg = _overlay_cfg(sccache_dist=False)
    result = _sccache_extra_overlays(cfg)

    assert result == []


@pytest.mark.unit
def test_overlay_ccache_extra_overlays_returns_path_when_effective() -> None:
    """ccache on and sccache off: the ccache overlay is selected."""
    from bakar.commands._overlays import _ccache_extra_overlays

    cfg = _overlay_cfg(sccache_dist=False, ccache=True)
    result = _ccache_extra_overlays(cfg)

    assert len(result) == 1
    assert result[0].name == "bakar-tuning-ccache.yml"
    assert result[0].is_file()


@pytest.mark.unit
def test_overlay_ccache_extra_overlays_present_under_sccache() -> None:
    """Hybrid: the ccache overlay is co-selected under sccache-dist.

    ccache and sccache are complementary, not mutually exclusive: ccache caches
    the non-allowlisted recipe tail while sccache distributes the allowlisted
    heavy recipes. Falsifier: gating on cfg.use_ccache (False under sccache-dist)
    would drop the overlay and leave the tail with no compile cache.
    """
    from bakar.commands._overlays import _ccache_extra_overlays

    cfg = _overlay_cfg(sccache_dist=True, ccache=True)
    result = _ccache_extra_overlays(cfg)

    assert len(result) == 1
    assert result[0].name == "bakar-tuning-ccache.yml"


@pytest.mark.unit
def test_overlay_ccache_extra_overlays_empty_when_ccache_disabled() -> None:
    """ccache=False disables the ccache overlay even without sccache-dist."""
    from bakar.commands._overlays import _ccache_extra_overlays

    cfg = _overlay_cfg(sccache_dist=False, ccache=False)

    assert _ccache_extra_overlays(cfg) == []


@pytest.mark.unit
def test_overlay_in_tuning_stack_when_enabled() -> None:
    """_tuning_extra_overlays includes the sccache overlay when enabled."""
    from bakar.commands._helpers import _tuning_extra_overlays

    cfg = _overlay_cfg(sccache_dist=True)
    names = [p.name for p in _tuning_extra_overlays(cfg)]

    assert "bakar-tuning-sccache.yml" in names


@pytest.mark.unit
def test_overlay_absent_from_tuning_stack_when_disabled() -> None:
    """_tuning_extra_overlays omits the sccache overlay when disabled (falsifier)."""
    from bakar.commands._helpers import _tuning_extra_overlays

    cfg = _overlay_cfg(sccache_dist=False)
    names = [p.name for p in _tuning_extra_overlays(cfg)]

    assert "bakar-tuning-sccache.yml" not in names


@pytest.mark.unit
def test_overlay_host_extra_overlays_returns_path() -> None:
    """The helper returns the host isolation overlay path."""
    from bakar.commands._helpers import _host_extra_overlays

    cfg = _overlay_cfg()
    result = _host_extra_overlays(cfg)

    assert len(result) == 1
    assert result[0].name == "bakar-tuning-host.yml"
    assert result[0].is_file(), "overlay file must exist in the installed overlays/ dir"


@pytest.mark.unit
def test_host_overlay_in_tuning_stack() -> None:
    """_tuning_extra_overlays includes the host overlay."""
    from bakar.commands._helpers import _tuning_extra_overlays

    cfg = _overlay_cfg()
    names = [p.name for p in _tuning_extra_overlays(cfg)]

    assert "bakar-tuning-host.yml" in names


@pytest.mark.unit
def test_materialize_host_layer_copies_rpm_bbappend_into_bsp_root(tmp_path: Path) -> None:
    """materialize_host_layer drops the layer (and its rpm bbappend) under <bsp_root>/.bakar/.

    The host overlay references the layer by the relative repos path
    .bakar/meta-bakar-host; the rpm bbappend must exist there for kas to apply it
    and disable the rpm transaction plugins that otherwise dlopen the build
    host's ABI-incompatible /usr/lib/rpm-plugins during do_rootfs.
    """
    import re
    from pathlib import Path

    from bakar.config import BuildConfig
    from bakar.steps.kas_overlay import materialize_host_layer

    root = Path(str(tmp_path))
    cfg = BuildConfig(
        workspace=root,
        bsp_family="generic",
        machine="m",
        distro="d",
        image="i",
        manifest="x.xml",
        repo_url="https://example.com",
        repo_branch="main",
        kas_yaml_override=root / "my.yml",
    )

    dest = materialize_host_layer(cfg)

    assert dest == cfg.bsp_root / ".bakar" / "meta-bakar-host"
    assert (dest / "conf" / "layer.conf").is_file()
    bbappend = dest / "recipes-devtools" / "rpm" / "rpm_%.bbappend"
    assert bbappend.is_file()
    text = bbappend.read_text()
    assert "do_install:append:class-native" in text
    # the audit plugin (the one that broke do_rootfs) must be neutralised to nil
    assert re.search(r"%__transaction_audit\s+%\{nil\}", text)


def _sccache_bbclass_text() -> str:
    """Return the packaged sccache.bbclass source text."""
    from bakar.build_layout import _overlay_dir

    return (_overlay_dir() / "meta-bakar-sccache" / "classes" / "sccache.bbclass").read_text()


@pytest.mark.unit
def test_overlay_hybrid_co_selects_ccache_before_sccache() -> None:
    """Hybrid: under sccache-dist both overlays are selected, ccache before sccache.

    ccache and sccache are complementary. The tuning stack co-selects both, and
    the ccache overlay must precede the sccache overlay so INHERIT += "ccache"
    lands before INHERIT += "sccache" and sccache.bbclass's per-recipe CCACHE
    override wins for allowlisted PNs. The sccache overlay inherits sccache with
    no INHERIT:remove = "ccache" (ccache stays inherited for the non-allowlisted
    tail). Falsifier: a stale INHERIT:remove = "ccache" would strip the tail's
    launcher; a stack that dropped or reordered the ccache overlay would flip the
    per-recipe precedence.
    """
    from bakar.commands._helpers import _tuning_extra_overlays
    from bakar.commands._overlays import _sccache_extra_overlays

    cfg = _overlay_cfg(sccache_dist=True, ccache=True)
    names = [p.name for p in _tuning_extra_overlays(cfg)]

    assert "bakar-tuning-ccache.yml" in names
    assert "bakar-tuning-sccache.yml" in names
    assert names.index("bakar-tuning-ccache.yml") < names.index("bakar-tuning-sccache.yml")

    text = _sccache_extra_overlays(cfg)[0].read_text()
    assert 'INHERIT += "sccache"' in text
    assert 'INHERIT:remove = "ccache"' not in text


@pytest.mark.unit
def test_overlay_adds_sccache_layer_repo() -> None:
    """The overlay adds the meta-bakar-sccache layer via a relative repos path.

    sccache.bbclass lives in a bakar-shipped layer (no bbclass can sit in
    local.conf). bakar materializes the layer under <bsp_root>/.bakar/, and the
    relative repos path resolves against bsp_root in both host and container
    modes. Without the repo entry, `INHERIT += "sccache"` cannot find the class.
    """
    from bakar.commands._overlays import _sccache_extra_overlays

    cfg = _overlay_cfg(sccache_dist=True)
    overlay = _sccache_extra_overlays(cfg)[0]
    text = overlay.read_text()

    assert "meta-bakar-sccache:" in text
    assert "path: .bakar/meta-bakar-sccache" in text


@pytest.mark.unit
def test_sccache_class_distributes_on_allowlist() -> None:
    """The class distributes on an allow-list: only SCCACHE_INCLUDED_PN recipes.

    sccache-dist's single client daemon is the whole-image throughput ceiling, so
    only heavy-object recipes (where the object's own cost dwarfs the per-compile
    distribution tax) are worth distributing. The gate early-returns for any
    recipe NOT named in SCCACHE_INCLUDED_PN, so everything else compiles
    plain-local and never contacts the daemon. Falsifier: a deny-list gate
    (`PN in ...EXCLUDED`) or a missing allow-list membership check would let the
    cheap-object tail flood the daemon again.
    """
    text = _sccache_bbclass_text()

    included_line = text.split("SCCACHE_INCLUDED_PN ?=")[1].split("\n")[0]
    for pn in (
        "llvm-native",
        "gcc-runtime",
        "gcc-sanitizers",
        "clang",
        "clang-native",
        "compiler-rt",
        "rust-llvm",
        "opencv",
    ):
        assert pn in included_line, included_line
    # linux-yocto and systemd were delisted (qemu-shaped cheap objects; the first
    # cold run measured ~parity), so they must NOT be on the allow-list.
    for delisted in ("linux-yocto", "systemd"):
        assert delisted not in included_line.split(), included_line
    # nodejs is deliberately OFF the allow-list: the co-selected ccache overlay
    # sets CCACHE_DISABLE:pn-nodejs (its GYP .d.raw dep files break ccache), and
    # sccache honors CCACHE_DISABLE, so nodejs stays local-uncached pending a test
    # of whether sccache handles those .d.raw files.
    assert "nodejs" not in included_line.split(), included_line
    # Cross recipes are arch-parameterized, expanded by bitbake at parse time.
    # clang-crosssdk keys off SDK_SYS (its PN is clang-crosssdk-${SDK_SYS}), NOT
    # SDK_ARCH - a mismatch would silently never match, so pin the right var.
    assert "${TARGET_ARCH}" in included_line
    assert "clang-crosssdk-${SDK_SYS}" in included_line
    assert "${SDK_ARCH}" not in included_line
    # Allow-list gate, not the old deny-list.
    assert "d.getVar('PN') not in" in text
    assert "SCCACHE_EXCLUDED_PN" not in text
    assert "SCCACHE_EXCLUDED_CLASSES" not in text


@pytest.mark.unit
def test_sccache_class_includes_clang_native_despite_being_native() -> None:
    """clang-native is allow-listed even though it's a -native recipe.

    Every other -native recipe (except rust-llvm-native, already listed) stays
    off SCCACHE_INCLUDED_PN per the class's own point-2 rationale: a native
    recipe's CC is the host compiler, whose bare `as` the daemon can't package.
    clang-native is the exception: measured at 2237s wall / 12336 CPU-s (~5.5x
    -j parallelism already) building this workspace's raspberrypi5 image - an
    LLVM-shaped C++ profile comparable to llvm-native's own measured win - and
    clang defaults to its own integrated assembler, so the external-`as`
    packaging problem that excludes ordinary native recipes doesn't apply to it.
    Falsifier: dropping clang-native from the allow-list, or adding it without
    documenting why the assembler concern doesn't apply, loses this
    already-measured win the next time someone re-derives the list from
    scratch.
    """
    text = _sccache_bbclass_text()

    included_line = text.split("SCCACHE_INCLUDED_PN ?=")[1].split("\n")[0]
    assert "clang-native" in included_line.split(), included_line
    assert "integrated assembler" in text


@pytest.mark.unit
def test_sccache_class_hybrid_gate_leaves_ccache_for_non_allowlisted() -> None:
    """The gate early-returns for non-allowlisted PNs, so ccache's launcher stands.

    Under the hybrid, oe-core's ccache.bbclass sets CCACHE = "ccache " for every
    eligible recipe (parse order: ccache inherited before sccache), then this
    gate runs. For an allowlisted PN it overrides CCACHE = "sccache " (sccache
    distributes); for any other PN it returns before touching CCACHE, so the
    "ccache " value survives and the recipe gets a local object cache. bitbake
    parse is not available in unit tests, so assert the gate structure that
    produces that contract: the "not in ... SCCACHE_INCLUDED_PN: return"
    early-return (non-listed recipes fall through to ccache) and the
    "sccache " setVar on the listed path. Falsifier: an unconditional CCACHE set,
    or a missing early-return, would clobber ccache for the whole tail.
    """
    text = _sccache_bbclass_text()

    assert "d.getVar('PN') not in (d.getVar('SCCACHE_INCLUDED_PN') or '').split()" in text
    # The line immediately after the membership check is the early return.
    gate = text.split("d.getVar('PN') not in (d.getVar('SCCACHE_INCLUDED_PN') or '').split():")[1]
    assert gate.lstrip().startswith("return")
    # The allowlisted path sets sccache as the launcher.
    assert "d.setVar('CCACHE', 'sccache ')" in text


@pytest.mark.unit
def test_sccache_class_honors_disable_flags() -> None:
    """The class honors per-recipe CCACHE_DISABLE and a new SCCACHE_DISABLE.

    Several oe-core recipes (webkitgtk, babeltrace2, make-mod-scripts, go-cross,
    piglit) ship CCACHE_DISABLE; the global-set approach ignored them. The python
    gate returns early for any recipe that sets either flag.
    """
    text = _sccache_bbclass_text()

    assert "SCCACHE_DISABLE" in text
    assert "CCACHE_DISABLE" in text


@pytest.mark.unit
def test_sccache_class_routes_build_compiler_through_sccache() -> None:
    """The class routes the build/host compiler (BUILD_CC/CXX) through ${CCACHE}.

    OE prepends ${CCACHE} to both the target CC (gcc.bbclass) and the build
    BUILD_CC/BUILD_CXX (gcc-native.bbclass). Re-deriving them here with
    :forcevariable (which beats gcc-native.bbclass's `=` regardless of inherit
    order) keeps the ${CCACHE} launcher so build-compiler objects distribute too -
    the fork resolves their bare host `as` against the compile PATH. Excluded
    recipes never set CCACHE, so for them this expands to a bare compiler and stays
    local. This is the falsifier: dropping ${CCACHE} would force every build-tool
    compile local.
    """
    text = _sccache_bbclass_text()

    # Every BUILD_CC/BUILD_CXX definition must carry ${CCACHE}, including the
    # :toolchain-clang overrides. Scanning all of them rather than naming two
    # literals means a future override added without ${CCACHE} fails here too.
    defs = [ln for ln in text.splitlines() if re.match(r"^BUILD_(CC|CXX)[:\w-]*:forcevariable[:\w-]* = ", ln)]
    assert len(defs) >= 4, f"expected the base + toolchain-clang defs, got {defs!r}"
    missing = [ln for ln in defs if "${CCACHE}" not in ln]
    assert not missing, f"BUILD_CC/CXX definitions without ${{CCACHE}} stay local: {missing!r}"


@pytest.mark.unit
def test_sccache_class_respects_native_clang_toolchain() -> None:
    """BUILD_CC/CXX pick clang, not a hardcoded gcc, when TOOLCHAIN_NATIVE=clang.

    oe-core's clang-native.bbclass (used by recipes like libcxx-native and
    compiler-rt-native) sets BUILD_CC to clang via a plain `=`. Before this test,
    BUILD_CC:forcevariable hardcoded "gcc" unconditionally, silently overwriting
    clang-native.bbclass's choice back to gcc and breaking any recipe that
    legitimately selected clang as its native toolchain - the real-world case that
    surfaced this: libcxx-native's do_configure failed because the resulting
    BUILD_CC was gcc, but oe-core's TARGET_LDFLAGS still carried clang-only
    --rtlib=libgcc/--unwindlib=libgcc flags gcc doesn't understand. This is the
    falsifier: a literal "gcc"/"g++" with no TOOLCHAIN_NATIVE branch would still
    force every native recipe onto gcc regardless of what it asked for.
    """
    text = _sccache_bbclass_text()

    assert "bb.utils.contains('TOOLCHAIN_NATIVE', 'clang', 'clang', " in text
    assert "bb.utils.contains('TOOLCHAIN_NATIVE', 'clang', 'clang++', " in text


@pytest.mark.unit
def test_sccache_class_respects_target_clang_toolchain_override() -> None:
    """BUILD_CC/CXX also pick clang when TCOVERRIDE says the target uses clang.

    Some recipes mirror their OWN target-side clang choice into BUILD_CC via a
    :toolchain-clang override rather than setting TOOLCHAIN_NATIVE - e.g.
    chromium-gn.inc's "also build the parts that are run on the host with
    clang": BUILD_CC:toolchain-clang = "clang", keyed on clang.bbclass's
    TCOVERRIDE = "toolchain-clang" (oe-core's canonical "target uses clang"
    signal; see clang.bbclass/gcc.bbclass). Before this test,
    BUILD_CC:forcevariable only checked TOOLCHAIN_NATIVE, so it silently
    overwrote chromium's own correct override back to gcc - do_compile then
    failed with a wall of "g++: error: unrecognized command-line option" for
    every clang-only flag (-fcolor-diagnostics, --target=..., -mllvm, ...)
    baked into the GN-generated build command. This is the falsifier: a
    TOOLCHAIN_NATIVE-only check, with no toolchain-clang branch, would still
    force this recipe's native compiler onto gcc.

    The branch must be a real ``:forcevariable:toolchain-clang`` override, not
    a ``bb.utils.contains`` probe of OVERRIDES/TCOVERRIDE: OVERRIDES is
    colon-delimited while bb.utils.contains splits on whitespace, so
    'toolchain-clang' never matches a token and such a probe silently always
    falls through to gcc. That spelling is asserted absent below, because it
    reads as working while doing nothing.
    """
    text = _sccache_bbclass_text()

    assert 'BUILD_CC:forcevariable:toolchain-clang = "${CCACHE}${BUILD_PREFIX}clang ${BUILD_CC_ARCH}"' in text
    assert 'BUILD_CXX:forcevariable:toolchain-clang = "${CCACHE}${BUILD_PREFIX}clang++ ${BUILD_CC_ARCH}"' in text

    # Comments are excluded: the class documents the whitespace-vs-colon
    # pitfall in prose, and that explanation must not trip the check.
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert "bb.utils.contains('OVERRIDES'" not in code
    assert "bb.utils.contains('TCOVERRIDE'" not in code


@pytest.mark.unit
def test_sccache_class_adds_hosttools_and_network() -> None:
    """The class puts sccache on the task PATH and grants only compile tasks network.

    OE restricts each task's PATH to sysroot bins + HOSTTOOLS; without
    HOSTTOOLS += "sccache" every CC="sccache gcc" fails "command not found".
    bitbake also isolates each task's network namespace unless [network] = "1".
    With CCACHE now scoped to the compile family, only do_compile and its ptest
    mirror run the sccache client, so only those need network. Falsifier:
    do_configure/do_install run plain gcc now, so granting them network would be
    dead config - assert the compile grants are present and the
    configure/install grants are absent.
    """
    text = _sccache_bbclass_text()

    assert 'HOSTTOOLS += "sccache"' in text
    for task in ("do_compile", "do_compile_ptest_base"):
        assert f'{task}[network] = "1"' in text
    for task in (
        "do_configure",
        "do_install",
        "do_configure_ptest_base",
        "do_install_ptest_base",
    ):
        assert f'{task}[network] = "1"' not in text


@pytest.mark.unit
def test_sccache_class_grants_kernel_compiler_task_network() -> None:
    """Only the kernel compile-family tasks need network now, not the kconfig probes.

    do_compile_kernelmodules and do_bundle_initramfs (-> kernel_do_compile) run
    CC="sccache <gcc>" through oe_runmake, so they keep [network] = "1". The
    kconfig-probe tasks (do_kernel_configme, do_kernel_configcheck) now compile
    with plain gcc - CCACHE is not in their task scope - so they reach no
    scheduler and their network grant is removed. Falsifier: a stale
    do_kernel_configme/configcheck network grant would imply sccache still runs
    there, which the compile-only scoping prevents.
    """
    text = _sccache_bbclass_text()

    for task in ("do_compile_kernelmodules", "do_bundle_initramfs"):
        assert f'{task}[network] = "1"' in text
    for task in ("do_kernel_configme", "do_kernel_configcheck"):
        assert f'{task}[network] = "1"' not in text


@pytest.mark.unit
def test_sccache_class_uses_global_launcher() -> None:
    """The class sets a global CCACHE='sccache ' launcher, like oe-core ccache.bbclass.

    OE bakes ${CCACHE} into CC, so a global CCACHE makes autotools do_configure
    capture CC="sccache gcc" into the generated Makefile; oe_runmake at do_compile
    then invokes sccache. Scoping CCACHE to the do_compile task (the earlier
    approach) left configure baking bare gcc, so make ran plain gcc and nothing
    distributed. cmake.bbclass strips only 'ccache' out of CC, so the class must
    de-sccache OECMAKE_C/CXX_COMPILER itself or the launcher doubles into
    `sccache sccache`. Falsifier: the per-task CCACHE:task-compile scoping must be
    gone, the launchers still set, and the compiler-word fixup present.
    """
    text = _sccache_bbclass_text()

    assert "d.setVar('CCACHE', 'sccache ')" in text
    assert "d.setVar('CCACHE:task-compile', 'sccache ')" not in text
    assert "OECMAKE_C_COMPILER_LAUNCHER" in text
    assert "OECMAKE_CXX_COMPILER_LAUNCHER" in text
    # CMake compiler must be de-sccache'd (word after the launcher), else the
    # launcher doubles: `sccache sccache ...` and the inner sccache gets -E.
    assert "'OECMAKE_C_COMPILER'" in text
    assert "words[0] == 'sccache'" in text


@pytest.mark.unit
def test_sccache_class_emits_dist_summary_at_build_completed() -> None:
    """The class registers a BuildCompleted handler that prints a per-node dist summary.

    sccache schedules per compile job, not per recipe, so the only honest
    build-end view is aggregate per-server counts. The handler reads the client
    daemon's `sccache --show-stats --stats-format=json` (the `dist_compiles`
    address->count map and `dist_errors` fallback count) and emits one
    `bb.plain` line. It is gated on dist being enabled via the BuildStarted/
    BuildCompleted dispatch so non-dist builds stay silent.
    """
    text = _sccache_bbclass_text()

    assert "addhandler sccache_dist_summary" in text
    assert 'sccache_dist_summary[eventmask] = "bb.event.BuildStarted bb.event.BuildCompleted"' in text
    assert "isinstance(e, bb.event.BuildCompleted)" in text
    assert "--show-stats" in text
    assert "--stats-format=json" in text
    assert "dist_compiles" in text
    assert "dist_errors" in text
    assert "bb.plain(" in text


@pytest.mark.unit
def test_sccache_class_zeroes_stats_at_build_started() -> None:
    """The handler zeroes the daemon's stats at BuildStarted for per-build accuracy.

    `--show-stats` reports the daemon's cumulative counters since the last
    `--zero-stats`. In host mode the daemon is pre-started and persists across
    builds, so without a reset the BuildCompleted summary would report every
    build since the daemon came up. Zeroing at BuildStarted scopes the numbers to
    the current build. This is the falsifier guard: drop the reset and the
    summary stops being per-build.
    """
    text = _sccache_bbclass_text()

    assert "isinstance(e, bb.event.BuildStarted)" in text
    assert "--zero-stats" in text


@pytest.mark.unit
def test_sccache_guard_rejects_config_without_auth_token() -> None:
    """The guard fatals when SCCACHE_CONF lacks a dist scheduler_url or token.

    `sccache --dist-status` hits the scheduler's UNAUTHENTICATED
    /api/v1/scheduler/status, so it passes even with no token; job allocation is
    token-gated (/api/v1/scheduler/alloc_job) and would 401, degrading silently to
    local-only. The guard reads the config the daemon will use and asserts both a
    [dist] scheduler_url and a non-empty [dist.auth] token are present. Falsifier:
    drop the config-token gate and a token-less config sails past the guard.
    """
    text = _sccache_bbclass_text()
    guard = text.split("python sccache_dist_guard")[1]

    assert "scheduler_url" in guard
    assert "token" in guard
    # The rationale names the token-gated route the unauthenticated status probe
    # cannot exercise, so a future reader cannot mistake the two endpoints.
    assert "alloc_job" in guard


@pytest.mark.unit
def test_sccache_guard_probes_dispatch_authentication() -> None:
    """The guard distributes one throwaway compile to confirm auth end to end.

    /status being unauthenticated means reachability cannot prove the client's
    token is accepted for job allocation. The guard zeroes stats, compiles a
    unique source (guaranteed cache miss -> real compile -> dispatch), reads the
    dist counters, then re-zeroes so the probe does not pollute the build-end
    summary - and fatals if the probe fell back to local instead of distributing.
    Falsifier: remove the probe and a present-but-wrong token passes undetected.
    """
    text = _sccache_bbclass_text()
    guard = text.split("python sccache_dist_guard")[1]

    assert "--zero-stats" in guard
    assert "dist_compiles" in guard
    assert "FELL BACK" in guard


class _GuardFatalError(Exception):
    """Stands in for bb.fatal, which never returns."""


class _BuildStarted:
    pass


def _run_sccache_guard(
    monkeypatch: pytest.MonkeyPatch,
    variables: dict[str, str],
    *,
    status: subprocess.CompletedProcess[str] | Exception,
    probe: subprocess.CompletedProcess[str] | Exception | None = None,
    stats: subprocess.CompletedProcess[str] | Exception | None = None,
) -> str:
    """Run the packaged guard body with a fake bb and sccache; return every message it emits.

    With no ``probe`` result there is no gcc to run one.
    """
    text = _sccache_bbclass_text()
    body = text.split("python sccache_dist_guard () {\n")[1].split("\n}\n")[0]
    helpers = re.findall(r"^def .*\n(?:(?:[ \t].*)?\n)+", text, flags=re.MULTILINE)
    source = "\n".join(helpers) + "\ndef guard(d, e):\n" + body + "\n"

    messages: list[str] = []

    def fatal(message: str) -> None:
        messages.append(message)
        raise _GuardFatalError

    bb = types.ModuleType("bb")
    event = types.ModuleType("bb.event")
    monkeypatch.setattr(event, "BuildStarted", _BuildStarted, raising=False)
    for name, value in (("event", event), ("fatal", fatal), ("warn", messages.append), ("plain", messages.append)):
        monkeypatch.setattr(bb, name, value, raising=False)
    monkeypatch.setitem(sys.modules, "bb", bb)
    monkeypatch.setitem(sys.modules, "bb.event", event)

    def run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        result: subprocess.CompletedProcess[str] | Exception | None
        if "--dist-status" in cmd:
            result = status
        elif "-c" in cmd:
            result = probe
        elif "--show-stats" in cmd and stats is not None:
            result = stats
        else:
            result = subprocess.CompletedProcess(cmd, 0, stdout='{"stats": {}}', stderr="")
        if isinstance(result, Exception):
            raise result
        assert result is not None, f"unexpected command: {cmd}"
        return result

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(shutil, "which", lambda name: None if name == "gcc" and probe is None else f"/usr/bin/{name}")

    namespace: dict[str, Any] = {"bb": bb, "os": os}
    # Runs the guard body from this repository's own bbclass, never outside input.
    code = compile(source, "sccache.bbclass", "exec")
    exec(code, namespace)  # nosemgrep: python.lang.security.audit.exec-detected.exec-detected
    with contextlib.suppress(_GuardFatalError):
        namespace["guard"](types.SimpleNamespace(getVar=variables.get), _BuildStarted())
    return "\n".join(messages)


def _completed(*, rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], rc, stdout=stdout, stderr=stderr)


_REACHABLE = _completed(stdout='{"SchedulerStatus": ["http://host", {"num_servers": 1}]}')


@pytest.mark.unit
@pytest.mark.parametrize("scheme", ["http://", ""])
@pytest.mark.parametrize("credential", ["user:s3cret", "user:s3c@ret", "user:s3c ret", "s3cret-token"])
def test_sccache_guard_unreachable_error_masks_configured_url(
    monkeypatch: pytest.MonkeyPatch, scheme: str, credential: str
) -> None:
    """The unreachable error masks the configured credential in the URL and in the status text."""
    url = f"{scheme}{credential}@sched.example:10600"
    status = _completed(rc=1, stderr=f"cannot reach {url}\nlookup of {credential}@sched.example:10600 failed")

    out = _run_sccache_guard(monkeypatch, {"SCCACHE_DIST_SCHEDULER_URL": url}, status=status)

    assert credential not in out
    assert "ret" not in out
    assert "s3c" not in out
    assert f"SCCACHE_DIST_SCHEDULER_URL={scheme}***@sched.example:10600" in out
    assert f"cannot reach {scheme}***@sched.example:10600" in out
    assert "lookup of ***@sched.example:10600 failed" in out


@pytest.mark.unit
@pytest.mark.parametrize("scheme", ["http://", ""])
def test_sccache_guard_masks_the_conf_file_url(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scheme: str) -> None:
    """The daemon dials the SCCACHE_CONF URL, so its credential can come back in both messages."""
    conf = tmp_path / "config"
    conf.write_text(f'[dist]\nscheduler_url = "{scheme}user:s3cret@conf.example"\n[dist.auth]\ntoken = "t"\n')
    variables = {"SCCACHE_DIST_SCHEDULER_URL": "http://sched.example", "SCCACHE_CONF": str(conf)}
    leak = _completed(rc=1, stderr=f"tried {scheme}user:s3cret@conf.example, then user:s3cret@conf.example")

    unreachable = _run_sccache_guard(monkeypatch, variables, status=leak)
    warned = _run_sccache_guard(monkeypatch, variables, status=_REACHABLE, probe=leak)

    expected = f"tried {scheme}***@conf.example, then ***@conf.example"
    assert "s3cret" not in unreachable + warned
    assert expected in unreachable
    assert "auth probe compile did not run cleanly" in warned
    assert expected in warned


@pytest.mark.unit
def test_sccache_guard_masks_probe_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    """The auth-probe warning masks the configured credential and any other URL's."""
    probe = _completed(rc=1, stderr="no route to user:s3cret@sched.example via http://p:0ther@proxy.example/x")

    out = _run_sccache_guard(
        monkeypatch,
        {"SCCACHE_DIST_SCHEDULER_URL": "user:s3cret@sched.example"},
        status=_REACHABLE,
        probe=probe,
    )

    assert "no route to ***@sched.example via http://***@proxy.example/x" in out
    assert "s3cret" not in out
    assert "0ther" not in out


@pytest.mark.unit
@pytest.mark.parametrize("conf_text", [None, "not = [toml", "[dist]\nscheduler_url = 5\n[dist.auth]\ntoken = 't'\n"])
def test_sccache_guard_masks_by_pattern_without_a_usable_conf_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, conf_text: str | None
) -> None:
    """A conf file that is absent, malformed or holds no URL still reaches a masked error."""
    conf = tmp_path / "config"
    if conf_text is not None:
        conf.write_text(conf_text)

    out = _run_sccache_guard(
        monkeypatch,
        {"SCCACHE_DIST_SCHEDULER_URL": "http://sched.example", "SCCACHE_CONF": str(conf)},
        status=OSError("dial http://user:s3cret@conf.example refused"),
    )

    assert "dial http://***@conf.example refused" in out
    assert "SCCACHE_DIST_SCHEDULER_URL=http://sched.example\n" in out
    assert "s3cret" not in out


_SHOW_STATS = ["/usr/bin/sccache", "--show-stats", "--stats-format=json"]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("stats", "reason"),
    [
        (_completed(rc=1, stderr="daemon went away\n"), "daemon went away"),
        (_completed(rc=1, stdout='{"stats": {}}'), "non-zero exit status 1"),
        (subprocess.TimeoutExpired(_SHOW_STATS, 15), "timed out after 15 seconds"),
        (subprocess.TimeoutExpired(_SHOW_STATS, 15, stderr=b"still waiting\n"), "still waiting"),
        (_completed(stdout="not json"), "Expecting value"),
        (_completed(stdout="{}"), "'stats'"),
        (_completed(stdout="[]"), "list indices"),
        (_completed(stdout='{"stats": []}'), "list indices"),
    ],
    ids=["status", "silent-status", "time-out", "time-out-stderr", "not-json", "no-stats", "list", "stats-list"],
)
def test_sccache_guard_stats_failure_warns_and_goes_on(
    monkeypatch: pytest.MonkeyPatch, stats: subprocess.CompletedProcess[str] | Exception, reason: str
) -> None:
    """Statistics that could not be read measured nothing: warn with the reason and do not blame the token."""
    out = _run_sccache_guard(
        monkeypatch,
        {"SCCACHE_DIST_SCHEDULER_URL": "http://sched.example"},
        status=_REACHABLE,
        probe=_completed(),
        stats=stats,
    )

    assert "sccache-dist guard: the statistics could not be read after the auth probe compile (" in out
    assert reason in out
    assert "skipping the end-to-end auth check (reachability only)" in out
    assert "scheduler reachable, 1 build server(s) - distribution not verified" in out
    assert "bearer" not in out
    assert "authenticated" not in out


@pytest.mark.unit
def test_sccache_guard_stats_failure_reason_hides_the_password(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _run_sccache_guard(
        monkeypatch,
        {"SCCACHE_DIST_SCHEDULER_URL": "user:s3cret@sched.example"},
        status=_REACHABLE,
        probe=_completed(),
        stats=_completed(rc=1, stderr="no route to user:s3cret@sched.example"),
    )

    assert "no route to ***@sched.example" in out
    assert "s3cret" not in out


@pytest.mark.unit
def test_sccache_guard_counted_nothing_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _run_sccache_guard(
        monkeypatch,
        {"SCCACHE_DIST_SCHEDULER_URL": "http://sched.example"},
        status=_REACHABLE,
        probe=_completed(),
        stats=_completed(stdout='{"stats": {"dist_compiles": {}, "dist_errors": 1}}'),
    )

    assert "FELL BACK to local (1 dist error(s))" in out
    assert "distribution active" not in out


@pytest.mark.unit
def test_sccache_guard_counted_dispatch_is_authenticated(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _run_sccache_guard(
        monkeypatch,
        {"SCCACHE_DIST_SCHEDULER_URL": "http://sched.example"},
        status=_REACHABLE,
        probe=_completed(),
        stats=_completed(stdout='{"stats": {"dist_compiles": {"node:10501": 1}}}'),
    )

    assert "scheduler reachable, 1 build server(s), dispatch authenticated - distribution active" in out


@pytest.mark.unit
def test_sccache_guard_failed_probe_claims_no_authentication(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _run_sccache_guard(
        monkeypatch,
        {"SCCACHE_DIST_SCHEDULER_URL": "http://sched.example"},
        status=_REACHABLE,
        probe=_completed(rc=1, stderr="gcc: error"),
    )

    assert "the auth probe compile did not run cleanly (gcc: error)" in out
    assert "scheduler reachable, 1 build server(s) - distribution not verified" in out
    assert "distribution active" not in out
    assert "authenticated" not in out


@pytest.mark.unit
def test_sccache_guard_without_gcc_says_not_verified(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _run_sccache_guard(
        monkeypatch,
        {"SCCACHE_DIST_SCHEDULER_URL": "http://sched.example"},
        status=_REACHABLE,
    )

    assert "scheduler reachable, 1 build server(s) - distribution not verified" in out
    assert "distribution active" not in out


@pytest.mark.unit
def test_sccache_guard_missing_dist_compiles_is_not_verified(monkeypatch: pytest.MonkeyPatch) -> None:
    """Statistics without the counter measured nothing, so they cannot blame the token."""
    out = _run_sccache_guard(
        monkeypatch,
        {"SCCACHE_DIST_SCHEDULER_URL": "http://sched.example"},
        status=_REACHABLE,
        probe=_completed(),
        stats=_completed(stdout='{"stats": {"dist_errors": 0}}'),
    )

    assert "the statistics could not be read after the auth probe compile ('dist_compiles')" in out
    assert "distribution not verified" in out
    assert "FELL BACK" not in out


@pytest.mark.unit
def test_materialize_sccache_layer_copies_class_into_bsp_root(tmp_path: object) -> None:
    """materialize_sccache_layer drops the layer under <bsp_root>/.bakar/.

    The sccache overlay references the layer by the relative repos path
    .bakar/meta-bakar-sccache; the layer must exist there (with its bbclass) for
    kas to resolve it and `INHERIT += "sccache"` to find the class. Overwrites on
    every call so the materialized copy tracks the packaged source.
    """
    from pathlib import Path

    from bakar.config import BuildConfig
    from bakar.steps.kas_overlay import materialize_sccache_layer

    root = Path(str(tmp_path))
    cfg = BuildConfig(
        workspace=root,
        bsp_family="generic",
        machine="m",
        distro="d",
        image="i",
        manifest="x.xml",
        repo_url="https://example.com",
        repo_branch="main",
        kas_yaml_override=root / "my.yml",
        sccache_dist=True,
    )

    dest = materialize_sccache_layer(cfg)

    assert dest == cfg.bsp_root / ".bakar" / "meta-bakar-sccache"
    assert (dest / "conf" / "layer.conf").is_file()
    bbclass = dest / "classes" / "sccache.bbclass"
    assert bbclass.is_file()
    assert "d.setVar('CCACHE', 'sccache ')" in bbclass.read_text()


@pytest.mark.unit
def test_materialize_cache_classify_layer_copies_class_into_bsp_root(tmp_path: object) -> None:
    """materialize_cache_classify_layer drops the layer under <bsp_root>/.bakar/.

    Unlike materialize_sccache_layer/materialize_host_layer (gated on
    sccache_dist), the cache-classify overlay is the single
    unconditional entry in _tuning_extra_overlays - every build references
    it via the relative repos path .bakar/meta-bakar-cache-classify, so this
    materialization must run regardless of cfg's cache-backend settings.
    """
    from pathlib import Path

    from bakar.config import BuildConfig
    from bakar.steps.kas_overlay import materialize_cache_classify_layer

    root = Path(str(tmp_path))
    cfg = BuildConfig(
        workspace=root,
        bsp_family="generic",
        machine="m",
        distro="d",
        image="i",
        manifest="x.xml",
        repo_url="https://example.com",
        repo_branch="main",
        kas_yaml_override=root / "my.yml",
        sccache_dist=False,
    )

    dest = materialize_cache_classify_layer(cfg)

    assert dest == cfg.bsp_root / ".bakar" / "meta-bakar-cache-classify"
    assert (dest / "conf" / "layer.conf").is_file()
    bbclass = dest / "classes" / "cache_classify.bbclass"
    assert bbclass.is_file()
    assert "bakar-cache-backend" in bbclass.read_text()


@pytest.mark.unit
def test_build_kas_arg_materializes_cache_classify_layer_unconditionally(tmp_path: Path) -> None:
    """_build_kas_arg materializes the cache-classify layer even when sccache_dist is off.

    Confirms the fix for a gap where the layer's overlay was always appended
    to _tuning_extra_overlays but nothing ever copied the layer itself into
    the workspace - kas would fail to resolve .bakar/meta-bakar-cache-classify
    on every real build.
    """
    from bakar.config import BuildConfig
    from bakar.steps.kas_yaml import _build_kas_arg

    root = tmp_path
    cfg = BuildConfig(
        workspace=root,
        bsp_family="generic",
        machine="m",
        distro="d",
        image="i",
        manifest="x.xml",
        repo_url="https://example.com",
        repo_branch="main",
        kas_yaml_override=root / "my.yml",
        sccache_dist=False,
    )
    kas_yaml = root / "my.yml"
    kas_yaml.write_text("header:\n  version: 18\n", encoding="utf-8")
    overlay_source = root / "overlay.yml"
    overlay_source.write_text("header:\n  version: 18\n", encoding="utf-8")

    _build_kas_arg(cfg, kas_yaml, overlay_source)

    dest = cfg.bsp_root / ".bakar" / "meta-bakar-cache-classify"
    assert dest.is_dir()
    assert (dest / "classes" / "cache_classify.bbclass").is_file()


@pytest.mark.unit
def test_materialize_sccache_layer_targets_workspace_for_meta_avocado(tmp_path: Path) -> None:
    """For meta-avocado the layer lands under <workspace>/.bakar, not <bsp_root>/.bakar.

    meta-avocado runs kas with KAS_WORK_DIR = workspace (_build_env), and bsp_root
    is the nested build dir workspace/build-<stem>. kas resolves the sccache
    overlay's relative repos path `.bakar/meta-bakar-sccache` against KAS_WORK_DIR,
    so bitbake's bblayers points at <workspace>/.bakar - one level above bsp_root.
    Materializing under bsp_root/.bakar (the non-avocado location) leaves the layer
    where bblayers cannot find it and parse fails "layer directories do not exist".
    This is the falsifier guard: the dest must be the workspace .bakar, and the two
    paths genuinely differ for avocado's nested bsp_root.
    """
    from pathlib import Path

    from bakar.config import BuildConfig
    from bakar.steps.kas_overlay import materialize_sccache_layer

    root = Path(str(tmp_path))
    avocado_yaml = root / "meta-avocado" / "kas" / "machine" / "qemux86-64.yml"
    cfg = BuildConfig(
        workspace=root,
        bsp_family="generic",
        machine="m",
        distro="d",
        image="i",
        manifest="x.xml",
        repo_url="https://example.com",
        repo_branch="main",
        kas_yaml_override=avocado_yaml,
        sccache_dist=True,
    )
    assert cfg.is_meta_avocado is True
    assert cfg.bsp_root != cfg.workspace  # nested build-<stem> dir

    dest = materialize_sccache_layer(cfg)

    assert dest == cfg.workspace / ".bakar" / "meta-bakar-sccache"
    assert dest != cfg.bsp_root / ".bakar" / "meta-bakar-sccache"
    assert (dest / "conf" / "layer.conf").is_file()
    assert (dest / "classes" / "sccache.bbclass").is_file()


@pytest.mark.unit
def test_overlay_exports_sccache_scheduler_env() -> None:
    """The overlay declares the scheduler-URL passthrough env var so kas whitelists it."""
    from bakar.commands._overlays import _sccache_extra_overlays

    cfg = _overlay_cfg(sccache_dist=True)
    overlay = _sccache_extra_overlays(cfg)[0]
    text = overlay.read_text()

    assert "BAKAR_SCCACHE_SCHEDULER_URL" in text


@pytest.mark.unit
def test_bbclass_allowlists_heavy_recipes_and_omits_qemu(tmp_path: Path) -> None:
    """The materialized bbclass allow-lists heavy recipes and omits qemu-system-native.

    Distribution pays only when an object's own cost dwarfs the per-compile tax
    (local cc1 -E + round trip + input packaging). The heavy set - the toolchain
    (llvm-native, gcc-cross/binutils-cross, gcc-runtime, gcc-sanitizers), clang,
    and the LLVM runtimes (compiler-rt/libcxx/openmp/rust-llvm) - is on
    SCCACHE_INCLUDED_PN. linux-yocto and systemd are delisted (qemu-shaped cheap
    objects; the ccache tail handles them). qemu-system-native is likewise NOT on
    the list: its ~5516 ninja objects measure ~1.0 CPU-s each
    (cheap), so distribution ran ~2x slower than a local -j53 (measured: 388s
    wall, 14.3x of -j53). Under the allow-list a recipe simply left off never
    contacts the daemon. Falsifier: adding qemu-system-native to the allow-list,
    or dropping a heavy recipe from it, fails these assertions.
    """
    from pathlib import Path

    from bakar.config import BuildConfig
    from bakar.steps.kas_overlay import materialize_sccache_layer

    root = Path(str(tmp_path))
    cfg = BuildConfig(
        workspace=root,
        bsp_family="generic",
        machine="m",
        distro="d",
        image="i",
        manifest="x.xml",
        repo_url="https://example.com",
        repo_branch="main",
        kas_yaml_override=root / "my.yml",
        sccache_dist=True,
    )

    bbclass = (materialize_sccache_layer(cfg) / "classes" / "sccache.bbclass").read_text()

    included_line = bbclass.split("SCCACHE_INCLUDED_PN ?= ")[1].split("\n")[0]
    included_pns = included_line.strip().strip('"').split()
    assert "qemu-system-native" not in included_pns, included_line
    for heavy_pn in (
        "llvm-native",
        "gcc-runtime",
        "gcc-sanitizers",
        "clang",
        "clang-native",
        "compiler-rt",
        "rust-llvm",
        "opencv",
    ):
        assert heavy_pn in included_pns, included_line
    # linux-yocto and systemd are delisted (qemu-shaped; the ccache tail handles them).
    for delisted in ("linux-yocto", "systemd"):
        assert delisted not in included_pns, included_line
    # nodejs is deliberately OFF the allow-list: the co-selected ccache overlay
    # sets CCACHE_DISABLE:pn-nodejs and sccache honors CCACHE_DISABLE, so nodejs
    # stays local-uncached pending a test of whether sccache handles its GYP
    # .d.raw dep files.
    assert "nodejs" not in included_pns, included_line
    # Allow-list gate, not the old deny-list.
    assert "d.getVar('PN') not in" in bbclass
    assert "d.getVar('SCCACHE_INCLUDED_PN')" in bbclass


# ---------------------------------------------------------------------------
# Task 3.2: the doctor/preflight gate. When cfg.use_sccache_dist, the gate
# fails with an actionable message if the `sccache` binary is absent from PATH
# or the configured scheduler URL does not respond, and passes when both are
# present. SKIP when sccache_dist is disabled. The ``doctor`` keyword groups
# these tests for the task's verify command.
# ---------------------------------------------------------------------------


def _doctor_cfg(
    *,
    sccache_dist: bool = False,
    sccache_scheduler_url: str | None = None,
) -> Any:
    """Return a host-mode BuildConfig for the sccache doctor-check tests."""
    from pathlib import Path

    from bakar.config import BuildConfig

    return BuildConfig(
        workspace=Path("/tmp"),
        bsp_family="nxp",
        machine="m",
        distro="d",
        image="i",
        manifest="x.xml",
        repo_url="https://example.com",
        repo_branch="main",
        sccache_dist=sccache_dist,
        sccache_scheduler_url=sccache_scheduler_url,
    )


@pytest.mark.unit
def test_doctor_sccache_skips_when_disabled() -> None:
    """The check SKIPs (does not fail) when sccache_dist is disabled."""
    from bakar.diagnostics import Status, check_sccache_dist

    cfg = _doctor_cfg(sccache_dist=False)
    result = check_sccache_dist(cfg)

    assert result.status is Status.SKIP


@pytest.mark.unit
def test_doctor_sccache_in_shared_checks() -> None:
    """The sccache check is wired into the shared check list so the gate runs it."""
    from bakar.diagnostics import SHARED_CHECKS, check_sccache_dist

    assert check_sccache_dist in SHARED_CHECKS


@pytest.mark.unit
def test_doctor_sccache_fails_when_binary_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """When the sccache binary is absent from PATH the check FAILs and BLOCKs.

    This is the task's falsifier guard - a missing prerequisite must NOT
    silently fall through to a local-only compile.
    """
    import shutil

    from bakar.diagnostics import Severity, Status, check_sccache_dist

    monkeypatch.setattr(shutil, "which", lambda name: None)

    cfg = _doctor_cfg(sccache_dist=True, sccache_scheduler_url="http://localhost:10600")
    result = check_sccache_dist(cfg)

    assert result.status is Status.FAIL
    assert result.severity is Severity.BLOCK
    assert "sccache" in result.message


@pytest.mark.unit
def test_doctor_sccache_fails_when_scheduler_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    """When the scheduler URL does not respond the check FAILs and BLOCKs.

    Falsifier guard: the gate must NOT pass when the scheduler is down.
    """
    import shutil
    import socket

    from bakar.diagnostics import Severity, Status, check_sccache_dist

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/sccache")

    def _refuse(*args: Any, **kwargs: Any) -> Any:
        raise OSError("connection refused")

    monkeypatch.setattr(socket, "create_connection", _refuse)

    cfg = _doctor_cfg(sccache_dist=True, sccache_scheduler_url="http://localhost:10600")
    result = check_sccache_dist(cfg)

    assert result.status is Status.FAIL
    assert result.severity is Severity.BLOCK


@pytest.mark.unit
def test_doctor_sccache_passes_when_binary_and_scheduler_present(monkeypatch: pytest.MonkeyPatch) -> None:
    """The check PASSes when binary is on PATH, scheduler responds, and client dist is enabled."""
    import shutil
    import socket
    import subprocess
    import types

    from bakar.diagnostics import Status, check_sccache_dist

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/sccache")

    class _FakeSock:
        def close(self) -> None:
            pass

    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: _FakeSock())
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: types.SimpleNamespace(
            stdout='{"SchedulerStatus":["http://localhost:10600/",{"num_servers":1}]}',
            stderr="",
            returncode=0,
        ),
    )

    cfg = _doctor_cfg(sccache_dist=True, sccache_scheduler_url="http://localhost:10600")
    result = check_sccache_dist(cfg)

    assert result.status is Status.PASS


@pytest.mark.unit
def test_doctor_sccache_fails_when_client_dist_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reachable scheduler but a Disabled client must BLOCK, not pass to local-only.

    Falsifier guard for the silent-degradation the check exists to prevent: when
    ``~/.config/sccache/config`` lacks the dist auth token the running client
    reports ``{"Disabled":"disabled"}`` and every compile runs local-only, yet a
    bare TCP probe to the scheduler still succeeds. ``sccache --dist-status`` is
    the only signal that reflects the client's real runtime state.
    """
    import shutil
    import socket
    import subprocess
    import types

    from bakar.diagnostics import Severity, Status, check_sccache_dist

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/sccache")

    class _FakeSock:
        def close(self) -> None:
            pass

    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: _FakeSock())
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: types.SimpleNamespace(stdout='{"Disabled":"disabled"}', stderr="", returncode=0),
    )

    cfg = _doctor_cfg(sccache_dist=True, sccache_scheduler_url="http://localhost:10600")
    result = check_sccache_dist(cfg)

    assert result.status is Status.FAIL
    assert result.severity is Severity.BLOCK
    assert "disabled" in result.message.lower()


@pytest.mark.unit
def test_doctor_sccache_fails_when_scheduler_url_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """sccache enabled but no scheduler URL configured FAILs (nothing to reach)."""
    import shutil

    from bakar.diagnostics import Severity, Status, check_sccache_dist

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/sccache")

    cfg = _doctor_cfg(sccache_dist=True, sccache_scheduler_url=None)
    result = check_sccache_dist(cfg)

    assert result.status is Status.FAIL
    assert result.severity is Severity.BLOCK


@pytest.mark.unit
def test_doctor_sccache_reports_cluster_capacity(monkeypatch: pytest.MonkeyPatch) -> None:
    """The host-mode preflight surfaces live cluster capacity so the user knows
    what distributed build power to expect."""
    import shutil
    import socket
    import subprocess
    import types

    from bakar.diagnostics import Status, check_sccache_dist

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/sccache")

    class _FakeSock:
        def close(self) -> None:
            pass

    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: _FakeSock())
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: types.SimpleNamespace(
            stdout='{"SchedulerStatus":["http://h:10600/",{"num_servers":2,"num_cpus":64,"in_progress":3}]}',
            stderr="",
            returncode=0,
        ),
    )

    cfg = _doctor_cfg(sccache_dist=True, sccache_scheduler_url="http://h:10600")
    result = check_sccache_dist(cfg)

    assert result.status is Status.PASS
    assert "2 build server" in result.message
    assert "64 cpu" in result.message
    assert "3 job" in result.message


@pytest.mark.unit
def test_host_env_keeps_localhost_scheduler(tmp_path: Path) -> None:
    """The scheduler URL reaches the build environment untouched."""
    from bakar.steps.kas_env import _build_env

    cfg = _sccache_build_cfg(tmp_path, sccache_dist=True, sccache_scheduler_url="http://localhost:10600")
    env = _build_env(cfg, ensure_hashserv=False)

    assert env["BAKAR_SCCACHE_SCHEDULER_URL"] == "http://localhost:10600"


@pytest.mark.unit
def test_host_env_omits_sccache_conf_and_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The build environment never sets a config or cache-dir override (falsifier guard).

    The pre-started server already reads ~/.config/sccache/config and the
    configured disk cache, so emitting these keys would override the host cache
    dir for no reason. They must stay absent.
    """
    from bakar.steps.kas_env import _build_env

    monkeypatch.setenv("HOME", str(tmp_path))
    conf = tmp_path / ".config" / "sccache" / "config"
    conf.parent.mkdir(parents=True)
    conf.write_text('[dist]\nscheduler_url = "http://localhost:10600"\n')

    cfg = _sccache_build_cfg(tmp_path, sccache_dist=True, sccache_scheduler_url="http://localhost:10600")
    env = _build_env(cfg, ensure_hashserv=False)

    assert "BAKAR_SCCACHE_CONF" not in env
    assert "BAKAR_SCCACHE_DIR" not in env


@pytest.mark.unit
def test_sccache_overlay_and_class_name_no_container_vars() -> None:
    """Neither the overlay nor the class names the removed container-only variables."""
    from pathlib import Path

    import bakar

    overlays = Path(bakar.__file__).parent / "overlays"
    files = [
        overlays / "bakar-tuning-sccache.yml",
        overlays / "meta-bakar-sccache" / "classes" / "sccache.bbclass",
    ]
    for f in files:
        text = f.read_text()
        assert "BAKAR_SCCACHE_CONF" not in text, f.name
        assert "BAKAR_SCCACHE_DIR" not in text, f.name


@pytest.mark.unit
def test_host_inject_exports_server_uds(tmp_path: Path) -> None:
    """Host mode bakes an exported SCCACHE_SERVER_UDS into the sccache overlay.

    bitbake runs tasks in a private network namespace with loopback down (no
    [network] grant), so a TCP 127.0.0.1:4226 daemon is unreachable and each task
    auto-starts its own config-less local server - the cluster sits idle. A unix
    socket is a filesystem path, reachable across the namespace boundary and
    without loopback, so every task (including loopback-down do_configure) connects
    to the pre-started dist daemon. The export must be global for that reason: a
    task-scoped socket would strip do_configure of it and make its sccache fall
    back to the loopback-down TCP port and fail outright.
    """
    from bakar import sccache_server
    from bakar.steps.kas_build import _inject_literal_sccache

    cfg = _sccache_build_cfg(tmp_path, sccache_dist=True, sccache_scheduler_url="http://192.168.8.172:10600")
    text = 'local_conf_header:\n  zz-bakar-50-sccache: |\n    INHERIT += "sccache"\n'

    out = _inject_literal_sccache(cfg, text)

    assert f'export SCCACHE_SERVER_UDS = "{sccache_server.default_uds_path()}"' in out


# ---------------------------------------------------------------------------
# Cluster status parsing and probe (WS2: bakar cluster-info backing helpers)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_parse_cluster_status_reads_aggregate() -> None:
    from bakar.probes import _parse_cluster_status

    cap = _parse_cluster_status(
        '{"SchedulerStatus":["http://h:10600/",{"num_servers":2,"num_cpus":64,"in_progress":7}]}'
    )

    assert cap is not None
    assert cap.num_servers == 2
    assert cap.num_cpus == 64
    assert cap.in_progress == 7
    assert cap.servers is None


@pytest.mark.unit
def test_parse_cluster_status_returns_none_on_garbage() -> None:
    from bakar.probes import _parse_cluster_status

    assert _parse_cluster_status("not json") is None
    assert _parse_cluster_status('{"unexpected":true}') is None


@pytest.mark.unit
def test_parse_cluster_status_picks_up_servers_when_present() -> None:
    """A forked scheduler may add a per-server array; parse it so the node table
    lights up without a bakar change."""
    from bakar.probes import _parse_cluster_status

    cap = _parse_cluster_status(
        '{"SchedulerStatus":["http://h:10600/",{"num_servers":1,"num_cpus":32,"in_progress":0,"servers":[{"id":"a"}]}]}'
    )

    assert cap is not None
    assert cap.servers == [{"id": "a"}]


@pytest.mark.unit
def test_parse_cluster_capacity_string_is_unchanged() -> None:
    """The doctor preflight message bytes must not drift when the parser is
    refactored onto _parse_cluster_status."""
    from bakar.diagnostics import _parse_cluster_capacity

    msg = _parse_cluster_capacity(
        '{"SchedulerStatus":["http://h:10600/",{"num_servers":2,"num_cpus":64,"in_progress":3}]}'
    )

    assert msg == "2 build server(s), 64 cpus, 3 job(s) in progress"


@pytest.mark.unit
def test_probe_cluster_reachable(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess
    import types

    from bakar import diagnostics

    monkeypatch.setattr(
        diagnostics.subprocess,
        "run",
        lambda *a, **k: types.SimpleNamespace(
            stdout='{"SchedulerStatus":["http://h:10600/",{"num_servers":2,"num_cpus":64,"in_progress":1}]}',
            stderr="",
            returncode=0,
        ),
    )
    _ = subprocess  # keep the import meaningful for readers

    report = diagnostics.probe_cluster("http://h:10600")

    assert report.reachable is True
    assert report.capacity is not None
    assert report.capacity.num_servers == 2


@pytest.mark.unit
def test_probe_cluster_unreachable_on_garbage(monkeypatch: pytest.MonkeyPatch) -> None:
    import types

    from bakar import diagnostics

    monkeypatch.setattr(
        diagnostics.subprocess,
        "run",
        lambda *a, **k: types.SimpleNamespace(stdout="connection refused", stderr="", returncode=1),
    )

    report = diagnostics.probe_cluster(None)

    assert report.reachable is False
    assert report.capacity is None
    assert report.error


@pytest.mark.unit
def test_probe_cluster_surfaces_nonzero_exit_and_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed `sccache --dist-status` invocation is reported unreachable with its
    stderr surfaced, not silently treated as parseable output."""
    import types

    from bakar import diagnostics

    monkeypatch.setattr(
        diagnostics.subprocess,
        "run",
        lambda *a, **k: types.SimpleNamespace(stdout="", stderr="no scheduler configured", returncode=2),
    )

    report = diagnostics.probe_cluster(None)

    assert report.reachable is False
    assert report.capacity is None
    assert "no scheduler configured" in (report.error or "")


@pytest.mark.unit
def test_probe_cluster_reports_sccache_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    from bakar import diagnostics

    def _raise(*_a: Any, **_k: Any) -> None:
        raise FileNotFoundError("sccache")

    monkeypatch.setattr(diagnostics.subprocess, "run", _raise)

    report = diagnostics.probe_cluster(None)

    assert report.reachable is False
    assert "not found" in (report.error or "")


@pytest.mark.unit
def test_probe_cluster_threads_scheduler_url_into_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A supplied scheduler URL is forwarded to the subprocess so
    `sccache --dist-status` queries the requested cluster, not the configured one."""
    import types

    from bakar import diagnostics

    captured: dict[str, Any] = {}

    def _capture(*_a: Any, **k: Any) -> Any:
        captured["env"] = k.get("env")
        return types.SimpleNamespace(
            stdout='{"SchedulerStatus":["http://x/",{"num_servers":1,"num_cpus":1,"in_progress":0}]}',
            stderr="",
            returncode=0,
        )

    monkeypatch.setattr(diagnostics.subprocess, "run", _capture)

    diagnostics.probe_cluster("http://override:10600")

    env = captured["env"]
    assert env is not None
    assert env["SCCACHE_DIST_SCHEDULER_URL"] == "http://override:10600"


@pytest.mark.unit
def test_sccache_class_wraps_rustc_via_non_sccache_stem_shim() -> None:
    """rustc is routed through sccache for cargo recipes, but never as the bare
    `sccache`.

    cc-rs (the `cc` crate used by -sys build scripts) reads RUSTC_WRAPPER and, if
    its file stem is "sccache" or "cachepot", also prepends it to the C compiler.
    In an OE rust build that C compiler is the `target-rust-cc` wrapper script,
    which sccache cannot identify ("Compiler not supported"), so a bare
    RUSTC_WRAPPER=sccache breaks every cargo recipe with a cc-rs C dependency
    (rust-native/lzma-sys, avocadoctl/aws-lc-sys). The class must point
    RUSTC_WRAPPER at a shim whose stem is NOT a cc-rs-recognized wrapper.

    Negative assertion: the broken bare-`sccache` form must be absent, and the
    shim's basename stem must not be in cc-rs's wrapper list - flipping either
    (rename the shim to `sccache`, or set RUSTC_WRAPPER='sccache') fails here.
    """
    from pathlib import PurePosixPath

    text = _sccache_bbclass_text()

    # Routed for cargo recipes, gated on cargo_common (covers app recipes + the
    # rust toolchain), and exported so cargo sees it.
    assert "inherits_class('cargo_common', d)" in text
    assert "RUSTC_WRAPPER" in text
    assert "setVarFlag('RUSTC_WRAPPER', 'export', '1')" in text

    # The broken form that trips cc-rs must never reappear.
    assert "setVar('RUSTC_WRAPPER', 'sccache')" not in text
    assert 'RUSTC_WRAPPER = "sccache"' not in text

    # The shim the class writes and targets: its stem must dodge cc-rs.
    assert "sccache-rustc-shim/rustc-cache" in text
    assert PurePosixPath("rustc-cache").stem not in {"sccache", "cachepot"}

    # The shim just execs the real sccache, and is created on both compile
    # locations (rust-native compiles rustc in do_install, cargo apps in
    # do_compile), so an sstate-restored sibling task cannot leave it missing.
    assert 'exec sccache "$@"' in text
    assert "appendVarFlag('do_compile', 'prefuncs', ' sccache_write_rustc_shim')" in text
    assert "appendVarFlag('do_install', 'prefuncs', ' sccache_write_rustc_shim')" in text


_LOAD_ERROR = (
    "sccache: error: Failed to load config file\n"
    "sccache: caused by: Failed to load toml config file from /home/u/.config/sccache/config\n"
    "sccache: caused by: TOML parse error at line 2, column 17\n"
)


@pytest.mark.unit
@pytest.mark.parametrize(
    "quoted",
    [
        '2 | scheduler_url = "user:s3cret@h"\n  |   ^^^\nurl not http or https',
        '3 | ret@h:1"  # s3cret\n  |   ^\nkey with no value, expected `=`',
        '2 | rewrite_includes_only = "x"\ninvalid type: string "s3cret", expected a boolean',
        '2 | "s3cret" = 1\nunknown field `s3cret`, expected one of `auth`',
        '5 | token = "s3cret\n  |   ^\ninvalid basic string',
    ],
)
def test_sccache_guard_shows_nothing_from_a_config_sccache_cannot_load(
    monkeypatch: pytest.MonkeyPatch, quoted: str
) -> None:
    """sccache repeats the file in the quoted line and in its reason, so neither is shown."""
    status = _completed(rc=2, stderr=_LOAD_ERROR + "  |\n" + quoted)

    out = _run_sccache_guard(monkeypatch, {"SCCACHE_DIST_SCHEDULER_URL": "http://sched.example"}, status=status)

    assert "s3cret" not in out
    assert "h:1" not in out
    assert "sccache could not load its config file (at line 2, column 17)" in out
    assert "run `SCCACHE_CONF=/home/u/.config/sccache/config sccache --show-stats` to read it" in out


@pytest.mark.unit
def test_sccache_guard_shows_nothing_of_a_server_startup_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reason quotes the cache endpoint, in the status check and in the probe compile."""
    failed = _completed(
        rc=2,
        stderr=(
            "sccache: error: Server startup failed: create redis cache failed: ConfigInvalid (permanent) at , "
            "context: { service: redis, endpoint: user:s3 cret@h:bad } => endpoint is invalid"
        ),
    )
    variables = {"SCCACHE_DIST_SCHEDULER_URL": "http://sched.example"}

    unreachable = _run_sccache_guard(monkeypatch, variables, status=failed)
    warned = _run_sccache_guard(monkeypatch, variables, status=_REACHABLE, probe=failed)

    for out in (unreachable, warned):
        assert "cret" not in out
        assert "user" not in out
        assert "h:bad" not in out
        assert "sccache could not start its server" in out
        assert "run `sccache --start-server`" in out
