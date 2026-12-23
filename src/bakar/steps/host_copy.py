"""Decide which bakar an ``--on`` command runs on the host.

:func:`probe` looks, :func:`settle` turns what it found into the bakar to run and
installs a missing copy. The caller supplies the check of the host's own bakar,
which decides whenever no copy is possible.

Call these through the module (``host_copy.probe(...)``): the test suite replaces
:func:`probe` there, so that no test reaches a host.
"""

from __future__ import annotations

import json
import posixpath
import re
import socket
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from bakar import self_package
from bakar.log_text import one_line
from bakar.ssh_host import require_ssh_host
from bakar.steps import dispatch_ssh
from bakar.steps.host_copy_script import (
    COPY_USE_LOCK_WAIT_SECONDS,
    EXIT_COPY_BUSY,
    EXIT_COPY_GONE,
    EXIT_COPY_MISMATCH,
    EXIT_NO_COPY_LOCK,
    HOST_OWN,
    HostBakar,
    install_script,
    probe_script,
)

if TYPE_CHECKING:
    import subprocess
    from collections.abc import Callable

_SSH_FAILED = 255
_INSTALL_LIMIT_SECONDS = 600
# Below the limit, so that a wait for another install of the same copy ends with
# the script's own message.
_LOCK_WAIT_SECONDS = 540
_UV_LINES = 5
# bakar reads the host's configuration before any command, so any setting shows whether the copy loads it.
_LOAD_CHECK_KEY = "dispatch.snapshot_untracked_cap_mb"

# The whole answer up to its end: an answer that was cut off does not match. A
# login shell may print something before it.
_ANSWER = re.compile(
    r"^BAKAR_COPY_ROOT=(?P<root>.*)\n"
    r"BAKAR_COPY=(?:ready\n|(?P<absent>absent)\n(?P<missing>(?:BAKAR_MISSING=.*\n)*))\Z",
    re.MULTILINE,
)
# The path appears in a printed ssh command, which a remote shell parses again.
_PLAIN_ROOT = re.compile(r"/[A-Za-z0-9._/@+-]+")


@dataclass(frozen=True, slots=True, kw_only=True)
class CopyProbe:
    """What a look at ``host`` found.

    ``copy_dir`` is set when a copy is there (``ready``) or can be put there
    (``installable``); ``reason`` says why neither is so. An ``unreachable``
    host can have an empty reason, when ssh gave none; ``timed_out`` marks one
    that did not answer in time, which ``reason`` then says.
    """

    host: str
    state: Literal["ready", "installable", "unavailable", "unreachable"]
    copy_dir: str | None = None
    reason: str = ""
    timed_out: bool = False


def probe(host: str) -> CopyProbe:
    """Look for a copy of the running bakar on ``host``, without changing anything there."""
    try:
        require_ssh_host(host)
        package = self_package.running()
    except (ValueError, self_package.SelfPackError) as exc:
        return CopyProbe(host=host, state="unavailable", reason=one_line(str(exc)))
    result = dispatch_ssh._ssh_bash_capture(host, probe_script(package.key, package.python))
    if isinstance(result, dispatch_ssh.CaptureTimedOut):
        reason = f"{host} did not answer the look for a copy of bakar within {result.timeout:g}s"
        if result.child_stderr.strip():
            reason = f"{reason}\n{result.child_stderr.strip()}"
        return CopyProbe(host=host, state="unreachable", reason=reason, timed_out=True)
    if result.returncode == _SSH_FAILED:
        return CopyProbe(host=host, state="unreachable", reason=result.stderr.strip())

    def unexpected(detail: str) -> CopyProbe:
        reason = f"{host} gave an unexpected answer to the look for a copy: {detail}"
        return CopyProbe(host=host, state="unavailable", reason=reason)

    if result.returncode != 0:
        return unexpected(_exit_text(result))
    answer = _ANSWER.search(result.stdout)
    if answer is None:
        return unexpected("it is incomplete or not in the expected form")
    if not _PLAIN_ROOT.fullmatch(answer["root"]):
        return unexpected(f"the data directory {one_line(answer['root'])!r} is not a plain absolute path")
    copy_dir = posixpath.join(answer["root"], package.key)
    if not answer["absent"]:
        return CopyProbe(host=host, state="ready", copy_dir=copy_dir)

    sentences = {tool: f"no {tool}" for tool in ("uv", "flock", "base64")}
    sentences[f"python{package.python}"] = (
        f"no Python {package.python} that uv finds (`uv python install {package.python}` there adds it)"
    )
    missing = [line.partition("=")[2] for line in answer["missing"].splitlines()]
    if any(name not in sentences for name in missing):
        return unexpected("it names a tool bakar did not ask for")
    if missing:
        lacks = " and ".join(sentences[name] for name in missing)
        return CopyProbe(host=host, state="unavailable", reason=f"{host} has {lacks}")
    return CopyProbe(host=host, state="installable", copy_dir=copy_dir)


