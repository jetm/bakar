"""Integration test for the ``bakar insights`` command.

Drives the command through the Typer ``CliRunner`` against a real fixture run
directory - a synthetic ``bitbake_eventlog.json`` (pickled events, wire format
per ``tests/test_eventlog.py``) plus persisted ``psi-samples.json`` and
``disk-samples.json`` sibling files - so the four analysis modules
(:mod:`bakar.insights_sstate`, :mod:`bakar.insights_timing`,
:mod:`bakar.insights_pressure`, :mod:`bakar.insights_disk`) run for real
against fixture data rather than being mocked. Unlike ``tests/test_cli_report.py``
this test does not monkeypatch ``_find_run``: the fixture run directory is laid
out under the ``nxp_workspace`` fixture's real search path so the command's own
run-resolution logic locates it.
"""

from __future__ import annotations

import base64
import json
import pickle
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

import bakar.commands.insights as insights_module
from bakar import eventlog_normalize
from bakar.cli import app
from bakar.insights_natives import CauseGroup, NativesInputs, NativesReport, ReasonGroup

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner as _CliRunner

    from bakar.config import BuildConfig

pytestmark = pytest.mark.unit

RUN_ID = "20260527-100000"


class _StubEvent:
    """Stand-in for a pickled bitbake event object (mirrors test_eventlog.py)."""


def _encode_event(**attrs: Any) -> str:
    """base64(pickle(obj)) - the wire format of an event log ``vars`` payload."""
    obj = _StubEvent()
    for key, value in attrs.items():
        setattr(obj, key, value)
    # nosemgrep: python.lang.security.deserialization.pickle.avoid-pickle
    return base64.b64encode(pickle.dumps(obj)).decode("ascii")


def _line(class_name: str, **attrs: Any) -> str:
    return json.dumps({"class": class_name, "vars": _encode_event(**attrs)})


def _build_eventlog() -> str:
    """A synthetic event log exercising sstate, timing, and disk-full sections."""
    lines = [
        _line("bb.event.BuildStarted", time=1000.0, name="build", pkgs=["core-image-minimal"]),
        # Timing: two do_compile tasks with distinct durations for top-N ranking.
        _line(
            "bb.build.TaskStarted",
            _task="do_compile",
            _package="busybox-1.36.1-r0",
            taskname="do_compile",
            logfile="/work/build/tmp/work/cortexa53/busybox/1.36.1-r0/temp/log.do_compile.4242",
            pid=4242,
            time=1000.0,
        ),
        _line(
            "bb.build.TaskSucceeded",
            _task="do_compile",
            _package="busybox-1.36.1-r0",
            taskname="do_compile",
            time=1040.0,
        ),
        _line(
            "bb.build.TaskStarted",
            _task="do_compile",
            _package="coreutils-9.4-r0",
            taskname="do_compile",
            logfile="/work/build/tmp/work/cortexa53/coreutils/9.4-r0/temp/log.do_compile.4300",
            pid=4300,
            time=1000.0,
        ),
        _line(
            "bb.build.TaskSucceeded",
            _task="do_compile",
            _package="coreutils-9.4-r0",
            taskname="do_compile",
            time=1010.0,
        ),
        # sstate: one setscene hit (busybox), one setscene miss (zlib).
        _line(
            "bb.build.TaskStarted",
            _task="do_populate_sysroot_setscene",
            _package="busybox-1.36.1-r0",
            taskname="do_populate_sysroot_setscene",
            time=999.0,
        ),
        _line(
            "bb.build.TaskSucceeded",
            _task="do_populate_sysroot_setscene",
            _package="busybox-1.36.1-r0",
            taskname="do_populate_sysroot_setscene",
            time=999.5,
        ),
        _line(
            "bb.build.TaskFailedSilent",
            _task="do_fetch_setscene",
            _package="zlib-1.3-r0",
            taskname="do_fetch_setscene",
            logfile="/work/build/tmp/work/cortexa53/zlib/1.3-r0/temp/log.do_fetch_setscene.6262",
            time=999.2,
        ),
        # disk: a DiskFull event, surfaced independent of the growth figure.
        # Real bb.event.DiskFull.__init__(dev, type, freespace, mountpoint)
        # sets _dev/_type/_free/_mountpoint - no time/path/message attribute.
        _line(
            "bb.event.DiskFull",
            _dev="/dev/sda1",
            _type="ext4",
            _free=1024,
            _mountpoint="/work/build",
        ),
        _line("bb.event.BuildCompleted", time=1040.0),
    ]
    return "\n".join(lines) + "\n"


