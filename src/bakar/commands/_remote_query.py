"""Run a read-only ``bakar`` query on another host over ssh, for the ``--on`` commands."""

from __future__ import annotations

import json
import shlex
import sys
from typing import TYPE_CHECKING, Any

from bakar.ssh_host import require_ssh_host

if TYPE_CHECKING:
    import subprocess
    from collections.abc import Callable
    from pathlib import Path

    from bakar.steps.host_copy_script import HostBakar

SSH_TRANSPORT_FAILURE = 255
REMOTE_STATUS_TIMEOUT = 30.0
EXIT_REFUSED = 2

# Same probe as remote_dispatch.preflight_remote, run here so the ssh exit
# status stays visible: that helper folds an unreachable host and a missing
# bakar into one message.
_PROBE_SCRIPT = "command -v bakar >/dev/null 2>&1 || exit 127\nbakar --version 2>&1\n"
_HOST_REMEDY = "remove what keeps a copy of this bakar from running there, or update the host's own bakar"


def _report_transport(host: str, stderr: str, *, timed_out: bool = False) -> None:
    """Report a lost host; ``timed_out`` leaves ``stderr`` to speak, since ssh reported no failure."""
    if stderr:
        print(stderr.rstrip("\n"), file=sys.stderr)
    if not timed_out:
        print(f"ssh to {host} failed (ssh exit status {SSH_TRANSPORT_FAILURE})", file=sys.stderr)


def _preflight(host: str, *, transport_exit: int) -> HostBakar | int:
    """The bakar to run on ``host``, else the exit status to return.

    That is a copy of this bakar, installed first when it is missing, or the
    host's own bakar when no copy is possible. An unreachable host is a transport
    failure and returns ``transport_exit``; a host bakar that cannot stand in for
    the copy is a refusal (exit 2).
    """
    from bakar.steps import host_copy

    try:
        require_ssh_host(host)
    except ValueError as exc:
        print(f"bakar: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    found = host_copy.probe(host)
    if found.state == "unreachable":
        _report_transport(host, found.reason, timed_out=found.timed_out)
        return transport_exit
    refused = EXIT_REFUSED

    def own_ok(reason: str) -> bool:
        nonlocal refused
        status = _check_own_bakar(host, reason, transport_exit=transport_exit)
        if status is not None:
            refused = status
        return status is None

    host_bakar = host_copy.settle(found, own_ok)
    return refused if host_bakar is None else host_bakar


def _version_base(version: str) -> str:
    """``bakar 0.39.0`` from ``bakar 0.39.0 (8c25fbd4a655)``: the version without its content hash."""
    return version.split(" (", 1)[0].strip()


def _check_own_bakar(host: str, reason: str, *, transport_exit: int) -> int | None:
    """None when the host's own bakar can answer a read-only query, else the exit status.

    These commands only read run records, so a content-hash difference between
    two builds of the same version warns and continues. A different version
    refuses: the record layout may differ. ``reason`` says why no copy could be
    used; it follows a refusal or a warning.
    """
    from bakar.steps import dispatch_ssh
    from bakar.steps import remote_dispatch as rd

    def report(message: str) -> None:
        print(message, file=sys.stderr)
        print(f"bakar could not use a copy of itself on {host}: {reason}", file=sys.stderr)

    proc = dispatch_ssh._ssh_bash_capture(host, _PROBE_SCRIPT)
    if isinstance(proc, dispatch_ssh.CaptureTimedOut):
        slow = f"{host} did not answer the check of its bakar within {proc.timeout:g}s"
        _report_transport(host, f"{proc.child_stderr.rstrip()}\n{slow}".lstrip(), timed_out=True)
        return transport_exit
    if proc.returncode == SSH_TRANSPORT_FAILURE:
        _report_transport(host, proc.stderr)
        return transport_exit
    if proc.returncode != 0:
        problem = (
            "bakar is not installed on the remote non-login PATH"
            if proc.returncode == 127
            else f"the remote probe failed (ssh exit status {proc.returncode})"
        )
        message = f"remote preflight failed for {host}: {problem}; {_HOST_REMEDY}"
        report(f"{message}\n{proc.stderr.strip()}".rstrip())
        return EXIT_REFUSED
    local = rd._local_bakar_version()
    remote = proc.stdout.strip() or proc.stderr.strip()
    if not remote or remote == local:
        return None
    if _version_base(remote) == _version_base(local):
        report(
            f"bakar: {host} runs {remote!r} but this bakar is {local!r}: same version, different build; "
            "continuing because this query only reads run records"
        )
        return None
    report(
        f"remote preflight failed for {host}: bakar version mismatch (local {local!r}, remote {remote!r}); "
        f"{_HOST_REMEDY}"
    )
    return EXIT_REFUSED


def _fill_host(stdout: str, host: str) -> str:
    """Set a null ``host`` in a one-object JSON status to ``host``; anything else is unchanged."""
    try:
        obj = json.loads(stdout)
    except ValueError:
        return stdout
    if not isinstance(obj, dict) or "host" not in obj or obj["host"] is not None:
        return stdout
    obj["host"] = host
    return json.dumps(obj) + "\n"


def _status_record(stdout: str) -> dict[str, Any] | None:
    """The one-object JSON status record ``stdout`` holds, or None when it is anything else."""
    try:
        obj = json.loads(stdout)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) and isinstance(obj.get("state"), str) else None


def _unusable_record(host: str, proc: subprocess.CompletedProcess[str]) -> None:
    print(
        f"bakar wait: {host} returned no parseable status record (remote exit status {proc.returncode}); "
        "the outcome is unknown",
        file=sys.stderr,
    )
    if proc.stderr:
        print(proc.stderr, end="", file=sys.stderr)


