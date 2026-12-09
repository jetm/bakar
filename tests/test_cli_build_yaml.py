"""Tests for the ``bakar build my.yml`` surface.

Focuses on argument-parsing logic and overlay materialization. The
real ``kas-container build`` invocation is not exercised here - that
path is covered by the smoke tests in the verification section of the
plan, which require a real workspace.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from bakar.config import BuildConfig
from bakar.steps.kas_build import (
    _resolve_user_yaml,
    _setup_meta_avocado_build_dir,
    _write_meta_avocado_wrapper,
    materialize_overlay,
)

if TYPE_CHECKING:
    from bakar.vendor_config import BspFamily

pytestmark = pytest.mark.unit


def _cfg_at(workspace: Path, *, family: BspFamily = "nxp") -> BuildConfig:
    return BuildConfig(
        workspace=workspace,
        bsp_family=family,
        machine="imx95-var-dart",
        distro="fsl-imx-xwayland",
        image="core-image-minimal",
        manifest="imx-6.12.49-2.2.0.xml",
        repo_url="https://example.invalid/repo.git",
        repo_branch="walnascar",
        kas_container_image="jetm/kas-build-env:latest",
    )


def test_kas_yaml_override_resolves_through_property(tmp_path: Path) -> None:
    """When kas_yaml_override is set, cfg.kas_yaml returns it."""
    (tmp_path / "nxp").mkdir()
    user_yaml = tmp_path / "nxp" / "my.yml"
    user_yaml.write_text("machine: imx95-var-dart\n")
    cfg = BuildConfig(
        workspace=tmp_path,
        bsp_family="nxp",
        machine="imx95-var-dart",
        distro="fsl-imx-xwayland",
        image="core-image-minimal",
        manifest="imx-6.12.49-2.2.0.xml",
        repo_url="https://example.invalid/repo.git",
        repo_branch="walnascar",
        kas_container_image="jetm/kas-build-env:latest",
        kas_yaml_override=user_yaml,
    )
    assert cfg.kas_yaml == user_yaml
    assert cfg.default_kas_yaml == tmp_path / "nxp" / "kas-nxp.yml"


def test_kas_yaml_falls_back_to_default(tmp_path: Path) -> None:
    """Without an override, cfg.kas_yaml is the manifest-flow default."""
    cfg = _cfg_at(tmp_path)
    assert cfg.kas_yaml == tmp_path / "nxp" / "kas-nxp.yml"


def test_default_kas_yaml_is_bsp_specific(tmp_path: Path) -> None:
    nxp_cfg = _cfg_at(tmp_path, family="nxp")
    ti_cfg = _cfg_at(tmp_path, family="ti")
    assert nxp_cfg.default_kas_yaml.name == "kas-nxp.yml"
    assert ti_cfg.default_kas_yaml.name == "kas-ti.yml"
    assert nxp_cfg.default_kas_yaml.parent.name == "nxp"
    assert ti_cfg.default_kas_yaml.parent.name == "ti"


def test_resolve_user_yaml_under_bsp_root(tmp_path: Path) -> None:
    """A YAML inside bsp_root is accepted and returned relative."""
    (tmp_path / "nxp").mkdir()
    user_yaml = tmp_path / "nxp" / "my-build.yml"
    user_yaml.write_text("machine: imx95-var-dart\n")
    cfg = _cfg_at(tmp_path)
    rel = _resolve_user_yaml(cfg, user_yaml)
    assert rel == Path("my-build.yml")


def test_resolve_user_yaml_outside_bsp_root_rejects(tmp_path: Path) -> None:
    """A YAML outside bsp_root is rejected with a clear error."""
    (tmp_path / "nxp").mkdir()
    (tmp_path / "varis").mkdir()
    outside_yaml = tmp_path / "varis" / "my-build.yml"
    outside_yaml.write_text("machine: imx95-var-dart\n")
    cfg = _cfg_at(tmp_path)
    with pytest.raises(RuntimeError, match="outside bsp_root"):
        _resolve_user_yaml(cfg, outside_yaml)


def test_materialize_overlay_copies_file(tmp_path: Path) -> None:
    """materialize_overlay copies the source under .bakar/overlays/."""
    (tmp_path / "nxp").mkdir()
    overlays_dir = tmp_path / "external-overlays"
    overlays_dir.mkdir()
    overlay_src = overlays_dir / "bakar-tuning-nxp.yml"
    overlay_src.write_text("header:\n  version: 21\n")

    cfg = _cfg_at(tmp_path)
    rel = materialize_overlay(cfg, overlay_src)

    assert rel == Path(".bakar") / "overlays" / "bakar-tuning-nxp.yml"
    dest = cfg.bsp_root / rel
    assert dest.is_file()
    assert not dest.is_symlink()
    assert dest.read_text() == overlay_src.read_text()


def test_materialize_overlay_idempotent(tmp_path: Path) -> None:
    """Calling twice yields the same destination with current content."""
    (tmp_path / "nxp").mkdir()
    overlay_src = tmp_path / "ext" / "bakar-tuning-nxp.yml"
    overlay_src.parent.mkdir()
    overlay_src.write_text("header:\n  version: 21\n")

    cfg = _cfg_at(tmp_path)
    rel1 = materialize_overlay(cfg, overlay_src)
    rel2 = materialize_overlay(cfg, overlay_src)
    assert rel1 == rel2

    dest = cfg.bsp_root / rel1
    assert dest.read_text() == overlay_src.read_text()


def test_materialize_overlay_refreshes_content(tmp_path: Path) -> None:
    """Subsequent calls overwrite the destination with the latest source."""
    (tmp_path / "nxp").mkdir()
    overlay_src_a = tmp_path / "a" / "bakar-tuning-nxp.yml"
    overlay_src_b = tmp_path / "b" / "bakar-tuning-nxp.yml"
    overlay_src_a.parent.mkdir()
    overlay_src_b.parent.mkdir()
    overlay_src_a.write_text("header:\n  version: 21\n# from A\n")
    overlay_src_b.write_text("header:\n  version: 21\n# from B\n")

    cfg = _cfg_at(tmp_path)
    materialize_overlay(cfg, overlay_src_a)
    materialize_overlay(cfg, overlay_src_b)

    dest = cfg.bsp_root / ".bakar" / "overlays" / "bakar-tuning-nxp.yml"
    assert dest.read_text() == overlay_src_b.read_text()


def test_materialize_overlay_replaces_existing_symlink(tmp_path: Path) -> None:
    """Stale symlinks from earlier bakar versions are replaced with copies."""
    (tmp_path / "nxp").mkdir()
    overlay_src = tmp_path / "ext" / "bakar-tuning-nxp.yml"
    overlay_src.parent.mkdir()
    overlay_src.write_text("header:\n  version: 21\n")

    cfg = _cfg_at(tmp_path)
    overlay_dir = cfg.bsp_root / ".bakar" / "overlays"
    overlay_dir.mkdir(parents=True)
    stale_target = tmp_path / "stale.yml"
    stale_target.write_text("# stale\n")
    (overlay_dir / "bakar-tuning-nxp.yml").symlink_to(stale_target)

    materialize_overlay(cfg, overlay_src)

    dest = overlay_dir / "bakar-tuning-nxp.yml"
    assert not dest.is_symlink()
    assert dest.read_text() == overlay_src.read_text()


# ---------------------------------------------------------------------------
# Generic mode (BYO without NXP/TI markers)
# ---------------------------------------------------------------------------


def test_bsp_root_is_a_sibling_build_dir_for_an_entry_yaml_beside_meta_avocado(
    tmp_path: Path,
) -> None:
    """A source entry YAML in a repo beside meta-avocado gets its own build dir.

    Only the *generated* build YAML sits in the directory kas should run from.
    A source YAML never does, wherever its repo is - putting the build tree
    inside that repo would leave tmp/ and the deploy dirs sitting in someone's
    checkout.
    """
    (tmp_path / "meta-avocado" / "kas").mkdir(parents=True)
    private = tmp_path / "meta-avocado-cve"
    private.mkdir()
    entry = private / "qemuarm64-sbom-cve.yml"
    entry.write_text("header:\n  version: 16\n")

    cfg = BuildConfig(
        workspace=tmp_path,
        bsp_family="generic",
        machine="generic",
        distro="generic",
        image="generic",
        manifest="",
        repo_url="",
        repo_branch="",
        kas_container_image="kasproject/kas:latest",
        kas_yaml_override=entry,
    )

    assert cfg.bsp_root == tmp_path / "build-qemuarm64-sbom-cve"


def test_bsp_root_is_its_own_dir_for_a_generated_build_yaml(tmp_path: Path) -> None:
    """The generated build YAML already sits in its build dir; keep it there."""
    (tmp_path / "meta-avocado" / "kas").mkdir(parents=True)
    build_dir = tmp_path / "build-qemuarm64-sbom-cve"
    build_dir.mkdir()
    generated = build_dir / "avocado-bakar.yml"
    generated.write_text("header:\n  version: 16\n")

    cfg = BuildConfig(
        workspace=tmp_path,
        bsp_family="generic",
        machine="generic",
        distro="generic",
        image="generic",
        manifest="",
        repo_url="",
        repo_branch="",
        kas_container_image="kasproject/kas:latest",
        kas_yaml_override=generated,
    )

    assert cfg.bsp_root == build_dir


def test_generic_bsp_root_is_yaml_parent(tmp_path: Path) -> None:
    """Generic mode falls back to the YAML's parent dir as bsp_root."""
    pilots = tmp_path / "pilots" / "0005-hardening"
    pilots.mkdir(parents=True)
    user_yaml = pilots / "kas.yml"
    user_yaml.write_text("machine: qemuarm64\n")

    cfg = BuildConfig(
        workspace=tmp_path,
        bsp_family="generic",
        machine="generic",
        distro="generic",
        image="generic",
        manifest="",
        repo_url="",
        repo_branch="",
        kas_container_image="kasproject/kas:latest",
        kas_yaml_override=user_yaml,
    )
    assert cfg.bsp_root == pilots
    assert cfg.kas_yaml == user_yaml


