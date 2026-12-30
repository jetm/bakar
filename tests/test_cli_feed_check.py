"""``bakar feed check``: the project's packages against a channel of the local feed.

``avocado`` is a shell script on a private search path; the feed is a scratch
directory and the comparison itself is real.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from typer.testing import CliRunner

from bakar.commands import app
from tests.test_feed_check import _config, _package, _repo

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from click.testing import Result

pytestmark = pytest.mark.unit


@pytest.fixture
def feed_root(tmp_path: Path) -> Path:
    root = tmp_path / "feed"
    _repo(root / "2026" / "c", "target/m", _package("a"))
    return root


@pytest.fixture(autouse=True)
def _cfg(feed_root: Path) -> Iterator[None]:
    cfg = mock.Mock(effective_feed_dir=feed_root)
    with (
        mock.patch("bakar.commands.feed.ingest._resolve_daemon_cfg", return_value=cfg),
        mock.patch("bakar.feed.lock.feed_lock", side_effect=AssertionError("the check must not lock the feed")),
    ):
        yield


@pytest.fixture
def bin_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "bin"
    directory.mkdir()
    monkeypatch.setenv("PATH", str(directory))
    return directory


@pytest.fixture
def project(tmp_path: Path) -> Path:
    directory = tmp_path / "project"
    directory.mkdir()
    (directory / "avocado.yaml").write_text("default_target: m\n", encoding="utf-8")
    return directory


def _script(bin_dir: Path, body: str) -> None:
    path = bin_dir / "avocado"
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def _answers(bin_dir: Path, config: dict[str, object]) -> None:
    answer = bin_dir / "answer.json"
    answer.write_text(json.dumps(config), encoding="utf-8")
    _script(bin_dir, f"exec /bin/cat '{answer}'")


def _check(project: Path, *args: str) -> Result:
    return CliRunner().invoke(app, ["feed", "check", "--project", str(project), *args])


def _one_line_error(result: Result) -> str:
    assert result.exit_code == 2, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert "Traceback" not in result.output
    assert result.stdout == ""
    assert len(result.stderr.strip().splitlines()) == 1, result.stderr
    return result.stderr


def test_everything_provided_exits_0_and_says_what_was_compared(project: Path, bin_dir: Path, feed_root: Path) -> None:
    _answers(bin_dir, _config(runtime=["a"]))

    result = _check(project)

    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    channel = feed_root / "2026" / "c"
    assert f"{channel}" in result.stderr
    assert "current packages, not the snapshot the project is pinned to" in result.stderr
    assert "machine: m\n" in result.stderr
    assert "never checked: " in result.stderr
    assert "1 checked, 0 missing, 0 not checked" in result.stderr


def test_missing_packages_are_one_stdout_line_each(project: Path, bin_dir: Path, feed_root: Path) -> None:
    _repo(feed_root / "2026" / "c", "target/m-ext", _package("only-ext"))
    _answers(bin_dir, _config(runtime=["a", "x[red]y"], extension=["only-ext", "two\nlines\x1b"]))

    result = _check(project)

    assert result.exit_code == 1, result.output
    assert result.stdout.splitlines() == [
        "missing: only-ext - extension e (only target/m-ext has it, and avocado disables that repository here)",
        "missing: two lines - extension e",
    ]
    # A glob is not checked, and its brackets are not read as console markup.
    assert "not checked: x[red]y (runtime rt)\n" in result.stderr


def test_missing_wins_over_not_checked(project: Path, bin_dir: Path) -> None:
    (project / "avocado.yaml").write_text("extensions:\n  e:\n    target-m:\n      packages:\n        b: '*'\n")
    _answers(bin_dir, _config(extension=["gone"]))

    result = _check(project)

    assert result.exit_code == 1, result.output
    assert "not checked: extensions.e.target-m" in result.stderr


def test_a_block_alone_exits_2(project: Path, bin_dir: Path) -> None:
    (project / "avocado.yaml").write_text("extensions:\n  e:\n    target-m:\n      packages:\n        b: '*'\n")
    _answers(bin_dir, _config(runtime=["a"]))

    result = _check(project)

    assert result.exit_code == 2, result.output
    assert result.stdout == ""
    assert "not checked: extensions.e.target-m" in result.stderr
    assert "1 checked, 0 missing, 1 not checked" in result.stderr


def test_options_override_what_avocado_reports(project: Path, bin_dir: Path, feed_root: Path) -> None:
    _repo(feed_root / "2024" / "edge", "target/other", _package("b"))
    _answers(bin_dir, _config(runtime=["b"]))

    result = _check(project, "--release", "2024", "--channel", "edge", "--target", "other")

    assert str(feed_root / "2024" / "edge") in result.stderr
    assert "machine: other" in result.stderr
    assert result.stdout == ""
    # The lists were composed for the default machine, which is reported.
    assert result.exit_code == 2, result.output


def test_a_numeric_release_is_taken_as_text(project: Path, bin_dir: Path) -> None:
    config = _config(runtime=["a"])
    config["distro"] = {"release": 2026, "channel": "c"}
    _answers(bin_dir, config)

    assert _check(project).exit_code == 0


@pytest.mark.parametrize("option", ["--release", "--channel", "--target"])
def test_an_option_that_is_not_a_directory_name_is_a_usage_error(project: Path, bin_dir: Path, option: str) -> None:
    _script(bin_dir, "exit 99")

    assert option in _one_line_error(_check(project, option, "../x"))


@pytest.mark.parametrize(
    ("key", "value", "option"),
    [
        ("distro", {"release": "..", "channel": "c"}, "--release"),
        ("distro", {"release": "2026"}, "--channel"),
        ("distro", None, "--release"),
        ("default_target", "a/b", "--target"),
        ("default_target", None, "--target"),
    ],
)
def test_avocado_values_must_be_directory_names(
    project: Path, bin_dir: Path, key: str, value: object, option: str
) -> None:
    config = _config()
    config[key] = value
    _answers(bin_dir, config)

    assert option in _one_line_error(_check(project))


def test_a_channel_that_does_not_exist_names_path_and_options(project: Path, bin_dir: Path, feed_root: Path) -> None:
    _answers(bin_dir, _config())

    message = _one_line_error(_check(project, "--channel", "nope"))

    assert str(feed_root / "2026" / "nope") in message
    for option in ("--release", "--channel", "--workspace"):
        assert option in message
    assert not (feed_root / "2026" / "nope").exists()


def test_the_feed_root_is_not_created(project: Path, bin_dir: Path, tmp_path: Path) -> None:
    _answers(bin_dir, _config())
    absent = tmp_path / "absent"

    with mock.patch(
        "bakar.commands.feed.ingest._resolve_daemon_cfg", return_value=mock.Mock(effective_feed_dir=absent)
    ) as resolve:
        _one_line_error(_check(project, "-w", str(tmp_path)))

    resolve.assert_called_once_with(tmp_path, None)
    assert not absent.exists()


def test_no_avocado_on_the_search_path(project: Path, bin_dir: Path) -> None:
    assert "avocado is not on the search path" in _one_line_error(_check(project))


def test_a_failing_avocado_is_one_line_without_color_codes(project: Path, bin_dir: Path) -> None:
    _script(bin_dir, r"printf '\033[31mError:\033[0m no [such] thing\n' >&2; exit 1")

    message = _one_line_error(_check(project))

    assert "avocado config show failed: Error: no [such] thing" in message
    assert "\x1b" not in message
    assert "[31m" not in message


@pytest.mark.parametrize("content", [None, "a: [\n", "- not a mapping\n"])
def test_an_unreadable_project_file(project: Path, bin_dir: Path, content: str | None) -> None:
    _answers(bin_dir, _config())
    path = project / "avocado.yaml"
    if content is None:
        path.unlink()
    else:
        path.write_text(content, encoding="utf-8")

    message = _one_line_error(_check(project))

    assert f"cannot read {path}" in message
    assert "kas YAML" not in message


def test_a_channel_without_the_machine_is_an_error(project: Path, bin_dir: Path) -> None:
    _answers(bin_dir, _config())

    assert "no index for target/other" in _one_line_error(_check(project, "--target", "other"))


def test_a_relative_project_is_read_from_where_the_user_stands(
    project: Path, bin_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _answers(bin_dir, _config(runtime=["a"]))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(project)

    result = CliRunner().invoke(app, ["feed", "check", "--project", ".", "-w", str(workspace)])

    assert result.exit_code == 0, result.output


def test_project_is_required() -> None:
    result = CliRunner().invoke(app, ["feed", "check"])

    assert result.exit_code == 2
    assert "--project" in result.output
