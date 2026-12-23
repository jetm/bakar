"""Tests for the ``bakar clean-cache`` command.

Hermetic tests for the sstate-prune and ccache-evict paths. Each sstate test
sets up a synthetic ``sstate-cache`` directory under ``tmp_path`` with files
aged via ``os.utime``; SSTATE_DIR is resolved through ``monkeypatch.setenv`` so
no real config or env is read. sstate-focused tests pass ``--no-ccache`` to keep
them isolated from the ccache path; ccache tests pass ``--no-sstate`` and mock
``subprocess.run``/``shutil.which`` so no real ccache binary is invoked.

The age threshold flag is ``--older-than N`` (default 30 days). Dry-run is opt-in
via ``--dry-run``. Without ``--yes`` and without ``--dry-run`` the command
prompts via ``typer.confirm``; deletion-path tests pass ``--yes``.

``_atime_tracked`` reads ``/proc/mounts``; it is patched to a deterministic
value so tests do not depend on the host's mount options.
"""

from __future__ import annotations

import os
import subprocess
import time
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from bakar.cli import app
from bakar.user_config import UserConfig

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


runner = CliRunner()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _age_file(path: Path, days_old: float) -> None:
    """Backdate *path* atime and mtime by *days_old* days."""
    ts = time.time() - days_old * 86400
    os.utime(path, (ts, ts))


def _make_sstate(
    root: Path,
    old_files: int = 3,
    new_files: int = 2,
    old_days: float = 60.0,
) -> tuple[list[Path], list[Path]]:
    """Create a synthetic sstate-cache tree.

    Returns ``(old_paths, new_paths)``. Old files are backdated *old_days*
    days; new files keep their current atime/mtime (just-created).
    """
    root.mkdir(parents=True, exist_ok=True)
    bucket = root / "sstate" / "ab"
    bucket.mkdir(parents=True, exist_ok=True)
    old_paths: list[Path] = []
    new_paths: list[Path] = []
    for i in range(old_files):
        p = bucket / f"old_{i}.tar.zst"
        p.write_bytes(b"old payload " + str(i).encode())
        _age_file(p, old_days)
        old_paths.append(p)
    for i in range(new_files):
        p = bucket / f"new_{i}.tar.zst"
        p.write_bytes(b"new payload " + str(i).encode())
        new_paths.append(p)
    return old_paths, new_paths


