"""Next-step hints for agent callers, written to stderr only.

This module is the only reader of ``CLAUDECODE``. Hints go through the stderr
console so stdout stays machine-readable (``--json`` payloads, piped output).
"""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING

from bakar.commands._app import console
from bakar.observability import STOPPED_STEP

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from typing import Any

# `bakar wait` has no upper bound on --timeout and the longest build measured
# took 10104 seconds (about 2.8 hours, a cold chromium build on pc3, run
# 20261210-145013-1430968, `bakar report` duration_s), so 18000 (5 hours)
# covers it in one background wait with margin. A foreground shell call keeps
# the 540 bound.
_WAIT_TIMEOUT = 18000

# A record read from a remote host is untrusted text, and a hint is a command the
# reader copies and runs, so only a plain token is echoed back as a run id.
_SAFE_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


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
    failure = record.get("failure")
    step = failure.get("step") if isinstance(failure, dict) else None
    if step == STOPPED_STEP:
        return ["hint: stopped on purpose by `bakar stop`: report it; do not triage or relaunch unless asked"]
    if step == "doctor":
        suffix = f" --on {on}" if on else ""
        run_id = record.get("run_id")
        handle = run_id if isinstance(run_id, str) and _SAFE_RUN_ID.fullmatch(run_id) else "<handle>"
        return [
            "hint: the pre-flight checks refused this build: read failure.error with"
            f" `bakar status {handle}{suffix} --json`, clear that check, then launch again"
            f" (if it names a held lock, `bakar ps{suffix} --json` finds the build holding it;"
            " ask the user before stopping it)"
        ]
    run_id = record.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        return []
    return after_finish(run_id if _SAFE_RUN_ID.fullmatch(run_id) else "<run_id>", 1, on)


def after_detach(handle: str, run_id: str | None, on: str | None = None, *, over_ssh: bool = False) -> list[str]:
    """Follow-ups for a detached run: wait, status and stop.

    ``handle`` and ``run_id`` may come from a remote record, so a value that is not a plain token
    is left out of every line; ``on`` is validated at the command boundary. ``over_ssh`` runs
    ``wait`` and ``status`` on ``on`` through ssh, for a build its own bakar runs, which ``--on``
    may refuse; ``stop --on`` needs no bakar there.
    """
    prefix = f"ssh {on} " if on and over_ssh else ""
    suffix = f" --on {on}" if on and not over_ssh else ""
    handle_ok = isinstance(handle, str) and _SAFE_RUN_ID.fullmatch(handle) is not None
    run_ok = isinstance(run_id, str) and _SAFE_RUN_ID.fullmatch(run_id) is not None
    lines: list[str] = []
    if handle_ok:
        lines = [
            f"hint: wait: `{prefix}bakar wait {handle} --timeout {_WAIT_TIMEOUT}{suffix}`"
            " - run it in the background so the session is notified when the build ends; re-run it on exit 124",
            f"hint: status: `{prefix}bakar status {handle} --json{suffix}`",
        ]
    if on:
        # Without --run it would stop whichever build is the only one running there.
        target = handle if handle_ok else run_id if run_ok else None
        lines.append(f"hint: stop: `bakar stop --on {on}{f' --run {target}' if target else ''}`")
    elif run_ok:
        # `bakar stop` needs the kas YAML positional to resolve the BSP family.
        lines.append(f"hint: stop: `bakar stop <kas.yml> --run {run_id}`")
    elif handle_ok:
        lines.append(f"hint: `bakar status {handle} --json` names the run id once it is registered")
    return lines


def emit(lines: Iterable[str]) -> None:
    """Write hint lines to stderr, verbatim (no markup, no wrapping)."""
    for line in lines:
        console.print(line, markup=False, highlight=False, emoji=False, soft_wrap=True)
