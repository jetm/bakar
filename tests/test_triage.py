"""Hermetic unit tests for :mod:`bakar.triage`.

Targets the parse/scan helpers and the :func:`analyse` entrypoint. All
tests run against synthetic files under ``tmp_path`` (via the shared
``fake_run_dir`` fixture) or files built inline; no real run directory
is touched.
"""

from __future__ import annotations

import dataclasses
import json
import os
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from bakar import triage
from bakar.cli import app
from bakar.run_records import last_run_event
from bakar.triage import (
    FAILURE_LOG_TAIL_LINES,
    _match_suggestions,
    _scan_recipe_errors,
    analyse,
    is_build_failure_event,
    read_failure_log,
    tail_lines,
)
from tests.conftest import SAMPLE_EVENTS_JSONL, SAMPLE_KAS_LOG

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner


@pytest.mark.unit
def test_last_event_matching_returns_step_fail(fake_run_dir: Path) -> None:
    events = fake_run_dir / "events.jsonl"

    rec = last_run_event(events, lambda r: r.get("event") == "step_fail")

    assert rec is not None
    assert rec["event"] == "step_fail"
    assert rec["step"] == "kas-build"


@pytest.mark.unit
def test_last_event_matching_returns_none_for_unknown_event(fake_run_dir: Path) -> None:
    events = fake_run_dir / "events.jsonl"

    assert last_run_event(events, lambda r: r.get("event") == "step_does_not_exist") is None


@pytest.mark.unit
def test_tail_returns_last_n_lines(tmp_path: Path) -> None:
    log = tmp_path / "multi.log"
    log.write_text("one\ntwo\nthree\nfour\nfive\n")

    assert tail_lines(log, n=2) == ["four", "five"]


@pytest.mark.unit
def test_tail_returns_all_lines_when_n_exceeds_file(tmp_path: Path) -> None:
    log = tmp_path / "short.log"
    log.write_text("alpha\nbeta\ngamma\n")

    result = tail_lines(log, n=100)

    assert result == ["alpha", "beta", "gamma"]


@pytest.mark.unit
def test_scan_recipe_errors_finds_linux_imx(fake_run_dir: Path) -> None:
    kas_log = fake_run_dir / "kas.log"

    errors = _scan_recipe_errors(kas_log, cap=10)

    assert len(errors) >= 1
    assert any("linux-imx" in e.recipe for e in errors)
    assert all(
        e.task in {"fetch", "compile", "configure", "install", "populate_sysroot", "rootfs", "unpack", "patch"}
        for e in errors
    )


@pytest.mark.unit
def test_scan_recipe_errors_honors_cap(tmp_path: Path) -> None:
    # Build a kas.log with two distinct recipe errors so the cap can
    # demonstrably truncate the result.  Note: triage._scan_recipe_errors
    # checks ``len(out) >= cap`` *after* the append, so cap=0 still yields
    # one entry; cap=1 is the smallest value that exercises a real cap.
    log = tmp_path / "kas.log"
    log.write_text(
        "ERROR: recipe-a-1.0-r0 do_compile: Function failed: do_compile\n"
        "ERROR: recipe-b-2.0-r0 do_fetch: Fetcher failure: foo\n"
    )

    capped = _scan_recipe_errors(log, cap=1)

    assert len(capped) == 1
    assert capped[0].recipe == "recipe-a-1.0-r0"


@pytest.mark.unit
def test_match_suggestions_returns_list_on_plain_text() -> None:
    result = _match_suggestions("nothing interesting here\njust prose\n")

    assert isinstance(result, list)


@pytest.mark.unit
@pytest.mark.parametrize("line", ["HTTP Error 429: Too Many Requests", "API rate limit exceeded for 192.0.2.1"])
def test_rate_limit_suggestion_only_says_to_wait(line: str) -> None:
    """bitbake has no token setting for GitHub, so the hint must not name one."""
    assert _match_suggestions(line) == ["GitHub rate-limit hit. Wait for the limit to reset, then retry."]