@pytest.fixture
def sstate_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An sstate-cache directory pointed at by the ``SSTATE_DIR`` env var.

    Patches ``_atime_tracked`` to True so tests don't depend on the host's
    mount options - the file ages set via ``os.utime`` then drive the
    delete decision deterministically.
    """
    d = tmp_path / "sstate-cache"
    d.mkdir()
    monkeypatch.setenv("SSTATE_DIR", str(d))
    monkeypatch.setattr("bakar.commands._cache_prune._atime_tracked", lambda _p: True)
    return d


# ---------------------------------------------------------------------------
# sstate happy paths: dry-run vs --yes
# ---------------------------------------------------------------------------


def test_dry_run_lists_candidates_and_deletes_nothing(sstate_dir: Path) -> None:
    """``--dry-run`` reports prune candidates without mutating the tree."""
    old, new = _make_sstate(sstate_dir, old_files=3, new_files=2, old_days=60.0)

    result = runner.invoke(app, ["clean-cache", "--no-ccache", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "Dry run" in result.output, result.output
    assert "3" in result.output  # file count surfaced
    for p in old + new:
        assert p.exists(), f"{p} was deleted on a dry-run"


def test_default_without_yes_or_dry_run_does_not_delete(sstate_dir: Path) -> None:
    """No ``--yes`` and no ``--dry-run``: the prompt aborts and nothing is deleted."""
    old, new = _make_sstate(sstate_dir, old_files=3, new_files=2, old_days=60.0)

    result = runner.invoke(app, ["clean-cache", "--no-ccache"])

    assert result.exit_code in (0, 1), result.output
    for p in old + new:
        assert p.exists(), f"{p} was deleted without --yes confirmation"


def test_yes_deletes_old_files_keeps_new(sstate_dir: Path) -> None:
    """``--yes`` deletes files older than 30 days, keeps newer ones."""
    old, new = _make_sstate(sstate_dir, old_files=3, new_files=2, old_days=60.0)

    result = runner.invoke(app, ["clean-cache", "--no-ccache", "--yes"])

    assert result.exit_code == 0, result.output
    assert "deleted" in result.output, result.output
    for p in old:
        assert not p.exists(), f"{p} should have been deleted (60 days old, threshold 30)"
    for p in new:
        assert p.exists(), f"{p} should have been kept (newly created, threshold 30 days)"


# ---------------------------------------------------------------------------
# Threshold tuning: --older-than
# ---------------------------------------------------------------------------


def test_older_than_custom_threshold_keeps_borderline_files(sstate_dir: Path) -> None:
    """``--older-than 90`` keeps 60-day-old files; only >90-day-old ones go."""
    sixty_day, _ = _make_sstate(sstate_dir, old_files=3, new_files=0, old_days=60.0)
    bucket = sstate_dir / "sstate" / "ab"
    hundred_day = []
    for i in range(2):
        p = bucket / f"ancient_{i}.tar.zst"
        p.write_bytes(b"ancient payload " + str(i).encode())
        _age_file(p, 100.0)
        hundred_day.append(p)

    result = runner.invoke(app, ["clean-cache", "--no-ccache", "--older-than", "90", "--yes"])

    assert result.exit_code == 0, result.output
    for p in sixty_day:
        assert p.exists(), f"{p} (60d) should be kept under --older-than 90"
    for p in hundred_day:
        assert not p.exists(), f"{p} (100d) should be deleted under --older-than 90"


def test_older_than_only_old_files_present(sstate_dir: Path) -> None:
    """``--older-than 1`` with files just-aged 2 days deletes them; just-created stay."""
    old, new = _make_sstate(sstate_dir, old_files=2, new_files=2, old_days=2.0)

    result = runner.invoke(app, ["clean-cache", "--no-ccache", "--older-than", "1", "--yes"])

    assert result.exit_code == 0, result.output
    for p in old:
        assert not p.exists(), f"{p} (2d old) should be deleted under --older-than 1"
    for p in new:
        assert p.exists(), f"{p} (just-created) should be kept under --older-than 1"


# ---------------------------------------------------------------------------
# Empty / nothing-to-prune
# ---------------------------------------------------------------------------


def test_empty_sstate_dir_reports_nothing_to_remove(sstate_dir: Path) -> None:
    """An empty sstate-cache exits 0 with the 'Nothing to remove' message."""
    result = runner.invoke(app, ["clean-cache", "--no-ccache", "--yes"])

    assert result.exit_code == 0, result.output
    assert "Nothing to remove" in result.output, result.output


def test_all_new_files_nothing_to_prune(sstate_dir: Path) -> None:
    """Only fresh files present: exits 0 and reports nothing to remove."""
    _make_sstate(sstate_dir, old_files=0, new_files=3, old_days=60.0)

    result = runner.invoke(app, ["clean-cache", "--no-ccache", "--yes"])

    assert result.exit_code == 0, result.output
    assert "Nothing to remove" in result.output, result.output


# ---------------------------------------------------------------------------
# Error paths: SSTATE_DIR not set / missing
# ---------------------------------------------------------------------------


def test_no_sstate_dir_set_exits_2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """SSTATE_DIR unset (env + no user config), ccache off: exits 2 with a message."""
    monkeypatch.delenv("SSTATE_DIR", raising=False)
    # The app callback reloads _USER_CONFIG from the real ~/.config/bakar/config.toml
    # on every invoke, clobbering a direct _USER_CONFIG patch; patch the loader so the
    # resolved config has no sstate_dir regardless of the developer's real config.
    monkeypatch.setattr("bakar.commands._app._load_user_config_safe", UserConfig)

    result = runner.invoke(app, ["clean-cache", "--no-ccache"])

    assert result.exit_code == 2, result.output
    assert "SSTATE_DIR not set" in result.output, result.output
    assert "under [build] in" in result.output, result.output


def test_no_ccache_dir_message_keeps_build_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No workspace and no configured ccache dir: the message names the ``[build]`` table."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("bakar.commands._app._load_user_config_safe", UserConfig)
    monkeypatch.setattr("bakar.commands.clean_cache.shutil.which", lambda _n: "/usr/bin/ccache")

    result = runner.invoke(app, ["clean-cache", "--no-sstate"])

    assert "[build] ccache_shared / ccache_dir" in " ".join(result.output.split()), result.output


def test_sstate_dir_missing_exits_2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``--sstate-dir`` pointing at a non-existent path (ccache off) exits 2."""
    missing = tmp_path / "does-not-exist"
    monkeypatch.setenv("SSTATE_DIR", str(missing))

    result = runner.invoke(app, ["clean-cache", "--no-ccache"])

    assert result.exit_code == 2, result.output
    assert "does not exist" in result.output, result.output


