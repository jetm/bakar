"""Tests for bakar.feed.selfcontained: the shared self-contained repository writer."""

from __future__ import annotations

import errno
import os
import stat
import subprocess
import time
from pathlib import Path

import pytest

from bakar.feed import selfcontained as feed_selfcontained
from bakar.feed.selfcontained import SelfContainedError, write_repository


def _fake_run(calls: list[tuple[Path, list[str]]]):
    def run(repo_dir: Path, pkglist: Path, timeout: float) -> None:
        calls.append((repo_dir, pkglist.read_text().splitlines()))
        (repo_dir / "repodata").mkdir()
        (repo_dir / "repodata" / "repomd.xml").write_text("new")

    return run


def _src(tmp_path: Path, name: str, text: str = "rpm") -> Path:
    src_dir = tmp_path / "src"
    src_dir.mkdir(exist_ok=True)
    p = src_dir / name
    p.write_text(text)
    return p


def test_flat_landing_and_pkglist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Path, list[str]]] = []
    monkeypatch.setattr(feed_selfcontained, "_run_createrepo", _fake_run(calls))
    stray = _src(tmp_path, "stray-1.rpm")
    a, b = _src(tmp_path, "a-1.rpm"), _src(tmp_path, "b-1.rpm")
    repo = tmp_path / "repo"
    write_repository(repo, {"a-1.rpm": a, "b-1.rpm": b}, files={"OWNER": "bakar\n"})
    assert sorted(p.name for p in repo.iterdir()) == ["OWNER", "a-1.rpm", "b-1.rpm", "repodata"]
    assert (repo / "OWNER").read_text() == "bakar\n"
    assert calls[0][1] == ["a-1.rpm", "b-1.rpm"]
    assert stray.name not in calls[0][1]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["repo", "src"]


def test_link_failure_becomes_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(feed_selfcontained, "_run_createrepo", _fake_run([]))

    def boom(*_a: object, **_k: object) -> None:
        raise OSError(errno.EXDEV, "cross-device")

    monkeypatch.setattr(os, "link", boom)
    a = _src(tmp_path, "a-1.rpm", "payload")
    repo = tmp_path / "repo"
    write_repository(repo, {"a-1.rpm": a})
    assert (repo / "a-1.rpm").read_text() == "payload"
    assert (repo / "a-1.rpm").stat().st_ino != a.stat().st_ino


