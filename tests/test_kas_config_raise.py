"""Where the kas configuration is prepared, a failure raises ``KasConfigError`` naming its cause."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from bakar.config import BuildConfig
from bakar.kas_errors import KasConfigError
from bakar.release_workspace import ReleaseRoutingError
from bakar.steps import kas_yaml as step_yaml
from bakar.steps.repo_reuse import RepoState

pytestmark = pytest.mark.unit

PIN = "0123456789abcdef0123456789abcdef01234567"
INFO_LINE = "2026-12-29 10:00:00 - INFO     - kas 5.0 started"
CAUSE = 'Tag "v1" cannot be found in repository "meta-foo"'
ERROR_LINE = f"2026-12-29 10:00:01 - ERROR    - {CAUSE}"
THIRD_LINE = "  see the repository's tags"
SECRET_URL = "https://user:s3cret@host/x.git"


def _cfg(tmp_path: Path) -> tuple[BuildConfig, Path]:
    kas_yaml = tmp_path / "meta-avocado" / "kas" / "machine" / "m.yml"
    kas_yaml.parent.mkdir(parents=True)
    kas_yaml.write_text("header:\n  version: 16\n", encoding="utf-8")
    cfg = BuildConfig(
        workspace=tmp_path,
        bsp_family="generic",
        machine="generic",
        distro="generic",
        image="generic",
        manifest="",
        repo_url="",
        repo_branch="",
        kas_yaml_override=kas_yaml,
    )
    cfg.bsp_root.mkdir(parents=True, exist_ok=True)
    return cfg, kas_yaml


def _dump_failure(tmp_path: Path, stderr: str, *, returncode: int = 2) -> KasConfigError:
    cfg, _ = _cfg(tmp_path)
    failed = subprocess.CompletedProcess(args=["kas", "dump"], returncode=returncode, stdout="", stderr=stderr)
    with (
        patch.object(step_yaml.subprocess, "run", return_value=failed),
        pytest.raises(KasConfigError) as exc,
    ):
        step_yaml._run_kas_dump(cfg, cfg.bsp_root / "avocado-wrapper.yml", Path("overlay.yml"))
    return exc.value


def _pin_read_failure(tmp_path: Path, message: str) -> KasConfigError:
    cfg, kas_yaml = _cfg(tmp_path)
    with (
        patch.object(step_yaml.kas_pins, "read_merged_config", side_effect=ReleaseRoutingError(message)),
        pytest.raises(KasConfigError) as exc,
    ):
        step_yaml._write_reuse_overlay(cfg, kas_yaml, [])
    return exc.value


def test_kas_config_refusal_summary_names_every_blocker_and_the_repair(tmp_path: Path) -> None:
    cfg, kas_yaml = _cfg(tmp_path)
    states = [
        RepoState(name, tmp_path / name, PIN, "frozen", head="f" * 40, clean=True, blocking="HEAD is not the pin")
        for name in ("meta-one", "meta-two")
    ]

    with (
        patch.object(step_yaml.kas_pins, "read_merged_config", return_value={"repos": {}}),
        patch.object(step_yaml.repo_reuse, "classify", return_value=states),
        pytest.raises(KasConfigError) as exc,
    ):
        step_yaml._write_reuse_overlay(cfg, kas_yaml, [])

    message, summary = str(exc.value), exc.value.summary
    assert summary == message
    assert "meta-one" in summary
    assert "meta-two" in summary
    repair = f"bakar sync {kas_yaml} -w {cfg.workspace}"
    assert repair in message.splitlines()[-1]
    assert summary.splitlines()[-1] == message.splitlines()[-1]


def test_kas_config_dump_failure_keeps_every_line_and_summarises_the_error(tmp_path: Path) -> None:
    error = _dump_failure(tmp_path, f"{INFO_LINE}\n{ERROR_LINE}\n{THIRD_LINE}\n")

    message = str(error)
    assert message.splitlines() == [
        "kas dump failed (exit 2, phase: checkout):",
        INFO_LINE,
        ERROR_LINE,
        THIRD_LINE,
    ]
    assert error.summary == f"kas dump failed (exit 2, phase: checkout): ERROR: {CAUSE}"


def test_kas_config_dump_failure_without_an_error_line_takes_the_last_line(tmp_path: Path) -> None:
    error = _dump_failure(tmp_path, "first\nlast words\n\n  \n", returncode=1)

    assert error.summary == "kas dump failed (exit 1, phase: undetermined): last words"


def test_kas_config_failed_retry_is_named(tmp_path: Path) -> None:
    error = _dump_failure(tmp_path, "ERROR: origin/x does not contain commit deadbeef\n")

    assert str(error).startswith("kas dump --skip repos_checkout failed (exit 2, phase: ")
    assert error.summary.endswith("ERROR: origin/x does not contain commit deadbeef")


def test_kas_config_pin_read_summary_names_the_file_and_the_cause(tmp_path: Path) -> None:
    long_path = tmp_path / ("d" * 60) / ("e" * 60) / "m.yml"
    assert len(str(long_path)) > 90
    message = f"kas dump of {long_path} (checkout at {PIN[:12]}) failed: {ERROR_LINE}"

    error = _pin_read_failure(tmp_path, message)

    assert str(error) == message
    assert error.summary.startswith("kas file m.yml; ")
    assert error.summary.endswith(CAUSE)


def test_kas_config_pin_read_without_a_failed_part_keeps_the_message(tmp_path: Path) -> None:
    error = _pin_read_failure(tmp_path, "kas dump did not print a mapping")

    assert error.summary == "kas file m.yml; kas dump did not print a mapping"


@pytest.mark.parametrize(
    "stderr",
    [
        f"fatal: {SECRET_URL}\n",
        f"ERROR: cannot fetch {SECRET_URL}\n",
        # Coloured, and long enough that a cut would fall inside the credential.
        f"ERROR: {'x' * 168} \x1b[31m{SECRET_URL}\n",
    ],
)
def test_kas_config_dump_credential_is_hidden(tmp_path: Path, stderr: str) -> None:
    error: Any = _dump_failure(tmp_path, stderr)

    assert "s3cr" not in str(error)
    assert "s3cr" not in error.summary
    assert "***@host" in str(error)


@pytest.mark.parametrize("padding", [0, 150])
def test_kas_config_pin_read_credential_is_hidden(tmp_path: Path, padding: int) -> None:
    error = _pin_read_failure(tmp_path, f"kas dump of m.yml failed: {'x' * padding} \x1b[31m{SECRET_URL}")

    assert "s3cr" not in str(error)
    assert "s3cr" not in error.summary


def test_kas_config_summary_keeps_the_reason_kas_prints_below_its_error_line() -> None:
    stderr = (
        '2026-12-29 10:00:00 - ERROR    - Command "/work$ git clone -q '
        + "https://host/"
        + "x" * 150
        + '.git" failed:\n'
        "fatal: Could not resolve host: host\n"
        "2026-12-29 10:00:01 - INFO     - done\n"
    )
    error = step_yaml._kas_dump_error("kas dump", subprocess.CompletedProcess([], 2, "", stderr))

    assert "Could not resolve host" in error.summary
    assert "done" not in error.summary
    assert len(error.summary) <= 200


SSH_WARNING = "Warning: Permanently added 'host' (ED25519) to the list of known hosts. " + "w" * 80
FATAL = "fatal: Could not read from remote repository."
FAILED_COMMAND = (
    '2026-12-29 10:00:00 - ERROR    - Command "/work$ git clone -q https://host/' + "x" * 150 + '.git" failed:'
)


@pytest.mark.parametrize("git_line", [FATAL, "error: pathspec 'v1' did not match"])
def test_kas_config_dump_fatal_line_first_and_head_whole(git_line: str) -> None:
    stderr = f"{FAILED_COMMAND}\n{SSH_WARNING}\n{git_line}\n"
    command = "kas dump --skip repos_checkout"

    error = step_yaml._kas_dump_error(command, subprocess.CompletedProcess([], 128, "", stderr))

    head = str(error).splitlines()[0]
    assert error.summary.startswith(f"{head} {git_line} ")
    assert len(error.summary) <= 200


def test_kas_config_dump_fatal_line_first_without_a_kas_error_line() -> None:
    stderr = f"{FATAL}\n{SSH_WARNING}\n"

    error = step_yaml._kas_dump_error("kas dump", subprocess.CompletedProcess([], 2, "", stderr))

    assert error.summary.endswith(f": {FATAL}")


def test_kas_config_pin_read_fatal_line_first(tmp_path: Path) -> None:
    kas_yaml = tmp_path / "meta-avocado" / "kas" / "machine" / "m.yml"
    message = f"kas dump of {kas_yaml} failed: {FAILED_COMMAND}\n{SSH_WARNING}\n{FATAL}"

    error = _pin_read_failure(tmp_path, message)

    assert error.summary.startswith(f"kas file m.yml; {FATAL} ")
    assert str(error) == message


def test_kas_config_pin_read_fatal_line_first_shortens_the_kas_path(tmp_path: Path) -> None:
    kas_yaml = tmp_path / "meta-avocado" / "kas" / "machine" / "m.yml"

    error = _pin_read_failure(tmp_path, f"cannot read the kas pins of {kas_yaml}: kas is not installed")

    assert error.summary == "kas file m.yml; cannot read the kas pins of m.yml: kas is not installed"
