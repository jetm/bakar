"""Tests for the bbsetup ``layers/`` resolution in collect_layer_hashes.

Unlike test_layer_hashes.py (which mocks git), these tests create real git
repos under a bbsetup workspace's ``layers/`` dir and assert the collector
resolves a non-empty result with a real short hash per layer. This validates
design assumption A1: the explicit ``cfg.bsp_root/layers/<repo>`` strategy
yields a non-empty table for a synced bitbake-setup workspace.

Also covers the sub-app conversion of ``bakar layers`` (task 5.1):
- bare ``bakar layers`` still prints the git short-hash listing
- ``bakar layers inspect`` is recognized as a sub-verb
- ``bakar layers status`` is recognized as a sub-verb
"""

from __future__ import annotations

import json
import os
import subprocess
from contextlib import ExitStack, contextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

import bakar.commands.layers  # noqa: F401 - registers sub-app on app
from bakar.cli import app
from bakar.commands._helpers import QueryTarget, StackDispatch, resolve_query_target
from bakar.config import ResolveRequest
from bakar.config_resolve import resolve
from bakar.layers import collect_layer_hashes
from bakar.steps.kas_build import KasBuildContext

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

runner = CliRunner()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _git_repo(path: Path) -> None:
    """Create a git repo at ``path`` with a single commit."""
    path.mkdir(parents=True, exist_ok=True)
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    # Inherit PATH so git resolves; isolate from user/system git config so a
    # host commit.gpgsign or hooks path cannot break these commits.
    git_env = {
        **os.environ,
        **env,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True, env=git_env)
    (path / "README").write_text("x\n")
    subprocess.run(["git", "-C", str(path), "add", "README"], check=True, env=git_env)
    subprocess.run(
        ["git", "-C", str(path), "commit", "-q", "-m", "init"],
        check=True,
        env=git_env,
    )


def _write_bbsetup_bblayers(cfg, repos: list[str]) -> None:
    """Write a bblayers.conf using the ${TOPDIR}/../layers/<repo> layout."""
    conf = cfg.bblayers_conf
    conf.parent.mkdir(parents=True, exist_ok=True)
    lines = ['BBLAYERS ?= " \\']
    lines.extend(f"  ${{TOPDIR}}/../layers/{repo}/meta-{repo} \\" for repo in repos)
    lines.append('"')
    conf.write_text("\n".join(lines) + "\n")


def _env_dump(values: dict[str, str]) -> str:
    """Render a ``bitbake -e`` style dump: one ``VAR="value"`` line per entry."""
    return "".join(f'{var}="{value}"\n' for var, value in values.items())


# ---------------------------------------------------------------------------
# Original bbsetup collect_layer_hashes tests (preserved unchanged)
# ---------------------------------------------------------------------------


def test_bbsetup_layers_resolve_non_empty(tmp_path: Path) -> None:
    """A bbsetup workspace with layers/<repo> git repos yields a real table."""
    cfg = resolve(ResolveRequest(workspace=tmp_path, bsp_family="bbsetup"))
    repos = ["poky", "meta-openembedded"]
    _write_bbsetup_bblayers(cfg, repos)
    for repo in repos:
        _git_repo(cfg.bsp_root / "layers" / repo)

    result = collect_layer_hashes(cfg)

    resolved = {lh.repo: lh for lh in result if lh.repo in repos}
    assert set(resolved) == set(repos)
    for lh in resolved.values():
        assert lh.short_hash
        assert len(lh.short_hash) >= 7


def test_bbsetup_missing_layer_dir_omitted(tmp_path: Path) -> None:
    """A repo named in bblayers.conf with no layers/<repo> dir is skipped."""
    cfg = resolve(ResolveRequest(workspace=tmp_path, bsp_family="bbsetup"))
    _write_bbsetup_bblayers(cfg, ["poky", "ghost"])
    _git_repo(cfg.bsp_root / "layers" / "poky")  # ghost dir intentionally absent

    result = collect_layer_hashes(cfg)

    assert "poky" in {lh.repo for lh in result}
    assert "ghost" not in {lh.repo for lh in result}


