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


def _report_transport(host: str, proc: subprocess.CompletedProcess[str]) -> None:
    if proc.stderr:
        print(proc.stderr, end="", file=sys.stderr)
    print(f"ssh to {host} failed (ssh exit status {proc.returncode})", file=sys.stderr)


def _preflight(host: str, *, transport_exit: int) -> HostBakar | int:
    """The bakar that answers on ``host``, else the exit status to return.

    An unreachable host (ssh exit 255) is a transport failure and returns
    ``transport_exit``; a bakar that is missing or differs from the local one is
    a refusal (exit 2) because the caller must install bakar there.
    """
    from bakar.steps import dispatch_ssh
    from bakar.steps import remote_dispatch as rd
    from bakar.steps.host_copy_script import HOST_OWN

    try:
        require_ssh_host(host)
    except ValueError as exc:
        print(f"bakar: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    proc = dispatch_ssh._ssh_bash_capture(host, _PROBE_SCRIPT)
    if proc.returncode == SSH_TRANSPORT_FAILURE:
        _report_transport(host, proc)
        return transport_exit
    if proc.returncode != 0:
        reason = (
            "bakar is not installed on the remote non-login PATH"
            if proc.returncode == 127
            else f"the remote probe failed (ssh exit status {proc.returncode})"
        )
        print(f"remote preflight failed for {host}: {reason}; install a matching bakar there", file=sys.stderr)
        if proc.stderr:
            print(proc.stderr.strip(), file=sys.stderr)
        return EXIT_REFUSED
    version = proc.stdout.strip() or proc.stderr.strip() or None
    refused = _check_remote_version(host, version, local=rd._local_bakar_version())
    return HOST_OWN if refused is None else refused


def _version_base(version: str) -> str:
    """``bakar 0.39.0`` from ``bakar 0.39.0 (8c25fbd4a655)``: the version without its content hash."""
    return version.split(" (", 1)[0].strip()


def _check_remote_version(host: str, remote: str | None, *, local: str | None) -> int | None:
    """None when the remote bakar can answer a read-only query, else the exit status.

    These commands only read run records, so a content-hash difference between
    two builds of the same version warns and continues. A different version
    refuses: the record layout may differ.
    """
    if not local or not remote or remote == local:
        return None
    if _version_base(remote) == _version_base(local):
        print(
            f"bakar: {host} runs {remote!r} but this bakar is {local!r}: same version, different build; "
            "continuing because this query only reads run records",
            file=sys.stderr,
        )
        return None
    print(
        f"remote preflight failed for {host}: bakar version mismatch (local {local!r}, remote {remote!r}); "
        "install a matching bakar there",
        file=sys.stderr,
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
    timed-out capture) returns ``transport_exit`` and names the ssh status.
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
    from bakar.steps import dispatch_ssh

    if workspace is not None:
        print(f"bakar {command}: -w/--workspace cannot be combined with --on", file=sys.stderr)
        return EXIT_REFUSED
    host_bakar = _preflight(host, transport_exit=transport_exit)
    if isinstance(host_bakar, int):
        return host_bakar
    words = ["bakar", *_typed_global_flags(command), command, *options]
    if handle is not None:
        words += ["--", handle]
    proc = dispatch_ssh._ssh_bash_capture(host, host_bakar.script(shlex.join(words)), timeout=capture_timeout)
    if isinstance(proc, dispatch_ssh.CaptureTimedOut):
        print(f"bakar {command}: {host} did not finish within {proc.timeout:g}s", file=sys.stderr)
        return transport_exit
    if proc.returncode == SSH_TRANSPORT_FAILURE:
        _report_transport(host, proc)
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
    transport (ssh exit 255) returns ``transport_exit``. A ``KeyboardInterrupt``
    propagates to the caller after the ssh child is stopped.
    """
    from bakar.steps import dispatch_ssh

    host_bakar = _preflight(host, transport_exit=transport_exit)
    if isinstance(host_bakar, int):
        return host_bakar
    code = dispatch_ssh.stream_bash_script(host, host_bakar.script(shlex.join(["bakar", command, *options])))
    if code == SSH_TRANSPORT_FAILURE:
        print(f"bakar {command}: ssh to {host} failed (exit {SSH_TRANSPORT_FAILURE})", file=sys.stderr)
        return transport_exit
    return code