def test_swap_replaces_existing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(feed_selfcontained, "_run_createrepo", _fake_run([]))
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "old-1.rpm").write_text("old")
    write_repository(repo, {"a-1.rpm": _src(tmp_path, "a-1.rpm")})
    assert sorted(p.name for p in repo.iterdir()) == ["a-1.rpm", "repodata"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["repo", "src"]


@pytest.mark.parametrize(
    "exc",
    [subprocess.CalledProcessError(2, ["createrepo_c"]), subprocess.TimeoutExpired(["createrepo_c"], 5)],
)
def test_failure_leaves_previous_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: Exception) -> None:
    def fail(repo_dir: Path, pkglist: Path, timeout: float) -> None:
        raise exc

    monkeypatch.setattr(feed_selfcontained, "_run_createrepo", fail)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "keep-1.rpm").write_text("keep")
    with pytest.raises(SelfContainedError):
        write_repository(repo, {"keep-1.rpm": _src(tmp_path, "keep-1.rpm", "changed")})
    assert (repo / "keep-1.rpm").read_text() == "keep"
    assert [p.name for p in repo.iterdir()] == ["keep-1.rpm"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["repo", "src"]


def test_stale_new_removed_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(feed_selfcontained, "_run_createrepo", _fake_run([]))
    stale = tmp_path / ".repo.new"
    (stale / "repodata").mkdir(parents=True)
    (stale / "leftover.rpm").write_text("x")
    repo = tmp_path / "repo"
    write_repository(repo, {"a-1.rpm": _src(tmp_path, "a-1.rpm")})
    assert sorted(p.name for p in repo.iterdir()) == ["a-1.rpm", "repodata"]
    assert not stale.exists()


def test_previous_repository_left_as_old_by_a_killed_run_is_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(repo_dir: Path, pkglist: Path, timeout: float) -> None:
        raise subprocess.CalledProcessError(2, ["createrepo_c"])

    monkeypatch.setattr(feed_selfcontained, "_run_createrepo", fail)
    old = tmp_path / ".repo.old"
    old.mkdir()
    (old / "keep-1.rpm").write_text("keep")
    repo = tmp_path / "repo"
    with pytest.raises(SelfContainedError):
        write_repository(repo, {"a-1.rpm": _src(tmp_path, "a-1.rpm")})
    assert (repo / "keep-1.rpm").read_text() == "keep"
    assert not old.exists()


def test_createrepo_failure_carries_the_tools_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The failed inputs are removed on failure, so the tool's own words are the only record of why it refused.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tool = bin_dir / "createrepo_c"
    tool.write_text("#!/bin/sh\necho 'cannot read header of a.rpm'\necho 'second line' >&2\nexit 3\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    rpm = tmp_path / "a.rpm"
    rpm.write_bytes(b"x")
    with pytest.raises(SelfContainedError) as raised:
        write_repository(tmp_path / "repo", {"a.rpm": rpm})
    assert str(raised.value) == "createrepo_c exited with status 3: cannot read header of a.rpm second line"
    assert not (tmp_path / "repo").exists()
    assert not (tmp_path / ".repo.new").exists()


def _alive(pid: int) -> bool:
    """True while ``pid`` runs; a killed grandchild stays a zombie until init reaps it, which is not alive."""
    for _ in range(200):
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except FileNotFoundError, ProcessLookupError:
            return False
        if state == "Z":
            return False
        time.sleep(0.01)
    return True


def test_keyboard_interrupt_kills_the_group_and_leaves_no_new_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pids = tmp_path / "pids"
    tool = bin_dir / "createrepo_c"
    tool.write_text(f'#!/bin/sh\nsleep 60 &\necho "$$ $!" > {pids}.tmp\nmv {pids}.tmp {pids}\nwait\n')
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    real_popen = subprocess.Popen

    class InterruptedPopen(real_popen):  # type: ignore[type-arg, misc]
        interrupted = False

        def wait(self, timeout: float | None = None) -> int:
            if not InterruptedPopen.interrupted:
                InterruptedPopen.interrupted = True
                for _ in range(500):
                    if pids.exists():
                        break
                    time.sleep(0.01)
                raise KeyboardInterrupt
            return super().wait(timeout)

    monkeypatch.setattr(feed_selfcontained.subprocess, "Popen", InterruptedPopen)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "keep-1.rpm").write_text("keep")
    rpm = _src(tmp_path, "a.rpm")
    with pytest.raises(KeyboardInterrupt):
        write_repository(repo, {"a.rpm": rpm})
    shell_pid, helper_pid = (int(p) for p in pids.read_text().split())
    assert not _alive(shell_pid)
    assert not _alive(helper_pid)
    assert [p.name for p in repo.iterdir()] == ["keep-1.rpm"]
    assert not (tmp_path / ".repo.new").exists()
    assert not (tmp_path / ".repo.pkglist").exists()

    monkeypatch.setattr(feed_selfcontained.subprocess, "Popen", real_popen)
    monkeypatch.setattr(feed_selfcontained, "_run_createrepo", _fake_run([]))
    write_repository(repo, {"a.rpm": rpm})
    assert sorted(p.name for p in repo.iterdir()) == ["a.rpm", "repodata"]


def test_unusable_repo_dir_refused() -> None:
    with pytest.raises(SelfContainedError):
        write_repository(Path("/"), {})


@pytest.mark.parametrize("link_works", [True, False])
def test_symlinked_source_never_lands_outside_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, link_works: bool
) -> None:
    monkeypatch.setattr(feed_selfcontained, "_run_createrepo", _fake_run([]))
    if not link_works:

        def boom(*_a: object, **_k: object) -> None:
            raise OSError(errno.EXDEV, "cross-device")

        monkeypatch.setattr(os, "link", boom)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    swapped = tmp_path / "src" / "a-1.rpm"
    swapped.parent.mkdir()
    swapped.symlink_to(outside)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "keep-1.rpm").write_text("keep")
    with pytest.raises(SelfContainedError, match=r"a-1\.rpm"):
        write_repository(repo, {"a-1.rpm": swapped})
    assert [p.name for p in repo.iterdir()] == ["keep-1.rpm"]
    assert (repo / "keep-1.rpm").read_text() == "keep"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["outside.txt", "repo", "src"]


def test_link_to_existing_dest_names_the_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(feed_selfcontained, "_run_createrepo", _fake_run([]))
    a = _src(tmp_path, "a-1.rpm")
    dest = tmp_path / "dest-1.rpm"
    dest.write_text("already here")
    with pytest.raises(SelfContainedError, match=r"a-1\.rpm"):
        feed_selfcontained._place("a-1.rpm", a, dest)
    assert dest.read_text() == "already here"


@pytest.mark.parametrize("err", [errno.EPERM, errno.EACCES])
def test_link_protected_falls_back_to_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, err: int) -> None:
    def refuse(*_a: object, **_k: object) -> None:
        raise PermissionError(err, "refused")

    monkeypatch.setattr(os, "link", refuse)
    a = _src(tmp_path, "a-1.rpm", "payload")
    dest = tmp_path / "dest-1.rpm"
    feed_selfcontained._place("a-1.rpm", a, dest)
    assert stat.S_ISREG(dest.lstat().st_mode)
    assert dest.read_text() == "payload"


def test_link_eperm_with_symlinked_source_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_a: object, **_k: object) -> None:
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "link", refuse)
    target = _src(tmp_path, "target.rpm")
    link = tmp_path / "src" / "a-1.rpm"
    link.symlink_to(target)
    dest = tmp_path / "dest-1.rpm"
    with pytest.raises(SelfContainedError, match=r"a-1\.rpm"):
        feed_selfcontained._place("a-1.rpm", link, dest)
    assert not dest.exists()