@pytest.mark.unit
def test_match_suggestions_does_not_raise_on_fork_race_shape() -> None:
    # Shape adapted from the fork-race signatures; exact content does not
    # matter - the test asserts the helper tolerates the input and returns
    # a list (possibly with one or more hits) without raising.
    fork_race_text = (
        "ERROR: Unable to start bitbake server (None)\n"
        "BBHandledException\n"
        "PermissionError: [Errno 13] Permission denied\n"
    )

    result = _match_suggestions(fork_race_text)

    assert isinstance(result, list)


@pytest.mark.unit
def test_analyse_returns_report_with_failed_step_and_recipe_errors(fake_run_dir: Path, tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    report = analyse(fake_run_dir, workspace)

    assert report.failing_step == "kas-build"
    assert report.recipe_errors, "expected at least one recipe-level failure"
    assert any("linux-imx" in e.recipe for e in report.recipe_errors)


@pytest.mark.unit
def test_analyse_does_not_report_a_successful_build_as_failed_when_capture_times_out(tmp_path: Path) -> None:
    """A step_fail from the post-build graph capture must never read as the build's own failure.

    The capture only runs after a build's own terminal step_ok (kas_build.py's
    `if rc == 0: _capture_dependency_graph(...)`), so a step_fail from
    "graph_capture" or "graph_capture_kas_dump" describes an optional analysis
    artifact that failed - not the build. Before this fix, the LAST step_fail
    in events.jsonl was read unconditionally, so a successful build whose
    capture then timed out was reported here as a failed build.
    """
    run_dir = tmp_path / "build" / "runs" / "20260529-130000"
    run_dir.mkdir(parents=True)
    (run_dir / "events.jsonl").write_text(
        '{"event": "step_start", "step": "kas_build", "ts": "2026-05-29T13:00:00Z"}\n'
        '{"event": "step_ok", "step": "kas_build", "ts": "2026-05-29T13:05:00Z"}\n'
        '{"event": "step_fail", "step": "graph_capture", '
        '"reason": "no exit after 900s", "ts": "2026-05-29T13:20:00Z"}\n'
    )
    (run_dir / "kas.log").write_text("NOTE: Tasks Summary: Attempted 1 tasks, 0 failed.\n")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    report = analyse(run_dir, workspace)

    assert report.failing_step is None
    assert report.fail_reason is None
    # Excluding the capture's step_fail from build-failure attribution is
    # correct, but must not make the failure invisible: "no step_fail events
    # found" would be false of the file this run actually wrote.
    assert report.excluded_post_build_failure == "graph_capture failed: no exit after 900s"


@pytest.mark.unit
def test_analyse_still_reports_a_graph_capture_kas_dump_step_fail_from_target_resolution_correctly(
    tmp_path: Path,
) -> None:
    """Same exclusion for the capture's own kas-dump target resolution, which
    logs under its own distinct step name (not the generic "kas_subcommand"
    bakar dump/lock use) so this exclusion can never suppress either command's
    real failure - see the sibling test below."""
    run_dir = tmp_path / "build" / "runs" / "20260529-140000"
    run_dir.mkdir(parents=True)
    (run_dir / "events.jsonl").write_text(
        '{"event": "step_start", "step": "kas_build", "ts": "2026-05-29T14:00:00Z"}\n'
        '{"event": "step_ok", "step": "kas_build", "ts": "2026-05-29T14:05:00Z"}\n'
        '{"event": "step_fail", "step": "graph_capture_kas_dump", '
        '"reason": "dump timed out after 60s", "ts": "2026-05-29T14:06:00Z"}\n'
    )
    (run_dir / "kas.log").write_text("NOTE: Tasks Summary: Attempted 1 tasks, 0 failed.\n")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    report = analyse(run_dir, workspace)

    assert report.failing_step is None
    assert report.fail_reason is None
    assert report.excluded_post_build_failure == "graph_capture_kas_dump failed: dump timed out after 60s"


@pytest.mark.unit
def test_analyse_no_longer_suppresses_a_genuine_kas_subcommand_failure(tmp_path: Path) -> None:
    """ "kas_subcommand" is the name bakar dump/lock's own run_kas_subcommand
    calls log under (the default `step`); it must NOT be excluded here, or a
    real dump/lock failure would read as no failure at all - the exact defect
    the shared name used to create before the capture got its own distinct
    step name."""
    run_dir = tmp_path / "build" / "runs" / "20260529-150000"
    run_dir.mkdir(parents=True)
    (run_dir / "events.jsonl").write_text(
        '{"event": "step_start", "step": "kas_subcommand", "ts": "2026-05-29T15:00:00Z"}\n'
        '{"event": "step_fail", "step": "kas_subcommand", '
        '"reason": "kas not found", "ts": "2026-05-29T15:00:01Z"}\n'
    )
    (run_dir / "kas.log").write_text("")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    report = analyse(run_dir, workspace)

    assert report.failing_step == "kas_subcommand"
    assert report.fail_reason == "kas not found"
    assert report.excluded_post_build_failure is None


@pytest.mark.unit
def test_analyse_excluded_post_build_failure_is_none_when_the_build_genuinely_never_failed(
    tmp_path: Path,
) -> None:
    """A clean run with no step_fail at all must not fabricate a note - the
    field distinguishes "excluded" from "there was nothing to exclude"."""
    run_dir = tmp_path / "build" / "runs" / "20260529-150000"
    run_dir.mkdir(parents=True)
    (run_dir / "events.jsonl").write_text(
        '{"event": "step_start", "step": "kas_build", "ts": "2026-05-29T15:00:00Z"}\n'
        '{"event": "step_ok", "step": "kas_build", "ts": "2026-05-29T15:05:00Z"}\n'
    )
    (run_dir / "kas.log").write_text("NOTE: Tasks Summary: Attempted 1 tasks, 0 failed.\n")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    report = analyse(run_dir, workspace)

    assert report.failing_step is None
    assert report.excluded_post_build_failure is None


@pytest.mark.unit
def test_is_build_failure_event_does_not_raise_on_a_non_hashable_step_value() -> None:
    """``iter_run_events`` guarantees a parsed JSON object, not that ``step``
    is a string - a partial write mid-build could leave anything there. A
    list/dict ``step`` must not crash the frozenset membership test; the
    ambiguous record is treated as a build failure rather than silently
    excluded, matching this function's fail-toward-visibility posture."""
    assert is_build_failure_event({"event": "step_fail", "step": ["kas_build", "graph_capture"]}) is True
    assert is_build_failure_event({"event": "step_fail", "step": {"nested": "value"}}) is True


# ---------------------------------------------------------------------------
# Fast-path tests: analyse reads error-report.json when present
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_analyse_fast_path_uses_json_not_kas_log(tmp_path: Path) -> None:
    """Fast path sources recipe errors from the JSON file, not from kas.log.

    The JSON carries a recipe that does NOT appear in kas.log, and kas.log
    carries a recipe that does NOT appear in the JSON. The report must contain
    the JSON recipe only, proving the fast path was taken.
    """
    run = tmp_path / "run"
    run.mkdir()

    # kas.log has 'kas-log-only-recipe'; JSON has 'json-only-recipe'.
    (run / "kas.log").write_text("ERROR: kas-log-only-recipe-1.0-r0 do_compile: Function failed\n")
    (run / "events.jsonl").write_text('{"event": "step_fail", "step": "kas_build", "ts": "2026-06-01T10:00:00Z"}\n')
    error_report = {
        "step": "kas_build",
        "machine": "imx8mm-var-som",
        "distro": "fslc-framebuffer",
        "bsp_family": "nxp",
        "exit_code": 1,
        "kas_log_tail": ["some tail line"],
        "recipe_errors": [{"recipe": "json-only-recipe-2.0-r0", "task": "fetch", "excerpt": "Fetch failure"}],
        "suggestions": ["Fetch failure: retry, or add a PREMIRROR for the recipe's upstream URL."],
    }

    (run / "error-report.json").write_text(json.dumps(error_report))

    report = analyse(run, tmp_path)

    assert len(report.recipe_errors) == 1
    assert report.recipe_errors[0].recipe == "json-only-recipe-2.0-r0"
    # kas-log-only-recipe must NOT appear (it came from kas.log, not the JSON)
    assert not any("kas-log-only-recipe" in e.recipe for e in report.recipe_errors)


@pytest.mark.unit
def test_analyse_fast_path_returns_correct_fields(tmp_path: Path) -> None:
    """Fast-path TriageReport carries all expected field values from the JSON."""
    run = tmp_path / "run"
    run.mkdir()
    (run / "kas.log").write_text("")
    (run / "events.jsonl").write_text("")
    error_report = {
        "step": "kas_build",
        "machine": "imx8mm",
        "distro": "fslc-framebuffer",
        "bsp_family": "nxp",
        "exit_code": 2,
        # Include an OOM trigger so _match_suggestions fires from the kas_log_tail text.
        "kas_log_tail": ["line1", "No space left on device"],
        "recipe_errors": [{"recipe": "gstreamer1.0-1.0-r0", "task": "configure", "excerpt": "cmake error"}],
        "suggestions": ["stored suggestion - not used by fast path after ordering fix"],
    }

    (run / "error-report.json").write_text(json.dumps(error_report))

    report = analyse(run, tmp_path)

    assert report.failing_step == "kas_build"
    assert report.kas_log_tail == ["line1", "No space left on device"]
    assert report.recipe_errors[0].task == "configure"
    assert report.recipe_errors[0].excerpt == "cmake error"
    # recipe-level header is prepended to suggestions
    assert any("recipe-level failures" in s for s in report.suggestions)
    assert any("gstreamer1.0-1.0-r0 do_configure:" in s for s in report.suggestions)
    # Suggestions are now recomputed from the kas_log_tail text (not the stored list).
    assert any("Disk full" in s for s in report.suggestions)


@pytest.mark.unit
def test_analyse_falls_back_when_json_absent(fake_run_dir: Path, tmp_path: Path) -> None:
    """Live-parse path is used when error-report.json does not exist."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    assert not (fake_run_dir / "error-report.json").exists()

    report = analyse(fake_run_dir, workspace)

    assert report.failing_step == "kas-build"
    assert any("linux-imx" in e.recipe for e in report.recipe_errors)


@pytest.mark.unit
def test_analyse_falls_back_on_corrupt_json(tmp_path: Path) -> None:
    """Corrupted error-report.json falls through to the live-parse path."""
    run = tmp_path / "run"
    run.mkdir()
    (run / "events.jsonl").write_text('{"event": "step_fail", "step": "kas_build", "ts": "2026-06-01T10:00:00Z"}\n')
    (run / "kas.log").write_text("ERROR: fallback-recipe-1.0-r0 do_compile: some error\n")
    # Write invalid JSON so the fast path must fall through.
    (run / "error-report.json").write_text("{not valid json}")

    report = analyse(run, tmp_path)

    # Must have fallen back to live parse and found the kas.log recipe.
    assert any("fallback-recipe" in e.recipe for e in report.recipe_errors)


@pytest.mark.unit
def test_analyse_falls_back_on_missing_json_key(tmp_path: Path) -> None:
    """JSON missing a required key falls through to the live-parse path."""

    run = tmp_path / "run"
    run.mkdir()
    (run / "events.jsonl").write_text('{"event": "step_fail", "step": "kas_build", "ts": "2026-06-01T10:00:00Z"}\n')
    (run / "kas.log").write_text("ERROR: fallback-recipe-2.0-r0 do_fetch: Fetcher failure: bad url\n")
    # Missing 'recipe_errors' key - must fall through.
    (run / "error-report.json").write_text(json.dumps({"step": "kas_build"}))

    report = analyse(run, tmp_path)

    assert any("fallback-recipe-2" in e.recipe for e in report.recipe_errors)


# ---------------------------------------------------------------------------
# CliRunner tests: structured-failure-first triage, kas.log fallback, and
# run-dir selection under preset fan-out. These exercise the bakar triage
# command end to end (mirroring tests/test_cli_triage.py's CliRunner style)
# against synthetic run dirs and a bitbake-events.json artifact.
# ---------------------------------------------------------------------------


def _bbsetup_workspace(tmp_path: Path) -> Path:
    """Workspace with a ``.bakar.toml`` marker so ``_workspace_from_cwd`` finds it."""
    (tmp_path / ".bakar.toml").write_text("")
    return tmp_path


def _write_structured_run(
    workspace: Path,
    *,
    ts: str,
    failures: list[dict],
    family: str = "nxp",
    preset_subdir: str | None = None,
) -> Path:
    """Create a run dir holding a ``bitbake-events.json`` with the given failures.

    ``preset_subdir`` places the run under ``<ws>/build/<subdir>/build/runs/<ts>``
    (the preset fan-out layout ``_resolve_triage_dirs`` discovers and that
    ``--release`` matches against); otherwise it lands under
    ``<ws>/<family>/build/runs/<ts>``.
    """
    if preset_subdir is not None:
        run = workspace / "build" / preset_subdir / "build" / "runs" / ts
    else:
        run = workspace / family / "build" / "runs" / ts
    run.mkdir(parents=True)
    artifact = {
        "schema_version": 1,
        "build": {"outcome": "failed", "run_id": ts},
        "tasks": [],
        "setscene": {},
        "failures": failures,
    }
    (run / "bitbake-events.json").write_text(json.dumps(artifact))
    return run


@pytest.mark.unit
def test_triage_structured_failure_prints_recipe_task_and_logfile_excerpt(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run dir with bitbake-events.json names the failing recipe/task and
    prints the translated host logfile excerpt without scraping kas.log."""
    workspace = _bbsetup_workspace(tmp_path)

    # The logfile is a /work/... container path. report_root for a standard
    # nxp workspace is the workspace itself, so /work/<rest> translates to
    # <workspace>/<rest>. Create that host file so the excerpt prints.
    host_logfile = workspace / "tmp" / "work" / "linux-imx" / "temp" / "log.do_compile.12345"
    host_logfile.parent.mkdir(parents=True)
    host_logfile.write_text("configure: error: missing toolchain\nmake[1]: *** [all] Error 2\n")

    run = _write_structured_run(
        workspace,
        ts="20260601-120000",
        failures=[
            {
                "recipe": "linux-imx-6.6.52-r0",
                "task": "do_compile",
                "logfile": "/work/tmp/work/linux-imx/temp/log.do_compile.12345",
                "errprinted": True,
            }
        ],
    )
    # A kas.log carrying a *different* recipe proves the structured path was
    # taken rather than the kas.log regex fallback.
    (run / "kas.log").write_text("ERROR: kas-log-only-recipe-1.0-r0 do_fetch: should not appear\n")

    monkeypatch.chdir(workspace)
    result = runner.invoke(app, ["triage"])

    assert result.exit_code == 0, result.output
    assert "linux-imx-6.6.52-r0" in result.output
    assert "do_compile" in result.output
    assert "configure: error: missing toolchain" in result.output
    # The kas.log fallback recipe must NOT appear: structured path wins.
    assert "kas-log-only-recipe" not in result.output


@pytest.mark.unit
def test_triage_structured_logfile_outside_workspace_not_read(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crafted bitbake-events.json whose logfile resolves outside the
    workspace must not be read - triage skips it instead of leaking the file."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / ".bakar.toml").write_text("")
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP-SECRET-CONTENTS\n")

    _write_structured_run(
        workspace,
        ts="20260601-120000",
        failures=[
            {
                "recipe": "evil-1.0-r0",
                "task": "do_compile",
                "logfile": str(secret),
                "errprinted": True,
            }
        ],
    )

    monkeypatch.chdir(workspace)
    result = runner.invoke(app, ["triage"])

    assert result.exit_code == 0, result.output
    # The recipe/task still print (they are not file reads)...
    assert "evil-1.0-r0" in result.output
    # ...but the out-of-workspace file is never read.
    assert "TOP-SECRET-CONTENTS" not in result.output
    assert "outside workspace" in result.output


@pytest.mark.unit
def test_triage_falls_back_to_kas_log_without_artifact(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run dir with only kas.log (no bitbake-events.json) triages via the
    kas.log fallback, exits 0, and does not crash."""
    workspace = _bbsetup_workspace(tmp_path)
    run = workspace / "nxp" / "build" / "runs" / "20260601-120000"
    run.mkdir(parents=True)
    (run / "events.jsonl").write_text(SAMPLE_EVENTS_JSONL)
    (run / "kas.log").write_text(SAMPLE_KAS_LOG)
    assert not (run / "bitbake-events.json").exists()

    monkeypatch.chdir(workspace)
    result = runner.invoke(app, ["triage"])

    assert result.exit_code == 0, result.output
    # Fallback path surfaces the kas.log recipe via the regex analysis.
    assert "linux-imx" in result.output


@pytest.mark.unit
def test_triage_default_selects_most_recent_failing_run(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two preset fan-out run dirs both record failures; the default selects
    the most-recent one."""
    workspace = _bbsetup_workspace(tmp_path)
    _write_structured_run(
        workspace,
        ts="20260101-000000",
        preset_subdir="fslc-imx95-6.6",
        failures=[{"recipe": "older-recipe-1.0-r0", "task": "do_fetch"}],
    )
    _write_structured_run(
        workspace,
        ts="20260601-000000",
        preset_subdir="fslc-imx95-6.12",
        failures=[{"recipe": "newer-recipe-2.0-r0", "task": "do_compile"}],
    )

    monkeypatch.chdir(workspace)
    result = runner.invoke(app, ["triage"])

    assert result.exit_code == 0, result.output
    assert "20260601-000000" in result.output
    assert "newer-recipe-2.0-r0" in result.output
    assert "older-recipe-1.0-r0" not in result.output


@pytest.mark.unit
def test_triage_release_selector_overrides_default(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--release`` overrides the most-recent-failing default by matching the
    release substring in the preset build subdir name."""
    workspace = _bbsetup_workspace(tmp_path)
    _write_structured_run(
        workspace,
        ts="20260101-000000",
        preset_subdir="fslc-imx95-6.6",
        failures=[{"recipe": "release-66-recipe-1.0-r0", "task": "do_fetch"}],
    )
    _write_structured_run(
        workspace,
        ts="20260601-000000",
        preset_subdir="fslc-imx95-6.12",
        failures=[{"recipe": "release-612-recipe-2.0-r0", "task": "do_compile"}],
    )

    monkeypatch.chdir(workspace)
    result = runner.invoke(app, ["triage", "--release", "6.6"])

    assert result.exit_code == 0, result.output
    # --release 6.6 forces the older run dir despite the newer one being default.
    assert "20260101-000000" in result.output
    assert "release-66-recipe-1.0-r0" in result.output
    assert "release-612-recipe-2.0-r0" not in result.output


def _write_lines(path: Path, count: int = 100) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(f"line {i}" for i in range(count)) + "\n")


@pytest.mark.unit
@pytest.mark.parametrize("value", [None, "", 123, ["a"]])
def test_read_failure_log_non_string_is_none(tmp_path: Path, value: object) -> None:
    result = read_failure_log(value, tmp_path / "ws")

    assert result.state == "none"
    assert result.path is None
    assert result.tail == []
    assert result.suggestions == []


@pytest.mark.unit
def test_read_failure_log_translates_container_path_and_tails(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    _write_lines(workspace / "build/tmp/x/log.do_compile.1")

    result = read_failure_log("/work/build/tmp/x/log.do_compile.1", workspace)

    assert FAILURE_LOG_TAIL_LINES == 60
    assert result.state == "read"
    assert result.path == workspace / "build/tmp/x/log.do_compile.1"
    assert result.tail == [f"line {i}" for i in range(40, 100)]


@pytest.mark.unit
def test_read_failure_log_host_path_under_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    log = workspace / "build/log.txt"
    _write_lines(log)

    result = read_failure_log(str(log), workspace)

    assert result.state == "read"
    assert result.tail == [f"line {i}" for i in range(40, 100)]


@pytest.mark.unit
def test_read_failure_log_outside_workspace_is_not_opened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "other" / "x.log"
    outside.parent.mkdir()
    outside.write_text("No space left on device\n")

    def _boom(*args: Any, **kwargs: Any) -> list[str]:
        raise AssertionError("outside file must not be read")

    monkeypatch.setattr("bakar.triage.tail_lines", _boom)

    result = read_failure_log(str(outside), workspace)

    assert result.state == "outside"
    assert result.tail == []
    assert result.suggestions == []


@pytest.mark.unit
def test_read_failure_log_symlink_out_of_workspace_is_outside(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "other" / "x.log"
    outside.parent.mkdir()
    outside.write_text("No space left on device\n")
    link = workspace / "link.log"
    link.symlink_to(outside)

    result = read_failure_log(str(link), workspace)

    assert result.state == "outside"
    assert result.tail == []


@pytest.mark.unit
def test_read_failure_log_single_workspace_root(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    inside = workspace / "x.log"
    inside.write_text("hello\n")
    beside = sibling / "y.log"
    beside.write_text("hello\n")
    (workspace / "escape.log").symlink_to(beside)

    assert read_failure_log(str(inside), workspace).state == "read"
    assert read_failure_log(str(beside), workspace).state == "outside"
    assert read_failure_log(str(workspace / "escape.log"), workspace).state == "outside"


@pytest.mark.unit
def test_read_failure_log_missing_directory_and_empty_are_unreadable(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    (workspace / "adir").mkdir(parents=True)
    empty = workspace / "empty.log"
    empty.write_text("")

    for target in (workspace / "missing.log", workspace / "adir", empty):
        result = read_failure_log(str(target), workspace)

        assert result.state == "unreadable"
        assert result.path == target
        assert result.tail == []


@pytest.mark.unit
@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_read_failure_log_mode_zero_file_is_unreadable(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    log = workspace / "locked.log"
    _write_lines(log, 5)
    log.chmod(0o000)
    try:
        result = read_failure_log(str(log), workspace)
    finally:
        log.chmod(0o644)

    assert result.state == "unreadable"
    assert result.tail == []


@pytest.mark.unit
def test_read_failure_log_suggestions_follow_tail(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    full = workspace / "full.log"
    full.parent.mkdir(parents=True)
    full.write_text("compiling\nNo space left on device\n")
    plain = workspace / "plain.log"
    plain.write_text("compiling\nall fine\n")

    assert any("Disk full" in s for s in read_failure_log(str(full), workspace).suggestions)
    assert read_failure_log(str(plain), workspace).suggestions == []


@pytest.mark.unit
def test_read_failure_log_result_is_frozen(tmp_path: Path) -> None:
    result = read_failure_log(None, tmp_path)

    with pytest.raises(dataclasses.FrozenInstanceError):
        # Negative test: assigning to a read-only attribute is the assertion.
        result.state = "read"  # ty: ignore[invalid-assignment]


_BACKWARDS = (
    "linux-raspberrypi-1_6.12.93+git-r0 do_packagedata_setscene: QA Issue: Package version for package "
    "kernel-image went backwards which would break package feeds (from 0:6.12.93+2-r0 to 0:6.12.93+1-r0) "
    "[version-going-backwards]"
)


@pytest.mark.parametrize("report", [False, True])
@pytest.mark.parametrize(("level", "hinted"), [("ERROR", True), ("WARNING", False)])
def test_a_version_that_went_backwards_is_explained_from_the_whole_log(
    tmp_path: Path, report: bool, level: str, hinted: bool
) -> None:
    """bitbake reports it once and fails hours later, far below the line."""
    run_dir = tmp_path / "build" / "runs" / "20261224-000000-1"
    run_dir.mkdir(parents=True)
    # A retry got past the network error, so no other hint may come back from up there.
    head = [f"{level}: {_BACKWARDS}", "WARNING: Connection timed out"]
    rest = [f"NOTE: recipe r{i}: task do_compile: Succeeded" for i in range(300)]
    (run_dir / "kas.log").write_text("\n".join([*head, *rest]) + "\n")
    (run_dir / "events.jsonl").write_text("")
    if report:
        triage.write_error_report(run_dir, SimpleNamespace(machine="m", distro="d", bsp_family="generic"), 1)
        assert (
            any("buildhistory" in s for s in json.loads((run_dir / "error-report.json").read_text())["suggestions"])
            is hinted
        )
    suggestions = triage.analyse(run_dir, tmp_path).suggestions
    assert sum("buildhistory" in s for s in suggestions) == int(hinted)
    assert not any("Network failure" in s for s in suggestions)


def test_a_version_that_went_backwards_is_explained_from_the_log_of_its_task(tmp_path: Path) -> None:
    """When the real task runs the check, bitbake records its failure and triage reads that log only."""
    log = tmp_path / "log.do_packagedata.1"
    log.write_text(
        "ERROR: QA Issue: Package version for package demo went backwards which would break package feeds "
        "(from 0:2.0-r0 to 0:1.0-r0) [version-going-backwards]\nERROR: Fatal QA errors were found, failing task.\n"
    )
    [hint] = triage.read_failure_log(str(log), tmp_path).suggestions
    # The failed task recorded the lower version, so a second build passes without a newer version.
    assert "build again" in hint
    assert "a second run that passes does not make their versions newer" in hint


@pytest.mark.unit
def test_mutation_gap_triage_report_is_frozen(tmp_path: Path) -> None:
    report = analyse(tmp_path, tmp_path)
    # A variable name: a direct assignment is a type error, a literal one trips ruff B010.
    attribute = "failing_step"

    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(report, attribute, "other")


@pytest.mark.unit
def test_mutation_gap_repeated_recipe_error_is_listed_once(tmp_path: Path) -> None:
    log = tmp_path / "kas.log"
    log.write_text("ERROR: foo-1.0-r0 do_compile: first\nERROR: foo-1.0-r0 do_compile: second\n")

    assert [e.excerpt for e in _scan_recipe_errors(log)] == ["first"]


@pytest.mark.unit
def test_mutation_gap_recipe_excerpt_of_120_chars_is_not_truncated(tmp_path: Path) -> None:
    log = tmp_path / "kas.log"
    log.write_text(f"ERROR: foo-1.0-r0 do_compile: {'x' * 120}\n")

    assert _scan_recipe_errors(log)[0].excerpt == "x" * 120


@pytest.mark.unit
def test_mutation_gap_failure_log_keeps_ten_early_errors(tmp_path: Path) -> None:
    errors = [f"error: distinct failure {chr(ord('a') + i)}" for i in range(12)]
    cleanup = [f"cleanup step {i}" for i in range(100)]
    log = tmp_path / "log.do_compile"
    log.write_text("\n".join(errors + cleanup) + "\n")

    result = read_failure_log(str(log), tmp_path)

    assert [line for line in result.tail if line.startswith("error:")] == errors[-10:]


@pytest.mark.unit
def test_mutation_gap_error_report_is_indented_by_two(tmp_path: Path) -> None:
    triage.write_error_report(tmp_path, SimpleNamespace(machine="m", distro="d", bsp_family="generic"), 1)

    assert (tmp_path / "error-report.json").read_text().startswith('{\n  "step": ')
