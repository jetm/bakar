"""Serve the rendered feed, and report what it holds.

A static file server is the whole requirement: the render output is plain files
with repodata over them, and a client resolves everything by relative path from
``repomd.xml``. Nothing needs an application in front of it, which is also why
the local feed can be trusted to behave like production - the same bytes are
served the same way.

**Loopback by default.** ``python -m http.server`` binds every interface when
given no ``--bind``, which was measured publishing the entire feed root - every
package, every snapshot, and the state directory - to anything that could reach
the host, while the CLI printed ``http://localhost``. A feed is build output, not
a service, so the default is loopback and a wider bind has to be asked for.

The lifecycle is where the rest of the care goes. Two things must not be trusted:

- **A state file that outlives its process.** If a stale file read as "running",
  ``serve`` would refuse to start against a server that is not there, and the
  only recovery is deleting a file the user does not know exists. Liveness is
  therefore checked against the process, not against the file.
- **A spawn that returned.** ``Popen`` succeeding says the fork happened, not
  that the server bound. With output going to ``DEVNULL``, a port collision is
  invisible - the child writes "Address already in use" nowhere and exits. So a
  start is confirmed by connecting to the port, mirroring ``prserv``.

The bound port is recorded alongside the PID rather than re-derived, because
``status`` has no other way to know it: the port is a command-line argument, so a
server started on one port would otherwise be reported on the default.

A container runtime is deliberately not used, though production's local tier
offers one. The render output needs nothing more than a static server, and the
container path's only advantage - reaching the feed by hostname from inside a
container network - matters on macOS rather than here. The two-image confusion
it brings is the top troubleshooting item in the existing tier's own guide.

**One channel alone** is served from a view: a directory that holds one symbolic
link to the channel, at the same ``<release>/<channel>`` path the whole feed has,
so a client's address does not change. The view is the server's root, so every
other channel is outside it. It lies in the user's state directory, because the
folder that holds the feed can belong to root.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING

from bakar import central_service, daemon_log, proc_tree
from bakar.atomic_write import atomic_write_text
from bakar.feed import channel_root
from bakar.feed import layout as feed_layout
from bakar.feed.index import derive_targets
from bakar.feed.retention import pinned_snapshots, pool_entries

if TYPE_CHECKING:
    from pathlib import Path

_VIEWS_SUBDIR = "feed-serve"

DEFAULT_PORT = 8080

# Loopback, not 0.0.0.0. See the module docstring.
DEFAULT_BIND = "127.0.0.1"

_STARTUP_PROBE_DEADLINE_SECONDS = 5.0
_STARTUP_PROBE_INTERVAL_SECONDS = 0.1


@dataclass(frozen=True)
class ChannelRef:
    """One ``<release>/<channel>`` of the feed rooted at ``feed_root``."""

    feed_root: Path
    release: str
    channel: str

    @property
    def directory(self) -> Path:
        """Return where the channel lies, whether or not it exists."""
        return channel_root(self.feed_root, release=self.release, channel=self.channel)


def _state_dir(feed_root: Path) -> Path:
    """Return ``<feed_root>/.bakar``, mirroring the prserv state convention."""
    return feed_root / feed_layout.STATE_DIR


def _statefile(feed_root: Path) -> Path:
    return _state_dir(feed_root) / feed_layout.SERVE_STATE


def delta_root_of(feed_root: Path) -> Path:
    """Return the delta root ``feed refresh`` builds and serves next to ``feed_root``."""
    return feed_root.parent / f"{feed_root.name}{feed_layout.DELTA_SUFFIX}"


def serving_root(feed_root: Path) -> Path:
    """Return the root a live server is recorded under, preferring the feed root.

    ``refresh --serve`` records its state under the delta root, so ``status``
    falls back to it when the feed root has no live server. With neither serving
    the feed root is returned, so today's messages are kept. ``stop`` does not use
    this: it stops the server under each root, because a plain ``feed serve`` and
    a served refresh can run side by side.
    """
    delta = delta_root_of(feed_root)
    if not is_serving(feed_root) and is_serving(delta):
        return delta
    return feed_root


def _views_dir(feed_root: Path) -> Path:
    """Return the directory of this feed's channel views, the same for every path to the feed."""
    resolved = feed_root.resolve()
    digest = hashlib.sha256(os.fsencode(resolved)).hexdigest()[:12]
    return daemon_log.STATE_DIR / _VIEWS_SUBDIR / f"{resolved.name}-{digest}"


def channel_view(ref: ChannelRef) -> Path:
    """Return the root a server of only ``<release>/<channel>`` is given and recorded under."""
    return _views_dir(ref.feed_root) / ref.release / ref.channel


def open_channel_view(ref: ChannelRef) -> Path:
    """Create the view of one channel and return it.

    Raises ``OSError`` when the channel does not exist, before anything is
    created, and when something other than a link is where the link belongs.
    """
    target = ref.directory.resolve(strict=True)
    view = channel_view(ref)
    link = view / ref.release / ref.channel
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink():
        if link.readlink() == target:
            return view
        link.unlink()
    link.symlink_to(target)
    return view


def channel_views(feed_root: Path) -> list[Path]:
    """Return the views of this feed that have a state file, running or not."""
    return sorted(view for view in _views_dir(feed_root).glob("*/*") if _statefile(view).is_file())


