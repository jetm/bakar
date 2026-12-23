"""Ssh transport for ``bakar build --on <host>``: argv, bounds and script delivery.

EVERY generated script - the launch, the log follower and the stop ladder - is
delivered over ``ssh <host> bash -s`` stdin rather than ``ssh <host> '<cmd>'``
(the remote login shell is fish, where a bare ``NAME=value`` prefix silently
fails) or ``ssh <host> bash -lc '<cmd>'`` (which mangles argv via quote-loss).
fish parses only the two tokens ``bash -s``; the script body reaches bash
unmodified.

The argument form is not merely lossy, it is fatal, and worse than it looks:
fish validates the WHOLE buffer before running any of it, so a script carrying
one ``waited=0`` runs nothing at all - not even the lines above the offender.

Other modules read ``console`` and the delivery functions through this module
object, so one patch here covers every caller.
"""

from __future__ import annotations

import os
import select
import subprocess
import sys

from rich.console import Console

from bakar.output_mode import silence_stdout as _silence_stdout
from bakar.output_mode import stdout_reader_gone
from bakar.ssh_host import require_ssh_host

# stderr so `bakar build --on <host> > log` keeps chrome (plan, run-id) out of
# the piped build log, matching the project convention in commands/_app.py.
# No emoji codes: most of what this prints quotes the host, where ":name:" is text.
console = Console(stderr=True, emoji=False)

_STREAM_POLL_SECONDS = 0.5
_STREAM_CHUNK_BYTES = 65536


def _echo(text: str) -> None:
    """Echo one chunk of the remote build's own output to the diagnostic stream.

    The streamed build output goes to the same stream as the chrome above: a kas
    build never writes its output to stdout, and a remote dispatch that did would
    make ``bakar build --on <host> > payload`` mean something different from the
    same redirect run locally. ``end=""`` because the lines arrive with their
    newline attached, and plain ``print`` rather than ``console`` because build
    output containing ``[`` must not be read as Rich markup.
    """
    print(text, end="", file=sys.stderr)


# Keepalive and connect bounds for every ssh this module starts, so a dead link
# ends the call instead of hanging it. ServerAliveInterval x CountMax detects a
# dead peer after ~60s; ConnectTimeout bounds the TCP/handshake phase.
SSH_BOUND_OPTS = (
    "-o",
    "ServerAliveInterval=15",
    "-o",
    "ServerAliveCountMax=4",
    "-o",
    "ConnectTimeout=15",
)

# Subprocess timeout for the short request/response probes. The long build-log
# stream deliberately has none: a healthy build runs for hours.
PROBE_TIMEOUT_SECONDS = 60


def _ssh_argv(host: str, *remote: str, batch_mode: bool = True) -> list[str]:
    """Build an ``ssh`` argv carrying :data:`SSH_BOUND_OPTS` (and BatchMode when asked).

    Raises ``ValueError`` for a host that is not a safe destination, and ends the
    options with ``--`` so the host can never parse as one.
    """
    require_ssh_host(host, what="host")
    argv = ["ssh", *SSH_BOUND_OPTS]
    if batch_mode:
        argv += ["-o", "BatchMode=yes"]
    return [*argv, "--", host, *remote]


def _unreachable(host: str, exc: subprocess.TimeoutExpired) -> str:
    return f"could not reach {host}: no response within {exc.timeout:g}s"


class CaptureTimedOut(subprocess.CompletedProcess[str]):
    """The result :func:`_ssh_bash_capture` returns when its subprocess timed out.

    Exit status 255 and a "could not reach" stderr, so a caller that only checks
    the status behaves as before. ``timeout`` is the bound that elapsed.
    ``stdout`` and ``child_stderr`` hold what the child printed before the kill;
    ``stderr`` is ``child_stderr`` followed by the "could not reach" text.
    """

    timeout: float = 0.0
    child_stderr: str = ""