@pytest.fixture
def insights_run_dir(nxp_workspace: Path) -> Path:
    """A real ``nxp/build/runs/<run_id>`` dir with eventlog + PSI/disk samples."""
    run_dir = nxp_workspace / "nxp" / "build" / "runs" / RUN_ID
    run_dir.mkdir(parents=True)
    (run_dir / "bitbake_eventlog.json").write_text(_build_eventlog(), encoding="utf-8")
    (run_dir / "psi-samples.json").write_text(
        json.dumps(
            [
                {"time": 1000.0, "cpu": 15.0, "io": 5.0, "memory": 2.0},
                {"time": 1020.0, "cpu": 20.0, "io": 6.0, "memory": 3.0},
            ]
        ),
        encoding="utf-8",
    )
    (run_dir / "disk-samples.json").write_text(
        json.dumps(
            [
                {"time": 1000.0, "used_bytes": 1_000_000},
                {"time": 1040.0, "used_bytes": 1_500_000},
            ]
        ),
        encoding="utf-8",
    )
    return run_dir


@pytest.mark.unit
def test_insights_default_renders_all_four_sections(
    runner: _CliRunner, nxp_workspace: Path, insights_run_dir: Path
) -> None:
    """With no selector flags, all four sections render against real fixture data."""
    result = runner.invoke(app, ["insights", "--workspace", str(nxp_workspace)])
    assert result.exit_code == 0, result.output

    # sstate: busybox setscene hit and zlib setscene miss.
    assert "sstate:" in result.output
    assert "busybox-1.36.1-r0" in result.output
    assert "zlib-1.3-r0" in result.output

    # timing: the slower do_compile task (busybox, 40s) shows up.
    assert "timing:" in result.output
    assert "busybox-1.36.1-r0:do_compile" in result.output
    assert "40.0s" in result.output

    # pressure: CPU dominates (avg 17.5%) and the verdict names it.
    assert "pressure:" in result.output
    assert "CPU pressure dominated" in result.output

    # disk: growth figure and the DiskFull event both surface.
    assert "disk:" in result.output
    assert "growth: 500000 bytes" in result.output
    assert "disk full:" in result.output


@pytest.mark.unit
def test_insights_single_flag_renders_only_that_section(
    runner: _CliRunner, nxp_workspace: Path, insights_run_dir: Path
) -> None:
    """``--sstate`` alone renders only the sstate section, not the other three."""
    result = runner.invoke(app, ["insights", "--sstate", "--workspace", str(nxp_workspace)])
    assert result.exit_code == 0, result.output
    assert "sstate:" in result.output
    assert "timing:" not in result.output
    assert "pressure:" not in result.output
    assert "disk:" not in result.output


@pytest.mark.unit
def test_insights_names_the_run(runner: _CliRunner, nxp_workspace: Path, insights_run_dir: Path) -> None:
    """The command always names the run it reported on."""
    result = runner.invoke(app, ["insights", "--workspace", str(nxp_workspace)])
    assert result.exit_code == 0, result.output
    assert RUN_ID in result.output


