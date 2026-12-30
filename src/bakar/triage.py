"""Post-mortem triage for a failed build run.

Reads a run directory produced by :mod:`bakar.observability`, locates
the first ``step_fail`` event, and surfaces the relevant portion of
``kas.log`` plus (for bitbake failures) the specific recipe log that
triggered the stop.

Fixture suggestions are keyed off the failure pattern so the user does not
have to re-read bitbake's output to figure out what to try next.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from bakar.fork_race_signatures import FORK_RACE_SUGGESTION, scan
from bakar.log_text import clean_text, excerpt_line
from bakar.run_records import (
    STOPPED_ERROR,
    STOPPED_STEP,
    last_run_event,
    read_stop_request,
    run_error_failure,
    step_fail_text,
)

_ERROR_REPORT_FILENAME = "error-report.json"

# Steps that run AFTER a build's own terminal step_ok/step_fail and must never
# be read as the build's own failure. The post-build dependency-graph capture
# (step "graph_capture", or "graph_capture_kas_dump" for its kas-dump target
# resolution) only runs when the build itself already succeeded - see
# bakar.steps.kas_build.run_build's `if rc == 0: _capture_dependency_graph(...)`
# - so a step_fail from either name in a run's events.jsonl describes an
# optional analysis artifact that failed, never the build. Without this
# exclusion, the LAST step_fail in the file is whichever ran last: a
# successful build whose capture then timed out reports here as a failed
# build, red X and all.
#
# "graph_capture_kas_dump" is a name run_kas_subcommand's caller chooses (its
# `step` parameter), distinct from the generic "kas_subcommand" that name
# defaults to for `bakar dump`/`bakar lock`'s own genuine failures - so this
# exclusion can no longer suppress a real dump/lock failure the way it could
# when both shared one name.
#
# The post-build report/filter/sync steps (bakar.commands._post_build) share
# that property: they run after "build succeeded" and never change the build
# outcome. Their names are literals here because this analysis module must not
# import the commands package; tests/test_triage_post_build_steps.py asserts
# every _post_build ``_STEP_*`` name is listed so a new step cannot be forgotten.
_POST_BUILD_STEPS = frozenset(
    {
        "graph_capture",
        "graph_capture_kas_dump",
        "cve_report",
        "sbom_filter",
        "feed_sync",
    }
)


def is_build_failure_event(rec: dict) -> bool:
    """True for a step_fail event that is the BUILD's own failure, not a
    post-build capture's.

    Public (not module-private) because :mod:`bakar.commands.triage`'s
    ``_run_has_failure`` needs the identical exclusion for its own
    ``last_run_event`` scan - a run dir whose only step_fail is the capture's
    must not be selected as a failed run to triage.

    ``iter_run_events`` guarantees each yielded record parses as a JSON
    object, not that its values have any particular type - a build killed
    mid-write can leave a partial record, and a malformed ``step`` (a list or
    dict rather than a string) would raise ``TypeError`` on the frozenset
    membership test below. ``isinstance`` guards that without raising, the
    same trust-boundary posture ``iter_run_events`` itself documents for a
    truncated line.
    """
    step = rec.get("step")
    return rec.get("event") == "step_fail" and (not isinstance(step, str) or step not in _POST_BUILD_STEPS)


def _excluded_post_build_failure_note(events_path: Path) -> str | None:
    """Describe a post-build-capture ``step_fail`` this run excluded from
    build-failure attribution, or ``None`` when there is none.

    Excluding a capture's failure from ``failing_step`` is correct - it is not
    the build's failure - but it must not also make the failure invisible.
    Without this, a run whose build succeeded and whose capture then hung
    renders identically to a run with no step_fail at all: "no step_fail
    events found" is true of neither the string it names nor the file it
    describes.
    """
    fail = last_run_event(events_path, lambda rec: rec.get("event") == "step_fail")
    if fail is None or fail.get("step") not in _POST_BUILD_STEPS:
        return None
    return f"{fail.get('step')} failed: {step_fail_text(fail) or 'no reason recorded'}"


@dataclass(frozen=True)
class RecipeError:
    recipe: str
    task: str
    excerpt: str


@dataclass(frozen=True)
class TriageReport:
    run_dir: Path
    failing_step: str | None
    fail_reason: str | None
    kas_log_tail: list[str]
    recipe_log: Path | None
    recipe_log_tail: list[str]
    suggestions: list[str]
    recipe_errors: list[RecipeError]
    excluded_post_build_failure: str | None = None


def _bitbake_override_summary(events_path: Path) -> str | None:
    """Return a one-line note describing override state during the run.

    Scans ``events.jsonl`` for the last ``bitbake_override`` step event
    (ok or skip) and renders it for the triage suggestions block.
    Returns ``None`` when no event is present (older bakar runs, or the
    step never executed in this pipeline).
    """
    last = last_run_event(
        events_path,
        lambda rec: rec.get("step") == "bitbake_override" and rec.get("event") in ("step_ok", "step_skip"),
    )
    if last is None:
        return None
    if last.get("event") == "step_ok":
        branch = last.get("branch") or "?"
        sha = last.get("sha") or "?"
        upstream = last.get("upstream_version") or "?"
        return f"bitbake-override active during this run: branch={branch} sha={sha} upstream={upstream}"
    return f"bitbake-override skipped during this run: {last.get('reason', 'unknown')}"


_ERROR_LOOKING = re.compile(
    r"\berror\s*[:\[]|\bfatal\b|\bundefined reference\b|\bwrong format\b|\bTraceback\b|\bNo such file\b",
    re.IGNORECASE,
)


def tail_lines(path: Path, n: int = 80, *, keep_errors: int = 0, text: str | None = None) -> list[str]:
    if text is None:
        if not path.is_file():
            return []
        text = path.read_text(errors="replace")
    # A linker repeats one long error line many times and fills the tail; distinct messages
    # that share a long start must each stay, so lines collapse only when they would print
    # the same shortened text.
    lines: list[str] = []
    previous: str | None = None
    for raw in text.splitlines():
        cleaned = excerpt_line(raw)
        if cleaned != previous:
            lines.append(raw)
        previous = cleaned
    keep_errors = min(keep_errors, n - 1)
    if keep_errors <= 0 or len(lines) <= n:
        return lines[-n:]
    # An error followed by more than n - keep_errors lines of cleanup would scroll out of the
    # window; keep the last few of them ahead of it, one slot per distinct message.
    bound = len(lines) - (n - keep_errors)
    seen: set[str] = set()
    kept: list[int] = []
    for i in range(bound - 1, -1, -1):
        if not _ERROR_LOOKING.search(clean_text(lines[i])):
            continue
        message = excerpt_line(lines[i])
        if message in seen:
            continue
        seen.add(message)
        kept.append(i)
        if len(kept) == keep_errors:
            break
    kept.reverse()
    # A kept line that the widened window already holds is not moved, and dropping it
    # widens the window by one line, so settle on the largest set that stays outside it.
    while kept and kept[-1] >= len(lines) - n + len(kept):
        kept.pop()
    return [lines[i] for i in kept] + lines[len(lines) - n + len(kept) :]


_RECIPE_LOG_RE = re.compile(r"Logfile of failure stored in: (?P<path>/[^\s]+)")

# Matches bitbake-reported recipe-level failures in kas.log.  Shape is
# `ERROR: <recipe> do_<task>: <message>` with any leading log-formatter
# prefix (timestamp, level tag, colour codes).  Used when events.jsonl
# doesn't carry a step_fail - or alongside it - to surface which recipes
# actually broke.  Example match:
#   ERROR: firmware-nxp-wifi-1.0-r0 do_fetch: Fetcher failure: ...
_RECIPE_ERROR_RE = re.compile(
    r"ERROR: (?P<recipe>[\w\-\.\+]+) "
    r"do_(?P<task>fetch|compile|configure|install|populate_sysroot|rootfs|unpack|patch): "
    r"(?P<msg>.+)$"
)


def _scan_recipe_errors(kas_log: Path, cap: int = 10, *, text: str | None = None) -> list[RecipeError]:
    """Walk kas.log for bitbake recipe-level ERROR lines.

    Returns up to ``cap`` distinct ``(recipe, task)`` pairs with a short
    one-line excerpt (truncated to ~120 chars).  Order is first-seen.
    """
    if text is None:
        if not kas_log.is_file():
            return []
        text = kas_log.read_text(errors="replace")
    seen: set[tuple[str, str]] = set()
    out: list[RecipeError] = []
    for line in text.splitlines():
        m = _RECIPE_ERROR_RE.search(line)
        if not m:
            continue
        key = (m.group("recipe"), m.group("task"))
        if key in seen:
            continue
        seen.add(key)
        msg = m.group("msg").strip()
        if len(msg) > 120:
            msg = msg[:117] + "..."
        out.append(RecipeError(recipe=key[0], task=key[1], excerpt=msg))
        if len(out) >= cap:
            break
    return out


def translate_container_path(container_path: str, workspace: Path) -> str:
    """Rewrite a leading ``/work/`` prefix to a host path under
    ``workspace``.

    Only runs recorded before the container path was removed carry a
    ``/work/`` prefix. Only the first occurrence of the prefix is replaced.
    A path that does not start with ``/work/`` is returned unchanged: it is
    already a host path and must pass through verbatim.
    """
    if not container_path.startswith("/work/"):
        return container_path
    return container_path.replace("/work/", str(workspace) + "/", 1)


FAILURE_LOG_TAIL_LINES = 60
FAILURE_LOG_ERROR_LINES = 10


@dataclass(frozen=True)
class FailureLog:
    """Outcome of reading the logfile a run record names for a failure."""

    path: Path | None
    tail: list[str]
    state: Literal["none", "read", "outside", "unreadable"]
    suggestions: list[str]


def read_failure_log(
    logfile: object,
    workspace: Path,
    *,
    translate_root: Path | None = None,
) -> FailureLog:
    """Read the tail of a recorded failure logfile, refusing paths outside the build tree.

    ``bitbake-events.json`` is untrusted and may name any file, so the resolved
    path must sit under ``workspace`` before it is opened. ``translate_root``
    only changes where a ``/work/`` path maps to; it is never a containment
    root.
    """
    if not isinstance(logfile, str) or not logfile:
        return FailureLog(None, [], "none", [])
    host_path = Path(translate_container_path(logfile, translate_root or workspace))
    try:
        host_path.resolve().relative_to(workspace.resolve())
        contained = True
    except ValueError, OSError:
        contained = False
    if not contained:
        return FailureLog(host_path, [], "outside", [])
    try:
        tail = tail_lines(host_path, FAILURE_LOG_TAIL_LINES, keep_errors=FAILURE_LOG_ERROR_LINES)
    except OSError:
        tail = []
    if not tail:
        return FailureLog(host_path, [], "unreadable", [])
    return FailureLog(host_path, tail, "read", _match_suggestions("\n".join(tail)))


def _find_recipe_log(
    kas_log: Path, workspace: Path, *, text: str | None = None, translate_root: Path | None = None
) -> Path | None:
    """Scan kas.log for bitbake's Logfile hint and rewrite the container
    path (/work/...) to a host path under ``workspace``."""
    if text is None:
        if not kas_log.is_file():
            return None
        text = kas_log.read_text(errors="replace")
    for line in text.splitlines():
        m = _RECIPE_LOG_RE.search(line)
        if not m:
            continue
        container_path = m.group("path")
        host_path = Path(translate_container_path(container_path, translate_root or workspace))
        if host_path.is_file():
            return host_path
    return None


# buildhistory's version check. Matched on error lines only, because a layer can
# make the same check a warning. When a setscene task fails it, bitbake records no
# failed task, runs the real one and fails at the very end of the build, so the
# line is looked for in the whole log.
_VERSION_WENT_BACKWARDS = re.compile(r"^[ \t]*ERROR: .*\[version-going-backwards\]", re.MULTILINE)

_SUGGESTIONS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"do_fetch:.*Fetcher failure"),
        "Fetch failure: retry, or add a PREMIRROR for the recipe's upstream URL.",
    ),
    (
        re.compile(r"/bin/sh: \d+: ccache [^:]+: not found"),
        "cmake ccache launcher quoted wrong (meta-oe renderdoc-style bug). "
        'Override CMAKE_CXX_COMPILER_LAUNCHER:pn-<recipe> = "" and '
        'CMAKE_C_COMPILER_LAUNCHER:pn-<recipe> = "" in the kas YAML\'s '
        "local_conf_header.",
    ),
    (
        re.compile(r"out of memory|Cannot allocate memory|OOM"),
        "Out of memory. Lower BB_NUMBER_THREADS or close RAM-heavy apps.",
    ),
    (re.compile(r"No space left on device"), "Disk full. Check df on /, and your SSTATE_DIR / DL_DIR mounts."),
    (
        re.compile(r"Failed to fetch URL git://github.com"),
        "github.com clone flaked. Check network; ensure forks/linux-imx is populated "
        "so the local PREMIRROR handles linux-imx without going external.",
    ),
    (
        re.compile(r"ACCEPT_FSL_EULA"),
        'EULA not accepted. Ensure ACCEPT_FSL_EULA = "1" is in the kas YAML\'s '
        "local_conf_header (the overlay file injects it at build time for NXP).",
    ),
    (re.compile(r"ERROR: When reparsing"), "Stale bitbake cache. Remove build/cache and retry."),
    (
        re.compile(r"Config file validation Error"),
        "kas YAML schema violation. Check the YAML against the schema of the installed kas (`kas --version`).",
    ),
    (
        re.compile(
            r"Killed signal terminated program cc1plus"
            r"|cc1plus: out of memory"
            r"|c\+\+: fatal error: Killed signal"
        ),
        "Compiler OOM-kill. Lower BB_NUMBER_THREADS and/or PARALLEL_MAKE in the kas YAML's local_conf_header "
        '(e.g. BB_NUMBER_THREADS = "4", PARALLEL_MAKE = "-j 4") to reduce peak memory pressure.',
    ),
    (
        re.compile(r"HTTP Error 429|API rate limit exceeded"),
        "GitHub rate-limit hit. Wait for the limit to reset, then retry.",
    ),
    (
        re.compile(r"Name or service not known|Temporary failure in name resolution|Connection timed out"),
        "Network failure. 'Name or service not known' / 'Temporary failure in name resolution' indicates "
        "a DNS problem - check that the host has a working resolver. 'Connection timed out' indicates "
        "a routing or firewall issue. In both cases verify your network access and consider setting a "
        "PREMIRROR to serve sources locally.",
    ),
    (
        _VERSION_WENT_BACKWARDS,
        "A package version is lower than the one this build directory recorded before. Usual causes: the "
        "directory built another commit or uncommitted changes before, or the PR server lost its counts. "
        "If nothing is published from this directory, build again: the lower version is now recorded, so the "
        "check passes (if one recipe after another fails, delete buildhistory/ first). If packages are published "
        "from it, keep such builds in a separate directory: a second run that passes does not make their versions "
        "newer.",
    ),
    (
        re.compile(r"Connection refused"),
        "PREMIRROR connection refused. The configured PREMIRROR is unreachable - check that the mirror "
        "server is running and the URL in PREMIRROR (local_conf_header) is correct.",
    ),
]


def _match_suggestions(text: str, *, whole_log: str = "") -> list[str]:
    hits: list[str] = []
    # The fork-race symptoms are matched by fork_race_signatures.scan rather
    # than by a _SUGGESTIONS entry: scan is the single owner of that pattern
    # set, shared with the stress-parse harness. It is checked first because
    # a torn parser worker is build-infrastructure breakage, not a recipe
    # fault, so it is the more actionable line to lead with. scan reports one
    # hit per (pattern, line); the suggestion string is emitted once.
    if scan(text):
        hits.append(FORK_RACE_SUGGESTION)
    for pattern, suggestion in _SUGGESTIONS:
        if pattern.search(text) or (pattern is _VERSION_WENT_BACKWARDS and pattern.search(whole_log)):
            hits.append(suggestion)
    return hits


def write_error_report(run_dir: Path, cfg, exit_code: int | None, *, machine: str | None = None) -> None:
    """Write a structured failure artifact to ``run_dir/error-report.json``.

    Captures the kas.log tail, recipe-level errors, and matched suggestions
    at build-failure time so :func:`analyse` can reconstruct a triage report
    without re-parsing logs on every invocation. ``machine`` is the machine
    the build ran for; it replaces the configured one, which ``KAS_MACHINE``
    can override.

    The write is best-effort: an :exc:`OSError` is silently swallowed so
    the original build failure exit code is never masked.
    """
    kas_log = run_dir / "kas.log"
    kas_text = kas_log.read_text(errors="replace") if kas_log.is_file() else ""
    kas_tail = tail_lines(kas_log, 60, text=kas_text)
    tail_text = "\n".join(kas_tail)
    recipe_errors = _scan_recipe_errors(kas_log, text=kas_text)
    suggestions = _match_suggestions(tail_text, whole_log=kas_text)

    report: dict = {
        "step": "kas_build",
        "machine": machine or cfg.machine,
        "distro": cfg.distro,
        "bsp_family": cfg.bsp_family,
        "exit_code": exit_code,
        "kas_log_tail": kas_tail,
        "recipe_errors": [{"recipe": e.recipe, "task": e.task, "excerpt": e.excerpt} for e in recipe_errors],
        "suggestions": suggestions,
    }

    try:
        (run_dir / _ERROR_REPORT_FILENAME).write_text(json.dumps(report, indent=2))
    except OSError:
        return


def _prepend_recipe_headers(suggestions: list[str], recipe_errors: list[RecipeError]) -> list[str]:
    if not recipe_errors:
        return suggestions
    header = "recipe-level failures (unique recipes):"
    lines = [f"{e.recipe} do_{e.task}: {e.excerpt}" for e in recipe_errors]
    return [header, *lines, *suggestions]


def _nonzero_exit(rec: dict) -> bool:
    code = rec.get("exit_code")
    return isinstance(code, int) and not isinstance(code, bool) and code != 0


def _terminal_exit_nonzero(events_path: Path) -> bool:
    """True when the run's last ``run_end``/``run_error`` event has a non-zero exit code."""
    term = last_run_event(events_path, lambda r: r.get("event") in ("run_end", "run_error"))
    return term is not None and _nonzero_exit(term)