def test_generic_resolve_accepts_minimal_args(tmp_path: Path) -> None:
    """resolve() with bsp_family='generic' fills sensible inert defaults."""
    from bakar.config import ResolveRequest, resolve

    pilots = tmp_path / "pilot"
    pilots.mkdir()
    yaml = pilots / "kas.yml"
    yaml.write_text("machine: qemuarm64\n")

    cfg = resolve(ResolveRequest(workspace=tmp_path, bsp_family="generic", kas_yaml=yaml))

    assert cfg.bsp_family == "generic"
    assert cfg.bsp_root == pilots.resolve()
    assert cfg.kas_yaml == yaml.resolve()
    # The YAML declares a machine, so resolve() reads it rather than falling back
    # to the family default. This assertion used to read "generic": resolve()
    # ignored the YAML and only `build` derived the machine, by threading
    # machine_from_yaml() into its own BSPSpec. Every other command therefore
    # resolved a different machine - and, because the tmpdir is keyed on it, a
    # different TMPDIR - than the build it was following up on. See
    # tests/test_config_machine_from_yaml.py for the degenerate case that still
    # yields "generic": no kas YAML at all, where there is nothing to read.
    assert cfg.machine == "qemuarm64"
    assert cfg.manifest == ""
    assert cfg.repo_branch == ""