def test_sstate_dir_cli_flag_overrides_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``--sstate-dir`` wins over ``SSTATE_DIR`` env var."""
    env_path = tmp_path / "env-sstate"
    env_path.mkdir()
    monkeypatch.setenv("SSTATE_DIR", str(env_path))
    monkeypatch.setattr("bakar.commands._cache_prune._atime_tracked", lambda _p: True)

    cli_path = tmp_path / "cli-sstate"
    cli_path.mkdir()

    result = runner.invoke(app, ["clean-cache", "--no-ccache", "--sstate-dir", str(cli_path), "--dry-run"])

    assert result.exit_code == 0, result.output
    flat = "".join(result.output.split())
    assert "".join(str(cli_path).split()) in flat
    assert "".join(str(env_path).split()) not in flat


# ---------------------------------------------------------------------------
# noatime fallback path
# ---------------------------------------------------------------------------


def test_noatime_mount_emits_warning_and_uses_mtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """On a noatime mount the handler prints a warning and falls back to mtime."""
    d = tmp_path / "sstate-cache"
    d.mkdir()
    monkeypatch.setenv("SSTATE_DIR", str(d))
    monkeypatch.setattr("bakar.commands._cache_prune._atime_tracked", lambda _p: False)

    old, new = _make_sstate(d, old_files=2, new_files=1, old_days=60.0)

    result = runner.invoke(app, ["clean-cache", "--no-ccache", "--yes"])

    assert result.exit_code == 0, result.output
    assert "noatime" in result.output, result.output
    assert "mtime" in result.output, result.output
    for p in old:
        assert not p.exists(), f"{p} should still be deleted (mtime-based)"
    for p in new:
        assert p.exists(), f"{p} should be kept (mtime newer than threshold)"


@pytest.mark.parametrize(
    ("atime_opt", "expected"),
    [
        ("noatime", False),
        ("relatime", False),
        ("strictatime", True),
    ],
)
def test_atime_tracked_by_mount_option(tmp_path: Path, atime_opt: str, expected: bool) -> None:
    """``_atime_tracked`` trusts atime only on strictatime mounts; relatime and
    noatime both fall back to mtime (relatime atime is clobbered by any full-tree
    read, so it is not a dependable last-read signal)."""
    from bakar.commands._cache_prune import _atime_tracked

    target = tmp_path / "build" / "sstate"
    target.mkdir(parents=True)

    fake_mounts = f"proc /proc proc rw,nosuid,nodev,noexec,relatime 0 0\ntmpfs {tmp_path} tmpfs rw,{atime_opt} 0 0\n"

    real_read_text = type(target).read_text

    def fake_read_text(self, *args, **kwargs):
        if str(self) == "/proc/mounts":
            return fake_mounts
        return real_read_text(self, *args, **kwargs)

    with patch("bakar.commands._cache_prune.Path.read_text", fake_read_text):
        assert _atime_tracked(target) is expected


def test_atime_tracked_prefers_last_listed_mount_at_tied_mountpoint(tmp_path: Path) -> None:
    """An autofs trap listed before the real nfs4 mount at the same mountpoint
    must not shadow it: ``/proc/mounts`` lists mounts in kernel-apply order, so
    the last-listed entry at a tied mountpoint is the one the kernel currently
    resolves the path through, per ``bakar.mounts._mount_entry_in``."""
    from bakar.commands._cache_prune import _atime_tracked

    target = tmp_path / "build" / "sstate"
    target.mkdir(parents=True)

    fake_mounts = f"auto.direct {tmp_path} autofs rw,relatime 0 0\nserver:/export {tmp_path} nfs4 rw,strictatime 0 0\n"

    real_read_text = type(target).read_text

    def fake_read_text(self, *args, **kwargs):
        if str(self) == "/proc/mounts":
            return fake_mounts
        return real_read_text(self, *args, **kwargs)

    with patch("bakar.commands._cache_prune.Path.read_text", fake_read_text):
        assert _atime_tracked(target) is True


def test_atime_tracked_returns_false_on_oserror(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``_atime_tracked`` defensively returns False when /proc/mounts is unreadable."""
    from bakar.commands._cache_prune import _atime_tracked

    target = tmp_path / "x"
    target.mkdir()

    def boom(self, *args, **kwargs):
        if str(self) == "/proc/mounts":
            raise OSError("no proc")
        return ""

    monkeypatch.setattr("bakar.commands._cache_prune.Path.read_text", boom)

    assert _atime_tracked(target) is False


