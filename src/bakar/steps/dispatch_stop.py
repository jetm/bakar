"""Stop a detached ``--on`` build on its host.

The stop script goes over ``bash -s`` stdin for the reason the
:mod:`bakar.steps.dispatch_ssh` docstring gives: the remote login shell is fish.
"""

from __future__ import annotations

import json
import shlex
import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING

from rich.markup import escape

from bakar import observability
from bakar.ssh_host import require_ssh_host
from bakar.steps import dispatch_follow, dispatch_script, dispatch_ssh

if TYPE_CHECKING:
    from collections.abc import Callable

# How both host scripts read a registry line and decide that a run has ended. One
# copy, so the run a selector finds and the run a stop marks cannot disagree.
_REGISTRY_DIR = '"${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"'
_RUN_DIR_SED = r"""sed -n 's/.*"run_dir": "\([^"\\]*\)".*/\1/p'"""
# Bounded: a run directory on a mount that stopped answering must not hold up
# the listing, and with it every other build on the host.
_RUN_ENDED_GREP = r"""timeout -k 1 5 grep -qE '"event": "run_(end|error)"'"""
# The stop script's status when every unit it was given had already moved on.
_NOTHING_LEFT_EXIT = 3
# How long writing one run's stop request may take before the signal goes anyway.
_REQUEST_BOUND_SECONDS = 10
_RUN_MARKER = "registered-run"


@dataclass(frozen=True, slots=True)
class DispatchUnit:
    """An active dispatched build: its unit as systemd names it and the runs that unit registered."""

    name: str
    live_runs: tuple[str, ...] = ()
    ended_runs: tuple[str, ...] = ()
    unknown_runs: tuple[str, ...] = ()

    @property
    def handle(self) -> str:
        """The unit name without ``.service``, as ``bakar build --on --detach`` prints it."""
        return self.name.removesuffix(".service")


def build_unit_listing_script() -> str:
    """Generate the bash script that lists the dispatched units and the runs they registered.

    It prints systemd's own listing, then one ``registered-run <unit> <live|ended|unknown>
    <registry line>`` for each registered run; unknown is a run whose end could not be read,
    or not in time. It only reads: it signals, writes and deletes nothing,
    and needs no bakar on the host. A unit without a readable registry prints no such line,
    so the worst a missing registry does is leave the build selectable by its unit name only.
    """
    return "\n".join(
        [
            "listing=$(systemctl --user list-units --all --plain --no-legend 'bakar-dispatch-*.service') || exit $?",
            "printf '%s\\n' \"$listing\"",
            f"dir={_REGISTRY_DIR}",
            "printf '%s\\n' \"$listing\" | while read -r first second _; do",
            # systemd puts a bullet in front of a unit it wants to draw attention to.
            '  case "$first" in *.service) unit=${first%.service} ;; *) unit=${second%.service} ;; esac',
            '  [ -n "$unit" ] && [ -f "$dir/$unit.runs" ] || continue',
            "  while IFS= read -r line; do",
            f"    run_dir=$(printf '%s\\n' \"$line\" | {_RUN_DIR_SED})",
            "    state=unknown",
            '    if [ -n "$run_dir" ]; then',
            f'      {_RUN_ENDED_GREP} "$run_dir/events.jsonl" 2>/dev/null',
            "      case $? in 0) state=ended ;; 1) state=live ;; esac",
            "    fi",
            f'    printf \'{_RUN_MARKER} %s %s %s\\n\' "$unit" "$state" "$line"',
            '  done < "$dir/$unit.runs"',
            "done",
            "exit 0",
        ]
    )


def _registered_run_id(registry_line: str) -> str | None:
    """The run id a registry line holds, or None when it is not one bakar generates."""
    try:
        record = json.loads(registry_line)
    except ValueError:
        return None
    run_id = record.get("run_id") if isinstance(record, dict) else None
    if not isinstance(run_id, str) or not dispatch_follow._RUN_DIR_NAME_RE.fullmatch(run_id):
        return None
    return run_id