def decode_partial(value: bytes | str | None) -> str:
    """Text from a ``TimeoutExpired`` output field: bytes even under ``text=True``, or None when nothing arrived."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _ssh_bash_capture(
    host: str, script: str, *, batch_mode: bool = True, timeout: float | None = PROBE_TIMEOUT_SECONDS
) -> subprocess.CompletedProcess[str]:
    """Run ``script`` on ``host`` through ``bash -s`` and capture its output.

    Every remote payload in this module goes over stdin to ``bash -s`` rather
    than as an ``ssh <host> '<cmd>'`` argument, for the reason the module
    docstring gives: a command string is executed by the remote LOGIN shell,
    which is fish on the builder this is written against.

    That is not theoretical. ``_discover_newest_run_id``'s find - which uses
    ``-o``, ``-prune``, ``-printf`` and a pipe - produced NO output under fish
    while working under bash, so run-id discovery returned None and a build
    that had just succeeded was announced as "no remote run dir was created -
    the build failed before starting".

    Payloads that fish happens to parse identically today (a bare ``ls``, a
    bare ``systemctl``) are routed through here too, deliberately. Leaving them
    on the login-shell path keeps a standing trap where adding one operator to
    an existing command breaks it silently, and the breakage surfaces nowhere
    near the edit.
    """
    argv = _ssh_argv(host, "bash", "-s", batch_mode=batch_mode)
    # errors="replace" below is for the remote's output; it would also send a lone surrogate as "?".
    script.encode("utf-8")
    try:
        return subprocess.run(
            argv,
            input=script,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        # Surface as a failed ssh so every caller's existing nonzero-exit path
        # handles it; 255 is ssh's own connection-failure code. The default
        # stderr says "could not reach", which is only true of a short probe;
        # a caller whose script ran on a host that had already answered tells
        # the two apart by the type and words the timeout itself. What the child
        # printed before the kill is kept: a pin sync's MOVED rows and revert
        # record are on stdout by then.
        child_stderr = decode_partial(exc.stderr)
        separator = "\n" if child_stderr and not child_stderr.endswith("\n") else ""
        timed_out = CaptureTimedOut(
            argv, 255, stdout=decode_partial(exc.stdout), stderr=child_stderr + separator + _unreachable(host, exc)
        )
        timed_out.timeout = float(exc.timeout)
        timed_out.child_stderr = child_stderr
        return timed_out


def stream_bash_script(host: str, script: str) -> int:
    """Run ``script`` on ``host`` through ``bash -s`` and stream its stdout.

    The streaming twin of :func:`_ssh_bash_capture`, for a remote command that
    runs until interrupted (``bakar log --on``). Remote stdout is copied chunk by
    chunk to the local stdout; remote stderr is inherited, so diagnostics never
    mix into a piped log. Returns the ssh exit status, or 255 (ssh's own
    connection-failure code) when the link dies before the script is delivered.
    When local stdout closes or its reader goes away the copy stops and 0 is
    returned. On every exit a still-running ssh child is terminated, then killed
    when it does not exit within 5 seconds; a Ctrl-C re-raises after that.
    """
    proc = subprocess.Popen(
        _ssh_argv(host, "bash", "-s", batch_mode=True),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=None,
    )
    assert proc.stdin is not None
    assert proc.stdout is not None
    local_gone = False
    try:
        try:
            proc.stdin.write(script.encode("utf-8"))
            proc.stdin.close()
        except BrokenPipeError:
            print(f"connection to {host} lost before the script was delivered", file=sys.stderr)
            proc.wait()
            return 255
        fd = proc.stdout.fileno()
        out = sys.stdout.buffer
        while True:
            # select sees the pipe, not a text wrapper's buffer, so a quiet
            # remote cannot park the copy where a gone local reader goes unseen.
            ready, _, _ = select.select([fd], [], [], _STREAM_POLL_SECONDS)
            if not ready:
                if stdout_reader_gone():
                    local_gone = True
                    break
                continue
            chunk = os.read(fd, _STREAM_CHUNK_BYTES)
            if not chunk:
                break
            try:
                out.write(chunk)
                out.flush()
            except BrokenPipeError:
                local_gone = True
                break
        return 0 if local_gone else proc.wait()
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if local_gone:
            _silence_stdout()


def _ssh_bash_popen(host: str) -> subprocess.Popen:
    """Open a non-PTY ``ssh <host> bash -s`` with stdin/stdout piped.

    The remote bakar sees a non-TTY and renders plain output. ``errors="replace"``
    matches kas_build's decode convention so a non-UTF-8 byte in Yocto output
    cannot crash the stream.
    """
    return subprocess.Popen(
        _ssh_argv(host, "bash", "-s", batch_mode=False),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
