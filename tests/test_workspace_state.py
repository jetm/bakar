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

import subprocess
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from bakar.bsp_model import get_model
from bakar.commands._build_flavors import _preview_sync_and_setup, _sync_and_setup
from bakar.commands.sync import _run_sync_body
from bakar.config import DEFAULT_QCOM_MANIFEST, DEFAULT_QCOM_REPO_BRANCH, DEFAULT_QCOM_REPO_URL, BuildConfig
from bakar.steps.qcom_setup_env import SetupEnvError
from bakar.workspace import WorkspaceState, detect

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from bakar.bsp_model import BspModel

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


_TI_OLD = "processor-sdk-scarthgap-chromium-11.00.09.04-config_var01.txt"
_TI_NEW = "processor-sdk-scarthgap-chromium-11.00.09.04-config_var02.txt"
_NXP = "imx-6.6.52-2.2.2.xml"


def _ti_cfg(workspace: Path, *, recorded: str | None) -> BuildConfig:
    """A populated TI tree last set up from ``recorded``, now asked for ``_TI_NEW``."""
    ti = workspace / "ti"
    configs = ti / "oe-layertool" / "configs" / "variscite"
    configs.mkdir(parents=True)
    (configs / _TI_NEW).write_text("")
    (ti / "oe-layertool" / "oe-layertool-setup.sh").write_text("")
    (ti / "sources" / "oe-core").mkdir(parents=True)
    (ti / "sources" / "oe-core" / "oe-init-build-env").write_text("")
    (ti / "build" / "conf").mkdir(parents=True)
    (ti / "build" / "conf" / "bblayers.conf").write_text("")
    (ti / "build" / "conf" / "local.conf").write_text('MACHINE = "old-machine"\nDISTRO = "old-distro"\n')
    if recorded is not None:
        (ti / "conf").mkdir()
        (ti / "conf" / "active-config.txt").write_text(recorded)
    return BuildConfig(
        workspace=workspace,
        bsp_family="ti",
        machine="new-machine",
        distro="new-distro",
        image="var-thin-image",
        manifest=_TI_NEW,
        repo_url="",
        repo_branch="master_var01",
    )


def test_detect_ti_changed_config_syncs_without_a_reinit(tmp_path: Path) -> None:
    state = detect(_ti_cfg(tmp_path, recorded=_TI_OLD + "\n"))

    assert state.needs_repo_sync
    assert state.needs_setup_env
    # A re-init passes ``-r``, which resets the layers hard.
    assert not state.needs_full_reinit
    assert state.drift_reasons == [f"config {_TI_OLD!r} -> {_TI_NEW!r}"]


@pytest.mark.parametrize("recorded", [_TI_NEW + "\n", None, "\n"], ids=["same", "missing", "empty"])
def test_detect_ti_same_or_unrecorded_config_is_synced(tmp_path: Path, recorded: str | None) -> None:
    state = detect(_ti_cfg(tmp_path, recorded=recorded))

    assert not state.needs_repo_sync
    assert not state.needs_setup_env
    assert state.drift_reasons == []


def test_detect_ti_undecodable_record_is_not_stale(tmp_path: Path) -> None:
    cfg = _ti_cfg(tmp_path, recorded=_TI_OLD)
    (tmp_path / "ti" / "conf" / "active-config.txt").write_bytes(b"\xff\xfe")

    assert not detect(cfg).needs_repo_sync


@pytest.fixture
def layertool_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Record the setup script's argv instead of running it."""
    calls: list[list[str]] = []

    def _run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("bakar.steps.ti_layertool.subprocess.run", _run)
    return calls


def _assert_ti_switched(workspace: Path, calls: list[list[str]]) -> None:
    assert len(calls) == 1
    assert "./oe-layertool-setup.sh" in calls[0]
    assert "-r" not in calls[0]
    local_conf = (workspace / "ti" / "build" / "conf" / "local.conf").read_text()
    assert local_conf == 'MACHINE = "new-machine"\nDISTRO = "new-distro"\n'
    assert (workspace / "ti" / "conf" / "active-config.txt").read_text() == _TI_NEW + "\n"