def _parse_unit_listing(stdout: str) -> list[DispatchUnit]:
    """Return the active units of a listing, each with the runs its registry names."""
    names: list[str] = []
    runs: dict[str, list[tuple[str, str]]] = {}
    for line in stdout.splitlines():
        if line.startswith(f"{_RUN_MARKER} "):
            _marker, unit, state, registry_line = [*line.split(" ", 3), "", "", ""][:4]
            run_id = _registered_run_id(registry_line)
            if run_id is not None and state in ("live", "ended", "unknown"):
                runs.setdefault(unit, []).append((run_id, state))
            continue
        fields = line.split()
        # UNIT LOAD ACTIVE SUB DESCRIPTION, with a leading bullet on a unit
        # systemd wants to draw attention to - split() leaves that as its own
        # field, so anchor on the unit name and read ACTIVE two fields along.
        # Positionally, not by scanning for the word: DESCRIPTION is the unit's
        # command line, which for a bakar dispatch carries the whole build
        # invocation and can contain "active" as a bare token.
        name = next((f for f in fields if f.endswith(".service")), None)
        if name is None:
            continue
        active = fields[fields.index(name) + 2 :][:1]
        # `activating` counts: a unit that is still starting is a build about to
        # run, and skipping it reports "nothing to stop" for a live dispatch.
        if active and active[0] in {"active", "activating"} and dispatch_script._DISPATCH_UNIT_NAME_RE.fullmatch(name):
            names.append(name)
    units: list[DispatchUnit] = []
    for name in names:
        found = runs.get(name.removesuffix(".service"), [])
        # A unit builds its runs one after another, so only the last can be
        # running, whatever an earlier one failed to record.
        found = [(run, "ended") for run, _state in found[:-1]] + found[-1:]
        by_state = {want: tuple(run for run, state in found if state == want) for want in ("live", "ended", "unknown")}
        units.append(
            DispatchUnit(
                name, live_runs=by_state["live"], ended_runs=by_state["ended"], unknown_runs=by_state["unknown"]
            )
        )
    return units


def _running_dispatch_units(host: str) -> list[DispatchUnit] | None:
    """Return the active detached dispatch units on ``host``, or None when it cannot be queried.

    ``--all`` in the listing so a unit that has already exited is still listed, then
    filtered on the ACTIVE column: ``systemctl stop`` on a dead unit succeeds and would
    report a build stopped that nobody stopped.
    """
    result = dispatch_ssh._ssh_bash_capture(host, build_unit_listing_script())
    if result.returncode != 0:
        dispatch_ssh.console.print(f"[red]could not query {escape(host)}[/] for detached builds.")
        if result.stderr.strip():
            dispatch_ssh.console.print(result.stderr.strip(), markup=False)
        return None
    return _parse_unit_listing(result.stdout)


def _say(line: str) -> None:
    """Print one line literally and unwrapped, so a command in it can be copied whole."""
    dispatch_ssh.console.print(line, markup=False, highlight=False, soft_wrap=True)


def _print_stop_commands(host: str, units: list[DispatchUnit]) -> None:
    """List each running build with the command that stops only that one."""
    for unit in units:
        if unit.live_runs:
            state = f"run {unit.live_runs[-1]}"
        elif unit.ended_runs or unit.unknown_runs:
            state = "no run known to be running"
        else:
            state = "no run registered yet"
        _say(f"  {unit.handle}  {state}")
        _say(f"    bakar stop --on {host} --run {unit.handle}")


def _say_whole_unit(units: list[DispatchUnit]) -> None:
    """Say that a stop is not limited to the run shown or named.

    Said always: how many releases a unit still has to build is not known here.
    """
    for unit in units:
        _say(f"stopping {unit.handle} stops the whole unit, releases it has not started included.")


def _select_unit(host: str, units: list[DispatchUnit], selector: str) -> DispatchUnit | None:
    """Return the one unit ``selector`` names, or None after saying why nothing is stopped.

    A run that has ended does not name its unit: the unit is then building another run,
    and stopping that one would stop a build nobody named.
    """
    handle = selector.removesuffix(".service")
    matches = [unit for unit in units if handle == unit.handle or selector in unit.live_runs]
    if len(matches) == 1:
        return matches[0]
    if matches:
        _say(f"{selector!r} matches more than one build on {host}; nothing was stopped.")
    elif any(selector in unit.ended_runs for unit in units):
        _say(f"run {selector} on {host} has already ended; nothing was stopped.")
    elif any(selector in unit.unknown_runs for unit in units):
        _say(f"could not tell whether run {selector} on {host} has ended; nothing was stopped. Name its unit instead.")
    else:
        _say(f"no running dispatched build on {host} matches {selector!r}; nothing was stopped.")
    if units:
        _say("running there:")
        _print_stop_commands(host, units)
    return None


