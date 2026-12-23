"""Tests for the two-phase staging deletion in ``_delete_stale`` / ``_stage_and_delete``.

Covers the reshaped helpers introduced in task 3.2: ``_delete_stale`` now delegates
file removal to ``_stage_and_delete`` (move-then-rmtree) instead of calling
``f.unlink()`` directly.  These unit tests verify:

- ``_stage_and_delete`` moves files into a ``.bakar-gc-*`` staging dir inside the
  sstate root, then removes the staging dir, returning ``(removed, freed)``.
- ``_delete_stale`` returns the correct ``(removed, freed, empty_dirs)`` tuple and
  prunes emptied directories.
- The ``(removed, freed, empty_dirs)`` return shape consumed by the ``clean_cache``
  command is preserved.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from bakar.cli import app
from bakar.commands import _cache_prune
from bakar.commands._cache_prune import _delete_stale, _stage_and_delete
from bakar.sstate_seed import MARKER_NAME, SEED_ROOT_NAME

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _age_file(path: Path, days_old: float) -> None:
    ts = time.time() - days_old * 86400
    os.utime(path, (ts, ts))


def _make_files(root: Path, count: int, content: bytes = b"x") -> list[Path]:
    root.mkdir(parents=True, exist_ok=True)
    files = []
    for i in range(count):
        p = root / f"file_{i}.tar.zst"
        p.write_bytes(content + str(i).encode())
        files.append(p)
    return files


# ---------------------------------------------------------------------------
# _stage_and_delete
# ---------------------------------------------------------------------------


def test_stage_and_delete_removes_files(tmp_path: Path) -> None:
    """All stale files are gone after _stage_and_delete completes."""
    sstate = tmp_path / "sstate"
    files = _make_files(sstate, 3, content=b"payload")

    removed, _freed = _stage_and_delete(files, sstate)

    assert removed == 3
    for f in files:
        assert not f.exists(), f"{f} should have been removed"


def test_stage_and_delete_returns_correct_freed_bytes(tmp_path: Path) -> None:
    """freed equals the sum of pre-move file sizes."""
    sstate = tmp_path / "sstate"
    sstate.mkdir()
    content = b"A" * 100
    files = []
    for i in range(4):
        p = sstate / f"f{i}.zst"
        p.write_bytes(content)
        files.append(p)

    removed, freed = _stage_and_delete(files, sstate)

    assert removed == 4
    assert freed == 400


def test_stage_and_delete_staging_dir_is_inside_sstate_root(tmp_path: Path) -> None:
    """Staging dir is created as a direct child of effective_dir (same device)."""
    sstate = tmp_path / "sstate"
    sstate.mkdir()
    p = sstate / "f.zst"
    p.write_bytes(b"data")

    # Patch os.rename to capture the destination before completing
    original_rename = os.rename
    staging_parents: list[Path] = []

    def capturing_rename(src, dst):
        from pathlib import Path as _Path

        staging_parents.append(_Path(dst).parent)
        original_rename(src, dst)

    import bakar.commands._cache_prune as cc_mod

    original = cc_mod.os.rename
    # Patches a library attribute by assignment.
    cc_mod.os.rename = capturing_rename  # ty: ignore[invalid-assignment]
    try:
        _stage_and_delete([p], sstate)
    finally:
        cc_mod.os.rename = original

    assert len(staging_parents) == 1
    assert staging_parents[0].parent == sstate, (
        f"staging dir {staging_parents[0]} is not a direct child of sstate {sstate}"
    )


def test_stage_and_delete_no_staging_dir_left_behind(tmp_path: Path) -> None:
    """No .bakar-gc-* directory remains after a successful run."""
    sstate = tmp_path / "sstate"
    files = _make_files(sstate, 2)

    _stage_and_delete(files, sstate)

    gc_dirs = list(sstate.glob(".bakar-gc-*"))
    assert gc_dirs == [], f"staging dirs still present: {gc_dirs}"


def test_stage_and_delete_collision_safe_same_basename(tmp_path: Path) -> None:
    """Two files with the same basename in different subdirs are both removed."""
    sstate = tmp_path / "sstate"
    sub_a = sstate / "a"
    sub_b = sstate / "b"
    sub_a.mkdir(parents=True)
    sub_b.mkdir(parents=True)
    fa = sub_a / "same.zst"
    fb = sub_b / "same.zst"
    fa.write_bytes(b"A" * 50)
    fb.write_bytes(b"B" * 50)

    removed, freed = _stage_and_delete([fa, fb], sstate)

    assert removed == 2
    assert freed == 100
    assert not fa.exists()
    assert not fb.exists()


def test_stage_and_delete_skips_missing_files_gracefully(tmp_path: Path) -> None:
    """An OSError on a stale file (e.g. already gone) is skipped, not fatal."""
    sstate = tmp_path / "sstate"
    sstate.mkdir()
    present = sstate / "present.zst"
    present.write_bytes(b"x" * 20)
    ghost = sstate / "ghost.zst"  # never created

    removed, freed = _stage_and_delete([present, ghost], sstate)

    assert removed == 1
    assert freed == 20
    assert not present.exists()


def test_stage_and_delete_counts_only_files_that_are_gone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A staged file that survives the unlink pass and the rmtree is neither removed nor freed."""
    sstate = tmp_path / "sstate"
    sstate.mkdir()
    files = []
    for i, size in enumerate((100, 200, 400)):
        p = sstate / f"f{i}.zst"
        p.write_bytes(b"x" * size)
        files.append(p)
    real_unlink = os.unlink

    def stubborn_unlink(path, *args, **kwargs):
        if os.path.basename(path) == "1":
            raise PermissionError(1, "Operation not permitted", str(path))
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr("bakar.commands._cache_prune.os.unlink", stubborn_unlink)
    result = _stage_and_delete(files, sstate)
    monkeypatch.undo()

    assert result == (2, 500)