def test_no_bblayers_returns_empty(tmp_path: Path) -> None:
    """A workspace with no bblayers.conf returns [] without raising."""
    cfg = resolve(ResolveRequest(workspace=tmp_path, bsp_family="bbsetup"))
    assert not cfg.bblayers_conf.is_file()

    assert collect_layer_hashes(cfg) == []


# ---------------------------------------------------------------------------
# Sub-app registration tests (task 5.1)
# ---------------------------------------------------------------------------


def test_layers_is_registered_command() -> None:
    """``bakar layers`` appears in the top-level --help."""
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "layers" in result.output


def test_layers_inspect_is_recognized_subverb() -> None:
    """``bakar layers inspect --help`` exits 0 and is not 'no such command'."""
    result = runner.invoke(app, ["layers", "inspect", "--help"])
    assert result.exit_code == 0
    assert "inspect" in result.output.lower() or "per-layer" in result.output.lower()


def test_layers_status_is_recognized_subverb() -> None:
    """``bakar layers status --help`` exits 0 and is not 'no such command'."""
    result = runner.invoke(app, ["layers", "status", "--help"])
    assert result.exit_code == 0
    assert "status" in result.output.lower() or "MACHINE" in result.output or "summary" in result.output.lower()


# ---------------------------------------------------------------------------
# Bare ``bakar layers`` preserved behaviour
# ---------------------------------------------------------------------------


def test_bare_layers_prints_hash_listing(tmp_path: Path) -> None:
    """Bare ``bakar layers`` still prints the git short-hash + branch listing."""
    fake_hash = [type("LH", (), {"repo": "poky", "short_hash": "abc1234", "branch": "main", "version": None})()]

    with (
        patch("bakar.commands.layers._normalize_dispatch", return_value=("nxp", MagicMock(), None, None)),
        patch("bakar.commands.layers._resolve_workspace", return_value=tmp_path),
        patch(
            "bakar.commands.layers.resolve_global_config",
            return_value=MagicMock(
                bblayers_conf=tmp_path / "build" / "conf" / "bblayers.conf",
                kas_yaml=None,
            ),
        ),
        patch("bakar.commands.layers.collect_layer_hashes", return_value=fake_hash),
        patch("bakar.commands._doctor_gate._print_layer_hashes") as mock_print,
    ):
        result = runner.invoke(app, ["layers"])

    assert result.exit_code == 0
    mock_print.assert_called_once()


def test_bare_layers_no_hashes_prints_hint(tmp_path: Path) -> None:
    """Bare ``bakar layers`` prints a hint when no layers exist yet."""
    with (
        patch("bakar.commands.layers._normalize_dispatch", return_value=("nxp", MagicMock(), None, None)),
        patch("bakar.commands.layers._resolve_workspace", return_value=tmp_path),
        patch(
            "bakar.commands.layers.resolve_global_config",
            return_value=MagicMock(
                bblayers_conf=tmp_path / "build" / "conf" / "bblayers.conf",
                kas_yaml=None,
            ),
        ),
        patch("bakar.commands.layers.collect_layer_hashes", return_value=[]),
    ):
        result = runner.invoke(app, ["layers"])

    assert result.exit_code == 0
    assert "no layers" in result.output


def test_bare_layers_unknown_subverb_exits_nonzero() -> None:
    """Passing an unknown sub-verb to layers exits non-zero."""
    result = runner.invoke(app, ["layers", "nonexistent-subverb"])
    assert result.exit_code != 0


# ---------------------------------------------------------------------------
# ``bakar layers inspect`` sub-command
# ---------------------------------------------------------------------------


def _make_cfg_mock(tmp_path: Path):
    """Return a minimal BuildConfig mock suitable for inspect/status tests."""
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    mock_cfg = MagicMock()
    mock_cfg.bblayers_conf = tmp_path / "build" / "conf" / "bblayers.conf"
    mock_cfg.bsp_root = tmp_path
    mock_cfg.kas_yaml = None
    mock_cfg.runs_dir = runs_dir
    # A MagicMock attribute is truthy; leave the hub probe off so it does not warn on stderr.
    mock_cfg.use_hub_mirror = False
    return mock_cfg


_UNSET = object()


