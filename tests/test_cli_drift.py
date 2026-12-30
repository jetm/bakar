"""End-to-end CliRunner tests for ``bakar drift``.

These tests use temporary git repos and manifest XMLs to exercise the drift
detection logic without touching real workspace state. All git and subprocess
calls go through actual git binaries when creating the fake checkouts.
"""

from __future__ import annotations

import json
import os
import subprocess
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from bakar.cli import app

if TYPE_CHECKING:
    from pathlib import Path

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


def _make_git_repo(path: Path) -> None:
    """Create a minimal git repo whose HEAD resolves to a real SHA.

    Uses ``git init`` and ``git commit`` so ``git rev-parse HEAD`` returns a
    real 40-hex SHA.
    """
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(path)], capture_output=True, check=True, env=env)
    subprocess.run(
        ["git", "-C", str(path), "config", "user.email", "test@test.com"],
        capture_output=True,
        check=True,
        env=env,
    )
    subprocess.run(
        ["git", "-C", str(path), "config", "user.name", "Test"],
        capture_output=True,
        check=True,
        env=env,
    )
    (path / "README").write_text("x")
    subprocess.run(["git", "-C", str(path), "add", "README"], capture_output=True, check=True, env=env)
    subprocess.run(
        ["git", "-C", str(path), "commit", "-m", "init"],
        capture_output=True,
        check=True,
        env=env,
    )


def _git_head(path: Path) -> str:
    """Return the HEAD SHA of a repo."""
    out = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


@pytest.fixture
def kas_yaml(tmp_path: Path) -> Path:
    """Write a minimal kas YAML and return its path."""
    path = tmp_path / "machine.yml"
    path.write_text("header:\n  version: 14\nmachine: qemux86-64\n")
    return path


# ---------------------------------------------------------------------------
# bbsetup family (BYO via kas YAML + lockfile)
# ---------------------------------------------------------------------------


