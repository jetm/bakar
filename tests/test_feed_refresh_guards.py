"""Refresh guards: every refusal lands before the first write to feed content."""

from __future__ import annotations

import errno
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bakar import feed, run_discovery
from bakar.diagnostics import Status
from bakar.feed import refresh as feed_refresh

pytestmark = pytest.mark.unit


def _snapshot(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def _guards(tmp_path: Path, **over: Any) -> None:
    feed_dir = tmp_path / "feed"
    kwargs: dict[str, Any] = {
        "workspace": tmp_path / "ws",
        "feed_root": feed_dir,
        "sync_stage_root": tmp_path / "feed-stage",
        "delta_stage_root": feed_dir / "delta",
        "release": "2026",
        "channel": "edge",
    }
    kwargs.update(over)
    feed_refresh.check_guards(**kwargs)


@pytest.fixture(autouse=True)
def _no_live_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_discovery, "live_workspace_runs", lambda *_a, **_k: [])


def test_stage_root_equal_to_synced_root_is_refused(tmp_path: Path) -> None:
    feed_dir = tmp_path / "feed"
    feed_dir.mkdir()
    before = _snapshot(tmp_path)
    with pytest.raises(feed_refresh.RefreshRefusedError, match="synced feed root"):
        _guards(tmp_path, delta_stage_root=feed_dir)
    assert _snapshot(tmp_path) == before


def test_stage_root_equal_to_sync_stage_root_is_refused(tmp_path: Path) -> None:
    with pytest.raises(feed_refresh.RefreshRefusedError, match="synced"):
        _guards(tmp_path, delta_stage_root=tmp_path / "feed-stage")


def test_stage_root_reaching_synced_root_through_symlink_is_refused(tmp_path: Path) -> None:
    feed_dir = tmp_path / "feed"
    feed_dir.mkdir()
    link = tmp_path / "link"
    link.symlink_to(feed_dir)
    with pytest.raises(feed_refresh.RefreshRefusedError, match="synced feed root"):
        _guards(tmp_path, delta_stage_root=link)


def test_default_delta_stage_root_passes(tmp_path: Path) -> None:
    _guards(tmp_path)


def test_mirror_marker_in_any_subrepo_is_refused(tmp_path: Path) -> None:
    sub = tmp_path / "feed" / "delta" / "2026" / "edge" / "target" / "qemux86-64"
    sub.mkdir(parents=True)
    (sub / feed.MIRROR_MARKER).write_text("{}", encoding="utf-8")
    before = _snapshot(tmp_path)
    with pytest.raises(feed_refresh.RefreshRefusedError, match="feed mirror"):
        _guards(tmp_path)
    assert _snapshot(tmp_path) == before


def test_delta_without_marker_passes(tmp_path: Path) -> None:
    sub = tmp_path / "feed" / "delta" / "2026" / "edge" / "target" / "qemux86-64"
    sub.mkdir(parents=True)
    _guards(tmp_path)


def test_live_build_is_refused_and_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Path] = []

    def live(path: Path, **_k: Any) -> list[object]:
        seen.append(path)
        return [SimpleNamespace(run_dir=Path("/runs/abc"))]

    monkeypatch.setattr(run_discovery, "live_workspace_runs", live)
    with pytest.raises(feed_refresh.RefreshRefusedError, match="abc"):
        _guards(tmp_path)
    assert seen == [tmp_path / "ws"]


def test_lock_held_by_another_process_is_refused_without_writing(tmp_path: Path) -> None:
    feed_dir = tmp_path / "feed"
    feed_dir.mkdir()
    with feed_refresh.refresh_lock(feed_dir):
        before = _snapshot(tmp_path)
        with (
            pytest.raises(feed_refresh.RefreshRefusedError, match="another refresh"),
            feed_refresh.refresh_lock(feed_dir),
        ):
            pytest.fail("second holder must not enter")
        assert _snapshot(tmp_path) == before


# A POSIX lock is what excludes another host over NFS, and it belongs to the
# process, so only a separate process can see whether it is held.
_POSIX_PROBE = """
import fcntl, sys
with open(sys.argv[1], "a+") as fh:
    try:
        fcntl.lockf(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit(1)
sys.exit(0)
"""

_POSIX_HOLDER = """
import fcntl, pathlib, sys
with open(sys.argv[1], "a+") as fh:
    fcntl.lockf(fh, fcntl.LOCK_EX)
    pathlib.Path(sys.argv[2]).write_text("held")
    sys.stdin.read()
"""


def _child_can_lock(path: Path, log: Path) -> bool:
    with log.open("wb") as out:
        probe = subprocess.run(
            [sys.executable, "-c", _POSIX_PROBE, str(path)],
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            timeout=30,
            check=False,
        )
    assert probe.returncode in (0, 1), log.read_text()
    return probe.returncode == 0


def test_lock_is_posix_lock_kept_across_a_nested_refusal_and_released_on_exit(tmp_path: Path) -> None:
    feed_dir = tmp_path / "feed"
    path = feed_refresh.lock_path(feed_dir)
    log = tmp_path / "probe.log"
    with feed_refresh.refresh_lock(feed_dir):
        assert not _child_can_lock(path, log)
        with (
            pytest.raises(feed_refresh.RefreshRefusedError, match="another refresh"),
            feed_refresh.refresh_lock(feed_dir),
        ):
            pytest.fail("second holder must not enter")
        assert not _child_can_lock(path, log)
    assert _child_can_lock(path, log)


