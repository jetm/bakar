"""The script that lists and removes the copies of bakar on another host.

Every script runs through ``bash -s``, as ssh delivers it, with a HOME below
``tmp_path``.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from bakar.steps.host_copy_prune import CopyRow, parse_prune, prune_script
from bakar.steps.host_copy_script import COPY_MARKER, HostBakar, copy_lock_path

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(shutil.which("flock") is None, reason="needs flock"),
]

CURRENT = "c" * 16
OLD = "0123456789abcdef"
OTHER = "f" * 16
MARKER = {"key": OLD, "label": 'it\'s "$HOME" `x` \\ \x1b[31m'}


@dataclass
class Host:
    """A pretend build host whose HOME is ``home``."""

    home: Path

    @property
    def root(self) -> Path:
        return self.home / ".local/share/bakar/dispatch"

    def copy(self, key: str, *, marker: str | None = None) -> Path:
        path = self.root / key
        (path / "bin").mkdir(parents=True)
        (path / "bin" / "bakar").write_text("#!/bin/sh\n")
        (path / "bin" / "bakar").chmod(0o755)
        python = path / "tools/bakar/bin/python"
        python.parent.mkdir(parents=True)
        python.symlink_to("/bin/sh")
        (path / COPY_MARKER).write_text(json.dumps(MARKER) if marker is None else marker)
        return path

    def lock(self, key: str) -> Path:
        return Path(copy_lock_path(str(self.root / key)))

    def bash(self, script: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-s"],
            input=script,
            env={"HOME": str(self.home), "PATH": os.environ["PATH"]} | env,
            cwd=self.home,
            capture_output=True,
            check=False,
            text=True,
            timeout=20,
            start_new_session=True,
        )

    def prune(self, *, delete: bool, **env: str) -> dict[str, CopyRow]:
        result = self.bash(prune_script(CURRENT, delete=delete), **env)
        assert result.returncode == 0, result.stderr
        return {row.name: row for row in parse_prune(result.stdout)}

    def actions(self, *, delete: bool) -> dict[str, str]:
        return {name: row.action for name, row in self.prune(delete=delete).items()}

    def snapshot(self) -> dict[str, tuple[int, int, int]]:
        """Return inode, mode and modification time of everything below HOME."""
        found = {}
        for path in [self.home, *self.home.rglob("*")]:
            info = path.lstat()
            found[str(path)] = (info.st_ino, info.st_mode, info.st_mtime_ns)
        return found


@pytest.fixture
def host(tmp_path: Path) -> Host:
    home = tmp_path / "the home's dir"
    home.mkdir()
    return Host(home)


@pytest.mark.parametrize("delete", [False, True])
def test_no_root_gives_no_rows_and_creates_nothing(host: Host, delete: bool) -> None:
    assert host.prune(delete=delete) == {}
    assert list(host.home.iterdir()) == []


@pytest.mark.parametrize("delete", [False, True])
def test_an_empty_root_gives_no_rows(host: Host, delete: bool) -> None:
    host.root.mkdir(parents=True)
    assert host.prune(delete=delete) == {}


def test_a_root_that_cannot_be_listed_is_not_an_empty_one(host: Host) -> None:
    host.root.parent.mkdir(parents=True)
    host.root.write_text("a file")
    result = host.bash(prune_script(CURRENT, delete=True))
    assert result.returncode != 0
    assert str(host.root) in result.stderr
    with pytest.raises(ValueError, match="incomplete"):
        parse_prune(result.stdout)


def test_preview_reports_and_changes_nothing(host: Host) -> None:
    host.copy(CURRENT)
    host.copy(OLD)
    host.copy(OTHER)
    # A lock file from an earlier install; the other copy has none.
    host.lock(OLD).touch()
    before = host.snapshot()

    rows = host.prune(delete=False)

    assert {name: row.action for name, row in rows.items()} == {CURRENT: "current", OLD: "unused", OTHER: "unused"}
    assert rows[OLD].marker == MARKER
    assert host.snapshot() == before


def test_delete_removes_only_the_unused_copy(host: Host, tmp_path: Path) -> None:
    current = host.copy(CURRENT)
    old = host.copy(OLD)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").touch()
    (old / "link").symlink_to(outside)
    (old / f"{COPY_MARKER}.old").touch()

    rows = host.prune(delete=True)

    assert rows[OLD] == CopyRow(OLD, "removed", rows[OLD].size_kib, MARKER)
    assert rows[CURRENT].action == "current"
    assert not old.exists()
    assert (current / COPY_MARKER).is_file()
    assert (outside / "file").is_file()
    # The lock file stays, and gets no row the next time.
    assert host.lock(OLD).is_file()
    assert host.actions(delete=True) == {CURRENT: "current"}
    assert host.lock(OLD).is_file()


def test_the_size_is_measured_before_the_removal(host: Host) -> None:
    (host.copy(OLD) / "big").write_bytes(os.urandom(300 * 1024))
    assert host.prune(delete=False)[OLD].size_kib >= 300
    assert host.prune(delete=True)[OLD].size_kib >= 300


def test_the_root_follows_xdg_data_home(host: Host, tmp_path: Path) -> None:
    at_home = host.copy(OLD)
    data = tmp_path / "data"
    moved = data / "bakar/dispatch" / OTHER
    moved.mkdir(parents=True)
    rows = host.prune(delete=True, XDG_DATA_HOME=str(data))
    assert list(rows) == [OTHER]
    assert not moved.exists()
    assert at_home.is_dir()


@pytest.mark.parametrize("delete", [False, True])
@pytest.mark.parametrize("mode", [fcntl.LOCK_SH, fcntl.LOCK_EX])
def test_a_held_lock_keeps_the_copy(host: Host, mode: int, delete: bool) -> None:
    old = host.copy(OLD)
    other = host.copy(OTHER)
    with host.lock(OLD).open("a") as held:
        fcntl.flock(held, mode)
        actions = host.actions(delete=delete)
    assert actions == {OLD: "in-use", OTHER: "removed" if delete else "unused"}
    assert (old / COPY_MARKER).is_file()
    assert other.exists() is not delete


def test_a_command_running_from_a_copy_keeps_it_until_it_ends(host: Host, tmp_path: Path) -> None:
    old = host.copy(OLD)
    script = tmp_path / "run.sh"
    script.write_text(HostBakar(str(old)).script("echo running\nexec sleep 30"))
    log = tmp_path / "run.log"
    with script.open() as source, log.open("w") as out:
        running = subprocess.Popen(["bash", "-s"], stdin=source, stdout=out, stderr=out, start_new_session=True)
    try:
        deadline = time.monotonic() + 10
        while "running" not in log.read_text():
            assert time.monotonic() < deadline, log.read_text()
            time.sleep(0.02)
        assert host.actions(delete=True) == {OLD: "in-use"}
        assert (old / COPY_MARKER).is_file()
    finally:
        os.killpg(running.pid, signal.SIGKILL)
        running.wait(timeout=10)
    assert host.actions(delete=True) == {OLD: "removed"}
    assert not old.exists()


def test_a_copy_replaced_by_a_link_before_the_lock_was_held_is_left(host: Host, tmp_path: Path) -> None:
    old = host.copy(OLD)
    moved = tmp_path / "moved"
    tools = tmp_path / "tools"
    tools.mkdir()
    # Stands in for another process that acts just before the lock is granted.
    flock = tools / "flock"
    flock.write_text(f'#!/bin/sh\nmv "{old}" "{moved}"\nln -s "{moved}" "{old}"\n')
    flock.chmod(0o755)
    assert host.prune(delete=True, PATH=f"{tools}:{os.environ['PATH']}") == {}
    assert old.is_symlink()
    assert (moved / COPY_MARKER).is_file()


def test_a_lock_that_cannot_be_opened_keeps_the_copy(host: Host) -> None:
    old = host.copy(OLD)
    host.lock(OLD).mkdir()
    for delete in (False, True):
        actions = host.actions(delete=delete)
        assert actions[OLD] == "in-use"
        # A directory is no lock file, so it is reported.
        assert actions[host.lock(OLD).name] == "foreign"
    assert (old / COPY_MARKER).is_file()


@pytest.mark.parametrize("delete", [False, True])
def test_entries_bakar_did_not_create_are_reported_and_left(host: Host, tmp_path: Path, delete: bool) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / COPY_MARKER).write_text("{}")
    host.root.mkdir(parents=True)
    names = [
        "notes",
        ".hidden",
        "a" * 15,
        "a" * 17,
        "A" * 16,
        "g" * 16,
        "a b",
        "-rf",
        "*",
        "a" * 16 + ".old",
    ]
    for name in names:
        (host.root / name).mkdir()
        (host.root / name / "keep").touch()
    (host.root / "1").touch()
    (host.root / ("2" * 16)).symlink_to(target)
    (host.root / ("3" * 16)).symlink_to(tmp_path / "missing")
    (host.root / ("4" * 16)).write_text("a plain file")
    before = host.snapshot()

    rows = host.prune(delete=delete)

    assert set(rows) == {*names, "1", "2" * 16, "3" * 16, "4" * 16}
    assert {(row.action, row.marker is None) for row in rows.values()} == {("foreign", True)}
    assert host.snapshot() == before
    assert (target / COPY_MARKER).is_file()


def test_a_link_named_like_the_current_key_is_foreign(host: Host, tmp_path: Path) -> None:
    host.root.mkdir(parents=True)
    (host.root / CURRENT).symlink_to(tmp_path)
    assert host.actions(delete=True) == {CURRENT: "foreign"}
    assert (host.root / CURRENT).is_symlink()


def test_a_name_with_control_characters_stays_one_row(host: Host) -> None:
    for name in (f"x\nBAKAR_COPY\t{OLD}", f"{OLD}\n", "\x1b[31m\u00f1"):
        (host.root / name).mkdir(parents=True)
    assert host.actions(delete=True) == {
        f"x?BAKAR_COPY?{OLD}": "foreign",
        f"{OLD}?": "foreign",
        "?[31m??": "foreign",
    }
    assert len(list(host.root.iterdir())) == 3


def test_an_incomplete_copy_is_removed(host: Host) -> None:
    old = host.copy(OLD)
    (old / COPY_MARKER).unlink()
    row = host.prune(delete=False)[OLD]
    assert (row.action, row.marker) == ("unused", None)
    assert host.actions(delete=True) == {OLD: "removed"}
    assert not old.exists()


@pytest.mark.parametrize("marker", ["", "not json", "[1]", "\x00\xff", '{"a": ' * 2000, '{"a": "' + "x" * 9000 + '"}'])
def test_a_marker_that_is_no_object_is_none(host: Host, marker: str) -> None:
    host.copy(OLD, marker=marker)
    row = host.prune(delete=False)[OLD]
    assert (row.action, row.marker) == ("unused", None)


def test_a_marker_over_several_lines_stays_one_row(host: Host) -> None:
    host.copy(OLD, marker=json.dumps(MARKER, indent="\t") + "\n")
    assert host.prune(delete=False)[OLD].marker == MARKER


def test_a_marker_that_is_a_link_is_not_read(host: Host, tmp_path: Path) -> None:
    old = host.copy(OLD)
    secret = tmp_path / "secret"
    secret.write_text('{"secret": 1}')
    (old / COPY_MARKER).unlink()
    (old / COPY_MARKER).symlink_to(secret)
    assert host.prune(delete=True)[OLD].marker is None
    assert not old.exists()
    assert secret.is_file()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")
def test_a_failed_removal_is_named_and_the_next_copy_still_goes(host: Host) -> None:
    old = host.copy(OLD)
    other = host.copy(OTHER)
    (old / "bin").chmod(0o500)
    try:
        assert host.actions(delete=True) == {OLD: "failed", OTHER: "removed"}
        assert (old / "bin" / "bakar").is_file()
        # The marker went first, so nothing takes the rest for a working copy.
        assert not (old / COPY_MARKER).exists()
    finally:
        (old / "bin").chmod(0o700)
    assert not other.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")
def test_a_marker_that_cannot_be_removed_leaves_the_copy_whole(host: Host) -> None:
    old = host.copy(OLD)
    old.chmod(0o500)
    try:
        assert host.actions(delete=True) == {OLD: "failed"}
        assert (old / COPY_MARKER).is_file()
        assert (old / "bin" / "bakar").is_file()
    finally:
        old.chmod(0o700)


@pytest.mark.parametrize("key", ["", "c" * 15, "c" * 17, "C" * 16, "g" * 16, "c" * 16 + "\n", "../" + "c" * 13])
def test_a_keep_key_that_is_no_key_is_refused(key: str) -> None:
    with pytest.raises(ValueError, match="16 hex digits"):
        prune_script(key, delete=False)


def test_a_preview_script_holds_no_command_that_removes() -> None:
    assert "rm -" not in prune_script(CURRENT, delete=False)
    assert "rm -" in prune_script(CURRENT, delete=True)


ROW = f"BAKAR_COPY\t{OLD}\tunused\t12\t{{}}\n"


def test_parse_reads_rows_and_ignores_other_output() -> None:
    assert parse_prune(f"welcome to the host\n{ROW}BAKAR_PRUNE_DONE=1\n") == [CopyRow(OLD, "unused", 12, {})]
    assert parse_prune("BAKAR_PRUNE_DONE=0\n") == []


@pytest.mark.parametrize(
    "stdout",
    [
        "",
        ROW,
        f"{ROW}BAKAR_PRUNE_DONE=",
        f"{ROW}BAKAR_PRUNE_DONE=2\n",
        f"{ROW}BAKAR_PRUNE_DONE=0\n",
        f"{ROW}BAKAR_PRUNE_DONE=1\n{ROW}",
        f"{ROW * 10}BAKAR_PRUNE_DONE=1",
        "BAKAR_PRUNE_DONE=1\n",
    ],
)
def test_parse_refuses_an_incomplete_listing(stdout: str) -> None:
    with pytest.raises(ValueError, match="incomplete"):
        parse_prune(stdout)


@pytest.mark.parametrize(
    "row",
    [
        f"BAKAR_COPY\t{OLD}\tunused\t12",
        f"BAKAR_COPY\t{OLD}\tunused\t12\t{{}}\textra",
        f"BAKAR_COPY\t{OLD}\tdeleted\t12\t{{}}",
        f"BAKAR_COPY\t{OLD}\tunused\t\t{{}}",
        f"BAKAR_COPY\t{OLD}\tunused\t-1\t{{}}",
    ],
)
def test_parse_refuses_a_malformed_row(row: str) -> None:
    with pytest.raises(ValueError, match="unexpected row"):
        parse_prune(f"{row}\nBAKAR_PRUNE_DONE=1\n")
