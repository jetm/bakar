"""Stop a detached ``--on`` build on its host.

The stop script goes over ``bash -s`` stdin for the reason the
:mod:`bakar.steps.dispatch_ssh` docstring gives: the remote login shell is fish.
"""

from __future__ import annotations

import shlex
import subprocess

from rich.markup import escape

from bakar import observability
from bakar.ssh_host import require_ssh_host
from bakar.steps import dispatch_script, dispatch_ssh


def _running_dispatch_units(host: str) -> list[str] | None:
    """Return the active detached dispatch units on ``host``, or None on failure.

    ``--all`` so a unit that has already exited is still listed, then filtered on
    the ACTIVE column: ``systemctl stop`` on a dead unit succeeds and would
    report a build stopped that nobody stopped.

    Delivered as an ssh ARGUMENT rather than over ``bash -s``, unlike every other
    script here, and safely so: the payload is a single command whose only
    metacharacters are the single quotes around the unit glob, which the remote
    login fish parses identically to bash. Anything carrying an assignment, a
    loop or a redirect must use the stdin form (see the module docstring).
    """
    cmd = "systemctl --user list-units --all --plain --no-legend 'bakar-dispatch-*.service'"
    result = dispatch_ssh._ssh_bash_capture(host, cmd)
    if result.returncode != 0:
        dispatch_ssh.console.print(f"[red]could not query {escape(host)}[/] for detached builds.")
        if result.stderr.strip():
            dispatch_ssh.console.print(result.stderr.strip(), markup=False)
        return None
    units: list[str] = []
    for line in result.stdout.splitlines():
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
            units.append(name)
    return units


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
    return [
        '  reg="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/${unit%.service}.runs"',
        "  stamp=$(date -u +%Y-%m-%dT%H:%M:%SZ)",
        r"""  sed -n 's/.*"run_dir": "\([^"\\]*\)".*/\1/p' "$reg" 2>/dev/null | while IFS= read -r run_dir; do""",
        '    [ -n "$run_dir" ] && [ -d "$run_dir" ] || continue',
        # A run that already ended recorded how: marking it would relabel a
        # real failure from an earlier run of the same unit as a stop.
        r"""    grep -qE '"event": "run_(end|error)"' "$run_dir/events.jsonl" 2>/dev/null && continue""",
        '    tmp="$run_dir/.stop-request.$$.tmp"',
        f"""    printf '{{"requested_at": "%s", "by": "%s", "force": %s}}\\n' "$stamp" {by} {force_word} \\""",
        '      > "$tmp" 2>/dev/null \\',
        f'      && mv -f "$tmp" "$run_dir/"{filename} 2>/dev/null || true',
        "  done",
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
    lines = [f"for unit in {' '.join(shlex.quote(u) for u in units)}; do"]
    lines += _stop_request_lines(force=force)
    if not force:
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
    lines += [
        '  if systemctl --user is-active --quiet "$unit"; then',
        '    systemctl --user stop "$unit"',
        "  fi",
        "done",
    ]
    return "\n".join(lines)


def stop_remote_dispatch(host: str, *, force: bool, grace_seconds: float, stop_all: bool = False) -> bool:
    """Stop the detached build running on ``host``. Returns True if one was.

    A detached build with no kill path is its own trap: it outlives the terminal
    that started it by design, so the ordinary Ctrl-C no longer reaches it.

    Stops exactly ONE build unless ``stop_all``. A host that takes `--on`
    dispatches is by definition a shared builder, and every other running
    ``bakar-dispatch-*`` unit on it is somebody else's build - killing those
    without being asked destroys work nobody offered up. When more than one is
    running, they are listed and nothing is signalled, so the caller can name
    ``--all`` deliberately.

    Returns False when nothing was running, so the caller exits nonzero the same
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
    if len(units) > 1 and not stop_all:
        dispatch_ssh.console.print(f"[yellow]{len(units)} detached bakar builds are running on {escape(host)}[/]:")
        for name in units:
            dispatch_ssh.console.print(f"  {escape(name)}")
        dispatch_ssh.console.print(
            "refusing to stop more than one - on a shared builder the others are "
            f"someone else's in-flight build.\nstop them all:  bakar stop --on {escape(host)} --all"
        )
        return False

    joined = ", ".join(units)
    dispatch_ssh.console.print(f"stopping {len(units)} detached build(s) on {escape(host)}: {escape(joined)}")
    script = build_stop_units_script(units, force=force, grace_seconds=grace_seconds)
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
    if result.returncode != 0:
        dispatch_ssh.console.print(f"[red]stop failed on {escape(host)}[/] (exit {result.returncode}).")
        return False
    return True