def test_sync_ti_changed_config_reruns_the_script_and_setup(
    tmp_path: Path,
    layertool_calls: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = _ti_cfg(tmp_path, recorded=_TI_OLD)
    monkeypatch.setattr("bakar.commands._doctor_gate._run_doctor_gate", lambda *_a, **_k: None)

    _run_sync_body(cfg, MagicMock(), bsp=get_model("ti"), family="ti", effective_show_layers=False)

    _assert_ti_switched(tmp_path, layertool_calls)
    printed = "".join(capsys.readouterr().err.split())
    assert f"config'{_TI_OLD}'->'{_TI_NEW}'" in printed


def _flavor_ctx(family: str, *, skip_sync: bool = False) -> Any:
    return SimpleNamespace(family=family, skip_sync=skip_sync)


def test_build_ti_changed_config_reruns_the_script_and_setup(
    tmp_path: Path, layertool_calls: list[list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _ti_cfg(tmp_path, recorded=_TI_OLD)

    _sync_and_setup(cfg, MagicMock(), _flavor_ctx("ti"), get_model("ti"))

    _assert_ti_switched(tmp_path, layertool_calls)
    printed = "".join(capsys.readouterr().err.split())
    assert f"config'{_TI_OLD}'->'{_TI_NEW}'" in printed


def test_build_ti_first_sync_sets_machine_although_the_script_writes_bblayers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _ti_cfg(tmp_path, recorded=None)
    cfg.bblayers_conf.unlink()
    (tmp_path / "ti" / "sources" / "oe-core" / "oe-init-build-env").unlink()

    def _run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        (tmp_path / "ti" / "sources" / "oe-core" / "oe-init-build-env").write_text("")
        cfg.bblayers_conf.write_text("")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("bakar.steps.ti_layertool.subprocess.run", _run)

    _sync_and_setup(cfg, MagicMock(), _flavor_ctx("ti"), get_model("ti"))

    assert 'MACHINE = "new-machine"' in cfg.bblayers_conf.with_name("local.conf").read_text()


def _ti_sync_body(cfg: BuildConfig, bsp: BspModel) -> None:
    _run_sync_body(cfg, MagicMock(), bsp=bsp, family="ti", effective_show_layers=False)


def _ti_build_steps(cfg: BuildConfig, bsp: BspModel) -> None:
    _sync_and_setup(cfg, MagicMock(), _flavor_ctx("ti"), bsp)


@pytest.fixture(params=[_ti_sync_body, _ti_build_steps], ids=["sync", "build"])
def ti_run(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Callable[[BuildConfig, BspModel], None]:
    """The sync and setup steps of each command that has them."""
    monkeypatch.setattr("bakar.commands._doctor_gate._run_doctor_gate", lambda *_a, **_k: None)
    return request.param


def _boom(*_args: object, **_kwargs: object) -> None:
    raise RuntimeError("boom")


@pytest.mark.parametrize("recorded", [_TI_OLD, None], ids=["switch", "first-sync"])
def test_ti_failed_setup_is_retried(
    tmp_path: Path,
    layertool_calls: list[list[str]],
    ti_run: Callable[[BuildConfig, BspModel], None],
    recorded: str | None,
) -> None:
    cfg = _ti_cfg(tmp_path, recorded=recorded)
    if recorded is None:
        # The fake script leaves the configuration files that are already there.
        (tmp_path / "ti" / "sources" / "oe-core" / "oe-init-build-env").unlink()
        cfg.bblayers_conf.unlink()

        def _populate(cfg: BuildConfig, log: Any, *, force_init: bool = False) -> None:
            (tmp_path / "ti" / "sources" / "oe-core" / "oe-init-build-env").write_text("")
            cfg.bblayers_conf.write_text("")
            get_model("ti").sync_step(cfg, log, force_init=force_init)

        failing = replace(get_model("ti"), sync_step=_populate, setup_env_step=_boom)
    else:
        failing = replace(get_model("ti"), setup_env_step=_boom)

    with pytest.raises(RuntimeError, match="boom"):
        ti_run(cfg, failing)

    state = detect(cfg)
    assert state.needs_repo_sync
    assert state.needs_setup_env
    assert not state.needs_full_reinit

    layertool_calls.clear()
    ti_run(cfg, get_model("ti"))

    _assert_ti_switched(tmp_path, layertool_calls)
    assert not detect(cfg).needs_repo_sync


def test_ti_failed_script_is_retried_for_the_old_config_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ti_run: Callable[[BuildConfig, BspModel], None]
) -> None:
    """The script moves the layers one by one, so after a failure they match neither config."""
    cfg = _ti_cfg(tmp_path, recorded=_TI_OLD)
    monkeypatch.setattr("bakar.steps.ti_layertool.subprocess.run", _boom)

    with pytest.raises(RuntimeError, match="boom"):
        ti_run(cfg, get_model("ti"))

    assert detect(cfg).needs_repo_sync
    assert detect(replace(cfg, manifest=_TI_OLD)).needs_repo_sync


def test_ti_sync_with_an_existing_bblayers_still_runs_setup(
    tmp_path: Path, ti_run: Callable[[BuildConfig, BspModel], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The script replaces ``local.conf`` on every run, also when only the sources were missing."""
    cfg = _ti_cfg(tmp_path, recorded=_TI_NEW)
    marker = tmp_path / "ti" / "sources" / "oe-core" / "oe-init-build-env"
    marker.unlink()
    calls: list[list[str]] = []

    def _run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        marker.write_text("")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("bakar.steps.ti_layertool.subprocess.run", _run)

    ti_run(cfg, get_model("ti"))

    _assert_ti_switched(tmp_path, calls)


def test_ti_rerun_is_refused_over_local_layer_commits(
    tmp_path: Path, ti_run: Callable[[BuildConfig, BspModel], None]
) -> None:
    cfg = _ti_cfg(tmp_path, recorded=_TI_NEW)
    cfg.bblayers_conf.unlink()
    layer = tmp_path / "ti" / "sources" / "meta-mine"
    layer.mkdir()
    for args in (
        ["init", "-q"],
        ["-c", "user.name=t", "-c", "user.email=t@e", "commit", "-q", "--allow-empty", "-m", "x"],
    ):
        subprocess.run(["git", "-C", str(layer), *args], check=True)

    with pytest.raises(SetupEnvError, match="local commits in meta-mine"):
        ti_run(cfg, get_model("ti"))


_CONF_FILES = ("local.conf", "bblayers.conf")


@pytest.mark.parametrize("removed", [("local.conf",), ("bblayers.conf",), _CONF_FILES])
def test_ti_missing_conf_reruns_the_script_and_setup(
    tmp_path: Path,
    ti_run: Callable[[BuildConfig, BspModel], None],
    monkeypatch: pytest.MonkeyPatch,
    removed: tuple[str, ...],
) -> None:
    """A clean removes the build directory and leaves the sources and the recorded config."""
    cfg = _ti_cfg(tmp_path, recorded=_TI_NEW)
    conf = cfg.bblayers_conf.parent
    for name in removed:
        (conf / name).unlink()
    if removed == _CONF_FILES:
        conf.rmdir()
        conf.parent.rmdir()
    calls: list[list[str]] = []

    def _run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        conf.mkdir(parents=True, exist_ok=True)
        (conf / "local.conf").write_text('MACHINE = "old-machine"\nDISTRO = "old-distro"\n')
        (conf / "bblayers.conf").write_text("")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("bakar.steps.ti_layertool.subprocess.run", _run)
    state = detect(cfg)
    assert state.needs_repo_sync
    assert state.missing_conf == removed
    # A re-init passes ``-r``, which resets the layers hard.
    assert not state.needs_full_reinit

    ti_run(cfg, get_model("ti"))

    _assert_ti_switched(tmp_path, calls)
    assert not detect(cfg).needs_repo_sync


def test_build_ti_skip_sync_does_not_run_the_script_for_a_missing_conf(
    tmp_path: Path, layertool_calls: list[list[str]]
) -> None:
    cfg = _ti_cfg(tmp_path, recorded=_TI_NEW)
    cfg.bblayers_conf.with_name("local.conf").unlink()

    _sync_and_setup(cfg, MagicMock(), _flavor_ctx("ti", skip_sync=True), get_model("ti"))

    assert layertool_calls == []


def test_build_ti_skip_sync_does_not_complete_an_interrupted_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _ti_cfg(tmp_path, recorded=_TI_OLD)
    monkeypatch.setattr("bakar.steps.ti_layertool.subprocess.run", _boom)
    with pytest.raises(RuntimeError, match="boom"):
        _sync_and_setup(cfg, MagicMock(), _flavor_ctx("ti"), get_model("ti"))

    _sync_and_setup(cfg, MagicMock(), _flavor_ctx("ti", skip_sync=True), get_model("ti"))

    assert detect(cfg).needs_repo_sync


def test_build_ti_skip_sync_leaves_the_layers_of_a_changed_config(
    tmp_path: Path, layertool_calls: list[list[str]]
) -> None:
    cfg = _ti_cfg(tmp_path, recorded=_TI_OLD)

    _sync_and_setup(cfg, MagicMock(), _flavor_ctx("ti", skip_sync=True), get_model("ti"))

    assert layertool_calls == []
    assert (tmp_path / "ti" / "conf" / "active-config.txt").read_text() == _TI_OLD


def test_build_ti_preview_of_a_changed_config_announces_sync_and_setup(
    tmp_path: Path, layertool_calls: list[list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _ti_cfg(tmp_path, recorded=_TI_OLD)
    log = MagicMock()

    _preview_sync_and_setup(cfg, log, _flavor_ctx("ti"))

    skips = {call.args[0]: call.kwargs["reason"] for call in log.step_skip.call_args_list}
    assert skips == {
        "ti_layertool": "dry run, would run:",
        "setup_env": f"dry run, would configure {cfg.bblayers_conf.parent}",
    }
    assert "oe-layertool-setup.sh" in capsys.readouterr().err
    assert layertool_calls == []
    assert (tmp_path / "ti" / "conf" / "active-config.txt").read_text() == _TI_OLD


def test_build_ti_preview_announces_setup_when_only_the_sources_are_missing(tmp_path: Path) -> None:
    cfg = _ti_cfg(tmp_path, recorded=_TI_NEW)
    (tmp_path / "ti" / "sources" / "oe-core" / "oe-init-build-env").unlink()
    log = MagicMock()

    _preview_sync_and_setup(cfg, log, _flavor_ctx("ti"))

    assert log.step_skip.call_args.kwargs["reason"] == f"dry run, would configure {cfg.bblayers_conf.parent}"


def _synced_nxp(workspace: Path, *, listed: list[str] | None) -> BuildConfig:
    """An NXP tree with two pinned projects, only ``sources/poky`` checked out."""
    root = workspace / "nxp"
    _repo_tree(root, manifest=_NXP, branch="scarthgap", sources="sources")
    (root / "sources" / "poky" / ".git").mkdir()
    if listed is not None:
        (root / ".repo" / "project.list").write_text("\n".join(listed) + "\n")
    cfg = BuildConfig(
        workspace=workspace,
        bsp_family="nxp",
        machine="imx8mp-var-dart",
        distro="fsl-imx-xwayland",
        image="var-thin-image",
        manifest=_NXP,
        repo_url="",
        repo_branch="scarthgap",
    )
    cfg.manifest_path.parent.mkdir(parents=True)
    cfg.manifest_path.write_text(
        f'<manifest><project path="sources/poky" revision="{"a" * 40}"/>'
        f'<project path="sources/meta-imx/" revision="{"a" * 40}"/></manifest>'
    )
    cfg.bblayers_conf.parent.mkdir(parents=True)
    cfg.bblayers_conf.write_text("")
    return cfg


@pytest.mark.parametrize("listed", [["sources/meta-imx", "sources/poky"], None], ids=["listed", "no-list"])
def test_detect_nxp_missing_selected_project_needs_a_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, listed: list[str] | None
) -> None:
    monkeypatch.setattr("bakar.workspace._head_sha", lambda _path: "a" * 40)

    state = detect(_synced_nxp(tmp_path, listed=listed))

    assert state.needs_repo_sync
    assert not state.needs_full_reinit
    assert state.drift_reasons == ["1 manifest project(s) not checked out"]


def test_detect_nxp_unselected_project_does_not_need_a_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bakar.workspace._head_sha", lambda _path: "a" * 40)

    state = detect(_synced_nxp(tmp_path, listed=["sources/poky"]))

    assert not state.needs_repo_sync
    assert state.drift_reasons == []


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("git", 5), OSError("no git"), None])
def test_detect_nxp_git_failure_does_not_need_a_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception | None
) -> None:
    cfg = _synced_nxp(tmp_path, listed=None)
    (tmp_path / "nxp" / "sources" / "meta-imx" / ".git").mkdir(parents=True)
    failed = subprocess.CompletedProcess(["git"], 128, "", "fatal")
    monkeypatch.setattr("bakar.workspace.subprocess.run", MagicMock(side_effect=error, return_value=failed))

    assert not detect(cfg).needs_repo_sync


def _nxp_with_tag_pinned_layer(workspace: Path, *, listed: list[str] | None) -> tuple[BuildConfig, Path]:
    """An NXP tree with both SHA pins checked out, and the path of a tag-pinned layer that is not there."""
    cfg = _synced_nxp(workspace, listed=listed)
    (workspace / "nxp" / "sources" / "meta-imx" / ".git").mkdir(parents=True)
    tagged = '<project path="sources/meta-tagged" revision="refs/tags/v1"/></manifest>'
    cfg.manifest_path.write_text(cfg.manifest_path.read_text().replace("</manifest>", tagged))
    return cfg, workspace / "nxp" / "sources" / "meta-tagged"


# The blank line must not count as a project.
_ALL_LISTED = ["", "sources/meta-imx", "sources/meta-tagged", "sources/poky", "  "]


@pytest.mark.parametrize("empty_dir", [False, True], ids=["absent", "empty"])
def test_detect_nxp_tag_pinned_layer_without_files_needs_a_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, empty_dir: bool
) -> None:
    monkeypatch.setattr("bakar.workspace._head_sha", lambda _path: "a" * 40)
    cfg, layer = _nxp_with_tag_pinned_layer(tmp_path, listed=_ALL_LISTED)
    if empty_dir:
        layer.mkdir()

    state = detect(cfg)

    assert state.missing_projects == ("sources/meta-tagged",)
    assert state.needs_repo_sync
    assert not state.needs_full_reinit


def test_detect_nxp_reports_pinned_and_tag_pinned_layers_once_each(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("bakar.workspace._head_sha", lambda _path: "a" * 40)
    cfg, _ = _nxp_with_tag_pinned_layer(tmp_path, listed=_ALL_LISTED)
    pinned = tmp_path / "nxp" / "sources" / "meta-imx"
    (pinned / ".git").rmdir()
    pinned.rmdir()

    # The manifest spells the pinned path with a trailing slash, project.list does not.
    assert detect(cfg).missing_projects == ("sources/meta-imx/", "sources/meta-tagged")


@pytest.mark.parametrize("listed", [["sources/meta-imx", "sources/poky"], None], ids=["not-listed", "no-list"])
def test_detect_nxp_tag_pinned_layer_not_listed_does_not_need_a_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, listed: list[str] | None
) -> None:
    monkeypatch.setattr("bakar.workspace._head_sha", lambda _path: "a" * 40)
    cfg, _ = _nxp_with_tag_pinned_layer(tmp_path, listed=listed)

    assert not detect(cfg).needs_repo_sync


@pytest.mark.parametrize("kind", ["plain-copy", "link", "link-to-empty", "dangling-link", "file", "unreadable"])
def test_detect_nxp_replaced_tag_pinned_layer_does_not_need_a_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """A forced sync overwrites files, so a layer the user replaced must not start one."""
    monkeypatch.setattr("bakar.workspace._head_sha", lambda _path: "a" * 40)
    cfg, layer = _nxp_with_tag_pinned_layer(tmp_path, listed=_ALL_LISTED)
    target = tmp_path / "elsewhere"
    if kind == "plain-copy":
        (layer / "conf").mkdir(parents=True)
    elif kind == "link":
        (target / "conf").mkdir(parents=True)
        layer.symlink_to(target)
    elif kind == "link-to-empty":
        target.mkdir()
        layer.symlink_to(target)
    elif kind == "dangling-link":
        layer.symlink_to(target)
    elif kind == "file":
        layer.write_text("")
    else:
        layer.mkdir()
        monkeypatch.setattr("bakar.workspace.os.scandir", MagicMock(side_effect=PermissionError))

    state = detect(cfg)

    assert state.missing_projects == ()
    assert not state.needs_repo_sync


@pytest.mark.parametrize("family", ["nxp", "qcom"])
@pytest.mark.parametrize("populated", [True, False], ids=["populated", "unpopulated"])
def test_manifest_read_error_is_recorded_only_with_sources_and_does_not_need_a_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, family: str, *, populated: bool
) -> None:
    monkeypatch.setattr("bakar.workspace._head_sha", lambda _path: "a" * 40)
    if family == "nxp":
        cfg = _synced_nxp(tmp_path, listed=["sources/poky"])
    else:
        cfg = _synced_qcom(tmp_path)
        cfg.manifest_path.parent.mkdir(parents=True)
        cfg.bblayers_conf.parent.mkdir(parents=True)
        cfg.bblayers_conf.write_text("")
    cfg.manifest_path.write_text("<manifest/>")
    if not populated:
        layers = "sources" if family == "nxp" else "layers"
        (tmp_path / family / layers / "poky" / "oe-init-build-env").unlink()
    readable = detect(cfg)
    cfg.manifest_path.write_text("<manifest><project")

    state = detect(cfg)

    assert readable.manifest_error is None
    if populated:
        assert state.manifest_error is not None
        assert state.manifest_error.startswith(f"cannot read manifest {cfg.manifest_path}: ")
        assert state.drift_reasons == [state.manifest_error]
    else:
        # A block here would stop the sync that can fetch a fixed manifest.
        assert state.manifest_error is None
        assert state.drift_reasons == []
    assert state.needs_repo_sync == readable.needs_repo_sync
    assert state.needs_full_reinit == readable.needs_full_reinit
    assert state.needs_setup_env == readable.needs_setup_env


def test_manifest_read_error_is_reported_for_a_missing_manifest(tmp_path: Path) -> None:
    cfg = _synced_nxp(tmp_path, listed=None)
    cfg.manifest_path.unlink()

    state = detect(cfg)

    assert state.manifest_error == f"cannot read manifest {cfg.manifest_path}: not a file"
    assert state.manifest_blocks_sync


def test_missing_manifest_is_not_reported_before_the_sources_are_there(tmp_path: Path) -> None:
    cfg = _synced_nxp(tmp_path, listed=None)
    cfg.manifest_path.unlink()
    (tmp_path / "nxp" / "sources" / "poky" / "oe-init-build-env").unlink()

    assert detect(cfg).manifest_error is None


# Python raises LookupError for the first and ValueError for the second.
@pytest.mark.parametrize("encoding", ["no-such-encoding", "shift_jis"])
def test_repo_manifest_include_in_an_odd_encoding_is_a_broken_repo(tmp_path: Path, encoding: str) -> None:
    cfg = _synced_nxp(tmp_path, listed=None)
    (tmp_path / "nxp" / ".repo" / "manifest.xml").write_text(
        f'<?xml version="1.0" encoding="{encoding}"?><manifest><include name="{_NXP}"/></manifest>'
    )

    state = detect(cfg)

    assert state.repo_broken
    assert state.needs_full_reinit


@pytest.mark.parametrize("declaration", ['<!ENTITY e "x">', '<!ENTITY e SYSTEM "file:///etc/passwd">'])
def test_manifest_with_a_forbidden_declaration_is_reported_in_words(tmp_path: Path, declaration: str) -> None:
    cfg = _synced_nxp(tmp_path, listed=None)
    cfg.manifest_path.write_text(f"<!DOCTYPE manifest [{declaration}]><manifest/>")

    assert detect(cfg).manifest_error == (
        f"cannot read manifest {cfg.manifest_path}: it uses XML entities or external references, which are not allowed"
    )
