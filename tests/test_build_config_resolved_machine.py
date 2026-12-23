"""A kas build records and reports the machine it really built.

The recorded ``build_config`` machine and the machine handed to
``_finish_build`` (artifacts path, CVE report) follow ``KAS_MACHINE`` over the
kas files. Qualcomm runs bitbake with its own ``MACHINE`` and keeps the
configured one.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from bakar.bsp_detect import machine_from_yaml
from bakar.cli import app
from bakar.commands import _build_flavors
from bakar.config import ResolveRequest, resolve
from bakar.observability import RunLogger, last_build_config
from bakar.steps.kas_build import _record_build_config

if TYPE_CHECKING:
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
    for name in ("_run_doctor_gate", "_make_kas_ctx", "step_kas", "step_override", "step_yaml", "step_qcom_build"):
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
    monkeypatch.setattr("bakar.commands._helpers.run_all", lambda *_a, **_k: [])

    result = CliRunner().invoke(app, ["build", str(kas), *flag, "--dry-run"])

    assert result.exit_code == 0, result.output
    assert os.environ.get("KAS_MACHINE") == exported
