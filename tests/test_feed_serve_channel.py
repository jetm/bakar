"""Tests for serving one channel of the feed alone.

The servers are real ``http.server`` children on free loopback ports, started
through the command as a user would. The ``servers`` fixture records each child
and ends it by its own process object, so none survives a failing test.
"""

from __future__ import annotations

import dataclasses
import hashlib
import http.client
import os
import socket
import subprocess
from pathlib import Path
from unittest import mock

import pytest
from typer.testing import CliRunner

from bakar import daemon_log
from bakar.commands import app
from bakar.feed import serve as feed_serve
from bakar.feed.serve import ChannelRef

pytestmark = pytest.mark.unit


@pytest.fixture
def servers(monkeypatch):
    """Every child process the test starts; all are ended afterwards."""
    started: list[subprocess.Popen] = []
    real_popen = subprocess.Popen

    def _recording_popen(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        started.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", _recording_popen)
    yield started
    for process in started:
        process.kill()
        process.wait()


@pytest.fixture
def feed_root(tmp_path: Path) -> Path:
    root = tmp_path / "feed"
    for release, channel in (("2026", "lab"), ("2026", "other"), ("2024", "edge")):
        directory = root / release / channel
        directory.mkdir(parents=True)
        (directory / "targets.json").write_text(f"{release}/{channel}")
    return root


@pytest.fixture
def feed(tmp_path: Path, feed_root: Path):
    """Run one ``bakar feed`` command against the test's own feed."""
    cfg = mock.Mock(effective_feed_dir=feed_root, resolved_tmpdir=tmp_path / "tmp", workspace=tmp_path)

    def _run(*args: str):
        with mock.patch("bakar.commands.feed.serve._resolve_daemon_cfg", return_value=cfg):
            return CliRunner().invoke(app, ["feed", *args])

    return _run


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _serve_args(release: str, channel: str, port: int) -> tuple[str, ...]:
    return ("serve", "--release", release, "--channel", channel, "--port", str(port))


def _get(port: int, path: str) -> tuple[int, str]:
    """Request ``path`` exactly as written; http.client does not normalize it."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, response.read().decode()
    finally:
        connection.close()


def _view_entries(view: Path) -> list[str]:
    """Everything in a view, without following its link."""
    return sorted(
        str((Path(base) / name).relative_to(view))
        for base, directories, files in os.walk(view)
        for name in (*directories, *files)
    )


# --- the channel reference -------------------------------------------------


def test_a_channel_reference_names_its_directory(tmp_path) -> None:
    ref = ChannelRef(tmp_path, "2026", "lab")

    assert ref.directory == tmp_path / "2026" / "lab"


def test_a_channel_reference_cannot_be_changed(tmp_path) -> None:
    ref = ChannelRef(tmp_path, "2026", "lab")

    with pytest.raises(dataclasses.FrozenInstanceError):
        ref.channel = "other"  # ty: ignore[invalid-assignment]


# --- the view --------------------------------------------------------------


def test_the_view_lies_in_the_state_directory_under_the_feeds_hash(feed_root, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(daemon_log, "STATE_DIR", tmp_path / "state")
    digest = hashlib.sha256(str(feed_root.resolve()).encode()).hexdigest()[:12]

    view = feed_serve.channel_view(ChannelRef(feed_root, "2026", "lab"))

    assert view == tmp_path / "state" / "feed-serve" / f"feed-{digest}" / "2026" / "lab"
    assert not (tmp_path / "state").exists()


def test_a_feed_reached_through_a_link_has_the_same_view(feed_root, tmp_path) -> None:
    alias = tmp_path / "alias"
    alias.symlink_to(feed_root)

    real = ChannelRef(feed_root, "2026", "lab")
    linked = ChannelRef(alias, "2026", "lab")

    assert feed_serve.channel_view(linked) == feed_serve.channel_view(real)


def test_opening_a_view_twice_leaves_one_link_to_the_channel(feed_root) -> None:
    feed_serve.open_channel_view(ChannelRef(feed_root, "2026", "lab"))
    view = feed_serve.open_channel_view(ChannelRef(feed_root, "2026", "lab"))

    assert _view_entries(view) == ["2026", "2026/lab"]
    assert (view / "2026" / "lab").readlink() == (feed_root / "2026" / "lab").resolve()


def test_a_link_to_another_place_is_replaced(feed_root) -> None:
    link = feed_serve.channel_view(ChannelRef(feed_root, "2026", "lab")) / "2026" / "lab"
    link.parent.mkdir(parents=True)
    link.symlink_to(feed_root / "2026" / "other")

    feed_serve.open_channel_view(ChannelRef(feed_root, "2026", "lab"))

    assert link.readlink() == (feed_root / "2026" / "lab").resolve()


@pytest.mark.parametrize("kind", ["file", "directory"])
def test_anything_else_at_the_link_path_refuses_in_one_line(feed_root, feed, servers, kind) -> None:
    link = feed_serve.channel_view(ChannelRef(feed_root, "2026", "lab")) / "2026" / "lab"
    link.parent.mkdir(parents=True)
    if kind == "file":
        link.write_text("mine")
    else:
        link.mkdir()

    result = feed(*_serve_args("2026", "lab", _free_port()))

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert len(result.output.splitlines()) == 1
    assert str(link) in result.output
    assert not link.is_symlink()
    assert servers == []


def test_a_channel_that_does_not_exist_opens_no_view(feed_root) -> None:
    with pytest.raises(FileNotFoundError):
        feed_serve.open_channel_view(ChannelRef(feed_root, "2026", "typo"))

    assert not (daemon_log.STATE_DIR / "feed-serve").exists()


def test_only_views_with_a_state_file_of_this_feed_are_listed(feed_root, tmp_path) -> None:
    other_feed = tmp_path / "elsewhere" / "feed"
    (other_feed / "2026" / "lab").mkdir(parents=True)
    opened = feed_serve.open_channel_view(ChannelRef(feed_root, "2026", "lab"))
    feed_serve.open_channel_view(ChannelRef(feed_root, "2026", "other"))
    foreign = feed_serve.open_channel_view(ChannelRef(other_feed, "2026", "lab"))
    for view in (opened, foreign):
        (view / ".bakar").mkdir()
        (view / ".bakar" / "serve.json").write_text("{}")

    assert feed_serve.channel_views(feed_root) == [opened]


# --- the command -----------------------------------------------------------


def test_one_channel_answers_and_no_other(feed_root, feed, servers) -> None:
    port = _free_port()

    result = feed(*_serve_args("2026", "lab", port))

    assert result.exit_code == 0, result.output
    assert "2026/lab" in result.output
    assert f"http://localhost:{port}" in result.output
    assert _get(port, "/2026/lab/targets.json") == (200, "2026/lab")
    for path in (
        "/2026/other/targets.json",
        "/2024/edge/targets.json",
        "/2026/lab/../other/targets.json",
        "/2026/lab/%2e%2e/other/targets.json",
        "/2026/lab/%2E%2E%2Fother/targets.json",
        "/2026/lab/../../2024/edge/targets.json",
        "/2026/lab/%2e%2e/%2e%2e/2024/edge/targets.json",
        "/../../../2026/other/targets.json",
    ):
        assert _get(port, path)[0] == 404, path
    view = feed_serve.channel_view(ChannelRef(feed_root, "2026", "lab"))
    assert _view_entries(view) == [".bakar", ".bakar/serve.json", "2026", "2026/lab"]


def test_the_server_binds_loopback_only(feed, servers) -> None:
    """A wildcard bind would answer on every address of 127.0.0.0/8 too."""
    port = _free_port()
    assert feed(*_serve_args("2026", "lab", port)).exit_code == 0

    argv = servers[0].args
    assert argv[argv.index("--bind") + 1] == "127.0.0.1"
    with socket.socket() as sock:
        sock.settimeout(5)
        assert sock.connect_ex(("127.0.0.2", port)) != 0


def test_a_second_serve_of_the_channel_names_the_running_one(feed, servers) -> None:
    port = _free_port()
    feed(*_serve_args("2026", "lab", port))

    result = feed(*_serve_args("2026", "lab", _free_port()))

    assert result.exit_code == 0
    assert "already serving" in result.output
    assert "2026/lab" in result.output
    assert str(port) in result.output
    assert len(servers) == 1


@pytest.mark.parametrize("option", ["--release", "--channel"])
def test_one_option_alone_is_a_usage_error(feed, servers, option) -> None:
    result = feed("serve", option, "2026", "--port", str(_free_port()))

    assert result.exit_code == 2
    assert "--release and --channel go together" in result.output
    assert servers == []


@pytest.mark.parametrize("name", ["", ".", "..", "a/b"])
@pytest.mark.parametrize("position", [0, 1])
def test_a_name_that_is_not_one_directory_is_a_usage_error(feed, servers, name, position) -> None:
    names = ["2026", "lab"]
    names[position] = name

    result = feed(*_serve_args(names[0], names[1], _free_port()))

    assert result.exit_code == 2
    assert "must be one directory name" in result.output
    assert servers == []
    assert not (daemon_log.STATE_DIR / "feed-serve").exists()


def test_a_missing_channel_exits_one_with_its_path_and_creates_nothing(feed_root, feed, servers) -> None:
    result = feed(*_serve_args("2026", "typo", _free_port()))

    assert result.exit_code == 1
    assert str(feed_root / "2026" / "typo") in result.output
    assert not (feed_root / "2026" / "typo").exists()
    assert not (daemon_log.STATE_DIR / "feed-serve").exists()
    assert servers == []


def test_an_unwritable_state_directory_is_one_line(feed, servers) -> None:
    daemon_log.STATE_DIR.parent.mkdir(parents=True, exist_ok=True)
    daemon_log.STATE_DIR.write_text("a file, so nothing can be created below it")

    result = feed(*_serve_args("2026", "lab", _free_port()))

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert len(result.output.splitlines()) == 1
    assert servers == []


def test_status_lists_and_stop_ends_every_server_of_the_feed(feed, servers) -> None:
    ports = [_free_port() for _ in range(3)]
    feed("serve", "--port", str(ports[0]))
    feed(*_serve_args("2026", "lab", ports[1]))
    feed(*_serve_args("2024", "edge", ports[2]))
    assert len(servers) == 3

    serving = [line for line in feed("status").output.splitlines() if line.startswith("serving:")]
    assert serving == [
        f"serving:  yes, http://localhost:{ports[0]}",
        f"serving:  2024/edge, http://localhost:{ports[2]}",
        f"serving:  2026/lab, http://localhost:{ports[1]}",
    ]

    result = feed("stop")

    assert "stopped" in result.output
    for process in servers:
        process.wait(timeout=5)
    assert [line for line in feed("status").output.splitlines() if line.startswith("serving:")] == ["serving:  no"]
    assert "not running" in feed("stop").output


def test_stop_ends_a_channel_server_when_nothing_else_runs(feed_root, feed, servers) -> None:
    """Also after the channel itself is gone: the state file is what stop goes by."""
    feed(*_serve_args("2026", "lab", _free_port()))
    (feed_root / "2026" / "lab").rename(feed_root / "2026" / "moved")

    assert "stopped" in feed("stop").output

    servers[0].wait(timeout=5)


def test_status_leaves_out_a_server_that_died(feed, servers) -> None:
    feed(*_serve_args("2026", "lab", _free_port()))
    servers[0].kill()
    servers[0].wait()

    assert "2026/lab" not in feed("status").output
