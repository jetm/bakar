"""Unit tests for bakar.workspace.WorkspaceState properties.

Pins the bsp_family-scoped behavior of `repo_broken` / `needs_full_reinit`:
TI has no `.repo/` manifest semantics, so its manifest-include /
manifests-branch fields are intentionally None and must not be
interpreted as repo corruption. Without this scoping, every TI
`bakar build` would force_init=True, which makes
``oe-layertool-setup.sh -r`` reset every checkout under
``ti/sources/`` - clobbering any manual override (e.g. swapping
the BSP-bundled bitbake for a local fork).
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from bakar.config import DEFAULT_QCOM_MANIFEST, DEFAULT_QCOM_REPO_BRANCH, DEFAULT_QCOM_REPO_URL, BuildConfig
from bakar.workspace import WorkspaceState, detect

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def _ti_state(*, repo_initialized: bool = True) -> WorkspaceState:
    return WorkspaceState(
        bsp_family="ti",
        repo_initialized=repo_initialized,
        sources_populated=True,
        bblayers_present=True,
        repo_manifest_include=None,
        repo_manifests_branch=None,
        requested_manifest="processor-sdk-scarthgap-chromium-11.00.09.04-config_var01.txt",
        requested_branch="scarthgap_11.00.09.04_var01",
    )


def _nxp_state(*, manifest_include: str | None = "imx-6.6.52-2.2.2.xml") -> WorkspaceState:
    return WorkspaceState(
        bsp_family="nxp",
        repo_initialized=True,
        sources_populated=True,
        bblayers_present=True,
        repo_manifest_include=manifest_include,
        repo_manifests_branch="scarthgap",
        requested_manifest="imx-6.6.52-2.2.2.xml",
        requested_branch="scarthgap",
    )


def test_repo_broken_false_on_ti_even_with_no_manifest_include() -> None:
    state = _ti_state()
    assert state.repo_broken is False
    assert state.needs_full_reinit is False


def test_repo_broken_false_on_ti_with_uninitialized_repo() -> None:
    state = _ti_state(repo_initialized=False)
    assert state.repo_broken is False
    assert state.needs_full_reinit is False


def test_repo_broken_true_on_nxp_when_manifest_include_missing() -> None:
    state = _nxp_state(manifest_include=None)
    assert state.repo_broken is True
    assert state.needs_full_reinit is True


def test_repo_broken_false_on_nxp_when_manifest_include_present() -> None:
    state = _nxp_state(manifest_include="imx-6.6.52-2.2.2.xml")
    assert state.repo_broken is False
    assert state.needs_full_reinit is False


def _qcom_cfg(workspace: Path) -> BuildConfig:
    return BuildConfig(
        workspace=workspace,
        bsp_family="qcom",
        machine="exmp-q911",
        distro="qcom-wayland",
        image="qcom-multimedia-image",
        manifest=DEFAULT_QCOM_MANIFEST,
        repo_url=DEFAULT_QCOM_REPO_URL,
        repo_branch=DEFAULT_QCOM_REPO_BRANCH,
    )


def _repo_tree(root: Path, *, manifest: str, branch: str, sources: str) -> None:
    """Write the files ``repo init`` + ``repo sync`` leave under ``root``."""
    (root / ".repo" / "manifests.git").mkdir(parents=True)
    (root / ".repo" / "manifest.xml").write_text(f'<manifest><include name="{manifest}"/></manifest>\n')
    (root / ".repo" / "manifests.git" / "config").write_text(f'[branch "default"]\n\tmerge = refs/heads/{branch}\n')
    marker = root / sources / "poky" / "oe-init-build-env"
    marker.parent.mkdir(parents=True)
    marker.write_text("")


def _synced_qcom(workspace: Path) -> BuildConfig:
    _repo_tree(workspace / "qcom", manifest=DEFAULT_QCOM_MANIFEST, branch=DEFAULT_QCOM_REPO_BRANCH, sources="layers")
    return _qcom_cfg(workspace)


def test_detect_qcom_synced_tree_is_synced_again_without_a_reinit(tmp_path: Path) -> None:
    cfg = _synced_qcom(tmp_path)
    cfg.bblayers_conf.parent.mkdir(parents=True)
    cfg.bblayers_conf.write_text("")

    state = detect(cfg)

    assert state.bsp_family == "qcom"
    assert state.repo_initialized
    assert state.sources_populated
    # Its pins sit in included manifests the drift check does not read.
    assert state.needs_repo_sync
    assert not state.needs_full_reinit
    assert not state.needs_setup_env


@pytest.mark.parametrize("changed", [{"manifest": "qcom-other.xml"}, {"repo_branch": "other"}])
def test_detect_qcom_changed_manifest_or_branch_needs_reinit(tmp_path: Path, changed: dict[str, str]) -> None:
    assert detect(replace(_synced_qcom(tmp_path), **changed)).needs_full_reinit


def test_detect_qcom_ignores_an_nxp_tree_beside_it(tmp_path: Path) -> None:
    cfg = _synced_qcom(tmp_path)
    _repo_tree(tmp_path / "nxp", manifest="imx-6.6.52-2.2.2.xml", branch="scarthgap", sources="sources")

    assert not detect(cfg).needs_full_reinit


def test_detect_qcom_not_initialized_beside_an_nxp_tree(tmp_path: Path) -> None:
    _repo_tree(tmp_path / "nxp", manifest="imx-6.6.52-2.2.2.xml", branch="scarthgap", sources="sources")

    state = detect(_qcom_cfg(tmp_path))

    assert not state.repo_initialized
    assert state.needs_repo_sync
    assert not state.needs_full_reinit


def test_detect_qcom_unreadable_manifest_is_a_broken_repo(tmp_path: Path) -> None:
    cfg = _synced_qcom(tmp_path)
    (tmp_path / "qcom" / ".repo" / "manifest.xml").unlink()

    state = detect(cfg)

    assert state.repo_broken
    assert state.needs_full_reinit


def test_detect_qcom_reports_pinned_sha_drift(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _synced_qcom(tmp_path)
    cfg.manifest_path.parent.mkdir(parents=True)
    cfg.manifest_path.write_text(f'<manifest><project path="layers/poky" revision="{"a" * 40}"/></manifest>')
    heads = {tmp_path / "qcom" / "layers" / "poky": "b" * 40}
    monkeypatch.setattr("bakar.workspace._head_sha", heads.get)

    state = detect(cfg)

    assert state.sha_drift == (("layers/poky", "a" * 40, "b" * 40),)
    assert state.needs_repo_sync
