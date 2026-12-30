"""Unit tests for bakar.pin_state.

The kas lockfile and manifest XML are real files under ``tmp_path``. The
git-HEAD fallback and ``commit_distance`` paths are exercised by stubbing the
``subprocess.run`` calls (CI has no synced source checkouts), the pattern used
by ``tests/test_manifest_diff.py``.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from bakar import pin_state
from bakar.cli import app
from bakar.gitutil import run_git
from bakar.pin_state import _git_head, commit_distance, parse_kas_lockfile, read_pins
from tests._fakes import Completed as _Completed

pytestmark = pytest.mark.unit


# 40-hex SHAs so parse_manifest_pins' _HEX40_RE accepts them.
_SHA_A = "a" * 40
_SHA_B = "b" * 40
_SHA_C = "c" * 40


def _write_manifest(path: Path, projects: list[tuple[str, str]]) -> None:
    lines = ["<manifest>"]
    for proj_path, rev in projects:
        lines.append(f'  <project path="{proj_path}" revision="{rev}"/>')
    lines.append("</manifest>")
    path.write_text("\n".join(lines) + "\n")


def _write_lockfile(path: Path, repos: dict[str, str]) -> None:
    doc = {"repos": {name: {"commit": sha} for name, sha in repos.items()}}
    path.write_text(json.dumps(doc))


# ---------------------------------------------------------------------------
# parse_kas_lockfile
# ---------------------------------------------------------------------------


def test_parse_kas_lockfile_returns_name_to_commit(tmp_path: Path) -> None:
    lock = tmp_path / "kas.lock"
    _write_lockfile(lock, {"poky": _SHA_A, "meta-foo": _SHA_B})

    assert parse_kas_lockfile(lock) == {"poky": _SHA_A, "meta-foo": _SHA_B}


def test_parse_kas_lockfile_missing_repos_key_raises(tmp_path: Path) -> None:
    """Falsifier: lockfile without a top-level 'repos' key must raise."""
    lock = tmp_path / "kas.lock"
    lock.write_text(json.dumps({"header": {"version": 14}}))

    with pytest.raises(ValueError, match="repos"):
        parse_kas_lockfile(lock)


def test_parse_kas_lockfile_invalid_json_raises(tmp_path: Path) -> None:
    lock = tmp_path / "kas.lock"
    lock.write_text("{not json")

    with pytest.raises(ValueError, match="invalid JSON"):
        parse_kas_lockfile(lock)


def test_parse_kas_lockfile_unreadable_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="cannot read"):
        parse_kas_lockfile(tmp_path / "absent.lock")


def test_parse_kas_lockfile_skips_repos_without_commit(tmp_path: Path) -> None:
    lock = tmp_path / "kas.lock"
    lock.write_text(json.dumps({"repos": {"poky": {"commit": _SHA_A}, "no-commit": {"url": "x"}}}))

    assert parse_kas_lockfile(lock) == {"poky": _SHA_A}


def test_parse_kas_lockfile_reads_the_yaml_kas_writes(tmp_path: Path) -> None:
    lock = tmp_path / "my-project.lock.yml"
    lock.write_text(
        "header:\n  version: 14\noverrides:\n  repos:\n"
        f"    poky:\n      commit: {_SHA_A}\n    meta-foo:\n      commit: {_SHA_B}\n"
    )

    assert parse_kas_lockfile(lock) == {"poky": _SHA_A, "meta-foo": _SHA_B}


def test_parse_kas_lockfile_reads_json_with_overrides_repos(tmp_path: Path) -> None:
    lock = tmp_path / "x.lock.json"
    lock.write_text(json.dumps({"overrides": {"repos": {"poky": {"commit": _SHA_A}}}}))

    assert parse_kas_lockfile(lock) == {"poky": _SHA_A}


def test_parse_kas_lockfile_rejects_a_plain_kas_yaml(tmp_path: Path) -> None:
    plain = tmp_path / "my-project.yml"
    plain.write_text("header:\n  version: 14\nrepos:\n  poky:\n    url: https://example.com/poky\n    branch: main\n")

    with pytest.raises(ValueError, match=r"overrides\.repos"):
        parse_kas_lockfile(plain)


def test_parse_kas_lockfile_invalid_yaml_raises(tmp_path: Path) -> None:
    lock = tmp_path / "bad.lock.yml"
    lock.write_text("overrides: [\n")

    with pytest.raises(ValueError, match="invalid YAML") as excinfo:
        parse_kas_lockfile(lock)
    assert "\n" not in str(excinfo.value)


@pytest.mark.parametrize(
    ("kas_yaml", "expected"),
    [
        ("my-project.yml", "my-project.lock.yml"),
        ("machine.yaml", "machine.lock.yaml"),
        ("x.json", "x.lock.json"),
        ("x", "x.lock"),
        ("some/dir/my-project.yml", "my-project.lock.yml"),
    ],
)
def test_kas_lockfile_name_inserts_lock_before_the_suffix(kas_yaml: str, expected: str) -> None:
    assert pin_state.kas_lockfile_name(Path(kas_yaml)) == expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("a.lock.yml", True),
        ("a.lock.yaml", True),
        ("a.lock.json", True),
        ("kas.lock", False),
        ("a.yml", False),
        (".lock.yml", False),
        ("dir/a.lock.yml", False),
    ],
)
def test_is_kas_lockfile_name_accepts_only_lockfile_names(name: str, expected: bool) -> None:
    assert pin_state.is_kas_lockfile_name(name) is expected


# ---------------------------------------------------------------------------
# read_pins - manifest families
# ---------------------------------------------------------------------------


def test_read_pins_manifest_family_reads_xml(tmp_path: Path) -> None:
    manifest = tmp_path / "m.xml"
    _write_manifest(manifest, [("sources/poky", _SHA_A), ("sources/meta-bsp", _SHA_B)])

    pins = read_pins("nxp", manifest=manifest)

    assert pins == {"sources/poky": _SHA_A, "sources/meta-bsp": _SHA_B}


# The oe-layertool config TI ships: one "name,url,branch,commit" line per layer.
_TI_CONFIG = f"# oe-layertool config\nmeta-ti,https://git.example.com/meta-ti.git,scarthgap,{_SHA_A}\n"


def test_ti_config_is_refused_as_not_read_yet(tmp_path: Path) -> None:
    config = tmp_path / "processor-sdk.txt"
    config.write_text(_TI_CONFIG)

    with pytest.raises(ValueError, match="drift does not read TI layer config files yet") as excinfo:
        read_pins("ti", manifest=config)

    message = str(excinfo.value)
    assert str(config) in message
    assert "XML" not in message.upper()
    assert "syntax error" not in message


def test_ti_config_makes_drift_exit_2(tmp_path: Path) -> None:
    config = tmp_path / "ti" / "oe-layertool" / "configs" / "variscite" / "arago-scarthgap-config.txt"
    config.parent.mkdir(parents=True)
    config.write_text(_TI_CONFIG)

    result = CliRunner().invoke(app, ["drift", "-f", config.name, "-w", str(tmp_path)], env={"COLUMNS": "400"})

    assert result.exit_code == 2, result.output
    assert "drift does not read TI layer config files yet" in result.output
    assert "pinned revision" not in result.output


def test_read_pins_manifest_family_without_manifest_raises() -> None:
    with pytest.raises(ValueError, match="requires a manifest"):
        read_pins("nxp")


def test_read_pins_bbsetup_does_not_use_manifest(tmp_path: Path) -> None:
    """Falsifier: a bbsetup workspace must read lockfile pins, not manifest pins."""
    manifest = tmp_path / "m.xml"
    _write_manifest(manifest, [("sources/poky", _SHA_C)])
    lock = tmp_path / "kas.lock"
    _write_lockfile(lock, {"poky": _SHA_A})

    pins = read_pins("bbsetup", manifest=manifest, lockfile=lock)

    assert pins == {"poky": _SHA_A}


# ---------------------------------------------------------------------------
# read_pins - lockfile families
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("family", ["bbsetup", "generic"])
def test_read_pins_lockfile_family_reads_lockfile(family: str, tmp_path: Path) -> None:
    lock = tmp_path / "kas.lock"
    _write_lockfile(lock, {"poky": _SHA_A})

    assert read_pins(family, lockfile=lock) == {"poky": _SHA_A}


def test_read_pins_falls_back_to_git_head_when_no_lockfile(tmp_path: Path) -> None:
    """No lockfile -> per-source git HEAD under workspace/sources."""
    src = tmp_path / "sources" / "poky"
    src.mkdir(parents=True)
    (src / ".git").mkdir()

    def fake_run(argv, **kwargs):
        assert "rev-parse" in argv
        assert "HEAD" in argv
        return _Completed(0, f"{_SHA_B}\n")

    with patch("bakar.gitutil.subprocess.run", side_effect=fake_run):
        pins = read_pins("bbsetup", workspace=tmp_path)

    assert pins == {"poky": _SHA_B}


def test_read_pins_git_head_fallback_skips_failed_repo(tmp_path: Path) -> None:
    src = tmp_path / "sources" / "poky"
    src.mkdir(parents=True)
    (src / ".git").mkdir()

    with patch("bakar.gitutil.subprocess.run", return_value=_Completed(128, "")):
        pins = read_pins("bbsetup", workspace=tmp_path)

    assert pins == {}


def test_read_pins_prefers_existing_lockfile_over_workspace(tmp_path: Path) -> None:
    lock = tmp_path / "kas.lock"
    _write_lockfile(lock, {"poky": _SHA_A})
    # A workspace is also provided but must be ignored when the lockfile exists.
    (tmp_path / "sources" / "poky").mkdir(parents=True)

    with patch("bakar.gitutil.subprocess.run") as run:
        pins = read_pins("bbsetup", lockfile=lock, workspace=tmp_path)

    assert pins == {"poky": _SHA_A}
    run.assert_not_called()


def test_read_pins_lockfile_family_without_inputs_raises() -> None:
    with pytest.raises(ValueError, match="lockfile or a workspace"):
        read_pins("bbsetup")


def test_read_pins_absent_lockfile_falls_back_to_workspace(tmp_path: Path) -> None:
    """A lockfile path that does not exist defers to the workspace fallback."""
    missing_lock = tmp_path / "absent.lock"
    src = tmp_path / "sources" / "poky"
    src.mkdir(parents=True)
    (src / ".git").mkdir()

    with patch("bakar.gitutil.subprocess.run", return_value=_Completed(0, _SHA_A)):
        pins = read_pins("bbsetup", lockfile=missing_lock, workspace=tmp_path)

    assert pins == {"poky": _SHA_A}


# ---------------------------------------------------------------------------
# commit_distance
# ---------------------------------------------------------------------------


def test_commit_distance_computes_old_to_new(tmp_path: Path) -> None:
    """Falsifier: distance must be measured old..new, not new..old."""
    checkout = tmp_path / "poky"
    checkout.mkdir()

    def fake_run(argv, **kwargs):
        assert "rev-list" in argv
        assert "--count" in argv
        assert f"{_SHA_A}..{_SHA_B}" in argv
        return _Completed(0, "7\n")

    with patch("bakar.gitutil.subprocess.run", side_effect=fake_run):
        assert commit_distance(checkout, _SHA_A, _SHA_B) == 7


def test_commit_distance_missing_checkout_returns_none(tmp_path: Path) -> None:
    assert commit_distance(tmp_path / "absent", _SHA_A, _SHA_B) is None


def test_commit_distance_failed_git_returns_none(tmp_path: Path) -> None:
    checkout = tmp_path / "poky"
    checkout.mkdir()

    with patch("bakar.gitutil.subprocess.run", return_value=_Completed(1, "")):
        assert commit_distance(checkout, _SHA_A, _SHA_B) is None


def test_module_reuses_rev_list_count() -> None:
    """commit_distance delegates to manifest_diff._rev_list_count, not a copy."""
    from bakar import manifest_diff

    assert pin_state._rev_list_count is manifest_diff._rev_list_count


# ---------------------------------------------------------------------------
# gitutil.run_git - bounded timeout
# ---------------------------------------------------------------------------


def test_run_git_returns_none_on_timeout() -> None:
    """Falsifier: run_git must swallow subprocess.TimeoutExpired, not raise it."""
    with patch("bakar.gitutil.subprocess.run", side_effect=subprocess.TimeoutExpired(cmd=["git"], timeout=5)):
        assert run_git(["git", "-C", "/tmp", "rev-parse", "HEAD"]) is None


def test_git_head_returns_none_when_git_probe_times_out(tmp_path: Path) -> None:
    """A wedged git probe must degrade pin_state._git_head to its documented None, not hang or raise."""
    checkout = tmp_path / "poky"
    checkout.mkdir()

    with patch("bakar.gitutil.subprocess.run", side_effect=subprocess.TimeoutExpired(cmd=["git"], timeout=5)):
        assert _git_head(checkout) is None


# ---------------------------------------------------------------------------
# Skips and splits that the cases above leave open
# ---------------------------------------------------------------------------


def _checkout(path: Path) -> Path:
    (path / ".git").mkdir(parents=True)
    return path


def test_mutation_gap_empty_commit_is_not_a_pin(tmp_path: Path) -> None:
    lock = tmp_path / "kas.lock"
    _write_lockfile(lock, {"poky": _SHA_A, "meta-empty": ""})

    assert parse_kas_lockfile(lock) == {"poky": _SHA_A}


def test_mutation_gap_sources_checkout_wins_over_layers(tmp_path: Path) -> None:
    _checkout(tmp_path / "sources" / "poky")
    _checkout(tmp_path / "layers" / "poky")

    with patch("bakar.pin_state._git_head", lambda entry: _SHA_A if entry.parent.name == "sources" else _SHA_B):
        assert read_pins("bbsetup", workspace=tmp_path) == {"poky": _SHA_A}


def test_mutation_gap_directory_without_git_is_not_probed(tmp_path: Path) -> None:
    (tmp_path / "sources" / "plain").mkdir(parents=True)

    # A probe inside a plain directory would answer for an enclosing repository.
    with patch("bakar.pin_state._git_head", return_value=_SHA_A):
        assert read_pins("bbsetup", workspace=tmp_path) == {}


def test_mutation_gap_unreadable_root_is_skipped(tmp_path: Path) -> None:
    _checkout(tmp_path / "sources" / "hidden")
    _checkout(tmp_path / "layers" / "poky")
    real_iterdir = Path.iterdir

    def iterdir(self: Path):
        if self == tmp_path / "sources":
            raise PermissionError(13, "Permission denied", str(self))
        return real_iterdir(self)

    with patch.object(Path, "iterdir", iterdir), patch("bakar.pin_state._git_head", return_value=_SHA_A):
        assert read_pins("bbsetup", workspace=tmp_path) == {"poky": _SHA_A}


def test_mutation_gap_only_the_first_path_component_is_stripped() -> None:
    assert pin_state._strip_path_prefix("sources/vendor/meta-x") == "vendor/meta-x"
