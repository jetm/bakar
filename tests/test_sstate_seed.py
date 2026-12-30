"""Tests for the native/cross sstate seed.

The seed is the largest measured build-time lever on this fleet (26.4 min to
9.0 min on PC3, 65%), so the contract under test is mostly about it failing
LOUDLY rather than quietly reverting to a slow build:

* selection takes ``${NATIVELSBSTRING}``-prefixed subtrees wholesale and, inside
  plain hash-prefix dirs, only the native/cross objects bitbake leaves there.
* a target-only object is never seeded, because seeding one would serve a stale
  target artifact to a build that should have rebuilt it.
* ``.siginfo`` sidecars travel with their objects.
* releases get separate seeds, so a scarthgap seed can never be offered to a
  wrynose build.
* a populate run leaves a marker saying what it was built from.

The headline falsifier: an empty or absent source must report
``source_missing`` rather than returning a clean zero, because "nothing to copy"
and "nothing was read" call for opposite responses and a bare 0 conflates them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from bakar import bounded_probe
from bakar.config import BSPSpec, ResolveRequest
from bakar.config_resolve import _sstate_mirror_fields, resolve
from bakar.preset_config import PresetEntry
from bakar.sstate_seed import (
    MARKER_NAME,
    is_hash_prefix_dir,
    matches_fallback,
    populate_seed,
    read_seed_marker,
    resolve_seed_for_workspace,
    seed_dir_for,
    seed_mirror_line,
)

if TYPE_CHECKING:
    from pathlib import Path

    from click.testing import Result


def _obj(root: Path, rel: str, body: str = "x", *, siginfo: bool = True) -> Path:
    """Create an sstate object at *rel* under *root*, with its sidecar."""
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    if siginfo:
        path.with_name(path.name + ".siginfo").write_text("sig")
    return path


def test_hash_prefix_dir_recognises_only_two_hex_chars() -> None:
    assert is_hash_prefix_dir("7a")
    assert is_hash_prefix_dir("FF")
    assert not is_hash_prefix_dir("universal")
    assert not is_hash_prefix_dir("cachyos")
    # A three-char or non-hex name is a NATIVELSBSTRING prefix, not a hash dir.
    assert not is_hash_prefix_dir("7ab")
    assert not is_hash_prefix_dir("zz")


def test_fallback_substrings_match_native_but_not_target() -> None:
    assert matches_fallback("sstate:gcc-cross-x86_64:...:do_populate_lic.tgz")
    assert matches_fallback("sstate:clang-native:...:do_populate_lic.tgz")
    assert matches_fallback("sstate:nativesdk-foo:...tgz")
    assert not matches_fallback("sstate:busybox:x86-64:...:do_package.tgz")


def test_prefixed_subtree_is_taken_wholesale(tmp_path: Path) -> None:
    src = tmp_path / "sstate"
    _obj(src, "universal/aa/sstate:quilt-native:do_populate_sysroot.tgz")
    _obj(src, "cachyos/bb/sstate:clang-native:do_compile.tgz")
    dest = tmp_path / "seed"

    result = populate_seed(src, dest)

    assert not result.source_missing
    # two objects plus two sidecars
    assert result.files == 4
    assert (dest / "universal/aa/sstate:quilt-native:do_populate_sysroot.tgz").is_file()
    assert (dest / "cachyos/bb/sstate:clang-native:do_compile.tgz").is_file()


def test_target_object_in_hash_dir_is_not_seeded(tmp_path: Path) -> None:
    """A target object must never enter the seed.

    This is the one that protects correctness rather than speed: the seed is
    offered to every build on the release, so a target artifact in it would be
    restored where the build should have rebuilt it.
    """
    src = tmp_path / "sstate"
    _obj(src, "7a/sstate:busybox:x86-64:do_package.tgz")
    _obj(src, "7a/sstate:gcc-cross-x86_64:do_populate_lic.tgz")
    dest = tmp_path / "seed"

    result = populate_seed(src, dest)

    assert (dest / "7a/sstate:gcc-cross-x86_64:do_populate_lic.tgz").is_file()
    assert not (dest / "7a/sstate:busybox:x86-64:do_package.tgz").exists()
    assert result.files == 2  # the cross object and its sidecar, nothing else


def test_siginfo_sidecar_travels_with_its_object(tmp_path: Path) -> None:
    src = tmp_path / "sstate"
    _obj(src, "7a/sstate:libgcc-cross-x86_64:do_compile.tgz")
    dest = tmp_path / "seed"

    populate_seed(src, dest)

    assert (dest / "7a/sstate:libgcc-cross-x86_64:do_compile.tgz").is_file()
    assert (dest / "7a/sstate:libgcc-cross-x86_64:do_compile.tgz.siginfo").is_file()


def test_orphan_siginfo_is_not_copied_alone(tmp_path: Path) -> None:
    """A bare sidecar carries no object, so seeding it buys a miss and a file."""
    src = tmp_path / "sstate"
    (src / "7a").mkdir(parents=True)
    (src / "7a" / "sstate:foo-native:do_compile.tgz.siginfo").write_text("sig")
    dest = tmp_path / "seed"

    result = populate_seed(src, dest)

    assert result.files == 0


def test_absent_source_reports_missing_not_a_clean_zero(tmp_path: Path) -> None:
    """The headline falsifier: 0 files copied has two causes and they differ."""
    result = populate_seed(tmp_path / "nope", tmp_path / "seed")

    assert result.source_missing is True
    assert result.files == 0


def test_empty_source_is_read_and_reports_zero_not_missing(tmp_path: Path) -> None:
    src = tmp_path / "sstate"
    src.mkdir()
    result = populate_seed(src, tmp_path / "seed")

    assert result.source_missing is False
    assert result.files == 0


def test_repopulate_overwrites_rather_than_skipping(tmp_path: Path) -> None:
    """After a pin bump a stale object must be replaced, not left to shadow."""
    src = tmp_path / "sstate"
    obj = _obj(src, "7a/sstate:foo-native:do_compile.tgz", body="old")
    dest = tmp_path / "seed"
    populate_seed(src, dest)

    obj.write_text("new")
    populate_seed(src, dest)

    assert (dest / "7a/sstate:foo-native:do_compile.tgz").read_text() == "new"


def test_releases_get_separate_seed_directories(tmp_path: Path) -> None:
    scarthgap = seed_dir_for(tmp_path, "scarthgap")
    wrynose = seed_dir_for(tmp_path, "wrynose")

    assert scarthgap != wrynose
    assert scarthgap.name == "scarthgap"


def test_unknown_release_gets_its_own_bucket(tmp_path: Path) -> None:
    """An unnamed release must not share the root with a named one."""
    unknown = seed_dir_for(tmp_path, None)

    assert unknown.name == "_unknown"
    assert unknown != seed_dir_for(tmp_path, "scarthgap")


def test_mirror_line_carries_downloadfilename(tmp_path: Path) -> None:
    """Without ``downloadfilename=PATH`` the mirror is configured and never hits."""
    line = seed_mirror_line(tmp_path / "seed")

    assert line.startswith("file://.* file://")
    assert line.endswith("/PATH;downloadfilename=PATH")


def test_marker_records_what_the_seed_was_built_for(tmp_path: Path) -> None:
    src = tmp_path / "sstate"
    _obj(src, "7a/sstate:foo-native:do_compile.tgz")
    dest = tmp_path / "seed"

    populate_seed(src, dest, release_key="scarthgap")
    marker = read_seed_marker(dest)

    assert marker is not None
    assert marker.release_key == "scarthgap"
    assert marker.files == 2
    assert marker.source_dir == str(src)


def test_marker_absent_reads_as_none(tmp_path: Path) -> None:
    assert read_seed_marker(tmp_path) is None


def test_unparseable_marker_reads_as_none(tmp_path: Path) -> None:
    """A corrupt marker means the seed cannot say what it is - same as having none."""
    (tmp_path / MARKER_NAME).write_text("{not json")

    assert read_seed_marker(tmp_path) is None


def test_marker_with_wrong_value_types_reads_as_none(tmp_path: Path) -> None:
    """Valid JSON with wrong types must not escape as a traceback.

    This one parses fine and only fails inside ``float()``, so catching
    ValueError alone would let a TypeError out of a status command - a corrupt
    marker crashing the very code that exists to report corrupt markers.
    """
    (tmp_path / MARKER_NAME).write_text('{"created": {}, "files": 1}')

    assert read_seed_marker(tmp_path) is None


def test_marker_that_is_not_an_object_reads_as_none(tmp_path: Path) -> None:
    (tmp_path / MARKER_NAME).write_text("[1, 2, 3]")

    assert read_seed_marker(tmp_path) is None


def _oe_core(workspace: Path, corenames: str) -> None:
    """Write the oe-core layer.conf the release key is read from."""
    conf = workspace / "openembedded-core" / "meta" / "conf"
    conf.mkdir(parents=True, exist_ok=True)
    (conf / "layer.conf").write_text(f'LAYERSERIES_CORENAMES = "{corenames}"\n')


def test_workspace_release_selects_the_matching_seed(tmp_path: Path) -> None:
    """The branch-portability contract: the seed follows the workspace's release."""
    workspace = tmp_path / "ws"
    _oe_core(workspace, "scarthgap")

    seed, release_key = resolve_seed_for_workspace(workspace, tmp_path / "sstate")

    assert release_key == "scarthgap"
    assert seed == seed_dir_for(tmp_path / "sstate", "scarthgap")