def test_generic_materialize_overlay_under_yaml_parent(tmp_path: Path) -> None:
    """For generic builds the overlay symlink lands next to the user's YAML."""
    pilots = tmp_path / "pilot"
    pilots.mkdir()
    yaml = pilots / "kas.yml"
    yaml.write_text("machine: qemuarm64\n")

    overlay_src = tmp_path / "ext" / "bakar-tuning-generic.yml"
    overlay_src.parent.mkdir()
    overlay_src.write_text("header:\n  version: 21\n")

    cfg = BuildConfig(
        workspace=tmp_path,
        bsp_family="generic",
        machine="generic",
        distro="generic",
        image="generic",
        manifest="",
        repo_url="",
        repo_branch="",
        kas_container_image="kasproject/kas:latest",
        kas_yaml_override=yaml,
    )

    rel = materialize_overlay(cfg, overlay_src)

    assert rel == Path(".bakar") / "overlays" / "bakar-tuning-generic.yml"
    dest = pilots / ".bakar" / "overlays" / "bakar-tuning-generic.yml"
    assert dest.is_file()
    assert not dest.is_symlink()
    assert dest.read_text() == overlay_src.read_text()


def test_generic_resolve_user_yaml_relative_to_yaml_parent(tmp_path: Path) -> None:
    """The user's YAML resolves to a flat filename in generic mode."""
    pilots = tmp_path / "pilot"
    pilots.mkdir()
    yaml = pilots / "kas.yml"
    yaml.write_text("machine: qemuarm64\n")

    cfg = BuildConfig(
        workspace=tmp_path,
        bsp_family="generic",
        machine="generic",
        distro="generic",
        image="generic",
        manifest="",
        repo_url="",
        repo_branch="",
        kas_container_image="kasproject/kas:latest",
        kas_yaml_override=yaml,
    )

    rel = _resolve_user_yaml(cfg, yaml)
    assert rel == Path("kas.yml")


# ---------------------------------------------------------------------------
# Vendor config startup integration
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# meta-avocado build layout
# ---------------------------------------------------------------------------


