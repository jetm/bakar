"""The feed lifecycle chain through the CLI, with a real server on a loopback port.

``feed refresh --serve`` serves the delta root and records its state there, so
``feed status`` and ``feed stop`` (which resolve the feed root) have to look at
the delta root too. The build step and the config resolvers are faked; the
server start, the HTTP fetch and the stop are real.
"""

from __future__ import annotations

import http.client
import json
import socket
import time
from typing import TYPE_CHECKING, Any

import pytest
from typer.testing import CliRunner

from bakar import feed
from bakar.commands import _feed_config, app
from bakar.commands import _feed_refresh_output as refresh_output
from bakar.commands.feed import deliver as feed_deliver
from bakar.commands.feed import serve as feed_serve_cmd
from bakar.feed import delta as feed_delta
from bakar.feed import serve as feed_serve
from tests._feed_world import World, make_world

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

pytestmark = pytest.mark.unit

RELEASE = "2026"
CHANNEL = "edge"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _refuses(port: int) -> bool:
    """True once the port refuses connections; SIGTERM is async, so poll briefly."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
        except OSError:
            return True
        time.sleep(0.05)
    return False


def _tree_bytes(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


class Chain:
    def __init__(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        self.world = world
        self.port = _free_port()
        self.delta_root = world.feed_root.parent / f"{world.feed_root.name}-delta"
        self.kas = world.tmp / "machine.yml"
        self.kas.write_text("header: {}\n")
        self.project = world.tmp / "proj"
        self.project.mkdir()
        world.cfg.effective_feed_dir = world.feed_root
        monkeypatch.setattr(_feed_config, "_resolve_refresh_cfg", lambda _w, _k: world.cfg)
        monkeypatch.setattr(feed_serve_cmd, "_resolve_daemon_cfg", lambda _w, _k: world.cfg)
        monkeypatch.setattr(refresh_output, "preflight_blocks", lambda **_k: False)
        real_run = feed_deliver._feed_refresh.run_refresh

        def run_with_builder(req: Any, **kw: Any) -> Any:
            return real_run(req, builder=world.builder, **kw)

        monkeypatch.setattr(feed_deliver._feed_refresh, "run_refresh", run_with_builder)

    def invoke(self, *args: str) -> Any:
        return CliRunner().invoke(app, ["feed", *args])

    def refresh(self, *recipes: str) -> Any:
        argv = ["refresh", str(self.kas), "--project", str(self.project)]
        for name in recipes:
            argv += ["--recipe", name]
        return self.invoke(*argv, "--release", RELEASE, "--channel", CHANNEL, "--serve", "--port", str(self.port))

    def fetch(self, rel: str) -> bytes:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", f"/{rel}")
            return conn.getresponse().read()
        finally:
            conn.close()


@pytest.fixture
def chain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Chain]:
    c = Chain(make_world(tmp_path, monkeypatch), monkeypatch)
    c.world.recipe("htop")
    c.world.recipe("nano")
    c.world.stamp("htop")
    c.world.stamp("nano")
    try:
        yield c
    finally:
        feed_serve.stop_serving(c.delta_root)


def test_refresh_serve_status_gc_refresh_stop_chain(chain: Chain) -> None:
    result = chain.refresh("htop")
    assert result.exit_code == 0, result.output
    assert feed_serve.is_serving(chain.delta_root)
    url = f"http://localhost:{chain.port}"

    status = chain.invoke("status")
    assert status.exit_code == 0, status.output
    assert f"serving:  yes, {url}" in status.output

    # gc examines the feed root, which refresh does not write: give it a channel with a pooled file.
    pooled = feed.channel_root(chain.world.feed_root, release=RELEASE, channel=CHANNEL) / "_pkgs" / "00" / "x.rpm"
    pooled.parent.mkdir(parents=True)
    pooled.write_bytes(b"rpm")
    before = _tree_bytes(chain.delta_root.parent)
    preview = chain.invoke("gc", "--release", RELEASE, "--channel", CHANNEL)
    assert preview.exit_code == 0, preview.output
    assert _tree_bytes(chain.delta_root.parent) == before

    channel_rel = f"{RELEASE}/{CHANNEL}"
    first = json.loads(chain.fetch(f"{channel_rel}/{feed_delta.DELTA_NAME}"))
    assert first["built_recipes"] == ["htop"]
    second = chain.invoke(
        *("refresh", str(chain.kas), "--project", str(chain.project)),
        *("--recipe", "htop", "--recipe", "nano", "--release", RELEASE, "--channel", CHANNEL),
    )
    assert second.exit_code == 0, second.output
    served = json.loads(chain.fetch(f"{channel_rel}/{feed_delta.DELTA_NAME}"))
    assert sorted(served["built_recipes"]) == ["htop", "nano"]

    stopped = chain.invoke("stop")
    assert stopped.exit_code == 0, stopped.output
    assert "stopped" in stopped.output
    assert _refuses(chain.port)
    after = chain.invoke("status")
    assert "serving:  no" in after.output


def test_stop_with_nothing_running_keeps_message_and_exit_code(chain: Chain) -> None:
    result = chain.invoke("stop")
    assert result.exit_code == 0
    assert result.output.strip() == "not running"


def test_status_reports_feed_root_server_over_delta(chain: Chain) -> None:
    """A server recorded under the feed root still wins; stop stops that one."""
    chain.world.feed_root.mkdir(parents=True, exist_ok=True)
    pid = feed_serve.start_serving(chain.world.feed_root, port=chain.port)
    assert pid is not None
    try:
        status = chain.invoke("status")
        assert f"serving:  yes, http://localhost:{chain.port}" in status.output
        assert "stopped" in chain.invoke("stop").output
        assert _refuses(chain.port)
    finally:
        feed_serve.stop_serving(chain.world.feed_root)


def test_stop_stops_both_servers_when_feed_and_delta_are_live(chain: Chain) -> None:
    """A plain `feed serve` and a served refresh can run together; stop ends both."""
    other = _free_port()
    chain.world.feed_root.mkdir(parents=True, exist_ok=True)
    delta = feed_serve.delta_root_of(chain.world.feed_root)
    delta.mkdir(parents=True, exist_ok=True)
    assert feed_serve.start_serving(chain.world.feed_root, port=chain.port) is not None
    assert feed_serve.start_serving(delta, port=other) is not None
    try:
        assert "stopped" in chain.invoke("stop").output
        assert _refuses(chain.port)
        assert _refuses(other)
    finally:
        feed_serve.stop_serving(chain.world.feed_root)
        feed_serve.stop_serving(delta)