# ---------------------------------------------------------------------------
# ccache path
# ---------------------------------------------------------------------------


def _fake_ccache_run(calls: list[list[str]]):
    """Return a subprocess.run stand-in that records calls and fakes ccache."""

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if "--print-stats" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="cache_size_kibibyte 1000\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    return fake_run


def test_ccache_only_evicts_via_ccache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``--no-sstate`` runs ``ccache --evict-older-than`` against --ccache-dir."""
    cc = tmp_path / "cc"
    cc.mkdir()
    calls: list[list[str]] = []
    monkeypatch.setattr("bakar.commands._cache_prune.subprocess.run", _fake_ccache_run(calls))
    monkeypatch.setattr("bakar.commands.clean_cache.shutil.which", lambda _n: "/usr/bin/ccache")

    result = runner.invoke(app, ["clean-cache", "--no-sstate", "--ccache-dir", str(cc), "--yes"])

    assert result.exit_code == 0, result.output
    assert any("--evict-older-than" in c for c in calls), calls
    assert any("30d" in c for c in calls), calls
    assert "evicted" in result.output, result.output


def test_ccache_custom_age_passed_through(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``--older-than 7`` becomes ``7d`` in the ccache eviction call."""
    cc = tmp_path / "cc"
    cc.mkdir()
    calls: list[list[str]] = []
    monkeypatch.setattr("bakar.commands._cache_prune.subprocess.run", _fake_ccache_run(calls))
    monkeypatch.setattr("bakar.commands.clean_cache.shutil.which", lambda _n: "/usr/bin/ccache")

    result = runner.invoke(app, ["clean-cache", "--no-sstate", "--ccache-dir", str(cc), "--older-than", "7", "--yes"])

    assert result.exit_code == 0, result.output
    assert any(c == ["ccache", "--evict-older-than", "7d"] for c in calls), calls


def test_ccache_dry_run_does_not_evict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``--dry-run`` reports but does not invoke eviction."""
    cc = tmp_path / "cc"
    cc.mkdir()
    calls: list[list[str]] = []
    monkeypatch.setattr("bakar.commands._cache_prune.subprocess.run", _fake_ccache_run(calls))
    monkeypatch.setattr("bakar.commands.clean_cache.shutil.which", lambda _n: "/usr/bin/ccache")

    result = runner.invoke(app, ["clean-cache", "--no-sstate", "--ccache-dir", str(cc), "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "Dry run" in result.output, result.output
    assert not any("--evict-older-than" in c for c in calls), calls


def test_ccache_binary_missing_skips(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ccache binary absent: ccache is skipped; with --no-sstate nothing is actionable -> exit 2."""
    cc = tmp_path / "cc"
    cc.mkdir()
    monkeypatch.setattr("bakar.commands.clean_cache.shutil.which", lambda _n: None)

    result = runner.invoke(app, ["clean-cache", "--no-sstate", "--ccache-dir", str(cc)])

    assert result.exit_code == 2, result.output
    assert "binary not on PATH" in result.output, result.output


def test_no_sstate_no_ccache_is_noop(tmp_path: Path) -> None:
    """Both caches disabled: a friendly no-op, no error."""
    result = runner.invoke(app, ["clean-cache", "--no-sstate", "--no-ccache"])

    assert "Nothing to do" in result.output, result.output


# ---------------------------------------------------------------------------
# Unsafe SSTATE_DIR and failure reporting
# ---------------------------------------------------------------------------


def _flat(text: str) -> str:
    """*text* without whitespace, so console wrapping cannot split a path."""
    return "".join(text.split())


