"""``resolve()`` derives the machine from a BYO kas YAML when none is supplied.

Without this, every command except ``build`` resolved a different machine than
``build`` did for the same kas spec, because ``build`` alone threaded
``machine_from_yaml()`` into its ``BSPSpec``. For the generic family the machine
then degenerated to the literal "generic" (see ``_FamilyDefaults`` d_machine),
and since the build directory name is keyed on the machine, ``bakar bitbake``
operated in a *different build directory* than the build it was meant to
follow up on.

The observed failure: `bakar bitbake avocado-stone -c stone_provision <spec>`
ran in build-imx93-frdm-generic-<digest> while the image had been built in
build-imx93-frdm-avocado-imx93-frdm-<digest>, so do_stone_bundle aborted with
"OS release file ... not found" against a deploy tree that had never held a full
image. `-c clean`/`-c unpack` in the same tmpdir silently reported "0 will build"
for the same reason.
"""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING

import pytest
import typer
from typer.testing import CliRunner

from bakar import feed
from bakar.cli import app
from bakar.commands._build_flavors import _ReleaseCtx, _run_single_preset_release
from bakar.commands._feed_config import _resolve_refresh_cfg
from bakar.config import BSPSpec, ResolveRequest
from bakar.config_resolve import resolve
from bakar.preset_config import PresetEntry
from tests._feed_world import make_world

if TYPE_CHECKING:
    from pathlib import Path

    from bakar.config import BuildConfig
    from bakar.vendor_config import BspFamily

pytestmark = pytest.mark.unit


@pytest.fixture
def avocado_yaml(tmp_path: Path) -> Path:
    """A meta-avocado-style machine YAML declaring avocado-imx93-frdm."""
    kas = tmp_path / "meta-avocado" / "kas" / "machine"
    kas.mkdir(parents=True)
    y = kas / "imx93-frdm.yml"
    y.write_text("header:\n  version: 16\n\nmachine: avocado-imx93-frdm\n")
    return y


def test_machine_derived_from_kas_yaml_when_unset(avocado_yaml: Path, tmp_path: Path) -> None:
    """With no explicit machine, resolve() reads it from the kas YAML."""
    cfg = resolve(ResolveRequest(workspace=tmp_path, bsp_family="generic", spec=BSPSpec(), kas_yaml=avocado_yaml))

    assert cfg.machine == "avocado-imx93-frdm"


def test_explicit_machine_still_wins_over_yaml(avocado_yaml: Path, tmp_path: Path) -> None:
    """An explicit machine (the -m flag) outranks the YAML-derived one."""
    cfg = resolve(
        ResolveRequest(
            workspace=tmp_path,
            bsp_family="generic",
            spec=BSPSpec(machine="avocado-qemuarm64"),
            kas_yaml=avocado_yaml,
        )
    )

    assert cfg.machine == "avocado-qemuarm64"


def test_machine_still_degenerates_without_a_yaml(tmp_path: Path) -> None:
    """No kas YAML and no explicit machine keeps the old generic default.

    Pinned so the derivation cannot quietly change the non-BYO path, where there
    is no YAML to read a machine out of.
    """
    cfg = resolve(ResolveRequest(workspace=tmp_path, bsp_family="generic", spec=BSPSpec(), kas_yaml=None))

    assert cfg.machine == "generic"


def test_bitbake_and_build_agree_on_resolved_tmpdir(avocado_yaml: Path, tmp_path: Path) -> None:
    """The two call shapes land on the same resolved_tmpdir.

    This is the property that actually broke: build threaded the YAML machine in
    itself, every other command did not, and the tmpdir is keyed on the machine -
    so the two disagreed about which tree held the artifacts.
    """
    build_shape = resolve(
        ResolveRequest(
            workspace=tmp_path,
            bsp_family="generic",
            spec=BSPSpec(machine="avocado-imx93-frdm"),
            kas_yaml=avocado_yaml,
        )
    )
    bitbake_shape = resolve(
        ResolveRequest(
            workspace=tmp_path,
            bsp_family="generic",
            spec=BSPSpec(),
            kas_yaml=avocado_yaml,
        )
    )

    assert bitbake_shape.machine == build_shape.machine
    assert bitbake_shape.resolved_tmpdir == build_shape.resolved_tmpdir


BASE = "qemux86-64"
OVERLAY = "qemuarm64"
FLAG = "qemuriscv64"
EXPORTED = "qemuarm"
PRESET = "preset-board"


def _kas_file(path: Path, machine: str | None) -> Path:
    path.write_text("header:\n  version: 14\n" + (f"machine: {machine}\n" if machine else ""))
    return path


