"""Tests for the ``bakar build`` auto-overlay behavior and --dry-run-script.

Cover ``_hashequiv_extra_overlays`` as a unit and the build CLI's
deduplication of the hashequiv overlay against a user-supplied
``main.yml:overlay.yml`` argument. The dedup case is load-bearing:
without it, kas would receive the overlay twice and emit duplicate
``BB_SIGNATURE_HANDLER`` assignments.

Also covers the ``--dry-run-script`` option: writing to a file and to stdout
(``-``), and asserting that ``--dry-run`` alone does NOT produce a script file.
"""

from __future__ import annotations

import dataclasses
import signal
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import typer

import bakar.commands._app as _state
import bakar.steps.kas_build as step_kas
from bakar import launch_record, lock_gate, run_records, sbom_publish
from bakar.build_layout import _overlay_dir
from bakar.cli import app
from bakar.commands import _build_flavors as flavors_cmd
from bakar.commands import build as build_cmd
from bakar.commands._overlays import _hashequiv_extra_overlays
from bakar.config import BuildConfig
from bakar.feed import ops as feed_ops
from bakar.observability import RunLogger
from bakar.steps import kas_dryrun, kas_env, kas_pty, kas_shell
from bakar.steps.build_ui_render import plain_status_line
from bakar.steps.kas_build import KasBuildContext, _PtyOutcome
from bakar.user_config import UserConfig

if TYPE_CHECKING:
    from typer.testing import CliRunner as _CliRunner

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _stub_doctor_checks():
    """Doctor always runs now; stub ``run_all`` to an empty (all-pass) list so these
    tests stay host-independent - real checks BLOCK on disk-free / git config."""
    from unittest.mock import patch

    with patch("bakar.commands._doctor_gate.run_all", return_value=[]):
        yield


def _make_cfg(workspace: Path, *, use_hashequiv: bool = False) -> BuildConfig:
    """A generic cfg for the build-wiring tests in this module.

    These cases assert overlay materialization, run-dir bookkeeping and PID
    handling around a faked kas subprocess.
    """
    return BuildConfig(
        workspace=workspace,
        bsp_family="generic",
        machine="generic",
        distro="generic",
        image="generic",
        manifest="",
        repo_url="https://example.invalid/repo.git",
        repo_branch="",
        use_hashequiv=use_hashequiv,
    )


# ---------------------------------------------------------------------------
# Helper-only tests (no CLI)
# ---------------------------------------------------------------------------


def test_hashequiv_overlay_auto_appended_when_use_hashequiv_true(tmp_path: Path) -> None:
    """Helper returns the hashequiv overlay path when use_hashequiv=True.

    Pins the filename exactly so a rename of the shipped overlay (or a
    bug that returns the generic overlay) fails this test loudly.
    """
    cfg = _make_cfg(tmp_path, use_hashequiv=True)

    overlays = _hashequiv_extra_overlays(cfg)

    assert len(overlays) == 1
    assert overlays[0].name == "bakar-tuning-hashequiv.yml"


def test_hashequiv_overlay_empty_when_use_hashequiv_false(tmp_path: Path) -> None:
    """Helper returns an empty list when use_hashequiv=False (default opt-out)."""
    cfg = _make_cfg(tmp_path, use_hashequiv=False)

    assert _hashequiv_extra_overlays(cfg) == []


# ---------------------------------------------------------------------------
# CLI dedup tests
# ---------------------------------------------------------------------------


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A tmp workspace with a ``.bakar.toml`` marker; chdir into it."""
    (tmp_path / ".bakar.toml").write_text("")
    (tmp_path / "nxp").mkdir()
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def generic_yaml(tmp_path: Path) -> Path:
    """Write a minimal generic kas YAML (qemu machine, no NXP/TI markers)."""
    yaml_path = tmp_path / "my.yml"
    yaml_path.write_text("header:\n  version: 14\nmachine: qemux86-64\n")
    return yaml_path


def _stub_user_config_loader(monkeypatch: pytest.MonkeyPatch, *, hashserv: bool) -> None:
    """Force the Typer callback to return a UserConfig with the chosen hashserv flag.

    The build callback writes ``_state._USER_CONFIG = _load_user_config_safe()``
    on every invocation, so monkeypatching the loader is the only stable way
    to plant a fixed value before the CLI reaches the build subcommand.
    """
    monkeypatch.setattr(_state, "_load_user_config_safe", lambda: UserConfig(hashserv=hashserv))


def test_hashequiv_overlay_deduped_when_user_passes_it(
    runner: _CliRunner,
    workspace: Path,
    generic_yaml: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """User-passed hashequiv overlay must not be duplicated when hashserv=true.

    Asserts the recorded ``extra_overlays`` contains the hashequiv overlay
    EXACTLY ONCE - a >=1 assertion would let the dedup-regression bug pass.
    """
    _stub_user_config_loader(monkeypatch, hashserv=True)

    recorded: list[list] = []

    def fake_run_build(ctx, *, extra_overlays=None, show_layers=False):
        recorded.append(list(extra_overlays or []))
        return 0

    monkeypatch.setattr(build_cmd.step_kas, "run_build", fake_run_build)

    overlay_path = _overlay_dir() / "bakar-tuning-hashequiv.yml"
    arg = f"{generic_yaml}:{overlay_path}"

    result = runner.invoke(app, ["build", arg])

    assert result.exit_code == 0, result.output
    assert len(recorded) == 1, f"expected exactly one run_build call, got {recorded!r}"

    hashequiv_entries = [p for p in recorded[0] if p.name == "bakar-tuning-hashequiv.yml"]
    assert len(hashequiv_entries) == 1, f"expected hashequiv overlay to appear EXACTLY once, got {hashequiv_entries!r}"


def test_hashequiv_overlay_not_appended_when_use_hashequiv_false(
    runner: _CliRunner,
    workspace: Path,
    generic_yaml: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When hashserv=false, the auto-append branch is skipped entirely.

    With no user-supplied overlay suffix the recorded ``extra_overlays``
    list must be empty - confirms the helper is the sole source of the
    hashequiv overlay path.
    """
    _stub_user_config_loader(monkeypatch, hashserv=False)

    recorded: list[list] = []

    def fake_run_build(ctx, *, extra_overlays=None, show_layers=False):
        recorded.append(list(extra_overlays or []))
        return 0

    monkeypatch.setattr(build_cmd.step_kas, "run_build", fake_run_build)

    result = runner.invoke(app, ["build", str(generic_yaml)])

    assert result.exit_code == 0, result.output
    assert len(recorded) == 1, f"expected exactly one run_build call, got {recorded!r}"

    hashequiv_entries = [p for p in recorded[0] if p.name == "bakar-tuning-hashequiv.yml"]
    assert hashequiv_entries == [], f"expected no hashequiv overlay when use_hashequiv=False, got {hashequiv_entries!r}"