def _stop_request_lines(*, force: bool) -> list[str]:
    """Bash lines that write the stop request into every run the unit registered.

    Runs on the host without bakar: the unit's run registry (``<unit>.runs``)
    names each run directory, and the record shape mirrors
    ``observability.write_stop_request``. The ``run_dir`` pattern excludes quote
    and backslash, so an escaped or hostile registry value never matches, and
    every expansion is quoted. Nothing here aborts the loop or changes the exit
    status: a unit with no registry or no registered run is stopped as before.
    """
    filename = shlex.quote(observability.STOP_REQUEST_FILENAME)
    by = shlex.quote(observability.STOP_REQUEST_BY)
    force_word = "true" if force else "false"
    # One bounded shell per run: a mount that stopped answering blocks the test,
    # the write and the rename as much as the read, and the signal comes after.
    record = "\n".join(
        [
            '[ -d "$1" ] || exit 0',
            # A run that already ended recorded how: marking it would relabel a
            # real failure from an earlier run of the same unit as a stop. A read
            # that timed out says nothing, so it is left alone too.
            f'{_RUN_ENDED_GREP} "$1/events.jsonl" 2>/dev/null',
            "case $? in 0|124|137) exit 0 ;; esac",
            'tmp="$1/.stop-request.$$.tmp"',
            f"""printf '{{"requested_at": "%s", "by": "%s", "force": %s}}\\n' "$2" {by} {force_word} \\""",
            '  > "$tmp" 2>/dev/null \\',
            f'  && mv -f "$tmp" "$1/"{filename} 2>/dev/null || true',
        ]
    )
    return [
        f'  reg={_REGISTRY_DIR}/"${{unit%.service}}.runs"',
        "  stamp=$(date -u +%Y-%m-%dT%H:%M:%SZ)",
        f'  {_RUN_DIR_SED} "$reg" 2>/dev/null | while IFS= read -r run_dir; do',
        '    [ -n "$run_dir" ] || continue',
        f'    timeout -k 1 {_REQUEST_BOUND_SECONDS} bash -c {shlex.quote(record)} _ "$run_dir" "$stamp" </dev/null',
        "  done",
    ]


def _still_running_lines() -> list[str]:
    """Bash lines that skip a unit that is no longer running.

    The listing is a separate ssh call, and a confirmation can sit between the
    two for any length of time. A unit that has ended gets no signal and is not
    counted as stopped, and a unit whose state cannot be asked fails the stop.
    What is stopped is the unit: a run that ends meanwhile does not cancel it.
    """
    return [
        '  state=$(systemctl --user is-active "$unit" 2>/dev/null)',
        "  asked=$?",
        '  case "$state" in',
        '    inactive|failed) echo "${unit%.service} is no longer running; nothing was sent to it."; continue ;;',
        '    "") [ "$asked" -eq 0 ] || { echo "could not ask the state of ${unit%.service}."; failed=1; continue; } ;;',
        "  esac",
    ]


# Where the unified cgroup hierarchy is mounted on the build host.
_CGROUP_ROOT = "/sys/fs/cgroup"


def _scope_helper_lines() -> list[str]:
    """Bash functions that tell whether a scope name still means the scope this unit had.

    Scope names are stable per directory and machine, so a later build takes the
    one that just ended. ``replaced`` compares its ``InvocationID`` with the one
    noted in ``$seen``. A unit that is gone has no ID, and a name whose ID was
    never read is still taken for this unit's.
    """
    return [
        'invocation() { systemctl --user show --property=InvocationID --value "$1" 2>/dev/null; }',
        "replaced() {",
        '  id="$(invocation "$1")"',
        '  [ -n "$id" ] || return 1',
        '  case " $seen " in *" $1=$id "*) return 1 ;; *" $1="*) return 0 ;; esac',
        "  return 1",
        "}",
    ]


def _cgroups_line() -> str:
    """Bash line that adds the cgroups of ``$unit`` and ``$linked`` to ``$cgroups``.

    Read while they are alive: systemd unloads a unit that failed, and a unit
    whose processes outlive SIGKILL is one that failed.
    """
    return '  cgroups="$cgroups $(systemctl --user show --property=ControlGroup --value "$unit" $linked 2>/dev/null)"'


def _linked_scopes_lines() -> list[str]:
    """Bash lines that add the scopes tied to ``$unit`` to ``$linked``.

    A build runs in a scope of its own beside the unit, and systemd lists it under
    ``ConsistsOf``. Read more than once, because a scope appears when its build
    starts and the list is gone with the unit. A unit started by a bakar without
    the link lists nothing. Each scope's ``InvocationID`` goes to ``$seen``.
    """
    return [
        '  new="$(systemctl --user show --property=ConsistsOf --value "$unit" 2>/dev/null)"',
        # An empty ID is not noted: the scope is listed before its ID can be read.
        '  for n in $new; do i="$(invocation "$n")"; [ -z "$i" ] || seen="$seen $n=$i"; done',
        '  linked="$linked $new"',
    ]