def test_stage_and_delete_counts_file_freed_by_the_rmtree_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file the unlink pass missed but the fallback removed is counted."""
    sstate = tmp_path / "sstate"
    files = _make_files(sstate, 2, content=b"abc")
    real_unlink = os.unlink
    failed: list[str] = []

    def flaky_unlink(path, *args, **kwargs):
        if os.path.basename(path) == "0" and not failed:
            failed.append(str(path))
            raise OSError(16, "Device or resource busy", str(path))
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr("bakar.commands._cache_prune.os.unlink", flaky_unlink)

    assert _stage_and_delete(files, sstate) == (2, 8)
    assert failed


# ---------------------------------------------------------------------------
# _delete_stale
# ---------------------------------------------------------------------------


def test_delete_stale_return_shape(tmp_path: Path) -> None:
    """``_delete_stale`` returns a 3-tuple ``(removed, freed, empty_dirs)``."""
    sstate = tmp_path / "sstate"
    files = _make_files(sstate / "sub", 2, content=b"X" * 10)

    result = _delete_stale(files, sstate)

    assert isinstance(result, tuple)
    assert len(result) == 3
    removed, freed, _empty_dirs = result
    assert removed == 2
    # Each file contains b"X" * 10 + str(i).encode() - sizes are 11 bytes each (i=0 and i=1)
    assert freed == 22


def test_delete_stale_prunes_empty_dirs(tmp_path: Path) -> None:
    """Directories emptied by deletion are removed by _delete_stale."""
    sstate = tmp_path / "sstate"
    sub = sstate / "subdir"
    files = _make_files(sub, 1)

    removed, _freed, empty_dirs = _delete_stale(files, sstate)

    assert removed == 1
    assert empty_dirs >= 1
    assert not sub.exists(), "emptied subdir should have been pruned"


def test_delete_stale_non_empty_dirs_preserved(tmp_path: Path) -> None:
    """Directories still containing files are not removed."""
    sstate = tmp_path / "sstate"
    sub = sstate / "subdir"
    sub.mkdir(parents=True)
    stale = sub / "stale.zst"
    stale.write_bytes(b"stale")
    keeper = sub / "keep.zst"
    keeper.write_bytes(b"keep")

    removed, _freed, _empty_dirs = _delete_stale([stale], sstate)

    assert removed == 1
    assert sub.exists(), "non-empty subdir should be preserved"
    assert keeper.exists(), "keeper file should not be touched"


def test_delete_stale_empty_list_returns_zeros(tmp_path: Path) -> None:
    """Empty stale list: no files deleted, no dirs pruned, all zeros."""
    sstate = tmp_path / "sstate"
    sstate.mkdir()

    removed, freed, empty_dirs = _delete_stale([], sstate)

    assert (removed, freed, empty_dirs) == (0, 0, 0)


def test_delete_stale_freed_bytes_matches_file_sizes(tmp_path: Path) -> None:
    """freed bytes equals the exact pre-deletion size of the stale files."""
    sstate = tmp_path / "sstate"
    sub = sstate / "bucket"
    sub.mkdir(parents=True)
    sizes = [111, 222, 333]
    files = []
    for i, sz in enumerate(sizes):
        p = sub / f"f{i}.zst"
        p.write_bytes(b"Z" * sz)
        files.append(p)

    _, freed, _ = _delete_stale(files, sstate)

    assert freed == sum(sizes)


# ---------------------------------------------------------------------------
# Native signature ledger / revision records under <sstate>/.bakar
# ---------------------------------------------------------------------------

_HEX_OLD = "a" * 64
_HEX_NEW = "b" * 64


def _make_native_tree(sstate: Path) -> dict[str, Path]:
    """Build a scratch sstate with aged and fresh ledger entries and records."""
    obj = sstate / "ab" / "sstate-old.tar.zst"
    old_entry = sstate / ".bakar" / "native-sigdata" / "quilt-native" / f"do_configure.{_HEX_OLD}.sigdata"
    new_entry = sstate / ".bakar" / "native-sigdata" / "quilt-native" / f"do_compile.{_HEX_NEW}.sigdata"
    old_rec = sstate / ".bakar" / "native-provenance" / "wrynose" / f"{'c' * 16}.json"
    new_rec = sstate / ".bakar" / "native-provenance" / "wrynose" / f"{'d' * 16}.json"
    paths = {"obj": obj, "old_entry": old_entry, "new_entry": new_entry, "old_rec": old_rec, "new_rec": new_rec}
    for p in paths.values():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"payload")
    for key in ("obj", "old_entry", "old_rec"):
        _age_file(paths[key], 40.0)
    return paths


@pytest.mark.parametrize("atime_tracked", [True, False], ids=["atime", "mtime"])
def test_clean_cache_prunes_aged_ledger_entries_and_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, atime_tracked: bool
) -> None:
    """Ledger entries and revision records age out with the sstate objects."""
    sstate = tmp_path / "sstate-cache"
    paths = _make_native_tree(sstate)
    monkeypatch.setattr("bakar.commands._cache_prune._atime_tracked", lambda _p: atime_tracked)

    result = CliRunner().invoke(
        app, ["clean-cache", "--sstate-dir", str(sstate), "--older-than", "30", "--no-ccache", "--yes"]
    )

    assert result.exit_code == 0, result.output
    for key in ("obj", "old_entry", "old_rec"):
        assert not paths[key].exists(), f"{key} should have been pruned"
    for key in ("new_entry", "new_rec"):
        assert paths[key].exists(), f"{key} should have survived"
    assert (sstate / ".bakar").is_dir()
    assert (sstate / ".bakar" / "native-sigdata" / "quilt-native").is_dir()
    assert (sstate / ".bakar" / "native-provenance" / "wrynose").is_dir()


@pytest.mark.parametrize("atime_tracked", [True, False], ids=["atime", "mtime"])
def test_clean_cache_dry_run_keeps_ledger_entries_and_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, atime_tracked: bool
) -> None:
    """``--dry-run`` leaves every ledger entry and record in place."""
    sstate = tmp_path / "sstate-cache"
    paths = _make_native_tree(sstate)
    monkeypatch.setattr("bakar.commands._cache_prune._atime_tracked", lambda _p: atime_tracked)

    result = CliRunner().invoke(
        app, ["clean-cache", "--sstate-dir", str(sstate), "--older-than", "30", "--no-ccache", "--dry-run"]
    )

    assert result.exit_code == 0, result.output
    for key, p in paths.items():
        assert p.exists(), f"{key} was deleted on a dry-run"


# ---------------------------------------------------------------------------
# The daemon state directory (<sstate_dir>/.bakar) is never pruned
# ---------------------------------------------------------------------------

_DAEMON_STATE = ("bakar-hashserv.sqlite", "bakar-prserv.sqlite", "hashserv.pid", "hashserv.port", "other/state")


def _make_old_files(root: Path, names: tuple[str, ...]) -> list[Path]:
    files = []
    for name in names:
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"payload")
        _age_file(p, 40.0)
        files.append(p)
    return files


def _prune(sstate: Path, *extra: str) -> str:
    args = ["clean-cache", "--sstate-dir", str(sstate), "--older-than", "30", "--no-ccache", *extra]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    return result.output


@pytest.mark.parametrize("atime_tracked", [True, False], ids=["atime", "mtime"])
def test_clean_cache_leaves_daemon_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, atime_tracked: bool) -> None:
    """Old databases, pid and port files are neither counted nor deleted."""
    sstate = tmp_path / "sstate-cache"
    state = _make_old_files(sstate / ".bakar", _DAEMON_STATE)
    # Only the top-level .bakar is daemon state.
    others = _make_old_files(sstate, ("ab/obj.tar.zst", "ab/.bakar/nested.sqlite"))
    monkeypatch.setattr("bakar.commands._cache_prune._atime_tracked", lambda _p: atime_tracked)

    assert "2 files older than" in _prune(sstate, "--dry-run")
    _prune(sstate, "--yes")

    assert all(p.exists() for p in state)
    assert not any(p.exists() for p in others)


@pytest.mark.parametrize("inside", [True, False], ids=["target-inside", "target-outside"])
def test_clean_cache_leaves_symlinked_daemon_state(tmp_path: Path, inside: bool) -> None:
    """A symlinked ``.bakar`` protects its target, also when that lies in the sstate tree."""
    sstate = tmp_path / "sstate-cache"
    target = (sstate if inside else tmp_path) / "daemon-state"
    state = _make_old_files(target, _DAEMON_STATE)
    (obj,) = _make_old_files(sstate, ("ab/obj.tar.zst",))
    (sstate / ".bakar").symlink_to(target)

    assert "1 files older than" in _prune(sstate, "--dry-run")
    _prune(sstate, "--yes")

    assert all(p.exists() for p in state)
    assert (sstate / ".bakar").is_symlink()
    assert not obj.exists()


def test_daemon_state_dir_is_recognised_when_stat_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An error from the identity check must not expose the databases to the prune."""

    def fail(_self: Path, _other: Path) -> bool:
        raise OSError("stale handle")

    monkeypatch.setattr(Path, "samefile", fail)

    assert _cache_prune._is_daemon_state_dir(tmp_path / ".bakar", tmp_path)
    assert not _cache_prune._is_daemon_state_dir(tmp_path / "ab", tmp_path)


