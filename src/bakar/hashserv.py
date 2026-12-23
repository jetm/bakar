"""Workspace-scoped bitbake-hashserv daemon helpers.

This module owns the lifecycle of a ``bitbake-hashserv`` daemon keyed to a
*state directory*. A persistent daemon lets cross-build sstate hash equivalence
accumulate instead of being rebuilt from scratch on every ``bakar build``
(which is what ``BB_HASHSERVE = "auto"`` does).

Two locations are kept deliberately separate:

- The **state key** (``state_key``) is where the daemon's port, PID, and SQLite
  DB live, and is what the listen port is derived from. Keying it to the
  shared ``SSTATE_DIR`` (see :attr:`BuildConfig.hashserv_state_key`) lets every
  workspace that shares one sstate cache share one daemon and one equivalence
  DB - the cache and its hash index stay paired.
- The **binary root** (``binary_root``) is where the ``bitbake-hashserv``
  executable is found. The daemon binary is sourced exclusively from the synced
  workspace (``<binary_root>/sources/poky/bitbake/bin/bitbake-hashserv``); we
  deliberately do NOT fall back to a host PATH lookup, because the daemon's wire
  protocol must match the bitbake the build will run against.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING

from bakar import central_service, daemon_log, mounts
from bakar.atomic_write import atomic_write_text
from bakar.proc_tree import pid_alive

if TYPE_CHECKING:
    from bakar.config import BuildConfig

_PID_FILENAME = "hashserv.pid"
_PORT_FILENAME = "hashserv.port"
_MAX_PORT = 65535
_DB_FILENAME = "hashserv.db"
_STDERR_FILENAME = "hashserv.stderr"
_STATE_SUBDIR = ".bakar"
_BINARY_NAME = "bitbake-hashserv"
_TERM_GRACE_SECONDS = 5
_STARTUP_PROBE_DEADLINE_SECONDS = 2.0


class NetworkStateDirError(RuntimeError):
    """A daemon's state directory sits on a network or undetermined filesystem.

    Raised instead of returning ``None`` so a caller cannot mistake a refusal
    for "binary not synced yet" - the two return-None-silently cases
    :func:`ensure_running` documents elsewhere. Returning ``None`` here would
    make the build omit ``BB_HASHSERVE``/``PRSERV_HOST`` and fall back to
    bitbake's own auto-started server, whose SQLite DB lands in the same
    network-backed SSTATE_DIR this guard exists to keep it off of.
    """


def network_state_reason(state_key: Path, *, service: str, setting: str) -> str | None:
    """Return a refusal message when ``state_key``'s daemon state is unsafe.

    Classifies ``state_key / <state-subdir>`` - the directory the daemon
    actually creates its SQLite/PID/port state in - NOT ``state_key`` itself.
    A caller can configure a state key whose top level is local while the
    ``.bakar`` subdirectory underneath it is itself a symlink, bind mount, or
    nested mount pointing at NFS; classifying the parent alone would report
    safe and let the daemon write network-backed state anyway, defeating this
    guard entirely.

    Treats both ``True`` (confirmed NFS) and ``None`` (undetermined - see
    :func:`bakar.mounts.is_path_on_nfs`) as unsafe: an undetermined mount may
    be an autofs trap that resolves to NFS on first access, and a daemon's
    SQLite state directory has no tolerance for a peer node writing to the
    same file. Only a confirmed ``False`` (local filesystem) is safe.

    Calls ``mounts.is_path_on_nfs`` through the module attribute (rather than
    importing the name directly) so tests can patch
    ``bakar.mounts.is_path_on_nfs`` and have this function observe the patch.
    """
    state_dir = state_key / _STATE_SUBDIR
    verdict = mounts.is_path_on_nfs(state_dir)
    if verdict is False:
        return None
    fs_desc = "nfs" if verdict else "an undetermined filesystem"
    return (
        f"{service} state directory {state_dir} is on {fs_desc}; "
        f"set [build] {setting} to the central {service}, or point sstate_dir at local disk"
    )


def daemon_state_refusal(cfg: BuildConfig) -> str | None:
    """Return a refusal message when a configured daemon's state is unsafe.

    Checks hashserv first (when hash-equivalence is on and no central
    ``bb_hashserve`` endpoint is configured), then prserv (when running in
    host mode with no central ``prserv_host`` endpoint configured). A node
    pointed at the central tier for a service is never checked for that
    service - the per-workspace daemon never starts, so its state directory
    is never touched.
    """
    if cfg.bb_hashserve is None and cfg.use_hashequiv:
        reason = network_state_reason(cfg.hashserv_state_key, service="hashserv", setting="bb_hashserve")
        if reason is not None:
            return reason
    if cfg.prserv_host is None:
        return network_state_reason(cfg.prserv_state_key, service="prserv", setting="prserv_host")
    return None


def _workspace_port(state_key: Path) -> int:
    """Port for ``state_key`` (unsalted; prserv salts its own)."""
    return central_service.workspace_port(state_key)


def _find_binary(binary_root: Path) -> Path | None:
    """Return the workspace ``bitbake-hashserv`` path, or None if absent."""
    return central_service.find_workspace_tool(binary_root, _BINARY_NAME)


def _state_dir(state_key: Path) -> Path:
    """Return ``<state_key>/.bakar`` (the daemon state directory)."""
    return state_key / _STATE_SUBDIR


def _read_pid(state_key: Path) -> int | None:
    """Return the PID recorded for the daemon, or None on any failure.

    Treats every error path - missing file, unreadable file, unparseable
    content - as "no recorded PID". Callers cannot distinguish the
    failures and do not need to: each one means "we have no live
    reference to a daemon".
    """
    pid_file = _state_dir(state_key) / _PID_FILENAME
    try:
        raw = pid_file.read_text()
    except OSError:
        return None
    try:
        return int(raw.strip())
    except ValueError:
        return None


def read_state(state_key: Path) -> tuple[int, int] | None:
    """Return ``(pid, port)`` recorded for the daemon, or None.

    None when either file is absent, unreadable or not an integer, or the port
    is outside 1..65535: a half recorded daemon (or a stale or forged port file)
    is not a daemon a caller can reach, and must never print as a URL.
    """
    pid = _read_pid(state_key)
    port = _read_port(state_key)
    if pid is None or port is None:
        return None
    return pid, port


def _read_port(state_key: Path) -> int | None:
    """Return the recorded port when it is an integer in 1..65535, else None."""
    try:
        port = int((_state_dir(state_key) / _PORT_FILENAME).read_text().strip())
    except OSError, ValueError:
        return None
    return port if 1 <= port <= _MAX_PORT else None


def bound_url(port: int, bind_host: str | None = None) -> str:
    """Return the ``ws://`` URL for a daemon bound on ``port``.

    Uses ``bind_host`` when given, else ``localhost``.
    """
    return f"ws://{bind_host or 'localhost'}:{port}"


def binary_available(binary_root: Path) -> bool:
    """True when the workspace's bitbake-hashserv binary exists under binary_root.

    When present, ``ensure_running`` can spawn the persistent daemon (the build
    does this automatically), so a not-yet-running daemon is benign. When absent,
    the build silently falls back to bitbake's per-build ``auto`` server and loses
    the persistent cross-build hash-equivalence DB.
    """
    return _find_binary(binary_root) is not None


def _pid_alive(pid: int) -> bool:
    """Return True iff ``pid`` is alive AND its cmdline names the daemon.

    The cmdline check guards against PID recycling: a host reboot or a
    long-lived state key can leave a stale PID file pointing at a now-
    unrelated process. ``/proc/<pid>/cmdline`` is NUL-separated, so we
    read bytes and look for the binary name as a substring rather than
    splitting on NUL.
    """
    if not pid_alive(pid):
        return False
    cmdline_path = Path(f"/proc/{pid}/cmdline")
    try:
        cmdline_bytes = cmdline_path.read_bytes()
    except OSError:
        return False
    return _BINARY_NAME.encode() in cmdline_bytes


def is_running(state_key: Path) -> bool:
    """Return True iff the recorded PID is alive AND its cmdline names the daemon."""
    pid = _read_pid(state_key)
    return pid is not None and _pid_alive(pid)


def _bind_host_port(argv: tuple[str, ...]) -> tuple[str, int] | None:
    """Return ``(host, port)`` from a daemon's ``--bind ws://HOST:PORT`` argument, or None."""
    if "--bind" not in argv[:-1]:
        return None
    value = argv[argv.index("--bind") + 1]
    if not value.startswith("ws://"):
        return None
    host, _, tail = value.removeprefix("ws://").rpartition(":")
    if tail.isascii() and tail.isdigit() and 1 <= int(tail) <= 65535:
        return host, int(tail)
    return None


