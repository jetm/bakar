"""Tests for the ``bakar sync`` command.

The sync command does not call ``subprocess.run`` directly; it dispatches to
``bsp.sync_step`` which is bound at ``BspModel`` construction time to the
function references in ``bakar.steps.repo`` (NXP, ``init_and_sync``) and
``bakar.steps.ti_layertool`` (TI, ``populate``). Patching ``subprocess.run``
on those two step modules is the seam that keeps the dispatched argv
visible to the test.

The doctor pre-flight always runs now; an autouse fixture stubs ``run_all`` to
an empty pass list so these tests stay host-independent.
``workspace.detect`` is patched to a state that needs a sync (so the step
runs) but does not need a setup_env regenerate (so the second-half of
sync.py is skipped, avoiding the need to patch setup_env too).
"""

from __future__ import annotations

import functools
import subprocess
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
import typer

from bakar.bsp_model import get_model
from bakar.commands import app
from bakar.commands._build_flavors import (
    _preview_sync_and_setup,
    _sync_and_setup,
)
from bakar.commands.sync import _print_dry_run
from bakar.config import DEFAULT_QCOM_REPO_URL, DEFAULT_REPO_URL, BSPSpec, ResolveRequest
from bakar.config_resolve import resolve
from bakar.diagnostics import Severity, Status, check_manifest_consistency, run_all
from bakar.user_config import UserConfig
from bakar.vendor_config import VendorEntry
from bakar.workspace import WorkspaceState, detect, repo_url_difference

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner

    from bakar.config import BuildConfig
    from bakar.diagnostics import CheckResult

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _stub_doctor_checks():
    """Doctor always runs now; stub ``run_all`` to an empty (all-pass) list so these
    tests stay host-independent - real checks BLOCK on disk-free / git config."""
    with patch("bakar.commands._doctor_gate.run_all", return_value=[]):
        yield


def _state_needing_sync(family: str) -> WorkspaceState:
    """Build a WorkspaceState that forces sync but skips setup_env.

    ``needs_repo_sync`` requires ``not (repo_initialized and sources_populated)``;
    leaving both False fires the sync. ``needs_setup_env`` is
    ``needs_full_reinit or not bblayers_present``; with the manifest/branch
    fields aligned and bblayers_present=True the second-half setup_env path
    in ``sync.py`` is skipped.
    """
    return WorkspaceState(
        # Parametrized str passed where a Literal is declared.
        bsp_family=family,  # ty: ignore[invalid-argument-type]
        repo_initialized=False,
        sources_populated=False,
        bblayers_present=True,
        repo_manifest_include=None,
        repo_manifests_branch=None,
        requested_manifest="",
        requested_branch="",
        sha_drift=(),
    )


def _fake_completed(returncode: int = 0) -> MagicMock:
    """A stand-in for a ``subprocess.CompletedProcess`` with the given rc."""
    cp = MagicMock()
    cp.returncode = returncode
    cp.stdout = ""
    cp.stderr = ""
    return cp


def test_sync_nxp_dispatches_to_repo(
    runner: CliRunner,
    fake_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NXP sync must invoke the ``repo`` tool via ``bakar.steps.repo``.

    Asserts that the patched ``subprocess.run`` in ``bakar.steps.repo`` was
    called and that at least one call's argv begins with ``"repo"``. The
    ``check=True`` keyword means ``subprocess.run`` would raise on a non-zero
    return; the fake returns 0 so the step completes normally.
    """
    monkeypatch.chdir(fake_workspace)
    # Patch detect so it forces sync but skips setup_env. Patch at the
    # sync.py import site so other tests are unaffected.
    monkeypatch.setattr(
        "bakar.commands.sync.detect",
        lambda cfg: _state_needing_sync("nxp"),
    )

    with patch(
        "bakar.steps.repo.subprocess.run",
        return_value=_fake_completed(0),
    ) as mock_run:
        result = runner.invoke(
            app,
            ["sync", "--manifest", "imx-6.6.52-2.2.2.xml"],
        )

    assert result.exit_code == 0, result.output
    assert mock_run.call_count >= 1, "expected bakar.steps.repo.subprocess.run to fire"
    argv_first_tokens = [call.args[0][0] for call in mock_run.call_args_list if call.args]
    assert "repo" in argv_first_tokens, f"expected at least one `repo` invocation, got {argv_first_tokens!r}"


def test_sync_ti_dispatches_to_oe_layertool(
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TI sync must invoke oe-layertool, not ``repo``.

    Builds a TI-shaped workspace with the layertool script and config file
    that ``populate`` checks before calling ``subprocess.run``. Both step
    modules' ``subprocess.run`` symbols are the same stdlib reference, so
    a single ``patch("subprocess.run", ...)`` is enough; the assertion
    distinguishes the dispatched argv (``bash ./oe-layertool-setup.sh ...``
    for TI vs ``repo ...`` for NXP).
    """
    # TI workspace layout: marker + ti/ + oe-layertool script + config file.
    (tmp_path / ".bakar.toml").write_text("")
    ti_root = tmp_path / "ti"
    layertool_dir = ti_root / "oe-layertool"
    layertool_dir.mkdir(parents=True)
    (layertool_dir / "oe-layertool-setup.sh").write_text("#!/bin/sh\n")
    manifest_name = "processor-sdk-scarthgap-chromium-11.00.09.04-config_var01.txt"
    cfg_dir = layertool_dir / "configs" / "variscite"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / manifest_name).write_text("")
    monkeypatch.chdir(tmp_path)

    monkeypatch.setattr(
        "bakar.commands.sync.detect",
        lambda cfg: _state_needing_sync("ti"),
    )

    def _side(*args: Any, **kwargs: Any) -> MagicMock:
        # populate() verifies sources/oe-core/oe-init-build-env exists after
        # the script returns and raises otherwise; create it as a side effect
        # so the post-subprocess check passes.
        marker = ti_root / "sources" / "oe-core" / "oe-init-build-env"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("")
        return _fake_completed(0)

    with patch("bakar.steps.ti_layertool.subprocess.run", side_effect=_side) as mock_run:
        result = runner.invoke(
            app,
            ["sync", "--manifest", manifest_name],
        )

    assert result.exit_code == 0, result.output
    assert mock_run.call_count >= 1, "expected the TI subprocess.run to fire"
    # Confirm the dispatched argv is the layertool invocation, NOT `repo`.
    argv0_list = [call.args[0][0] for call in mock_run.call_args_list if call.args]
    assert "repo" not in argv0_list, f"TI subprocess argv must not start with `repo`, got {argv0_list!r}"
    # And confirm the layertool script was actually invoked.
    all_argv0_or_1 = [tok for call in mock_run.call_args_list if call.args for tok in call.args[0][:2]]
    assert any("oe-layertool-setup.sh" in tok for tok in all_argv0_or_1), (
        f"expected the TI layertool script in argv, got {all_argv0_or_1!r}"
    )