def test_two_releases_never_share_a_seed(tmp_path: Path) -> None:
    """A scarthgap seed must never be offered to a wrynose build.

    It would not corrupt anything - the hashes simply never match - but it would
    read as a configured seed that silently never hits, which is the failure the
    whole release keying exists to prevent.
    """
    ws_a, ws_b = tmp_path / "a", tmp_path / "b"
    _oe_core(ws_a, "scarthgap")
    _oe_core(ws_b, "wrynose")
    sstate = tmp_path / "sstate"

    seed_a, _ = resolve_seed_for_workspace(ws_a, sstate)
    seed_b, _ = resolve_seed_for_workspace(ws_b, sstate)

    assert seed_a != seed_b


def test_workspace_without_oe_core_resolves_to_the_unknown_bucket(
    tmp_path: Path,
) -> None:
    """Before kas has cloned, the release is unknowable - it must not share a seed."""
    seed, release_key = resolve_seed_for_workspace(tmp_path / "ws", tmp_path / "sstate")

    assert release_key is None
    assert seed.name == "_unknown"


def _populated_seed(tmp_path: Path, workspace: Path) -> Path:
    """Build a real seed for *workspace*'s release under ``tmp_path/sstate``."""
    src = tmp_path / "build-sstate"
    _obj(src, "7a/sstate:foo-native:do_compile.tgz")
    seed_dir, release_key = resolve_seed_for_workspace(workspace, tmp_path / "sstate")
    populate_seed(src, seed_dir, release_key=release_key)
    return seed_dir