def _bind_port(argv: tuple[str, ...]) -> int | None:
    """Return the port in a daemon's ``--bind ws://HOST:PORT`` argument, or None."""
    parsed = _bind_host_port(argv)
    return parsed[1] if parsed is not None else None


def _recorded_bind_host(state_key: Path) -> str | None:
    """Return the host the recorded daemon's own ``--bind`` names, or None when unreadable."""
    pid = _read_pid(state_key)
    if pid is None:
        return None
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    parsed = _bind_host_port(tuple(os.fsdecode(arg) for arg in raw.split(b"\0")))
    return parsed[0] if parsed is not None else None


_WILDCARD_HOSTS = frozenset({"0.0.0.0", "::"})
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _serves(bound: str, requested: str) -> bool:
    """Whether a daemon bound to ``bound`` answers clients that use ``requested``.

    A wildcard bind covers every address, and the loopback names are one place.
    """
    return bound == requested or bound in _WILDCARD_HOSTS or (bound in _LOOPBACK_HOSTS and requested in _LOOPBACK_HOSTS)


def _adoptable_port(argv: tuple[str, ...], database: Path, bind_host: str) -> int | str:
    """Return the port a found daemon answers on, or the reason it cannot be adopted."""
    parsed = _bind_host_port(argv)
    if parsed is None:
        return "its --bind names no ws:// port"
    host, port = parsed
    if not _serves(host, bind_host):
        return f"it is bound to ws://{host}:{port}, not {bind_host}"
    if not database.exists():
        return "its database file is gone"
    if not central_service.wait_listening(bind_host, port, _STARTUP_PROBE_DEADLINE_SECONDS):
        return f"it does not answer on ws://{bind_host}:{port}"
    return port