def build_stop_units_script(units: list[str], *, force: bool, grace_seconds: float) -> str:
    """Generate the bash script that stops detached dispatch ``units``.

    Walks the same ladder as the local ``bakar stop``: SIGINT first, because
    bitbake drains its running tasks and writes its run log on it, and only
    ``systemctl stop`` (SIGTERM to the whole cgroup) once the grace period is
    spent. ``--force`` skips straight to the hard stop, which costs the run log.

    One script rather than a call per step: each step is an ssh round trip, and
    the grace wait belongs on the remote where the unit is - a local wait would
    keep stopping dependent on a link that may drop, which is the coupling this
    whole change exists to remove.

    ``grace_seconds`` of 0 or less waits unbounded, matching what ``--timeout 0``
    means for the local stop. A bounded loop with a 0 limit would mean the
    opposite - no wait at all - and hard-stop the build a moment after the SIGINT
    that was meant to let it drain.

    A FRACTIONAL grace still waits. The bound is counted in tenths of a second
    rather than seconds because ``int(0.5)`` is 0, which generated
    ``[ "$waited" -lt 0 ]`` - a loop that never runs, so ``--timeout 0.5`` skipped
    the graceful wait entirely and hard-stopped immediately: the exact behaviour
    documented for ``--timeout 0``, and the opposite of what a positive grace
    asks for. The poll step shrinks to match a sub-2s grace and stays at 2s above
    it, so the common 30s case keeps its original cadence and fork count.
    """
    # PIPE ignored: a dropped connection must not end the loop at the first
    # message, leaving the units after it unsignalled.
    lines = ["trap '' PIPE", "failed=0", "signalled=0", *_scope_helper_lines()]
    lines += [f"for unit in {' '.join(shlex.quote(u) for u in units)}; do"]
    lines += _still_running_lines()
    lines += _stop_request_lines(force=force)
    # Again, because writing takes time, long on a slow mount.
    lines += _still_running_lines()
    lines += ["  signalled=$((signalled+1))", "  linked=", "  seen=", "  cgroups=", "  left="]
    lines += [*_linked_scopes_lines(), _cgroups_line()]
    if not force:
        # devtool-debt: the grace period waits for the unit, not for the build's
        # scope. Ceiling: one interrupt per build, since a second one makes the
        # front end leave early and the build is then hard-stopped. Upgrade
        # trigger: a reliable way to tell an idle bitbake server from a working one.
        lines += ['  systemctl --user kill --signal=SIGINT "$unit" 2>/dev/null']
        if grace_seconds > 0:
            limit_tenths = max(1, round(grace_seconds * 10))
            step_tenths = min(20, limit_tenths)
            step = f"{step_tenths / 10:g}"
            lines += [
                "  waited=0",
                f'  while [ "$waited" -lt {limit_tenths} ] && systemctl --user is-active --quiet "$unit"; do',
                f"    sleep {step}",
                f"    waited=$((waited+{step_tenths}))",
                "  done",
            ]
        else:
            lines += [
                '  while systemctl --user is-active --quiet "$unit"; do',
                "    sleep 2",
                "  done",
            ]
    # Anything systemd does not name as over still needs the hard stop, a unit
    # still starting and a scope still ending included, and a stop that fails
    # counts unless the name ended in the meantime. One call per name: systemctl
    # stops none of several names when one of them is already gone.
    lines += [
        *_linked_scopes_lines(),
        _cgroups_line(),
        """  for name in "$unit" $(printf '%s\\n' $linked | sort -u); do""",
        '    [ "$name" != "$unit" ] && replaced "$name" && continue',
        '    case "$(systemctl --user is-active "$name" 2>/dev/null)" in',
        "      inactive|failed) ;;",
        '      *) systemctl --user stop "$name" || case "$(systemctl --user is-active "$name" 2>/dev/null)" in',
        "           inactive|failed) ;;",
        '           *) left="$left $name" ;;',
        "         esac ;;",
        "    esac",
        "  done",
        # "failed" also means that systemd gave up on a process it could not kill,
        # and a stop of such a unit succeeds. Only the cgroup tells.
        "  for cg in $cgroups; do",
        '    [ "${cg##*/}" != "$unit" ] && replaced "${cg##*/}" && continue',
        f'    grep -qs "^populated 1" "{_CGROUP_ROOT}$cg/cgroup.events" && left="$left ${{cg##*/}}"',
        "  done",
        """  for name in $(printf '%s\\n' $left | sort -u); do""",
        '    echo "${name%.service} is still running."; failed=1',
        # The listing keeps active units only, so a second stop may not see this one.
        '    echo "  a second stop may not find it; on that host: systemctl --user status $name"',
        "  done",
        "done",
        '[ "$failed" -eq 0 ] || exit 1',
        f'[ "$signalled" -gt 0 ] || exit {_NOTHING_LEFT_EXIT}',
    ]
    return "\n".join(lines)