def test_explicit_config_wins_over_a_populated_seed(tmp_path: Path) -> None:
    """A hand-set SSTATE_MIRRORS is never appended to or replaced.

    Someone who wrote that string chose which mirrors the build consults;
    silently adding another is how a build starts restoring objects nobody
    pointed it at.
    """
    workspace = tmp_path / "ws"
    _oe_core(workspace, "scarthgap")
    _populated_seed(tmp_path, workspace)

    fields = _sstate_mirror_fields("file://.* file:///elsewhere/PATH", str(tmp_path / "sstate"), workspace)

    assert fields["sstate_mirrors"] == "file://.* file:///elsewhere/PATH"
    assert fields["sstate_mirrors_source"] == "config"


def test_populated_seed_is_wired_when_nothing_is_configured(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    _oe_core(workspace, "scarthgap")
    seed_dir = _populated_seed(tmp_path, workspace)

    fields = _sstate_mirror_fields(None, str(tmp_path / "sstate"), workspace)

    assert fields["sstate_mirrors"] == seed_mirror_line(seed_dir)
    assert fields["sstate_mirrors_source"] == "seed"


def test_bare_seed_directory_without_a_marker_is_not_wired(tmp_path: Path) -> None:
    """A directory proves nothing about what is in it.

    Only a completed populate run writes the marker, so a half-copied or
    hand-made directory must not be wired in as though bakar vouched for it.
    This is also why the pre-existing hand-made seed is not adopted silently.
    """
    workspace = tmp_path / "ws"
    _oe_core(workspace, "scarthgap")
    seed_dir, _ = resolve_seed_for_workspace(workspace, tmp_path / "sstate")
    seed_dir.mkdir(parents=True)
    (seed_dir / "7a").mkdir()

    fields = _sstate_mirror_fields(None, str(tmp_path / "sstate"), workspace)

    assert fields["sstate_mirrors"] is None
    assert fields["sstate_mirrors_source"] is None


def test_no_seed_and_no_config_yields_no_mirrors(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    _oe_core(workspace, "scarthgap")

    fields = _sstate_mirror_fields(None, str(tmp_path / "sstate"), workspace)

    assert fields["sstate_mirrors"] is None
    assert fields["sstate_mirrors_source"] is None


def test_unconfigured_sstate_dir_yields_no_mirrors(tmp_path: Path) -> None:
    """With no sstate_dir there is nowhere a seed could be, so do not look."""
    fields = _sstate_mirror_fields(None, None, tmp_path / "ws")

    assert fields["sstate_mirrors"] is None
    assert fields["sstate_mirrors_source"] is None


def test_destination_inside_source_is_not_copied_into_itself(tmp_path: Path) -> None:
    """Migrating a flat seed into its release-keyed subdirectory is the upgrade path.

    A release codename is never two hex characters, so without the skip the
    destination reads as a NATIVELSBSTRING prefix directory and is copied
    wholesale into itself.
    """
    flat = tmp_path / ".native-seed"
    _obj(flat, "7a/sstate:foo-native:do_compile.tgz")
    _obj(flat, "universal/aa/sstate:bar-native:do_populate_sysroot.tgz")
    dest = flat / "wrynose"
    # Pre-populated on purpose. iterdir() order is arbitrary, so a destination
    # that happens to be visited while still empty copies nothing and the test
    # passes without the guard doing any work. Seeding it first makes the
    # self-copy reachable whatever order the entries come back in.
    _obj(dest, "7a/sstate:preexisting-native:do_compile.tgz")

    result = populate_seed(flat, dest, release_key="wrynose")

    assert (dest / "7a/sstate:foo-native:do_compile.tgz").is_file()
    assert (dest / "universal/aa/sstate:bar-native:do_populate_sysroot.tgz").is_file()
    # The destination must not appear beneath itself at any depth.
    assert not (dest / "wrynose").exists()
    # The two source objects and their sidecars; the pre-existing file in the
    # destination is not re-copied from itself.
    assert result.files == 4


def test_repeated_migration_stays_stable(tmp_path: Path) -> None:
    """Running the same migration twice must not grow the seed."""
    flat = tmp_path / ".native-seed"
    _obj(flat, "7a/sstate:foo-native:do_compile.tgz")
    dest = flat / "wrynose"

    first = populate_seed(flat, dest, release_key="wrynose")
    second = populate_seed(flat, dest, release_key="wrynose")

    assert first.files == second.files
    assert not (dest / "wrynose").exists()


def test_a_seed_for_another_release_is_not_found(tmp_path: Path) -> None:
    """Release keying makes staleness structural: the wrong seed is elsewhere."""
    ws_scarthgap = tmp_path / "sg"
    ws_wrynose = tmp_path / "wn"
    _oe_core(ws_scarthgap, "scarthgap")
    _oe_core(ws_wrynose, "wrynose")
    _populated_seed(tmp_path, ws_scarthgap)

    fields = _sstate_mirror_fields(None, str(tmp_path / "sstate"), ws_wrynose)

    assert fields["sstate_mirrors"] is None


def test_workspace_flag_rejects_a_tree_without_oe_core(tmp_path: Path) -> None:
    """--workspace must name a tree the release can actually be read from.

    Accepting any path would put the seed in the _unknown bucket silently,
    which is the one outcome the release keying exists to avoid.
    """
    from typer.testing import CliRunner

    from bakar.commands import app

    result = CliRunner().invoke(app, ["sstate-seed", "--status", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    assert "no oe-core under" in result.output


def test_workspace_flag_accepts_an_oe_core_tree_that_is_not_a_bakar_workspace(
    tmp_path: Path,
) -> None:
    """The benchmark checkout carries oe-core and no workspace markers.

    It owns the seed that actually pays off, so it has to be nameable without
    workspace detection recognising it.
    """
    from typer.testing import CliRunner

    from bakar.commands import app

    ws = tmp_path / "bench"
    _oe_core(ws, "wrynose")
    assert not (ws / ".bakar.toml").exists()

    result = CliRunner().invoke(app, ["sstate-seed", "--status", "--workspace", str(ws)])

    assert "no oe-core under" not in result.output


def test_no_sstate_dir_configured_names_the_build_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The hint must print the literal ``[build]`` table name, not swallow it as markup."""
    from typer.testing import CliRunner

    from bakar.commands import app
    from bakar.user_config import UserConfig

    monkeypatch.setattr("bakar.commands._app._load_user_config_safe", UserConfig)
    ws = tmp_path / "ws"
    _oe_core(ws, "wrynose")

    result = CliRunner().invoke(app, ["sstate-seed", "--status", "--workspace", str(ws)])

    assert result.exit_code == 1
    assert "[build]" in result.output
    assert "set  sstate_dir" not in result.output


def _seed_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *args: str) -> tuple[Result, Path, Path, Path]:
    """Run ``sstate-seed`` with a configured sstate_dir distinct from the source.

    Returns the result, the configured dir, the workspace and the seed dir.
    """
    from typer.testing import CliRunner

    from bakar.commands import app
    from bakar.user_config import UserConfig

    cfg_dir = tmp_path / "configured"
    cfg_dir.mkdir(exist_ok=True)
    monkeypatch.setattr("bakar.commands._app._load_user_config_safe", lambda: UserConfig(sstate_dir=str(cfg_dir)))
    ws = tmp_path / "ws"
    _oe_core(ws, "wrynose")
    seed_dir, _ = resolve_seed_for_workspace(ws, str(cfg_dir))
    result = CliRunner().invoke(app, ["sstate-seed", "--workspace", str(ws), *args])
    return result, cfg_dir, ws, seed_dir


def test_source_flag_populates_from_the_named_source_not_the_configured_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src"
    _obj(src, "7a/sstate:foo-native:do_compile.tgz")
    # The configured dir holds a different object; reading it would change the count.
    cfg_obj_root = tmp_path / "configured"
    _obj(cfg_obj_root, "7b/sstate:bar-native:do_compile.tgz")
    _obj(cfg_obj_root, "7c/sstate:baz-native:do_compile.tgz")

    result, _cfg, _ws, seed_dir = _seed_cli(tmp_path, monkeypatch, "--source", str(src))

    assert result.exit_code == 0, result.output
    marker = read_seed_marker(seed_dir)
    assert marker is not None
    assert marker.source_dir == str(src)
    assert marker.files == 2


def test_missing_source_exits_1_naming_the_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    missing = tmp_path / "nope"

    result, _cfg, _ws, seed_dir = _seed_cli(tmp_path, monkeypatch, "--source", str(missing))

    assert result.exit_code == 1
    assert "source sstate directory does not exist" in result.output
    assert read_seed_marker(seed_dir) is None


def test_status_ignores_the_source_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "src"
    _obj(src, "7a/sstate:foo-native:do_compile.tgz")

    result, _cfg, _ws, seed_dir = _seed_cli(tmp_path, monkeypatch, "--status", "--source", str(src))

    assert result.exit_code == 0, result.output
    assert "seeding" not in result.output
    assert "no seed recorded" in result.output
    assert read_seed_marker(seed_dir) is None


def test_unresponsive_sstate_mount_wires_no_seed_and_is_probed_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dead NFS sstate_dir must cost one bounded probe, never an in-process stat."""
    workspace = tmp_path / "ws"
    _oe_core(workspace, "scarthgap")
    seed_dir = _populated_seed(tmp_path, workspace)
    probed: list[list[Path]] = []

    def _wedged(paths: list[Path], *, deadline_s: float) -> dict[Path, tuple[str, str]]:
        probed.append(list(paths))
        return dict.fromkeys(paths, ("unresponsive", ""))

    monkeypatch.setattr(bounded_probe, "probe_statfs", _wedged)

    first = _sstate_mirror_fields(None, str(tmp_path / "sstate"), workspace)
    second = _sstate_mirror_fields(None, str(tmp_path / "sstate"), workspace)

    assert first["sstate_mirrors"] is None
    assert second == first
    assert probed == [[seed_dir / MARKER_NAME]]


def _resolve_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, manifest: str | None = None, **request_fields: Any
) -> str:
    """Return the repo branch ``resolve`` picks, with no user vendors.toml or branch variable."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("BAKAR_REPO_BRANCH", raising=False)
    monkeypatch.delenv("BAKAR_MANIFEST", raising=False)
    request = ResolveRequest(workspace=tmp_path, spec=BSPSpec(manifest=manifest), **request_fields)
    return resolve(request).repo_branch


@pytest.mark.parametrize(
    ("family", "manifest", "branch"),
    [
        ("nxp", "custom/imx-6.12.20-2.0.0.xml", "walnascar"),
        ("ti", "configs/processor-sdk-walnascar-chromium-11.00.09.04-config_var01.txt", "walnascar_11.00.09.04_var01"),
    ],
)
def test_manifest_with_a_directory_part_infers_the_branch_from_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, family: str, manifest: str, branch: str
) -> None:
    assert _resolve_isolated(tmp_path, monkeypatch, manifest=manifest, bsp_family=family) == branch


def test_one_release_manifests_list_keeps_its_branch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    preset = PresetEntry(name="one", family="nxp", manifests=["imx-6.6.52-2.2.0.xml"], branches=["my-branch"])

    branch = _resolve_isolated(tmp_path, monkeypatch, manifest=preset.manifests[0], preset=preset)

    assert branch == "my-branch"