@pytest.mark.unit
def test_insights_renders_the_buildstats_derived_sections(
    runner: _CliRunner, nxp_workspace: Path, insights_run_dir: Path
) -> None:
    """The join, CPU-floor and concurrency-floor sections reach the page.

    The fixture workspace has no buildstats tree and this command supplies no
    dependency source, so all three degrade - which is the state under test.
    A section wired into the report but never rendered is indistinguishable
    from one that was never wired at all, and the degraded note is the only
    thing that tells a reader why no floor appeared.
    """
    result = runner.invoke(app, ["insights", "--timing", "--workspace", str(nxp_workspace)])
    assert result.exit_code == 0, result.output

    assert "buildstats join:" in result.output
    assert "cpu floor:" in result.output
    assert "concurrency floor:" in result.output

    # Rich hard-wraps to the terminal width, so match against a whitespace-
    # normalized copy rather than the raw output - otherwise this assertion
    # passes or fails on the console width the suite happens to run at.
    flat = " ".join(result.output.split())
    assert "concurrency floor unavailable: the CPU floor is unavailable" in flat


@pytest.mark.unit
def test_insights_renders_the_graph_join_beside_the_buildstats_join(
    runner: _CliRunner, nxp_workspace: Path, insights_run_dir: Path
) -> None:
    """The two join gates print adjacent, and an absent graph reads as unavailable.

    This section renders on every ``--timing`` run, including one with no
    captured graph. A run whose graph was never captured has no coverage
    failure to report, so rendering it as 0% would invent one.
    """
    result = runner.invoke(app, ["insights", "--timing", "--workspace", str(nxp_workspace)])
    assert result.exit_code == 0, result.output

    assert "graph join:" in result.output
    assert result.output.index("graph join:") < result.output.index("buildstats join:")
    assert result.output.index("critical path:") < result.output.index("graph join:")

    flat = " ".join(result.output.split())
    assert "graph join unavailable" in flat
    assert "graph join 0.0%" not in flat
    # No dependency source in this fixture, so the path renders its refusal
    # alone - no total, no node count beside it.
    assert "critical-path unavailable" in flat


@pytest.mark.unit
def test_insights_renders_the_churn_section_when_it_degrades(
    runner: _CliRunner, nxp_workspace: Path, insights_run_dir: Path
) -> None:
    """The churn section reaches the page even with no buildstats tree present.

    A section wired into the report but never rendered is indistinguishable from
    one that was never wired at all.
    """
    result = runner.invoke(app, ["insights", "--timing", "--workspace", str(nxp_workspace)])
    assert result.exit_code == 0, result.output

    assert "task churn:" in result.output
    flat = " ".join(result.output.split())
    assert "task churn unavailable: tree absent" in flat


#: The fixture build runs from epoch 1000.0 to 1040.0 (``_build_eventlog``). A
#: capture directory is named in LOCAL time, so derive the name from the window
#: rather than hardcoding one - a literal would correlate only in the timezone
#: it was written in.
BUILD_STARTED = 1000.0
BUILD_COMPLETED = 1040.0


def _capture_name(epoch: float) -> str:
    """Name a capture directory the way the build container writes it - in UTC.

    Local time here would put the fixture 6 h from its own window on any host
    that is not UTC, which is the exact defect that made correlation fail on
    every real run: bitbake writes the name from the container's clock (UTC
    under kas-container) while the analysing host runs UTC-6.
    """
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y%m%d%H%M%S")


#: Every ``(recipe, task)`` the fixture event log executes with a usable
#: duration. Writing a record for all of them is what lets the 95% join gate
#: pass, which is the precondition for any CPU-derived figure rendering at all.
EXECUTED = (
    ("busybox-1.36.1-r0", "do_compile"),
    ("coreutils-9.4-r0", "do_compile"),
    ("busybox-1.36.1-r0", "do_populate_sysroot_setscene"),
)


