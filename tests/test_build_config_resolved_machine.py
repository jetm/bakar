"""A kas build records and reports the machine it really built.

The recorded ``build_config`` machine and the machine handed to
``_finish_build`` (artifacts path, CVE report) follow ``KAS_MACHINE`` over the
kas files. Qualcomm runs bitbake with its own ``MACHINE`` and keeps the
configured one.
"""

from __future__ import annotations

import io
import json
import os
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from rich.console import Console
from typer.testing import CliRunner

import bakar.commands.build as build
import bakar.commands.insights as insights
import bakar.commands.stop as stop
from bakar import run_discovery, task_timings
from bakar.bsp_detect import machine_from_yaml
from bakar.cli import app
from bakar.commands import _build_flavors, _doctor_gate, _post_build
from bakar.config import ResolveRequest
from bakar.config_resolve import resolve
from bakar.observability import RunLogger
from bakar.run_records import last_build_config
from bakar.steps import kas_artifacts, kas_build, kas_env, kas_pty
from bakar.steps.build_ui import BuildUIState
from bakar.steps.kas_build import KasBuildContext, _record_build_config
from tests.conftest import make_build_config

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

pytestmark = pytest.mark.unit

MACHINE = "avocado-jetson-agx-orin"
OTHER = "avocado-qemux86-64"


@pytest.fixture(autouse=True)
def _no_ambient_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KAS_MACHINE", raising=False)


def test_byo_meta_avocado_build_records_yaml_machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("BAKAR_BSP_FAMILY", "BAKAR_MACHINE", "BAKAR_DISTRO", "BAKAR_IMAGE"):
        monkeypatch.delenv(var, raising=False)
    kas_dir = tmp_path / "sources" / "meta-avocado" / "kas" / "machine"
    kas_dir.mkdir(parents=True)
    kas_yaml = kas_dir / f"{MACHINE}.yml"
    kas_yaml.write_text(f"header:\n  version: 14\nmachine: {MACHINE}\ntarget: avocado-image\n")
    assert machine_from_yaml(kas_yaml) == MACHINE

    cfg = resolve(ResolveRequest(workspace=tmp_path, bsp_family="generic", kas_yaml=kas_yaml))

    assert cfg.machine == MACHINE
    with RunLogger(tmp_path / "runs") as log:
        _record_build_config(cfg, log)
        run_dir = log.run_dir

    recorded = last_build_config(run_dir)
    assert recorded is not None
    assert recorded["machine"] == MACHINE


def _recorded_machine(cfg: Any, tmp_path: Path) -> object:
    with RunLogger(tmp_path / "runs") as log:
        _record_build_config(cfg, log)
        run_dir = log.run_dir
    recorded = last_build_config(run_dir)
    assert recorded is not None
    return recorded["machine"]


@pytest.mark.parametrize(("family", "expected"), [("generic", OTHER), ("nxp", OTHER), ("qcom", MACHINE)])
def test_recorded_machine_under_kas_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, family: str, expected: str
) -> None:
    monkeypatch.setenv("KAS_MACHINE", OTHER)

    assert _recorded_machine(SimpleNamespace(bsp_family=family, machine=MACHINE), tmp_path) == expected


@pytest.mark.parametrize(("exported", "expected"), [(None, MACHINE), (OTHER, OTHER)])
def test_bbsetup_records_the_generated_kas_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exported: str | None, expected: str
) -> None:
    if exported:
        monkeypatch.setenv("KAS_MACHINE", exported)
    kas_yaml = tmp_path / "kas-bbsetup.yml"
    kas_yaml.write_text(f"header:\n  version: 21\nmachine: {MACHINE}\n")
    cfg = SimpleNamespace(bsp_family="bbsetup", machine="generic", kas_yaml=kas_yaml)

    assert _recorded_machine(cfg, tmp_path) == expected