def stop_remote_dispatch(  # noqa: PLR0913 - keyword-only options of one stop request
    host: str,
    *,
    force: bool,
    grace_seconds: float,
    stop_all: bool = False,
    selector: str | None = None,
    confirm: Callable[[str], bool] | None = None,
) -> bool:
    """Stop the detached build running on ``host``. Returns True if one was.

    A detached build with no kill path is its own trap: it outlives the terminal
    that started it by design, so the ordinary Ctrl-C no longer reaches it.

    Stops exactly ONE build unless ``stop_all``. A host that takes `--on`
    dispatches is by definition a shared builder, and every other running
    ``bakar-dispatch-*`` unit on it is somebody else's build - killing those
    without being asked destroys work nobody offered up. When more than one is
    running, each is listed with the command that stops only it and nothing is
    signalled.

    ``selector`` names the build by its unit or by the id of a run it registered.
    Any value but None selects, the empty string included: a selector that names
    no running build stops nothing, whatever else is running. It wins over
    ``stop_all``.

    With neither ``selector`` nor ``stop_all``, a lone build is stopped only when
    ``confirm``, called with its handle, returns True. It is printed first, with
    the command that names it. Nobody named it and it may be somebody else's, so
    no ``confirm`` means no, and ``force`` does not skip the question.

    Returns False when nothing was stopped, so the caller exits nonzero the same
    way a local ``bakar stop`` with no build does.
    """
    try:
        require_ssh_host(host, what="host")
    except ValueError as exc:
        dispatch_ssh.console.print(str(exc), markup=False)
        return False

    units = _running_dispatch_units(host)
    if units is None:
        return False
    if not units:
        dispatch_ssh.console.print(f"no detached bakar build is running on {escape(host)}.")
        return False
    if selector is not None:
        chosen = _select_unit(host, units, selector)
        if chosen is None:
            return False
        units = [chosen]
        _say_whole_unit(units)
    elif stop_all:
        _say_whole_unit(units)
    else:
        if len(units) > 1:
            dispatch_ssh.console.print(f"[yellow]{len(units)} detached bakar builds are running on {escape(host)}[/]:")
            _print_stop_commands(host, units)
            _say("refusing to stop more than one - on a shared builder the others are someone else's in-flight build.")
            _say(f"stop them all:  bakar stop --on {host} --all")
            return False
        dispatch_ssh.console.print(f"1 detached bakar build is running on {escape(host)}:")
        _print_stop_commands(host, units)
        _say_whole_unit(units)
        if confirm is None or not confirm(units[0].handle):
            _say(f"not stopping {units[0].handle}: no build was named.")
            return False

    names = [unit.name for unit in units]
    dispatch_ssh.console.print(f"stopping {len(units)} detached build(s) on {escape(host)}: {escape(', '.join(names))}")
    script = build_stop_units_script(names, force=force, grace_seconds=grace_seconds)
    # Over `bash -s` stdin, NOT `ssh <host> <script>`. The remote login shell is
    # fish, so an argument form is run as `fish -c '<script>'`: `waited=0` is
    # "Unsupported use of '='" there, and fish validates the WHOLE buffer before
    # executing anything - so nothing ran at all, not even the SIGINT, and this
    # kill path was silently non-functional. Same reason the build path delivers
    # its script this way; see the module docstring.
    result = subprocess.run(
        dispatch_ssh._ssh_argv(host, "bash", "-s"),
        input=script,
        text=True,
        check=False,
    )
    if result.returncode == _NOTHING_LEFT_EXIT:
        _say(f"nothing was stopped on {host}.")
        return False
    if result.returncode != 0:
        dispatch_ssh.console.print(f"[red]stop failed on {escape(host)}[/] (exit {result.returncode}).")
        return False
    return True
