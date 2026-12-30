"""Unit tests for bakar.steps.kas_env._build_env."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from bakar.config import BuildConfig
from bakar.detach import forwarded_env
from bakar.detach_records import BUILD_ENV_PREFIXES
from bakar.steps.kas_env import BuildtoolsMissingError, _build_env, _capture_sourced_env
from tests.conftest import make_build_config

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def _make_cfg(workspace: Path, bsp_family: str = "nxp") -> BuildConfig:
    cfg = make_build_config(workspace=workspace, bsp_family=bsp_family, ccache=True)
    cfg.bitbake_bin_path.mkdir(parents=True, exist_ok=True)
    return cfg


def test_build_env_kas_work_dir_per_bsp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """KAS_WORK_DIR must scope to the BSP subtree, not the workspace root."""
    cfg_ti = _make_cfg(tmp_path, bsp_family="ti")
    cfg_nxp = _make_cfg(tmp_path, bsp_family="nxp")

    env_ti = _build_env(cfg_ti)
    env_nxp = _build_env(cfg_nxp)

    assert env_ti["KAS_WORK_DIR"].endswith("/ti")
    assert env_nxp["KAS_WORK_DIR"].endswith("/nxp")


# ---------------------------------------------------------------------------
# PSI pressure throttle and scheduler emission tests
# ---------------------------------------------------------------------------


def _make_tuning_cfg(
    workspace: Path,
    *,
    pressure_max_cpu: int | None = None,
    pressure_max_io: int | None = None,
    pressure_max_memory: int | None = None,
    scheduler: str | None = None,
    sstate_dir: str | None = None,
    dl_dir: str | None = None,
) -> BuildConfig:
    """A cfg for the tuning-var emission tests, with the host bitbake bin dir provisioned."""
    cfg = BuildConfig(
        workspace=workspace,
        bsp_family="nxp",
        machine="imx8mp-var-dart",
        distro="fsl-imx-xwayland",
        image="core-image-minimal",
        manifest="imx-6.6.52-2.2.2.xml",
        repo_url="https://example.invalid/repo.git",
        repo_branch="scarthgap",
        pressure_max_cpu=pressure_max_cpu,
        pressure_max_io=pressure_max_io,
        pressure_max_memory=pressure_max_memory,
        scheduler=scheduler,
        sstate_dir=sstate_dir,
        dl_dir=dl_dir,
    )
    cfg.bitbake_bin_path.mkdir(parents=True, exist_ok=True)
    return cfg


def test_all_pressure_keys_set_emits_all_three(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """BB_PRESSURE_MAX_* are emitted converted from avg10 percent to bitbake us/s."""
    monkeypatch.delenv("BB_PRESSURE_MAX_CPU", raising=False)
    monkeypatch.delenv("BB_PRESSURE_MAX_IO", raising=False)
    monkeypatch.delenv("BB_PRESSURE_MAX_MEMORY", raising=False)
    cfg = _make_tuning_cfg(tmp_path, pressure_max_cpu=60, pressure_max_io=45, pressure_max_memory=20)

    env = _build_env(cfg)

    assert env["BB_PRESSURE_MAX_CPU"] == "600000"
    assert env["BB_PRESSURE_MAX_IO"] == "450000"
    assert env["BB_PRESSURE_MAX_MEMORY"] == "200000"


def test_partial_pressure_keys_omit_unset_dimensions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only BB_PRESSURE_MAX_CPU is emitted when io and memory are None."""
    monkeypatch.delenv("BB_PRESSURE_MAX_CPU", raising=False)
    monkeypatch.delenv("BB_PRESSURE_MAX_IO", raising=False)
    monkeypatch.delenv("BB_PRESSURE_MAX_MEMORY", raising=False)
    cfg = _make_tuning_cfg(tmp_path, pressure_max_cpu=50)

    env = _build_env(cfg)

    assert env["BB_PRESSURE_MAX_CPU"] == "500000"
    assert "BB_PRESSURE_MAX_IO" not in env
    assert "BB_PRESSURE_MAX_MEMORY" not in env