def _typed_global_flags(command: str) -> list[str]:
    """The tokens the user typed before ``command`` on the local command line, in typed order.

    These are the global flags (``--mold``, ...) that
    fold into the config; the remote bakar needs them ahead of the subcommand to
    resolve the same config. Empty when ``command`` is not on the command line.
    """
    argv = sys.argv[1:]
    return argv[: argv.index(command)] if command in argv else []


def run_on_host(
    host: str,
    command: str,
    options: list[str],
    handle: str | None = None,
    *,
    workspace: Path | None = None,
    capture_timeout: float | None,
    transport_exit: int,
    status_record: bool = False,
    show_stdout: bool = True,
    on_record: Callable[[dict[str, Any]], None] | None = None,
) -> int:
    """Run ``bakar <command> <options> [-- <handle>]`` on ``host`` and mirror its exit status.

    The command goes over stdin to ``bash -s`` (never as an ssh argument) with
    every word shlex-quoted, and ``--`` precedes ``handle`` so a handle starting
    with ``-`` cannot become a flag. ``workspace`` is refused here because it
    names a local path. A failed transport (ssh exit 255, which includes a
    timed-out capture) returns ``transport_exit`` and names the ssh status; so
    does a copy of bakar that went away before the command started.
    Only the status-record commands (status, wait) have a ``host`` field to
    fill from ``--on``.

    ``status_record`` is for ``wait``: its outcome rides on the remote exit
    status, which a crashed remote (a traceback exits 1) would otherwise forge
    into ``failed``. The remote must print a JSON record with a ``state``;
    without one the result is ``transport_exit`` (unknown), except that remote
    status 2 (handle not resolved) carries no record and passes through, and
    remote status 1 is only believed when the record says ``failed``.
    ``show_stdout`` False keeps that record off the local stdout.
    ``on_record`` receives the parsed record last, after the remote's stdout and
    stderr were mirrored, when the remote printed one; it never changes the result.
    """
    from bakar.steps import dispatch_ssh, host_copy
    from bakar.steps.host_copy_script import COPY_USE_LOCK_WAIT_SECONDS

    if workspace is not None:
        print(f"bakar {command}: -w/--workspace cannot be combined with --on", file=sys.stderr)
        return EXIT_REFUSED
    host_bakar = _preflight(host, transport_exit=transport_exit)
    if isinstance(host_bakar, int):
        return host_bakar
    words = ["bakar", *_typed_global_flags(command), command, *options]
    if handle is not None:
        words += ["--", handle]
    # A copy's script first waits for its lock, and says so itself when it gives up.
    if capture_timeout is not None and host_bakar.copy_dir is not None:
        capture_timeout += COPY_USE_LOCK_WAIT_SECONDS
    proc = dispatch_ssh._ssh_bash_capture(host, host_bakar.script(shlex.join(words)), timeout=capture_timeout)
    if isinstance(proc, dispatch_ssh.CaptureTimedOut):
        print(f"bakar {command}: {host} did not finish within {proc.timeout:g}s", file=sys.stderr)
        return transport_exit
    if proc.returncode == SSH_TRANSPORT_FAILURE:
        _report_transport(host, proc.stderr)
        return transport_exit
    stopped = host_copy.stopped_before_start(proc, host_bakar)
    if stopped is not None:
        print(stopped, file=sys.stderr)
        return transport_exit
    record: dict[str, Any] | None = None
    if status_record and proc.returncode != EXIT_REFUSED:
        record = _status_record(proc.stdout)
        if record is None or (proc.returncode == 1 and record["state"] != "failed"):
            _unusable_record(host, proc)
            return transport_exit
    if proc.stdout and show_stdout:
        fill = command in ("status", "wait") and "--json" in options
        print(_fill_host(proc.stdout, host) if fill else proc.stdout, end="")
    if proc.stderr:
        print(proc.stderr, end="", file=sys.stderr)
    if on_record is not None:
        if record is None and "--json" in options and proc.returncode != EXIT_REFUSED:
            record = _status_record(proc.stdout)
        if record is not None:
            try:
                on_record(record)
            except Exception as exc:  # noqa: BLE001 - a hint must never change the remote's exit status
                print(f"bakar {command}: next-step hint skipped: {type(exc).__name__}: {exc}", file=sys.stderr)
    return proc.returncode


def stream_on_host(host: str, command: str, options: list[str], *, transport_exit: int) -> int:
    """Run ``bakar <command> <options>`` on ``host`` and stream its stdout until it ends.

    The streaming twin of :func:`run_on_host`, for a command that runs until
    interrupted (``bakar log``). The same preflight runs first, the command goes
    over stdin to ``bash -s`` with every word shlex-quoted, and a failed
    transport (ssh exit 255) or a copy of bakar that went away returns
    ``transport_exit``. A ``KeyboardInterrupt`` propagates to the caller after
    the ssh child is stopped.
    """
    from bakar.steps import dispatch_ssh
    from bakar.steps.host_copy_script import EXIT_COPY_GONE, EXIT_NO_COPY_LOCK

    host_bakar = _preflight(host, transport_exit=transport_exit)
    if isinstance(host_bakar, int):
        return host_bakar
    code = dispatch_ssh.stream_bash_script(host, host_bakar.script(shlex.join(["bakar", command, *options])))
    if code == SSH_TRANSPORT_FAILURE:
        print(f"bakar {command}: ssh to {host} failed (exit {SSH_TRANSPORT_FAILURE})", file=sys.stderr)
        return transport_exit
    if host_bakar.copy_dir is not None and code in (EXIT_COPY_GONE, EXIT_NO_COPY_LOCK):
        # The host already said why: its stderr is inherited.
        return transport_exit
    return code
