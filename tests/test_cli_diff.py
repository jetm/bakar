"""Tests for the ``bakar diff`` command.

Drives the command through the Typer ``CliRunner``. The NXP path
monkeypatches ``diff_manifests`` on ``bakar.commands.diff`` (where the
``diff`` function looks it up - mock pattern from
``tests/test_cli_layers.py``) so no manifest parsing happens; the BYO
path monkeypatches ``subprocess.run`` (pattern from
``tests/test_layer_hashes.py``) to capture the ``kas diff`` argv without
running a real ``kas``.

``_dispatch_bsp`` only ever returns ``nxp`` or ``ti``; the BYO/kas-diff
fallback in ``diff.py`` is the non-NXP family, so the BYO path is
exercised by passing a TI ``--manifest``.
"""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING

import pytest

import bakar.commands.diff as diff_module
from bakar.cli import app
from bakar.manifest_diff import LayerDiff
from tests._fakes import Completed as _Completed

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner as _CliRunner
    from typer.testing import Result

pytestmark = pytest.mark.unit

_TI_MANIFEST = "processor-sdk-scarthgap-chromium-11.00.09.04-config_var01.txt"


@pytest.fixture
def ti_workspace(tmp_path: Path) -> Path:
    """A workspace with a ``ti/`` subdir so workspace detection picks ti."""
    (tmp_path / "ti").mkdir()
    return tmp_path


def _kas_files(directory: Path, *names: str) -> list[str]:
    """Create empty kas files in ``directory`` and return their absolute paths."""
    for name in names:
        (directory / name).write_text("")
    return [str((directory / name).resolve()) for name in names]


