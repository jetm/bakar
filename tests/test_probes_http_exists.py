"""head_status: the HEAD answer's status, or None when nothing answers in time."""

from __future__ import annotations

import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from bakar.probes import head_status


def _serve(status: int):
    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        # BaseHTTPRequestHandler.log_message takes (format, *args); this handler discards both.
        def log_message(self, *args):  # ty: ignore[incompatible-method-override]
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return server


@pytest.mark.parametrize("status", [200, 204, 302, 404, 500])
def test_head_status_returns_the_answered_status(status):
    server = _serve(status)
    try:
        url = f"http://127.0.0.1:{server.server_port}/x"
        assert head_status(url, 2.0) == status
    finally:
        server.shutdown()
        server.server_close()


def test_closed_port_has_no_status():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert head_status(f"http://127.0.0.1:{port}/x", 0.5) is None


def test_silent_listener_respects_the_deadline():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]
        start = time.monotonic()
        assert head_status(f"http://127.0.0.1:{port}/x", 0.2) is None
        assert time.monotonic() - start < 1.0