@contextmanager
def patched_layers_cli(cfg, fake_capture, *, family="nxp", bsp=_UNSET, bblayer_paths=_UNSET):
    """Patch the shared dependencies every layers inspect/status test needs.

    Owns the RunLogger context-manager wiring plus the resolve_query_target,
    KasBuildContext, and kas_shell.run_shell_capture patches.
    Each caller supplies only its own ``fake_capture`` payload. Pass
    ``bblayer_paths`` for the inspect subcommand (which reads bblayers.conf);
    omit it for status (which does not) - that is the one-patch difference
    between the two subcommands.
    """
    bsp_val: Any = MagicMock() if bsp is _UNSET else bsp
    with ExitStack() as es:
        target = QueryTarget(family, bsp_val, cfg, MagicMock(), [])
        es.enter_context(patch("bakar.commands.layers.resolve_query_target", return_value=target))
        es.enter_context(
            patch(
                "bakar.commands._query_context.KasBuildContext",
                side_effect=lambda _cfg, log, *_args, **_kwargs: MagicMock(log=log),
            )
        )
        es.enter_context(patch("bakar.commands.layers.kas_shell.run_shell_capture", side_effect=fake_capture))
        if bblayer_paths is not _UNSET:
            es.enter_context(patch("bakar.commands.layers._collect_bblayer_paths", return_value=bblayer_paths))
        es.enter_context(patch("bakar.commands._query_context.RunLogger", side_effect=_fake_run_logger))
        yield


def _fake_run_logger(runs_dir: Path) -> MagicMock:
    """A RunLogger stand-in whose run directory is the temporary runs directory."""
    logger = MagicMock()
    logger.__enter__.return_value = MagicMock(run_dir=runs_dir)
    logger.__exit__.return_value = False
    return logger


def test_layers_inspect_text_output(tmp_path: Path) -> None:
    """``bakar layers inspect`` prints per-layer name/priority/compat/version."""
    mock_cfg = _make_cfg_mock(tmp_path)

    show_layers_output = (
        "layer                 path                                      priority\n"
        "========================================================================\n"
        "meta                  /work/sources/poky/meta                   5\n"
        "meta-poky             /work/sources/poky/meta-poky              5\n"
    )

    def fake_run_shell_capture(kas_ctx, command, capture):
        capture_path = capture.stdout_path
        capture_path.parent.mkdir(parents=True, exist_ok=True)
        capture_path.write_text(show_layers_output)
        return 0

    with patched_layers_cli(mock_cfg, fake_run_shell_capture, bblayer_paths=[]):
        result = runner.invoke(app, ["layers", "inspect"])

    assert result.exit_code == 0
    # The merged show-layers data should be in the output
    assert "meta" in result.output


def test_layers_inspect_json_output(tmp_path: Path) -> None:
    """``bakar layers inspect --json`` emits a parseable JSON list."""
    mock_cfg = _make_cfg_mock(tmp_path)

    show_layers_output = (
        "layer                 path                                      priority\n"
        "========================================================================\n"
        "meta                  /work/sources/poky/meta                   5\n"
    )

    def fake_run_shell_capture(kas_ctx, command, capture):
        capture_path = capture.stdout_path
        capture_path.parent.mkdir(parents=True, exist_ok=True)
        capture_path.write_text(show_layers_output)
        return 0

    with patched_layers_cli(mock_cfg, fake_run_shell_capture, bblayer_paths=[]):
        result = runner.invoke(app, ["layers", "inspect", "--json"])

    assert result.exit_code == 0
    assert result.stderr.strip() == ""
    parsed = json.loads(result.stdout)
    assert isinstance(parsed, dict)
    assert "layers" in parsed
    assert "cross_validation_warnings" in parsed
    # The show-layers output adds "meta" entry
    names = {r["name"] for r in parsed["layers"]}
    assert "meta" in names