def terminal_run_error(events_path: Path) -> tuple[str, str | None] | None:
    """Return the ``(error_type, error_text)`` of a run that ended on an exception.

    A run that dies on an exception writes a ``run_error`` record and no failing
    step event. Exit code 0 is a deliberate clean exit, so it is not a failure.
    """
    term = last_run_event(events_path, lambda r: r.get("event") in ("run_end", "run_error"))
    if term is None or term.get("event") != "run_error" or not _nonzero_exit(term):
        return None
    return run_error_failure(term)


def _apply_stop_rule(
    run_dir: Path, fail: dict | None, failing_step: str | None, fail_reason: str | None
) -> tuple[str | None, str | None]:
    """Report a run ended by ``bakar stop`` as stopped, not as a failed step.

    Applies only when the run is recorded as failed: a failing step event, or a
    non-zero terminal event (a forced stop can kill the front-end before it
    writes a step event). Otherwise the arguments pass through unchanged.
    """
    if read_stop_request(run_dir) is None:
        return failing_step, fail_reason
    if fail is not None or _terminal_exit_nonzero(run_dir / "events.jsonl"):
        return STOPPED_STEP, STOPPED_ERROR
    return failing_step, fail_reason


def analyse(run_dir: Path, workspace: Path, *, translate_root: Path | None = None) -> TriageReport:
    events_path = run_dir / "events.jsonl"

    # Fast path: read the pre-structured failure artifact written by run_build.
    # Avoids re-scanning kas.log on every triage invocation. Falls through to
    # the live-parse path on any parse error or missing file so old run dirs
    # without an error-report.json continue to work unchanged.
    error_report_path = run_dir / _ERROR_REPORT_FILENAME
    if error_report_path.exists():
        try:
            data = json.loads(error_report_path.read_text())
            failing_step: str | None = data["step"]
            kas_log_tail: list[str] = list(data["kas_log_tail"])
            recipe_errors: list[RecipeError] = [
                RecipeError(recipe=e["recipe"], task=e["task"], excerpt=e["excerpt"]) for e in data["recipe_errors"]
            ]
            suggestions: list[str] = list(data["suggestions"])
        except json.JSONDecodeError, KeyError, TypeError:
            pass
        else:
            # Supplement: recipe log data and fail_reason are not stored in
            # error-report.json; derive them the same way the live-parse path
            # does so the two paths produce equivalent output.
            kas_log = run_dir / "kas.log"
            kas_text = kas_log.read_text(errors="replace") if kas_log.is_file() else ""
            fail = last_run_event(events_path, is_build_failure_event)
            fail_reason: str | None = step_fail_text(fail) if fail else None
            failing_step, fail_reason = _apply_stop_rule(run_dir, fail, failing_step, fail_reason)
            recipe_log = _find_recipe_log(kas_log, workspace, text=kas_text, translate_root=translate_root)
            recipe_log_tail = tail_lines(recipe_log, 60, keep_errors=FAILURE_LOG_ERROR_LINES) if recipe_log else []
            # Recompute suggestions over combined text (table order) so the fast
            # path produces the same ordering as the live-parse path.
            suggestions = _match_suggestions("\n".join(kas_log_tail + recipe_log_tail), whole_log=kas_text)
            suggestions = _prepend_recipe_headers(suggestions, recipe_errors)
            override_line = _bitbake_override_summary(events_path)
            if override_line:
                suggestions = [override_line, *suggestions]
            return TriageReport(
                run_dir=run_dir,
                failing_step=failing_step,
                fail_reason=fail_reason,
                kas_log_tail=kas_log_tail,
                recipe_log=recipe_log,
                recipe_log_tail=recipe_log_tail,
                suggestions=suggestions,
                recipe_errors=recipe_errors,
                excluded_post_build_failure=(
                    _excluded_post_build_failure_note(events_path) if failing_step is None else None
                ),
            )

    # Live-parse path: used when error-report.json is absent or unreadable
    # (backward compatible with run dirs produced before this feature).
    kas_log = run_dir / "kas.log"
    # Read kas.log once and thread the text through the three scanners below
    # instead of each re-reading the file.
    kas_text = kas_log.read_text(errors="replace") if kas_log.is_file() else ""

    fail = last_run_event(events_path, is_build_failure_event)
    failing_step = fail.get("step") if fail else None
    fail_reason = step_fail_text(fail) if fail else None
    if fail is None and (run_error := terminal_run_error(events_path)) is not None:
        failing_step, fail_reason = run_error
    failing_step, fail_reason = _apply_stop_rule(run_dir, fail, failing_step, fail_reason)

    kas_log_tail = tail_lines(kas_log, 60, text=kas_text)
    recipe_log = _find_recipe_log(kas_log, workspace, text=kas_text, translate_root=translate_root)
    recipe_log_tail = tail_lines(recipe_log, 60, keep_errors=FAILURE_LOG_ERROR_LINES) if recipe_log else []
    recipe_errors = _scan_recipe_errors(kas_log, text=kas_text)

    suggestions_text = "\n".join(kas_log_tail + recipe_log_tail)
    suggestions = _match_suggestions(suggestions_text, whole_log=kas_text)

    # Prepend the recipe-level failures so they land in the same rendered
    # section as suggestions (cli.py iterates `suggestions` under the
    # "suggestions:" heading).  Rendering as `<recipe> do_<task>: <excerpt>`
    # mirrors the format the task spec calls out.
    suggestions = _prepend_recipe_headers(suggestions, recipe_errors)

    override_line = _bitbake_override_summary(events_path)
    if override_line:
        suggestions = [override_line, *suggestions]

    return TriageReport(
        run_dir=run_dir,
        failing_step=failing_step,
        fail_reason=fail_reason,
        kas_log_tail=kas_log_tail,
        recipe_log=recipe_log,
        recipe_log_tail=recipe_log_tail,
        suggestions=suggestions,
        recipe_errors=recipe_errors,
        excluded_post_build_failure=(_excluded_post_build_failure_note(events_path) if failing_step is None else None),
    )