def _spy_finish(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    finish = MagicMock()
    monkeypatch.setattr(_build_flavors, "_finish_build", finish)
    monkeypatch.setattr(_doctor_gate, "_run_doctor_gate", MagicMock())
    for name in ("_make_kas_ctx", "step_kas", "step_override", "step_yaml", "step_qcom_build"):
        monkeypatch.setattr(_build_flavors, name, MagicMock())
    monkeypatch.setattr(_build_flavors, "_tuning_extra_overlays", lambda _cfg: [])
    monkeypatch.setattr(
        _build_flavors,
        "detect",
        lambda _cfg: SimpleNamespace(needs_repo_sync=False, needs_setup_env=False, needs_full_reinit=False),
    )
    return finish


@pytest.mark.parametrize(
    ("runner", "family", "expected"),
    [
        ("_run_byo_build", "generic", OTHER),
        ("_run_manifest_build", "nxp", OTHER),
        ("_run_manifest_build", "qcom", MACHINE),
    ],
)
def test_finish_build_gets_the_built_machine(
    monkeypatch: pytest.MonkeyPatch, runner: str, family: str, expected: str
) -> None:
    monkeypatch.setenv("KAS_MACHINE", OTHER)
    finish = _spy_finish(monkeypatch)
    ctx = _build_flavors._BuildCtx(
        overlay_source=MagicMock(),
        extra_overlays=[],
        bsp=MagicMock(),
        family=family,
        effective_show_layers=False,
        dry_run=False,
        keep_going=False,
        skip_sync=False,
    )

    getattr(_build_flavors, runner)(MagicMock(machine=MACHINE), MagicMock(), ctx)

    assert finish.call_args.args[3] == expected


@pytest.mark.parametrize(("exported", "expected"), [(None, MACHINE), (OTHER, OTHER)])
def test_bbsetup_finish_build_gets_the_built_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exported: str | None, expected: str
) -> None:
    if exported:
        monkeypatch.setenv("KAS_MACHINE", exported)
    finish = _spy_finish(monkeypatch)
    cfg = MagicMock(machine="generic", image="generic")
    for name, value in (
        ("resolve_global_config", lambda _request: cfg),
        ("_overlay_for", lambda _bsp: tmp_path / "o.yml"),
        ("translate_bbsetup_config", lambda *_a, **_k: {"machine": MACHINE}),
        ("write_bbsetup_yaml", MagicMock()),
        ("_open_run_logger", MagicMock()),
    ):
        monkeypatch.setattr(_build_flavors, name, value)
    ctx = _build_flavors._BbsetupCtx(
        machine=None,
        distro=None,
        image=None,
        clean=False,
        dry_run=False,
        keep_going=False,
        show_layers=False,
        sstate_mirror=None,
    )

    _build_flavors._run_bbsetup_build(tmp_path, ctx)

    assert finish.call_args.args[3] == expected