def test_layers_inspect_json_payload_on_stdout_with_long_layer_path(tmp_path: Path) -> None:
    """A 120+ character unbroken layer path survives on stdout as valid JSON."""
    mock_cfg = _make_cfg_mock(tmp_path)
    long_path = "/work/sources/" + "x" * 120 + "/meta-long"
    show_layers_output = (
        "layer                 path                                      priority\n"
        "========================================================================\n"
        f"meta-long             {long_path}                   5\n"
    )

    def fake_run_shell_capture(kas_ctx, command, capture):
        capture_path = capture.stdout_path
        capture_path.parent.mkdir(parents=True, exist_ok=True)
        capture_path.write_text(show_layers_output)
        return 0

    with patched_layers_cli(mock_cfg, fake_run_shell_capture, bblayer_paths=[]):
        result = runner.invoke(app, ["layers", "inspect", "--json"])

    assert result.exit_code == 0
    assert result.stderr.strip() == ""
    parsed = json.loads(result.stdout)
    assert long_path in {r["path"] for r in parsed["layers"]}


def test_layers_inspect_local_layer_conf(tmp_path: Path) -> None:
    """``bakar layers inspect`` reads priority/compat/version from layer.conf."""
    # Create a layer.conf under a layers/<repo>/meta-<repo>/conf/ path
    layer_dir = tmp_path / "layers" / "poky" / "meta"
    conf_dir = layer_dir / "conf"
    conf_dir.mkdir(parents=True)
    (conf_dir / "layer.conf").write_text(
        'BBFILE_PRIORITY_meta = "5"\nLAYERSERIES_COMPAT_meta = "scarthgap"\nLAYERVERSION_meta = "16"\n'
    )

    mock_cfg = _make_cfg_mock(tmp_path)

    def fake_run_shell_capture(kas_ctx, command, capture):
        capture_path = capture.stdout_path
        capture_path.parent.mkdir(parents=True, exist_ok=True)
        capture_path.write_text("")
        return 1  # container not available - local data only

    with patched_layers_cli(
        mock_cfg,
        fake_run_shell_capture,
        family="bbsetup",
        bsp=None,
        bblayer_paths=[("meta", layer_dir)],
    ):
        result = runner.invoke(app, ["layers", "inspect"])

    # The failed capture is the command's status; the local report still prints.
    assert result.exit_code == 1
    assert "meta" in result.output
    assert "5" in result.output  # priority
    assert "scarthgap" in result.output  # compat
    assert "16" in result.output  # version


# ---------------------------------------------------------------------------
# ``bakar layers status`` sub-command
# ---------------------------------------------------------------------------


def test_layers_status_text_output(tmp_path: Path) -> None:
    """``bakar layers status`` prints MACHINE and DISTRO."""
    mock_cfg = _make_cfg_mock(tmp_path)

    # status now issues a single ``bitbake -e`` whose dump carries every var.
    env_dump = _env_dump(
        {
            "MACHINE": "imx8mp-lpddr4-evk",
            "DISTRO": "fsl-imx-xwayland",
            "DISTRO_CODENAME": "scarthgap",
            "BB_NUMBER_THREADS": "16",
            "PARALLEL_MAKE": "-j16",
            "SOURCE_MIRROR_URL": "",
            "SSTATE_MIRRORS": "",
            "BB_HASHSERV": "",
        }
    )

    def fake_run_shell_capture(kas_ctx, command, capture):
        capture_path = capture.stdout_path
        capture_path.parent.mkdir(parents=True, exist_ok=True)
        capture_path.write_text(env_dump)
        return 0

    with patched_layers_cli(mock_cfg, fake_run_shell_capture):
        result = runner.invoke(app, ["layers", "status"])

    assert result.exit_code == 0
    assert "MACHINE" in result.output
    assert "imx8mp-lpddr4-evk" in result.output
    assert "DISTRO" in result.output
    assert "fsl-imx-xwayland" in result.output


def test_layers_status_failed_capture_exits_with_its_status(tmp_path: Path) -> None:
    """A failing ``bitbake -e`` ends status with that status and prints no status block."""
    mock_cfg = _make_cfg_mock(tmp_path)

    def fake_run_shell_capture(kas_ctx, command, capture):
        capture.stdout_path.parent.mkdir(parents=True, exist_ok=True)
        capture.stdout_path.write_text("ERROR: bitbake boom\n")
        return 7

    for args in ("status", "status --json"):
        with patched_layers_cli(mock_cfg, fake_run_shell_capture):
            result = runner.invoke(app, ["layers", *args.split()])

        assert result.exit_code == 7
        assert "MACHINE:" not in result.stdout
        assert "MACHINE:" not in result.stderr
        assert result.stdout.strip() == ""
        assert "ERROR: bitbake boom" in result.stderr


