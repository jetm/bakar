"""Run a dispatch script on the remote and report on it.

Streams the launch, follows a detached unit's log, polls a ``--detach`` build
for its start and surfaces the remote run id.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from rich.markup import escape

from bakar.log_text import clean_line, one_line
from bakar.steps import dispatch_script, dispatch_ssh
from bakar.steps.host_copy_script import HOST_OWN, HostBakar

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

_RUN_ID_RE = re.compile(r"bakar triage (\d{8}-\d{6}-\d+)\b")
# Whole-name match: a leftover such as ``<id>.bak`` sorts after the real id of
# the same second and would otherwise be surfaced as the run.
_RUN_DIR_NAME_RE = re.compile(r"\d{8}-\d{6}-\d+")
# Anchored at line start, and deliberately not re.MULTILINE - the scanned stream
# IS the build's own output, so an unanchored `.search` let any build that
# happens to print `BAKAR_DISPATCH_RC=0` (a bitbake environment dump, a recipe
# that greps bakar's sources) forge a dispatch result. No attacker required.
# Anchoring is necessary but not sufficient: see the phase gate in
# :func:`_stream_remote_build` and the delay buffer in :func:`_follow_remote_log`.
_DISPATCH_START_RE = re.compile(r"^BAKAR_DISPATCH_START=(\d{8}-\d{6})")
_DISPATCH_UNIT_RE = re.compile(r"^BAKAR_DISPATCH_UNIT=(\S+)")
_DISPATCH_LOG_RE = re.compile(r"^BAKAR_DISPATCH_LOG=(\S+)")
_DISPATCH_RC_RE = re.compile(r"^BAKAR_DISPATCH_RC=(\d+)")
# The follower's own marker behind a line its tail left unfinished. Only for the
# final line of a follower that ran to its end, where the script's echo put it.
_DISPATCH_GLUED_RC_RE = re.compile(r"BAKAR_DISPATCH_RC=(\d+)$")
_DISPATCH_WARN_RE = re.compile(r"^BAKAR_DISPATCH_WARN=(\S+)")


# bakar's own exit for that refusal: a usage-level error, before any build output.
_NO_UNIT_REFUSED_EXIT = 2
_DISPATCH_NO_UNIT_RE = re.compile(rf"^{re.escape(dispatch_script._NO_UNIT_MARKER)}")
# The follower could not read a usable exit status: no sentinel, an empty one, or
# one holding something that is not an integer. All three mean the same thing -
# the build's exit status is unknown - and none of them means the build failed.
_DISPATCH_LOST_RE = re.compile(r"^BAKAR_DISPATCH_LOST=")

# Follower loop tuning. The poll is coarse on purpose: it only decides how soon
# the follower notices the build is over, never how fast output arrives (that is
# tail -F's job), and a tight poll would spend an ssh round trip per second for
# the length of a Yocto build.
_FOLLOW_POLL_SECONDS = 5
_FOLLOW_SENTINEL_GRACE_SECONDS = 3
_FOLLOW_DRAIN_SECONDS = 1

# Consecutive failed liveness probes before the follower concludes the unit is
# gone. More than one because a single probe is not a verdict: the bus can hiccup,
# and the window between the unit exiting and the wrapper flushing the sentinel
# reads as "gone" exactly once on a perfectly healthy build.
_FOLLOW_LIVENESS_MISSES = 3

# Placeholder rc paired with ``finished=False`` out of :func:`_follow_remote_log`.
# It is never surfaced as an exit code - callers branch on ``finished`` - because
# a lost stream is not a build result and must not be indistinguishable from a
# build that genuinely exited 255.
_FOLLOW_LOST_RC = 255

# bakar's own exit code when the log stream was lost. Distinct from every code a
# remote build can produce (255 included), so a script wrapping
# `bakar build --on <host>` can tell "I do not know how the build ended, and it
# is still running" apart from "the build failed". 75 is sysexits' EX_TEMPFAIL:
# a temporary failure of the transport, retryable by re-attaching.
_DISPATCH_LOST_EXIT = 75


# What the launch script announces as its log: an absolute path of unit-name
# characters plus `/` (`remote_log_expr` under $XDG_RUNTIME_DIR). Anything else
# came from somewhere other than that script and must not reach a printed hint.
_DISPATCH_LOG_PATH_RE = re.compile(r"/[A-Za-z0-9._/-]+")


def _first_match(pattern: re.Pattern[str], lines: list[str]) -> str | None:
    """Return the first capture of ``pattern`` across ``lines``, or None."""
    for line in lines:
        match = pattern.search(line)
        if match:
            return match.group(1)
    return None


def _last_match(pattern: re.Pattern[str], lines: list[str]) -> str | None:
    """Return the last capture of ``pattern`` across ``lines``, or None.

    The remote can print a decoy marker before the real one, so the last
    announcement is the one the launch script's own ``printf`` produced.
    """
    found: str | None = None
    for line in lines:
        match = pattern.search(line)
        if match:
            found = match.group(1)
    return found


def build_follow_script(unit: str, log: str) -> str:
    """Generate the bash script that tails a detached dispatch's log.

    Tailing is deliberately all this does: the follower owns no part of the
    build's lifecycle, so killing it (Ctrl-C, a dropped link, a reaped agent)
    costs the stream and leaves the transient unit running.

    ``tail -F`` rather than ``-f`` because the log may not exist yet when the
    follower attaches - systemd-run returns as soon as the unit is queued, a
    beat before the wrapper's first redirect creates the file.

    The loop ends on the rc sentinel, with the unit's own liveness as the
    backstop: a unit killed hard enough to skip the sentinel would otherwise
    leave the follower waiting forever on a file nobody will write. The grace
    sleep after that covers the window where the build has exited but the
    wrapper has not yet flushed the sentinel.

    That backstop carries the launch script's own guards, because it is the same
    probe: no ``XDG_RUNTIME_DIR`` and no reachable manager bus means the liveness
    signal cannot be READ, which is not the same as the unit being gone, and a
    follower that confuses the two declares a healthy build lost.
    """
    q_log = shlex.quote(log)
    q_unit = shlex.quote(f"{unit}.service")
    return "\n".join(
        [
            f"tail -n +1 -F {q_log} 2>/dev/null &",
            "tail_pid=$!",
            # When the bus is unreachable there is no liveness signal to read, so
            # trust the rc sentinel alone rather than a probe that fails for a
            # reason that has nothing to do with the build.
            "probe=1",
            '[ -n "${XDG_RUNTIME_DIR:-}" ] || probe=0',
            f"systemctl --user show -p ActiveState --value {q_unit} >/dev/null 2>&1 || probe=0",
            "misses=0",
            f"while [ ! -e {q_log}.rc ]; do",
            '  if [ "$probe" = 1 ]; then',
            f"    state=$(systemctl --user show -p ActiveState --value {q_unit} 2>/dev/null)",
            '    case "$state" in',
            # `activating` counts as live, exactly as _running_dispatch_units
            # already treats it: systemd-run returns when the job is ENQUEUED, so
            # the first poll routinely lands on a unit that has not reached
            # `active` yet. `is-active --quiet` calls that non-zero, which used to
            # declare a healthy build lost a few seconds after dispatch.
            "      active|activating|reloading|deactivating) misses=0 ;;",
            "      *) misses=$((misses+1)) ;;",
            "    esac",
            # One failed probe is not a verdict; the gap between the unit exiting
            # and the wrapper flushing the sentinel reads as "gone" exactly once.
            f'    if [ "$misses" -ge {_FOLLOW_LIVENESS_MISSES} ]; then',
            f"      sleep {_FOLLOW_SENTINEL_GRACE_SECONDS}",
            "      break",
            "    fi",
            "  fi",
            f"  sleep {_FOLLOW_POLL_SECONDS}",
            "done",
            # Let tail drain what the build wrote between the last poll and now.
            f"sleep {_FOLLOW_DRAIN_SECONDS}",
            "kill $tail_pid 2>/dev/null",
            "wait $tail_pid 2>/dev/null",
            f"rc=$(cat {q_log}.rc 2>/dev/null)",
            # The sentinel must start a line, and the log may end without a newline.
            # $() strips a trailing newline, so the test is non-empty only then. It
            # drops a NUL too, hence the tr.
            f'[ -n "$(tail -c1 {q_log} 2>/dev/null | tr "\\0" 0)" ] && echo',
            # A missing, empty or non-numeric sentinel all mean the same thing:
            # the build's exit status is unknown. Defaulting to a number here
            # reported "the build exited 255" for a sentinel that was merely
            # truncated, which is a build failure the user then went hunting for.
            'case "$rc" in',
            "  ''|*[!0-9]*) echo \"BAKAR_DISPATCH_LOST=1\" ;;",
            '  *) echo "BAKAR_DISPATCH_RC=$rc" ;;',
            "esac",
        ]
    )


def _follow_remote_log(host: str, unit: str, log: str) -> tuple[int, list[str], bool]:
    """Stream a detached dispatch's log back and return ``(rc, tail, finished)``.

    ``finished`` is False when the follower ended without the rc sentinel - a
    dropped link or a killed follower. That is not a build failure and must not
    be reported as one: the build is still running under its transient unit.
    """
    proc = dispatch_ssh._ssh_bash_popen(host)
    assert proc.stdin is not None and proc.stdout is not None  # PIPE is set above
    try:
        proc.stdin.write(build_follow_script(unit, log))
        proc.stdin.close()
    except BrokenPipeError:
        dispatch_ssh.console.print(f"[red]connection to {escape(host)} lost[/] before the log follower was delivered.")
        return _FOLLOW_LOST_RC, [], False
    captured: deque[str] = deque(maxlen=200)
    rc: int | None = None
    # One-line delay buffer: only the stream's FINAL line is eligible to be the
    # rc sentinel, because the follow script echoes it last, after tail is dead.
    # The stream being scanned IS the build's log, so anchoring the pattern is
    # not enough on its own - a bitbake environment dump prints
    # `BAKAR_DISPATCH_RC=0` at column 0 and would otherwise forge a successful
    # result for a build that failed.
    pending: str | None = None
    for line in proc.stdout:
        if pending is not None:
            dispatch_ssh._echo(pending)
            captured.append(pending)
        pending = line
    status = proc.wait()
    if pending is not None:
        match = _DISPATCH_RC_RE.search(pending)
        if match is None and status == 0:
            match = _DISPATCH_GLUED_RC_RE.search(pending)
        if match:
            # Transport, not build output: consume it rather than echoing it.
            rc = int(match.group(1))
            if cut := pending[: match.start()]:
                dispatch_ssh._echo(f"{cut}\n")
                captured.append(f"{cut}\n")
        elif not _DISPATCH_LOST_RE.search(pending):
            dispatch_ssh._echo(pending)
            captured.append(pending)
    if rc is None:
        return _FOLLOW_LOST_RC, list(captured), False
    return rc, list(captured), True


@dataclass(slots=True)
class _StreamState:
    """Whether the current dispatch announced a transient unit.

    Out-of-band because a Ctrl-C raises out of :func:`_stream_remote_build`
    before it can return anything, and the interrupt message must differ on it:
    a build detached into a unit survives the session, one that never got that
    far dies with it.
    """

    unit_seen: bool = False
    unit: str | None = None


_stream_state = _StreamState()


def _stop_command(host: str, unit: str | None) -> str:
    """The command that stops ``unit`` on ``host`` and no other build; without a trusted name, the bare form."""
    return f"bakar stop --on {host}" + (f" --run {unit}" if unit else "")


def _print_refused_announcement(host: str, unit: str | None) -> None:
    """Refuse a unit or log announcement that fails its full match; the value is never printed.

    A malformed log name says nothing about the unit, so a ``unit`` that passes its
    own full match is still named in the stop command.
    """
    trusted = unit if unit and dispatch_script._DISPATCH_UNIT_NAME_RE.fullmatch(unit) else None
    dispatch_ssh.console.print(
        f"refused the dispatch announcement from {host}: its unit or log name is malformed. "
        "The build may still be running there.\n"
        f"stop it:    {_stop_command(host, trusted)}",
        markup=False,
        highlight=False,
        soft_wrap=True,
    )


def _stream_remote_build(host: str, script: str, *, follow: bool = True) -> tuple[int, list[str], bool]:
    """Run the dispatch script on ``host`` and stream the build's output back.

    Which of the script's two forms the remote took decides what happens here,
    and the script says so: a ``BAKAR_DISPATCH_UNIT`` marker on the launch stream
    means the build detached into a transient unit, so its output arrives over a
    second ssh tailing the log (:func:`_follow_remote_log`) and its exit code
    over the rc sentinel. Without the marker the remote fell back to the coupled
    ``exec`` form and this stream IS the build's, read to completion as before.

    Returns ``(rc, captured, finished)``. ``finished`` is False only when the log
    stream was lost, i.e. ``rc`` is NOT the build's exit status; it is plumbed out
    rather than encoded in ``rc`` so a lost stream can never be mistaken for a
    build that genuinely exited with the same number.

    The launch lines are kept whole and prepended to the follower's bounded tail:
    the ``BAKAR_DISPATCH_START`` fence rides on the launch stream, and a shared
    bounded tail would evict it on any build long enough to matter. Only the
    launch PHASE feeds that list, so the fallback path - where this stream is the
    build's own, unbounded output - cannot grow it without limit.

    With ``follow=False`` (a detached dispatch) a successful launch returns right
    after the markers, ``(0, launch, True)``, and the log is never followed.
    """
    proc = dispatch_ssh._ssh_bash_popen(host)
    assert proc.stdin is not None and proc.stdout is not None  # PIPE is set above
    try:
        proc.stdin.write(script)
        proc.stdin.close()
    except BrokenPipeError:
        # ssh exited between preflight and the write (host rebooted, agent
        # expired): report cleanly instead of a raw traceback. finished=True -
        # the build never started, so 255 IS the answer here, not a placeholder.
        dispatch_ssh.console.print(f"[red]connection to {escape(host)} lost[/] before the build script was delivered.")
        return 255, [], True
    # Bounded: only the tail is needed (the `bakar triage <id>` hint rides near
    # the end on failure), so cap memory on a long/verbose Yocto build stream.
    captured: deque[str] = deque(maxlen=200)
    launch: list[str] = []
    # The launch markers are echoed consecutively at the head of the stream,
    # before anything else runs. Past the first line that is not one of them the
    # remote took the fallback `exec` form and THIS STREAM IS THE BUILD'S - where
    # a `BAKAR_DISPATCH_UNIT=x` line is build output, and honouring it would make
    # the code discard the real `proc.wait()` rc, announce a detach that never
    # happened, and follow a unit that does not exist.
    in_launch_phase = True
    for line in proc.stdout:
        if in_launch_phase:
            if any(
                pattern.search(line)
                for pattern in (_DISPATCH_UNIT_RE, _DISPATCH_LOG_RE, _DISPATCH_WARN_RE, _DISPATCH_NO_UNIT_RE)
            ):
                # Transport, not build output.
                if announced := _DISPATCH_UNIT_RE.search(line):
                    _stream_state.unit_seen = True
                    name = announced.group(1)
                    _stream_state.unit = name if dispatch_script._DISPATCH_UNIT_NAME_RE.fullmatch(name) else None
                launch.append(line)
                continue
            if _DISPATCH_START_RE.search(line):
                launch.append(line)
                dispatch_ssh._echo(line)
                continue
            in_launch_phase = False
        dispatch_ssh._echo(line)
        captured.append(line)
    rc = proc.wait()

    unit = _last_match(_DISPATCH_UNIT_RE, launch)
    log = _last_match(_DISPATCH_LOG_RE, launch)
    if (unit is not None and not dispatch_script._DISPATCH_UNIT_NAME_RE.fullmatch(unit)) or (
        log is not None and not _DISPATCH_LOG_PATH_RE.fullmatch(log)
    ):
        _print_refused_announcement(host, unit)
        return 1, [*launch, *captured], False
    if unit is None or log is None:
        return rc, [*launch, *captured], True
    if rc != 0:
        # The markers are echoed before systemd-run runs, so they arrive even
        # when the unit fails to start. Following a log that will never be
        # written would hang until the user gives up.
        dispatch_ssh.console.print(f"[red]the remote build did not start on {escape(host)}[/] (launch exit {rc}).")
        return rc, [*launch, *captured], True

    if not follow:
        dispatch_ssh.console.print(f"remote build detached as [bold]{escape(unit)}[/] on {escape(host)}")
    else:
        dispatch_ssh.console.print(
            f"remote build detached as [bold]{escape(unit)}[/] on {escape(host)}; following {escape(log)}"
        )
    if _first_match(_DISPATCH_WARN_RE, launch) == "linger-disabled":
        dispatch_ssh.console.print(
            f"[yellow]{escape(host)} has no linger enabled[/] - its user manager, and this build with it, "
            f"may be stopped when your last ssh session there closes.\n"
            f"fix it once:  ssh {escape(host)} loginctl enable-linger"
        )
    if not follow:
        return rc, launch, True
    follow_rc, follow_lines, finished = _follow_remote_log(host, unit, log)
    if not finished:
        dispatch_ssh.console.print(
            f"[yellow]lost the log stream from {escape(host)}[/] - the build keeps running under {escape(unit)}.\n"
            f"re-attach:  ssh {escape(host)} tail -F {escape(log)}\n"
            f"stop it:    {escape(_stop_command(host, unit))}",
            soft_wrap=True,
        )
    return follow_rc, [*launch, *follow_lines], finished


@dataclass(frozen=True, slots=True)
class RunLookupFailed:
    """The run-id lookup itself failed: ssh exit status and its first stderr line."""

    rc: int
    detail: str


def _discover_newest_run_id(host: str, ws_root: Path, not_before: str | None = None) -> str | RunLookupFailed | None:
    """Find the run id of a ``<build dir>/runs/<run-id>/`` dir under ``ws_root`` on ``host``.

    With ``not_before`` the earliest qualifying id is returned (this dispatch's
    run); without it, the greatest id. Returns the run id, ``None`` when the lookup ran and found no run directory
    (at or after ``not_before``, when given), or :class:`RunLookupFailed` when
    ssh itself failed (a hung link included: the capture helper's timeout
    surfaces as a nonzero exit, worded as a lookup timeout because the host
    answered the preflight).

    The success stream does not carry the run-id (RunLogger writes ``run_start``
    to events.jsonl only, observability.py:126-141), so discover it from the
    run directory names. Any build directory counts, not only ``build/``: qcom
    runs live under ``build-DISTRO/runs``.

    The pick is by RUN ID, not mtime: ids are ``%Y%m%d-%H%M%S-<pid>`` in UTC and
    sort chronologically, and ``not_before`` is the dispatch-start fence in the
    same clock. Newest-by-mtime then fence would let a build started later in another
    build dir win, and a touched older run dir (an mtime bump) shadow or evict
    the dir this dispatch created. With the fence the earliest id at or after it
    wins, because a build started later in the workspace sorts after this
    dispatch's run. Ids in the same second compare by complete name, which is
    arbitrary but never crosses seconds.

    Every ``tmp*`` directory is pruned (qcom's TMPDIR is ``tmp-glibc``), so the
    walk never enters a bitbake work tree.
    """
    find_cmd = (
        f"find {shlex.quote(str(ws_root))} -mindepth 1 "
        "-type d -name 'tmp*' -prune -o "
        "-type d -name sstate-cache -prune -o "
        "-type d -name downloads -prune -o "
        "-type d -name .git -prune -o "
        "-type d -path '*/runs/20*' -prune -printf '%T@ %p\\n'"
    )
    result = dispatch_ssh._ssh_bash_capture(host, find_cmd)
    if isinstance(result, dispatch_ssh.CaptureTimedOut):
        return RunLookupFailed(
            result.returncode, f"the run-id lookup timed out: no response within {result.timeout:g}s"
        )
    if result.returncode != 0:
        stderr_lines = result.stderr.strip().splitlines()
        return RunLookupFailed(result.returncode, stderr_lines[0] if stderr_lines else "")
    ids = [
        name
        for line in result.stdout.splitlines()
        if line.strip() and _RUN_DIR_NAME_RE.fullmatch(name := Path(line.split(maxsplit=1)[-1]).name)
    ]
    if not_before is not None:
        # The dispatch creates its run seconds after the fence, so the earliest
        # qualifying id is this dispatch's run; a build started later in the
        # workspace sorts after it and must not win.
        return min((name for name in ids if name >= not_before), default=None)
    return max(ids, default=None)


def _surface_run_id(
    host: str,
    ws_root: Path,
    captured: list[str],
    rc: int,
    *,
    triage_command: Callable[[str], str] | None = None,
) -> None:
    """Print the remote run-id and a copy-pasteable ``bakar triage`` command.

    ``triage_command`` turns the run id into that command; without it the
    command is ``ssh <host> bakar triage <id>``.

    On failure the run-id rides in the stream (build.py:101 emits
    ``Run `bakar triage <id>` for details.``); on success it is discovered via
    :func:`_discover_newest_run_id`. A discovered id older than the streamed
    ``BAKAR_DISPATCH_START`` marker predates this dispatch (the build failed
    before creating its own run dir), so it is discarded rather than surfaced as
    a misleading stale id.
    """
    dispatch_start = _first_match(_DISPATCH_START_RE, captured)

    run_id: str | None = None
    if rc != 0:
        # The remote streams this text, so the id is untrusted: take the last
        # marker and accept it only when it is a run-directory name.
        for line in captured:
            match = _RUN_ID_RE.search(line)
            if match:
                run_id = match.group(1)
        if run_id is not None and not _RUN_DIR_NAME_RE.fullmatch(run_id):
            run_id = None
    # Discovery is the fallback: on success the stream carries no run-id, and on
    # failure the triage-hint line can be lost to Rich's 80-col wrap on a
    # non-TTY. Fence the discovered id by the dispatch-start marker so a build
    # that failed before creating a run dir does not surface a previous run.
    lookup_failed: RunLookupFailed | None = None
    if run_id is None:
        discovered = _discover_newest_run_id(host, ws_root, dispatch_start)
        if isinstance(discovered, RunLookupFailed):
            lookup_failed = discovered
            discovered = None
        run_id = discovered

    if run_id:
        dispatch_ssh.console.print(f"remote run-id: {run_id}", markup=False)
        command = triage_command(run_id) if triage_command else f"ssh {host} bakar triage {run_id}"
        dispatch_ssh.console.print(f"inspect the remote run: {command}", markup=False, soft_wrap=True)
    elif lookup_failed is not None:
        dispatch_ssh.console.print(
            f"could not look up the remote run-id (ssh exit {lookup_failed.rc}): {lookup_failed.detail}",
            markup=False,
        )
    elif rc != 0:
        dispatch_ssh.console.print("no remote run dir was created - the build failed before starting")
    else:
        dispatch_ssh.console.print("the build succeeded but no remote run directory was found")


_DETACH_POLL_SECONDS = 2.0
_DETACH_POLL_BUDGET_SECONDS = 60.0
_DETACH_CAPTURE_TIMEOUT_SECONDS = 15.0
_DETACH_UNCONFIRMED_EXIT = 3


class DetachedPoll(NamedTuple):
    """What the status poll of a detached dispatch saw."""

    record: dict
    failure: str | None


def _ssh_failure(proc: subprocess.CompletedProcess[str]) -> str:
    """``ssh exit N``, with the last printable line ssh put on stderr when there is one."""
    lines = [line for raw in proc.stderr.splitlines() if (line := clean_line(raw))]
    return f"ssh exit {proc.returncode}: {lines[-1]}" if lines else f"ssh exit {proc.returncode}"


def _poll_detached_status(
    host: str,
    unit: str,
    *,
    host_bakar: HostBakar = HOST_OWN,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> DetachedPoll:
    """Ask the host for ``unit``'s status until a run id is set or the state is terminal.

    Polls every two seconds against one monotonic deadline of sixty, so a
    stalled host cannot hold the caller longer: each ssh gets at most fifteen
    seconds or what is left of the deadline. A failed ssh or an unparsable
    answer counts as "no record yet". ``record`` is the last parsed status
    record, or an empty dict when the host never answered with JSON.
    ``failure`` is the last reason a poll gave no record, and None when every
    poll gave one or the start was seen.
    """
    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    script = host_bakar.script(f"bakar status {shlex.quote(unit)} --json")
    record: dict = {}
    failure: str | None = None
    deadline = clock() + _DETACH_POLL_BUDGET_SECONDS
    while True:
        remaining = deadline - clock()
        timeout = max(min(_DETACH_CAPTURE_TIMEOUT_SECONDS, remaining), 1.0)
        parsed = None
        try:
            proc = dispatch_ssh._ssh_bash_capture(host, script, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            failure = f"{type(exc).__name__}: {one_line(str(exc))}"
        else:
            if proc.returncode != 0:
                failure = _ssh_failure(proc)
            else:
                try:
                    parsed = json.loads(proc.stdout)
                except ValueError:
                    parsed = None
                if not isinstance(parsed, dict):
                    failure = "the answer could not be read"
        if isinstance(parsed, dict):
            record = parsed
            if record.get("run_id") or record.get("state") in ("succeeded", "failed"):
                return DetachedPoll(record, None)
        if clock() >= deadline:
            return DetachedPoll(record, failure)
        sleep(_DETACH_POLL_SECONDS)


def _status_command(host: str, unit: str, host_bakar: HostBakar) -> str:
    """The ``status`` command that reaches the bakar which runs the build.

    Without a copy that is the host's own, which ``--on`` refuses when its version
    differs (``--yes``), so the command goes over ssh.
    """
    if host_bakar.copy_dir is None:
        return f"ssh {host} bakar status {unit}"
    return f"bakar status {unit} --on {host}"


def _report_detached(
    host: str,
    launch: list[str],
    hint_lines: Callable[[str, str | None, str, bool], Iterable[str]] | None,
    *,
    host_bakar: HostBakar = HOST_OWN,
) -> int:
    """Print the handle for a detached dispatch and return its exit code.

    Returns 3 when the host never produced a status record or reported
    ``unknown``: the handle is still printed, but the start is unconfirmed.
    """
    unit = _last_match(_DISPATCH_UNIT_RE, launch) or ""
    log = _last_match(_DISPATCH_LOG_RE, launch)
    if (unit and not dispatch_script._DISPATCH_UNIT_NAME_RE.fullmatch(unit)) or (
        log is not None and not _DISPATCH_LOG_PATH_RE.fullmatch(log)
    ):
        _print_refused_announcement(host, unit)
        return 1
    try:
        record, failure = _poll_detached_status(host, unit, host_bakar=host_bakar)
    except KeyboardInterrupt:
        dispatch_ssh.console.print(
            f"[yellow]Ctrl-C does not stop the remote build[/] - it keeps running as {escape(unit)} on {escape(host)}.",
            highlight=False,
        )
        check = _status_command(host, unit, host_bakar)
        dispatch_ssh.console.print(f"check it:   {check}", markup=False, highlight=False, soft_wrap=True)
        dispatch_ssh.console.print(
            f"stop it:    {_stop_command(host, unit)}", markup=False, highlight=False, soft_wrap=True
        )
        return 130
    state = record.get("state") or "starting"
    run_id = record.get("run_id") or None
    unconfirmed = not record or state == "unknown"
    if state == "unknown":
        state = "starting"
    handle = {"run_id": run_id, "unit": unit, "host": host, "log": record.get("log") or log, "state": state}
    print(json.dumps(handle))
    if hint_lines is not None:
        for line in hint_lines(unit, run_id, host, host_bakar.copy_dir is None):
            dispatch_ssh.console.print(line, markup=False, highlight=False, soft_wrap=True)
    if unconfirmed:
        reason = f"; last failure: {failure}" if failure else "; the build had not reported a start"
        print(
            f"could not confirm the remote build started; check with {_status_command(host, unit, host_bakar)}{reason}",
            file=sys.stderr,
        )
        return _DETACH_UNCONFIRMED_EXIT
    if state == "failed":
        code = record.get("exit_code")
        return code if isinstance(code, int) and not isinstance(code, bool) and code != 0 else 1
    return 0


@dataclass(frozen=True, kw_only=True, slots=True)
class FollowOptions:
    """How :func:`run_remote_build` follows the launch and what it prints for a detached unit."""

    detach: bool = False
    hint_lines: Callable[[str, str | None, str, bool], Iterable[str]] | None = None
    host_bakar: HostBakar = HOST_OWN


_FOLLOW_DEFAULTS = FollowOptions()


def run_remote_build(
    host: str,
    script: str,
    run_root: Path,
    *,
    options: FollowOptions = _FOLLOW_DEFAULTS,
) -> int:
    """Stream ``script`` on ``host`` and report the run id found under ``run_root``.

    Returns the remote exit code, 130 on Ctrl-C, or ``_DISPATCH_LOST_EXIT`` when
    the log stream is lost while the build keeps running. With ``options.detach``
    the log is never followed: once the unit is launched this prints one JSON
    handle line on stdout and returns 0, or the remote front-end's non-zero status
    when it failed before returning. A host that cannot create a unit is refused
    with exit 2 before any build output (the script, built with
    ``RemoteScriptSpec.detach``, never runs the coupled fallback then).
    """
    _stream_state.unit_seen = False
    _stream_state.unit = None
    try:
        if options.detach:
            rc, captured, finished = _stream_remote_build(host, script, follow=False)
        else:
            rc, captured, finished = _stream_remote_build(host, script)
    except KeyboardInterrupt:
        if _stream_state.unit_seen:
            # The unit marker is printed before systemd-run runs (the script ends in
            # `exec systemd-run`, so nothing can be printed after it succeeds), so
            # it means the unit was requested, not that it is running.
            dispatch_ssh.console.print(
                "[yellow]Ctrl-C does not stop the remote build[/] - a unit was requested and, if it started, "
                f"it keeps running on the host. `bakar ps` / `bakar stop` on {escape(host)} show whether it is."
            )
            dispatch_ssh.console.print(
                f"stop it:    {_stop_command(host, _stream_state.unit)}", markup=False, highlight=False, soft_wrap=True
            )
            triage = (
                f"bakar triage <run-id> --on {host}"
                if options.host_bakar.copy_dir is not None
                else f"ssh {host} bakar triage <run-id>"
            )
            dispatch_ssh.console.print(f"triage it:  {triage}", markup=False, soft_wrap=True)
        else:
            dispatch_ssh.console.print(
                "[yellow]interrupted before the remote build detached[/] - the dispatch session was closed and the "
                "build was not started under a unit. If unsure whether anything is still running, check with:"
            )
            dispatch_ssh.console.print(f"check it:   bakar ps --on {host}", markup=False, soft_wrap=True)
        return 130
    if options.detach:
        if any(_DISPATCH_NO_UNIT_RE.search(line) for line in captured):
            dispatch_ssh.console.print(
                f"[red]{escape(host)} cannot create a user unit[/]; "
                "run without --detach or enable the user manager there.",
                highlight=False,
            )
            return _NO_UNIT_REFUSED_EXIT
        if not _stream_state.unit_seen:
            dispatch_ssh.console.print(
                f"[yellow]{escape(host)} could not detach the build[/] (no usable systemd user unit there); "
                f"it ran in the foreground and has already finished with exit {rc}."
            )
            return rc
        if rc != 0:
            # The launch failure was already reported by _stream_remote_build.
            return rc
        return _report_detached(host, captured, options.hint_lines, host_bakar=options.host_bakar)
    if not finished:
        # A lost log stream is a transport failure, not a build result: the build
        # is still running under its unit and its exit status is unknown.
        # _surface_run_id would take its `rc != 0` branch here and narrate a
        # healthy in-flight build as "no remote run dir was created - the build
        # failed before starting", sending someone hunting an error that does not
        # exist. _stream_remote_build has already printed the re-attach/stop
        # advice, which is the only actionable thing there is to say.
        return _DISPATCH_LOST_EXIT
    registered = _stream_state.unit_seen

    def triage_command(run_id: str) -> str:
        # Only a run started under a unit is in the host's registry, which `--on` reads.
        # And `--on` refuses a host bakar of another version, which is what built
        # when no copy did (`--yes`), so that case keeps the ssh form.
        if registered and options.host_bakar.copy_dir is not None:
            return f"bakar triage {run_id} --on {host}"
        return f"ssh {host} {options.host_bakar.command} triage {run_id}"

    _surface_run_id(host, run_root, captured, rc, triage_command=triage_command)
    return rc