@pytest.mark.parametrize(("flag", "exported"), [(["--machine", "qemuarm64"], "qemuarm64"), ([], None)])
def test_the_machine_flag_of_a_kas_file_build_reaches_kas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: list[str], exported: str | None
) -> None:
    """kas only takes ``KAS_MACHINE``, so the flag is passed as that; without it the files decide."""
    kas = tmp_path / "my.yml"
    kas.write_text("header:\n  version: 14\nmachine: qemux86-64\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("bakar.commands._doctor_gate.run_all", lambda *_a, **_k: [])

    result = CliRunner().invoke(app, ["build", str(kas), *flag, "--dry-run"])

    assert result.exit_code == 0, result.output
    assert os.environ.get("KAS_MACHINE") == exported


@pytest.fixture
def timing_machines(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """Record the machine each timing baseline is looked up for."""
    seen: list[str] = []

    def fake_path(_bsp_root: Path, machine: str) -> Path:
        seen.append(machine)
        return tmp_path / "timings.json"

    monkeypatch.setattr(task_timings, "timings_path_for", fake_path)
    return seen


@pytest.fixture
def nxp_ctx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[KasBuildContext]:
    """A manifest build whose configured machine an exported ``KAS_MACHINE`` overrides; kas exits 1."""
    monkeypatch.setenv("KAS_MACHINE", OTHER)
    monkeypatch.setattr(kas_build, "_run_pty_with_ui", lambda *_a, **_k: kas_build._PtyOutcome(rc=1))
    monkeypatch.setattr(kas_build, "_capture_dependency_graph", lambda *_a, **_k: None)
    monkeypatch.setattr(kas_artifacts, "persist_run_artifacts", lambda *_a, **_k: None)
    cfg = make_build_config(workspace=tmp_path, machine=MACHINE, journal=True)
    cfg.bsp_root.mkdir(parents=True, exist_ok=True)
    kas_yaml = cfg.bsp_root / "build.yml"
    kas_yaml.write_text("header: {}\n")
    overlay = tmp_path / "bakar-tuning-nxp.yml"
    overlay.write_text("header: {}\n")
    with RunLogger(cfg.runs_dir) as log:
        yield KasBuildContext(cfg=cfg, log=log, kas_yaml=kas_yaml, overlay_source=overlay)


def test_failed_build_reports_and_times_the_built_machine(nxp_ctx: KasBuildContext, timing_machines: list[str]) -> None:
    assert kas_build.run_build(nxp_ctx) == 1

    assert timing_machines == [OTHER]
    assert json.loads((nxp_ctx.log.run_dir / "error-report.json").read_text())["machine"] == OTHER


def test_crashed_build_reports_the_built_machine(nxp_ctx: KasBuildContext, monkeypatch: pytest.MonkeyPatch) -> None:
    def crash(*_a: object, **_k: object) -> None:
        raise RuntimeError("wrapper crash")

    monkeypatch.setattr(kas_build, "_run_pty_with_ui", crash)

    with pytest.raises(RuntimeError, match="wrapper crash"):
        kas_build.run_build(nxp_ctx)

    assert json.loads((nxp_ctx.log.run_dir / "error-report.json").read_text())["machine"] == OTHER


def test_live_bitbake_times_the_built_machine(nxp_ctx: KasBuildContext, timing_machines: list[str]) -> None:
    kas_build.run_shell_live(nxp_ctx, "bitbake busybox")

    assert timing_machines == [OTHER]


def test_journal_records_name_the_built_machine(nxp_ctx: KasBuildContext, monkeypatch: pytest.MonkeyPatch) -> None:
    emitter = MagicMock()
    make_emitter = MagicMock(return_value=emitter)
    monkeypatch.setattr(kas_pty.journal, "JournalEmitter", make_emitter)
    monkeypatch.setattr(kas_env, "_build_env", lambda _cfg, **_kw: {})
    monkeypatch.setattr(kas_pty.build_stop, "stop_running_proc", lambda _proc: None)
    # The fake pid is not a process of ours; nothing may signal it.
    proc = SimpleNamespace(pid=424242, returncode=0, wait=lambda: 0, poll=lambda: 0)
    monkeypatch.setattr(kas_pty.subprocess, "Popen", lambda *_a, **_k: proc)

    kas_pty._run_pty_with_ui(
        kas_pty._PtyCtx(
            cmd=["true"],
            cfg=nxp_ctx.cfg,
            log=nxp_ctx.log,
            ui=BuildUIState(start_monotonic=1.0),
            stop_event=threading.Event(),
        )
    )

    assert make_emitter.call_args.args[0]["machine"] == OTHER
    event, message = emitter.send.call_args_list[0].args
    assert event == "build_start"
    assert f"machine={OTHER} " in message


@pytest.mark.parametrize("recorded", [True, False])
def test_insights_reads_the_baseline_of_the_recorded_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timing_machines: list[str], recorded: bool
) -> None:
    """The run's record decides, not the configuration or a ``KAS_MACHINE`` exported since."""
    runs_dir = tmp_path / "nxp" / "build" / "runs"
    with RunLogger(runs_dir) as log:
        if recorded:
            log.build_config("nxp", OTHER, "host", None)
    monkeypatch.setenv("KAS_MACHINE", "exported-later")
    cfg = make_build_config(workspace=tmp_path, machine=MACHINE)
    monkeypatch.setattr(insights, "resolve_run_config", lambda *_a, **_k: cfg)

    CliRunner().invoke(app, ["insights", "--workspace", str(tmp_path), "--timing"])

    assert timing_machines[:1] == [OTHER if recorded else MACHINE]


def _candidate(tmp_path: Path, name: str, machine: str) -> run_discovery.RunCandidate:
    """A run that recorded ``machine``, found through a config that names another one."""
    with RunLogger(tmp_path / "runs", run_id=name) as log:
        log.build_config("nxp", machine, "host", None)
        run_dir = log.run_dir
    root = run_discovery.RunRoot(
        bsp_root=tmp_path / "nxp", family="nxp", resolve_workspace=tmp_path, resolve_family="nxp"
    )
    return run_discovery.RunCandidate(
        run_dir=run_dir, root=root, cfg=make_build_config(workspace=tmp_path, machine="configured")
    )


@pytest.mark.parametrize("tty", [True, False])
@pytest.mark.parametrize("host_wide", [True, False])
def test_stop_lists_the_recorded_machines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_wide: bool, tty: bool
) -> None:
    runs = [_candidate(tmp_path, "20260617-120000", MACHINE), _candidate(tmp_path, "20260617-130000", OTHER)]
    monkeypatch.setattr(stop, "_is_tty", lambda: tty)
    monkeypatch.setattr(stop, "_host_wide_candidates", lambda: (runs, []))
    monkeypatch.setattr(run_discovery, "live_workspace_runs", lambda *_a, **_k: runs)
    monkeypatch.setattr(
        run_discovery, "enumerate_workspace_runs", lambda *_a, **_k: run_discovery.RunScan(candidates=runs, skipped=[])
    )
    stop_run = MagicMock()
    monkeypatch.setattr(stop.build_stop, "stop_run", stop_run)
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)
    (tmp_path / "ws" / "nxp").mkdir(parents=True)
    args = ["stop"] if host_wide else ["stop", "--workspace", str(tmp_path / "ws")]

    # 9 is no entry of the list, so nothing is stopped.
    result = CliRunner().invoke(app, args, input="9\n")

    assert result.exit_code == 1, result.output
    assert f"machine={MACHINE} " in result.output
    assert f"machine={OTHER} " in result.output
    assert "configured" not in result.output
    stop_run.assert_not_called()