def test_layers_inspect_json_stays_one_document_after_a_failed_capture(tmp_path: Path) -> None:
    mock_cfg = _make_cfg_mock(tmp_path)

    def fake_run_shell_capture(kas_ctx, command, capture):
        capture.stdout_path.parent.mkdir(parents=True, exist_ok=True)
        capture.stdout_path.write_text("ERROR: bitbake boom\n")
        return 5

    with patched_layers_cli(mock_cfg, fake_run_shell_capture, bblayer_paths=[]):
        result = runner.invoke(app, ["layers", "inspect", "--json"])

    assert result.exit_code == 5
    assert "layers" in json.loads(result.stdout)
    assert "ERROR: bitbake boom" in result.stderr


def test_layers_inspect_no_layers_hint_exits_with_the_failed_status(tmp_path: Path) -> None:
    mock_cfg = _make_cfg_mock(tmp_path)

    def fake_run_shell_capture(kas_ctx, command, capture):
        capture.stdout_path.parent.mkdir(parents=True, exist_ok=True)
        capture.stdout_path.write_text("")
        return 4

    with patched_layers_cli(mock_cfg, fake_run_shell_capture, bblayer_paths=[]):
        result = runner.invoke(app, ["layers", "inspect"])

    assert result.exit_code == 4
    assert "no layers found" in result.output


def test_layers_inspect_and_status_successful_capture_exit_zero(tmp_path: Path) -> None:
    mock_cfg = _make_cfg_mock(tmp_path)

    def fake_run_shell_capture(kas_ctx, command, capture):
        capture.stdout_path.parent.mkdir(parents=True, exist_ok=True)
        capture.stdout_path.write_text(_env_dump({"MACHINE": "m"}))
        return 0

    for verb in ("inspect", "status"):
        with patched_layers_cli(mock_cfg, fake_run_shell_capture, bblayer_paths=[]):
            result = runner.invoke(app, ["layers", verb])
        assert result.exit_code == 0, result.output


def test_layers_status_json_output(tmp_path: Path) -> None:
    """``bakar layers status --json`` emits a parseable JSON object with required keys."""
    mock_cfg = _make_cfg_mock(tmp_path)

    env_dump = _env_dump(
        {
            "MACHINE": "imx8mp-lpddr4-evk",
            "DISTRO": "fsl-imx-xwayland",
            "DISTRO_CODENAME": "scarthgap",
            "BB_NUMBER_THREADS": "16",
            "PARALLEL_MAKE": "-j16",
            "SOURCE_MIRROR_URL": "",
            "SSTATE_MIRRORS": "file:///sstate",
            "BB_HASHSERV": "http://hashserv:8686",
        }
    )

    def fake_run_shell_capture(kas_ctx, command, capture):
        capture_path = capture.stdout_path
        capture_path.parent.mkdir(parents=True, exist_ok=True)
        capture_path.write_text(env_dump)
        return 0

    with patched_layers_cli(mock_cfg, fake_run_shell_capture):
        result = runner.invoke(app, ["layers", "status", "--json"])

    assert result.exit_code == 0
    assert result.stderr.strip() == ""
    parsed = json.loads(result.stdout)
    assert "machine" in parsed
    assert "distro" in parsed
    assert parsed["machine"] == "imx8mp-lpddr4-evk"
    assert parsed["distro"] == "fsl-imx-xwayland"
    assert parsed["sstate_mirrors_configured"] is True
    assert parsed["hashserv_url"] == "http://hashserv:8686"