@pytest.mark.unit
def test_nxp_renders_changed_and_unchanged_rows(
    runner: _CliRunner, nxp_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The NXP path renders one changed row (both 8-char SHAs) and one unchanged row."""
    changed = LayerDiff(
        layer="poky",
        old_sha="aaaaaaaa1111111111111111111111111111aaaa",
        new_sha="bbbbbbbb2222222222222222222222222222bbbb",
        commit_count=5,
    )
    unchanged = LayerDiff(
        layer="meta-freescale",
        old_sha="cccccccc3333333333333333333333333333cccc",
        new_sha="cccccccc3333333333333333333333333333cccc",
        commit_count=0,
    )
    monkeypatch.setattr(diff_module, "diff_manifests", lambda old, new, *, checkout_root=None: [changed, unchanged])

    result = runner.invoke(
        app,
        ["diff", "old.xml", "new.xml", "--workspace", str(nxp_workspace)],
    )

    assert result.exit_code == 0, result.output
    # Changed layer: both SHAs truncated to 8 chars, marked changed.
    assert "poky" in result.output
    assert "aaaaaaaa" in result.output
    assert "bbbbbbbb" in result.output
    assert "changed" in result.output
    # Unchanged layer: same SHA both sides, marked unchanged.
    assert "meta-freescale" in result.output
    assert "cccccccc" in result.output
    assert "unchanged" in result.output


@pytest.mark.parametrize(
    "new_body",
    [None, '<manifest><project path="poky" revision="'],
    ids=["missing", "truncated"],
)
def test_unreadable_manifest_is_named_and_exits_2(
    runner: _CliRunner, nxp_workspace: Path, tmp_path: Path, new_body: str | None
) -> None:
    """A manifest that cannot be read exits 2 and renders no layer rows."""
    old = tmp_path / "old.xml"
    old.write_text(f'<manifest><project name="poky" path="poky" revision="{"a" * 40}"/></manifest>')
    new = tmp_path / "new[x].xml"
    if new_body is not None:
        new.write_text(new_body)

    result = runner.invoke(app, ["diff", str(old), str(new), "--workspace", str(nxp_workspace)])

    assert result.exit_code == 2, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    output = result.output.replace("\n", "")
    assert "cannot read manifest" in output
    assert "new[x].xml" in output
    assert "changed" not in output


@pytest.mark.unit
def test_byo_invokes_kas_diff_with_both_configs(
    runner: _CliRunner, ti_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The BYO path invokes ``kas diff`` with both config paths in argv."""
    captured: dict[str, list[str]] = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = list(argv)
        return _Completed(0)

    monkeypatch.setattr(diff_module.subprocess, "run", fake_run)
    paths = _kas_files(ti_workspace, "a.yml", "b.yml")

    result = runner.invoke(
        app,
        ["diff", "a.yml", "b.yml", "--manifest", _TI_MANIFEST, "--workspace", str(ti_workspace)],
    )

    assert result.exit_code == 0, result.output
    assert captured["argv"] == ["kas", "diff", *paths]


@pytest.mark.unit
def test_yaml_inputs_reach_kas_diff_without_manifest(
    runner: _CliRunner, nxp_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`.yml` arguments delegate to ``kas diff`` even when family defaults to NXP.

    Dispatch keys on the input file type, not the workspace family: two kas
    configs must reach ``kas diff`` rather than the manifest-XML path, even
    with no ``--manifest`` (which defaults the family to NXP).
    """
    captured: dict[str, list[str]] = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = list(argv)
        return _Completed(0)

    monkeypatch.setattr(diff_module.subprocess, "run", fake_run)
    # diff_manifests must NOT be reached for .yml inputs.
    monkeypatch.setattr(
        diff_module,
        "diff_manifests",
        lambda *a, **k: pytest.fail("diff_manifests called for .yml inputs"),
    )
    paths = _kas_files(nxp_workspace, "a.yml", "b.yml")

    result = runner.invoke(app, ["diff", "a.yml", "b.yml", "--workspace", str(nxp_workspace)])

    assert result.exit_code == 0, result.output
    assert captured["argv"] == ["kas", "diff", *paths]


@pytest.mark.unit
def test_byo_nonzero_return_propagates(runner: _CliRunner, ti_workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-zero ``kas diff`` return propagates to a non-zero exit."""

    def fake_run(argv, **kwargs):
        return _Completed(3)

    monkeypatch.setattr(diff_module.subprocess, "run", fake_run)
    _kas_files(ti_workspace, "a.yml", "b.yml")

    result = runner.invoke(
        app,
        ["diff", "a.yml", "b.yml", "--manifest", _TI_MANIFEST, "--workspace", str(ti_workspace)],
    )

    assert result.exit_code == 3, result.output


def _run_from_below(
    runner: _CliRunner, workspace: Path, monkeypatch: pytest.MonkeyPatch, *args: str
) -> tuple[Result, list[tuple[list[str], Path]], Path]:
    """Run ``diff`` from a subdirectory of ``workspace``, recording each kas call."""
    calls: list[tuple[list[str], Path]] = []

    def fake_run(argv, **kwargs):
        calls.append((list(argv), kwargs["cwd"]))
        return _Completed(0)

    monkeypatch.setattr(diff_module.subprocess, "run", fake_run)
    below = workspace / "configs"
    below.mkdir()
    for name in ("a.yml", "o.yml", "b.yml"):
        (below / name).write_text("")
    monkeypatch.chdir(below)
    return runner.invoke(app, ["diff", *args]), calls, below.resolve()


@pytest.mark.unit
def test_relative_paths_resolve_against_the_current_directory(
    runner: _CliRunner, nxp_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """kas gets absolute names of the caller's files and still runs in the workspace."""
    result, calls, below = _run_from_below(runner, nxp_workspace, monkeypatch, "a.yml", "b.yml")

    assert result.exit_code == 0, result.output
    assert calls == [(["kas", "diff", str(below / "a.yml"), str(below / "b.yml")], nxp_workspace.resolve())]


@pytest.mark.unit
def test_relative_paths_in_a_stack_keep_their_order(
    runner: _CliRunner, nxp_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every part of a colon-joined stack is made absolute, head first."""
    result, calls, below = _run_from_below(runner, nxp_workspace, monkeypatch, "a.yml:o.yml", "b.yml")

    assert result.exit_code == 0, result.output
    assert calls[0][0][2:] == [f"{below / 'a.yml'}:{below / 'o.yml'}", str(below / "b.yml")]


@pytest.mark.unit
@pytest.mark.parametrize("args", [("a.yml", "missing.yml"), ("a.yml:missing.yml", "b.yml")])
def test_relative_paths_to_a_missing_file_exit_before_kas(
    runner: _CliRunner, nxp_workspace: Path, monkeypatch: pytest.MonkeyPatch, args: tuple[str, str]
) -> None:
    """A file that does not exist is named and kas is not run."""
    result, calls, _below = _run_from_below(runner, nxp_workspace, monkeypatch, *args)

    assert result.exit_code == 2, result.output
    assert "missing.yml" in result.output.replace("\n", "")
    assert calls == []


def test_relative_paths_keep_a_linked_kas_file_by_its_own_name(
    runner: _CliRunner, nxp_workspace: Path, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """kas takes the repository and includes from where the link is, not from its target."""
    target = tmp_path_factory.mktemp("elsewhere") / "real.yml"
    target.write_text("")
    sub = nxp_workspace / "sub"
    sub.mkdir()
    (sub / "old.yml").symlink_to(target)
    (sub / "new.yml").write_text("")
    monkeypatch.chdir(sub)
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "bakar.commands.diff.subprocess.run",
        lambda cmd, **_kw: (calls.append(cmd), subprocess.CompletedProcess(cmd, 0))[1],
    )

    result = runner.invoke(app, ["diff", "old.yml", "new.yml"])

    assert result.exit_code == 0, result.output
    assert calls == [["kas", "diff", str(sub / "old.yml"), str(sub / "new.yml")]]


def test_relative_paths_through_a_linked_directory_name_the_checked_file(
    nxp_workspace: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``link/..`` must not be cut as text: kas would get another file."""
    elsewhere = tmp_path_factory.mktemp("releases")
    (elsewhere / "kas").mkdir()
    (elsewhere / "a.yml").write_text("")
    (nxp_workspace / "cur").symlink_to(elsewhere / "kas")
    monkeypatch.chdir(nxp_workspace)

    assert diff_module._kas_name("cur/../a.yml") == str((elsewhere / "a.yml").resolve())