def _write_capture(root: Path, entries: tuple[tuple[str, str], ...]) -> None:
    for recipe, task in entries:
        task_dir = root / recipe
        task_dir.mkdir(parents=True, exist_ok=True)
        (task_dir / task).write_text(
            "Elapsed time: 40.00 seconds\n"
            "rusage ru_utime: 1.5\n"
            "rusage ru_stime: 0.5\n"
            "rusage ru_minflt: 7023117\n"
            "rusage ru_majflt: 40\n"
            "Child rusage ru_utime: 9.0\n"
            "Child rusage ru_stime: 1.0\n"
            "Child rusage ru_minflt: 214243919\n"
            "Child rusage ru_majflt: 60\n"
            "IO syscr: 1000\n"
            "IO syscw: 500\n"
            "IO write_bytes: 2000000000\n",
            encoding="utf-8",
        )


@pytest.mark.unit
def test_insights_renders_populated_churn_columns(
    runner: _CliRunner, nxp_workspace: Path, insights_run_dir: Path
) -> None:
    """A real capture under the resolved TMPDIR produces non-zero columns.

    The shared eventlog fixture executes one ``do_compile`` (busybox); the zlib
    record written here is never executed by that fixture, so it also pins the
    rule that an unexecuted record contributes nothing to the columns.
    """
    buildstats = nxp_workspace / "nxp" / "build" / "tmp" / "buildstats"
    _write_capture(buildstats / _capture_name(BUILD_STARTED), (EXECUTED[0], ("zlib-1.3-r0", "do_compile")))

    result = runner.invoke(app, ["insights", "--timing", "--workspace", str(nxp_workspace)])
    assert result.exit_code == 0, result.output

    flat = " ".join(result.output.split())
    assert "task churn over 1 of" in flat
    # Self+child summed, per the section's stated basis: a self-only sum would
    # render 7,023,117 here and still look like a populated column.
    assert f"{7_023_117 + 214_243_919:,}" in flat
    assert "7,023,117" not in flat
    # The capture the columns came from is named on the PUBLISHED path, not only
    # on the refusing ones - the figure a reader might act on is the one whose
    # provenance they need. Rich hard-wraps a long path mid-token, so squash all
    # whitespace rather than only collapsing runs of it.
    squashed = "".join(result.output.split())
    assert f"fromcapture{buildstats / _capture_name(BUILD_STARTED)}" in squashed


@pytest.mark.unit
def test_insights_refuses_a_capture_from_a_different_build(
    runner: _CliRunner, nxp_workspace: Path, insights_run_dir: Path
) -> None:
    """A capture outside this run's build window is refused, not silently joined.

    ``insights`` takes an explicit run id, so taking the NEWEST capture joins an
    older run against a later build's records. Consecutive builds of one target
    execute a near-identical ``(PN, task)`` set, so that join passes the 95% gate
    at close to 100% and publishes a floor over the wrong build - the exact case
    the gate exists to catch, defeated by capture selection.
    """
    buildstats = nxp_workspace / "nxp" / "build" / "tmp" / "buildstats"
    _write_capture(buildstats / _capture_name(BUILD_COMPLETED + 86_400), EXECUTED)

    result = runner.invoke(app, ["insights", "--timing", "--workspace", str(nxp_workspace)])
    assert result.exit_code == 0, result.output

    squashed = "".join(result.output.split())
    assert "nocapturebelongstothisrun" in squashed
    # No CPU-derived figure may reach the page over a capture that could not be
    # shown to belong here.
    assert f"{7_023_117 + 214_243_919:,}" not in squashed


