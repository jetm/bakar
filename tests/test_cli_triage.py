"""Tests for the ``bakar triage`` command.

These are Category A CliRunner tests for ``bakar.commands.triage``. The
workspace layout mirrors what the production code expects:
``candidate_runs_dirs`` / ``_find_run`` walk ``<workspace>/{nxp,ti}/build/runs/``
among other roots, not ``<workspace>/build/runs/`` directly. The shared ``fake_run_dir``
fixture writes under ``<tmp>/build/runs/<ts>/`` so this file builds its
own run dirs under ``<workspace>/nxp/build/runs/`` to match the discovery
rules. ``SAMPLE_EVENTS_JSONL`` and ``SAMPLE_KAS_LOG`` from conftest are
reused verbatim so the failing-step / recipe-log assertions stay in sync
with the rest of the suite.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from bakar import build_layout
from bakar.bsp_detect import LayerRepo
from bakar.cli import app
from bakar.user_config import UserConfig
from tests.conftest import SAMPLE_EVENTS_JSONL, SAMPLE_KAS_LOG

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner as _CliRunner

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point HOME at an empty dir so the CLI callback never reads the real ``~/.config/bakar``."""
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))


# Events file with only step_start/step_end (no step_fail). analyse() must
# leave ``failing_step=None`` so the command renders the "no step_fail
# events found" branch and exits 0.
CLEAN_EVENTS_JSONL = (
    '{"event": "step_start", "step": "kas-build", "ts": "2026-05-29T12:00:00Z"}\n'
    '{"event": "step_end", "step": "kas-build", "ts": "2026-05-29T12:05:00Z"}\n'
)


def _make_workspace(tmp_path: Path) -> Path:
    """Workspace with a ``.bakar.toml`` marker so ``_workspace_from_cwd`` picks it up."""
    (tmp_path / ".bakar.toml").write_text("")
    return tmp_path


def _make_run(workspace: Path, ts: str, events: str, kas_log: str) -> Path:
    """Build a run dir under ``<workspace>/nxp/build/runs/<ts>/`` (a layout ``candidate_runs_dirs`` walks)."""
    run = workspace / "nxp" / "build" / "runs" / ts
    run.mkdir(parents=True)
    (run / "events.jsonl").write_text(events)
    (run / "kas.log").write_text(kas_log)
    return run


