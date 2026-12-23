"""``feed check`` asks for what ``avocado install`` would ask for, and says what it cannot see."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from bakar.feed_check import Missing, check_project
from tests.test_cli_feed_check import _answers, _cfg, _check, _script, bin_dir, feed_root, project
from tests.test_feed_check import _config, _package, _repo

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["_cfg", "bin_dir", "feed_root", "project"]

pytestmark = pytest.mark.unit


def _two_machines() -> dict[str, object]:
    config = _config()
    config["runtimes"] = [{"name": "here", "target": "m"}, {"name": "there", "targets": ["other"]}]
    config["detail"] = {
        "runtimes": [{"name": "here", "packages": []}, {"name": "there", "packages": ["nv"]}],
        "extensions": [
            {"name": "theirs", "packages": ["nv"], "used_by_runtimes": ["there"]},
            {"name": "shared", "packages": ["lib"], "used_by_runtimes": ["there"]},
            {"name": "mine", "packages": [], "used_by_runtimes": ["here"]},
        ],
        "sdk": None,
    }
    return config


def test_another_machines_runtimes_and_extensions_are_left_out(tmp_path: Path) -> None:
    _repo(tmp_path, "target/m", _package("a"))
    document = {"extensions": {"mine": {"depends_on": [{"shared": "*"}]}, "shared": {"packages": {"lib": "*"}}}}

    report = check_project(_two_machines(), document, tmp_path, "m")

    assert report.missing == (Missing("lib", "extension shared"),)


def test_the_kernel_package_of_a_runtime_is_asked_for(tmp_path: Path) -> None:
    _repo(tmp_path, "target/m", _package("a"))
    document = {"runtimes": {"rt": {"kernel": "rt-kernel"}}, "kernel": {"rt-kernel": {"package": "kernel-image"}}}

    report = check_project(_config(), document, tmp_path, "m")

    assert report.missing == (Missing("kernel-image", "runtime rt"),)


@pytest.mark.parametrize(
    ("images", "asked"),
    [
        ({"default": {"packages": {"d": "*"}}, "debug": {"packages": {"g": "*"}}}, ["d"]),
        ({"one": {"packages": {"d": "*"}}, "two": {"packages": {"g": "*"}}}, []),
    ],
)
def test_only_the_image_avocado_installs_is_asked_for(
    tmp_path: Path, images: dict[str, object], asked: list[str]
) -> None:
    _repo(tmp_path, "target/m", _package("a"))

    report = check_project(_config(), {"rootfs": images}, tmp_path, "m")

    assert [m.package for m in report.missing] == asked


def test_a_compile_section_nothing_names_is_not_asked_for(tmp_path: Path) -> None:
    _repo(tmp_path, "target/m", _package("a"))
    document = {"sdk": {"compile": {"old": {"packages": {"gone": "*"}}}}}

    report = check_project(_config(), document, tmp_path, "m")

    assert (report.missing, report.unchecked) == ((), ())


def test_a_root_file_system_from_another_directory_is_not_checked(tmp_path: Path) -> None:
    _repo(tmp_path, "target/m", _package("a"))
    document = {"rootfs": {"source": {"type": "path", "path": "../os"}}}

    report = check_project(_config(), document, tmp_path, "m")

    assert report.unchecked == ("rootfs (taken from another directory)",)


def test_what_an_extension_kept_elsewhere_may_compile_is_not_called_missing(tmp_path: Path) -> None:
    _repo(tmp_path, "target/m", _package("a"))
    document = {"extensions": {"e": {"source": {"type": "path", "path": "../e"}}}}

    report = check_project(_config(extension=["a", "own"]), document, tmp_path, "m")

    assert (report.checked, report.missing, report.unchecked) == (1, (), ("own (extension e)",))


@pytest.mark.parametrize(
    ("variables", "message"),
    [
        ({"AVOCADO_TARGET": "other"}, "target/other"),
        ({"AVOCADO_DISTRO_CHANNEL": "lab"}, "2026/lab"),
        ({"AVOCADO_DISTRO_RELEASE": "2027"}, "2027/c"),
        ({"AVOCADO_RELEASEVER": "2028/next"}, "2028/next"),
    ],
)
def test_the_environment_wins_over_the_project_file(
    project: Path, bin_dir: Path, monkeypatch: pytest.MonkeyPatch, variables: dict[str, str], message: str
) -> None:
    _answers(bin_dir, _config(runtime=["a"]))
    for name, value in variables.items():
        monkeypatch.setenv(name, value)

    result = _check(project)

    assert result.exit_code == 2, result.output
    assert message in result.stderr


def test_a_warning_printed_before_the_answer_is_skipped(project: Path, bin_dir: Path) -> None:
    answer = bin_dir / "answer.json"
    answer.write_text(json.dumps(_config(runtime=["a"])), encoding="utf-8")
    _script(bin_dir, f"echo '[WARNING] Environment variable X is not set'\nexec /bin/cat '{answer}'")

    result = _check(project)

    assert result.exit_code == 0, result.output