@pytest.mark.unit
def test_insights_reads_the_host_block_the_build_host_recorded(
    runner: _CliRunner, nxp_workspace: Path, insights_run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CPU floor's divisor comes from the persisted artifact, not this machine.

    ``bitbake-events.json`` is normalized on the BUILD host, so its ``host``
    block records the machine that ran the build. Re-normalizing the raw
    ``bitbake_eventlog.json`` here instead re-runs ``_host_block`` on the
    ANALYSING host, and the floor then divides by this machine's core count
    while printing "recorded at capture" beside it - a false provenance claim.
    Patching ``os.cpu_count`` proves which side the number came from.
    """
    buildstats = nxp_workspace / "nxp" / "build" / "tmp" / "buildstats"
    _write_capture(buildstats / _capture_name(BUILD_STARTED), EXECUTED)
    artifact = eventlog_normalize.normalize(insights_run_dir / "bitbake_eventlog.json")
    artifact["host"] = {"cpu_count": 128, "bb_number_threads": 128, "parallel_make": 128}
    (insights_run_dir / "bitbake-events.json").write_text(json.dumps(artifact), encoding="utf-8")
    monkeypatch.setattr("os.cpu_count", lambda: 3)

    result = runner.invoke(app, ["insights", "--timing", "--workspace", str(nxp_workspace)])
    assert result.exit_code == 0, result.output

    squashed = "".join(result.output.split())
    assert "/128cores" in squashed
    assert "/3cores" not in squashed


@pytest.mark.unit
def test_insights_withholds_the_floor_when_only_the_raw_log_survives(
    runner: _CliRunner, nxp_workspace: Path, insights_run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fallback path must not synthesize a host block either.

    Preferring the persisted ``bitbake-events.json`` removed the false
    provenance from the PRIMARY path only. With no persisted artifact,
    ``eventlog_normalize.normalize`` runs here and builds ``host.cpu_count`` from
    ``os.cpu_count()`` on the ANALYSING machine, which the floor then labels
    "recorded at capture" - the same defect, one branch over. Patching
    ``os.cpu_count`` to a value no machine has is what tells the two apart: a
    floor divided by it could only have come from this host.
    """
    buildstats = nxp_workspace / "nxp" / "build" / "tmp" / "buildstats"
    _write_capture(buildstats / _capture_name(BUILD_STARTED), EXECUTED)
    assert not (insights_run_dir / "bitbake-events.json").exists()
    monkeypatch.setattr("os.cpu_count", lambda: 4242)

    result = runner.invoke(app, ["insights", "--timing", "--workspace", str(nxp_workspace)])
    assert result.exit_code == 0, result.output

    squashed = "".join(result.output.split())
    assert "recordsnobuild-hostcorecount" in squashed
    assert "4242" not in squashed
    assert "cores(buildhostcpu_count" not in squashed
    # The join itself still runs - only the divisor is withheld, so a reader can
    # still see the capture correlated and the churn columns are still real.
    assert "buildstatsjoin100.0%" in squashed


@pytest.mark.unit
def test_insights_withholds_the_floor_for_a_pre_schema_5_artifact(
    runner: _CliRunner, nxp_workspace: Path, insights_run_dir: Path
) -> None:
    """A persisted artifact with no host block degrades; it is not back-filled.

    A run predating schema 5 records ``host: None``. Synthesizing a block on the
    read path would trade a withheld floor for a falsely-attributed one, which
    is the trade this whole section refuses.
    """
    buildstats = nxp_workspace / "nxp" / "build" / "tmp" / "buildstats"
    _write_capture(buildstats / _capture_name(BUILD_STARTED), EXECUTED)
    artifact = eventlog_normalize.normalize(insights_run_dir / "bitbake_eventlog.json")
    artifact["host"] = None
    (insights_run_dir / "bitbake-events.json").write_text(json.dumps(artifact), encoding="utf-8")

    result = runner.invoke(app, ["insights", "--timing", "--workspace", str(nxp_workspace)])
    assert result.exit_code == 0, result.output

    squashed = "".join(result.output.split())
    assert "recordsnobuild-hostcorecount" in squashed
    assert "cores(buildhostcpu_count" not in squashed


@pytest.mark.unit
@pytest.mark.parametrize(
    ("build_tree", "expected"),
    [(False, "absent"), (True, "empty")],
)
def test_a_run_with_no_window_still_distinguishes_absent_from_empty(
    tmp_path: Path, build_tree: bool, expected: str
) -> None:
    """Discovery runs even when the run carries no correlation window.

    An artifact with no usable task timestamps yields no window, and the
    buildstats source used to answer that case by returning ``uncorrelated``
    without touching the filesystem at all. That reported an ABSENT tree as
    though a capture had been found and merely could not be matched to this
    run - two states the spec's first requirement keeps deliberately apart,
    because one sends a reader after a path and the other after a
    mis-correlated capture that was never there.
    """
    from bakar.buildstats import BUILDSTATS_DIR_NAME
    from bakar.commands.insights import _buildstats_source

    if build_tree:
        (tmp_path / BUILDSTATS_DIR_NAME).mkdir()

    assert _buildstats_source(tmp_path, None)().outcome == expected


def _fake_natives(monkeypatch: pytest.MonkeyPatch, report: NativesReport) -> None:
    monkeypatch.setattr(insights_module, "natives_report", lambda *a, **k: report)
    monkeypatch.setenv("SSTATE_DIR", "/nonexistent-sstate")


_REPORT = NativesReport(
    executed_tasks=10,
    restored=4,
    rebuilt_recipes=3,
    attributed=2,
    not_recoverable=1,
    groups=(
        CauseGroup("variable", "CFLAGS", 2, (("a-native", "do_compile"), ("b-native", "do_compile"))),
        CauseGroup("task", "do_patch", 1, (("c-native", "do_patch"),)),
    ),
    not_recoverable_groups=(ReasonGroup("no siginfo", 1, ("d-native",)),),
)


@pytest.mark.unit
def test_insights_default_does_not_render_natives(
    runner: _CliRunner, nxp_workspace: Path, insights_run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*a: Any, **k: Any) -> NativesReport:
        raise AssertionError("natives_report must not run in the default view")

    monkeypatch.setattr(insights_module, "natives_report", boom)
    result = runner.invoke(app, ["insights", "--workspace", str(nxp_workspace)])
    assert result.exit_code == 0, result.output
    assert "natives:" not in result.output
    assert "sstate:" in result.output


@pytest.mark.unit
def test_insights_natives_alone_renders_only_natives(
    runner: _CliRunner, nxp_workspace: Path, insights_run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_natives(monkeypatch, _REPORT)
    result = runner.invoke(app, ["insights", "--natives", "--workspace", str(nxp_workspace)])
    assert result.exit_code == 0, result.output
    assert "natives:" in result.output
    assert "executed tasks: 10, restored: 4" in result.output
    assert "variable CFLAGS: 2 recipes" in result.output
    assert "a-native:do_compile" in result.output
    assert "not recoverable: no siginfo: 1 recipes" in result.output
    for other in ("sstate:", "timing:", "pressure:", "disk:"):
        assert other not in result.output


@pytest.mark.unit
def test_insights_natives_error_exits_one_after_other_sections(
    runner: _CliRunner, nxp_workspace: Path, insights_run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_natives(monkeypatch, NativesReport(error="helper failed"))
    result = runner.invoke(app, ["insights", "--sstate", "--natives", "--workspace", str(nxp_workspace)])
    assert result.exit_code == 1
    assert "sstate:" in result.output
    assert "helper failed" in result.output


@pytest.mark.unit
def test_insights_natives_neutralizes_build_derived_text(
    runner: _CliRunner, nxp_workspace: Path, insights_run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = NativesReport(
        rebuilt_recipes=1,
        attributed=1,
        groups=(CauseGroup("variable", "[bold red]X\x1b[31m", 1, (("r[/]", "do_x"),)),),
    )
    _fake_natives(monkeypatch, report)
    result = runner.invoke(app, ["insights", "--natives", "--workspace", str(nxp_workspace)])
    assert result.exit_code == 0, result.output
    assert "[bold red]" in result.output
    assert "\x1b" not in result.output


@pytest.mark.unit
def test_sstate_namespaces_skips_dot_and_hash_dirs(tmp_path: Path) -> None:
    for name in ("universal", "cachyos", "3f", ".tmp", "AB"):
        (tmp_path / name).mkdir()
    (tmp_path / "file").write_text("x")
    names = [p.name for p in insights_module._sstate_namespaces(tmp_path)]
    assert names == ["cachyos", "universal"]
    assert insights_module._sstate_namespaces(tmp_path / "missing") == []


_HOSTILE = "[bold red]boom\x1b[31m"


def _assert_neutralized(output: str) -> None:
    assert "[bold red]boom" in output
    assert "\x1b" not in output


@pytest.mark.parametrize("bucket", ["not_recoverable_groups", "no_previous_groups"])
def test_insights_natives_neutralizes_reason_group_reason(
    runner: _CliRunner, nxp_workspace: Path, insights_run_dir: Path, monkeypatch: pytest.MonkeyPatch, bucket: str
) -> None:
    groups: dict[str, Any] = {bucket: (ReasonGroup(_HOSTILE, 1, ("r",)),)}
    _fake_natives(monkeypatch, NativesReport(rebuilt_recipes=1, **groups))
    result = runner.invoke(app, ["insights", "--natives", "--workspace", str(nxp_workspace)])
    assert result.exit_code == 0, result.output
    _assert_neutralized(result.output)


def test_insights_natives_neutralizes_error_text(
    runner: _CliRunner, nxp_workspace: Path, insights_run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_natives(monkeypatch, NativesReport(error=_HOSTILE))
    result = runner.invoke(app, ["insights", "--natives", "--workspace", str(nxp_workspace)])
    assert result.exit_code == 1
    _assert_neutralized(result.output)


def test_insights_natives_neutralizes_message_text(
    runner: _CliRunner, nxp_workspace: Path, insights_run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_natives(monkeypatch, NativesReport(message=_HOSTILE))
    result = runner.invoke(app, ["insights", "--natives", "--workspace", str(nxp_workspace)])
    assert result.exit_code == 0, result.output
    _assert_neutralized(result.output)


def test_native_seed_dirs_lists_existing_release_dirs_only(tmp_path: Path) -> None:
    seed = tmp_path / ".native-seed"
    (seed / "scarthgap").mkdir(parents=True)
    (seed / "walnascar").mkdir()
    (seed / "stray-file").write_text("x")
    assert insights_module._native_seed_dirs(tmp_path) == [seed / "scarthgap", seed / "walnascar"]


def test_native_seed_dirs_absent_directory_gives_nothing(tmp_path: Path) -> None:
    assert insights_module._native_seed_dirs(tmp_path) == []


def _natives_cfg(tmp_path: Path, bitbake_bin_path: Path | None = None) -> BuildConfig:
    fake = SimpleNamespace(
        sstate_dir=str(tmp_path),
        resolved_tmpdir=tmp_path / "tmp",
        bsp_root=tmp_path / "bsp",
        build_dir_name="build",
        bitbake_bin_path=bitbake_bin_path or tmp_path / "bitbake" / "bin" / "bitbake",
    )
    return cast("BuildConfig", fake)


def _capture_natives_kwargs(monkeypatch: pytest.MonkeyPatch) -> dict[str, NativesInputs]:
    captured: dict[str, NativesInputs] = {}

    def fake(*a: Any, inputs: NativesInputs, **k: Any) -> NativesReport:
        captured["inputs"] = inputs
        return NativesReport()

    monkeypatch.setattr(insights_module, "natives_report", fake)
    monkeypatch.delenv("SSTATE_DIR", raising=False)
    return captured


def test_natives_for_passes_native_seed_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".native-seed" / "scarthgap").mkdir(parents=True)
    captured = _capture_natives_kwargs(monkeypatch)
    insights_module._natives_for(_natives_cfg(tmp_path), tmp_path, {})
    assert captured["inputs"].extra_allowed_roots == [tmp_path / ".native-seed" / "scarthgap"]


def test_natives_for_passes_nothing_without_seed_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _capture_natives_kwargs(monkeypatch)
    insights_module._natives_for(_natives_cfg(tmp_path), tmp_path, {})
    assert captured["inputs"].extra_allowed_roots == []


def test_natives_for_finds_bitbake_at_the_workspace_top_for_a_generic_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # meta-avocado resolves cfg against build-<machine>, whose own bitbake/bin does not exist.
    captured = _capture_natives_kwargs(monkeypatch)
    cfg = _natives_cfg(tmp_path, tmp_path / "build-x" / "bitbake" / "bin")
    insights_module._natives_for(cfg, tmp_path, {}, tmp_path / "ws")
    assert captured["inputs"].bitbake_lib == tmp_path / "ws" / "bitbake" / "lib"
    insights_module._natives_for(cfg, tmp_path, {})
    assert captured["inputs"].bitbake_lib == tmp_path / "build-x" / "bitbake" / "lib"


@pytest.mark.unit
def test_insights_pressure_and_disk_flags_render_only_those_sections(
    runner: _CliRunner, nxp_workspace: Path, insights_run_dir: Path
) -> None:
    """``--pressure --disk`` reach the persisted PSI and disk samples, and nothing else renders."""
    result = runner.invoke(app, ["insights", "--pressure", "--disk", "--workspace", str(nxp_workspace)])
    assert result.exit_code == 0, result.output
    assert "CPU pressure dominated" in result.output
    assert "cpu: 17.5%" in result.output
    assert "growth: 500000 bytes" in result.output
    assert "disk full:" in result.output
    assert "sstate:" not in result.output
    assert "timing:" not in result.output
    assert "threshold" not in result.output


@pytest.mark.unit
def test_insights_growth_threshold_warns_only_when_exceeded(
    runner: _CliRunner, nxp_workspace: Path, insights_run_dir: Path
) -> None:
    """Growth is 500000 bytes: a 100KB threshold warns, a 1MB threshold does not."""
    over = runner.invoke(app, ["insights", "--disk", "--growth-threshold", "100KB", "--workspace", str(nxp_workspace)])
    assert over.exit_code == 0, over.output
    assert "disk growth 500000 bytes exceeds threshold 102400 bytes" in over.output

    under = runner.invoke(app, ["insights", "--disk", "--growth-threshold", "1MB", "--workspace", str(nxp_workspace)])
    assert under.exit_code == 0, under.output
    assert "growth: 500000 bytes" in under.output
    assert "exceeds threshold" not in under.output


@pytest.mark.unit
def test_insights_top_limits_the_timing_table_to_three_rows(
    runner: _CliRunner, nxp_workspace: Path, insights_run_dir: Path
) -> None:
    """``--top 3`` yields exactly three ``recipe:task: N.Ns`` rows under ``timing:``."""
    result = runner.invoke(app, ["insights", "--timing", "--top", "3", "--workspace", str(nxp_workspace)])
    assert result.exit_code == 0, result.output
    rows = [line for line in result.output.splitlines() if re.fullmatch(r"\s+\S+:do_\w+: \d+\.\ds.*", line)]
    assert len(rows) == 3, result.output
    assert "busybox-1.36.1-r0:do_compile" in rows[0]

    narrower = runner.invoke(app, ["insights", "--timing", "--top", "2", "--workspace", str(nxp_workspace)])
    assert narrower.exit_code == 0, narrower.output
    assert len([line for line in narrower.output.splitlines() if re.fullmatch(r"\s+\S+:do_\w+: \d+\.\ds.*", line)]) == 2


@pytest.mark.unit
def test_insights_malformed_growth_threshold_is_rejected(
    runner: _CliRunner, nxp_workspace: Path, insights_run_dir: Path
) -> None:
    """A size that is neither a byte count nor ``<number><unit>`` exits 2 with the documented message."""
    result = runner.invoke(app, ["insights", "--disk", "--growth-threshold", "lots", "--workspace", str(nxp_workspace)])
    assert result.exit_code == 2, result.output
    assert "could not parse size: 'lots'" in " ".join(result.output.split())
    assert "disk:" not in result.output
