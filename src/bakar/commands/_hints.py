"""Next-step hints for agent callers, written to stderr only.

This module is the only reader of ``CLAUDECODE``. Hints go through the stderr
console so stdout stays machine-readable (``--json`` payloads, piped output).
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from bakar.commands._app import console

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from typing import Any

# `bakar wait` has no upper bound on --timeout and the longest build seen takes
# 2 hours, so 10800 covers it in one background wait. A foreground shell call
# keeps the 540 bound.
_WAIT_TIMEOUT = 10800


def agent_mode(environ: Mapping[str, str] = os.environ) -> bool:
    """True only when running under Claude Code (``CLAUDECODE`` is exactly ``"1"``)."""
    return environ.get("CLAUDECODE") == "1"


def foreground_nudge() -> list[str]:
    """One line steering a foreground build toward a detached run."""
    return [
        f"hint: run with --detach, then run `bakar wait <run_id> --timeout {_WAIT_TIMEOUT}`"
        " in the background to avoid tool timeouts"
    ]


def after_finish(run_id: str, rc: int, on: str | None = None) -> list[str]:
    """Follow-up for a finished run: triage a failure, report a success."""
    suffix = f" --on {on}" if on else ""
    if rc != 0:
        return [f"hint: next: `bakar triage {run_id}{suffix} --json`"]
    return [f"hint: next: `bakar report {run_id}{suffix} --json`"]


def after_failed_record(record: Mapping[str, Any], on: str | None = None) -> list[str]:
    """Follow-up for a run record read as failed: triage a task failure, stop short for stop and doctor."""
    if record.get("state") != "failed":
        return []
    step = (record.get("failure") or {}).get("step")
    if step == "stopped":
        return ["hint: stopped on purpose by `bakar stop`: report it; do not triage or relaunch unless asked"]
    if step == "doctor":
        suffix = f" --on {on}" if on else ""
        return [
            "hint: the pre-flight checks refused this build: clear the check named in failure.error,"
            f" then launch again (`bakar ps{suffix} --json` finds a build holding the lock)"
        ]
    run_id = record.get("run_id")
    if run_id:
        return after_finish(str(run_id), 1, on)
    return []


def after_detach(handle: str, run_id: str | None, on: str | None = None) -> list[str]:
    """Follow-ups for a detached run: wait, status and stop."""
    suffix = f" --on {on}" if on else ""
    lines = [
        f"hint: wait: `bakar wait {handle} --timeout {_WAIT_TIMEOUT}{suffix}`"
        " - run it in the background so the session is notified when the build ends; re-run it on exit 124",
        f"hint: status: `bakar status {handle} --json{suffix}`",
    ]
    if on:
        # `bakar stop` ignores --run when --on is given.
        lines.append(f"hint: stop: `bakar stop --on {on}`")
    elif run_id:
        # `bakar stop` needs the kas YAML positional to resolve the BSP family.
        lines.append(f"hint: stop: `bakar stop <kas.yml> --run {run_id}`")
    else:
        lines.append(f"hint: `bakar status {handle} --json` names the run id once it is registered")
    return lines


def emit(lines: Iterable[str]) -> None:
    """Write hint lines to stderr, verbatim (no markup, no wrapping)."""
    for line in lines:
        console.print(line, markup=False, highlight=False, soft_wrap=True)