def _stub_ccache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, evict: object = None) -> tuple[Path, list[list[str]]]:
    """A ccache dir below *tmp_path* and a recorder; *evict* is the eviction's result or exception."""
    cc = tmp_path / "cc"
    cc.mkdir()
    calls: list[list[str]] = []
    ok = _fake_ccache_run(calls)

    def fake_run(cmd, **kwargs):
        result = ok(cmd, **kwargs)
        if "--evict-older-than" not in cmd or evict is None:
            return result
        if isinstance(evict, BaseException):
            raise evict
        return evict

    monkeypatch.setattr("bakar.commands._cache_prune.subprocess.run", fake_run)
    monkeypatch.setattr("bakar.commands.clean_cache.shutil.which", lambda _n: "/usr/bin/ccache")
    return cc, calls


def _evicted(calls: list[list[str]]) -> bool:
    return any("--evict-older-than" in c for c in calls)


def test_prune_refuses_sstate_dir_naming_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """SSTATE_DIR=$HOME exits 2 naming the path; old files stay and ccache is not evicted."""
    home = tmp_path / "me"
    home.mkdir()
    old = home / "thesis.txt"
    old.write_text("keep")
    _age_file(old, 60.0)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SSTATE_DIR", str(home))
    cc, calls = _stub_ccache(tmp_path, monkeypatch)

    result = runner.invoke(app, ["clean-cache", "--yes", "--ccache-dir", str(cc)])

    assert result.exit_code == 2, result.output
    expected = f"refusing to prune: SSTATE_DIR {home} is the home directory; nothing was removed"
    assert _flat(expected) in _flat(result.output)
    assert old.read_text() == "keep"
    assert not _evicted(calls), calls


@pytest.mark.parametrize("mode", ["--yes", "--dry-run"])
@pytest.mark.parametrize(
    ("which", "reason"),
    [
        ("root", "the filesystem root"),
        ("home-link", "the home directory"),
        ("above-home", "an ancestor of the home directory"),
        ("workspace", "a workspace root"),
        ("above-workspace", "an ancestor of the workspace"),
    ],
)
def test_prune_refuses_unsafe_sstate_dir_before_any_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: str, reason: str, mode: str
) -> None:
    """Every unsafe directory is refused before the mount probe and the scan, dry run included."""
    home = tmp_path / "users" / "me"
    ws = tmp_path / "outer" / "ws"
    home.mkdir(parents=True)
    (ws / "nxp").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(ws)
    target = {
        "root": "/",
        "home-link": str(link),
        "above-home": str(home.parent),
        "workspace": str(ws),
        "above-workspace": str(ws.parent),
    }[which]
    touched: list[str] = []

    # Stubbed: a missing refusal must fail this test without walking or pruning "/".
    def fake_scan(*_a: object) -> tuple[list[Path], int]:
        touched.append("scan")
        return [], 0

    def fake_atime(_p: Path) -> bool:
        touched.append("atime")
        return True

    monkeypatch.setattr("bakar.commands._cache_prune._scan_stale_files", fake_scan)
    monkeypatch.setattr("bakar.commands._cache_prune._atime_tracked", fake_atime)

    result = runner.invoke(app, ["clean-cache", "--no-ccache", "--sstate-dir", target, mode])

    assert result.exit_code == 2, result.output
    assert _flat(reason) in _flat(result.output)
    assert touched == []