def ensure_running(state_key: Path, *, binary_root: Path, bind_host: str = "localhost") -> str | None:
    """Ensure a hashserv daemon for ``state_key`` is running; return its URL.

    The daemon's port, PID, and DB are keyed to ``state_key`` (so callers that
    share a state key share one daemon), while the ``bitbake-hashserv`` binary
    is sourced from ``binary_root`` (the synced workspace).

    Returns ``f"ws://localhost:{port}"`` when the daemon is reachable (either
    already running, or freshly spawned and passed the TCP startup probe).
    A recorded daemon whose own ``--bind`` names another host than
    ``bind_host`` is not reported: it is left running with its state files, one
    line pointing at ``bakar hashserv stop`` is appended to the stderr log, and
    ``None`` is returned. One whose command line cannot be read is reused.
    Returns ``None`` silently when the workspace bitbake-hashserv binary has
    not been synced yet, when the derived port cannot be bound (the reason is
    written to ``<state_dir>/hashserv.stderr`` and nothing is spawned), or
    when a fresh spawn never reached the TCP probe
    success within ``_STARTUP_PROBE_DEADLINE_SECONDS`` (in which case the
    daemon's stderr is captured to ``<state_dir>/hashserv.stderr`` and any
    surviving child process is sent SIGTERM).

    When no PID file vouches for a daemon but a live ``bitbake-hashserv``
    process of this user serves the state key's database, it is adopted
    (port file, then PID file) once it answers on the port its own ``--bind``
    argument names, whether or not the binary has been synced. If every such
    process fails that test, nothing is spawned, no state file is written, the
    first process (lowest pid) and the reason are recorded in the stderr log
    with a pointer to ``bakar hashserv stop``, and ``None`` is returned.

    The PID/port files are only written after the TCP probe succeeds, so a
    failed startup never leaves authoritative state behind for the next
    invocation to mis-interpret.

    Raises :class:`NetworkStateDirError` before creating any state dir, PID
    file, or process when ``state_key``'s state directory is on NFS or an
    undetermined filesystem - see :func:`network_state_reason`.
    """
    reason = network_state_reason(state_key, service="hashserv", setting="bb_hashserve")
    if reason is not None:
        raise NetworkStateDirError(reason)

    state_dir = _state_dir(state_key)
    port_file = state_dir / _PORT_FILENAME
    pid_file = state_dir / _PID_FILENAME

    if is_running(state_key):
        recorded_host = _recorded_bind_host(state_key)
        if recorded_host is not None and not _serves(recorded_host, bind_host):
            # Not restarted: other builds may be using it. append: it owns this log.
            daemon_log.record_refusal(
                state_dir / _STDERR_FILENAME,
                state_dir,
                f"bitbake-hashserv pid {_read_pid(state_key)} is bound to {recorded_host}, not {bind_host}; "
                "run 'bakar hashserv stop'",
                append=True,
            )
            return None
        recorded_port = _read_port(state_key)
        if recorded_port is not None:
            port = recorded_port
        else:
            # Port file missing, corrupt or out of range (PID/port written non-atomically;
            # crash between the two writes leaves an orphan PID file). The live
            # daemon is deterministically bound to _workspace_port(state_key),
            # so recover the port from there and rewrite the port file rather
            # than respawning onto the port the daemon still holds.
            port = _workspace_port(state_key)
            atomic_write_text(port_file, f"{port}\n")
        # A wildcard bind does not prove that the requested address exists on this host.
        if recorded_host not in (None, bind_host) and not central_service.wait_listening(
            bind_host, port, _STARTUP_PROBE_DEADLINE_SECONDS
        ):
            daemon_log.record_refusal(
                state_dir / _STDERR_FILENAME,
                state_dir,
                f"bitbake-hashserv pid {_read_pid(state_key)} is bound to {recorded_host} but does not answer "
                f"on ws://{bind_host}:{port}; run 'bakar hashserv stop'",
                append=True,
            )
            return None
        return f"ws://{bind_host}:{port}"

    # A live daemon of this state key whose PID file is gone is adopted when it
    # answers on the port its own command line names, so no second daemon is
    # spawned onto its database. When none can be adopted the start refuses.
    database = state_dir / _DB_FILENAME
    found = central_service.find_owned_daemons(_BINARY_NAME, database)
    first_refusal: tuple[int, str] | None = None
    for daemon in found:
        port_or_reason = _adoptable_port(daemon.argv, database, bind_host)
        if isinstance(port_or_reason, int) and not _pid_alive(daemon.pid):
            port_or_reason = "it exited while being probed"
        if isinstance(port_or_reason, int):
            # Port file first, PID file last: the PID file is what is_running trusts.
            atomic_write_text(port_file, f"{port_or_reason}\n")
            atomic_write_text(pid_file, f"{daemon.pid}\n")
            return f"ws://{bind_host}:{port_or_reason}"
        if first_refusal is None:
            first_refusal = (daemon.pid, port_or_reason)
    if first_refusal is not None:
        pid, why = first_refusal
        # append: the live daemon owns this file, so truncating it would erase its own output.
        daemon_log.record_refusal(
            state_dir / _STDERR_FILENAME,
            state_dir,
            f"bitbake-hashserv pid {pid} already serves {database} but cannot be adopted ({why}); "
            "run 'bakar hashserv stop'",
            append=True,
        )
        return None

    binary = _find_binary(binary_root)
    if binary is None:
        return None

    port = _workspace_port(state_key)
    state_dir.mkdir(parents=True, exist_ok=True)

    # A foreign listener (or any unbindable address) on the derived port would
    # make the spawned daemon exit while the TCP probe still succeeds against
    # the other process. Refuse before spawning and leave no PID/port file.
    conflict = central_service.bind_conflict(bind_host, port)
    if conflict is not None:
        daemon_log.record_refusal(
            state_dir / _STDERR_FILENAME, state_dir, f"{conflict}; bitbake-hashserv was not started"
        )
        return None
    # BitBake's default anonymous rights let any client delete the database, so a
    # daemon other hosts can reach is limited to read and report; a value the user
    # exported wins. The variable, not --anon-perms: a BitBake older than 2.8
    # ignores the variable but would reject the option.
    env = None if bind_host == "localhost" else {"HASHSERVER_ANON_PERMS": "@read,@report", **os.environ}

    # Redirect daemon stderr directly to a log file rather than PIPE so the
    # daemon never blocks when the kernel pipe buffer fills (default 64 KiB)
    # on verbose or long-running builds. stderr_target closes the handle even
    # when Popen raises.
    with daemon_log.stderr_target(str(binary), state_dir, log_path=state_dir / _STDERR_FILENAME) as stderr_fh:
        proc = subprocess.Popen(
            [
                str(binary),
                "--bind",
                f"ws://{bind_host}:{port}",
                "--database",
                str(state_dir / _DB_FILENAME),
            ],
            stdout=subprocess.DEVNULL,
            stderr=stderr_fh if stderr_fh is not None else subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )

    deadline = time.monotonic() + _STARTUP_PROBE_DEADLINE_SECONDS
    while True:
        if proc.poll() is not None:
            _abort_startup(proc, state_dir)
            return None
        if not central_service.is_listening(bind_host, port):
            if time.monotonic() > deadline:
                _abort_startup(proc, state_dir)
                return None
            time.sleep(0.1)
            continue
        # A listener that took the port after the bind test can answer the probe while
        # our daemon is still dying on address-in-use. This narrows that window
        # (it cannot close it: the daemon needs about 100 ms to exit).
        if proc.poll() is not None:
            _abort_startup(proc, state_dir)
            return None
        atomic_write_text(pid_file, f"{proc.pid}\n")
        atomic_write_text(port_file, f"{port}\n")
        return f"ws://{bind_host}:{port}"