def test_fractional_pressure_percent_converts_to_integer_us(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A fractional avg10 percent threshold converts to a whole us/s value."""
    monkeypatch.delenv("BB_PRESSURE_MAX_MEMORY", raising=False)
    # The test passes 20.5 to a parameter declared int | None.
    cfg = _make_tuning_cfg(tmp_path, pressure_max_memory=20.5)  # ty: ignore[invalid-argument-type]

    env = _build_env(cfg)

    assert env["BB_PRESSURE_MAX_MEMORY"] == "205000"


def test_scheduler_emitted_when_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """BB_SCHEDULER is emitted with the configured value."""
    monkeypatch.delenv("BB_SCHEDULER", raising=False)
    cfg = _make_tuning_cfg(tmp_path, scheduler="completion")

    env = _build_env(cfg)

    assert env["BB_SCHEDULER"] == "completion"


def test_scheduler_absent_when_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """BB_SCHEDULER is not injected when cfg.scheduler is None and env is unset."""
    monkeypatch.delenv("BB_SCHEDULER", raising=False)
    cfg = _make_tuning_cfg(tmp_path)

    env = _build_env(cfg)

    assert "BB_SCHEDULER" not in env


def test_cfg_sstate_dir_used_when_env_unset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """cfg.sstate_dir reaches SSTATE_DIR when the env var is unset."""
    monkeypatch.delenv("SSTATE_DIR", raising=False)
    cfg = _make_tuning_cfg(tmp_path, sstate_dir="/data/sstate")

    env = _build_env(cfg)

    assert env["SSTATE_DIR"] == "/data/sstate"


def test_env_sstate_dir_beats_cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A pre-set SSTATE_DIR env var wins over cfg.sstate_dir."""
    monkeypatch.setenv("SSTATE_DIR", "/env/sstate")
    cfg = _make_tuning_cfg(tmp_path, sstate_dir="/cfg/sstate")

    env = _build_env(cfg)

    assert env["SSTATE_DIR"] == "/env/sstate"


# ---------------------------------------------------------------------------
# Persistent hashserv (BB_HASHSERVE) injection tests
# ---------------------------------------------------------------------------


def _hashequiv_cfg(
    workspace: Path,
    *,
    use_hashequiv: bool = True,
) -> BuildConfig:
    cfg = BuildConfig(
        workspace=workspace,
        bsp_family="nxp",
        machine="imx8mp-var-dart",
        distro="fsl-imx-xwayland",
        image="core-image-minimal",
        manifest="imx-6.6.52-2.2.2.xml",
        repo_url="https://example.invalid/repo.git",
        repo_branch="imx-6.6.52-2.2.2",
        use_hashequiv=use_hashequiv,
        ccache=True,
    )
    cfg.bitbake_bin_path.mkdir(parents=True, exist_ok=True)
    return cfg


def test_build_env_omits_bb_hashserve_when_use_hashequiv_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When cfg.use_hashequiv is False, BB_HASHSERVE is not set (overlay falls back to auto)."""
    monkeypatch.delenv("BB_HASHSERVE", raising=False)
    cfg = _hashequiv_cfg(tmp_path, use_hashequiv=False)

    env = _build_env(cfg)

    assert "BB_HASHSERVE" not in env


def test_build_env_keeps_localhost_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ensure_running's localhost URL is set verbatim."""
    monkeypatch.delenv("BB_HASHSERVE", raising=False)
    monkeypatch.setattr(
        "bakar.steps.kas_env.hashserv.ensure_running",
        lambda _state_key, **_kw: "ws://localhost:50000",
    )
    cfg = _hashequiv_cfg(tmp_path, use_hashequiv=True)
    cfg.bitbake_bin_path.mkdir(parents=True, exist_ok=True)

    env = _build_env(cfg)

    assert env["BB_HASHSERVE"] == "ws://localhost:50000"


def test_build_env_omits_bb_hashserve_when_ensure_running_returns_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When ensure_running returns None, BB_HASHSERVE is not set so the overlay falls back to auto."""
    monkeypatch.delenv("BB_HASHSERVE", raising=False)
    monkeypatch.setattr(
        "bakar.steps.kas_env.hashserv.ensure_running",
        lambda _state_key, **_kw: None,
    )
    cfg = _hashequiv_cfg(tmp_path, use_hashequiv=True)

    env = _build_env(cfg)

    assert "BB_HASHSERVE" not in env


def test_build_env_central_bb_hashserve_preferred_over_per_workspace_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A configured central endpoint is used verbatim; the per-workspace daemon never starts."""
    monkeypatch.delenv("BB_HASHSERVE", raising=False)

    def _boom(*_a, **_k):
        raise AssertionError("ensure_running must not run when the central tier is configured")

    monkeypatch.setattr("bakar.steps.kas_env.hashserv.ensure_running", _boom)
    cfg = replace(_hashequiv_cfg(tmp_path, use_hashequiv=True), bb_hashserve="10.42.0.1:8686")

    env = _build_env(cfg)

    # Verbatim host:port - no host.docker.internal rewrite (the cluster IP is reachable directly).
    assert env["BB_HASHSERVE"] == "10.42.0.1:8686"


def test_build_env_central_prserv_host_preferred_over_per_workspace_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A configured central PRSERV_HOST is used verbatim; the per-workspace daemon never starts."""
    monkeypatch.delenv("PRSERV_HOST", raising=False)

    def _boom(*_a, **_k):
        raise AssertionError("prserv.ensure_running must not run when the central tier is configured")

    monkeypatch.setattr("bakar.steps.kas_env.prserv.ensure_running", _boom)
    cfg = replace(_hashequiv_cfg(tmp_path, use_hashequiv=True), prserv_host="10.42.0.1:8585")

    env = _build_env(cfg)

    assert env["PRSERV_HOST"] == "10.42.0.1:8585"


def test_build_env_empty_string_bb_hashserve_is_central_not_unconfigured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``bb_hashserve = ""`` reads as "central endpoint configured", matching
    ``hashserv.daemon_state_refusal``'s own ``is None`` gate.

    A truthiness check here (``if cfg.bb_hashserve:``) would treat an empty
    string as unconfigured and fall into ``ensure_running`` - which is exactly
    the doctor-gate/``_build_env`` mismatch that let an uncaught
    ``NetworkStateDirError`` reach a build the doctor check believed it had
    routed around the per-workspace daemon entirely.
    """
    monkeypatch.delenv("BB_HASHSERVE", raising=False)

    def _boom(*_a, **_k):
        raise AssertionError("ensure_running must not run when bb_hashserve is set, even to '' ")

    monkeypatch.setattr("bakar.steps.kas_env.hashserv.ensure_running", _boom)
    cfg = replace(_hashequiv_cfg(tmp_path, use_hashequiv=True), bb_hashserve="")

    env = _build_env(cfg)

    assert env["BB_HASHSERVE"] == ""


def test_build_env_empty_string_prserv_host_is_central_not_unconfigured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``prserv_host = ""`` reads as "central endpoint configured", matching
    ``hashserv.daemon_state_refusal``'s own ``is None`` gate. See the sibling
    ``bb_hashserve`` test above for the failure mode this guards against."""
    monkeypatch.delenv("PRSERV_HOST", raising=False)

    def _boom(*_a, **_k):
        raise AssertionError("prserv.ensure_running must not run when prserv_host is set, even to ''")

    monkeypatch.setattr("bakar.steps.kas_env.prserv.ensure_running", _boom)
    cfg = replace(_hashequiv_cfg(tmp_path, use_hashequiv=True), prserv_host="")

    env = _build_env(cfg)

    assert env["PRSERV_HOST"] == ""


def test_build_env_forwards_sdkmachine_when_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A host SDKMACHINE is forwarded into the kas env so SDK-target
    builds (`bakar build --target avocado-complete`) pick the SDK arch."""
    monkeypatch.setenv("SDKMACHINE", "x86_64")
    env = _build_env(_make_cfg(tmp_path))
    assert env["SDKMACHINE"] == "x86_64"


def test_build_env_omits_sdkmachine_when_unset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """SDKMACHINE absent from the host env is not synthesized into the kas env."""
    monkeypatch.delenv("SDKMACHINE", raising=False)
    env = _build_env(_make_cfg(tmp_path))
    assert "SDKMACHINE" not in env


def test_omits_kas_image_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """KAS_CONTAINER_IMAGE is not injected (kas runs directly)."""
    monkeypatch.delenv("KAS_CONTAINER_IMAGE", raising=False)
    cfg = _make_cfg(tmp_path)

    env = _build_env(cfg)

    assert "KAS_CONTAINER_IMAGE" not in env


@pytest.mark.parametrize("prefix", BUILD_ENV_PREFIXES)
def test_shared_prefix_is_kept_by_build_env_and_detach(
    prefix: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A variable a detached launch forwards must also reach the build."""
    name = f"{prefix}DRIFT_PROBE"
    monkeypatch.setenv(name, "1")

    assert name in _build_env(_make_cfg(tmp_path), ensure_hashserv=False), f"_build_env dropped {name}"
    assert name in forwarded_env({name: "1"}), f"detach.forwarded_env dropped {name}"


def test_build_env_reads_the_shared_prefix_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A prefix added to the shared list is kept without editing ``_build_env``."""
    monkeypatch.setattr("bakar.steps.kas_env.BUILD_ENV_PREFIXES", ("ADDED_",))
    monkeypatch.setenv("ADDED_DRIFT_PROBE", "1")

    env = _build_env(_make_cfg(tmp_path), ensure_hashserv=False)

    assert "ADDED_DRIFT_PROBE" in env, "_build_env dropped ADDED_DRIFT_PROBE"


@pytest.mark.parametrize("name", ["HOMEBREW_GITHUB_API_TOKEN", "USER_TOKEN", "PATH_TO_KEY"])
def test_build_env_drops_names_that_only_start_like_a_documented_one(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The five documented names are exact, so a secret sharing their spelling stays in the shell."""
    monkeypatch.setenv(name, "secret")

    env = _build_env(_make_cfg(tmp_path), ensure_hashserv=False)

    assert name not in env


def test_build_env_keeps_the_documented_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """PATH, HOME, USER, SSL_CERT_FILE and BAKAR_DL_MIRROR_URL reach the build."""
    monkeypatch.setenv("PATH", "/probe/bin")
    exact = {
        "HOME": "/probe/home",
        "USER": "probe",
        "SSL_CERT_FILE": "/probe/ca.crt",
        "BAKAR_DL_MIRROR_URL": "http://mirror.invalid/dl",
    }
    for name, value in exact.items():
        monkeypatch.setenv(name, value)

    env = _build_env(_make_cfg(tmp_path), ensure_hashserv=False)

    assert {name: env.get(name) for name in exact} == exact
    assert env["PATH"].endswith("/probe/bin")


# ---------------------------------------------------------------------------
# A failing buildtools environment script
# ---------------------------------------------------------------------------


def test_buildtools_stderr_of_a_failing_script_is_in_a_one_line_error(tmp_path: Path) -> None:
    """The path, the exit status and the script's own explanation reach the error."""
    script = tmp_path / "environment-setup-probe"
    script.write_text("echo 'sysroot is incomplete' >&2\necho 'unset LD_LIBRARY_PATH' >&2\nreturn 3\n")

    with pytest.raises(BuildtoolsMissingError) as exc:
        _capture_sourced_env(script)

    message = str(exc.value)
    assert str(script) in message
    assert "exit status 3" in message
    assert "sysroot is incomplete unset LD_LIBRARY_PATH" in message
    assert len(message.splitlines()) == 1


def test_buildtools_stderr_that_is_empty_says_no_error_output(tmp_path: Path) -> None:
    script = tmp_path / "environment-setup-silent"
    script.write_text("return 1\n")

    with pytest.raises(BuildtoolsMissingError, match="no error output"):
        _capture_sourced_env(script)


def test_buildtools_stderr_does_not_stop_a_working_script_giving_its_variables(tmp_path: Path) -> None:
    script = tmp_path / "environment-setup-works"
    script.write_text("echo noise >&2\nexport OECORE_PROBE=value\n")

    assert _capture_sourced_env(script)["OECORE_PROBE"] == "value"