def test_layers_status_json_payload_on_stdout(tmp_path: Path) -> None:
    """``layers status --json`` writes only the JSON document to stdout."""
    mock_cfg = _make_cfg_mock(tmp_path)
    env_dump = _env_dump(
        {
            "MACHINE": "m",
            "DISTRO": "d",
            "DISTRO_CODENAME": "",
            "BB_NUMBER_THREADS": "",
            "PARALLEL_MAKE": "",
            "SOURCE_MIRROR_URL": "",
            "SSTATE_MIRRORS": "",
            "BB_HASHSERV": "",
        }
    )

    def fake_run_shell_capture(kas_ctx, command, capture):
        capture_path = capture.stdout_path
        capture_path.parent.mkdir(parents=True, exist_ok=True)
        capture_path.write_text(env_dump)
        return 0

    with patched_layers_cli(mock_cfg, fake_run_shell_capture):
        result = runner.invoke(app, ["layers", "status", "--json"])

    assert result.exit_code == 0
    assert result.stdout.lstrip().startswith("{")
    assert json.loads(result.stdout)["machine"] == "m"
    assert result.stderr.strip() == ""


def test_layers_status_omits_unset_optional_fields(tmp_path: Path) -> None:
    """``bakar layers status`` omits DISTRO_CODENAME line when empty."""
    mock_cfg = _make_cfg_mock(tmp_path)

    env_dump = _env_dump(
        {
            "MACHINE": "some-machine",
            "DISTRO": "some-distro",
            "DISTRO_CODENAME": "",
            "BB_NUMBER_THREADS": "",
            "PARALLEL_MAKE": "",
            "SOURCE_MIRROR_URL": "",
            "SSTATE_MIRRORS": "",
            "BB_HASHSERV": "",
        }
    )

    def fake_run_shell_capture(kas_ctx, command, capture):
        capture_path = capture.stdout_path
        capture_path.parent.mkdir(parents=True, exist_ok=True)
        capture_path.write_text(env_dump)
        return 0

    with patched_layers_cli(mock_cfg, fake_run_shell_capture):
        result = runner.invoke(app, ["layers", "status"])

    assert result.exit_code == 0
    assert "MACHINE" in result.output
    assert "some-machine" in result.output
    assert "not configured" in result.output  # hashserv line


@pytest.mark.unit
def test_layer_hash_table_renders_repos_and_hashes() -> None:
    from rich.console import Console

    from bakar.layers import LayerHash, layer_hash_table

    hashes = [
        LayerHash(repo="meta-openembedded", short_hash="a1b2c3d", branch="scarthgap"),
        LayerHash(repo="poky", short_hash="0f9e8d7", branch=""),
        LayerHash(repo="bitbake", short_hash="44556aa", branch="2.8", version="2.8.0"),
    ]
    con = Console(width=80, force_terminal=False)
    with con.capture() as cap:
        con.print(layer_hash_table(hashes))
    out = cap.get()
    # Doctor-style table: title, column headers, no outer edge.
    assert "Layers (3)" in out
    assert "Layer" in out and "Commit" in out and "Branch" in out and "Version" in out
    assert "meta-openembedded" in out and "a1b2c3d" in out and "scarthgap" in out
    assert "poky" in out and "0f9e8d7" in out
    # bitbake shows BOTH its branch and the v-prefixed version.
    assert "2.8" in out
    assert "v2.8.0" in out
    # show_edge=False: no outer corner characters.
    assert "╭" not in out and "┏" not in out


# ---------------------------------------------------------------------------
# colon-joined kas stack and the report streams (inspect + status)
# ---------------------------------------------------------------------------

_VERBS = ["inspect", "status"]
_MANIFEST = "imx-6.6.52-2.2.0.xml"


def _empty_capture(kas_ctx, command, capture):
    capture.stdout_path.parent.mkdir(parents=True, exist_ok=True)
    capture.stdout_path.write_text("")
    return 0


@pytest.fixture
def stack_yamls(tmp_path: Path) -> tuple[Path, Path]:
    machine = tmp_path / "machine.yml"
    machine.write_text("header:\n  version: 14\nmachine: imx8mp-var-dart\n", encoding="utf-8")
    overlay = tmp_path / "bringup.yml"
    overlay.write_text("header:\n  version: 14\n", encoding="utf-8")
    return machine, overlay