@pytest.fixture
def stack(tmp_path: Path) -> list[Path]:
    """Three files: the second one names the machine kas builds, the last names none."""
    names = (("base", BASE), ("overlay", OVERLAY), ("plain", None))
    return [_kas_file(tmp_path / f"{name}.yml", machine) for name, machine in names]


@pytest.fixture
def resolved(monkeypatch: pytest.MonkeyPatch) -> list[BuildConfig]:
    """Configs a command resolved; the command exits right after the first one, before any launch."""
    seen: list[BuildConfig] = []

    def capture(request: ResolveRequest) -> BuildConfig:
        seen.append(resolve(request))
        raise typer.Exit(code=0)

    monkeypatch.setattr("bakar.config_resolve.resolve", capture)
    return seen


@pytest.mark.parametrize(
    ("sources", "expected"),
    [
        ((EXPORTED, FLAG, 3), EXPORTED),
        ((None, FLAG, 3), FLAG),
        (("", FLAG, 3), FLAG),
        ((None, None, 3), OVERLAY),
        ((None, None, 1), BASE),
    ],
)
def test_kas_file_machine_order(
    stack: list[Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sources: tuple[str | None, str | None, int],
    expected: str,
) -> None:
    """KAS_MACHINE, then the flag, then the last file naming one; every configured tier ranks below them."""
    exported, flag, files = sources
    if exported is not None:
        monkeypatch.setenv("KAS_MACHINE", exported)
    monkeypatch.setenv("BAKAR_MACHINE", "configured-board")
    cfg = resolve(
        ResolveRequest(
            workspace=tmp_path,
            bsp_family="generic",
            spec=BSPSpec(machine=flag),
            kas_yaml=stack[0],
            kas_extras=tuple(stack[1:files]),
            preset=PresetEntry(name="p", family="generic", machine=PRESET, kas_yaml=str(stack[0])),
        )
    )

    assert cfg.machine == expected


def test_configured_machine_answers_when_no_kas_file_names_one(
    stack: list[Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BAKAR_MACHINE", "configured-board")
    cfg = resolve(ResolveRequest(workspace=tmp_path, bsp_family="generic", kas_yaml=stack[2]))

    assert cfg.machine == "configured-board"


@pytest.mark.parametrize("family", ["nxp", "ti", "qcom", "bbsetup"])
def test_a_build_without_a_kas_file_ignores_kas_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, family: BspFamily
) -> None:
    before = resolve(ResolveRequest(workspace=tmp_path, bsp_family=family)).machine
    monkeypatch.setenv("KAS_MACHINE", EXPORTED)

    assert resolve(ResolveRequest(workspace=tmp_path, bsp_family=family)).machine == before
    flagged = ResolveRequest(workspace=tmp_path, bsp_family=family, spec=BSPSpec(machine=FLAG))
    assert resolve(flagged).machine == FLAG


_WITH_FLAG = [
    ["build"],
    ["stress-parse"],
    ["getvar", "MACHINE"],
    ["bitbake", "busybox"],
    ["clean-recipe", "busybox"],
    ["rebuild", "busybox"],
    ["inspect", "busybox"],
    ["graph", "busybox"],
    ["diffsigs", "busybox", "do_compile"],
]
_WITHOUT_FLAG = [["dump"], ["show"], ["layers", "inspect"], ["layers", "status"]]


@pytest.mark.parametrize("command", [*_WITH_FLAG, *_WITHOUT_FLAG], ids=" ".join)
def test_every_command_resolves_the_machine_of_the_whole_stack(
    stack: list[Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved: list[BuildConfig], command: list[str]
) -> None:
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(app, [*command, ":".join(map(str, stack))])

    assert [cfg.machine for cfg in resolved] == [OVERLAY], result.output
    assert "KAS_MACHINE" not in os.environ


@pytest.mark.parametrize("command", _WITH_FLAG, ids=" ".join)
def test_the_machine_flag_is_exported_to_kas(
    stack: list[Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved: list[BuildConfig], command: list[str]
) -> None:
    """The flag also replaces an exported KAS_MACHINE, so the config and kas agree."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KAS_MACHINE", EXPORTED)

    result = CliRunner().invoke(app, [*command, ":".join(map(str, stack)), "--machine", FLAG])

    assert [cfg.machine for cfg in resolved] == [FLAG], result.output
    assert os.environ["KAS_MACHINE"] == FLAG


@pytest.mark.parametrize("command", _WITH_FLAG, ids=" ".join)
def test_the_machine_flag_of_a_manifest_run_is_not_exported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved: list[BuildConfig], command: list[str]
) -> None:
    (tmp_path / "nxp").mkdir()
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(app, [*command, "-f", "imx-6.6.52-2.2.2.xml", "--machine", FLAG])

    assert [(cfg.bsp_family, cfg.machine) for cfg in resolved] == [("nxp", FLAG)], result.output
    assert "KAS_MACHINE" not in os.environ


def test_prefetch_exports_the_machine_flag_of_a_kas_file(
    stack: list[Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved: list[BuildConfig]
) -> None:
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(app, ["prefetch", str(stack[0]), "--machine", FLAG])

    assert [cfg.machine for cfg in resolved] == [FLAG], result.output
    assert os.environ.get("KAS_MACHINE") == FLAG


def test_prefetch_does_not_export_the_machine_flag_of_a_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved: list[BuildConfig]
) -> None:
    (tmp_path / "nxp").mkdir()
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(app, ["prefetch", "-f", "imx-6.6.52-2.2.2.xml", "--machine", FLAG])

    assert [cfg.machine for cfg in resolved] == [FLAG], result.output
    assert "KAS_MACHINE" not in os.environ


@pytest.mark.parametrize(
    "command",
    [["prefetch"], ["shell"], ["doctor"], ["lock"], ["feed", "refresh"], ["hashserv", "status"], ["prserv", "status"]],
    ids=" ".join,
)
def test_a_single_file_command_refuses_a_stack(
    stack: list[Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved: list[BuildConfig], command: list[str]
) -> None:
    """These have no later files to resolve: a stack stops them before a config, instead of losing its tail."""
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(app, [*command, ":".join(map(str, stack))])

    assert result.exit_code == 2, result.output
    assert resolved == []


@pytest.mark.parametrize(("exported", "slug"), [(None, "qemux86-64"), ("avocado-qemuarm64", "qemuarm64")])
def test_feed_refresh_publishes_to_the_resolved_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exported: str | None, slug: str
) -> None:
    """An exported KAS_MACHINE moves the packages to that machine's target; without it the kas file decides."""
    kas_yaml = _kas_file(tmp_path / "m.yml", "avocado-qemux86-64")
    if exported:
        monkeypatch.setenv("KAS_MACHINE", exported)
    machine = _resolve_refresh_cfg(tmp_path, kas_yaml).machine
    # The publish step gets the resolved machine only, so that is what this test observes.
    monkeypatch.delenv("KAS_MACHINE", raising=False)
    world = make_world(tmp_path / "world", monkeypatch)
    world.recipe("htop")
    repo_map = world.deploy / "avocado-repo.map"
    repo_map.write_text("repo=$releasever/target/qemux86-64\nrepo=$releasever/target/qemuarm64\n")
    os.utime(repo_map, (3_000_000, 3_000_000))
    world.cfg.machine = machine

    world.run()

    channel = feed.channel_root(world.req.delta_root, release="2026", channel="edge")
    (entry,) = json.loads((channel / "recipe-map.json").read_text())["entries"]
    assert entry["machine"] == slug


def _release(root: Path, machine: str | None) -> _ReleaseCtx:
    return _ReleaseCtx(
        workspace_root=root,
        machine=machine,
        distro=None,
        image=None,
        branch=None,
        skip_sync=True,
        dry_run=True,
        keep_going=False,
        clean=False,
        show_layers=False,
        sstate_mirror=None,
    )


@pytest.mark.parametrize(("flag", "expected"), [(None, OVERLAY), (FLAG, FLAG)])
def test_a_preset_release_builds_the_machine_of_its_kas_stack(
    stack: list[Path], tmp_path: Path, resolved: list[BuildConfig], flag: str | None, expected: str
) -> None:
    """kas never sees the preset's machine, so a kas file naming one wins over it."""
    preset = PresetEntry(name="p", family="generic", machine=PRESET, kas_yamls=[":".join(map(str, stack)), "other.yml"])

    with pytest.raises(typer.Exit):
        _run_single_preset_release(preset, 0, ctx=_release(tmp_path, flag))

    assert [cfg.machine for cfg in resolved] == [expected]


def test_a_manifest_preset_release_takes_bakar_machine_and_not_kas_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved: list[BuildConfig]
) -> None:
    monkeypatch.setenv("KAS_MACHINE", EXPORTED)
    monkeypatch.setenv("BAKAR_MACHINE", "configured-board")
    preset = PresetEntry(
        name="p", family="nxp", machine=PRESET, manifests=["imx-6.6.52-2.2.2.xml"], branches=["imx-linux-scarthgap"]
    )

    with pytest.raises(typer.Exit):
        _run_single_preset_release(preset, 0, ctx=_release(tmp_path, None))

    assert [cfg.machine for cfg in resolved] == ["configured-board"]