def test_prune_accepts_cache_nested_in_the_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A cache below the workspace and the home directory is an ordinary target."""
    ws = tmp_path / "ws"
    (ws / "nxp").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(ws)
    monkeypatch.setenv("SSTATE_DIR", str(ws / "sstate-cache"))
    monkeypatch.setattr("bakar.commands._cache_prune._atime_tracked", lambda _p: True)
    old, new = _make_sstate(ws / "sstate-cache")

    result = runner.invoke(app, ["clean-cache", "--no-ccache", "--yes"])

    assert result.exit_code == 0, result.output
    assert not any(p.exists() for p in old)
    assert all(p.exists() for p in new)


def test_prune_reports_staged_file_it_cannot_delete(
    sstate_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One of three staged files survives: two are counted, the staging dir is named, exit 1 after ccache."""
    bucket = sstate_dir / "ab"
    bucket.mkdir()
    for i in range(3):
        p = bucket / f"old_{i}.tar.zst"
        p.write_bytes(b"x" * 1024)
        _age_file(p, 60.0)
    cc, calls = _stub_ccache(tmp_path, monkeypatch)
    real_unlink = os.unlink

    def stubborn_unlink(path, *args, **kwargs):
        if os.path.basename(path) == "0":
            raise PermissionError(1, "Operation not permitted", str(path))
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr("bakar.commands._cache_prune.os.unlink", stubborn_unlink)
    result = runner.invoke(app, ["clean-cache", "--yes", "--ccache-dir", str(cc)])
    monkeypatch.undo()

    staging = sstate_dir / f".bakar-gc-{os.getpid()}"
    assert [p.name for p in staging.iterdir()] == ["0"]
    assert result.exit_code == 1, result.output
    assert "deleted 2 files (2.0 KiB freed)" in " ".join(result.output.split())
    assert _flat(f"could not delete 1 file(s), left in {staging}") in _flat(result.output)
    assert _evicted(calls), "ccache must still run after an sstate leftover"


def test_prune_reports_files_it_cannot_stage(sstate_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A stale file that cannot be renamed stays in place and is reported under the sstate dir."""
    old, _new = _make_sstate(sstate_dir, old_files=2, new_files=1)
    real_rename = os.rename

    def stubborn_rename(src, dst, **kwargs):
        if str(src) == str(old[0]):
            raise PermissionError(13, "Permission denied", str(src))
        real_rename(src, dst, **kwargs)

    monkeypatch.setattr("bakar.commands._cache_prune.os.rename", stubborn_rename)

    result = runner.invoke(app, ["clean-cache", "--no-ccache", "--yes"])

    assert result.exit_code == 1, result.output
    assert "deleted 1 files" in result.output
    assert _flat(f"could not delete 1 file(s), left in {sstate_dir}") in _flat(result.output)
    assert old[0].exists()


def test_prune_without_staging_dir_reports_every_file_and_runs_ccache(
    sstate_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The staging dir cannot be created: every stale file is a leftover, ccache still runs, exit 1."""
    old, _new = _make_sstate(sstate_dir, old_files=3)
    (sstate_dir / f".bakar-gc-{os.getpid()}").write_text("a file in the way")
    cc, calls = _stub_ccache(tmp_path, monkeypatch)

    result = runner.invoke(app, ["clean-cache", "--yes", "--ccache-dir", str(cc)])

    assert result.exit_code == 1, result.output
    assert _flat(f"could not delete 3 file(s), left in {sstate_dir}") in _flat(result.output)
    assert "File exists" in " ".join(result.output.split())
    assert all(p.exists() for p in old)
    assert _evicted(calls)


@pytest.mark.parametrize("replaced", [False, True], ids=["gone", "rewritten"])
def test_prune_ignores_file_another_process_removed(
    sstate_dir: Path, monkeypatch: pytest.MonkeyPatch, replaced: bool
) -> None:
    """A file that vanishes (or is written anew) before it is staged is neither counted nor a failure."""
    old, _new = _make_sstate(sstate_dir, old_files=3)
    real_rename = os.rename

    def racing_rename(src, dst, **kwargs):
        if str(src) == str(old[1]):
            old[1].unlink()
            if replaced:
                old[1].write_bytes(b"fresh")
            raise FileNotFoundError(2, "No such file or directory", str(src))
        real_rename(src, dst, **kwargs)

    monkeypatch.setattr("bakar.commands._cache_prune.os.rename", racing_rename)

    result = runner.invoke(app, ["clean-cache", "--no-ccache", "--yes"])

    assert result.exit_code == 0, result.output
    assert "deleted 2 files" in result.output
    assert "could not delete" not in result.output


@pytest.mark.parametrize(
    ("evict", "reason"),
    [
        (
            subprocess.CompletedProcess([], 3, stdout="", stderr="noise\nccache: error: [red]bad\x1b[31m dir\n\n"),
            "ccache exited 3: ccache: error: [red]bad[31m dir",  # only the ESC byte is stripped
        ),
        (subprocess.CompletedProcess([], 3, stdout="", stderr=""), "ccache exited 3"),
        (subprocess.TimeoutExpired("ccache", 120), "timed out after 120 s"),
        (FileNotFoundError("ccache"), "ccache not found"),
    ],
    ids=["exit", "silent-exit", "timeout", "missing"],
)
def test_ccache_eviction_failure_prints_reason_and_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, evict: object, reason: str
) -> None:
    """A failed eviction prints its reason on one line and the command exits 1."""
    cc, _calls = _stub_ccache(tmp_path, monkeypatch, evict)

    result = runner.invoke(app, ["clean-cache", "--no-sstate", "--ccache-dir", str(cc), "--yes"])

    assert result.exit_code == 1, result.output
    assert f"ccache: eviction failed: {reason}" in result.output.splitlines()