def _meta_avocado_cfg(sources: Path) -> BuildConfig:
    """Create a BuildConfig that mimics a real meta-avocado generic build."""
    yaml_path = sources / "meta-avocado" / "kas" / "machine" / "qemux86-64.yml"
    return BuildConfig(
        workspace=sources,
        bsp_family="generic",
        machine="generic",
        distro="generic",
        image="generic",
        manifest="",
        repo_url="",
        repo_branch="",
        kas_container_image="kasproject/kas:latest",
        kas_yaml_override=yaml_path.resolve(),
    )


def test_meta_avocado_is_detected(tmp_path: Path) -> None:
    sources = tmp_path / "sources"
    (sources / "meta-avocado" / "kas" / "machine").mkdir(parents=True)
    (sources / "meta-avocado" / "kas" / "machine" / "qemux86-64.yml").write_text("machine: avocado-qemux86-64\n")
    cfg = _meta_avocado_cfg(sources)
    assert cfg.is_meta_avocado is True


def test_meta_avocado_bsp_root_is_build_dir(tmp_path: Path) -> None:
    sources = tmp_path / "sources"
    (sources / "meta-avocado" / "kas" / "machine").mkdir(parents=True)
    (sources / "meta-avocado" / "kas" / "machine" / "qemux86-64.yml").write_text("machine: avocado-qemux86-64\n")
    cfg = _meta_avocado_cfg(sources)
    assert cfg.bsp_root == sources / "build-qemux86-64"


def test_meta_avocado_resolve_user_yaml_via_symlink(tmp_path: Path) -> None:
    sources = tmp_path / "sources"
    (sources / "meta-avocado" / "kas" / "machine").mkdir(parents=True)
    (sources / "meta-avocado" / "kas" / "machine" / "qemux86-64.yml").write_text("machine: avocado-qemux86-64\n")
    cfg = _meta_avocado_cfg(sources)
    yaml = sources / "meta-avocado" / "kas" / "machine" / "qemux86-64.yml"
    rel = _resolve_user_yaml(cfg, yaml)
    assert rel == Path("meta-avocado") / "kas" / "machine" / "qemux86-64.yml"


def test_setup_meta_avocado_build_dir_creates_dir(tmp_path: Path) -> None:
    sources = tmp_path / "sources"
    (sources / "meta-avocado" / "kas" / "machine").mkdir(parents=True)
    (sources / "meta-avocado" / "kas" / "machine" / "qemux86-64.yml").write_text("machine: avocado-qemux86-64\n")
    cfg = _meta_avocado_cfg(sources)
    _setup_meta_avocado_build_dir(cfg)
    build_dir = sources / "build-qemux86-64"
    assert build_dir.is_dir()


def test_setup_meta_avocado_build_dir_idempotent(tmp_path: Path) -> None:
    sources = tmp_path / "sources"
    (sources / "meta-avocado" / "kas" / "machine").mkdir(parents=True)
    (sources / "meta-avocado" / "kas" / "machine" / "qemux86-64.yml").write_text("machine: avocado-qemux86-64\n")
    cfg = _meta_avocado_cfg(sources)
    _setup_meta_avocado_build_dir(cfg)
    _setup_meta_avocado_build_dir(cfg)  # second call must not raise
    assert (sources / "build-qemux86-64").is_dir()


def test_write_meta_avocado_wrapper(tmp_path: Path) -> None:
    import yaml as _yaml

    sources = tmp_path / "sources"
    kas_yaml = sources / "meta-avocado" / "kas" / "machine" / "qemux86-64.yml"
    kas_yaml.parent.mkdir(parents=True)
    kas_yaml.write_text("machine: avocado-qemux86-64\n")
    cfg = _meta_avocado_cfg(sources)
    _setup_meta_avocado_build_dir(cfg)
    wrapper = _write_meta_avocado_wrapper(cfg, kas_yaml)
    assert wrapper == cfg.bsp_root / "avocado-wrapper.yml"
    data = _yaml.safe_load(wrapper.read_text())
    includes = data["header"]["includes"]
    assert includes[0] == {"repo": "meta-avocado", "file": "kas/machine/qemux86-64.yml"}
    assert len(includes) == 1
    assert data["repos"]["meta-avocado"]["path"] == "meta-avocado"


def test_vendor_config_bad_entry_exits_code_2(monkeypatch: pytest.MonkeyPatch) -> None:
    """When load_vendors() raises ValueError, the CLI exits with code 2."""
    from unittest.mock import patch

    from typer.testing import CliRunner

    import bakar.commands._app as cli_module
    from bakar.cli import app

    # Reset the cached vendors so _get_vendors() runs fresh.
    cli_module._VENDORS = None

    runner = CliRunner()
    with patch("bakar.commands._app.load_vendors", side_effect=ValueError("bad entry")):
        result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 2
    assert "bad entry" in result.output
