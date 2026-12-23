"""``feed check`` reads each section, and picks the channel, as they hold for the checked machine."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from bakar.feed_check import Missing, check_project
from tests.test_cli_feed_check import _answers, _cfg, _check, _script, bin_dir, feed_root, project
from tests.test_feed_check import _config, _package, _repo

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

__all__ = ["_cfg", "bin_dir", "feed_root", "project"]

pytestmark = pytest.mark.unit


def _answer(runtimes: list[dict[str, object]], extensions: list[dict[str, object]]) -> dict[str, object]:
    config = _config()
    config["runtimes"] = runtimes
    config["detail"] = {
        "runtimes": [{"name": r["name"], "packages": []} for r in runtimes],
        "extensions": extensions,
        "sdk": None,
    }
    return config


def _extension(name: str, *users: str) -> dict[str, object]:
    return {"name": name, "packages": [f"pkg-{name}"], "used_by_runtimes": list(users)}


def _wanted(tmp_path: Path, config: Mapping[str, object], document: Mapping[str, object]) -> list[str]:
    _repo(tmp_path, "target/m", _package("a"))
    return [m.package for m in check_project(config, document, tmp_path, "m").missing]


_HERE: dict[str, object] = {"name": "here"}
_THERE: dict[str, object] = {"name": "there", "target": "other"}


def test_an_extension_a_runtime_adds_for_this_machine_is_checked(tmp_path: Path) -> None:
    config = _answer([_HERE, _THERE], [_extension("nv", "there")])
    document = {"runtimes": {"here": {"target-m": {"extensions": ["nv"]}}, "there": {"extensions": ["nv"]}}}

    assert _wanted(tmp_path, config, document) == ["pkg-nv"]


def test_what_only_another_machines_extension_depends_on_is_left_out(tmp_path: Path) -> None:
    config = _answer([_HERE, _THERE], [_extension("theirs", "there"), _extension("base")])
    document = {"extensions": {"theirs": {"depends_on": ["base"]}, "base": {"packages": {"pkg-base": "*"}}}}

    assert _wanted(tmp_path, config, document) == []


def test_an_edge_kept_in_another_file_is_reported_not_dropped(tmp_path: Path) -> None:
    config = _answer([_HERE, _THERE], [_extension("mine", "here"), _extension("shared", "there")])
    document = {"extensions": {"mine": {"source": {"type": "path", "path": "../m"}, "packages": {}}}}
    _repo(tmp_path, "target/m", _package("pkg-mine"))

    report = check_project(config, document, tmp_path, "m")

    assert report.missing == ()
    assert "pkg-shared (extension shared)" in report.unchecked


def test_a_runtime_scoped_by_a_machine_block_alone_is_left_out(tmp_path: Path) -> None:
    config = _answer([_HERE, {"name": "rpi"}], [])
    config["detail"] = {
        "runtimes": [{"name": "here", "packages": []}, {"name": "rpi", "packages": ["fw"]}],
        "extensions": [],
        "sdk": None,
    }
    document = {"runtimes": {"rpi": {"target-other": {"target": "other"}}}}

    assert _wanted(tmp_path, config, document) == []


def test_another_machines_compile_reference_counts_for_nothing(tmp_path: Path) -> None:
    document = {
        "extensions": {"e": {"target-other": {"packages": {"x": {"compile": "lib"}}}}},
        "sdk": {"compile": {"lib": {"packages": {"cuda": "*"}}}},
    }

    assert _wanted(tmp_path, _config(), document) == []


@pytest.mark.parametrize(
    "document",
    [
        {"runtimes": {"rt": {"target-m": {"kernel": {"package": "kernel-m"}}}}},
        {"runtimes": {"rt": {"kernel": "default"}}, "kernel": {"package": "kernel-m"}},
    ],
)
def test_the_kernel_of_this_machine_is_asked_for(tmp_path: Path, document: dict[str, object]) -> None:
    _repo(tmp_path, "target/m", _package("a"))

    report = check_project(_config(), document, tmp_path, "m")

    assert report.missing == (Missing("kernel-m", "runtime rt"),)


@pytest.mark.parametrize(
    "written",
    [
        "distro:\n  repo: lab\nrepos:\n  lab:\n    releasever: 2026/next\n",
        "distro:\n  repo:\n    releasever: 2026/next/snapshots/20260101T000000Z\n",
        "distro:\n  target-m:\n    channel: next\n",
        "distro:\n  release: 2026\n  channel: next\nsdk:\n  image: i\n",
        "sdk:\n  repo_release: 2026/next\n",
    ],
)
def test_the_channel_an_install_would_use_is_compared(project: Path, bin_dir: Path, written: str) -> None:
    config = _config(runtime=["a"])
    if "release: 2026" in written:
        config["distro"] = {"release": 2026, "channel": "next"}
    _answers(bin_dir, config)
    (project / "avocado.yaml").write_text("default_target: m\n" + written, encoding="utf-8")

    result = _check(project)

    assert "2026/next" in result.stderr, result.output


def test_avocado_is_asked_about_the_machine_that_is_checked(project: Path, bin_dir: Path) -> None:
    config = _config(runtime=["a"])
    del config["default_target"]
    answer = bin_dir / "answer.json"
    answer.write_text(json.dumps(config), encoding="utf-8")
    seen = bin_dir / "seen"
    _script(bin_dir, f"echo \"$AVOCADO_TARGET\" > '{seen}'\nexec /bin/cat '{answer}'")

    result = _check(project, "--target", "m")

    assert seen.read_text() == "m\n"
    assert result.exit_code == 0, result.output
