"""End-to-end CliRunner tests for ``bakar changelog``.

Uses temporary files and git repos to exercise the pin-comparison logic
without touching real workspace state.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from bakar.cli import app
from bakar.config import DEFAULT_NXP_MANIFEST

if TYPE_CHECKING:
    from pathlib import Path

    from click.testing import Result
    from typer.testing import CliRunner

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_manifest(path: Path, projects: list[tuple[str, str]]) -> None:
    """Write a minimal repo manifest XML."""
    lines = ["<manifest>"]
    for proj_path, rev in projects:
        lines.append(f'  <project path="{proj_path}" revision="{rev}"/>')
    lines.append("</manifest>")
    path.write_text("\n".join(lines) + "\n")


def _write_lockfile(path: Path, repos: dict[str, str]) -> None:
    """Write a minimal kas lockfile JSON."""
    path.write_text(json.dumps({"repos": {name: {"commit": sha} for name, sha in repos.items()}}))


def _make_git_repo(path: Path) -> str:
    """Create a minimal git repo and return its HEAD SHA."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(path)], capture_output=True, check=True)
    subprocess.run(
        ["git", "-C", str(path), "config", "user.email", "test@test.com"],
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(path), "config", "user.name", "Test"],
        capture_output=True,
        check=True,
    )
    (path / "README").write_text("x")
    subprocess.run(["git", "-C", str(path), "add", "README"], capture_output=True, check=True)
    subprocess.run(
        ["git", "-C", str(path), "commit", "-m", "init"],
        capture_output=True,
        check=True,
    )
    out = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


_SHA_A = "a" * 40
_SHA_B = "b" * 40
_SHA_C = "c" * 40


# ---------------------------------------------------------------------------
# Manifest-to-manifest diffing (NXP/TI style)
# ---------------------------------------------------------------------------