def test_clean_cache_keeps_emptied_daemon_state_dir(tmp_path: Path) -> None:
    """``.bakar`` stays even when every ledger entry below it ages out."""
    sstate = tmp_path / "sstate-cache"
    (entry,) = _make_old_files(sstate / ".bakar", (f"native-sigdata/quilt-native/do_configure.{_HEX_OLD}.sigdata",))

    _prune(sstate, "--yes")

    assert not entry.exists()
    assert (sstate / ".bakar").is_dir()


# ---------------------------------------------------------------------------
# The native sstate seed (<sstate_dir>/.native-seed) is never pruned
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("atime_tracked", [True, False], ids=["atime", "mtime"])
def test_clean_cache_leaves_native_seed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, atime_tracked: bool) -> None:
    """An old seed is neither counted nor deleted, marker and objects alike."""
    sstate = tmp_path / "sstate-cache"
    release = f"{SEED_ROOT_NAME}/scarthgap"
    seed = _make_old_files(sstate, (f"{release}/{MARKER_NAME}", f"{release}/universal/ab/obj.tar.zst"))
    # Only the top-level seed directory is exempt.
    others = _make_old_files(sstate, ("ab/obj.tar.zst", f"ab/{SEED_ROOT_NAME}/nested.tar.zst"))
    monkeypatch.setattr("bakar.commands._cache_prune._atime_tracked", lambda _p: atime_tracked)

    assert "2 files older than" in _prune(sstate, "--dry-run")
    _prune(sstate, "--yes")

    assert all(p.exists() for p in seed)
    assert not any(p.exists() for p in others)


def test_clean_cache_leaves_symlinked_native_seed(tmp_path: Path) -> None:
    """A symlinked seed directory protects its target inside the sstate tree."""
    sstate = tmp_path / "sstate-cache"
    seed = _make_old_files(sstate / "seed-store", (f"scarthgap/{MARKER_NAME}", "scarthgap/ab/obj.tar.zst"))
    (obj,) = _make_old_files(sstate, ("ab/obj.tar.zst",))
    (sstate / SEED_ROOT_NAME).symlink_to(sstate / "seed-store")

    assert "1 files older than" in _prune(sstate, "--dry-run")
    _prune(sstate, "--yes")

    assert all(p.exists() for p in seed)
    assert not obj.exists()
