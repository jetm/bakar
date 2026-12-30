"""NXP and TI ``setup_env`` failures end in a recorded ``SetupEnvError``, not a traceback."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal
from unittest.mock import MagicMock

import pytest

from bakar.config import BuildConfig
from bakar.steps import setup_env, ti_setup_env
from bakar.steps.qcom_setup_env import SetupEnvError

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def _cfg(workspace: Path, family: Literal["nxp", "ti"]) -> BuildConfig:
    return BuildConfig(
        workspace=workspace,
        bsp_family=family,
        machine="some-machine",
        distro="some-distro",
        image="core-image-minimal",
        manifest="manifest.xml",
        repo_url="https://example.invalid/bsp.git",
        repo_branch="scarthgap",
    )


def _nxp_script(workspace: Path, body: str) -> Path:
    script = workspace / "nxp" / "var-setup-release.sh"
    script.parent.mkdir(parents=True)
    script.write_text(body, encoding="utf-8")
    return script


def _failed_step(log: MagicMock) -> tuple[str, dict[str, object]]:
    log.step_fail.assert_called_once()
    log.step_ok.assert_not_called()
    return log.step_fail.call_args.args[0], log.step_fail.call_args.kwargs


def test_nxp_script_failure_reports_status_and_masked_stderr(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    script = _nxp_script(
        tmp_path,
        "echo to-stdout\necho 'fatal: https://user:hunter2@example.invalid/x.git' >&2\nreturn 3\n",
    )
    log = MagicMock()

    with pytest.raises(SetupEnvError) as exc_info:
        setup_env.run(_cfg(tmp_path, "nxp"), log)

    message = str(exc_info.value)
    assert f"{script} exited with status 3" in message
    assert "fatal: https://***@example.invalid/x.git" in message
    assert "hunter2" not in message
    assert "to-stdout" not in message
    step, fields = _failed_step(log)
    assert step == "setup_env"
    assert fields["reason"] == "script-failed"
    assert fields["returncode"] == 3
    shown = capfd.readouterr()
    assert "to-stdout" in shown.out
    assert "fatal:" in shown.err


def test_nxp_missing_script_fails_the_step(tmp_path: Path) -> None:
    log = MagicMock()

    with pytest.raises(SetupEnvError, match=r"var-setup-release\.sh missing"):
        setup_env.run(_cfg(tmp_path, "nxp"), log)

    step, fields = _failed_step(log)
    assert (step, fields["reason"]) == ("setup_env", "script-missing")


def test_nxp_script_that_writes_no_bblayers_fails_the_step(tmp_path: Path) -> None:
    _nxp_script(tmp_path, "true\n")
    log = MagicMock()

    with pytest.raises(SetupEnvError, match=r"bblayers\.conf missing"):
        setup_env.run(_cfg(tmp_path, "nxp"), log)

    step, fields = _failed_step(log)
    assert (step, fields["reason"]) == ("setup_env", "no-bblayers")


def test_ti_missing_local_conf_fails_the_step(tmp_path: Path) -> None:
    log = MagicMock()

    with pytest.raises(SetupEnvError, match=r"local\.conf missing") as exc_info:
        ti_setup_env.run(_cfg(tmp_path, "ti"), log)

    assert isinstance(exc_info.value, FileNotFoundError)
    step, fields = _failed_step(log)
    assert (step, fields["reason"]) == ("ti_setup_env", "no-local-conf")


def test_ti_missing_bblayers_fails_the_step(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, "ti")
    conf = cfg.bsp_root / "build" / "conf"
    conf.mkdir(parents=True)
    (conf / "local.conf").write_text("", encoding="utf-8")
    log = MagicMock()

    with pytest.raises(SetupEnvError, match=r"bblayers\.conf missing"):
        ti_setup_env.run(cfg, log)

    step, fields = _failed_step(log)
    assert (step, fields["reason"]) == ("ti_setup_env", "no-bblayers")