def test_user_overlay_named_in_build_log(
    runner: _CliRunner,
    workspace: Path,
    generic_yaml: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The build-start line lists the full overlay stack, including the user overlay.

    The line is the single authoritative overlay list (machine yaml + tuning
    base + user/auto overlays), so the operator can confirm their extra overlay
    is in the merge. Asserts on the structured events.jsonl message (the Rich
    console soft-wraps long paths, which would make a console substring match
    fragile). With hashserv=False the stack is exactly 5: my.yml, the generic
    tuning base, bringup.yml, the always-on cache-classify tuning overlay, and
    the host-mode isolation overlay.
    """
    _stub_user_config_loader(monkeypatch, hashserv=False)
    monkeypatch.setattr(build_cmd.step_kas, "run_build", lambda ctx, **kw: 0)

    overlay = tmp_path / "bringup.yml"
    overlay.write_text("header:\n  version: 14\n")

    result = runner.invoke(app, ["build", f"{generic_yaml}:{overlay}"])

    assert result.exit_code == 0, result.output

    events = list(tmp_path.glob("**/events.jsonl"))
    assert events, "no events.jsonl written"
    text = "\n".join(p.read_text() for p in events)
    # 5 overlays: the user YAML, the generic base, the user's bringup.yml, the
    # always-on cache-classify tuning overlay, and the host isolation overlay.
    # ccache is off by default, so its tuning overlay is not in this stack.
    assert "merging 5 overlays" in text
    assert "bringup.yml" in text
    assert "bakar-tuning-cache-classify.yml" in text
    assert "bakar-tuning-host.yml" in text


def test_sccache_dist_flag_applies_ccache_overlay(
    runner: _CliRunner,
    workspace: Path,
    generic_yaml: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The global ``--sccache-dist`` flag alone selects the ccache tuning overlay.

    With no ``[build] ccache`` / ``sccache_dist`` set anywhere, ``resolve()``'s
    fallback makes ``cfg.ccache`` follow the CLI-flag-driven ``cfg.sccache_dist``,
    so the hybrid tail (ccache for non-allowlisted recipes) is not silently lost
    under the sccache-dist path. ``--sccache-dist`` is a global Typer callback
    option, so it must precede the ``build`` subcommand on the argv line.
    """
    _stub_user_config_loader(monkeypatch, hashserv=False)
    monkeypatch.setattr(build_cmd.step_kas, "run_build", lambda ctx, **kw: 0)

    result = runner.invoke(app, ["--sccache-dist", "build", str(generic_yaml)])

    assert result.exit_code == 0, result.output

    events = list(tmp_path.glob("**/events.jsonl"))
    assert events, "no events.jsonl written"
    text = "\n".join(p.read_text() for p in events)
    assert "bakar-tuning-ccache.yml" in text
    assert "bakar-tuning-sccache.yml" in text


# ---------------------------------------------------------------------------
# --target override threading
# ---------------------------------------------------------------------------


def test_target_option_threads_into_build_context(
    runner: _CliRunner,
    workspace: Path,
    generic_yaml: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--target` reaches the KasBuildContext handed to run_build."""
    recorded: list[str | None] = []

    def fake_run_build(ctx, *, extra_overlays=None, show_layers=False):
        recorded.append(ctx.target)
        return 0

    monkeypatch.setattr(build_cmd.step_kas, "run_build", fake_run_build)

    result = runner.invoke(app, ["build", str(generic_yaml), "--target", "avocado-complete"])

    assert result.exit_code == 0, result.output
    assert recorded == ["avocado-complete"]


def test_target_absent_defaults_to_none_in_context(
    runner: _CliRunner,
    workspace: Path,
    generic_yaml: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without --target, KasBuildContext.target is None - build the YAML's own target."""
    recorded: list[str | None] = []

    def fake_run_build(ctx, *, extra_overlays=None, show_layers=False):
        recorded.append(ctx.target)
        return 0

    monkeypatch.setattr(build_cmd.step_kas, "run_build", fake_run_build)

    result = runner.invoke(app, ["build", str(generic_yaml)])

    assert result.exit_code == 0, result.output
    assert recorded == [None]


# ---------------------------------------------------------------------------
# --dry-run-script tests
# ---------------------------------------------------------------------------

_FAKE_SCRIPT = "#!/usr/bin/env bash\nset -euo pipefail\n# bsp_family: generic\necho done\n"


def _stub_generate_script(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace generate_dry_run_script with a fixed stub that returns _FAKE_SCRIPT."""
    monkeypatch.setattr(kas_dryrun, "generate_dry_run_script", lambda *a, **kw: _FAKE_SCRIPT)


def test_dry_run_script_writes_to_file(
    runner: _CliRunner,
    workspace: Path,
    generic_yaml: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """--dry-run-script PATH writes the generated script to PATH and exits 0."""
    _stub_user_config_loader(monkeypatch, hashserv=False)
    _stub_generate_script(monkeypatch)

    out_file = tmp_path / "build.sh"
    result = runner.invoke(app, ["build", str(generic_yaml), "--dry-run-script", str(out_file)])

    assert result.exit_code == 0, result.output
    assert out_file.exists(), "expected output file to be created"
    assert out_file.read_text() == _FAKE_SCRIPT


def test_dry_run_script_stdout(
    runner: _CliRunner,
    workspace: Path,
    generic_yaml: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--dry-run-script - writes the generated script to stdout and exits 0."""
    _stub_user_config_loader(monkeypatch, hashserv=False)
    _stub_generate_script(monkeypatch)

    result = runner.invoke(app, ["build", str(generic_yaml), "--dry-run-script", "-"])

    assert result.exit_code == 0, result.output
    assert _FAKE_SCRIPT in result.output, f"expected script in stdout, got: {result.output!r}"


def test_dry_run_does_not_write_script(
    runner: _CliRunner,
    workspace: Path,
    generic_yaml: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """--dry-run/-n alone must NOT produce a script file.

    Asserts the generate_dry_run_script function is never called and no
    unexpected file appears in tmp_path when only --dry-run is used.
    """
    _stub_user_config_loader(monkeypatch, hashserv=False)

    script_calls: list[tuple] = []
    monkeypatch.setattr(
        kas_dryrun,
        "generate_dry_run_script",
        lambda *a, **kw: script_calls.append((a, kw)) or "",
    )
    monkeypatch.setattr(kas_dryrun, "dry_run_preview_lines", lambda *a, **kw: ["command: kas-container build"])

    result = runner.invoke(app, ["build", str(generic_yaml), "--dry-run"])

    assert result.exit_code == 0, result.output
    assert script_calls == [], "generate_dry_run_script must NOT be called for --dry-run alone"


def test_dry_run_script_does_not_invoke_run_build(
    runner: _CliRunner,
    workspace: Path,
    generic_yaml: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """--dry-run-script exits before calling run_build (no actual build)."""
    _stub_user_config_loader(monkeypatch, hashserv=False)
    _stub_generate_script(monkeypatch)

    build_calls: list[object] = []

    def fake_run_build(ctx, *, extra_overlays=None, show_layers=False):
        build_calls.append(ctx)
        return 0

    monkeypatch.setattr(build_cmd.step_kas, "run_build", fake_run_build)

    out_file = tmp_path / "script.sh"
    result = runner.invoke(app, ["build", str(generic_yaml), "--dry-run-script", str(out_file)])

    assert result.exit_code == 0, result.output
    assert build_calls == [], "run_build must NOT be called when --dry-run-script is used"


# ---------------------------------------------------------------------------
# --preset flag tests
# ---------------------------------------------------------------------------


def _make_nxp_preset() -> Any:
    """Return a minimal NXP PresetEntry-like object with known fields."""
    from bakar.preset_config import PresetEntry

    return PresetEntry(
        name="imx8mp-scarthgap",
        family="nxp",
        machine="imx8mp-var-dart",
        distro="fsl-imx-xwayland",
        image="core-image-minimal",
        manifest="imx-6.6.52-2.2.2.xml",
        branch="scarthgap",
    )


def _make_generic_preset(tmp_path: Path) -> Any:
    """Return a minimal generic/bbsetup PresetEntry-like object."""
    from bakar.preset_config import PresetEntry

    yaml_path = tmp_path / "qemux86-64.yml"
    yaml_path.write_text("header:\n  version: 14\nmachine: qemux86-64\n")
    return PresetEntry(
        name="avocado-qemux86-64",
        family="generic",
        machine="qemux86-64",
        image="avocado-os",
        kas_yaml=str(yaml_path),
    )


def _stub_preset_loader(monkeypatch: pytest.MonkeyPatch, presets: list) -> None:
    """Patch startup preset loading so the app callback uses our test list.

    The app callback calls ``_load_presets_safe()`` which overwrites the
    module-level ``_PRESETS``.  Patching the function prevents that overwrite
    and makes ``_state._PRESETS`` hold exactly ``presets`` when ``build()`` runs.
    """

    def fake_load_presets_safe() -> None:
        _state._PRESETS = presets

    monkeypatch.setattr(_state, "_load_presets_safe", fake_load_presets_safe)
    monkeypatch.setattr(_state, "_PRESETS", presets, raising=False)


def _stub_dispatchers(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Stub _dispatch_bsp, _dispatch_from_yaml, detect, and run_build.

    Prevents real filesystem / subprocess operations during preset tests.
    detect() is stubbed to return a fully-populated state so the build pipeline
    skips all sync/setup-env steps without needing --skip-sync.
    """
    from bakar.bsp_model import get_model
    from bakar.workspace import WorkspaceState

    captured: dict = {"bsp_dispatch": [], "yaml_dispatch": [], "run_build": []}

    def fake_dispatch_bsp(manifest):
        captured["bsp_dispatch"].append(manifest)
        bsp = get_model("nxp")
        return ("nxp", bsp)

    def fake_dispatch_yaml(yaml_path):
        captured["yaml_dispatch"].append(yaml_path)
        return ("generic", None)

    def fake_run_build(ctx, *, extra_overlays=None, show_layers=False):
        captured["run_build"].append(ctx)
        return 0

    def fake_detect(cfg):
        # Return a fully-initialized state so no sync/setup-env/gen-kas steps run.
        return WorkspaceState(
            bsp_family="nxp",
            repo_initialized=True,
            sources_populated=True,
            bblayers_present=True,
            repo_manifest_include=cfg.manifest,
            repo_manifests_branch=cfg.repo_branch,
            requested_manifest=cfg.manifest,
            requested_branch=cfg.repo_branch,
        )

    monkeypatch.setattr(build_cmd, "_dispatch_bsp", fake_dispatch_bsp)
    monkeypatch.setattr(build_cmd, "_dispatch_from_yaml", fake_dispatch_yaml)
    # build() and _run_single_preset_release each read these from their own
    # module globals, so stubbing one module leaves the other on the real one.
    monkeypatch.setattr(flavors_cmd, "_dispatch_bsp", fake_dispatch_bsp)
    monkeypatch.setattr(flavors_cmd, "_dispatch_from_yaml", fake_dispatch_yaml)
    monkeypatch.setattr(build_cmd.step_kas, "run_build", fake_run_build)
    # Patch 'detect' where it's used in the build command module.
    monkeypatch.setattr("bakar.commands._build_flavors.detect", fake_detect)
    return captured


def test_preset_unknown_name_exits_nonzero(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--preset with an unknown name exits non-zero and names the missing preset."""
    _stub_user_config_loader(monkeypatch, hashserv=False)
    # No presets defined.
    _stub_preset_loader(monkeypatch, [])

    result = runner.invoke(app, ["build", "--preset", "does-not-exist"])

    assert result.exit_code != 0, f"expected non-zero exit, got 0; output: {result.output}"
    assert "does-not-exist" in result.output, f"expected preset name in output, got: {result.output!r}"


def test_preset_known_nxp_uses_preset_manifest(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--preset with a known NXP preset sets manifest and routes via _dispatch_bsp."""
    _stub_user_config_loader(monkeypatch, hashserv=False)
    nxp_preset = _make_nxp_preset()
    _stub_preset_loader(monkeypatch, [nxp_preset])
    captured = _stub_dispatchers(monkeypatch)

    # --dry-run skips the actual kas-container invocation; detect() is stubbed
    # so no real sync/setup-env steps run.
    result = runner.invoke(app, ["build", "--preset", "imx8mp-scarthgap", "--dry-run"])

    assert result.exit_code == 0, result.output
    # _dispatch_bsp must have been called with the preset manifest.
    assert captured["bsp_dispatch"] == ["imx-6.6.52-2.2.2.xml"], (
        f"expected dispatch with preset manifest, got {captured['bsp_dispatch']!r}"
    )


def test_preset_explicit_image_overrides_preset(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An explicit --image flag wins over the preset image value.

    Verifies the CLI > preset precedence: the resolved BuildConfig must
    carry the user-supplied image, not the preset image.
    """
    _stub_user_config_loader(monkeypatch, hashserv=False)
    nxp_preset = _make_nxp_preset()
    _stub_preset_loader(monkeypatch, [nxp_preset])

    resolved_configs: list = []

    import bakar.config_resolve as config_mod

    original_resolve = config_mod.resolve

    def capturing_resolve(request):
        cfg = original_resolve(request)
        resolved_configs.append(cfg)
        return cfg

    monkeypatch.setattr(config_mod, "resolve", capturing_resolve)
    _stub_dispatchers(monkeypatch)

    result = runner.invoke(
        app,
        ["build", "--preset", "imx8mp-scarthgap", "--image", "custom-image", "--dry-run"],
    )

    assert result.exit_code == 0, result.output
    assert resolved_configs, "resolve() was not called"
    cfg = resolved_configs[0]
    assert cfg.image == "custom-image", f"expected explicit --image to win over preset, got {cfg.image!r}"


def test_preset_dispatch_bbsetup_uses_dispatch_from_yaml(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A bbsetup/generic preset must dispatch via _dispatch_from_yaml, not _dispatch_bsp.

    The preset kas_yaml is passed to _dispatch_from_yaml; _dispatch_bsp must
    not be called at all so a manifest-driven NXP/TI dispatch is never triggered
    for a kas-YAML preset.
    """
    _stub_user_config_loader(monkeypatch, hashserv=False)
    generic_preset = _make_generic_preset(tmp_path)
    _stub_preset_loader(monkeypatch, [generic_preset])

    import bakar.commands.build as build_mod

    yaml_dispatched: list = []
    bsp_dispatched: list = []

    def fake_dispatch_yaml(yaml_path):
        yaml_dispatched.append(yaml_path)
        return ("generic", None)

    def fake_dispatch_bsp(manifest):
        bsp_dispatched.append(manifest)
        from bakar.bsp_model import get_model

        return ("nxp", get_model("nxp"))

    monkeypatch.setattr(build_mod, "_dispatch_from_yaml", fake_dispatch_yaml)
    monkeypatch.setattr(build_mod, "_dispatch_bsp", fake_dispatch_bsp)
    monkeypatch.setattr(flavors_cmd, "_dispatch_from_yaml", fake_dispatch_yaml)
    monkeypatch.setattr(flavors_cmd, "_dispatch_bsp", fake_dispatch_bsp)

    # Also stub run_build to prevent container invocation.
    monkeypatch.setattr(build_mod.step_kas, "run_build", lambda ctx, *, extra_overlays=None, show_layers=False: 0)

    result = runner.invoke(app, ["build", "--preset", "avocado-qemux86-64", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert yaml_dispatched, "_dispatch_from_yaml was not called for a generic/bbsetup preset"
    assert not bsp_dispatched, f"_dispatch_bsp must not be called for a generic preset, got {bsp_dispatched!r}"


def test_nxp_preset_output_path_contains_manifest_version(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An NXP preset build resolves into a directory whose path contains the manifest version.

    The workspace passed to resolve() for preset builds is augmented with
    compose_preset_output_path(), so the resulting bsp_root (and runs_dir)
    embed the manifest version string (e.g. "6.6.52-2.2.2") rather than
    landing in the plain workspace/nxp/ tree that non-preset builds use.
    """
    _stub_user_config_loader(monkeypatch, hashserv=False)
    nxp_preset = _make_nxp_preset()
    _stub_preset_loader(monkeypatch, [nxp_preset])

    import bakar.config_resolve as config_mod

    resolved_workspaces: list = []
    original_resolve = config_mod.resolve

    def capturing_resolve(request):
        resolved_workspaces.append(request.workspace)
        return original_resolve(request)

    monkeypatch.setattr(config_mod, "resolve", capturing_resolve)
    _stub_dispatchers(monkeypatch)

    result = runner.invoke(app, ["build", "--preset", "imx8mp-scarthgap", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert resolved_workspaces, "resolve() was not called"
    ws_path = resolved_workspaces[0]
    assert ws_path is not None
    assert "6.6.52-2.2.2" in str(ws_path), f"expected manifest version '6.6.52-2.2.2' in workspace path '{ws_path}'"


# ---------------------------------------------------------------------------
# Multi-release fan-out tests (task 3.3)
# ---------------------------------------------------------------------------


def _make_multi_release_nxp_preset() -> Any:
    """Return a two-release NXP PresetEntry with distinct manifests."""
    from bakar.preset_config import PresetEntry

    return PresetEntry(
        name="imx8mp-all-releases",
        family="nxp",
        machine="imx8mp-var-dart",
        distro="fsl-imx-xwayland",
        image="core-image-minimal",
        manifests=["imx-6.6.52-2.2.2.xml", "imx-6.12.0-1.0.0.xml"],
        branches=["scarthgap", "styhead"],
    )


def _make_multi_release_bbsetup_preset(tmp_path: Path) -> Any:
    """Return a two-release bbsetup PresetEntry with two distinct kas YAML stems."""
    from bakar.preset_config import PresetEntry

    yaml_a = tmp_path / "qemux86-64.yml"
    yaml_b = tmp_path / "qemuarm64.yml"
    yaml_a.write_text("header:\n  version: 14\nmachine: qemux86-64\n")
    yaml_b.write_text("header:\n  version: 14\nmachine: qemuarm64\n")
    return PresetEntry(
        name="avocado-all-machines",
        family="generic",
        machine="qemux86-64",
        image="avocado-os",
        kas_yamls=[str(yaml_a), str(yaml_b)],
    )


def _stub_single_release_runner(monkeypatch: pytest.MonkeyPatch, *, fail_index: int | None = None) -> list[int]:
    """Stub _run_single_preset_release to record calls and optionally fail one release.

    Returns the list of spec_index values passed to the stub so tests can
    assert sequential execution order.
    """
    import bakar.commands.build as build_mod

    call_indices: list[int] = []

    def fake_run_single(preset, spec_index, **kwargs):
        call_indices.append(spec_index)
        return 1 if spec_index == fail_index else 0

    monkeypatch.setattr(build_mod, "_run_single_preset_release", fake_run_single)
    return call_indices


def test_multi_release_nxp_runs_two_builds_sequentially(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A two-release NXP preset triggers exactly two sequential _run_single_preset_release calls."""
    _stub_user_config_loader(monkeypatch, hashserv=False)
    preset = _make_multi_release_nxp_preset()
    _stub_preset_loader(monkeypatch, [preset])
    call_indices = _stub_single_release_runner(monkeypatch)

    result = runner.invoke(app, ["build", "--preset", "imx8mp-all-releases"])

    assert result.exit_code == 0, result.output
    assert call_indices == [0, 1], f"expected releases [0, 1] in order, got {call_indices!r}"


def test_multi_release_all_succeed_exits_zero(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multi-release preset where all releases pass exits with code 0."""
    _stub_user_config_loader(monkeypatch, hashserv=False)
    preset = _make_multi_release_nxp_preset()
    _stub_preset_loader(monkeypatch, [preset])
    _stub_single_release_runner(monkeypatch, fail_index=None)

    result = runner.invoke(app, ["build", "--preset", "imx8mp-all-releases"])

    assert result.exit_code == 0, (
        f"expected exit 0 when all releases succeed, got {result.exit_code}; output: {result.output}"
    )


def test_multi_release_one_fails_exits_nonzero(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multi-release preset where one release fails exits with code 1."""
    _stub_user_config_loader(monkeypatch, hashserv=False)
    preset = _make_multi_release_nxp_preset()
    _stub_preset_loader(monkeypatch, [preset])
    # Release at index 1 (second release) fails.
    _stub_single_release_runner(monkeypatch, fail_index=1)

    result = runner.invoke(app, ["build", "--preset", "imx8mp-all-releases"])

    assert result.exit_code != 0, f"expected non-zero exit when a release fails, got 0; output: {result.output}"
    assert result.exit_code == 1, f"expected exit code 1, got {result.exit_code}"


def test_multi_release_both_releases_still_run_when_first_fails(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All releases run even when an earlier release fails (fan-out, not fail-fast)."""
    _stub_user_config_loader(monkeypatch, hashserv=False)
    preset = _make_multi_release_nxp_preset()
    _stub_preset_loader(monkeypatch, [preset])
    # Release at index 0 (first release) fails; second must still be attempted.
    call_indices = _stub_single_release_runner(monkeypatch, fail_index=0)

    result = runner.invoke(app, ["build", "--preset", "imx8mp-all-releases"])

    assert result.exit_code == 1, f"expected exit 1 when first release fails, got {result.exit_code}"
    assert call_indices == [0, 1], f"expected both releases attempted in order, got {call_indices!r}"


def test_multi_release_summary_table_printed(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Rich summary table is printed after a multi-release build with two distinct release IDs."""
    _stub_user_config_loader(monkeypatch, hashserv=False)
    preset = _make_multi_release_nxp_preset()
    _stub_preset_loader(monkeypatch, [preset])
    _stub_single_release_runner(monkeypatch)

    result = runner.invoke(app, ["build", "--preset", "imx8mp-all-releases"])

    assert result.exit_code == 0, result.output
    # Both manifest-version strings must appear in the summary table output.
    assert "6.6.52-2.2.2" in result.output, f"expected first release ID in output, got: {result.output!r}"
    assert "6.12.0-1.0.0" in result.output, f"expected second release ID in output, got: {result.output!r}"


def test_multi_release_bbsetup_distinct_output_dirs(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A two-release bbsetup preset produces two distinct output dir names (by kas YAML stem)."""
    _stub_user_config_loader(monkeypatch, hashserv=False)
    preset = _make_multi_release_bbsetup_preset(tmp_path)
    _stub_preset_loader(monkeypatch, [preset])

    import bakar.commands.build as build_mod
    from bakar.build_layout import compose_preset_output_path

    # Capture the output subdirs computed for each release.
    captured_subdirs: list[str] = []

    def capturing_runner(active_preset, spec_index, **kwargs):
        captured_subdirs.append(compose_preset_output_path(active_preset, spec_index))
        return 0

    monkeypatch.setattr(build_mod, "_run_single_preset_release", capturing_runner)

    result = runner.invoke(app, ["build", "--preset", "avocado-all-machines"])

    assert result.exit_code == 0, result.output
    assert len(captured_subdirs) == 2, f"expected 2 release output dirs, got {captured_subdirs!r}"
    assert captured_subdirs[0] != captured_subdirs[1], (
        f"expected distinct output dirs for two kas YAML stems, got: {captured_subdirs!r}"
    )
    # Each stem should appear in the corresponding output dir name.
    assert "qemux86-64" in captured_subdirs[0], f"expected qemux86-64 stem in first dir: {captured_subdirs[0]!r}"
    assert "qemuarm64" in captured_subdirs[1], f"expected qemuarm64 stem in second dir: {captured_subdirs[1]!r}"


def _capture_resolved(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, BuildConfig]]:
    """Record the workspace name and the BuildConfig of every resolve() call."""
    import bakar.config_resolve as config_mod

    seen: list[tuple[str, BuildConfig]] = []
    original_resolve = config_mod.resolve

    def capturing_resolve(request):
        cfg = original_resolve(request)
        seen.append((request.workspace.name, cfg))
        return cfg

    monkeypatch.setattr(config_mod, "resolve", capturing_resolve)
    return seen


@pytest.mark.usefixtures("workspace")
@pytest.mark.parametrize("source", ["flag", "env"])
@pytest.mark.parametrize(
    ("field", "value", "name"),
    [
        ("machine", "other", "fsl-imx-xwayland-other-6.6.52-2.2.2"),
        ("distro", "other", "other-imx8mp-var-dart-6.6.52-2.2.2"),
        ("manifest", "imx-6.12.49-2.2.0.xml", "fsl-imx-xwayland-imx8mp-var-dart-6.12.49-2.2.0"),
    ],
)
def test_preset_override_names_and_builds_the_given_value(
    request: pytest.FixtureRequest, source: str, field: str, value: str, name: str
) -> None:
    runner: _CliRunner = request.getfixturevalue("runner")
    monkeypatch: pytest.MonkeyPatch = request.getfixturevalue("monkeypatch")
    _stub_user_config_loader(monkeypatch, hashserv=False)
    _stub_preset_loader(monkeypatch, [_make_nxp_preset()])
    _stub_dispatchers(monkeypatch)
    seen = _capture_resolved(monkeypatch)
    if source == "env":
        monkeypatch.setenv(f"BAKAR_{field.upper()}", value)
    flags = [f"--{field}", value] if source == "flag" else []

    result = runner.invoke(app, ["build", "--preset", "imx8mp-scarthgap", "--dry-run", *flags])

    assert result.exit_code == 0, result.output
    assert seen[0][0] == name
    assert getattr(seen[0][1], field) == value


@pytest.mark.usefixtures("workspace")
@pytest.mark.parametrize(
    ("kas_machine_line", "env_key", "machine"),
    [
        ("machine: qemux86-64\n", "KAS_MACHINE", "other"),
        # kas builds the machine of its files, so BAKAR_MACHINE names nothing here.
        ("machine: qemux86-64\n", "BAKAR_MACHINE", "qemux86-64"),
        ("", "BAKAR_MACHINE", "other"),
    ],
)
def test_preset_override_of_a_kas_file_machine_names_what_is_built(
    runner: _CliRunner, monkeypatch: pytest.MonkeyPatch, kas_machine_line: str, env_key: str, machine: str
) -> None:
    _stub_user_config_loader(monkeypatch, hashserv=False)
    # The workspace fixture made this the current directory.
    preset = _make_generic_preset(Path.cwd())
    Path(preset.kas_yaml).write_text(f"header:\n  version: 14\n{kas_machine_line}")
    _stub_preset_loader(monkeypatch, [preset])
    _stub_dispatchers(monkeypatch)
    seen = _capture_resolved(monkeypatch)
    monkeypatch.setenv(env_key, "other")

    result = runner.invoke(app, ["build", "--preset", "avocado-qemux86-64", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert seen[0][0] == f"avocado-os-{machine}"
    assert seen[0][1].machine == machine


@pytest.mark.parametrize("source", ["flag", "env"])
def test_preset_override_reaches_every_release_banner_and_summary(
    runner: _CliRunner, workspace: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    _stub_user_config_loader(monkeypatch, hashserv=False)
    _stub_preset_loader(monkeypatch, [_make_multi_release_nxp_preset()])
    _stub_dispatchers(monkeypatch)
    seen = _capture_resolved(monkeypatch)
    flags = ["-m", "m2", "-d", "d2"]
    if source == "env":
        flags = []
        monkeypatch.setenv("BAKAR_MACHINE", "m2")
        monkeypatch.setenv("BAKAR_DISTRO", "d2")
        # One manifest cannot stand for a list of them.
        monkeypatch.setenv("BAKAR_MANIFEST", "imx-6.1.1-1.0.0.xml")

    result = runner.invoke(app, ["build", "--preset", "imx8mp-all-releases", "--dry-run", *flags])

    assert result.exit_code == 0, result.output
    names = ["d2-m2-6.6.52-2.2.2", "d2-m2-6.12.0-1.0.0"]
    assert [name for name, _ in seen] == names
    assert [(cfg.machine, cfg.distro) for _, cfg in seen] == [("m2", "d2")] * 2
    assert [cfg.manifest for _, cfg in seen] == ["imx-6.6.52-2.2.2.xml", "imx-6.12.0-1.0.0.xml"]
    for name in names:
        assert result.output.count(name) >= 2, result.output


def test_preset_override_names_a_release_that_was_not_started(
    runner: _CliRunner, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_user_config_loader(monkeypatch, hashserv=False)
    _stub_preset_loader(monkeypatch, [_make_multi_release_nxp_preset()])

    def interrupted(*_args: object, **_kwargs: object) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(build_cmd, "_run_single_preset_release", interrupted)

    result = runner.invoke(app, ["build", "--preset", "imx8mp-all-releases", "-m", "m2"])

    assert result.exit_code == 1, result.output
    assert "fsl-imx-xwayland-m2-6.12.0-1.0.0" in result.output


@pytest.mark.parametrize("family", ["nxp", "generic"])
@pytest.mark.parametrize("given", [["-f", "imx-6.12.49-2.2.0.xml"], ["my.yml"]])
@pytest.mark.usefixtures("generic_yaml")
def test_preset_override_of_the_file_is_refused_on_multi_release(
    runner: _CliRunner, workspace: Path, monkeypatch: pytest.MonkeyPatch, given: list[str], family: str
) -> None:
    _stub_user_config_loader(monkeypatch, hashserv=False)
    preset = _make_multi_release_nxp_preset() if family == "nxp" else _make_multi_release_bbsetup_preset(workspace)
    _stub_preset_loader(monkeypatch, [preset])
    built = _stub_single_release_runner(monkeypatch)

    result = runner.invoke(app, ["build", "--preset", preset.name, *given])

    assert result.exit_code == 2, result.output
    assert "cannot be combined with a multi-release preset" in " ".join(result.output.split())
    assert built == []


def test_multi_release_ctx_carries_every_flag_unchanged(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Every _ReleaseCtx field equals the flag build() was invoked with.

    The two older stubs above bind only the positional arguments and discard
    ``**kwargs``, so nothing they assert would notice a field dropped or
    transposed while packing the context. This one captures the context object
    itself and compares it field-by-field against a flag set where no value is
    the default.
    """
    _stub_user_config_loader(monkeypatch, hashserv=False)
    preset = _make_multi_release_bbsetup_preset(tmp_path)
    _stub_preset_loader(monkeypatch, [preset])

    import bakar.commands.build as build_mod

    captured: list[object] = []

    def capturing_runner(active_preset, spec_index, **kwargs):
        captured.append(kwargs["ctx"])
        return 0

    monkeypatch.setattr(build_mod, "_run_single_preset_release", capturing_runner)

    ws_dir = tmp_path / "ctx-workspace"
    ws_dir.mkdir()

    result = runner.invoke(
        app,
        [
            "--sccache-scheduler",
            "http://sched.example:10600",
            "build",
            "--preset",
            "avocado-all-machines",
            "--workspace",
            str(ws_dir),
            "--machine",
            "ctx-machine",
            "--distro",
            "ctx-distro",
            "--image",
            "ctx-image",
            "--branch",
            "ctx-branch",
            "--skip-sync",
            "--dry-run",
            "--keep-going",
            "--clean",
            "--show-layers",
            "--sstate-mirror",
            "http://mirror.example/sstate",
            "--target",
            "ctx-target",
            "--no-capture-graph",
        ],
    )

    assert result.exit_code == 0, result.output
    assert len(captured) == 2, f"expected one ctx per release, got {len(captured)}"

    expected = {
        "workspace_root": ws_dir.resolve(),
        "machine": "ctx-machine",
        "distro": "ctx-distro",
        "image": "ctx-image",
        "branch": "ctx-branch",
        "skip_sync": True,
        "dry_run": True,
        "keep_going": True,
        "clean": True,
        "show_layers": True,
        "sstate_mirror": "http://mirror.example/sstate",
        "sccache_scheduler": "http://sched.example:10600",
        "target": "ctx-target",
        "no_capture_graph": True,
    }
    for ctx in captured:
        for field, want in expected.items():
            assert getattr(ctx, field) == want, f"_ReleaseCtx.{field}: expected {want!r}, got {getattr(ctx, field)!r}"
    # Guards against a field being added to the dataclass but left unasserted.
    # dataclasses.fields() needs a dataclass; the value is typed `object`.
    assert {f.name for f in dataclasses.fields(captured[0])} == set(expected)  # ty: ignore[invalid-argument-type]


def test_release_ctx_optional_fields_default_to_none(tmp_path: Path) -> None:
    """sccache_scheduler and target keep their None defaults after the pack."""
    from bakar.commands._build_flavors import _ReleaseCtx

    ctx = _ReleaseCtx(
        workspace_root=tmp_path,
        machine=None,
        distro=None,
        image=None,
        branch=None,
        skip_sync=False,
        dry_run=False,
        keep_going=False,
        clean=False,
        show_layers=False,
        sstate_mirror=None,
    )

    assert ctx.sccache_scheduler is None
    assert ctx.target is None


# (global_flags, build_flags, field) - one boolean set per case. `--host` and
# `--container` are root-callback flags, the rest belong to `build`, so the
# argv shape differs per case and the tuple carries both halves.
_RELEASE_BOOL_CASES = [
    ([], ["--skip-sync"], "skip_sync"),
    ([], ["--dry-run"], "dry_run"),
    ([], ["--keep-going"], "keep_going"),
    ([], ["--clean"], "clean"),
    ([], ["--show-layers"], "show_layers"),
]


@pytest.mark.parametrize("case", _RELEASE_BOOL_CASES, ids=lambda c: c[2])
def test_release_ctx_sets_only_the_flag_passed(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    case: tuple[list[str], list[str], str],
) -> None:
    """One boolean at a time: the named field is set and its neighbours are not.

    The all-flags test above sets all seven booleans to True, so every one of
    the 21 pairwise transpositions among them reads back identical and passes.
    Swapping ``dry_run`` and ``clean`` at the packing site is the concrete
    case: a ``--dry-run`` multi-release build would take the ``if ctx.clean``
    branch and delete the build tree. Setting exactly one boolean per case is
    what makes the values differ, which is what catches a swapped pair.

    Parametrized over one case tuple rather than three separate arguments
    because a test taking six fixtures trips ruff ``PLR0913``.
    """
    import dataclasses

    import bakar.commands.build as build_mod
    from bakar.commands._build_flavors import _ReleaseCtx

    global_flags, build_flags, field = case

    bool_fields = [f.name for f in dataclasses.fields(_ReleaseCtx) if f.type == "bool"]
    assert field in bool_fields, f"{field} is not a bool field of _ReleaseCtx"

    _stub_user_config_loader(monkeypatch, hashserv=False)
    preset = _make_multi_release_bbsetup_preset(tmp_path)
    _stub_preset_loader(monkeypatch, [preset])

    captured: list[object] = []

    def capturing_runner(active_preset, spec_index, **kwargs):
        captured.append(kwargs["ctx"])
        return 0

    monkeypatch.setattr(build_mod, "_run_single_preset_release", capturing_runner)

    result = runner.invoke(
        app,
        [*global_flags, "build", "--preset", "avocado-all-machines", *build_flags],
    )

    assert result.exit_code == 0, result.output
    assert captured, "expected at least one _ReleaseCtx"
    ctx = captured[0]

    for name in bool_fields:
        want = name == field
        assert getattr(ctx, name) is want, (
            f"passing {' '.join([*global_flags, *build_flags])} should set only {field}: "
            f"_ReleaseCtx.{name} is {getattr(ctx, name)!r}"
        )


# ---------------------------------------------------------------------------
# build_stop integration (task 4.3)
#
# run_build() calls build_stop.check_unclean_stop(cfg.bsp_root, log.console)
# near the top, and _run_pty_with_ui() writes/removes build.pid around the
# subprocess. These tests stub the heavy parts (the PTY-driven kas-container
# invocation) and assert the build_stop wiring fires. Monkeypatching is
# module-qualified (step_kas.<attr>) to match the established style above.
# ---------------------------------------------------------------------------


def _build_ctx(tmp_path: Path, log: RunLogger) -> KasBuildContext:
    """A KasBuildContext whose kas YAML lives under bsp_root so the real
    _resolve_user_yaml / materialize_overlay path runs without stubbing.

    bsp_root for a generic cfg with no kas_yaml_override is workspace/generic,
    so both the YAML and the overlay are written there.
    """
    cfg = _make_cfg(tmp_path)
    bsp_root = cfg.bsp_root
    bsp_root.mkdir(parents=True, exist_ok=True)
    kas_yaml = bsp_root / "build.yml"
    kas_yaml.write_text("header:\n  version: 14\nmachine: qemux86-64\n")
    overlay = bsp_root / "overlay.yml"
    overlay.write_text("header:\n  version: 14\n")
    return KasBuildContext(cfg=cfg, log=log, kas_yaml=kas_yaml, overlay_source=overlay)


def test_run_build_invokes_check_unclean_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_build calls build_stop.check_unclean_stop(cfg.bsp_root, ...) before building.

    The heavy PTY-driven kas-container invocation is stubbed via
    _run_pty_with_ui so no real subprocess launches; clear_stale_bitbake_locks
    is stubbed to skip the /proc lock scan. The assertion pins the first
    positional argument to cfg.bsp_root so a wrong-path regression fails loudly.
    """
    recorded: list[tuple[Path, str]] = []

    monkeypatch.setattr(
        step_kas.build_stop,
        "check_unclean_stop",
        lambda bsp_root, console, **kw: recorded.append((bsp_root, kw["build_dir_name"])),
    )
    monkeypatch.setattr(step_kas, "clear_stale_bitbake_locks", lambda cfg: lock_gate.LockClearOutcome(removed=[]))
    monkeypatch.setattr(step_kas, "_run_pty_with_ui", lambda *a, **kw: _PtyOutcome(rc=0))

    with RunLogger(runs_dir=tmp_path / "runs") as log:
        ctx = _build_ctx(tmp_path, log)
        rc = step_kas.run_build(ctx)

    assert rc == 0
    assert recorded == [(ctx.cfg.bsp_root, ctx.cfg.build_dir_name)], f"unexpected call: {recorded!r}"


def test_run_build_writes_then_removes_build_pid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_run_pty_with_ui writes build.pid after Popen and removes it on exit.

    Drives the REAL _run_pty_with_ui (so the write_pid/remove_pid wiring is
    exercised, not stubbed) but fakes subprocess.Popen so no kas-container
    launches: the fake proc exits immediately (wait/poll return 0). Recording
    write_pid/remove_pid confirms both fire in order; asserting no build.pid
    remains confirms the success path leaves a clean run dir.
    """
    calls: list[tuple[str, int]] = []

    def rec_write(run_dir, pgid):
        calls.append(("write", pgid))

    def rec_remove(run_dir):
        calls.append(("remove", 0))

    monkeypatch.setattr(launch_record, "write_pid", rec_write)
    monkeypatch.setattr(launch_record, "remove_pid", rec_remove)
    monkeypatch.setattr(step_kas.build_stop, "check_unclean_stop", lambda *a, **kw: None)
    monkeypatch.setattr(step_kas, "clear_stale_bitbake_locks", lambda cfg: lock_gate.LockClearOutcome(removed=[]))
    # Not exercising the cache-mount/daemon-state launch gate here - it probes
    # real subprocesses via bakar.mounts, which would otherwise pick up the
    # fake Popen patched below onto the shared subprocess module.
    monkeypatch.setattr(kas_shell, "cache_mount_refusal", lambda cfg, **_kw: None)
    # Same reason for the build env: it starts the prserv/hashserv daemons,
    # which spawn through the faked Popen.
    monkeypatch.setattr(kas_env, "_build_env", lambda cfg, **_kw: {})

    class _FakeProc:
        pid = 424242

        def wait(self) -> int:
            return 0

        def poll(self) -> int:
            return 0

    monkeypatch.setattr(kas_pty.subprocess, "Popen", lambda *a, **kw: _FakeProc())

    with RunLogger(runs_dir=tmp_path / "runs") as log:
        ctx = _build_ctx(tmp_path, log)
        rc = step_kas.run_build(ctx)
        build_pid = log.run_dir / "build.pid"
        leftover = build_pid.exists()

    assert rc == 0
    assert calls == [("write", 424242), ("remove", 0)], f"expected write then remove, got {calls!r}"
    assert not leftover, "build.pid must be removed on the clean-exit path"


# ---------------------------------------------------------------------------
# Build-end cache-usage summary: printed at the post-block site (after the
# live frame has closed), plain (markup=False) so its literal brackets survive.
# ---------------------------------------------------------------------------


def test_build_end_summary_prints_after_frame(tmp_path: Path) -> None:
    """The ``bakar[cache]`` summary reaches the console AFTER the final frame line.

    Drives the plain-mode teardown: a ``_PlainFrameController`` emits a final
    heartbeat line and closes, then the post-block ``_print_cache_summary`` (the
    same helper the runner's finally calls) prints the summary. Asserts the
    summary lands after the frame line, carries no ANSI, and keeps its literal
    brackets intact (the ``markup=False`` guard).
    """
    import threading
    from io import StringIO

    from rich.console import Console

    from bakar.output_mode import OutputMode
    from bakar.steps.build_ui import BuildUIState
    from bakar.steps.kas_build import _PlainFrameController, _print_cache_summary

    buf = StringIO()
    capture = Console(no_color=True, force_terminal=False, file=buf, width=200)
    with RunLogger(runs_dir=tmp_path / "runs", render_console=capture) as log:
        ui = BuildUIState(start_monotonic=1.0)
        ui.process_line("Running task 1 of 2")
        stop = threading.Event()
        stop.set()  # the plain frame loop exits on the first wait and joins immediately
        with _PlainFrameController(ui, log.console, stop) as live:
            frame_line = plain_status_line(ui)
            assert frame_line is not None
            live.console.print(frame_line, markup=False)
        # Post-block: the frame has closed; print the build-end summary.
        doc = {"cache_hits": 5, "cache_misses": 2, "hit_rate": 71.4, "window": "build"}
        _print_cache_summary(log, "ccache", doc, OutputMode.PLAIN)

    out = buf.getvalue()
    assert "bakar[cache]" in out  # (i) reaches the captured console
    assert out.index("bakar[build]") < out.index("bakar[cache]")  # (ii) after the frame line
    assert "\x1b" not in out  # (iii) no ANSI
    assert "[cache]" in out  # (iv) literal brackets intact (markup=False)


def test_print_cache_summary_emits_nothing_when_no_backend(tmp_path: Path) -> None:
    """No backend active -> no summary line at all."""
    from io import StringIO

    from rich.console import Console

    from bakar.output_mode import OutputMode
    from bakar.steps.kas_build import _print_cache_summary

    buf = StringIO()
    capture = Console(no_color=True, force_terminal=False, file=buf, width=200)
    with RunLogger(runs_dir=tmp_path / "runs", render_console=capture) as log:
        _print_cache_summary(log, None, None, OutputMode.PLAIN)
    assert "bakar[cache]" not in buf.getvalue()


def test_capture_graph_defaults_on_for_a_byo_build(
    runner: _CliRunner,
    workspace: Path,
    generic_yaml: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No flag, no config: the resolved cfg still asks for the capture."""
    _stub_user_config_loader(monkeypatch, hashserv=False)
    seen: list[bool] = []

    def fake_run_build(ctx, **_kw):
        seen.append(ctx.cfg.capture_graph)
        return 0

    monkeypatch.setattr(build_cmd.step_kas, "run_build", fake_run_build)

    result = runner.invoke(app, ["build", str(generic_yaml)])

    assert result.exit_code == 0, result.output
    assert seen == [True]


def test_no_capture_graph_reaches_the_byo_build_config(
    runner: _CliRunner,
    workspace: Path,
    generic_yaml: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--no-capture-graph`` lands on the cfg the build step actually reads.

    The flag is only worth anything if it survives every ``replace()`` the
    resolution tail applies, so the assertion is on the cfg handed to
    ``run_build`` rather than on the parsed parameter.
    """
    _stub_user_config_loader(monkeypatch, hashserv=False)
    seen: list[bool] = []

    def fake_run_build(ctx, **_kw):
        seen.append(ctx.cfg.capture_graph)
        return 0

    monkeypatch.setattr(build_cmd.step_kas, "run_build", fake_run_build)

    result = runner.invoke(app, ["build", str(generic_yaml), "--no-capture-graph"])

    assert result.exit_code == 0, result.output
    assert seen == [False]


def test_no_capture_graph_reaches_the_bbsetup_ctx(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The bbsetup family gets the flag too.

    bbsetup resolves its own cfg inside ``_build_flavors``, so a flag folded in
    only on the byo/manifest tail would silently do nothing here - which is the
    failure mode this asserts against.
    """
    _stub_user_config_loader(monkeypatch, hashserv=False)
    setup_dir = tmp_path / "bbsetup-ws"
    setup_dir.mkdir()
    monkeypatch.setattr(build_cmd, "_bbsetup_workspace", lambda _ws: setup_dir)

    captured: list[flavors_cmd._BbsetupCtx] = []
    monkeypatch.setattr(build_cmd, "_run_bbsetup_build", lambda _d, ctx: captured.append(ctx))

    result = runner.invoke(app, ["build", "--no-capture-graph"])

    assert result.exit_code == 0, result.output
    assert [c.no_capture_graph for c in captured] == [True]


def test_build_clean_refuses_when_a_peer_holds_the_marker(
    runner: _CliRunner,
    workspace: Path,
    generic_yaml: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``build --clean`` hits the live-build gate before it removes anything.

    Only ``lock_mutation_guard`` is patched, so the real ``_refuse_if_build_live``
    and ``_clean_build_dir`` run. A peer-held verdict must exit 1 naming the
    marker and the by-hand clear, leave the build directory alone, and never
    reach the sync or kas build step.
    """
    from pathlib import Path as _Path

    from bakar import lock_gate

    _stub_user_config_loader(monkeypatch, hashserv=False)

    seen: list[BuildConfig] = []
    marker = _Path(workspace) / "build" / "bakar-lock-owner.marker"
    refusal = lock_gate.LockRefusal(reason="peer-held", host="pc2", marker=marker)

    def fake_guard(cfg: BuildConfig) -> lock_gate.LockRefusal:
        seen.append(cfg)
        return refusal

    monkeypatch.setattr(lock_gate, "lock_mutation_guard", fake_guard)

    started: list[str] = []
    monkeypatch.setattr(build_cmd.step_kas, "run_build", lambda *a, **kw: started.append("run_build") or 0)
    monkeypatch.setattr(build_cmd, "_run_byo_build", lambda *a, **kw: started.append("byo"))
    monkeypatch.setattr(build_cmd, "_run_manifest_build", lambda *a, **kw: started.append("manifest"))

    build_dir = generic_yaml.parent / "build"
    build_dir.mkdir()
    sentinel = build_dir / "keep.txt"
    sentinel.write_text("keep")

    result = runner.invoke(app, ["build", str(generic_yaml), "--clean"])

    assert result.exit_code == 1, result.output
    assert len(seen) == 1, "the real gate must have run exactly once"
    assert seen[0].bsp_root / seen[0].build_dir_name == build_dir
    # Rich wraps the message at the terminal width, so compare with whitespace removed.
    flat = "".join(result.output.split())
    assert "".join(str(marker).split()) in flat
    assert "byhand" in flat
    assert sentinel.read_text() == "keep"
    assert started == []


@pytest.mark.parametrize("flags", [["--dry-run"], ["--dry-run-script", "-"]])
def test_build_clean_dry_run_keeps_the_build_dir(
    runner: _CliRunner,
    workspace: Path,
    generic_yaml: Path,
    monkeypatch: pytest.MonkeyPatch,
    flags: list[str],
) -> None:
    """A preview with ``--clean`` deletes nothing."""
    _stub_user_config_loader(monkeypatch, hashserv=False)
    _stub_generate_script(monkeypatch)
    monkeypatch.setattr(kas_dryrun, "dry_run_preview_lines", lambda *a, **kw: [])

    sentinel = generic_yaml.parent / "build" / "keep.txt"
    sentinel.parent.mkdir()
    sentinel.write_text("keep")

    result = runner.invoke(app, ["build", str(generic_yaml), "--clean", *flags])

    assert result.exit_code == 0, result.output
    assert sentinel.read_text() == "keep"


def test_multi_release_clean_dry_run_deletes_nothing(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The preset fan-out honours ``--dry-run`` before it honours ``--clean``."""
    import bakar.commands._build_flavors as flavors_cmd

    _stub_user_config_loader(monkeypatch, hashserv=False)
    _stub_preset_loader(monkeypatch, [_make_multi_release_bbsetup_preset(tmp_path)])
    cleaned: list[object] = []
    monkeypatch.setattr(flavors_cmd, "_clean_build_dir", cleaned.append)
    ran: list[object] = []
    monkeypatch.setattr(flavors_cmd, "_run_byo_build", lambda cfg, *a, **kw: ran.append(cfg))

    result = runner.invoke(app, ["build", "--preset", "avocado-all-machines", "--clean", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert len(ran) == 2, result.output
    assert cleaned == []


# ---------------------------------------------------------------------------
# A refused request is refused before --clean removes anything
# ---------------------------------------------------------------------------


def _feed_host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, missing: str | None = None) -> None:
    """Satisfy the feed's host tools (all but ``missing``) and layer scripts; the other checks stay real."""
    scripts = tmp_path / "meta-avocado" / "scripts"
    scripts.mkdir(parents=True)
    for name in ("render-pool-local.py", "repo-stage-rpms.sh"):
        (scripts / name).write_text("#!/bin/sh\n")
        (scripts / name).chmod(0o755)
    monkeypatch.setattr("shutil.which", lambda tool, *a, **k: None if tool == missing else f"/usr/bin/{tool}")
    monkeypatch.setattr(feed_ops.feed, "meta_avocado_scripts", lambda _yaml: scripts)


def _built_workspace(monkeypatch: pytest.MonkeyPatch, workspace: Path) -> tuple[Path, list[Any]]:
    """Leave a file below ``build/`` and record every build step that is reached.

    ``_feed_host`` puts a meta-avocado checkout into the workspace, so ``my.yml``
    builds below ``build-my/``.
    """
    _stub_user_config_loader(monkeypatch, hashserv=False)
    sentinel = workspace / "build-my" / "build" / "keep.txt"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_text("keep")
    reached: list[Any] = []
    monkeypatch.setattr(build_cmd, "_run_byo_build", lambda _cfg, _log, ctx: reached.append(ctx))
    return sentinel, reached


@pytest.mark.parametrize("flag", ["--sbom", "--feed"])
def test_build_clean_refused_request_removes_nothing(
    runner: _CliRunner,
    workspace: Path,
    generic_yaml: Path,
    monkeypatch: pytest.MonkeyPatch,
    flag: str,
) -> None:
    """Without the SBOM filter, or without ``createrepo_c``, the build directory survives the exit 2."""
    _feed_host(monkeypatch, workspace, missing="createrepo_c")
    sentinel, reached = _built_workspace(monkeypatch, workspace)

    result = runner.invoke(app, ["build", str(generic_yaml), "--clean", flag])

    assert result.exit_code == 2, result.output
    assert f"{flag} cannot run" in result.output
    assert sentinel.read_text() == "keep"
    assert reached == []


def test_build_clean_with_satisfied_requests_removes_the_build_dir(
    runner: _CliRunner,
    workspace: Path,
    generic_yaml: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _feed_host(monkeypatch, workspace)
    publish = sbom_publish.sbom_lib_dir(workspace) / "avocado_sbom" / "publish.py"
    publish.parent.mkdir(parents=True)
    publish.write_text("")
    sentinel, reached = _built_workspace(monkeypatch, workspace)

    result = runner.invoke(app, ["build", str(generic_yaml), "--clean", "--sbom", "--feed"])

    assert result.exit_code == 0, result.output
    assert not sentinel.exists(), result.output
    assert len(reached) == 1
    assert reached[0].sbom is not None
    assert reached[0].feed is not None


@pytest.mark.parametrize("clean_flags", [[], ["--clean"]])
def test_build_typed_feed_pair_is_checked_only_against_output_that_is_kept(
    runner: _CliRunner,
    workspace: Path,
    generic_yaml: Path,
    monkeypatch: pytest.MonkeyPatch,
    clean_flags: list[str],
) -> None:
    """Output that ``--clean`` is about to remove does not contradict a typed release."""
    _feed_host(monkeypatch, workspace)
    sentinel, reached = _built_workspace(monkeypatch, workspace)
    images = sentinel.parent / "tmp" / "deploy" / "images" / "qemux86-64"
    images.mkdir(parents=True)
    (images / "image-qemux86-64.testdata.json").write_text('{"DISTRO_CODENAME": "2026/edge"}')
    rpm = sentinel.parent / "tmp" / "deploy" / "rpm"
    rpm.mkdir()
    (rpm / "avocado-repo.map").write_text("repo=target/qemux86-64\n")

    result = runner.invoke(app, ["build", str(generic_yaml), *clean_flags, "--feed", "--feed-release", "2025"])

    assert result.exit_code == (0 if clean_flags else 2), result.output
    assert sentinel.exists() is (not clean_flags)
    assert len(reached) == len(clean_flags)


def _fan_out(runner: _CliRunner, monkeypatch: pytest.MonkeyPatch) -> tuple[int, dict[str, str]]:
    """Build the two-release preset; return the exit code and what the summary says about each release."""
    _stub_user_config_loader(monkeypatch, hashserv=False)
    _stub_preset_loader(monkeypatch, [_make_multi_release_nxp_preset()])
    result = runner.invoke(app, ["build", "--preset", "imx8mp-all-releases"])
    _, _, summary = result.output.partition("Multi-release build summary")
    status = {}
    for release in ("6.6.52", "6.12.0"):
        row = next((line for line in summary.splitlines() if release in line), "")
        status[release] = next((s for s in ("not started", "stopped", "passed", "failed") if s in row), "no row")
    return result.exit_code, status


def _swallowed_interrupt(rc: int) -> int:
    """A step that takes the Ctrl-C itself, lets the build drain and returns an ordinary status."""
    with pytest.raises(KeyboardInterrupt):
        signal.raise_signal(signal.SIGINT)
    return rc


@pytest.mark.parametrize(("rc", "first"), [(2, "stopped"), (0, "passed")])
def test_a_ctrl_c_that_a_step_handles_ends_the_fan_out(
    runner: _CliRunner, workspace: Path, monkeypatch: pytest.MonkeyPatch, rc: int, first: str
) -> None:
    before = signal.getsignal(signal.SIGINT)
    monkeypatch.setattr(build_cmd, "_run_single_preset_release", lambda *_a, **_kw: _swallowed_interrupt(rc))
    assert _fan_out(runner, monkeypatch) == (1, {"6.6.52": first, "6.12.0": "not started"})
    assert signal.getsignal(signal.SIGINT) is before


def test_a_ctrl_c_that_no_step_handles_still_prints_the_summary(
    runner: _CliRunner, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def syncing(*_args: object, **_kwargs: object) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(build_cmd, "_run_single_preset_release", syncing)
    assert _fan_out(runner, monkeypatch) == (1, {"6.6.52": "stopped", "6.12.0": "not started"})


def test_a_ctrl_c_after_the_last_build_finished_is_a_success(
    runner: _CliRunner, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        build_cmd, "_run_single_preset_release", lambda _preset, index, **_kw: _swallowed_interrupt(0) if index else 0
    )
    assert _fan_out(runner, monkeypatch) == (0, {"6.6.52": "passed", "6.12.0": "passed"})


def test_an_ignored_ctrl_c_stays_ignored(runner: _CliRunner, workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A build that a script starts in the background runs with SIGINT ignored."""
    monkeypatch.setattr(
        build_cmd, "_run_single_preset_release", lambda *_a, **_kw: signal.raise_signal(signal.SIGINT) or 0
    )
    before = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        assert _fan_out(runner, monkeypatch) == (0, {"6.6.52": "passed", "6.12.0": "passed"})
    finally:
        signal.signal(signal.SIGINT, before)


def _stub_build(monkeypatch: pytest.MonkeyPatch, rc: int, *, stop: bool) -> None:
    """Keep the real release runner and replace only the build it starts."""

    def build(_cfg: object, log: RunLogger, _ctx: object) -> None:
        if stop:
            assert run_records.write_stop_request(log.run_dir)
        raise typer.Exit(rc)

    monkeypatch.setattr(flavors_cmd, "_run_manifest_build", build)


@pytest.mark.parametrize(("rc", "first"), [(2, "stopped"), (0, "passed")])
def test_a_recorded_stop_ends_the_fan_out(
    runner: _CliRunner, workspace: Path, monkeypatch: pytest.MonkeyPatch, rc: int, first: str
) -> None:
    """``bakar stop`` signals the build and not bakar, so the record is all the loop can see."""
    _stub_build(monkeypatch, rc, stop=True)
    assert _fan_out(runner, monkeypatch) == (1, {"6.6.52": first, "6.12.0": "not started"})


def test_a_release_killed_by_a_signal_is_a_failure_and_not_a_stop(
    runner: _CliRunner, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """bakar interrupts a build itself when a task fails; the next release is still built."""
    _stub_build(monkeypatch, 130, stop=False)
    assert _fan_out(runner, monkeypatch) == (1, {"6.6.52": "failed", "6.12.0": "failed"})


# ---------------------------------------------------------------------------
# A TI workspace cannot be cleaned without the sync that sets it up again
# ---------------------------------------------------------------------------


_TI_CONFIGS = [
    "processor-sdk-scarthgap-chromium-11.00.09.04-config_var01.txt",
    "processor-sdk-scarthgap-non-chromium-11.00.09.04-config_var02.txt",
]


@pytest.mark.parametrize("flags", [[], ["--dry-run"]])
def test_ti_clean_skip_sync_is_refused_and_removes_nothing(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    flags: list[str],
) -> None:
    """Only the sync writes TI's ``local.conf``, so a clean without it could never be built again."""
    _stub_user_config_loader(monkeypatch, hashserv=False)
    reached: list[object] = []
    monkeypatch.setattr(build_cmd, "_run_manifest_build", lambda *a, **kw: reached.append(a))
    conf = workspace / "ti" / "build" / "conf" / "local.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text("keep")

    result = runner.invoke(app, ["build", "-f", _TI_CONFIGS[0], "--clean", "--skip-sync", *flags])

    assert result.exit_code == 2, result.output
    assert "--clean cannot be combined with --skip-sync" in " ".join(result.output.split())
    assert conf.read_text() == "keep"
    assert reached == []


def test_ti_preset_clean_skip_sync_is_refused_for_each_release(
    runner: _CliRunner,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The multi-release fan-out has its own clean path and refuses there too."""
    import bakar.commands._build_flavors as flavors_cmd
    from bakar.preset_config import PresetEntry

    _stub_user_config_loader(monkeypatch, hashserv=False)
    preset = PresetEntry(
        name="ti-all",
        family="ti",
        machine="am62x-var-som",
        manifests=_TI_CONFIGS,
        branches=["scarthgap", "scarthgap"],
    )
    _stub_preset_loader(monkeypatch, [preset])
    removed: list[object] = []
    monkeypatch.setattr(flavors_cmd, "_clean_build_dir", removed.append)
    monkeypatch.setattr(flavors_cmd, "_run_manifest_build", lambda *a, **kw: removed.append("built"))

    result = runner.invoke(app, ["build", "--preset", "ti-all", "--clean", "--skip-sync"])

    assert result.exit_code == 1, result.output
    assert " ".join(result.output.split()).count("--clean cannot be combined with --skip-sync") == 2
    assert removed == []