def _terminate_recorded(state_key: Path, pid: int) -> None:
    """Run the SIGTERM, grace, SIGKILL ladder against ``pid`` and remove both state files.

    Liveness is :func:`_pid_alive` on ``pid`` itself, so the ladder never
    depends on the PID file having been written.
    """
    state_dir = _state_dir(state_key)
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError, PermissionError:
        pass

    deadline = time.monotonic() + _TERM_GRACE_SECONDS
    while _pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)

    if _pid_alive(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError, PermissionError:
            pass
        kill_deadline = time.monotonic() + 1.0
        while _pid_alive(pid) and time.monotonic() < kill_deadline:
            time.sleep(0.1)

    with contextlib.suppress(OSError):
        (state_dir / _PID_FILENAME).unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        (state_dir / _PORT_FILENAME).unlink(missing_ok=True)


def stop(state_key: Path) -> bool:
    """Stop the daemon for ``state_key`` and clean PID/port state files.

    When the recorded PID file does not vouch for a live daemon (absent,
    unreadable, dead or recycled), every live ``bitbake-hashserv`` process of
    this user serving the state key's database is stopped too, lowest pid
    first: its port (when its ``--bind`` names one) and PID are recorded so the
    same SIGTERM, grace, SIGKILL sequence runs against it. Returns True after
    stopping any such process.

    With nothing alive, returns False (no-op) when no PID file is recorded -
    the daemon was never started, or its state has already been cleaned up -
    and True after removing a stale PID/port pair, since a missing process is
    a successful stop, not a failure.

    The SQLite database under ``<state_dir>/hashserv.db`` is deliberately
    preserved across stop/start cycles. The whole reason to run a
    persistent daemon is to keep the accumulated hash equivalence cache;
    wiping the DB here would defeat that. Workspace teardown
    (``bakar clean --all``) is the one path that removes the DB.
    """
    state_dir = _state_dir(state_key)
    pid_file = state_dir / _PID_FILENAME
    port_file = state_dir / _PORT_FILENAME

    if is_running(state_key):
        pid = _read_pid(state_key)
        if pid is not None:
            _terminate_recorded(state_key, pid)
            return True

    orphans = central_service.find_owned_daemons(_BINARY_NAME, state_dir / _DB_FILENAME)
    for daemon in orphans:
        # Recording port and PID is best-effort: the ladder below keys on the pid
        # alone, so a full or read-only state dir must not stop it signalling.
        with contextlib.suppress(OSError):
            # The match is on the argv path alone, so the state dir may have been
            # removed under a live daemon; recreate it so the PID file can be written.
            state_dir.mkdir(parents=True, exist_ok=True)
            port = _bind_port(daemon.argv)
            if port is not None:
                atomic_write_text(port_file, f"{port}\n")
            atomic_write_text(pid_file, f"{daemon.pid}\n")
        _terminate_recorded(state_key, daemon.pid)
    if orphans:
        return True

    if _read_pid(state_key) is None:
        return False
    # The recorded PID is dead or has been recycled onto an unrelated
    # process (is_running performs the cmdline-identity check). Either
    # way our daemon is gone - clean up the stale state and report a
    # successful stop without signaling a process we do not own.
    pid_file.unlink(missing_ok=True)
    port_file.unlink(missing_ok=True)
    return True


def _abort_startup(proc: subprocess.Popen[bytes], state_dir: Path) -> None:
    """Tear down a failed daemon spawn.

    Sends SIGTERM to the spawned process if it is still alive (the OS may
    have reaped it already - ProcessLookupError is benign here). The daemon's
    stderr was already redirected to <state_dir>/hashserv.stderr at spawn
    time, so no explicit drain is needed here.

    Deliberately does NOT touch the PID or port file: a failed startup must
    leave no authoritative state for the next call.
    """
    if proc.poll() is None:
        try:
            os.kill(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


# --- Central cross-node tier (Rust/PostgreSQL hashserv) ----------------------
#
# The avocado-linux Rust hashserv is an asyncrpc-compatible reimplementation
# backed by PostgreSQL (hashserv/docs/integration.md). It is the shared,
# concurrent-writer-safe hash-equivalence service for the build cluster: unlike
# the per-workspace bitbake-hashserv daemon above (Python + single-writer
# SQLite), one instance serves every node. These helpers manage that service by
# TCP probe for liveness rather than a tracked PID - the postgres DB is the
# durable state, so a restart loses nothing and any node may (re)start it.

CENTRAL_DEFAULT_PORT = 8686  # hashserv/docs/integration.md default bind port


def central_bb_hashserve(host: str, port: int = CENTRAL_DEFAULT_PORT) -> str:
    """The ``BB_HASHSERVE`` value (``host:port``) for the central Rust hashserv."""
    return central_service.endpoint(host, port)


def central_listening(host: str, port: int = CENTRAL_DEFAULT_PORT, *, timeout: float = 0.5) -> bool:
    """Return True iff a TCP connection to the central hashserv endpoint succeeds."""
    return central_service.is_listening(host, port, timeout=timeout)


def central_ensure_running(
    *,
    binary: str,
    bind_host: str,
    database: str,
    port: int = CENTRAL_DEFAULT_PORT,
    startup_deadline_seconds: float = 5.0,
) -> str | None:
    """Ensure the central Rust hashserv is listening; return ``host:port``.

    Returns the endpoint when the service is already listening or a fresh spawn
    passes the TCP startup probe. Returns ``None`` when ``binary`` resolves to no
    executable, or when a fresh spawn never reaches the probe within
    ``startup_deadline_seconds``. Liveness is the TCP probe; no PID is tracked
    because the postgres DB - not an on-disk file - is the durable state.
    """
    return central_service.ensure_running(
        binary=binary,
        bind_host=bind_host,
        database=database,
        port=port,
        startup_deadline_seconds=startup_deadline_seconds,
    )