def test_sync_nxp_subprocess_failure_propagates(
    runner: CliRunner,
    fake_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing ``repo`` call must bubble a non-zero exit out of ``sync``.

    ``init_and_sync`` calls ``subprocess.run(..., check=True)``. With check=True
    a non-zero rc raises ``CalledProcessError``; the test simulates this by
    making the patched function raise directly. The sync command does not
    catch the exception, so Typer surfaces it as a non-zero exit.
    """
    import subprocess

    monkeypatch.chdir(fake_workspace)
    monkeypatch.setattr(
        "bakar.commands.sync.detect",
        lambda cfg: _state_needing_sync("nxp"),
    )

    def _boom(*args: Any, **kwargs: Any) -> None:
        raise subprocess.CalledProcessError(returncode=1, cmd=args[0] if args else "repo")

    with patch("bakar.steps.repo.subprocess.run", side_effect=_boom):
        result = runner.invoke(
            app,
            ["sync", "--manifest", "imx-6.6.52-2.2.2.xml"],
        )

    assert result.exit_code != 0, f"expected non-zero exit on subprocess failure, got 0 with output:\n{result.output}"


def test_sync_workspace_not_found_exits_nonzero(
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Running ``sync`` outside a workspace must exit non-zero.

    ``_workspace_from_cwd`` walks parents looking for a marker; a bare
    ``tmp_path`` has none, so the helper raises ``typer.Exit(2)``. The
    error message names the missing marker so the user knows how to fix.
    """
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(
        app,
        ["sync", "--manifest", "imx-6.6.52-2.2.2.xml"],
    )

    assert result.exit_code != 0, f"expected non-zero exit when no workspace marker exists, got 0:\n{result.output}"


def test_sync_dry_run_script_stdout(
    runner: CliRunner,
    fake_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--dry-run-script -`` writes a bash script to stdout and exits 0.

    The script must start with the shebang line and contain a provenance
    comment naming the bsp_family. No subprocess calls are made; the
    command exits before sync.
    """
    monkeypatch.chdir(fake_workspace)

    result = runner.invoke(
        app,
        ["sync", "--manifest", "imx-6.6.52-2.2.2.xml", "--dry-run-script", "-"],
    )

    assert result.exit_code == 0, result.output
    assert result.output.startswith("#!/usr/bin/env bash"), (
        f"expected shebang as first line, got:\n{result.output[:200]}"
    )
    assert "# bsp_family: nxp" in result.output, f"expected bsp_family comment in script, got:\n{result.output[:400]}"


def test_sync_dry_run_script_file(
    runner: CliRunner,
    fake_workspace: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--dry-run-script PATH`` writes the script to a file and exits 0.

    The command must not invoke any sync subprocess and the written file
    must contain the shebang header.
    """
    monkeypatch.chdir(fake_workspace)
    script_path = tmp_path / "sync.sh"

    result = runner.invoke(
        app,
        ["sync", "--manifest", "imx-6.6.52-2.2.2.xml", "--dry-run-script", str(script_path)],
    )

    assert result.exit_code == 0, result.output
    assert script_path.exists(), "expected script file to be written"
    content = script_path.read_text()
    assert content.startswith("#!/usr/bin/env bash"), f"expected shebang, got:\n{content[:200]}"


def test_sync_dry_run_script_nxp_contains_repo(
    runner: CliRunner,
    fake_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NXP ``--dry-run-script`` output must contain ``repo init``/``repo sync``.

    The sync step in the generated script branches on ``cfg.bsp_family``;
    for the NXP family the correct tool is ``repo``.
    """
    monkeypatch.chdir(fake_workspace)

    result = runner.invoke(
        app,
        ["sync", "--manifest", "imx-6.6.52-2.2.2.xml", "--dry-run-script", "-"],
    )

    assert result.exit_code == 0, result.output
    assert "repo init" in result.output, f"expected 'repo init' in script sync step, got:\n{result.output}"
    assert "repo sync" in result.output, f"expected 'repo sync' in script sync step, got:\n{result.output}"


def test_sync_dry_run_without_script_writes_no_file(
    runner: CliRunner,
    fake_workspace: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--dry-run`` (without ``--dry-run-script``) must not create a script file.

    The plain ``--dry-run`` flag calls ``_print_dry_run`` and exits; it must
    never write any file to the workspace.
    """
    monkeypatch.chdir(fake_workspace)
    before = set((fake_workspace).rglob("*.sh"))

    result = runner.invoke(
        app,
        ["sync", "--manifest", "imx-6.6.52-2.2.2.xml", "--dry-run"],
    )

    after = set((fake_workspace).rglob("*.sh"))
    assert result.exit_code == 0, result.output
    assert after == before, f"unexpected script file(s) written: {after - before}"


def test_sync_dry_run_preview_goes_to_stderr_not_stdout(
    runner: CliRunner,
    fake_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``command: ...`` preview line is human-facing prose, so it must land
    on stderr and leave stdout empty - ``bakar sync --dry-run > payload`` must
    produce an empty file, matching the invariant ``commands/_app.py`` states
    for every other command's human-readable output.

    Also pins the preview as a single VERBATIM line: this command string is
    long enough to hard-wrap under Rich's console width, and a console.print
    regression would break it across lines mid-flag - a bare
    ``"command:" in result.stderr`` substring check would not catch that."""
    monkeypatch.chdir(fake_workspace)

    result = runner.invoke(
        app,
        ["sync", "--manifest", "imx-6.6.52-2.2.2.xml", "--dry-run"],
    )

    assert result.exit_code == 0, result.output
    assert result.stdout == "", f"expected stdout empty, got: {result.stdout!r}"
    lines = result.stderr.splitlines()
    assert len(lines) == 1, f"expected exactly 1 unwrapped line, got: {result.stderr!r}"
    assert lines[0].startswith("command: ") and lines[0].endswith("--no-clone-bundle"), (
        f"expected an unwrapped 'command: ...' line, got: {lines[0]!r}"
    )


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        ("https://user:pw@git.example/m.git", "https://***@git.example/m.git"),
        ("https://git.example/m.git", "https://git.example/m.git"),
    ],
)
def test_sync_dry_run_masks_repo_url_credentials(
    runner: CliRunner,
    fake_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    shown: str,
) -> None:
    """The preview prints the ``repo init`` URL without its user name and password."""
    monkeypatch.chdir(fake_workspace)
    monkeypatch.setenv("BAKAR_REPO_URL", url)
    # A manifest mismatch forces a re-init, so the preview contains ``repo init``.
    stale = replace(_state_needing_sync("nxp"), repo_manifest_include="old.xml")
    monkeypatch.setattr("bakar.commands.sync.detect", lambda cfg: stale)

    result = runner.invoke(
        app,
        ["sync", "--manifest", "imx-6.6.52-2.2.2.xml", "--dry-run"],
    )

    assert result.exit_code == 0, result.output
    assert f"repo init -u {shown} -b " in result.stderr
    assert "user:pw" not in result.output


@pytest.mark.parametrize("initialized", [False, True])
def test_sync_dry_run_nxp_previews_repo_init_only_without_a_repo_dir(
    runner: CliRunner,
    fake_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    initialized: bool,
) -> None:
    """The real sync runs ``repo init`` when ``.repo/`` is missing, so the preview lists it."""
    monkeypatch.chdir(fake_workspace)
    monkeypatch.setenv("NPROC", "4")
    if initialized:
        # A readable manifest that matches the request: initialized, not broken.
        unpopulated = replace(_state_needing_sync("nxp"), repo_initialized=True, repo_manifest_include="")
        monkeypatch.setattr("bakar.commands.sync.detect", lambda cfg: unpopulated)

    result = runner.invoke(app, ["sync", "--manifest", "imx-6.6.52-2.2.2.xml", "--dry-run"])

    assert result.exit_code == 0, result.output
    cd = f"command: cd {fake_workspace / 'nxp'} && "
    sync_cmd = "repo sync -j 4 --force-sync --no-clone-bundle"
    if initialized:
        assert result.stderr.splitlines() == [f"{cd}{sync_cmd}"]
    else:
        assert result.stderr.startswith(f"{cd}repo init -u ")
        assert result.stderr.endswith(f" -m imx-6.6.52-2.2.2.xml --config-name && {sync_cmd}\n")


_QCOM_MANIFEST = "qcom-6.6.119-QLI.1.8-Ver.1.1_qim-product-sdk-2.3.1.xml"


def _qcom_repo(workspace: Path, *, manifest: str = _QCOM_MANIFEST, populated: bool = True) -> Path:
    """An initialized ``<ws>/qcom`` tracking ``manifest``; return that directory."""
    root = workspace / "qcom"
    (root / ".repo" / "manifests.git").mkdir(parents=True)
    (root / ".repo" / "manifest.xml").write_text(f'<manifest><include name="{manifest}"/></manifest>\n')
    (root / ".repo" / "manifests.git" / "config").write_text("\tmerge = refs/heads/qcom-linux-scarthgap\n")
    (root / ".repo" / "manifests").mkdir()
    (root / ".repo" / "manifests" / manifest).write_text("<manifest/>\n")
    if populated:
        (root / "layers" / "poky").mkdir(parents=True)
        (root / "layers" / "poky" / "oe-init-build-env").write_text("")
    return root


@pytest.mark.parametrize("initialized", [False, True])
def test_sync_dry_run_qualcomm_previews_repo_in_the_qcom_dir(
    runner: CliRunner,
    fake_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    initialized: bool,
) -> None:
    """Qualcomm syncs with ``repo`` in ``<ws>/qcom``; ``repo init`` runs only when ``.repo/`` is missing."""
    monkeypatch.chdir(fake_workspace)
    monkeypatch.setenv("NPROC", "4")
    if initialized:
        _qcom_repo(fake_workspace, populated=False)

    result = runner.invoke(app, ["sync", "--manifest", _QCOM_MANIFEST, "--dry-run"])

    assert result.exit_code == 0, result.output
    init = f"repo init -u https://github.com/quic-yocto/qcom-manifest -b qcom-linux-scarthgap -m {_QCOM_MANIFEST} && "
    sync_cmd = "repo sync -j 4 --force-sync --no-clone-bundle"
    steps = sync_cmd if initialized else init + sync_cmd
    assert result.stderr.splitlines() == [f"command: cd {fake_workspace / 'qcom'} && {steps}"]


@pytest.mark.parametrize("command", ["sync", "build"])
def test_qualcomm_dry_run_script_is_refused(
    runner: CliRunner,
    fake_workspace: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    """Neither command writes a script for Qualcomm; both say why and exit 2."""
    monkeypatch.chdir(fake_workspace)
    script_path = tmp_path / "out.sh"

    result = runner.invoke(app, [command, "--manifest", _QCOM_MANIFEST, "--dry-run-script", str(script_path)])

    assert result.exit_code == 2, result.output
    assert "Qualcomm" in result.output
    assert not script_path.exists()


def test_sync_ctx_carries_every_flag_unchanged(
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every _SyncCtx field equals the flag ``sync()`` was invoked with.

    Packing ten CLI parameters into a context is wrong in a way nothing else
    here sees: transpose two fields or drop one and the command still runs,
    ``--help`` is unchanged, and every other test stays green. This one
    captures the context object and compares it field-by-field against a flag
    set where no value is the default."""
    import dataclasses

    import bakar.commands.sync as sync_mod

    ws_dir = tmp_path / "ctx-workspace"
    ws_dir.mkdir()

    captured: list[object] = []
    monkeypatch.setattr(sync_mod, "_sync_impl", captured.append)

    result = runner.invoke(
        app,
        [
            "sync",
            "--machine",
            "ctx-machine",
            "--distro",
            "ctx-distro",
            "--image",
            "ctx-image",
            "--manifest",
            "ctx-manifest.xml",
            "--branch",
            "ctx-branch",
            "--clean",
            "--workspace",
            str(ws_dir),
            "--show-layers",
            "--dry-run",
            "--dry-run-script",
            "ctx-script.sh",
        ],
    )

    assert result.exit_code == 0, result.output
    assert len(captured) == 1, f"expected one ctx, got {len(captured)}"
    ctx = captured[0]

    expected = {
        "machine": "ctx-machine",
        "distro": "ctx-distro",
        "image": "ctx-image",
        "manifest": "ctx-manifest.xml",
        "branch": "ctx-branch",
        "clean": True,
        "workspace": ws_dir.resolve(),
        "show_layers": True,
        "dry_run": True,
        "dry_run_script": "ctx-script.sh",
    }
    for field, want in expected.items():
        assert getattr(ctx, field) == want, f"_SyncCtx.{field}: expected {want!r}, got {getattr(ctx, field)!r}"
    # Guards against a field being added to the dataclass but left unasserted.
    # dataclasses.fields() needs a dataclass; the value is typed `object`.
    assert {f.name for f in dataclasses.fields(ctx)} == set(expected)  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize(
    ("flag", "field"),
    [
        ("--clean", "clean"),
        ("--show-layers", "show_layers"),
        ("--dry-run", "dry_run"),
    ],
)
def test_sync_ctx_sets_only_the_flag_passed(
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
    flag: str,
    field: str,
) -> None:
    """One boolean at a time: the named field is set and its neighbours are not.

    The all-flags test above gives every boolean the same value, so a
    transposition between two of them is invisible to it. Passing exactly one
    boolean flag per case makes the values differ, which is what catches a
    swapped pair."""
    import dataclasses

    import bakar.commands.sync as sync_mod

    bool_fields = [f.name for f in dataclasses.fields(sync_mod._SyncCtx) if f.type == "bool"]
    assert field in bool_fields, f"{field} is not a bool field of _SyncCtx"

    captured: list[object] = []
    monkeypatch.setattr(sync_mod, "_sync_impl", captured.append)

    result = runner.invoke(app, ["sync", flag])

    assert result.exit_code == 0, result.output
    assert len(captured) == 1, f"expected one ctx, got {len(captured)}"
    ctx = captured[0]

    for name in bool_fields:
        want = name == field
        assert getattr(ctx, name) is want, (
            f"passing {flag} should set only {field}: _SyncCtx.{name} is {getattr(ctx, name)!r}"
        )


@pytest.mark.parametrize(
    ("family", "expected"),
    [("nxp", "repo_sync"), ("ti", "ti_layertool")],
)
def test_sync_skip_label_follows_family(monkeypatch: pytest.MonkeyPatch, family: str, expected: str) -> None:
    """A skipped sync step is labelled repo_sync for nxp, ti_layertool for ti; qcom never skips."""
    from bakar.commands.sync import _run_sync_body

    synced = replace(
        _state_needing_sync(family),
        repo_initialized=True,
        sources_populated=True,
        repo_manifest_include="m.xml",
        requested_manifest="m.xml",
    )
    monkeypatch.setattr("bakar.commands.sync.detect", lambda cfg: synced)
    monkeypatch.setattr("bakar.commands._doctor_gate._run_doctor_gate", lambda *a, **k: None)
    log = MagicMock()
    _run_sync_body(MagicMock(), log, bsp=MagicMock(), family=family, effective_show_layers=False)
    skipped = [c.args[0] for c in log.step_skip.call_args_list]
    assert expected in skipped


def test_sync_clean_refuses_when_a_peer_holds_the_marker(
    runner: CliRunner,
    fake_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``sync --clean`` reaches the live-build gate: no sync starts, the build dir survives."""
    from bakar import lock_gate

    build_dir = fake_workspace / "nxp" / "build"
    (build_dir / "tmp").mkdir(parents=True)
    marker = build_dir / ".bakar-lock-marker"
    refusal = lock_gate.LockRefusal(reason="peer-held", host="pc2", marker=marker)
    monkeypatch.setattr("bakar.lock_gate.lock_mutation_guard", lambda c: refusal)
    monkeypatch.chdir(fake_workspace)
    monkeypatch.setattr("bakar.commands.sync.detect", lambda cfg: _state_needing_sync("nxp"))

    with patch("bakar.steps.repo.subprocess.run", return_value=_fake_completed(0)) as mock_run:
        result = runner.invoke(app, ["sync", "--manifest", "imx-6.6.52-2.2.2.xml", "--clean"])

    assert result.exit_code == 1, result.output
    assert "pc2" in result.output
    assert mock_run.call_count == 0
    assert (build_dir / "tmp").is_dir()


# ---------------------------------------------------------------------------
# kas form: ``bakar sync <meta-avocado kas file>`` moves clones onto their pins
# ---------------------------------------------------------------------------

_PIN_URL = "https://example.invalid/repo-a.git"


def _git(*args: str) -> str:
    import os
    import subprocess

    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
    ident = ["-c", "user.email=t@example.invalid", "-c", "user.name=t"]
    done = subprocess.run(["git", *ident, *args], check=True, capture_output=True, text=True, env=env)
    return done.stdout.strip()


def _pinned_clone(ws: Path, name: str = "repo-a") -> tuple[Path, str, str]:
    """A clone under ``ws`` sitting at an old commit; returns (path, old sha, pin sha)."""
    repo = ws / name
    _git("init", "-q", "-b", "main", str(repo))
    (repo / "f").write_text("old")
    _git("-C", str(repo), "add", "-A")
    _git("-C", str(repo), "commit", "-q", "-m", "old")
    old = _git("-C", str(repo), "rev-parse", "HEAD")
    (repo / "f").write_text("new")
    _git("-C", str(repo), "commit", "-q", "-am", "new")
    pin = _git("-C", str(repo), "rev-parse", "HEAD")
    _git("-C", str(repo), "checkout", "-q", "--detach", old)
    return repo, old, pin


def _patch_pins(monkeypatch: pytest.MonkeyPatch, pin: str, release: str = "wrynose") -> None:
    from bakar.steps import kas_pins

    repos = {"repo-a": {"url": _PIN_URL, "commit": pin, "path": "repo-a"}}
    monkeypatch.setattr(kas_pins, "probe_pins", lambda _yaml, _checkout: (release, repos))


def _norm(text: str) -> str:
    return " ".join(text.split())


def test_sync_kas_moves_local_workspace(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    lay = meta_avocado_worktree_layout
    repo, _old, pin = _pinned_clone(lay.ws)
    _patch_pins(monkeypatch, pin)
    monkeypatch.setenv("BAKAR_REPO_POLICY", "reuse")

    result = runner.invoke(app, ["sync", str(lay.kas_yaml), "-w", str(lay.ws)])

    assert result.exit_code == 0, result.output
    assert "MOVED repo-a" in _norm(result.output)
    assert _git("-C", str(repo), "rev-parse", "HEAD") == pin


def test_sync_kas_dry_run_changes_nothing(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    lay = meta_avocado_worktree_layout
    repo, old, pin = _pinned_clone(lay.ws)
    _patch_pins(monkeypatch, pin)
    monkeypatch.setenv("BAKAR_REPO_POLICY", "reuse")

    result = runner.invoke(app, ["sync", str(lay.kas_yaml), "-w", str(lay.ws), "--dry-run"])

    assert result.exit_code == 0, result.output
    assert f"repo-a: would move to {pin[:12]}" in _norm(result.output)
    assert "would still block" not in _norm(result.output)
    assert _git("-C", str(repo), "rev-parse", "HEAD") == old
    assert not (lay.ws / ".bakar").exists()


def test_sync_kas_dry_run_exits_1_when_a_dirty_bitbake_at_its_pin_would_still_block(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dry run predicts the real sync's post-sync re-check, exit code included."""
    from bakar.steps import kas_pins

    lay = meta_avocado_worktree_layout
    repo, _old, pin = _pinned_clone(lay.ws, "bitbake")
    _git("-C", str(repo), "checkout", "-q", "--detach", pin)
    (repo / "f").write_text("local edit")
    repos = {"bitbake": {"url": _PIN_URL, "commit": pin, "path": "bitbake"}}
    monkeypatch.setattr(kas_pins, "probe_pins", lambda _yaml, _checkout: ("wrynose", repos))

    dry = runner.invoke(app, ["sync", str(lay.kas_yaml), "-w", str(lay.ws), "--dry-run"])
    real = runner.invoke(app, ["sync", str(lay.kas_yaml), "-w", str(lay.ws)])

    out = _norm(dry.output)
    assert dry.exit_code == 1, dry.output
    assert "bitbake: already at its pin (has local changes)" in out
    assert "after the sync 1 repository would still block a build, and bakar sync cannot clear it:" in out
    assert f"bitbake ({repo}): off its pin or has local changes" in out
    assert real.exit_code == dry.exit_code, real.output


def _frozen_bitbake_and_dirty_core(ws: Path) -> dict:
    """A clean bitbake at its pin and an openembedded-core at its pin with a local edit."""
    bitbake, _old, bb_pin = _pinned_clone(ws, "bitbake")
    _git("-C", str(bitbake), "checkout", "-q", "--detach", bb_pin)
    core, _old, core_pin = _pinned_clone(ws, "openembedded-core")
    _git("-C", str(core), "checkout", "-q", "--detach", core_pin)
    (core / "f").write_text("local edit")
    return {
        "bitbake": {"url": _PIN_URL, "commit": bb_pin, "path": "bitbake"},
        "openembedded-core": {"url": _PIN_URL, "commit": core_pin, "path": "openembedded-core"},
    }


@pytest.mark.parametrize("dry_run", [False, True])
def test_sync_kas_pairs_core_with_bitbake_on_a_host_build(
    runner: CliRunner,
    meta_avocado_worktree_layout,
    monkeypatch: pytest.MonkeyPatch,
    dry_run: bool,
) -> None:
    """A build pairs a dirty openembedded-core with bitbake, so the re-check and the dry run do too."""
    from bakar.steps import kas_pins

    lay = meta_avocado_worktree_layout
    repos = _frozen_bitbake_and_dirty_core(lay.ws)
    monkeypatch.setattr(kas_pins, "probe_pins", lambda _yaml, _checkout: ("wrynose", repos))

    argv = ["sync", str(lay.kas_yaml), "-w", str(lay.ws), *(["--dry-run"] if dry_run else [])]
    result = runner.invoke(app, argv)

    assert result.exit_code == 0, result.output
    core = lay.ws / "openembedded-core"
    assert f"openembedded-core ({core}): off its pin or has local changes" not in _norm(result.output)


def test_sync_kas_output_replaces_control_characters(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kas key carrying an escape sequence cannot rewrite earlier terminal lines."""
    from bakar.steps import kas_pins

    lay = meta_avocado_worktree_layout
    repos = {"repo-\x1b[2Kb": {"url": _PIN_URL, "path": "repo-b"}}
    monkeypatch.setattr(kas_pins, "probe_pins", lambda _yaml, _checkout: ("wrynose", repos))

    result = runner.invoke(app, ["sync", str(lay.kas_yaml), "-w", str(lay.ws), "--dry-run"])

    assert "repo-?[2Kb: no commit pin" in result.output
    assert "\x1b" not in result.output


def test_sync_kas_exits_1_when_a_dirty_bitbake_at_its_pin_still_blocks_the_build(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bakar.steps import kas_pins

    lay = meta_avocado_worktree_layout
    repo, _old, pin = _pinned_clone(lay.ws, "bitbake")
    _git("-C", str(repo), "checkout", "-q", "--detach", pin)
    (repo / "f").write_text("local edit")
    repos = {"bitbake": {"url": _PIN_URL, "commit": pin, "path": "bitbake"}}
    monkeypatch.setattr(kas_pins, "probe_pins", lambda _yaml, _checkout: ("wrynose", repos))

    result = runner.invoke(app, ["sync", str(lay.kas_yaml), "-w", str(lay.ws)])

    out = _norm(result.output)
    assert result.exit_code == 1, result.output
    assert "AT PIN bitbake (has local changes)" in out
    assert "1 repository still blocks a build" in out
    assert f"bitbake ({repo}): off its pin or has local changes" in out
    assert out.index("still blocks") < out.index("batch complete")
    assert (repo / "f").read_text() == "local edit"


def test_sync_kas_dirty_clone_a_build_tolerates_does_not_fail_the_sync(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    lay = meta_avocado_worktree_layout
    repo, _old, pin = _pinned_clone(lay.ws)
    _git("-C", str(repo), "checkout", "-q", "--detach", pin)
    (repo / "f").write_text("local edit")
    _patch_pins(monkeypatch, pin)

    result = runner.invoke(app, ["sync", str(lay.kas_yaml), "-w", str(lay.ws)])

    assert result.exit_code == 0, result.output
    assert "AT PIN repo-a (has local changes)" in _norm(result.output)
    assert "still block" not in _norm(result.output)


def test_sync_kas_dry_run_names_an_entry_without_a_pin(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bakar.steps import kas_pins

    lay = meta_avocado_worktree_layout
    repos = {"repo-b": {"url": _PIN_URL, "path": "repo-b"}}
    monkeypatch.setattr(kas_pins, "probe_pins", lambda _yaml, _checkout: ("wrynose", repos))

    result = runner.invoke(app, ["sync", str(lay.kas_yaml), "-w", str(lay.ws), "--dry-run"])

    # A build refuses an entry without a pin and sync cannot give it one, so the dry run fails as the sync does.
    assert result.exit_code == 1, result.output
    assert "repo-b: no commit pin" in _norm(result.output)
    assert "1 repository would still block a build" in _norm(result.output)


def test_sync_kas_on_runs_script_on_host(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from bakar.steps import dispatch_ssh, remote_dispatch
    from bakar.user_config import UserConfig

    lay = meta_avocado_worktree_layout
    repo, _old, pin = _pinned_clone(lay.ws)
    _patch_pins(monkeypatch, pin)
    cfg = UserConfig(workspaces_releases={"wrynose": str(lay.ws)})
    monkeypatch.setattr("bakar.commands._app.load_user_config", lambda *a, **k: cfg)
    checked: list[tuple] = []
    monkeypatch.setattr(remote_dispatch, "check_remote_workspace", lambda *a: checked.append(a))
    scripts: list[str] = []

    def fake_ssh(host: str, script: str, **_kw) -> subprocess.CompletedProcess:
        scripts.append(script)
        return subprocess.run(["bash", "-s"], input=script, capture_output=True, text=True, check=False)

    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", fake_ssh)

    result = runner.invoke(app, ["sync", str(lay.kas_yaml), "--on", "pc2"])

    assert result.exit_code == 0, result.output
    assert checked == [("pc2", str(lay.ws), "wrynose")]
    # The sync itself, then a read-only probe that re-checks what still blocks a build.
    assert len(scripts) == 2
    assert "BAKAR_SYNC" in scripts[0]
    assert "BAKAR_PIN" in scripts[1]
    assert "MOVED repo-a" in _norm(result.output)
    assert _git("-C", str(repo), "rev-parse", "HEAD") == pin


@pytest.mark.parametrize(
    "flag",
    [
        ["--machine", "m"],
        ["--distro", "d"],
        ["--image", "i"],
        ["--manifest", "x.xml"],
        ["--branch", "b"],
        ["--clean"],
        ["--show-layers"],
        ["--dry-run-script", "-"],
    ],
)
def test_sync_kas_conflicts_refused(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch, flag: list[str]
) -> None:
    lay = meta_avocado_worktree_layout
    _patch_pins(monkeypatch, "0" * 40)

    result = runner.invoke(app, ["sync", str(lay.kas_yaml), "-w", str(lay.ws), *flag])

    assert result.exit_code == 2, result.output
    assert flag[0] in _norm(result.output)
    assert not (lay.ws / ".bakar").exists()


def test_sync_non_meta_avocado_kas_refused(runner: CliRunner, tmp_path: Path) -> None:
    kas = tmp_path / "other" / "my.yml"
    kas.parent.mkdir()
    kas.write_text("header:\n  version: 14\nmachine: qemux86-64\n")

    result = runner.invoke(app, ["sync", str(kas), "-w", str(tmp_path)])

    assert result.exit_code == 2, result.output
    assert "supports meta-avocado release workspaces only" in _norm(result.output)
    assert not (tmp_path / ".bakar").exists()


def test_sync_on_missing_workspace_refused(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bakar.steps import dispatch_ssh, remote_dispatch
    from bakar.user_config import UserConfig

    lay = meta_avocado_worktree_layout
    _patch_pins(monkeypatch, "0" * 40)
    cfg = UserConfig(workspaces_releases={"wrynose": str(lay.ws)})
    monkeypatch.setattr("bakar.commands._app.load_user_config", lambda *a, **k: cfg)

    def missing(host: str, workspace: str, release: str) -> None:
        raise remote_dispatch.DispatchError(f"the release workspace {workspace} does not exist on {host}")

    monkeypatch.setattr(remote_dispatch, "check_remote_workspace", missing)
    ran: list[str] = []
    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", lambda *a, **k: ran.append("ssh"))

    result = runner.invoke(app, ["sync", str(lay.kas_yaml), "--on", "pc2"])

    # A host that cannot be checked is not a usage error.
    assert result.exit_code == 1, result.output
    assert "does not exist on pc2" in _norm(result.output)
    assert ran == []


def _invoke_dry_and_real(runner: CliRunner, lay) -> tuple:
    dry = runner.invoke(app, ["sync", str(lay.kas_yaml), "-w", str(lay.ws), "--dry-run"])
    real = runner.invoke(app, ["sync", str(lay.kas_yaml), "-w", str(lay.ws)])
    return dry, real


def test_sync_kas_dry_run_exits_1_for_a_clone_the_sync_would_leave_dirty(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    lay = meta_avocado_worktree_layout
    repo, _old, pin = _pinned_clone(lay.ws)
    (repo / "f").write_text("local edit")
    _patch_pins(monkeypatch, pin)
    monkeypatch.setenv("BAKAR_REPO_POLICY", "reuse")

    dry, real = _invoke_dry_and_real(runner, lay)

    assert "repo-a: left alone because of local changes" in _norm(dry.output)
    assert "LEFT repo-a" in _norm(real.output)
    assert (dry.exit_code, real.exit_code) == (1, 1), (dry.output, real.output)


def test_sync_kas_dry_run_exits_1_for_a_rejected_entry(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bakar.steps import kas_pins

    lay = meta_avocado_worktree_layout
    _repo, _old, pin = _pinned_clone(lay.ws)
    repos = {"repo-a": {"url": "-evil", "commit": pin, "path": "repo-a"}}
    monkeypatch.setattr(kas_pins, "probe_pins", lambda _yaml, _checkout: ("wrynose", repos))
    monkeypatch.setenv("BAKAR_REPO_POLICY", "reuse")

    dry, real = _invoke_dry_and_real(runner, lay)

    assert "repo-a: cannot be synced (url begins with '-')" in _norm(dry.output)
    assert (dry.exit_code, real.exit_code) == (1, 1), (dry.output, real.output)


def test_sync_kas_abbreviated_pin_already_at_its_commit_is_at_pin(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    lay = meta_avocado_worktree_layout
    repo, _old, pin = _pinned_clone(lay.ws)
    _git("-C", str(repo), "checkout", "-q", "--detach", pin)
    _patch_pins(monkeypatch, pin[:12])
    monkeypatch.setenv("BAKAR_REPO_POLICY", "reuse")

    dry, real = _invoke_dry_and_real(runner, lay)

    # Only git in the clone can tell whether the prefix names one commit, so the dry run claims no more.
    assert "repo-a: HEAD starts with its abbreviated pin, which a dry run cannot resolve" in _norm(dry.output)
    assert "already at its pin" not in dry.output
    assert "AT PIN repo-a" in _norm(real.output)
    assert (dry.exit_code, real.exit_code) == (0, 0), (dry.output, real.output)


def test_sync_kas_dry_run_checks_an_abbreviated_pin_before_local_changes(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    lay = meta_avocado_worktree_layout
    repo, old, pin = _pinned_clone(lay.ws)
    (repo / "f").write_text("dirty")
    _patch_pins(monkeypatch, pin[:12])
    monkeypatch.setenv("BAKAR_REPO_POLICY", "reuse")

    dry, real = _invoke_dry_and_real(runner, lay)

    # The script checks the pin's length before the clone's state, and the dry run says what it will.
    assert "repo-a: cannot be synced (pin is not a full 40-character commit id)" in _norm(dry.output)
    assert "FAIL repo-a pin is not a full 40-character commit id" in _norm(real.output)
    assert (dry.exit_code, real.exit_code) == (1, 1), (dry.output, real.output)
    assert _git("-C", str(repo), "rev-parse", "HEAD") == old


def test_sync_kas_abbreviated_pin_off_its_commit_is_not_moved(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    lay = meta_avocado_worktree_layout
    repo, old, pin = _pinned_clone(lay.ws)
    _patch_pins(monkeypatch, pin[:12])
    monkeypatch.setenv("BAKAR_REPO_POLICY", "reuse")

    dry, real = _invoke_dry_and_real(runner, lay)

    assert "repo-a: cannot be synced (pin is not a full 40-character commit id)" in _norm(dry.output)
    assert "FAIL repo-a pin is not a full 40-character commit id" in _norm(real.output)
    assert (dry.exit_code, real.exit_code) == (1, 1), (dry.output, real.output)
    assert _git("-C", str(repo), "rev-parse", "HEAD") == old


def test_sync_on_with_workspace_option_refused(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    lay = meta_avocado_worktree_layout
    _patch_pins(monkeypatch, "0" * 40)

    result = runner.invoke(app, ["sync", str(lay.kas_yaml), "--on", "pc2", "-w", str(lay.ws)])

    assert result.exit_code == 2, result.output
    assert "-w cannot be combined with --on" in _norm(result.output)


def test_sync_on_without_kas_refused(runner: CliRunner) -> None:
    result = runner.invoke(app, ["sync", "--on", "pc2"])

    assert result.exit_code == 2, result.output
    assert "--on needs a kas file" in _norm(result.output)


# ---------------------------------------------------------------------------
# bakar sync --revert
# ---------------------------------------------------------------------------


def _revert_record(ws: Path, repo: Path, head: str, branch: str = "main") -> Path:
    record_dir = ws / ".bakar" / "sync-revert"
    record_dir.mkdir(parents=True)
    record = record_dir / "20260101-000000-1.tsv"
    record.write_text(f"repo-a\t{repo}\t{head}\t{branch}\n")
    return record


def test_sync_revert_restores_local(runner: CliRunner, tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    repo, _old, pin = _pinned_clone(ws)
    record = _revert_record(ws, repo, pin)

    result = runner.invoke(app, ["sync", "--revert", str(record)])

    assert result.exit_code == 0, result.output
    out = _norm(result.output)
    assert "RESTORED line 1" in out
    assert "batch complete: 1/1" in out
    assert _git("-C", str(repo), "rev-parse", "HEAD") == pin
    assert _git("-C", str(repo), "symbolic-ref", "--short", "HEAD") == "main"


def test_sync_revert_on_host(runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from bakar.steps import dispatch_ssh

    ws = tmp_path / "ws"
    ws.mkdir()
    repo, _old, pin = _pinned_clone(ws)
    record = _revert_record(ws, repo, pin)
    seen: list[str] = []

    def fake_ssh(host: str, script: str, **_kw) -> subprocess.CompletedProcess:
        seen.append(host)
        return subprocess.run(["bash", "-s"], input=script, capture_output=True, text=True, check=False)

    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", fake_ssh)

    result = runner.invoke(app, ["sync", "--revert", str(record), "--on", "pc2"])

    assert result.exit_code == 0, result.output
    assert seen == ["pc2"]
    assert "RESTORED line 1" in _norm(result.output)
    assert _git("-C", str(repo), "rev-parse", "HEAD") == pin


def test_sync_revert_refuses_path_outside_sync_revert_dir(runner: CliRunner, tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    repo, old, pin = _pinned_clone(ws)
    stray = ws / "record.tsv"
    stray.write_text(f"repo-a\t{repo}\t{pin}\tmain\n")

    result = runner.invoke(app, ["sync", "--revert", str(stray)])

    assert result.exit_code == 2, result.output
    assert "sync-revert" in _norm(result.output)
    assert _git("-C", str(repo), "rev-parse", "HEAD") == old


@pytest.mark.parametrize(
    "extra",
    [["--dry-run"], ["--machine", "m"], ["--clean"], ["--dry-run-script", "-"]],
)
def test_sync_revert_conflicts_refused(runner: CliRunner, tmp_path: Path, extra: list[str]) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    repo, old, pin = _pinned_clone(ws)
    record = _revert_record(ws, repo, pin)

    result = runner.invoke(app, ["sync", "--revert", str(record), *extra])
    with_kas = runner.invoke(app, ["sync", "some.yml", "--revert", str(record)])

    assert result.exit_code == 2, result.output
    assert extra[0] in _norm(result.output)
    assert with_kas.exit_code == 2, with_kas.output
    assert _git("-C", str(repo), "rev-parse", "HEAD") == old


def test_sync_revert_refuses_workspace_option(runner: CliRunner, tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    repo, old, pin = _pinned_clone(ws)
    record = _revert_record(ws, repo, pin)

    result = runner.invoke(app, ["sync", "--revert", str(record), "-w", str(ws)])

    assert result.exit_code == 2, result.output
    assert "-w" in _norm(result.output)
    assert _git("-C", str(repo), "rev-parse", "HEAD") == old


def test_sync_revert_on_host_refuses_a_relative_record(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a host a relative record resolves against the login directory, so it is refused."""
    from bakar.steps import pin_sync

    ran: list[str] = []
    monkeypatch.setattr(pin_sync, "run_host", lambda host, script: ran.append(host) or (0, "", ""))

    result = runner.invoke(app, ["sync", "--revert", "ws/.bakar/sync-revert/r.tsv", "--on", "pc2"])

    assert result.exit_code == 2, result.output
    assert "--revert FILE on a host must be an absolute path" in _norm(result.output)
    assert ran == []


def test_sync_revert_refuses_option_like_host(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bakar.steps import pin_sync

    ran: list[str] = []
    monkeypatch.setattr(pin_sync, "run_host", lambda host, script: ran.append(host) or (0, "", ""))
    record = tmp_path / ".bakar" / "sync-revert" / "r.tsv"

    result = runner.invoke(app, ["sync", "--revert", str(record), "--on=-oProxyCommand=x"])

    assert result.exit_code == 2, result.output
    assert "begins with '-'" in _norm(result.output)
    assert ran == []


def test_sync_kas_form_refuses_option_like_host(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    lay = meta_avocado_worktree_layout
    _patch_pins(monkeypatch, "0" * 40)

    result = runner.invoke(app, ["sync", str(lay.kas_yaml), "--on=-oProxyCommand=x"])

    assert result.exit_code == 2, result.output
    assert "begins with '-'" in _norm(result.output)


def test_sync_on_whitespace_host_is_a_one_line_refusal_without_ssh(
    runner: CliRunner, meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from bakar.user_config import UserConfig

    lay = meta_avocado_worktree_layout
    _patch_pins(monkeypatch, "0" * 40)
    cfg = UserConfig(workspaces_releases={"wrynose": str(lay.ws)})
    monkeypatch.setattr("bakar.commands._app.load_user_config", lambda *a, **k: cfg)

    real_run = subprocess.run

    def guarded(argv: Any, *a: Any, **k: Any) -> Any:
        if argv and argv[0] == "ssh":
            raise AssertionError("ssh was started for an unsafe host")
        return real_run(argv, *a, **k)

    monkeypatch.setattr(subprocess, "run", guarded)

    result = runner.invoke(app, ["sync", str(lay.kas_yaml), "--on", "a b"])

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit)
    assert "whitespace" in _norm(result.output)
    assert "Traceback" not in result.output


def test_sync_dry_run_qualcomm_previews_the_init_of_a_full_reinit(
    runner: CliRunner, fake_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real sync forces ``repo init`` on a full re-init, although ``.repo/`` is there."""
    monkeypatch.chdir(fake_workspace)
    _qcom_repo(fake_workspace, manifest="qcom-older.xml")

    result = runner.invoke(app, ["sync", "--manifest", _QCOM_MANIFEST, "--dry-run"])

    assert result.exit_code == 0, result.output
    assert " repo init -u " in result.stderr


def test_sync_dry_run_qualcomm_syncs_a_synced_tree_without_init(
    runner: CliRunner, fake_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(fake_workspace)
    _qcom_repo(fake_workspace)

    result = runner.invoke(app, ["sync", "--manifest", _QCOM_MANIFEST, "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "repo sync " in result.stderr
    assert "repo init " not in result.stderr


def test_sync_qualcomm_changed_manifest_inits_and_keeps_local_settings(
    runner: CliRunner, fake_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A changed manifest runs ``repo init`` first; setup runs again and the user's ``local.conf`` stays."""
    monkeypatch.chdir(fake_workspace)
    root = _qcom_repo(fake_workspace, manifest="qcom-older.xml")
    (root / "setup-environment").write_text("")
    bblayers = root / "build-qcom-wayland" / "conf" / "bblayers.conf"
    bblayers.parent.mkdir(parents=True)
    bblayers.write_text("# stale\n")
    local_conf = bblayers.with_name("local.conf")
    local_conf.write_text("# mine\n")
    repo_calls: list[str] = []

    # ``subprocess`` is one shared module, so this one fake serves every step.
    def _run(argv: list[str], **_kwargs: Any) -> MagicMock:
        if argv[0] == "repo":
            repo_calls.append(argv[1])
            if argv[1] == "init":
                (root / ".repo" / "manifest.xml").write_text(
                    f'<manifest><include name="{_QCOM_MANIFEST}"/></manifest>\n'
                )
        elif argv[0] == "bash" and "setup-environment" in argv[-1]:
            bblayers.parent.mkdir(parents=True, exist_ok=True)
            bblayers.write_text("# fresh\n")
        return _fake_completed()

    monkeypatch.setattr("bakar.steps.repo.subprocess.run", _run)

    result = runner.invoke(app, ["sync", "--manifest", _QCOM_MANIFEST])

    assert result.exit_code == 0, result.output
    assert repo_calls == ["init", "sync"]
    assert bblayers.read_text() == "# fresh\n"
    assert local_conf.read_text() == "# mine\n"


_NXP_MANIFEST = "imx-6.6.52-2.2.2.xml"
_FORK = "https://user:hunter2@git.example/fork.git"
_FORK_SHOWN = "https://***@git.example/fork.git"
_NEW = "https://other:hunter3@git.example/new.git"
_MANIFESTS = {"nxp": _NXP_MANIFEST, "qcom": _QCOM_MANIFEST}


def _repo_checkout(workspace: Path, family: str, origin: str | None, *, manifest: str | None = None) -> BuildConfig:
    """A synced and configured ``repo`` checkout cloned from ``origin``; return its config."""
    root = workspace / family
    branch = {"nxp": "scarthgap", "qcom": "qcom-linux-scarthgap"}[family]
    git_dir = root / ".repo" / "manifests.git"
    git_dir.mkdir(parents=True)
    remote = f'[remote "origin"]\n\turl = {origin}\n' if origin is not None else ""
    (git_dir / "config").write_text(f'{remote}[branch "default"]\n\tremote = origin\n\tmerge = refs/heads/{branch}\n')
    (root / ".repo" / "manifest.xml").write_text(
        f'<manifest><include name="{manifest or _MANIFESTS[family]}"/></manifest>\n'
    )
    marker = root / {"nxp": "sources", "qcom": "layers"}[family] / "poky" / "oe-init-build-env"
    marker.parent.mkdir(parents=True)
    marker.write_text("")
    cfg = _resolved(workspace, family)
    cfg.manifest_path.parent.mkdir(parents=True)
    cfg.manifest_path.write_text("<manifest/>\n")
    cfg.bblayers_conf.parent.mkdir(parents=True)
    cfg.bblayers_conf.write_text("")
    return cfg


def _resolved(workspace: Path, family: str) -> BuildConfig:
    return resolve(
        ResolveRequest(
            workspace=workspace,
            # Parametrized str passed where a Literal is declared.
            bsp_family=family,  # ty: ignore[invalid-argument-type]
            spec=BSPSpec(manifest=_MANIFESTS[family]),
        )
    )


@pytest.fixture
def repo_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Record every ``repo`` argv instead of running it; other tools still run."""
    calls: list[list[str]] = []
    real_run = subprocess.run

    def _run(argv: list[str], *args: Any, **kwargs: Any) -> Any:
        if argv[0] == "repo":
            calls.append(argv)
            return _fake_completed()
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _run)
    for step in ("bakar.steps.setup_env.run", "bakar.steps.qcom_setup_env.run"):
        monkeypatch.setattr(step, lambda _cfg, _log: None)
    return calls


def _previewed(result: Any) -> str:
    return next(line for line in result.stderr.splitlines() if line.startswith("command: "))


@pytest.mark.parametrize("family", ["nxp", "qcom"])
def test_sync_explicit_new_repo_url_runs_repo_init(
    runner: CliRunner, fake_workspace: Path, monkeypatch: pytest.MonkeyPatch, repo_calls: list[list[str]], family: str
) -> None:
    monkeypatch.chdir(fake_workspace)
    if family == "nxp":
        monkeypatch.setenv("BAKAR_REPO_URL", _NEW)
    else:
        entry = VendorEntry(name="v", family=family, manifest_regex=".*", repo_url=_NEW)
        monkeypatch.setattr("bakar.vendor_config.load_vendors", lambda: [entry])
    _repo_checkout(fake_workspace, family, _FORK)

    preview = runner.invoke(app, ["sync", "--manifest", _MANIFESTS[family], "--dry-run"])
    assert preview.exit_code == 0, preview.output
    assert repo_calls == []
    result = runner.invoke(app, ["sync", "--manifest", _MANIFESTS[family]])

    assert result.exit_code == 0, result.output
    assert [call[1] for call in repo_calls] == ["init", "sync"]
    assert repo_calls[0][repo_calls[0].index("-u") + 1] == _NEW
    assert f"cd {fake_workspace / family} && repo init -u https://***@git.example/new.git " in _previewed(preview)
    assert f"repo URL '{_FORK_SHOWN}' -> 'https://***@git.example/new.git'" in " ".join(result.output.split())
    assert "hunter" not in preview.output + result.output


def test_sync_configured_repo_url_is_explicit(
    runner: CliRunner, fake_workspace: Path, monkeypatch: pytest.MonkeyPatch, repo_calls: list[list[str]]
) -> None:
    monkeypatch.chdir(fake_workspace)
    config = UserConfig(hashserv=False, nxp_repo_url=_NEW)
    monkeypatch.setattr("bakar.commands._app.load_user_config", lambda *_a, **_k: config)
    _repo_checkout(fake_workspace, "nxp", _FORK)

    result = runner.invoke(app, ["sync", "--manifest", _NXP_MANIFEST])

    assert result.exit_code == 0, result.output
    assert [call[1] for call in repo_calls] == ["init", "sync"]


@pytest.mark.parametrize("source", ["env", "config"])
def test_sync_explicit_default_url_leaves_a_fork(
    runner: CliRunner, fake_workspace: Path, monkeypatch: pytest.MonkeyPatch, repo_calls: list[list[str]], source: str
) -> None:
    """The default URL is as explicit as any other when the user sets it."""
    monkeypatch.chdir(fake_workspace)
    if source == "env":
        monkeypatch.setenv("BAKAR_REPO_URL", DEFAULT_REPO_URL)
    else:
        config = UserConfig(hashserv=False, nxp_repo_url=DEFAULT_REPO_URL)
        monkeypatch.setattr("bakar.commands._app.load_user_config", lambda *_a, **_k: config)
    _repo_checkout(fake_workspace, "nxp", _FORK)

    result = runner.invoke(app, ["sync", "--manifest", _NXP_MANIFEST])

    assert result.exit_code == 0, result.output
    assert [call[1] for call in repo_calls] == ["init", "sync"]


@pytest.mark.parametrize("family", ["nxp", "qcom"])
def test_sync_default_repo_url_only_warns(
    runner: CliRunner, fake_workspace: Path, monkeypatch: pytest.MonkeyPatch, repo_calls: list[list[str]], family: str
) -> None:
    monkeypatch.chdir(fake_workspace)
    cfg = _repo_checkout(fake_workspace, family, _FORK)

    preview = runner.invoke(app, ["sync", "--manifest", _MANIFESTS[family], "--dry-run"])
    result = runner.invoke(app, ["sync", "--manifest", _MANIFESTS[family]])

    assert result.exit_code == 0, result.output
    # Qualcomm always syncs; a synced NXP tree does not.
    assert [call[1] for call in repo_calls] == (["sync"] if family == "qcom" else [])
    assert "repo init" not in preview.stderr
    if family == "nxp":
        assert _previewed(preview) == "command: (already synced)"
    for output in (preview.output, result.output):
        assert f"('{_FORK_SHOWN}' -> '{cfg.repo_url}')" in output
        assert "hunter" not in output
    assert cfg.bblayers_conf.is_file()


@pytest.mark.parametrize("family", ["nxp", "qcom"])
def test_sync_changed_manifest_does_not_move_a_fork_to_the_default_url(
    runner: CliRunner, fake_workspace: Path, monkeypatch: pytest.MonkeyPatch, repo_calls: list[list[str]], family: str
) -> None:
    """The re-init a new manifest needs stays on the origin the checkout has."""
    monkeypatch.chdir(fake_workspace)
    _repo_checkout(fake_workspace, family, _FORK, manifest="older.xml")

    preview = runner.invoke(app, ["sync", "--manifest", _MANIFESTS[family], "--dry-run"])
    result = runner.invoke(app, ["sync", "--manifest", _MANIFESTS[family]])

    assert result.exit_code == 0, result.output
    assert [call[1] for call in repo_calls] == ["init", "sync"]
    assert repo_calls[0][repo_calls[0].index("-u") + 1] == _FORK
    assert f"repo init -u {_FORK_SHOWN} " in _previewed(preview)


@pytest.mark.parametrize(
    ("origin", "url"),
    [
        ("https://git.example/m.git", "https://u:pw@git.example/m"),
        ("https://u:pw@git.example/m/", "https://git.example/m.git"),
        ("https://git.example/m.git/", "https://git.example/m"),
        ("git@git.example:m.git", "git.example:m"),
        ("/srv/m.git", "/srv/m/"),
    ],
)
def test_same_repo_url_in_another_spelling_is_no_difference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: str, url: str
) -> None:
    monkeypatch.setenv("BAKAR_REPO_URL", url)

    cfg = _repo_checkout(tmp_path, "nxp", origin)

    assert repo_url_difference(cfg) is None
    assert not detect(cfg).needs_repo_sync


@pytest.mark.parametrize(
    ("origin", "url"),
    [("https://git.example/m.git", "https://git.example/n.git"), ("https://a.example/m", "https://b.example/m")],
)
def test_other_repo_url_is_a_difference(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: str, url: str) -> None:
    monkeypatch.setenv("BAKAR_REPO_URL", url)

    assert detect(_repo_checkout(tmp_path, "nxp", origin)).needs_full_reinit


def test_unreadable_origin_is_no_difference(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BAKAR_REPO_URL", _NEW)
    cfg = _repo_checkout(tmp_path, "nxp", None)
    assert not detect(cfg).needs_repo_sync

    config = tmp_path / "nxp" / ".repo" / "manifests.git" / "config"
    config.write_text(f'[remote "origin"]\n\turl = {_FORK}\n')
    assert detect(cfg).needs_full_reinit
    monkeypatch.setattr("bakar.workspace.git_stdout", lambda *_a, **_k: None)
    assert not detect(cfg).needs_repo_sync


@pytest.mark.parametrize("explicit", [False, True])
def test_build_follows_the_repo_url_like_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    repo_calls: list[list[str]],
    capsys: pytest.CaptureFixture[str],
    explicit: bool,
) -> None:
    if explicit:
        monkeypatch.setenv("BAKAR_REPO_URL", _NEW)
    cfg = _repo_checkout(tmp_path, "nxp", _FORK)
    ctx: Any = SimpleNamespace(family="nxp", skip_sync=False)
    log = MagicMock()

    _preview_sync_and_setup(cfg, log, ctx)

    assert repo_calls == []
    previewed = capsys.readouterr().err
    reasons = [call.kwargs["reason"] for call in log.step_skip.call_args_list]
    if explicit:
        assert "repo init -u https://***@git.example/new.git " in previewed
        assert reasons == ["dry run, would run:", f"dry run, would configure {cfg.bblayers_conf.parent}"]
    else:
        assert previewed.count("keeping the old one") == 1
        assert reasons == ["already synced", "bblayers.conf present"]

    _sync_and_setup(cfg, log, ctx, get_model("nxp"))

    assert [call[1] for call in repo_calls] == (["init", "sync"] if explicit else [])
    assert "hunter" not in previewed + capsys.readouterr().err


@pytest.mark.parametrize("explicit", [False, True])
def test_doctor_manifest_check_reports_the_repo_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: bool
) -> None:
    if explicit:
        monkeypatch.setenv("BAKAR_REPO_URL", _NEW)
    cfg = _repo_checkout(tmp_path, "nxp", _FORK)

    result = check_manifest_consistency(cfg)

    assert result.status is Status.FAIL
    assert result.message.startswith(f"repo URL '{_FORK_SHOWN}' -> ")
    assert "hunter" not in result.message
    assert result.fix_hint is not None
    assert ("force a full re-sync" in result.fix_hint) is explicit
    assert ("keeps the old repo URL" in result.fix_hint) is not explicit


def _qcom_doctor(cfg: BuildConfig) -> CheckResult:
    """The manifest check as the Qualcomm doctor runs it."""
    (result,) = run_all(cfg, get_model("qcom"), only={"manifest"})
    return result


def test_doctor_manifest_check_skips_a_never_synced_qualcomm_workspace(tmp_path: Path) -> None:
    # An NXP tree beside it is not the Qualcomm one.
    _repo_checkout(tmp_path, "nxp", _FORK, manifest="older.xml")

    assert _qcom_doctor(_resolved(tmp_path, "qcom")).status is Status.SKIP


def test_doctor_manifest_check_of_a_synced_qualcomm_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Layers sit in ``layers/``; an unselected project without a checkout is no issue."""
    cfg = _repo_checkout(tmp_path, "qcom", DEFAULT_QCOM_REPO_URL + ".git")
    cfg.manifest_path.write_text(
        f'<manifest><include name="base.xml"/><project path="layers/poky" revision="{"a" * 40}"/>'
        f'<project path="layers/optional" revision="{"a" * 40}"/></manifest>'
    )
    heads = {tmp_path / "qcom" / "layers" / "poky": "a" * 40}
    monkeypatch.setattr("bakar.workspace._head_sha", heads.get)

    result = _qcom_doctor(cfg)

    assert result.status is Status.PASS
    assert result.message == "matches .repo/ state (included manifests not checked)"

    heads[tmp_path / "qcom" / "layers" / "poky"] = "b" * 40
    assert _qcom_doctor(cfg).message == "1 pinned SHA drift (e.g. layers/poky)"


def test_doctor_manifest_check_of_a_hand_initialized_qualcomm_tree(tmp_path: Path) -> None:
    """Only the origin differs, and the hint does not announce a re-sync to fix it."""
    result = _qcom_doctor(_repo_checkout(tmp_path, "qcom", _FORK))

    assert result.status is Status.FAIL
    assert result.severity is Severity.INFO
    assert result.message == f"repo URL '{_FORK_SHOWN}' -> '{DEFAULT_QCOM_REPO_URL}'"
    assert result.fix_hint == "A sync keeps the old repo URL; add a vendor entry with repo_url to switch."


@pytest.mark.parametrize("family", ["nxp", "qcom"])
@pytest.mark.parametrize("source", [None, "env", "empty-env", "vendor", "config"])
def test_repo_url_explicit_follows_the_source_not_the_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, family: str, source: str | None
) -> None:
    """Every source names the built-in default here, so only the source can tell."""
    default = {"nxp": DEFAULT_REPO_URL, "qcom": DEFAULT_QCOM_REPO_URL}[family]
    if source in ("env", "empty-env"):
        monkeypatch.setenv("BAKAR_REPO_URL", default if source == "env" else "")
    vendor = VendorEntry(name="v", family=family, manifest_regex=".*", repo_url=default)
    monkeypatch.setattr("bakar.vendor_config.load_vendors", lambda: [vendor] if source == "vendor" else [])
    cfg = resolve(
        ResolveRequest(
            workspace=tmp_path,
            bsp_family=family,  # ty: ignore[invalid-argument-type]
            user_config=UserConfig(nxp_repo_url=default) if source == "config" else None,
        )
    )

    assert cfg.repo_url == default
    # The configuration key belongs to NXP; Qualcomm ignores it.
    # BAKAR_REPO_URL and the configuration key are the NXP URL; neither re-points Qualcomm.
    assert cfg.repo_url_explicit is (source == "vendor" or (source in ("env", "config") and family == "nxp"))


def test_doctor_manifest_check_reports_missing_projects(tmp_path: Path) -> None:
    cfg = _repo_checkout(tmp_path, "nxp", DEFAULT_REPO_URL)
    assert check_manifest_consistency(cfg).status is Status.PASS
    cfg.manifest_path.write_text(f'<manifest><project path="sources/meta-imx" revision="{"a" * 40}"/></manifest>')

    result = check_manifest_consistency(cfg)

    assert result.status is Status.FAIL
    assert result.message == "1 manifest project(s) not checked out (e.g. sources/meta-imx)"


@pytest.mark.parametrize("recorded", ["same", "other", None])
def test_sync_dry_run_ti_previews_what_the_real_sync_runs(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded: str | None
) -> None:
    """Only a changed config needs the script; a missing record counts as synced."""
    manifest = "processor-sdk-scarthgap-chromium-11.00.09.04-config_var01.txt"
    (tmp_path / ".bakar.toml").write_text("")
    ti = tmp_path / "ti"
    marker = ti / "sources" / "oe-core" / "oe-init-build-env"
    marker.parent.mkdir(parents=True)
    marker.write_text("")
    (ti / "oe-layertool").mkdir()
    (ti / "oe-layertool" / "oe-layertool-setup.sh").write_text("")
    (ti / "build" / "conf").mkdir(parents=True)
    (ti / "build" / "conf" / "local.conf").write_text("")
    (ti / "build" / "conf" / "bblayers.conf").write_text("")
    if recorded is not None:
        (ti / "conf").mkdir()
        (ti / "conf" / "active-config.txt").write_text(manifest if recorded == "same" else "other.txt")
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["sync", "--manifest", manifest, "--dry-run"])

    assert result.exit_code == 0, result.output
    if recorded == "other":
        script = f"bash ./oe-layertool-setup.sh -f configs/variscite/{manifest} -b {ti} -d "
        assert result.stderr.startswith(f"command: cd {ti / 'oe-layertool'} && {script}")
        assert " -r" not in result.stderr
    else:
        assert result.stderr.splitlines() == ["command: (already synced)"]


_TRUNCATED_MANIFEST = '<manifest><project path="sources/meta-imx" revision="'


def _truncate_manifest(cfg: BuildConfig) -> None:
    cfg.manifest_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.manifest_path.write_text(_TRUNCATED_MANIFEST)


def _commit_manifest(cfg: BuildConfig) -> None:
    """Make the manifest as it now is the committed one, as a broken upstream manifest is."""
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    for args in (["init", "-q"], ["add", "-A"], [*identity, "commit", "-q", "-m", "manifest"]):
        subprocess.run(["git", "-C", str(cfg.manifest_path.parent), *args], check=True, capture_output=True)


@pytest.mark.parametrize("family", ["nxp", "qcom"])
def test_manifest_read_error_blocks_the_doctor_check(tmp_path: Path, family: str) -> None:
    cfg = _repo_checkout(tmp_path, family, None)
    _commit_manifest(cfg)
    _truncate_manifest(cfg)

    result = check_manifest_consistency(cfg)

    assert (result.status, result.severity) == (Status.FAIL, Severity.BLOCK)
    assert result.message.startswith(f"cannot read manifest {cfg.manifest_path}: ")
    hint = result.fix_hint or ""
    assert f"git -C {cfg.bsp_root / '.repo' / 'manifests'} checkout HEAD -- {cfg.manifest}" in hint
    assert f"repo init -b {cfg.repo_branch} -m {cfg.manifest}` in {cfg.bsp_root}" in hint
    assert not any(word in hint.lower() for word in ("delete", "remove", "rm "))


@pytest.mark.parametrize("switch", ["url", "branch"])
def test_manifest_read_error_does_not_block_a_switch_to_another_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, switch: str
) -> None:
    if switch == "url":
        monkeypatch.setenv("BAKAR_REPO_URL", _NEW)
    cfg = _repo_checkout(tmp_path, "nxp", _FORK)
    if switch == "branch":
        cfg = replace(cfg, repo_branch="another-branch")
    _truncate_manifest(cfg)
    _commit_manifest(cfg)

    result = check_manifest_consistency(cfg)

    assert (result.status, result.severity) == (Status.FAIL, Severity.INFO)
    assert f"cannot read manifest {cfg.manifest_path}: " in result.message

    # Broken only in the checkout: ``repo init`` would not replace it.
    cfg.manifest_path.write_text(_TRUNCATED_MANIFEST + "x")

    assert check_manifest_consistency(cfg).severity is Severity.BLOCK


@pytest.mark.parametrize("family", ["nxp", "qcom"])
def test_deleted_manifest_blocks_the_doctor_check_and_the_dry_run(tmp_path: Path, family: str) -> None:
    # A checkout by hand from a fork: the built-in default URL is no change of source.
    cfg = _repo_checkout(tmp_path, family, _FORK)
    _commit_manifest(cfg)
    assert check_manifest_consistency(cfg).severity is Severity.INFO
    cfg.manifest_path.unlink()

    result = check_manifest_consistency(cfg)

    assert (result.status, result.severity) == (Status.FAIL, Severity.BLOCK)
    assert result.message.startswith(f"cannot read manifest {cfg.manifest_path}: ")
    with pytest.raises(typer.Exit) as exit_info:
        _print_dry_run(cfg, family)
    assert exit_info.value.exit_code == 2


@pytest.mark.parametrize("switch", ["url", "branch", "manifest"])
def test_deleted_manifest_does_not_block_a_switch_that_can_bring_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, switch: str
) -> None:
    if switch == "url":
        monkeypatch.setenv("BAKAR_REPO_URL", _NEW)
    cfg = _repo_checkout(tmp_path, "nxp", _FORK, manifest="older.xml" if switch == "manifest" else None)
    if switch == "branch":
        cfg = replace(cfg, repo_branch="another-branch")
    _commit_manifest(cfg)
    cfg.manifest_path.unlink()

    assert detect(cfg).manifest_error is None
    assert detect(cfg).needs_full_reinit
    assert check_manifest_consistency(cfg).severity is Severity.INFO


@pytest.mark.parametrize("damage", ["truncated", "missing"])
def test_skip_sync_blocks_a_manifest_no_sync_will_replace(tmp_path: Path, damage: str) -> None:
    cfg = replace(_repo_checkout(tmp_path, "nxp", None), skip_sync=True, repo_branch="another-branch")
    if damage == "truncated":
        _truncate_manifest(cfg)
        _commit_manifest(cfg)
    else:
        cfg.manifest_path.unlink()

    result = check_manifest_consistency(cfg)

    assert (result.status, result.severity) == (Status.FAIL, Severity.BLOCK)
    assert "`bakar sync`" in (result.fix_hint or "")


def test_skip_sync_leaves_a_qualcomm_build_alone(tmp_path: Path) -> None:
    cfg = replace(_repo_checkout(tmp_path, "qcom", None), skip_sync=True, repo_branch="another-branch")
    _truncate_manifest(cfg)
    _commit_manifest(cfg)

    assert check_manifest_consistency(cfg).severity is Severity.INFO


def _damage_manifest(cfg: BuildConfig, fault: str) -> None:
    """Bring the manifest into the state ``fault`` names."""
    if fault == "git-failed":
        _truncate_manifest(cfg)
        return
    if fault == "committed":
        _truncate_manifest(cfg)
    elif fault in ("untracked", "absent"):
        cfg.manifest_path.rename(cfg.manifest_path.with_name("other.xml"))
    _commit_manifest(cfg)
    if fault in ("edited", "untracked"):
        _truncate_manifest(cfg)
    elif fault == "deleted":
        cfg.manifest_path.unlink()


@pytest.mark.parametrize("skip_sync", [False, True])
@pytest.mark.parametrize("fault", ["edited", "deleted", "untracked", "absent", "committed", "git-failed"])
def test_manifest_advice_names_a_way_out_for_each_fault(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fault: str, *, skip_sync: bool
) -> None:
    cfg = replace(_repo_checkout(tmp_path, "nxp", None), skip_sync=skip_sync)
    _damage_manifest(cfg, fault)
    checkout = cfg.bsp_root / ".repo" / "manifests"
    restore = f"`git -C {checkout} checkout HEAD -- {cfg.manifest}`"
    init = f"`repo init -b {cfg.repo_branch} -m {cfg.manifest}` in {cfg.bsp_root}"

    result = check_manifest_consistency(cfg)

    assert (result.status, result.severity) == (Status.FAIL, Severity.BLOCK)
    hint = result.fix_hint or ""
    assert (restore in hint) is (fault in ("edited", "deleted", "git-failed"))
    assert init in hint
    assert ("not committed" in hint) is (fault == "untracked")
    assert ("git could not tell" in hint) is (fault == "git-failed")
    # A sync is blocked by the same file.
    assert "bakar sync" not in hint
    assert not any(word in hint.lower() for word in ("delete", "remove", "rm "))

    with pytest.raises(typer.Exit):
        _print_dry_run(cfg, "nxp")
    assert hint in capsys.readouterr().err


def test_manifest_advice_command_restores_a_staged_edit(tmp_path: Path) -> None:
    """``git checkout --`` alone would bring the staged broken file back."""
    cfg = _repo_checkout(tmp_path, "nxp", None)
    _damage_manifest(cfg, "edited")
    subprocess.run(["git", "-C", str(cfg.manifest_path.parent), "add", "-A"], check=True)
    command = (check_manifest_consistency(cfg).fix_hint or "").split("`")[1]

    subprocess.run(command.split(), check=True, capture_output=True)

    assert cfg.manifest_path.read_text() == "<manifest/>\n"


@pytest.mark.parametrize("fault", ["edited", "deleted", "untracked", "absent", "committed"])
@pytest.mark.parametrize("switch", ["url", "branch"])
def test_manifest_advice_under_skip_sync_names_the_sync_for_another_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, switch: str, fault: str
) -> None:
    if switch == "url":
        monkeypatch.setenv("BAKAR_REPO_URL", _NEW)
    cfg = replace(_repo_checkout(tmp_path, "nxp", _FORK), skip_sync=True)
    if switch == "branch":
        cfg = replace(cfg, repo_branch="another-branch")
    _damage_manifest(cfg, fault)

    result = check_manifest_consistency(cfg)

    assert (result.status, result.severity) == (Status.FAIL, Severity.BLOCK)
    hint = result.fix_hint or ""
    assert "`bakar sync`" in hint
    assert "drop `--skip-sync`" in hint
    assert "repo init" not in hint
    # A sync does not get past a file changed in the checkout.
    assert ("checkout HEAD --" in hint) is (fault == "edited")
    assert ("move it elsewhere" in hint) is (fault == "untracked")


@pytest.mark.parametrize("branch", [None, "another-branch"])
def test_manifest_advice_does_not_block_a_qualcomm_skip_sync_build(tmp_path: Path, branch: str | None) -> None:
    cfg = replace(_repo_checkout(tmp_path, "qcom", None), skip_sync=True)
    cfg = replace(cfg, repo_branch=branch or cfg.repo_branch)
    _damage_manifest(cfg, "edited")

    result = check_manifest_consistency(cfg)

    assert (result.status, result.severity) == (Status.FAIL, Severity.INFO)
    assert "cannot read manifest" in result.message
    assert "checkout HEAD --" in (result.fix_hint or "")


@pytest.mark.parametrize("family", ["nxp", "qcom"])
@pytest.mark.parametrize("form", ["sync", "skip-sync", "kas"])
def test_manifest_advice_promises_a_sync_only_when_one_runs(tmp_path: Path, family: str, form: str) -> None:
    cfg = replace(
        _repo_checkout(tmp_path, family, None),
        repo_branch="another-branch",
        skip_sync=form == "skip-sync",
        kas_yaml_override=tmp_path / "my.yml" if form == "kas" else None,
    )

    result = check_manifest_consistency(cfg)

    assert (result.status, result.severity) == (Status.FAIL, Severity.INFO)
    hint = result.fix_hint or ""
    assert ("force a full re-sync" in hint) is (form == "sync")
    assert ("stays until `bakar sync`" in hint) is (form == "skip-sync")


def test_manifest_advice_probe_takes_no_optional_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _repo_checkout(tmp_path, "nxp", None)
    _damage_manifest(cfg, "edited")
    calls: list[tuple[str, ...]] = []

    def _git(_repo: Path, *args: str) -> str:
        calls.append(args)
        return "x"

    monkeypatch.setattr("bakar.workspace.git_stdout", _git)

    detect(cfg)

    statuses = [args for args in calls if "status" in args]
    assert statuses
    assert all(args[0] == "--no-optional-locks" for args in statuses)


def test_manifest_read_error_does_not_block_a_build_from_a_kas_yaml(tmp_path: Path) -> None:
    cfg = replace(_repo_checkout(tmp_path, "nxp", None), kas_yaml_override=tmp_path / "my.yml")
    _truncate_manifest(cfg)

    result = check_manifest_consistency(cfg)

    assert (result.status, result.severity) == (Status.FAIL, Severity.INFO)


def test_sync_dry_run_prints_the_blocked_sync_message(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = _repo_checkout(tmp_path, "nxp", None)
    _truncate_manifest(cfg)

    with pytest.raises(typer.Exit) as exit_info:
        _print_dry_run(cfg, "nxp")

    assert exit_info.value.exit_code == 2
    err = _norm(capsys.readouterr().err)
    assert "a real sync would be blocked: cannot read manifest" in err
    assert "fix:" in err
    assert "(already synced)" not in err


def test_manifest_read_error_blocks_when_the_check_crashes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(_cfg: BuildConfig) -> None:
        raise RuntimeError("boom")

    cfg = _repo_checkout(tmp_path, "nxp", None)
    monkeypatch.setattr("bakar.workspace.detect", _boom)

    (result,) = run_all(cfg, get_model("nxp"), only={"manifest"})

    assert (result.status, result.severity) == (Status.FAIL, Severity.BLOCK)


def test_manifest_read_error_stops_sync_before_the_sync_step(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repo_calls: list[list[str]]
) -> None:
    # Another manifest is tracked, so without the block sync would re-init and delete build/conf.
    cfg = _repo_checkout(tmp_path, "nxp", None, manifest="older.xml")
    _truncate_manifest(cfg)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".bakar.toml").write_text("")

    def _only_the_manifest_check(cfg: BuildConfig, bsp: Any, **kwargs: Any) -> list[CheckResult]:
        return run_all(cfg, bsp, only={"manifest"}, on_check=kwargs["on_check"])

    with patch("bakar.commands._doctor_gate.run_all", _only_the_manifest_check):
        result = runner.invoke(app, ["sync", "--manifest", _NXP_MANIFEST])

    assert result.exit_code == 2, result.output
    assert repo_calls == []
    assert cfg.bblayers_conf.is_file()


@pytest.mark.parametrize("dry_run", [False, True])
def test_build_skip_sync_refuses_an_unreadable_manifest_before_clean(
    runner: CliRunner, tmp_path: Path, *, dry_run: bool
) -> None:
    cfg = _repo_checkout(tmp_path, "nxp", None)
    _truncate_manifest(cfg)
    # Committed, so only --skip-sync stands between a branch switch and the clean.
    _commit_manifest(cfg)
    kept = cfg.bsp_root / cfg.build_dir_name / "kept"
    kept.parent.mkdir(parents=True, exist_ok=True)
    kept.write_text("")
    argv = ["build", "-f", cfg.manifest, "-w", str(tmp_path), "-b", "another-branch", "--skip-sync", "--clean"]

    # The suite stubs the doctor out; this test is about one of its checks. ``patch``,
    # not ``monkeypatch``: monkeypatch would restore the suite's stub after its teardown.
    with patch("bakar.commands._doctor_gate.run_all", functools.partial(run_all, only={"manifest"})):
        result = runner.invoke(app, [*argv, "--dry-run"] if dry_run else argv)

    assert result.exit_code == 2, result.output
    assert "cannot read manifest" in result.output
    assert kept.exists()