def test_posix_lock_of_another_process_refuses_the_refresh(tmp_path: Path) -> None:
    feed_dir = tmp_path / "feed"
    ready = tmp_path / "ready"
    with (tmp_path / "holder.log").open("wb") as out:
        holder = subprocess.Popen(
            [sys.executable, "-c", _POSIX_HOLDER, str(feed_refresh.lock_path(feed_dir)), str(ready)],
            stdin=subprocess.PIPE,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    try:
        deadline = time.monotonic() + 15
        while not ready.exists():
            assert time.monotonic() < deadline, (tmp_path / "holder.log").read_text()
            time.sleep(0.02)
        with (
            pytest.raises(feed_refresh.RefreshRefusedError, match="another refresh"),
            feed_refresh.refresh_lock(feed_dir),
        ):
            pytest.fail("refresh ran while another process held the lock")
    finally:
        holder.communicate(timeout=30)
    with feed_refresh.refresh_lock(feed_dir):
        pass


@pytest.mark.parametrize("code", [errno.EAGAIN, errno.EACCES])
def test_contention_errno_is_the_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    def busy(*_a: object) -> None:
        raise OSError(code, "busy")

    monkeypatch.setattr(feed_refresh.fcntl, "lockf", busy)
    with (
        pytest.raises(feed_refresh.RefreshRefusedError, match="another refresh"),
        feed_refresh.refresh_lock(tmp_path / "feed"),
    ):
        pytest.fail("body must not run")


def test_lock_failure_other_than_contention_is_not_another_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_locks(*_a: object) -> None:
        raise OSError(errno.ENOLCK, "No locks available")

    feed_dir = tmp_path / "feed"
    with monkeypatch.context() as patched:
        patched.setattr(feed_refresh.fcntl, "lockf", no_locks)
        with pytest.raises(OSError, match="No locks available") as excinfo, feed_refresh.refresh_lock(feed_dir):
            pytest.fail("body must not run unlocked")
    assert excinfo.value.errno == errno.ENOLCK
    with feed_refresh.refresh_lock(feed_dir):
        pass


def test_lock_lives_beside_the_feed_root_and_never_writes_into_it(tmp_path: Path) -> None:
    feed_dir = tmp_path / "feed"
    feed_dir.mkdir()
    with feed_refresh.refresh_lock(feed_dir):
        assert _snapshot(feed_dir) == []
        assert feed_refresh.lock_path(feed_dir) == tmp_path / "feed-delta.lock"
        assert feed_refresh.lock_path(feed_dir).is_file()


def test_lock_does_not_create_an_absent_feed_root(tmp_path: Path) -> None:
    feed_dir = tmp_path / "feed"
    with feed_refresh.refresh_lock(feed_dir):
        assert not feed_dir.exists()


def test_refused_lock_leaves_holder_released_after_guard_failure(tmp_path: Path) -> None:
    feed_dir = tmp_path / "feed"
    with pytest.raises(feed_refresh.RefreshRefusedError), feed_refresh.refresh_lock(feed_dir):
        _guards(tmp_path, delta_stage_root=feed_dir)
    with feed_refresh.refresh_lock(feed_dir):
        pass


def _scripts(tmp_path: Path) -> Path:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("render-pool-local.py", "repo-stage-rpms.sh"):
        (scripts / name).write_text("#!/bin/sh\n", encoding="utf-8")
        (scripts / name).chmod(0o755)
    return scripts


def test_preflight_before_first_build_needs_no_deploy_dir(tmp_path: Path) -> None:
    results = feed_refresh.preflight_results(
        scripts=_scripts(tmp_path),
        deploy_dir=None,
        roots=feed.FeedRoots(feed_root=tmp_path / "feed", stage_root=tmp_path / "feed" / "delta"),
        release="2026",
        channel="edge",
    )
    names = {r.name for r in results}
    assert "build output" not in names
    assert "avocado-repo.map" not in names
    assert "render-pool-local.py" in names
    failed = [
        r.name for r in results if r.status is Status.FAIL and r.name in {"render-pool-local.py", "repo-stage-rpms.sh"}
    ]
    assert failed == []


def test_preflight_before_first_build_still_reports_missing_scripts(tmp_path: Path) -> None:
    results = feed_refresh.preflight_results(scripts=None, deploy_dir=None, roots=None, release="2026", channel="edge")
    assert any(r.name == "meta-avocado" and r.status is Status.FAIL for r in results)


def test_preflight_after_build_checks_build_output(tmp_path: Path) -> None:
    results = feed_refresh.preflight_results(
        scripts=_scripts(tmp_path),
        deploy_dir=tmp_path / "deploy" / "rpm",
        roots=None,
        release="2026",
        channel="edge",
    )
    bad = [r for r in results if r.name == "build output"]
    assert len(bad) == 1
    assert bad[0].status is Status.FAIL