# ---------------------------------------------------------------------------
# Empty --sstate-dir
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "flags",
    [["--yes"], ["--dry-run"], ["--no-sstate", "--yes"]],
    ids=["prune", "dry-run", "no-sstate"],
)
def test_empty_sstate_dir_option_is_refused_before_anything_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str]
) -> None:
    """An empty value would become ``Path(".")``, so it is refused as typed.

    ``--full`` is covered by ``test_full_refuses_an_empty_directory_flag``.
    """
    monkeypatch.chdir(tmp_path)
    touched: list[str] = []

    # Stubbed: a missing refusal must fail this test without scanning or wiping anything.
    def fake_scan(*_a: object) -> tuple[list[Path], int]:
        touched.append("scan")
        return [], 0

    monkeypatch.setattr("bakar.commands._cache_prune._scan_stale_files", fake_scan)

    result = runner.invoke(app, ["clean-cache", "--no-ccache", "--sstate-dir", "", *flags])

    assert result.exit_code == 2, result.output
    assert "--sstate-dir" in result.output
    assert touched == []


def test_dot_sstate_dir_option_means_the_current_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A typed ``.`` is a real request and is not mistaken for an empty value."""
    cache = tmp_path / "cache"
    old, _new = _make_sstate(cache, old_files=1, new_files=0)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(cache)
    monkeypatch.setattr("bakar.commands._cache_prune._atime_tracked", lambda _p: True)

    result = runner.invoke(app, ["clean-cache", "--no-ccache", "--sstate-dir", ".", "--yes"])

    assert result.exit_code == 0, result.output
    assert not old[0].exists()


# ---------------------------------------------------------------------------
# Empty --ccache-dir
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "flags",
    [["--yes"], ["--dry-run"], ["--no-ccache", "--yes"], ["--no-ccache", "--dry-run"]],
    ids=["prune", "dry-run", "no-ccache", "no-ccache-dry-run"],
)
def test_empty_ccache_dir_option_is_refused_before_anything_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str]
) -> None:
    """An empty value would become ``Path(".")`` and evict from the current directory."""
    cache = tmp_path / "sstate-cache"
    old, new = _make_sstate(cache)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SSTATE_DIR", str(cache))
    monkeypatch.setattr("bakar.commands._cache_prune._atime_tracked", lambda _p: True)
    _cc, calls = _stub_ccache(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["clean-cache", "--ccache-dir", "", *flags])

    assert result.exit_code == 2, result.output
    expected = "refusing to prune: --ccache-dir is empty; name the directory; nothing was removed"
    assert _flat(expected) in _flat(result.output)
    assert "SSTATE_DIR :" not in result.output
    assert calls == []
    assert all(p.exists() for p in [*old, *new])


def test_dot_ccache_dir_option_means_the_current_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A typed ``.`` is a real request and is not mistaken for an empty value."""
    cc, calls = _stub_ccache(tmp_path, monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(cc)

    result = runner.invoke(app, ["clean-cache", "--no-sstate", "--ccache-dir", ".", "--yes"])

    assert result.exit_code == 0, result.output
    assert _evicted(calls), calls


# ---------------------------------------------------------------------------
# Format helper
# ---------------------------------------------------------------------------


def test_fmt_size_scales_units() -> None:
    """``_fmt_size`` walks B->KiB->MiB->GiB and labels correctly."""
    from bakar.commands.clean_cache import _fmt_size

    assert "B" in _fmt_size(500)
    assert "KiB" in _fmt_size(2048)
    assert "MiB" in _fmt_size(5 * 1024 * 1024)
    assert "GiB" in _fmt_size(3 * 1024 * 1024 * 1024)