def test_stop_confirmation_names_the_recorded_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(stop, "_is_tty", lambda: False)

    assert stop._confirm_host_wide(_candidate(tmp_path, "20260617-120000", OTHER)) is False

    assert f"machine={OTHER} " in capsys.readouterr().err


@pytest.mark.parametrize(("exported", "prefix"), [(None, ""), (OTHER, f"KAS_MACHINE={OTHER} "), ("from-the-stack", "")])
def test_failed_cve_report_hint_repeats_the_users_stack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exported: str | None, prefix: str
) -> None:
    """The hint carries every file the user named and none that bakar adds, quoted for the shell."""
    head = tmp_path / "my.yml"
    head.write_text(f"header:\n  version: 14\nmachine: {MACHINE}\n")
    feature = tmp_path / "cve check.yml"
    feature.write_text("header:\n  version: 14\nmachine: from-the-stack\n")
    monkeypatch.chdir(tmp_path)
    if exported:
        monkeypatch.setenv("KAS_MACHINE", exported)
    tuning = tmp_path / "bakar-tuning-extra.yml"
    monkeypatch.setattr(build, "_combine_overlays_with_tuning", lambda extras, _cfg: [*extras, tuning])
    monkeypatch.setattr(_doctor_gate, "_run_doctor_gate", MagicMock())
    for name in ("_make_kas_ctx", "step_kas", "step_override"):
        monkeypatch.setattr(_build_flavors, name, MagicMock())
    finish = MagicMock()
    monkeypatch.setattr(_build_flavors, "_finish_build", finish)

    result = CliRunner().invoke(app, ["build", "my.yml:cve check.yml", "--cve"])

    assert result.exit_code == 0, result.output
    request = finish.call_args.kwargs["cve"]
    assert request.extra_overlays == [feature, tuning]
    out = io.StringIO()
    monkeypatch.setattr(_post_build, "console", Console(file=out, width=80))
    monkeypatch.setattr(_post_build.cve_report, "has_cve_data", lambda _dir: True)
    monkeypatch.setattr(_post_build, "replace", lambda ctx, **_k: ctx)
    monkeypatch.setattr(_post_build.step_kas, "run_build", lambda *_a, **_k: 1)

    _post_build._generate_cve_report(finish.call_args.args[0], MagicMock(), request, MACHINE)

    assert f"`{prefix}bakar build '{head}:{feature}' -t avocado-cve-report`" in out.getvalue()