def test_triage_failing_run_surfaces_step_name(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run dir with a ``step_fail`` event must surface that step name in the output."""
    workspace = _make_workspace(tmp_path)
    _make_run(workspace, "20260529-120000", SAMPLE_EVENTS_JSONL, SAMPLE_KAS_LOG)
    monkeypatch.chdir(workspace)

    result = runner.invoke(app, ["triage"])

    assert result.exit_code == 0, result.output
    # "kas-build" is the step name from SAMPLE_EVENTS_JSONL's step_fail.
    assert "kas-build" in result.output


def test_triage_recipe_error_mentions_recipe_name(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The recipe-level ``ERROR: ... do_compile`` line must surface the recipe (linux-imx)."""
    workspace = _make_workspace(tmp_path)
    _make_run(workspace, "20260529-120000", SAMPLE_EVENTS_JSONL, SAMPLE_KAS_LOG)
    monkeypatch.chdir(workspace)

    result = runner.invoke(app, ["triage"])

    assert result.exit_code == 0, result.output
    assert "linux-imx" in result.output


def test_triage_clean_run_reports_no_step_fail(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run with no ``step_fail`` events exits 0 and prints the no-failures message."""
    workspace = _make_workspace(tmp_path)
    _make_run(workspace, "20260529-120000", CLEAN_EVENTS_JSONL, "NOTE: clean run, no errors\n")
    monkeypatch.chdir(workspace)

    result = runner.invoke(app, ["triage"])

    assert result.exit_code == 0, result.output
    assert "no step_fail events found" in result.output


def test_triage_reports_a_hung_post_build_capture_distinctly_from_a_clean_run(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run whose build succeeded and whose post-build graph capture then
    hung must NOT render the same "no step_fail events found" message a
    genuinely clean run gets - that line is false of a file that plainly
    contains one, and it would hide the hang from the operator."""
    workspace = _make_workspace(tmp_path)
    events = (
        '{"event": "step_start", "step": "kas_build", "ts": "2026-05-29T13:00:00Z"}\n'
        '{"event": "step_ok", "step": "kas_build", "ts": "2026-05-29T13:05:00Z"}\n'
        '{"event": "step_fail", "step": "graph_capture", '
        '"reason": "no exit after 900s", "ts": "2026-05-29T13:20:00Z"}\n'
    )
    _make_run(workspace, "20260529-130000", events, "NOTE: Tasks Summary: Attempted 1 tasks, 0 failed.\n")
    monkeypatch.chdir(workspace)

    result = runner.invoke(app, ["triage"])

    assert result.exit_code == 0, result.output
    assert "no step_fail events found" not in result.output
    assert "graph_capture" in result.output
    assert "no exit after 900s" in result.output


def test_triage_explicit_run_id_selects_named_run(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two run dirs side by side; an explicit older run id must select that run, not the newer auto-pick."""
    workspace = _make_workspace(tmp_path)
    older = "20260101-000000"
    newer = "20260601-000000"
    # Newer run carries a step_fail; older run is clean. Asking for the
    # older id by name must select the clean run (no failing step in
    # output) rather than the newer auto-selected failing run.
    _make_run(workspace, older, CLEAN_EVENTS_JSONL, "NOTE: older run, clean\n")
    _make_run(workspace, newer, SAMPLE_EVENTS_JSONL, SAMPLE_KAS_LOG)
    monkeypatch.chdir(workspace)

    result = runner.invoke(app, ["triage", older])

    assert result.exit_code == 0, result.output
    assert older in result.output
    # The clean run has no step_fail; the success branch must fire.
    assert "no step_fail events found" in result.output


def test_triage_no_runs_directory_exits_nonzero(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A workspace with no ``build/runs/`` at all must exit non-zero with a helpful message."""
    workspace = _make_workspace(tmp_path)
    monkeypatch.chdir(workspace)

    result = runner.invoke(app, ["triage"])

    assert result.exit_code != 0
    assert "No runs found" in result.output


def test_triage_explicit_unknown_run_id_exits_nonzero(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit run id that does not match any run dir must exit non-zero."""
    workspace = _make_workspace(tmp_path)
    _make_run(workspace, "20260529-120000", SAMPLE_EVENTS_JSONL, SAMPLE_KAS_LOG)
    monkeypatch.chdir(workspace)

    result = runner.invoke(app, ["triage", "99990101-000000"])

    assert result.exit_code != 0
    assert "99990101-000000" in result.output


# ---------------------------------------------------------------------------
# --json flag tests
# ---------------------------------------------------------------------------


def _parse_json_output(output: str) -> dict:
    """Extract the JSON object from triage output.

    ``bakar triage`` always emits a ``:: triage <run_id>`` header line via
    Rich before the JSON payload. Strip everything up to the first ``{``.
    """
    import json

    json_start = output.index("{")
    return json.loads(output[json_start:])


def test_triage_json_unstructured_failing_run(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--json`` on an unstructured failing run emits valid JSON with the failing step."""
    workspace = _make_workspace(tmp_path)
    _make_run(workspace, "20260529-120000", SAMPLE_EVENTS_JSONL, SAMPLE_KAS_LOG)
    monkeypatch.chdir(workspace)

    result = runner.invoke(app, ["triage", "--json"])

    assert result.exit_code == 0, result.output
    doc = _parse_json_output(result.output)
    assert doc["version"] == 1
    assert doc["run_id"] == "20260529-120000"
    assert doc["failing_step"] is not None
    assert "suggestions" in doc


def test_triage_json_unstructured_clean_run(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--json`` on an unstructured clean run emits JSON with ``failing_step`` null."""
    workspace = _make_workspace(tmp_path)
    _make_run(workspace, "20260529-120000", CLEAN_EVENTS_JSONL, "NOTE: clean run\n")
    monkeypatch.chdir(workspace)

    result = runner.invoke(app, ["triage", "--json"])

    assert result.exit_code == 0, result.output
    doc = _parse_json_output(result.output)
    assert doc["version"] == 1
    assert doc["failing_step"] is None
    assert doc["fail_reason"] is None
    assert doc["suggestions"] == []


def test_triage_json_structured_failing_run(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--json`` on a run with ``bitbake-events.json`` emits the structured fields."""
    import json

    workspace = _make_workspace(tmp_path)
    run = _make_run(workspace, "20260529-120000", SAMPLE_EVENTS_JSONL, SAMPLE_KAS_LOG)
    (run / "bitbake-events.json").write_text(
        json.dumps(
            {
                "failures": [
                    {
                        "recipe": "linux-imx",
                        "task": "do_compile",
                        "logfile": "/work/build/tmp/log/linux-imx.log",
                        "errprinted": True,
                    }
                ]
            }
        )
    )
    monkeypatch.chdir(workspace)

    result = runner.invoke(app, ["triage", "--json"])

    assert result.exit_code == 0, result.output
    doc = _parse_json_output(result.output)
    assert doc["version"] == 1
    assert doc["run_id"] == "20260529-120000"
    assert doc["failing_step"] == "linux-imx:do_compile"
    assert doc["fail_reason"] is None
    assert doc["recipe_log"] == str(workspace) + "/build/tmp/log/linux-imx.log"
    assert doc["recipe_log_tail"] == []
    assert doc["recipe_log_note"] == "logfile unreadable on host"
    assert doc["suggestions"] == []


def test_triage_json_structured_clean_run(runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``--json`` with an empty ``failures[]`` in bitbake-events.json returns all nulls."""
    import json

    workspace = _make_workspace(tmp_path)
    run = _make_run(workspace, "20260529-120000", CLEAN_EVENTS_JSONL, "NOTE: clean\n")
    (run / "bitbake-events.json").write_text(json.dumps({"failures": []}))
    monkeypatch.chdir(workspace)

    result = runner.invoke(app, ["triage", "--json"])

    assert result.exit_code == 0, result.output
    doc = _parse_json_output(result.output)
    assert doc["version"] == 1
    assert doc["failing_step"] is None
    assert doc["fail_reason"] is None
    assert doc["recipe_log"] is None
    assert doc["suggestions"] == []


def test_triage_json_short_flag(runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``-j`` is accepted as an alias for ``--json``."""
    workspace = _make_workspace(tmp_path)
    _make_run(workspace, "20260529-120000", CLEAN_EVENTS_JSONL, "NOTE: clean\n")
    monkeypatch.chdir(workspace)

    result = runner.invoke(app, ["triage", "-j"])

    assert result.exit_code == 0, result.output
    doc = _parse_json_output(result.output)
    assert doc["version"] == 1


# ---------------------------------------------------------------------------
# Run selection: --preset / --run / --kas-yaml
# ---------------------------------------------------------------------------


def _make_fanout_run(workspace: Path, subdir: str, ts: str, events: str, kas_log: str) -> Path:
    """Build a preset fan-out run dir under ``<ws>/build/<subdir>/build/runs/<ts>/``."""
    run = workspace / "build" / subdir / "build" / "runs" / ts
    run.mkdir(parents=True)
    (run / "events.jsonl").write_text(events)
    (run / "kas.log").write_text(kas_log)
    return run


def _two_preset_workspace(tmp_path: Path) -> tuple[Path, str, str]:
    """Workspace whose default pick (newest failing run) is NOT the clean run.

    ``alpha`` holds the newer failing run, so a selector that is ignored lands on
    it; ``beta`` holds the older clean run that ``--preset beta`` / ``--run`` must reach.
    """
    workspace = _make_workspace(tmp_path)
    beta_ts = "20260101-000000"
    alpha_ts = "20260601-000000"
    _make_fanout_run(workspace, "distro-alpha-1.0", alpha_ts, SAMPLE_EVENTS_JSONL, SAMPLE_KAS_LOG)
    _make_fanout_run(workspace, "distro-beta-2.0", beta_ts, CLEAN_EVENTS_JSONL, "NOTE: beta run, clean\n")
    return workspace, alpha_ts, beta_ts


def test_triage_default_picks_the_newest_failing_fanout_run(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Baseline for the selector tests: with no selector the failing alpha run wins."""
    workspace, alpha_ts, beta_ts = _two_preset_workspace(tmp_path)
    monkeypatch.chdir(workspace)

    result = runner.invoke(app, ["triage"])

    assert result.exit_code == 0, result.output
    assert f"triage {alpha_ts}" in result.output
    assert beta_ts not in result.output


def test_triage_preset_selects_the_matching_fanout_dir(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--preset beta`` must pick the older clean beta run over the default failing alpha run."""
    workspace, alpha_ts, beta_ts = _two_preset_workspace(tmp_path)
    monkeypatch.chdir(workspace)

    result = runner.invoke(app, ["triage", "--preset", "beta"])

    assert result.exit_code == 0, result.output
    assert f"triage {beta_ts}" in result.output
    assert alpha_ts not in result.output
    assert "no step_fail events found" in result.output


def test_triage_run_option_selects_the_named_fanout_run(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--run <id>`` must pick the older clean run, not the default failing one."""
    workspace, alpha_ts, beta_ts = _two_preset_workspace(tmp_path)
    monkeypatch.chdir(workspace)

    result = runner.invoke(app, ["triage", "--run", beta_ts])

    assert result.exit_code == 0, result.output
    assert f"triage {beta_ts}" in result.output
    assert alpha_ts not in result.output
    assert "no step_fail events found" in result.output


def _run_error_event(exit_code: int) -> str:
    return (
        '{"event": "run_error", "error": "refused before kas", '
        f'"error_type": "RuntimeError", "exit_code": {exit_code}}}\n'
    )


def test_triage_default_selects_a_run_that_ended_on_an_exception(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A newer run holding only a non-zero ``run_error`` is a failed run, so it wins over an older ``step_fail``."""
    workspace = _make_workspace(tmp_path)
    older, newer = "20260101-000000", "20260601-000000"
    _make_run(workspace, older, SAMPLE_EVENTS_JSONL, SAMPLE_KAS_LOG)
    _make_run(workspace, newer, _run_error_event(1), "")
    monkeypatch.chdir(workspace)

    result = runner.invoke(app, ["triage"])

    assert result.exit_code == 0, result.output
    assert f"triage {newer}" in result.output
    assert "step RuntimeError failed: refused before kas" in result.output


def test_triage_default_skips_a_run_error_with_a_clean_exit_code(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``run_error`` with exit code 0 is not a failure, so the older failing run is reported."""
    workspace = _make_workspace(tmp_path)
    older, newer = "20260101-000000", "20260601-000000"
    _make_run(workspace, older, SAMPLE_EVENTS_JSONL, SAMPLE_KAS_LOG)
    _make_run(workspace, newer, _run_error_event(0), "")
    monkeypatch.chdir(workspace)

    result = runner.invoke(app, ["triage"])

    assert result.exit_code == 0, result.output
    assert f"triage {older}" in result.output
    assert newer not in result.output


def test_triage_run_option_still_overrides_a_run_that_ended_on_an_exception(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--run <older id>`` reports the older run even though the newer one ended on an exception."""
    workspace = _make_workspace(tmp_path)
    older, newer = "20260101-000000", "20260601-000000"
    _make_run(workspace, older, SAMPLE_EVENTS_JSONL, SAMPLE_KAS_LOG)
    _make_run(workspace, newer, _run_error_event(1), "")
    monkeypatch.chdir(workspace)

    result = runner.invoke(app, ["triage", "--run", older])

    assert result.exit_code == 0, result.output
    assert f"triage {older}" in result.output
    assert newer not in result.output


def test_triage_kas_yaml_reads_the_runs_next_to_that_yaml(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``-k my.yml`` reads ``<yaml-parent>/build/runs`` and ignores the workspace's own runs."""
    (tmp_path / "ws").mkdir()
    workspace = _make_workspace(tmp_path / "ws")
    _make_run(workspace, "20260901-000000", CLEAN_EVENTS_JSONL, "NOTE: decoy workspace run\n")
    byo = tmp_path / "byo"
    run = byo / "build" / "runs" / "20260301-000000"
    run.mkdir(parents=True)
    (run / "events.jsonl").write_text(SAMPLE_EVENTS_JSONL)
    (run / "kas.log").write_text(SAMPLE_KAS_LOG)
    kas_yaml = byo / "my.yml"
    kas_yaml.write_text("header:\n  version: 14\n")
    monkeypatch.chdir(workspace)

    result = runner.invoke(app, ["triage", "-k", str(kas_yaml)])

    assert result.exit_code == 0, result.output
    assert "triage 20260301-000000" in result.output
    assert "20260901-000000" not in result.output
    assert "kas-build" in result.output


EIGHT_KEYS = {
    "version",
    "run_id",
    "failing_step",
    "fail_reason",
    "recipe_log",
    "recipe_log_tail",
    "recipe_log_note",
    "suggestions",
}
DISK_FULL_LINE = "ERROR: No space left on device"
TASK_LOG_REL = "build/tmp/work/x/temp/log.do_compile.1"


def _write_structured(workspace: Path, logfile: str | None) -> Path:
    import json

    run = workspace / "nxp" / "build" / "runs" / "20260529-120000"
    if not run.exists():
        _make_run(workspace, "20260529-120000", SAMPLE_EVENTS_JSONL, SAMPLE_KAS_LOG)
    failure = {"recipe": "x", "task": "do_compile", "logfile": logfile, "errprinted": True}
    (run / "bitbake-events.json").write_text(json.dumps({"failures": [failure]}))
    return run


def _write_task_log(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"line {i}" for i in range(1, 70)]
    lines[9] = "before \x1b[31mred\x1b[0m after"
    lines[19] = "x" * 500
    lines.append(DISK_FULL_LINE)
    path.write_text("\n".join(lines) + "\n")


def _json(runner: _CliRunner, workspace: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.chdir(workspace)
    result = runner.invoke(app, ["triage", "--json"])
    assert result.exit_code == 0, result.output
    return _parse_json_output(result.output)


def test_triage_json_structured_task_log_tail(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _make_workspace(tmp_path)
    _write_structured(workspace, "/work/" + TASK_LOG_REL)
    _write_task_log(workspace / TASK_LOG_REL)

    doc = _json(runner, workspace, monkeypatch)

    assert doc["recipe_log"] == str(workspace / TASK_LOG_REL)
    tail = doc["recipe_log_tail"]
    assert len(tail) <= 60
    assert tail[-1] == DISK_FULL_LINE
    assert not any("\x1b" in line for line in tail)
    assert all(len(line) <= 200 for line in tail)
    assert doc["recipe_log_note"] is None
    assert any("Disk full" in s for s in doc["suggestions"])
    assert doc["fail_reason"] is None
    assert set(doc) == EIGHT_KEYS


def test_triage_json_structured_outside_log_not_read(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "ws").mkdir()
    workspace = _make_workspace(tmp_path / "ws")
    outside = tmp_path / "outside.log"
    outside.write_text("secret-token-123\n")
    _write_structured(workspace, str(outside))
    monkeypatch.chdir(workspace)

    result = runner.invoke(app, ["triage", "--json"])

    assert result.exit_code == 0, result.output
    doc = _parse_json_output(result.output)
    assert doc["recipe_log_tail"] == []
    assert doc["recipe_log_note"] == "logfile outside workspace, not read"
    assert "secret-token-123" not in result.output


def test_triage_json_structured_no_logfile(runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = _make_workspace(tmp_path)
    _write_structured(workspace, None)

    doc = _json(runner, workspace, monkeypatch)

    assert doc["recipe_log"] is None
    assert doc["recipe_log_tail"] == []
    assert doc["recipe_log_note"] is None


def test_triage_text_structured_task_log(runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bakar.commands._app import console

    monkeypatch.setattr(console, "_width", 400)
    workspace = _make_workspace(tmp_path)
    _write_structured(workspace, "/work/" + TASK_LOG_REL)
    _write_task_log(workspace / TASK_LOG_REL)
    monkeypatch.chdir(workspace)

    result = runner.invoke(app, ["triage"])

    assert result.exit_code == 0, result.output
    assert "task log:" in result.output
    assert DISK_FULL_LINE in result.output
    assert "suggestions:" in result.output
    assert "Disk full" in result.output


def test_triage_text_structured_outside_log_not_read(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bakar.commands._app import console

    monkeypatch.setattr(console, "_width", 400)
    (tmp_path / "ws").mkdir()
    workspace = _make_workspace(tmp_path / "ws")
    outside = tmp_path / "outside.log"
    outside.write_text("secret-token-123\n")
    _write_structured(workspace, str(outside))
    monkeypatch.chdir(workspace)

    result = runner.invoke(app, ["triage"])

    assert result.exit_code == 0, result.output
    assert "logfile outside workspace, not read" in result.output
    assert "secret-token-123" not in result.output


def test_triage_json_fallback_carries_recipe_log_tail(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _make_workspace(tmp_path)
    _make_run(
        workspace,
        "20260529-120000",
        SAMPLE_EVENTS_JSONL,
        SAMPLE_KAS_LOG + f"\nERROR: Logfile of failure stored in: /work/{TASK_LOG_REL}\n",
    )
    _write_task_log(workspace / TASK_LOG_REL)

    doc = _json(runner, workspace, monkeypatch)

    assert doc["recipe_log"] == str(workspace / TASK_LOG_REL)
    assert doc["recipe_log_tail"][-1] == DISK_FULL_LINE
    assert not any("\x1b" in line for line in doc["recipe_log_tail"])
    assert doc["recipe_log_note"] is None


RELOC_MSG = "Relocations in generic ELF (EM: 62)"
WRONG_FORMAT_MSG = "error adding symbols: file in wrong format"


def _linker_failure_lines() -> list[str]:
    path = "/w/" + "d" * 290 + "/ld"
    start = f"{path}: {path}/librustc_llvm-0123.rlib(X86AsmParser.cpp.o): "
    lines = [f"Compiling crate_{i} v0.0.0 ({path})" for i in range(3)]
    lines.append(f"error: linking with `{path}/target-rust-ccld` failed: exit status: 1")
    lines.append(f"  = note: {start}{RELOC_MSG}")
    lines.extend([f"{start}{RELOC_MSG}"] * 100)
    lines.append(f"{start}{WRONG_FORMAT_MSG}")
    lines.append("collect2: error: ld returned 1 exit status")
    lines.extend(f"short {i}" for i in range(25))
    return lines


def test_triage_json_long_linker_lines_keep_their_message(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _make_workspace(tmp_path)
    _write_structured(workspace, "/work/" + TASK_LOG_REL)
    log = workspace / TASK_LOG_REL
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("\n".join(_linker_failure_lines()) + "\n")

    doc = _json(runner, workspace, monkeypatch)

    tail = doc["recipe_log_tail"]
    assert len(tail) <= 60
    assert any(line.endswith(RELOC_MSG) for line in tail)
    assert any(line.endswith(WRONG_FORMAT_MSG) for line in tail)
    assert all(len(line) <= 200 for line in tail)
    assert not any("\x1b" in line for line in tail)
    for line in tail:
        if " ... " in line:
            assert len(line) == 200
            assert line[97:102] == " ... "
    assert any(" ... " in line for line in tail)
    assert not any(" ... " in line for line in tail if line.startswith(("short", "collect2")))
    assert set(doc) == EIGHT_KEYS


def test_triage_json_fallback_long_linker_line_keeps_its_message(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _make_workspace(tmp_path)
    _make_run(
        workspace,
        "20260529-120000",
        SAMPLE_EVENTS_JSONL,
        SAMPLE_KAS_LOG + f"\nERROR: Logfile of failure stored in: /work/{TASK_LOG_REL}\n",
    )
    log = workspace / TASK_LOG_REL
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("\n".join(_linker_failure_lines()) + "\n")

    doc = _json(runner, workspace, monkeypatch)

    tail = doc["recipe_log_tail"]
    assert any(line.endswith(RELOC_MSG) and len(line) == 200 for line in tail)
    assert any(line.endswith(WRONG_FORMAT_MSG) for line in tail)


def test_triage_json_keeps_an_error_that_scrolled_out_of_the_window(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _make_workspace(tmp_path)
    _write_structured(workspace, "/work/" + TASK_LOG_REL)
    log = workspace / TASK_LOG_REL
    log.parent.mkdir(parents=True, exist_ok=True)
    progress = [f"progress {i}" for i in range(150)]
    log.write_text("\n".join(["error: boom happened", *progress]) + "\n")

    doc = _json(runner, workspace, monkeypatch)

    tail = doc["recipe_log_tail"]
    assert tail[0] == "error: boom happened"
    assert len(tail) == 60
    assert tail[-1] == "progress 149"


def _configure_layer_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A layer kas file on a host that routes its release to ``peridio-wrynose``; return the kas file."""
    kas_yaml = tmp_path / "layer" / "kas" / "x.yml"
    kas_yaml.parent.mkdir(parents=True)
    kas_yaml.write_text("header:\n  version: 16\n")
    repo = LayerRepo(
        checkout=tmp_path / "layer",
        name="layer",
        dependency={"url": "https://example.test/meta-avocado", "branch": "wrynose"},
        is_linked_worktree=False,
        checkout_name="layer",
        branch="main",
    )
    for target in ("bakar.bsp_detect", "bakar.commands._workspace", "bakar.commands.triage"):
        monkeypatch.setattr(f"{target}.layer_repo_of", lambda _path, **_kwargs: repo)
    cfg = UserConfig(workspaces_template=str(tmp_path / "peridio-{release}"))
    monkeypatch.setattr("bakar.commands._workspace.load_user_config", lambda: cfg)
    monkeypatch.setattr("bakar.commands.triage.load_user_config", lambda: cfg)
    monkeypatch.delenv("BAKAR_REPO_POLICY", raising=False)
    monkeypatch.delenv("BAKAR_WORKTREE_BUILD_DIR", raising=False)
    return kas_yaml


@pytest.mark.parametrize("explicit", [False, True], ids=["routed", "workspace-option"])
def test_triage_kas_yaml_finds_a_routed_layer_build(
    runner: _CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: bool
) -> None:
    """``-k`` reads the layer build in the routed (or ``-w``) release workspace with no repo policy set."""
    kas_yaml = _configure_layer_build(tmp_path, monkeypatch)
    (tmp_path / "peridio-wrynose").mkdir()
    workspace = tmp_path / ("peridio-other" if explicit else "peridio-wrynose")
    workspace.mkdir(exist_ok=True)
    build_dir = build_layout.meta_avocado_build_dir_name(kas_yaml, None)
    run = workspace / build_dir / "build" / "runs" / "20260301-000000"
    run.mkdir(parents=True)
    (run / "events.jsonl").write_text(SAMPLE_EVENTS_JSONL)
    (run / "kas.log").write_text(SAMPLE_KAS_LOG)
    monkeypatch.chdir(tmp_path)
    args = ["triage", "-k", str(kas_yaml)]
    if explicit:
        args += ["-w", str(workspace)]

    result = runner.invoke(app, args)

    assert result.exit_code == 0, result.output
    assert "triage 20260301-000000" in result.output
    assert "kas-build" in result.output