def install(found: CopyProbe) -> str | None:
    """Install the copy that ``found`` says can be installed; return None, or why it failed."""
    assert found.copy_dir is not None
    host = found.host
    package = self_package.running()
    dispatch_ssh.console.print(f"installing {package.label} on {host}", markup=False, soft_wrap=True)
    marker = json.dumps(
        {
            "key": package.key,
            "label": package.label,
            "identity": package.identity,
            "python": package.python,
            "installed_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "source_host": socket.gethostname(),
        }
    )
    result = dispatch_ssh._ssh_bash_capture(
        host,
        install_script(found.copy_dir, package, marker, lock_wait_seconds=_LOCK_WAIT_SECONDS),
        timeout=_INSTALL_LIMIT_SECONDS,
    )
    if result.returncode == 0:
        return None
    if isinstance(result, dispatch_ssh.CaptureTimedOut):
        return f"the install did not end within {_INSTALL_LIMIT_SECONDS} s and may still be running on {host}"
    if result.returncode == EXIT_COPY_BUSY:
        return f"another install or a prune holds the copy on {host}; waited {_LOCK_WAIT_SECONDS} s"
    if result.returncode == EXIT_COPY_MISMATCH:
        difference = _line_with("the installed copy differs:", result.stderr)
        if difference is not None:
            return f"the install on {host} failed: {difference.removeprefix('bakar: ')}"
    return f"the install on {host} failed with {_exit_text(result)}"


def settle(found: CopyProbe, own_ok: Callable[[str], bool]) -> HostBakar | None:
    """Return the bakar to run on the host, installing a missing copy, or None to refuse.

    Without a copy, ``own_ok`` gets the reason and says whether the host's own
    bakar may run. It is not asked about a host that did not answer.
    """
    if found.state == "unreachable":
        return None
    failure = install(found) if found.state == "installable" else None
    if found.copy_dir is not None and failure is None:
        return HostBakar(found.copy_dir)
    if not own_ok(failure or found.reason):
        return None
    if failure is not None:
        # The plan was printed before the install and announced a copy.
        dispatch_ssh.console.print(
            f"bakar: {found.host} runs its own bakar, because {failure}", markup=False, soft_wrap=True
        )
    return HOST_OWN


def plan_line(found: CopyProbe) -> str:
    """Return one line, without markup, that says which bakar the host will run."""
    if found.copy_dir is None:
        return f"the host's own bakar, because {one_line(found.reason)}"
    label = self_package.running().label
    if found.state == "ready":
        return f"{label} in {found.copy_dir}"
    return f"{label}, to be installed in {found.copy_dir}; the host's own bakar stays unchanged"


def stopped_before_start(result: subprocess.CompletedProcess[str], host_bakar: HostBakar) -> str | None:
    """Return the message of a command that did not start because its copy was gone or not lockable."""
    if host_bakar.copy_dir is None or result.returncode not in (EXIT_COPY_GONE, EXIT_NO_COPY_LOCK):
        return None
    subject = f"bakar: the copy {host_bakar.copy_dir}"
    return _line_with(subject, result.stderr) or f"{subject} could not be used; run the command again"


@dataclass(frozen=True, slots=True, kw_only=True)
class LoadFailure:
    """Why a copy that is there cannot run a command.

    ``status`` is the exit status of the check, 255 when ssh failed or did not
    answer in time. ``gone`` is a copy that went away or could not be locked,
    whose ``summary`` is the host's own line and needs nothing after it.
    """

    status: int
    summary: str
    detail: str = ""
    gone: bool = False

    def message(self, outcome: str) -> str:
        """The text to show the user; ``outcome`` says what the failure left undone."""
        return self.summary if self.gone else f"{self.summary}; {outcome}:\n{self.detail}"


def load_failure(host: str, host_bakar: HostBakar) -> LoadFailure | None:
    """Ask the copy for a setting, which changes nothing; return None, or why it cannot answer.

    A file the copy rejects would otherwise stop a build only after its files are
    on the host. A failed connection and a copy that went away say so, because
    neither is a fault of the host's configuration.
    """
    script = host_bakar.script(f"bakar settings get {_LOAD_CHECK_KEY}")
    # Longer than the script's own lock wait, so a held lock is reported by the host and not cut off here.
    timeout = COPY_USE_LOCK_WAIT_SECONDS + dispatch_ssh.PROBE_TIMEOUT_SECONDS
    result = dispatch_ssh._ssh_bash_capture(host, script, timeout=timeout)
    if result.returncode == 0:
        return None
    gone = stopped_before_start(result, host_bakar)
    if gone is not None:
        return LoadFailure(status=result.returncode, summary=gone, gone=True)
    # A timed-out capture ends its stderr with "could not reach", which a host that is only slow does not deserve.
    timed_out = isinstance(result, dispatch_ssh.CaptureTimedOut)
    stderr = result.child_stderr if isinstance(result, dispatch_ssh.CaptureTimedOut) else result.stderr
    if result.returncode == _SSH_FAILED:
        cause = f"no answer within {timeout}s" if timed_out else "ssh exit 255"
        summary = f"could not check the copy of bakar on {host} ({cause})"
    else:
        summary = f"the copy of bakar cannot start on {host} (exit {result.returncode})"
    detail = "\n".join(stderr.strip().splitlines()[-_UV_LINES:]) or "(no stderr)"
    return LoadFailure(status=result.returncode, summary=summary, detail=detail)


def _line_with(text: str, stderr: str) -> str | None:
    return next((one_line(line) for line in stderr.splitlines() if text in line), None)


def _exit_text(result: subprocess.CompletedProcess[str]) -> str:
    """Return the exit status and the first lines of stderr as one line."""
    lines = [line for line in map(one_line, result.stderr.splitlines()) if line]
    detail = " ".join(lines[:_UV_LINES])
    return f"exit status {result.returncode}" + (f": {detail}" if detail else "")