def test_changelog_added_layer(runner: CliRunner, tmp_path: Path) -> None:
    """A layer present only in <to> appears in the Added section."""
    from_xml = tmp_path / "from.xml"
    to_xml = tmp_path / "to.xml"

    _write_manifest(from_xml, [("sources/poky", _SHA_A)])
    _write_manifest(to_xml, [("sources/poky", _SHA_A), ("sources/meta-imx", _SHA_B)])

    with (
        patch("bakar.commands.changelog._dispatch_bsp", return_value=("bbsetup", None)),
        patch("bakar.commands.changelog._resolve_workspace", return_value=tmp_path),
        patch("bakar.commands.changelog.resolve") as mock_resolve,
    ):
        mock_cfg = mock_resolve.return_value
        mock_cfg.bsp_root = tmp_path
        result = runner.invoke(app, ["changelog", str(from_xml), str(to_xml), "-w", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "Added" in result.output
    assert "meta-imx" in result.output


def test_changelog_removed_layer(runner: CliRunner, tmp_path: Path) -> None:
    """A layer present only in <from> appears in the Removed section."""
    from_xml = tmp_path / "from.xml"
    to_xml = tmp_path / "to.xml"

    _write_manifest(from_xml, [("sources/poky", _SHA_A), ("sources/meta-imx", _SHA_B)])
    _write_manifest(to_xml, [("sources/poky", _SHA_A)])

    with (
        patch("bakar.commands.changelog._dispatch_bsp", return_value=("bbsetup", None)),
        patch("bakar.commands.changelog._resolve_workspace", return_value=tmp_path),
        patch("bakar.commands.changelog.resolve") as mock_resolve,
    ):
        mock_cfg = mock_resolve.return_value
        mock_cfg.bsp_root = tmp_path
        result = runner.invoke(app, ["changelog", str(from_xml), str(to_xml), "-w", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "Removed" in result.output
    assert "meta-imx" in result.output


def test_changelog_modified_layer(runner: CliRunner, tmp_path: Path) -> None:
    """A layer whose SHA changed appears in the Modified section."""
    from_xml = tmp_path / "from.xml"
    to_xml = tmp_path / "to.xml"

    _write_manifest(from_xml, [("sources/poky", _SHA_A)])
    _write_manifest(to_xml, [("sources/poky", _SHA_B)])

    with (
        patch("bakar.commands.changelog._dispatch_bsp", return_value=("bbsetup", None)),
        patch("bakar.commands.changelog._resolve_workspace", return_value=tmp_path),
        patch("bakar.commands.changelog.resolve") as mock_resolve,
    ):
        mock_cfg = mock_resolve.return_value
        mock_cfg.bsp_root = tmp_path
        result = runner.invoke(app, ["changelog", str(from_xml), str(to_xml), "-w", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "Modified" in result.output
    assert "poky" in result.output
    assert _SHA_A[:8] in result.output
    assert _SHA_B[:8] in result.output


def test_changelog_unchanged_layer_omitted(runner: CliRunner, tmp_path: Path) -> None:
    """An unchanged layer (same SHA in both inputs) does NOT appear in output."""
    from_xml = tmp_path / "from.xml"
    to_xml = tmp_path / "to.xml"

    _write_manifest(from_xml, [("sources/poky", _SHA_A), ("sources/meta-imx", _SHA_B)])
    _write_manifest(to_xml, [("sources/poky", _SHA_A), ("sources/meta-imx", _SHA_C)])

    with (
        patch("bakar.commands.changelog._dispatch_bsp", return_value=("bbsetup", None)),
        patch("bakar.commands.changelog._resolve_workspace", return_value=tmp_path),
        patch("bakar.commands.changelog.resolve") as mock_resolve,
    ):
        mock_cfg = mock_resolve.return_value
        mock_cfg.bsp_root = tmp_path
        result = runner.invoke(app, ["changelog", str(from_xml), str(to_xml), "-w", str(tmp_path)])

    assert result.exit_code == 0, result.output
    # poky is unchanged (both _SHA_A) - should NOT appear in output
    assert "poky" not in result.output
    # meta-imx changed - should appear
    assert "meta-imx" in result.output


def test_changelog_no_changes(runner: CliRunner, tmp_path: Path) -> None:
    """When both states are identical, report no changes."""
    from_xml = tmp_path / "from.xml"
    to_xml = tmp_path / "to.xml"

    _write_manifest(from_xml, [("sources/poky", _SHA_A)])
    _write_manifest(to_xml, [("sources/poky", _SHA_A)])

    with (
        patch("bakar.commands.changelog._dispatch_bsp", return_value=("bbsetup", None)),
        patch("bakar.commands.changelog._resolve_workspace", return_value=tmp_path),
        patch("bakar.commands.changelog.resolve") as mock_resolve,
    ):
        mock_cfg = mock_resolve.return_value
        mock_cfg.bsp_root = tmp_path
        result = runner.invoke(app, ["changelog", str(from_xml), str(to_xml), "-w", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "No changes" in result.output


# ---------------------------------------------------------------------------
# Kas lockfile diffing (BYO/bbsetup style)
# ---------------------------------------------------------------------------


def test_changelog_lockfile_added(runner: CliRunner, tmp_path: Path) -> None:
    """A repo added in the to-lockfile appears in Added."""
    from_lock = tmp_path / "from.lock"
    to_lock = tmp_path / "to.lock"

    _write_lockfile(from_lock, {"poky": _SHA_A})
    _write_lockfile(to_lock, {"poky": _SHA_A, "meta-avocado": _SHA_B})

    with (
        patch("bakar.commands.changelog._dispatch_bsp", return_value=("bbsetup", None)),
        patch("bakar.commands.changelog._resolve_workspace", return_value=tmp_path),
        patch("bakar.commands.changelog.resolve") as mock_resolve,
    ):
        mock_cfg = mock_resolve.return_value
        mock_cfg.bsp_root = tmp_path
        result = runner.invoke(app, ["changelog", str(from_lock), str(to_lock), "-w", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "Added" in result.output
    assert "meta-avocado" in result.output


def test_changelog_lockfile_removed(runner: CliRunner, tmp_path: Path) -> None:
    """A repo absent in the to-lockfile appears in Removed."""
    from_lock = tmp_path / "from.lock"
    to_lock = tmp_path / "to.lock"

    _write_lockfile(from_lock, {"poky": _SHA_A, "meta-avocado": _SHA_B})
    _write_lockfile(to_lock, {"poky": _SHA_A})

    with (
        patch("bakar.commands.changelog._dispatch_bsp", return_value=("bbsetup", None)),
        patch("bakar.commands.changelog._resolve_workspace", return_value=tmp_path),
        patch("bakar.commands.changelog.resolve") as mock_resolve,
    ):
        mock_cfg = mock_resolve.return_value
        mock_cfg.bsp_root = tmp_path
        result = runner.invoke(app, ["changelog", str(from_lock), str(to_lock), "-w", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "Removed" in result.output
    assert "meta-avocado" in result.output


def test_changelog_lockfile_modified(runner: CliRunner, tmp_path: Path) -> None:
    """A repo with a changed SHA in the lockfile appears in Modified."""
    from_lock = tmp_path / "from.lock"
    to_lock = tmp_path / "to.lock"

    _write_lockfile(from_lock, {"poky": _SHA_A})
    _write_lockfile(to_lock, {"poky": _SHA_B})

    with (
        patch("bakar.commands.changelog._dispatch_bsp", return_value=("bbsetup", None)),
        patch("bakar.commands.changelog._resolve_workspace", return_value=tmp_path),
        patch("bakar.commands.changelog.resolve") as mock_resolve,
    ):
        mock_cfg = mock_resolve.return_value
        mock_cfg.bsp_root = tmp_path
        result = runner.invoke(app, ["changelog", str(from_lock), str(to_lock), "-w", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "Modified" in result.output
    assert "poky" in result.output


# ---------------------------------------------------------------------------
# Falsifier: XML input is NOT parsed as a kas lockfile
# ---------------------------------------------------------------------------


def test_changelog_xml_not_parsed_as_lockfile(runner: CliRunner, tmp_path: Path) -> None:
    """A .xml input is parsed as manifest XML, not a kas lockfile."""
    from_xml = tmp_path / "from.xml"
    to_xml = tmp_path / "to.xml"

    _write_manifest(from_xml, [("sources/poky", _SHA_A)])
    _write_manifest(to_xml, [("sources/poky", _SHA_B)])

    from bakar.commands.changelog import _read_pins_from_file

    # The second value says the file was read as a manifest, not a kas lockfile
    assert _read_pins_from_file(from_xml) == ({"sources/poky": _SHA_A}, True)


# ---------------------------------------------------------------------------
# Markdown format
# ---------------------------------------------------------------------------


def test_changelog_markdown_heading(runner: CliRunner, tmp_path: Path) -> None:
    """--format md starts with a heading naming the from/to states."""
    from_xml = tmp_path / "from.xml"
    to_xml = tmp_path / "to.xml"

    _write_manifest(from_xml, [("sources/poky", _SHA_A)])
    _write_manifest(to_xml, [("sources/poky", _SHA_B)])

    with (
        patch("bakar.commands.changelog._dispatch_bsp", return_value=("bbsetup", None)),
        patch("bakar.commands.changelog._resolve_workspace", return_value=tmp_path),
        patch("bakar.commands.changelog.resolve") as mock_resolve,
    ):
        mock_cfg = mock_resolve.return_value
        mock_cfg.bsp_root = tmp_path
        result = runner.invoke(
            app,
            ["changelog", str(from_xml), str(to_xml), "-w", str(tmp_path), "--format", "md"],
        )

    assert result.exit_code == 0, result.output
    # Output must contain a markdown heading naming the from/to states.
    # Rich may wrap long paths mid-character; collapse newlines before checking.
    flat = result.output.replace("\n", "")
    assert "## Changelog:" in flat
    # The from_xml basename must appear (Rich may split 'from.xml' across lines)
    assert "from" in flat


def test_changelog_markdown_no_changes(runner: CliRunner, tmp_path: Path) -> None:
    """--format md with identical states emits the no-changes italic note."""
    from_xml = tmp_path / "from.xml"
    to_xml = tmp_path / "to.xml"

    _write_manifest(from_xml, [("sources/poky", _SHA_A)])
    _write_manifest(to_xml, [("sources/poky", _SHA_A)])

    with (
        patch("bakar.commands.changelog._dispatch_bsp", return_value=("bbsetup", None)),
        patch("bakar.commands.changelog._resolve_workspace", return_value=tmp_path),
        patch("bakar.commands.changelog.resolve") as mock_resolve,
    ):
        mock_cfg = mock_resolve.return_value
        mock_cfg.bsp_root = tmp_path
        result = runner.invoke(
            app,
            ["changelog", str(from_xml), str(to_xml), "-w", str(tmp_path), "--format", "md"],
        )

    assert result.exit_code == 0, result.output
    assert "No changes" in result.output


# ---------------------------------------------------------------------------
# Commit log excerpt for Modified layers
# ---------------------------------------------------------------------------


def test_changelog_modified_with_real_commits(runner: CliRunner, tmp_path: Path) -> None:
    """Modified layers with a real git checkout show a git log excerpt."""
    # Create a real git repo with two commits
    sources_dir = tmp_path / "sources"
    repo = sources_dir / "poky"
    sha_old = _make_git_repo(repo)

    # Make a second commit
    (repo / "file2").write_text("y")
    subprocess.run(["git", "-C", str(repo), "add", "file2"], capture_output=True, check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "second commit"],
        capture_output=True,
        check=True,
    )
    out = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    sha_new = out.stdout.strip()

    from_lock = tmp_path / "from.lock"
    to_lock = tmp_path / "to.lock"
    _write_lockfile(from_lock, {"poky": sha_old})
    _write_lockfile(to_lock, {"poky": sha_new})

    with (
        patch("bakar.commands.changelog._dispatch_bsp", return_value=("bbsetup", None)),
        patch("bakar.commands.changelog._resolve_workspace", return_value=tmp_path),
        patch("bakar.commands.changelog.resolve") as mock_resolve,
    ):
        mock_cfg = mock_resolve.return_value
        mock_cfg.bsp_root = tmp_path
        result = runner.invoke(app, ["changelog", str(from_lock), str(to_lock), "-w", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "Modified" in result.output
    assert "poky" in result.output
    # The git log excerpt should show the second commit
    assert "second commit" in result.output


# ---------------------------------------------------------------------------
# Pin-key normalization: manifest strips prefix, lockfile keeps bare names
# ---------------------------------------------------------------------------


def test_normalize_pins_manifest_strips_prefix() -> None:
    """Manifest pins with 'sources/<name>' prefix are stripped to bare names."""
    from bakar.pin_state import _normalize_pin_keys

    raw = {"sources/meta-imx": "aaaa" * 10, "sources/poky": "bbbb" * 10}
    result = _normalize_pin_keys(raw, is_manifest=True)
    assert "meta-imx" in result
    assert "poky" in result
    assert "sources/meta-imx" not in result


def test_normalize_pins_lockfile_keeps_bare_names() -> None:
    """Lockfile pins are already bare names and pass through unchanged."""
    from bakar.pin_state import _normalize_pin_keys

    raw = {"meta-avocado": "aaaa" * 10, "poky": "bbbb" * 10}
    result = _normalize_pin_keys(raw, is_manifest=False)
    assert result == raw


# ---------------------------------------------------------------------------
# Exit code: always 0 on success
# ---------------------------------------------------------------------------


def test_changelog_exits_0_on_success(runner: CliRunner, tmp_path: Path) -> None:
    """bakar changelog exits 0 regardless of how many changes are found."""
    from_xml = tmp_path / "from.xml"
    to_xml = tmp_path / "to.xml"

    _write_manifest(from_xml, [("sources/poky", _SHA_A)])
    _write_manifest(to_xml, [("sources/poky", _SHA_B), ("sources/meta-imx", _SHA_C)])

    with (
        patch("bakar.commands.changelog._dispatch_bsp", return_value=("bbsetup", None)),
        patch("bakar.commands.changelog._resolve_workspace", return_value=tmp_path),
        patch("bakar.commands.changelog.resolve") as mock_resolve,
    ):
        mock_cfg = mock_resolve.return_value
        mock_cfg.bsp_root = tmp_path
        result = runner.invoke(app, ["changelog", str(from_xml), str(to_xml), "-w", str(tmp_path)])

    assert result.exit_code == 0, result.output


# ---------------------------------------------------------------------------
# Lockfiles written by `kas lock` (YAML, pins under overrides.repos)
# ---------------------------------------------------------------------------


def _kas_yaml_lock(repos: dict[str, str]) -> str:
    body = "".join(f"    {name}:\n      commit: {sha}\n" for name, sha in repos.items())
    return f"header:\n  version: 14\noverrides:\n  repos:\n{body}"


def _invoke_changelog(runner: CliRunner, tmp_path: Path, from_arg: Path | str, to_arg: Path, *extra: str) -> Result:
    with (
        patch("bakar.commands.changelog._dispatch_bsp", return_value=("bbsetup", None)),
        patch("bakar.commands.changelog._resolve_workspace", return_value=tmp_path),
        patch("bakar.commands.changelog.resolve") as mock_resolve,
    ):
        mock_resolve.return_value.manifest_path = tmp_path / ".repo" / "manifests" / "imx.xml"
        mock_resolve.return_value.bsp_root = tmp_path
        return runner.invoke(app, ["changelog", str(from_arg), str(to_arg), "-w", str(tmp_path), *extra])


def test_changelog_reads_the_yaml_lockfile_kas_writes(runner: CliRunner, tmp_path: Path) -> None:
    old = tmp_path / "old.lock.yml"
    new = tmp_path / "new.lock.yml"
    old.write_text(_kas_yaml_lock({"poky": _SHA_A}))
    new.write_text(_kas_yaml_lock({"poky": _SHA_B}))

    result = _invoke_changelog(runner, tmp_path, old, new)

    assert result.exit_code == 0, result.output
    assert "Modified" in result.output
    assert "poky" in result.output


def test_changelog_reads_a_json_lockfile_with_overrides_repos(runner: CliRunner, tmp_path: Path) -> None:
    old = tmp_path / "old.lock.json"
    new = tmp_path / "new.lock.json"
    old.write_text(json.dumps({"overrides": {"repos": {"poky": {"commit": _SHA_A}}}}))
    new.write_text(json.dumps({"overrides": {"repos": {"poky": {"commit": _SHA_B}}}}))

    result = _invoke_changelog(runner, tmp_path, old, new)

    assert result.exit_code == 0, result.output
    assert "Modified" in result.output
    assert "poky" in result.output


def test_changelog_rejects_a_plain_kas_yaml_file(runner: CliRunner, tmp_path: Path) -> None:
    plain = tmp_path / "my-project.yml"
    plain.write_text(
        "header:\n  version: 14\nrepos:\n  poky:\n    url: https://example.invalid/poky\n    branch: main\n"
    )
    other = tmp_path / "new.lock.yml"
    other.write_text(_kas_yaml_lock({"poky": _SHA_B}))

    result = _invoke_changelog(runner, tmp_path, plain, other)

    assert result.exit_code == 2
    assert "my-project.yml" in result.output
    assert "overrides.repos" in result.output


def test_yaml_lockfile_is_not_read_as_a_manifest(tmp_path: Path) -> None:
    from bakar.commands.changelog import _read_pins_from_file

    lock = tmp_path / "x.lock.yml"
    lock.write_text(_kas_yaml_lock({"poky": _SHA_A}))

    assert _read_pins_from_file(lock) == ({"poky": _SHA_A}, False)


# ---------------------------------------------------------------------------
# Git ref reader: lockfile names are listed from the tree at the ref
# ---------------------------------------------------------------------------


def _commit_files(repo: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        (repo / name).write_text(content)
    subprocess.run(["git", "-C", str(repo), "add", *files], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "lock"], capture_output=True, check=True)


def test_git_ref_reader_finds_a_lockfile_named_after_a_yaml(tmp_path: Path) -> None:
    from bakar.commands.changelog import _read_pins_from_git_ref

    _make_git_repo(tmp_path)
    _commit_files(tmp_path, {"my-project.lock.yml": _kas_yaml_lock({"poky": _SHA_A})})

    pins, is_manifest = _read_pins_from_git_ref("HEAD", tmp_path)

    assert pins == {"poky": _SHA_A}
    assert is_manifest is False


def test_git_ref_reader_prefers_kas_lock_then_sorted_names(tmp_path: Path) -> None:
    from bakar.commands.changelog import _read_pins_from_git_ref

    _make_git_repo(tmp_path)
    _commit_files(
        tmp_path,
        {
            "b.lock.yml": _kas_yaml_lock({"poky": _SHA_B}),
            "a.lock.yml": _kas_yaml_lock({"poky": _SHA_C}),
            "kas.lock": json.dumps({"repos": {"poky": {"commit": _SHA_A}}}),
        },
    )
    pins, _ = _read_pins_from_git_ref("HEAD", tmp_path)
    assert pins == {"poky": _SHA_A}

    subprocess.run(["git", "-C", str(tmp_path), "rm", "-q", "kas.lock"], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-m", "drop"], capture_output=True, check=True)
    pins, _ = _read_pins_from_git_ref("HEAD", tmp_path)
    assert pins == {"poky": _SHA_C}


@pytest.mark.parametrize("first", ["overrides: [\n", _kas_yaml_lock({"poky": '"--output=x"'})])
def test_git_ref_unreadable_lockfile_is_not_replaced_by_the_next_one(
    runner: CliRunner, tmp_path: Path, first: str
) -> None:
    _make_git_repo(tmp_path)
    _commit_files(tmp_path, {"a.lock.yml": first, "b.lock.yml": _kas_yaml_lock({"poky": _SHA_B})})
    other = tmp_path / "to.xml"
    _write_manifest(other, [("sources/poky", _SHA_A)])

    result = _invoke_changelog(runner, tmp_path, "HEAD", other)

    assert result.exit_code == 2, result.output
    assert "a.lock.yml" in _flat(result)
    assert "b.lock.yml" not in _flat(result)


_GOOD_XML = f'<manifest><project path="sources/poky" revision="{_SHA_B}"/></manifest>'


@pytest.mark.parametrize(
    "configured",
    [
        pytest.param('<manifest>\n  <project path="sources/poky"', id="truncated"),
        pytest.param('<manifest><project path="sources/poky" revision="main"/></manifest>', id="no-commit-pins"),
        pytest.param(None, id="absent-at-the-ref"),
    ],
)
def test_git_ref_unreadable_manifest_is_not_replaced_by_another_file(
    runner: CliRunner, tmp_path: Path, configured: str | None
) -> None:
    """Neither another manifest nor a good lockfile stands in for the configured one."""
    manifests = tmp_path / ".repo" / "manifests"
    _make_git_repo(manifests)
    _commit_files(manifests, {"other.xml": _GOOD_XML} | ({"imx.xml": configured} if configured else {}))
    _make_git_repo(tmp_path)
    _commit_files(tmp_path, {"kas.lock": json.dumps({"repos": {"poky": {"commit": _SHA_B}}})})
    other = tmp_path / "to.xml"
    _write_manifest(other, [("sources/poky", _SHA_A)])

    result = _invoke_changelog(runner, tmp_path, "HEAD", other)

    assert result.exit_code == 2, result.output
    assert "HEAD:imx.xml" in _flat(result)
    assert "other.xml" not in _flat(result)


def test_git_ref_reads_the_configured_manifest_past_a_broken_one(runner: CliRunner, tmp_path: Path) -> None:
    manifests = tmp_path / ".repo" / "manifests"
    _make_git_repo(manifests)
    _commit_files(manifests, {"a.xml": "<manifest", "imx.xml": _GOOD_XML})
    other = tmp_path / "to.xml"
    _write_manifest(other, [("sources/poky", _SHA_A)])

    result = _invoke_changelog(runner, tmp_path, "HEAD", other)

    assert result.exit_code == 0, result.output
    assert f"{_SHA_B[:8]}..{_SHA_A[:8]}" in result.output


def test_git_ref_reads_the_synced_manifest_past_the_default_init_writes(runner: CliRunner, tmp_path: Path) -> None:
    manifests = tmp_path / ".repo" / "manifests"
    _make_git_repo(manifests)
    _commit_files(manifests, {"synced.xml": _GOOD_XML})
    (tmp_path / ".repo" / "manifest.xml").write_text('<manifest><include name="synced.xml"/></manifest>')
    (tmp_path / ".bakar.toml").write_text(f'[defaults.nxp]\nmanifest = "{DEFAULT_NXP_MANIFEST}"\n')
    other = tmp_path / "to.xml"
    _write_manifest(other, [("sources/poky", _SHA_A)])

    result = _invoke_changelog(runner, tmp_path, "HEAD", other)

    assert result.exit_code == 0, result.output
    assert f"{_SHA_B[:8]}..{_SHA_A[:8]}" in result.output


@pytest.mark.parametrize("name", ["imx-6.6.52-2.2.0.xml", "arago-scarthgap.txt"])
def test_git_ref_named_manifest_is_not_replaced_by_a_lockfile(runner: CliRunner, tmp_path: Path, name: str) -> None:
    """--manifest names the source even where nothing was synced; a TI config is refused."""
    _make_git_repo(tmp_path)
    _commit_files(tmp_path, {"kas.lock": json.dumps({"repos": {"poky": {"commit": _SHA_B}}})})
    other = tmp_path / "to.xml"
    _write_manifest(other, [("sources/poky", _SHA_A)])

    result = runner.invoke(app, ["changelog", "HEAD", str(other), "-w", str(tmp_path), "-f", name])

    assert result.exit_code == 2, result.output
    assert name in _flat(result)


# ---------------------------------------------------------------------------
# Option-like lockfile values never reach git
# ---------------------------------------------------------------------------


def _flat(result: Result) -> str:
    """Return the output without the line breaks Rich inserts in long paths."""
    return result.output.replace("\n", "")


def _tree(root: Path) -> set[Path]:
    return {p for p in root.rglob("*") if ".git" not in p.parts}


def test_option_injection_from_a_file_is_refused(runner: CliRunner, tmp_path: Path) -> None:
    sha = _make_git_repo(tmp_path / "sources" / "poky")
    old = tmp_path / "old.lock.yml"
    new = tmp_path / "new.lock.yml"
    old.write_text(_kas_yaml_lock({"poky": f'"--output={tmp_path}/x"'}))
    new.write_text(_kas_yaml_lock({"poky": sha}))
    before = _tree(tmp_path)

    result = _invoke_changelog(runner, tmp_path, old, new)

    assert _tree(tmp_path) == before
    assert result.exit_code == 2, result.output
    assert "old.lock.yml" in _flat(result)
    assert "poky" in _flat(result)
    assert "--output=" in _flat(result)


def test_option_injection_from_a_git_ref_is_refused(runner: CliRunner, tmp_path: Path) -> None:
    _make_git_repo(tmp_path)
    sha = _make_git_repo(tmp_path / "sources" / "poky")
    _commit_files(tmp_path, {"my.lock.yml": _kas_yaml_lock({"poky": f'"--output={tmp_path}/x"'})})
    new = tmp_path / "new.lock"
    _write_lockfile(new, {"poky": sha})
    before = _tree(tmp_path)

    result = _invoke_changelog(runner, tmp_path, "HEAD", new)

    assert _tree(tmp_path) == before
    assert result.exit_code == 2, result.output
    assert "my.lock.yml" in _flat(result)
    assert "--output=" in _flat(result)


def test_option_injection_git_log_treats_the_range_as_a_revision(tmp_path: Path) -> None:
    """The git call is safe on its own, whatever produced the value."""
    from bakar.commands.changelog import _git_log_oneline

    checkout = tmp_path / "poky"
    sha = _make_git_repo(checkout)
    before = _tree(tmp_path)

    assert _git_log_oneline(checkout, f"--output={tmp_path}/x", sha) == []
    assert _tree(tmp_path) == before


def test_option_injection_check_still_loads_a_tag(runner: CliRunner, tmp_path: Path) -> None:
    checkout = tmp_path / "sources" / "poky"
    _make_git_repo(checkout)
    subprocess.run(["git", "-C", str(checkout), "tag", "v1.0"], capture_output=True, check=True)
    _commit_files(checkout, {"file2": "y"})
    subprocess.run(["git", "-C", str(checkout), "tag", "v1.1"], capture_output=True, check=True)
    old = tmp_path / "old.lock.yml"
    new = tmp_path / "new.lock.yml"
    old.write_text(_kas_yaml_lock({"poky": "v1.0"}))
    new.write_text(_kas_yaml_lock({"poky": "v1.1"}))

    result = _invoke_changelog(runner, tmp_path, old, new)

    assert result.exit_code == 0, result.output
    assert "v1.0..v1.1" in result.output
    assert " lock\n" in result.output  # the subject _commit_files gives the commit


@pytest.mark.parametrize("fmt", ["text", "md"])
def test_changelog_prints_a_markup_shaped_commit_literally(runner: CliRunner, tmp_path: Path, fmt: str) -> None:
    old = tmp_path / "old.lock.yml"
    new = tmp_path / "new.lock.yml"
    old.write_text(_kas_yaml_lock({"poky": '"[/x]"', "gone": '"[/g]"'}))
    new.write_text(_kas_yaml_lock({"poky": '"[/y]"', "fresh": '"[/f]"'}))

    result = _invoke_changelog(runner, tmp_path, old, new, "--format", fmt)

    assert result.exit_code == 0, result.output
    assert "[/x]..[/y]" in result.output
    assert "[/g]" in result.output
    assert "[/f]" in result.output


# ---------------------------------------------------------------------------
# An input that cannot be read is reported with the parser's reason
# ---------------------------------------------------------------------------

_TRUNCATED_XML = '<manifest>\n  <project path="sources/poky"'


def test_parse_reason_for_broken_yaml(runner: CliRunner, tmp_path: Path) -> None:
    broken = tmp_path / "broken.lock.yml"
    broken.write_text("overrides: [\n")
    other = tmp_path / "old.lock.yml"
    other.write_text(_kas_yaml_lock({"poky": _SHA_A}))

    result = _invoke_changelog(runner, tmp_path, broken, other)

    assert result.exit_code == 2, result.output
    # Whitespace-normalized: Rich wraps the message at the console width.
    text = " ".join(result.output.split())
    assert "Cannot determine pin format for:" in text
    assert "broken.lock.yml" in _flat(result)
    assert "expected the node content" in text
    assert "overrides.repos" in text


def test_parse_reason_for_a_truncated_manifest(runner: CliRunner, tmp_path: Path) -> None:
    broken = tmp_path / "broken.xml"
    broken.write_text(_TRUNCATED_XML)
    other = tmp_path / "to.xml"
    _write_manifest(other, [("sources/poky", _SHA_A)])

    result = _invoke_changelog(runner, tmp_path, broken, other)

    assert result.exit_code == 2, result.output
    assert "broken.xml" in _flat(result)
    assert "unclosed token" in " ".join(result.output.split())


def test_parse_reason_for_a_missing_manifest(runner: CliRunner, tmp_path: Path) -> None:
    other = tmp_path / "to.xml"
    _write_manifest(other, [("sources/poky", _SHA_A)])

    result = _invoke_changelog(runner, tmp_path, tmp_path / "absent.xml", other)

    assert result.exit_code == 2, result.output
    assert "absent.xml" in _flat(result)
    assert "not a file" in " ".join(result.output.split())


def test_parse_reason_for_a_truncated_manifest_at_a_ref(runner: CliRunner, tmp_path: Path) -> None:
    manifests = tmp_path / ".repo" / "manifests"
    _make_git_repo(manifests)
    _commit_files(manifests, {"imx.xml": _TRUNCATED_XML})
    other = tmp_path / "to.xml"
    _write_manifest(other, [("sources/poky", _SHA_A)])

    result = _invoke_changelog(runner, tmp_path, "HEAD", other)

    assert result.exit_code == 2, result.output
    text = " ".join(result.output.split())
    assert "cannot read manifest HEAD:imx.xml: unclosed token" in text
    assert tempfile.gettempdir() not in text
    assert "No manifest XML or kas lockfile found" not in text


def test_parse_reason_for_undecodable_text_at_a_ref(runner: CliRunner, tmp_path: Path) -> None:
    _make_git_repo(tmp_path)
    (tmp_path / "bad.lock.yml").write_bytes(b"\xff\xfe\xfa")
    subprocess.run(["git", "-C", str(tmp_path), "add", "bad.lock.yml"], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-m", "bad"], capture_output=True, check=True)
    other = tmp_path / "to.xml"
    _write_manifest(other, [("sources/poky", _SHA_A)])

    result = _invoke_changelog(runner, tmp_path, "HEAD", other)

    assert result.exit_code == 2, result.output
    text = " ".join(result.output.split())
    assert "bad.lock.yml" in text
    assert "can't decode" in text


@pytest.mark.parametrize("value", ["[bold]md", "md[/]"])
def test_changelog_unknown_format_verbatim(runner: CliRunner, tmp_path: Path, value: str) -> None:
    other = tmp_path / "to.xml"
    _write_manifest(other, [("sources/poky", _SHA_A)])

    result = _invoke_changelog(runner, tmp_path, other, other, "--format", value)

    assert result.exit_code == 2, result.output
    assert f"Unknown format: '{value}'" in result.output