def test_drift_no_sources_reports_clean(runner: CliRunner, tmp_path: Path, kas_yaml: Path) -> None:
    """When the workspace has no source repos, the command exits 0 with a clean message."""
    with patch("bakar.commands.drift.discover_source_repos", return_value=[]):
        result = runner.invoke(app, ["drift", str(kas_yaml), "-w", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "All sources are on their pinned revision" in result.output


def test_drift_clean_source_excluded_by_default(runner: CliRunner, tmp_path: Path, kas_yaml: Path) -> None:
    """A source at its pinned SHA is not listed without --all."""
    sources_dir = tmp_path / "sources"
    _make_git_repo(sources_dir / "poky")
    actual_sha = _git_head(sources_dir / "poky")

    # Write a lockfile that pins to the same SHA as actual HEAD
    lock = tmp_path / "kas.lock"
    lock.write_text(json.dumps({"repos": {"poky": {"commit": actual_sha}}}))

    result = runner.invoke(app, ["drift", str(kas_yaml), "-w", str(tmp_path)])

    assert result.exit_code == 0, result.output
    # "poky" should not appear because it's not drifted
    assert "DRIFTED" not in result.output


def test_drift_drifted_source_listed(runner: CliRunner, tmp_path: Path, kas_yaml: Path) -> None:
    """A source whose HEAD differs from its lockfile pin is reported as DRIFTED."""
    sources_dir = tmp_path / "sources"
    _make_git_repo(sources_dir / "poky")
    actual_sha = _git_head(sources_dir / "poky")

    # Pin to a DIFFERENT sha to force drift
    pinned_sha = "c" * 40
    lock = tmp_path / "kas.lock"
    lock.write_text(json.dumps({"repos": {"poky": {"commit": pinned_sha}}}))

    result = runner.invoke(app, ["drift", str(kas_yaml), "-w", str(tmp_path)])

    assert result.exit_code == 1, result.output
    assert "poky" in result.output
    assert "DRIFTED" in result.output
    assert actual_sha[:8] in result.output
    assert pinned_sha[:8] in result.output


def test_drift_all_flag_shows_clean_sources(runner: CliRunner, tmp_path: Path, kas_yaml: Path) -> None:
    """--all includes clean (non-drifted) sources in the output."""
    sources_dir = tmp_path / "sources"
    _make_git_repo(sources_dir / "poky")
    actual_sha = _git_head(sources_dir / "poky")

    lock = tmp_path / "kas.lock"
    lock.write_text(json.dumps({"repos": {"poky": {"commit": actual_sha}}}))

    result = runner.invoke(app, ["drift", str(kas_yaml), "-w", str(tmp_path), "--all"])

    assert result.exit_code == 0, result.output
    assert "poky" in result.output
    assert "clean" in result.output


def test_drift_json_output_parseable(runner: CliRunner, tmp_path: Path, kas_yaml: Path) -> None:
    """--json emits a JSON array parseable by json.loads."""
    sources_dir = tmp_path / "sources"
    _make_git_repo(sources_dir / "poky")
    actual_sha = _git_head(sources_dir / "poky")
    pinned_sha = "d" * 40

    lock = tmp_path / "kas.lock"
    lock.write_text(json.dumps({"repos": {"poky": {"commit": pinned_sha}}}))

    result = runner.invoke(app, ["drift", str(kas_yaml), "-w", str(tmp_path), "--json"])

    assert result.exit_code == 1, result.output
    assert result.stderr.strip() == ""
    parsed = json.loads(result.stdout)
    assert isinstance(parsed, list)
    assert len(parsed) == 1
    entry = parsed[0]
    assert entry["source"] == "poky"
    assert entry["pinned"] == pinned_sha
    assert entry["actual"] == actual_sha
    assert "distance" in entry


def test_drift_json_keys_present(runner: CliRunner, tmp_path: Path, kas_yaml: Path) -> None:
    """JSON output objects contain pinned, actual, and distance keys."""
    sources_dir = tmp_path / "sources"
    _make_git_repo(sources_dir / "meta-foo")
    pinned_sha = "e" * 40

    lock = tmp_path / "kas.lock"
    lock.write_text(json.dumps({"repos": {"meta-foo": {"commit": pinned_sha}}}))

    result = runner.invoke(
        app,
        ["drift", str(kas_yaml), "-w", str(tmp_path), "--json"],
    )

    assert result.stderr.strip() == ""
    parsed = json.loads(result.stdout)
    assert parsed, "Expected at least one entry"
    for obj in parsed:
        assert "pinned" in obj
        assert "actual" in obj
        assert "distance" in obj


def test_drift_json_payload_on_stdout(runner: CliRunner, tmp_path: Path, kas_yaml: Path) -> None:
    """The JSON document goes to stdout unwrapped, even with a path far wider than a terminal."""
    long_name = "meta-" + "x" * 200
    sources_dir = tmp_path / "sources"
    _make_git_repo(sources_dir / long_name)
    pinned_sha = "f" * 40

    lock = tmp_path / "kas.lock"
    lock.write_text(json.dumps({"repos": {long_name: {"commit": pinned_sha}}}))

    result = runner.invoke(app, ["drift", str(kas_yaml), "-w", str(tmp_path), "--json"])

    assert result.exit_code == 1, result.output
    assert result.stderr.strip() == ""
    parsed = json.loads(result.stdout)
    assert [e["source"] for e in parsed] == [long_name]
    assert long_name in result.stdout


def test_drift_markdown_format(runner: CliRunner, tmp_path: Path, kas_yaml: Path) -> None:
    """--format md emits a markdown table."""
    sources_dir = tmp_path / "sources"
    _make_git_repo(sources_dir / "poky")
    pinned_sha = "f" * 40

    lock = tmp_path / "kas.lock"
    lock.write_text(json.dumps({"repos": {"poky": {"commit": pinned_sha}}}))

    result = runner.invoke(
        app,
        ["drift", str(kas_yaml), "-w", str(tmp_path), "--format", "md"],
    )

    assert result.exit_code == 1, result.output
    assert "|" in result.output
    assert "Source" in result.output
    assert "Pinned" in result.output


# ---------------------------------------------------------------------------
# NXP family (manifest-based pins)
# ---------------------------------------------------------------------------


def test_drift_nxp_missing_manifest_exits_2(runner: CliRunner, tmp_path: Path) -> None:
    """NXP family: when the manifest XML is absent, exit code is 2 with a message."""
    ws = tmp_path
    nxp_dir = ws / "nxp"
    nxp_dir.mkdir()

    result = runner.invoke(
        app,
        ["drift", "-f", "imx-6.6.52-2.2.2.xml", "-w", str(ws)],
    )

    assert result.exit_code == 2, result.output
    # Should mention the missing input
    assert "Manifest not found" in result.output


def test_drift_nxp_reads_manifest_pins(runner: CliRunner, tmp_path: Path) -> None:
    """NXP family: pins are read from the manifest XML, not a lockfile."""
    ws = tmp_path
    nxp_dir = ws / "nxp"
    manifests_dir = nxp_dir / ".repo" / "manifests"
    manifests_dir.mkdir(parents=True)

    # Write a manifest with a valid NXP filename pattern
    manifest_name = "imx-6.6.52-2.2.2.xml"
    manifest = manifests_dir / manifest_name
    pinned_sha = "a" * 40
    _write_manifest(manifest, [("sources/poky", pinned_sha)])

    # Create a real git repo for the source
    sources_dir = nxp_dir / "sources"
    _make_git_repo(sources_dir / "poky")
    actual_sha = _git_head(sources_dir / "poky")

    # The source HEAD differs from the pinned sha -> drift reported
    result = runner.invoke(
        app,
        ["drift", "-f", manifest_name, "-w", str(ws)],
    )

    # Whether drifted or clean, the command should succeed (not exit 2)
    assert result.exit_code in (0, 1), result.output
    if actual_sha != pinned_sha:
        assert "poky" in result.output


# ---------------------------------------------------------------------------
# Qualcomm family (pins from the manifest `repo manifest` resolves)
# ---------------------------------------------------------------------------

_QCOM_MANIFEST = "qcom-6.6.119-QLI.1.8-Ver.1.1.xml"


def _qcom_workspace(ws: Path, *, active: str = _QCOM_MANIFEST) -> tuple[Path, str]:
    """A synced Qualcomm workspace whose manifest only includes another; return the clone and its HEAD."""
    repo_dir = ws / "qcom" / ".repo"
    (repo_dir / "manifests").mkdir(parents=True)
    (repo_dir / "manifest.xml").write_text(f'<manifest><include name="{active}"/></manifest>\n')
    (repo_dir / "manifests" / _QCOM_MANIFEST).write_text('<manifest><include name="base.xml"/></manifest>\n')
    clone = ws / "qcom" / "layers" / "meta-qcom"
    _make_git_repo(clone)
    return clone, _git_head(clone)


def _fake_repo(
    monkeypatch: pytest.MonkeyPatch, stdout: str = "", *, returncode: int = 0, stderr: str = ""
) -> list[tuple[list[str], dict[str, Any]]]:
    """Answer ``repo`` calls with ``stdout``, leave ``git`` real, and return the recorded calls."""
    calls: list[tuple[list[str], dict[str, Any]]] = []
    real_run = subprocess.run

    def _run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[0] != "repo":
            return real_run(argv, **kwargs)
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

    monkeypatch.setattr(subprocess, "run", _run)
    return calls


def _resolved_manifest(*projects: str, default: str = '<default remote="o" revision="main"/>') -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<manifest><remote name="o" fetch="https://git.example.com"/>'
        f"{default}{''.join(projects)}</manifest>\n"
    )


def test_drift_qcom_clone_off_its_included_pin_exits_1(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, head = _qcom_workspace(tmp_path)
    pin = "a" * 40
    calls = _fake_repo(
        monkeypatch, _resolved_manifest(f'<project name="q/meta-qcom" path="layers/meta-qcom" revision="{pin}"/>')
    )

    result = runner.invoke(app, ["drift", "-f", _QCOM_MANIFEST, "-w", str(tmp_path), "--json"])

    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout) == [{"source": "meta-qcom", "pinned": pin, "actual": head, "distance": None}]
    [(argv, kwargs)] = calls
    # -r would pin every project to its current HEAD, so nothing could ever drift.
    assert argv == ["repo", "manifest", "-o", "-"]
    assert kwargs["cwd"] == tmp_path / "qcom"
    # repo appends to .repo/TRACE_FILE on every command unless told not to.
    assert kwargs["env"]["REPO_TRACE"] == "0"


@pytest.mark.parametrize(
    ("project", "default"),
    [
        ('<project name="q/meta-qcom" path="layers/meta-qcom" revision="{sha}"/>', '<default remote="o"/>'),
        # repo leaves out a path equal to the name and a revision equal to the default's.
        ('<project name="layers/meta-qcom"/>', '<default remote="o" revision="{sha}"/>'),
        (
            '<remote name="p" fetch="x" revision="{sha}"/><project name="layers/meta-qcom" remote="p"/>',
            '<default remote="o" revision="main"/>',
        ),
    ],
)
def test_drift_qcom_clone_at_its_pin_is_clean(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project: str, default: str
) -> None:
    _, head = _qcom_workspace(tmp_path)
    _fake_repo(monkeypatch, _resolved_manifest(project.format(sha=head), default=default.format(sha=head)))

    result = runner.invoke(app, ["drift", "-f", _QCOM_MANIFEST, "-w", str(tmp_path), "--all", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == [{"source": "meta-qcom", "pinned": head, "actual": head, "distance": None}]


def test_drift_qcom_reads_the_named_manifest_when_another_is_active(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, head = _qcom_workspace(tmp_path, active="qcom-other.xml")
    calls = _fake_repo(monkeypatch, _resolved_manifest(f'<project name="layers/meta-qcom" revision="{head}"/>'))

    result = runner.invoke(app, ["drift", "-f", _QCOM_MANIFEST, "-w", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert [argv for argv, _ in calls] == [["repo", "manifest", "-o", "-", "-m", _QCOM_MANIFEST]]


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ({"stdout": _resolved_manifest('<project name="layers/meta-qcom"/>')}, "pins no project to a commit"),
        (
            {"returncode": 1, "stderr": "noise\nfatal: https://u:hunter2@h/x \x1b[31mbroken\n"},
            "fatal: https://***@h/x broken",
        ),
        ({"stdout": "<manifest>"}, "cannot read the output of repo manifest"),
    ],
)
def test_drift_qcom_without_a_commit_pin_exits_2(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any], message: str
) -> None:
    _qcom_workspace(tmp_path)
    _fake_repo(monkeypatch, **answer)
    result = runner.invoke(app, ["drift", "-f", _QCOM_MANIFEST, "-w", str(tmp_path)], env={"COLUMNS": "400"})

    assert result.exit_code == 2, result.output
    assert message in result.output
    assert "hunter2" not in result.output


def test_drift_qcom_without_a_repo_client_exits_2(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``repo`` walks up to an outer client when the workspace has none, so it must not be run."""
    (tmp_path / "qcom").mkdir()
    calls = _fake_repo(monkeypatch)

    result = runner.invoke(app, ["drift", "-f", _QCOM_MANIFEST, "-w", str(tmp_path)], env={"COLUMNS": "400"})

    assert result.exit_code == 2, result.output
    assert "bakar sync" in result.output
    assert calls == []


def test_drift_qcom_without_the_repo_tool_exits_2(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _qcom_workspace(tmp_path)

    def _missing(argv: list[str], **kwargs: Any) -> None:
        raise FileNotFoundError(2, "No such file or directory", argv[0])

    monkeypatch.setattr(subprocess, "run", _missing)
    result = runner.invoke(app, ["drift", "-f", _QCOM_MANIFEST, "-w", str(tmp_path)], env={"COLUMNS": "400"})

    assert result.exit_code == 2, result.output
    assert "cannot run repo manifest" in result.output


# ---------------------------------------------------------------------------
# Exit code semantics
# ---------------------------------------------------------------------------


def test_drift_exits_0_when_no_drift(runner: CliRunner, tmp_path: Path, kas_yaml: Path) -> None:
    """Exit code is 0 when all sources match their pinned SHA."""
    with patch("bakar.commands.drift.discover_source_repos", return_value=[]):
        result = runner.invoke(app, ["drift", str(kas_yaml), "-w", str(tmp_path)])

    assert result.exit_code == 0


def test_drift_exits_nonzero_when_drift_detected(runner: CliRunner, tmp_path: Path, kas_yaml: Path) -> None:
    """Exit code is non-zero when at least one source has drifted."""
    sources_dir = tmp_path / "sources"
    _make_git_repo(sources_dir / "poky")

    pinned_sha = "0" * 40
    lock = tmp_path / "kas.lock"
    lock.write_text(json.dumps({"repos": {"poky": {"commit": pinned_sha}}}))

    result = runner.invoke(app, ["drift", str(kas_yaml), "-w", str(tmp_path)])

    assert result.exit_code != 0, result.output


def test_drift_all_exits_1_when_a_source_drifted(runner: CliRunner, tmp_path: Path, kas_yaml: Path) -> None:
    """--all lists clean sources too, but a drifted one still makes the exit status 1."""
    _make_git_repo(tmp_path / "sources" / "poky")
    _make_git_repo(tmp_path / "sources" / "meta-oe")
    clean_sha = _git_head(tmp_path / "sources" / "meta-oe")
    (tmp_path / "kas.lock").write_text(
        json.dumps({"repos": {"poky": {"commit": "0" * 40}, "meta-oe": {"commit": clean_sha}}})
    )

    result = runner.invoke(app, ["drift", str(kas_yaml), "-w", str(tmp_path), "--all"])

    assert result.exit_code == 1, result.output
    assert "meta-oe" in result.output
    assert "DRIFTED" in result.output


def test_drift_all_exits_0_when_every_source_is_clean(runner: CliRunner, tmp_path: Path, kas_yaml: Path) -> None:
    _make_git_repo(tmp_path / "sources" / "poky")
    sha = _git_head(tmp_path / "sources" / "poky")
    (tmp_path / "kas.lock").write_text(json.dumps({"repos": {"poky": {"commit": sha}}}))

    result = runner.invoke(app, ["drift", str(kas_yaml), "-w", str(tmp_path), "--all"])

    assert result.exit_code == 0, result.output
    assert "clean" in result.output


def test_drift_help_states_the_exit_status_and_lockfile() -> None:
    import typer.main

    command = typer.main.get_command(app)
    help_text = " ".join(command.commands["drift"].help.split())  # ty: ignore[missing-attribute]

    assert "Exits 1" in help_text
    assert "kas lock" in help_text
    assert "or when --all is used" not in help_text


# ---------------------------------------------------------------------------
# lockfile written by `kas lock`
# ---------------------------------------------------------------------------


def _yaml_lock(sha: str) -> str:
    return f"header:\n  version: 14\noverrides:\n  repos:\n    poky:\n      commit: {sha}\n"


def test_drift_reads_the_lockfile_named_after_the_yaml(runner: CliRunner, tmp_path: Path, kas_yaml: Path) -> None:
    _make_git_repo(tmp_path / "sources" / "poky")
    actual_sha = _git_head(tmp_path / "sources" / "poky")
    pinned_sha = "c" * 40
    (tmp_path / "machine.lock.yml").write_text(_yaml_lock(pinned_sha))

    result = runner.invoke(app, ["drift", str(kas_yaml), "-w", str(tmp_path)])

    assert result.exit_code == 1, result.output
    assert "DRIFTED" in result.output
    assert actual_sha[:8] in result.output
    assert pinned_sha[:8] in result.output


def test_drift_prefers_the_lockfile_named_after_the_yaml(runner: CliRunner, tmp_path: Path, kas_yaml: Path) -> None:
    _make_git_repo(tmp_path / "sources" / "poky")
    (tmp_path / "machine.lock.yml").write_text(_yaml_lock(_git_head(tmp_path / "sources" / "poky")))
    (tmp_path / "kas.lock").write_text(json.dumps({"repos": {"poky": {"commit": "d" * 40}}}))

    result = runner.invoke(app, ["drift", str(kas_yaml), "-w", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "DRIFTED" not in result.output


def test_drift_still_reads_a_legacy_kas_lock(runner: CliRunner, tmp_path: Path, kas_yaml: Path) -> None:
    _make_git_repo(tmp_path / "sources" / "poky")
    (tmp_path / "kas.lock").write_text(json.dumps({"repos": {"poky": {"commit": "d" * 40}}}))

    result = runner.invoke(app, ["drift", str(kas_yaml), "-w", str(tmp_path)])

    assert result.exit_code == 1, result.output


def test_locate_lockfile_finds_the_bbsetup_generated_yaml_lockfile(tmp_path: Path) -> None:
    from bakar.commands.drift import _locate_lockfile

    lock = tmp_path / "kas-bbsetup.lock.yml"
    lock.write_text(_yaml_lock("a" * 40))

    assert _locate_lockfile(tmp_path, tmp_path / "kas-bbsetup.yml") == lock


def test_drift_unreadable_named_lockfile_exits_2(runner: CliRunner, tmp_path: Path, kas_yaml: Path) -> None:
    (tmp_path / "machine.lock.yml").write_text("overrides: [\n")

    result = runner.invoke(app, ["drift", str(kas_yaml), "-w", str(tmp_path)])

    assert result.exit_code == 2, result.output
    assert "machine.lock.yml" in result.output


# ---------------------------------------------------------------------------
# meta-avocado kas files (pins from the merged kas configuration)
# ---------------------------------------------------------------------------


def _meta_avocado_kas(tmp_path: Path) -> Path:
    kas_dir = tmp_path / "meta-avocado" / "kas" / "machine"
    kas_dir.mkdir(parents=True)
    path = kas_dir / "qemux86-64.yml"
    path.write_text("header:\n  version: 14\nmachine: qemux86-64\n")
    return path


def _patch_merged(repos: dict) -> Any:
    return patch("bakar.commands.drift.kas_pins.read_merged_config", return_value={"repos": repos})


def test_drift_meta_avocado_reports_off_pin_clone(runner: CliRunner, tmp_path: Path) -> None:
    """A clone whose HEAD is not the merged-config pin is DRIFTED with a known distance."""
    ws = tmp_path / "ws"
    _make_git_repo(ws / "oe-core")
    first = _git_head(ws / "oe-core")
    (ws / "oe-core" / "README").write_text("y")
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
    subprocess.run(
        ["git", "-C", str(ws / "oe-core"), "commit", "-qam", "second"], capture_output=True, check=True, env=env
    )
    head = _git_head(ws / "oe-core")
    kas = _meta_avocado_kas(tmp_path)

    with _patch_merged({"oe-core": {"url": "https://example.invalid/oe", "commit": first}}):
        result = runner.invoke(app, ["drift", str(kas), "-w", str(ws), "--json"])

    assert result.exit_code == 1, result.output
    parsed = json.loads(result.stdout)
    assert parsed == [
        {"source": "oe-core", "pinned": first, "actual": head, "distance": 1, "drifted": True, "missing": False}
    ]


def test_drift_meta_avocado_reports_missing_clone(runner: CliRunner, tmp_path: Path) -> None:
    """A pinned repository with no clone is missing and counts as drift."""
    ws = tmp_path / "ws"
    ws.mkdir()
    kas = _meta_avocado_kas(tmp_path)

    with _patch_merged({"oe-core": {"url": "https://example.invalid/oe", "commit": "a" * 40}}):
        result = runner.invoke(app, ["drift", str(kas), "-w", str(ws)])
        as_json = runner.invoke(app, ["drift", str(kas), "-w", str(ws), "--json"])

    assert result.exit_code == 1, result.output
    assert "missing" in result.output
    assert "DRIFTED" in result.output
    entry = json.loads(as_json.stdout)[0]
    assert entry["missing"] is True
    assert entry["actual"] is None
    assert entry["drifted"] is True


def test_drift_meta_avocado_unknown_distance_when_pin_absent(runner: CliRunner, tmp_path: Path) -> None:
    """A drifted clone lacking the pinned commit reports distance None, never zero."""
    ws = tmp_path / "ws"
    _make_git_repo(ws / "oe-core")
    kas = _meta_avocado_kas(tmp_path)

    with _patch_merged({"oe-core": {"url": "https://example.invalid/oe", "commit": "b" * 40}}):
        result = runner.invoke(app, ["drift", str(kas), "-w", str(ws), "--json"])

    assert result.exit_code == 1, result.output
    entry = json.loads(result.stdout)[0]
    assert entry["drifted"] is True
    assert entry["missing"] is False
    assert entry["distance"] is None


def test_drift_meta_avocado_counts_a_clone_behind_its_pin_negative(runner: CliRunner, tmp_path: Path) -> None:
    """A clone that is an ancestor of its pin is behind by N, not unknown."""
    ws = tmp_path / "ws"
    _make_git_repo(ws / "oe-core")
    behind_head = _git_head(ws / "oe-core")
    (ws / "oe-core" / "README").write_text("y")
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
    subprocess.run(
        ["git", "-C", str(ws / "oe-core"), "commit", "-qam", "second"], capture_output=True, check=True, env=env
    )
    pin = _git_head(ws / "oe-core")
    subprocess.run(
        ["git", "-C", str(ws / "oe-core"), "checkout", "-q", "--detach", behind_head],
        capture_output=True,
        check=True,
        env=env,
    )
    kas = _meta_avocado_kas(tmp_path)

    with _patch_merged({"oe-core": {"url": "https://example.invalid/oe", "commit": pin}}):
        as_json = runner.invoke(app, ["drift", str(kas), "-w", str(ws), "--json"])
        as_text = runner.invoke(app, ["drift", str(kas), "-w", str(ws)])

    assert json.loads(as_json.stdout)[0]["distance"] == -1
    assert "-1" in as_text.output


def test_drift_meta_avocado_flags_a_dirty_bitbake_at_its_pin(runner: CliRunner, tmp_path: Path) -> None:
    """The build refuses a dirty bitbake even at its pin, so drift reports it instead of 'clean'."""
    ws = tmp_path / "ws"
    _make_git_repo(ws / "bitbake")
    pin = _git_head(ws / "bitbake")
    (ws / "bitbake" / "README").write_text("local edit")
    kas = _meta_avocado_kas(tmp_path)

    with _patch_merged({"bitbake": {"url": "https://example.invalid/bb", "commit": pin}}):
        result = runner.invoke(app, ["drift", str(kas), "-w", str(ws), "--json"])

    assert result.exit_code == 1, result.output
    entry = json.loads(result.stdout)[0]
    assert entry["drifted"] is True
    assert entry["pinned"] == pin
    assert entry["actual"] == pin
    assert entry["distance"] == 0


def test_drift_meta_avocado_flags_an_entry_without_a_pin(runner: CliRunner, tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _make_git_repo(ws / "meta-x")
    kas = _meta_avocado_kas(tmp_path)

    with _patch_merged({"meta-x": {"url": "https://example.invalid/x"}}):
        result = runner.invoke(app, ["drift", str(kas), "-w", str(ws), "--json"])

    assert result.exit_code == 1, result.output
    entry = json.loads(result.stdout)[0]
    assert entry["drifted"] is True
    assert entry["pinned"] is None


def _frozen_bitbake_and_dirty_core(ws: Path) -> dict:
    """A clean bitbake at its pin and an openembedded-core at its pin with a local edit."""
    _make_git_repo(ws / "bitbake")
    _make_git_repo(ws / "openembedded-core")
    (ws / "openembedded-core" / "README").write_text("local edit")
    return {
        "bitbake": {"url": "https://example.invalid/bb", "commit": _git_head(ws / "bitbake")},
        "openembedded-core": {"url": "https://example.invalid/oe", "commit": _git_head(ws / "openembedded-core")},
    }


def test_drift_meta_avocado_pairs_core_with_bitbake(runner: CliRunner, tmp_path: Path) -> None:
    """A host build pairs a dirty openembedded-core with bitbake, so core is not reported as drifted."""
    ws = tmp_path / "ws"
    repos = _frozen_bitbake_and_dirty_core(ws)
    kas = _meta_avocado_kas(tmp_path)

    with _patch_merged(repos):
        result = runner.invoke(app, ["drift", str(kas), "-w", str(ws), "--json", "--all"])

    by_name = {e["source"]: e for e in json.loads(result.stdout)}
    assert by_name["openembedded-core"]["drifted"] is False
    assert by_name["bitbake"]["drifted"] is False
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("fmt", ["text", "md"])
def test_drift_meta_avocado_prints_names_without_markup_or_control_characters(
    runner: CliRunner, tmp_path: Path, fmt: str
) -> None:
    """A kas key is printed literally: Rich markup is not parsed and control characters become '?'."""
    ws = tmp_path / "ws"
    ws.mkdir()
    kas = _meta_avocado_kas(tmp_path)
    repos = {
        "meta-x[/]": {"url": "https://example.invalid/x"},
        "meta-\x1b[2Ky": {"url": "https://example.invalid/y", "commit": "\x1b[1A" + "a" * 36},
    }

    with _patch_merged(repos):
        result = runner.invoke(app, ["drift", str(kas), "-w", str(ws), "--format", fmt])

    assert result.exit_code == 1, (result.output, result.exception)
    assert "meta-x[/]" in result.output
    assert "meta-?[2Ky" in result.output
    assert "?[1Aaaaa" in result.output
    assert "\x1b" not in result.output


def test_drift_ti_missing_config_advice(runner: CliRunner, tmp_path: Path) -> None:
    name = "arago-scarthgap-config.txt"

    result = runner.invoke(app, ["drift", "-f", name, "-w", str(tmp_path)], env={"COLUMNS": "400"})

    assert result.exit_code == 2, result.output
    assert str(tmp_path / "ti" / "oe-layertool" / "configs" / "variscite" / name) in result.output
    # The config comes with the oe-layertool clone, which `bakar sync` does not make.
    assert "bakar sync" not in result.output
    assert "oe-layertool branch" in result.output
    assert "master_var01" in result.output