def serve_argv(feed_root: Path, *, port: int = DEFAULT_PORT, bind: str = DEFAULT_BIND) -> list[str]:
    """Return the argv for a static server rooted at the feed.

    ``--directory`` rather than a chdir so the server has no ambient dependence
    on the caller's working directory, and ``--bind`` always passed explicitly so
    the interface is never left to http.server's all-interfaces default.
    """
    return [
        sys.executable,
        "-m",
        "http.server",
        str(port),
        "--bind",
        bind,
        "--directory",
        str(feed_root),
    ]


def _read_state(feed_root: Path) -> dict[str, object]:
    """Return the recorded server state, or an empty mapping."""
    try:
        state = json.loads(_statefile(feed_root).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    return state if isinstance(state, dict) else {}


def _pid_of(feed_root: Path) -> int | None:
    """Return the recorded PID, or None when absent or unparseable."""
    pid = _read_state(feed_root).get("pid")
    return pid if type(pid) is int and pid > 0 else None


def recorded_port(feed_root: Path) -> int | None:
    """Return the port the running server was started on, if it is recorded."""
    port = _read_state(feed_root).get("port")
    return port if isinstance(port, int) else None


def _alive(pid: int) -> bool:
    """True when ``pid`` names a live process this user can signal."""
    return proc_tree.pid_alive(pid)


def _is_feed_server(pid: int, feed_root: Path) -> bool:
    """True when ``pid`` is alive and is the static server recorded for ``feed_root``.

    A state file outlives a reboot or a crash, and a recycled PID then names an
    unrelated process of the same user that ``stop`` would SIGTERM. Where
    ``/proc`` exists the command line must be an ``http.server`` serving this
    root; where it does not, liveness is all that can be checked.
    """
    if not _alive(pid):
        return False
    if not os.path.isdir("/proc"):
        return True
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            argv = handle.read().split(b"\0")
    except OSError:
        return False
    return b"http.server" in argv and str(feed_root).encode() in argv


def is_serving(feed_root: Path) -> bool:
    """True only when the recorded PID names a live feed server for this root.

    A stale or unparseable state file reads as not running, deliberately - see
    the module docstring on why trusting the file is unrecoverable.
    """
    pid = _pid_of(feed_root)
    return pid is not None and _is_feed_server(pid, feed_root)


def port_available(bind: str, port: int) -> bool:
    """True when ``port`` can be bound on ``bind`` right now.

    Asked BEFORE spawning, because a probe afterwards cannot tell "our child
    bound" from "something else already answers here" - and the second case
    would otherwise record a PID for a child that died on EADDRINUSE and report
    a server that is not ours. Racy by nature, which is why the post-spawn
    liveness check below stays.
    """
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((bind, port))
        except OSError:
            return False
    return True


def start_serving(feed_root: Path, *, port: int = DEFAULT_PORT, bind: str = DEFAULT_BIND) -> int | None:
    """Start the server in the background and return its PID, or None.

    None means the server did not come up - almost always the port being taken.
    Confirmed rather than assumed from ``Popen`` returning, and no state is
    recorded for a server that never bound, so a failed start cannot leave
    behind a file that makes the next ``serve`` refuse.
    """
    if not port_available(bind, port):
        return None

    state = _state_dir(feed_root)
    state.mkdir(parents=True, exist_ok=True)
    process = subprocess.Popen(
        serve_argv(feed_root, port=port, bind=bind),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )

    deadline = time.monotonic() + _STARTUP_PROBE_DEADLINE_SECONDS
    while time.monotonic() < deadline:
        # Death is checked FIRST: a child that already exited did not bind, no
        # matter what now answers on the port.
        if process.poll() is not None:
            return None
        if central_service.is_listening(bind, port):
            try:
                atomic_write_text(
                    _statefile(feed_root),
                    json.dumps({"pid": process.pid, "port": port, "bind": bind}) + "\n",
                )
            except OSError:
                # No state means no way to stop it later: do not leave it running.
                process.kill()
                raise
            return process.pid
        time.sleep(_STARTUP_PROBE_INTERVAL_SECONDS)

    # Never bound inside the deadline. Kill the child rather than leaving an
    # untracked process behind holding whatever it did manage to open.
    with suppress(OSError):
        process.kill()
    return None


def stop_serving(feed_root: Path) -> bool:
    """Stop the server, returning whether one was actually running.

    Clears the state file either way, so a stale one never blocks the next
    start. Idempotent, so a caller need not check first.
    """
    pid = _pid_of(feed_root)
    running = pid is not None and _is_feed_server(pid, feed_root)
    if running and pid is not None:
        with suppress(OSError):
            os.kill(pid, signal.SIGTERM)
    with suppress(OSError):
        _statefile(feed_root).unlink()
    return running


def feed_status(ref: ChannelRef, *, port: int = DEFAULT_PORT) -> dict[str, object]:
    """Report what the feed holds, without starting anything.

    Answers on an empty or malformed feed rather than raising: status is what a
    user runs to find out what is wrong, so it has to survive the feed being
    wrong.

    ``port`` is only a fallback for the not-serving case. A running server's port
    comes from what it recorded, so this cannot report a URL the server is not
    actually on.
    """
    channel_dir = ref.directory
    server_root = serving_root(ref.feed_root)
    serving = is_serving(server_root)
    live_port = recorded_port(server_root) if serving else None
    shown_port = live_port if live_port is not None else port

    return {
        "feed_root": ref.feed_root,
        "channel_root": channel_dir,
        "targets": list(derive_targets(channel_dir)),
        "pool_entries": len(pool_entries(channel_dir)),
        "snapshots": sorted(pinned_snapshots(channel_dir)),
        "serving": serving,
        "url": f"http://localhost:{shown_port}",
    }