@pytest.mark.parametrize("verb", _VERBS)
def test_layers_stack_overlay_lands_in_extra_overlays(
    verb: str, nxp_workspace: Path, stack_yamls: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from bakar.user_config import UserConfig

    machine, overlay = stack_yamls
    monkeypatch.setattr("bakar.commands._app._load_user_config_safe", lambda: UserConfig(ccache=False))

    with (
        patch("bakar.commands._query_context.KasBuildContext", wraps=KasBuildContext) as ctx_cls,
        patch("bakar.commands.layers.kas_shell.run_shell_capture", side_effect=_empty_capture),
    ):
        result = runner.invoke(app, ["layers", verb, f"{machine}:{overlay}", "--workspace", str(nxp_workspace)])

    assert result.exit_code == 0, result.output
    extras = ctx_cls.call_args.kwargs["extra_overlays"]
    assert extras[0].resolve() == overlay.resolve()
    assert any(o.name.startswith("bakar-tuning-") for o in extras[1:])


@pytest.mark.parametrize("verb", _VERBS)
def test_layers_stack_missing_segment_exits_2(
    verb: str, nxp_workspace: Path, stack_yamls: tuple[Path, Path], tmp_path: Path
) -> None:
    machine, _overlay = stack_yamls
    missing = tmp_path / "missing-overlay.yml"

    with patch("bakar.commands.layers.kas_shell.run_shell_capture", side_effect=_empty_capture) as capture:
        result = runner.invoke(app, ["layers", verb, f"{machine}:{missing}", "--workspace", str(nxp_workspace)])

    assert result.exit_code == 2
    assert "missing-overlay.yml" in " ".join(result.output.split())
    capture.assert_not_called()


@pytest.mark.parametrize("verb", _VERBS)
def test_layers_text_report_is_on_stderr_and_json_on_stdout(verb: str, tmp_path: Path) -> None:
    mock_cfg = _make_cfg_mock(tmp_path)
    env_dump = _env_dump({"MACHINE": "imx8mp-lpddr4-evk"})
    show_layers = "layer  path  priority\n=====\nmeta  /work/sources/poky/meta  5\n"

    def fake_capture(kas_ctx, command, capture):
        capture.stdout_path.parent.mkdir(parents=True, exist_ok=True)
        capture.stdout_path.write_text(env_dump if verb == "status" else show_layers)
        return 0

    paths = {"bblayer_paths": []} if verb == "inspect" else {}
    with patched_layers_cli(mock_cfg, fake_capture, **paths):
        text = runner.invoke(app, ["layers", verb])
    with patched_layers_cli(mock_cfg, fake_capture, **paths):
        as_json = runner.invoke(app, ["layers", verb, "--json"])

    assert text.exit_code == 0, text.stderr
    assert text.stdout == ""
    assert text.stderr.strip() != ""
    assert as_json.exit_code == 0, as_json.stderr
    assert isinstance(json.loads(as_json.stdout), dict)


# ---------------------------------------------------------------------------
# The shared query resolver
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("strict", [True, False])
def test_resolve_query_target_forwards_its_arguments(strict: bool, tmp_path: Path) -> None:
    bsp, cfg, overlay, extra, tuned = (MagicMock() for _ in range(5))
    stack = StackDispatch("nxp", bsp, tmp_path / "machine.yml", [extra], _MANIFEST)
    with (
        patch("bakar.commands._helpers.normalize_stack_dispatch", return_value=stack) as dispatch,
        patch("bakar.commands._helpers._resolve_workspace", return_value=tmp_path) as workspace,
        patch("bakar.commands._helpers.resolve_global_config", return_value=cfg) as config,
        patch("bakar.commands._helpers._overlay_for", return_value=overlay) as overlay_for,
        patch("bakar.commands._helpers._combine_overlays_with_tuning", return_value=[tuned]) as combine,
    ):
        target = resolve_query_target("a.yml:b.yml", None, None, machine="m", strict_routing=strict)

    assert target == QueryTarget("nxp", bsp, cfg, overlay, [tuned])
    dispatch.assert_called_once_with("a.yml:b.yml", None)
    workspace.assert_called_once_with(None, kas_yaml=stack.kas_yaml, family="nxp", strict_routing=strict)
    request = config.call_args.args[0]
    assert (request.workspace, request.bsp_family, request.kas_yaml) == (tmp_path, "nxp", stack.kas_yaml)
    assert (request.spec.manifest, request.spec.machine) == (_MANIFEST, "m")
    overlay_for.assert_called_once_with(bsp)
    combine.assert_called_once_with([extra], cfg)
