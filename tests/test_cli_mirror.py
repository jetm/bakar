"""Tests for the ``bakar mirror`` command.

Covers the two pure helpers (filename normalization, output-dir precedence)
and drives the command through the Typer ``CliRunner`` with ``subprocess.run``
monkeypatched so no real ``git clone`` or ``tar`` runs.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

import bakar.commands.mirror  # noqa: F401 - registers the command on app
from bakar.cli import app
from bakar.commands.mirror import mirror_tarball_name, resolve_output_dir

if TYPE_CHECKING:
    from typer.testing import CliRunner as _CliRunner

pytestmark = pytest.mark.unit

_URL = "https://github.com/openembedded/meta-openembedded.git"
_EXPECTED_NAME = "git2_github.com.openembedded.meta-openembedded.git.tar.gz"


# ---------------------------------------------------------------------------
# mirror_tarball_name
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_filename_matches_bitbake_convention() -> None:
    """The canonical example maps to BitBake's git2_ tarball name."""
    assert mirror_tarball_name(_URL) == _EXPECTED_NAME


@pytest.mark.unit
def test_filename_normalizes_slash_and_colon() -> None:
    """``/`` and ``:`` are normalized to ``.`` in the produced name."""
    name = mirror_tarball_name("https://git.example.org:8443/group/repo.git")
    assert "/" not in name
    assert ":" not in name
    assert name == "git2_git.example.org.8443.group.repo.git.tar.gz"


@pytest.mark.unit
def test_filename_has_prefix_and_suffix() -> None:
    """The name always carries the ``git2_`` prefix and ``.tar.gz`` suffix."""
    name = mirror_tarball_name(_URL)
    assert name.startswith("git2_")
    assert name.endswith(".tar.gz")


# ---------------------------------------------------------------------------
# resolve_output_dir precedence
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_output_dir_flag_wins(tmp_path: Path) -> None:
    """``--output-dir`` takes precedence over DL_DIR."""
    out = tmp_path / "flag"
    assert resolve_output_dir(out, "/some/dl") == out


@pytest.mark.unit
def test_dl_dir_used_when_no_flag(tmp_path: Path) -> None:
    """DL_DIR is used when no flag is supplied and it is non-empty."""
    assert resolve_output_dir(None, "/some/dl") == Path("/some/dl")


@pytest.mark.unit
def test_dl_dir_none_falls_back_to_cwd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``dl_dir is None`` falls through to the current directory."""
    monkeypatch.chdir(tmp_path)
    assert resolve_output_dir(None, None) == tmp_path


@pytest.mark.unit
def test_dl_dir_empty_falls_back_to_cwd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """An empty-string DL_DIR is treated as unset and falls back to cwd."""
    monkeypatch.chdir(tmp_path)
    assert resolve_output_dir(None, "") == tmp_path


# ---------------------------------------------------------------------------
# Command body: subprocess.run monkeypatched
# ---------------------------------------------------------------------------


class _FakeProc:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _make_fake_run(calls: list[list[str]], committer_date: str = "Mon, 1 Jan 2024 00:00:00 +0000"):
    """Return a fake ``subprocess.run`` recording argv lists and faking output.

    The ``tar`` branch writes a file at the path that follows ``-czf``, as the real one does.
    """

    def fake_run(argv, *args, **kwargs):
        calls.append(list(argv))
        if argv[:2] == ["git", "-C"] or "log" in argv:
            return _FakeProc(returncode=0, stdout=committer_date)
        if argv[0] == "tar":
            Path(argv[argv.index("-czf") + 1]).write_bytes(b"tarball")
        return _FakeProc(returncode=0)

    return fake_run


@pytest.mark.unit
def test_clone_and_tar_invoked(runner: _CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A successful run issues git clone, git log, and tar without real subprocesses."""
    monkeypatch.chdir(tmp_path)
    calls: list[list[str]] = []
    with patch("bakar.commands.mirror.subprocess.run", _make_fake_run(calls)):
        result = runner.invoke(app, ["mirror", _URL, "--output-dir", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert any(c[:4] == ["git", "clone", "--bare", "--mirror"] for c in calls)
    assert any("log" in c and "--format=%cD" in c for c in calls)
    assert any(c and c[0] == "tar" for c in calls)


@pytest.mark.unit
def test_tarball_named_with_git2_convention(
    runner: _CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The finished tarball carries the git2_ tarball name in the output dir."""
    monkeypatch.chdir(tmp_path)
    calls: list[list[str]] = []
    with patch("bakar.commands.mirror.subprocess.run", _make_fake_run(calls)):
        result = runner.invoke(app, ["mirror", _URL, "--output-dir", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert (tmp_path / _EXPECTED_NAME).is_file()


def _make_broken_tar_run(failure: int | type[BaseException]):
    """Fake ``subprocess.run`` whose ``tar`` writes some bytes, then exits or raises *failure*."""
    succeed = _make_fake_run([])

    def fake_run(argv, *args, **kwargs):
        result = succeed(argv, *args, **kwargs)
        if argv[0] != "tar":
            return result
        if isinstance(failure, int):
            return _FakeProc(returncode=failure, stderr="tar: write error")
        raise failure

    return fake_run


@pytest.mark.parametrize("earlier", [None, b"earlier complete tarball"], ids=["first_run", "over_existing"])
def test_failed_tar_leaves_no_partial_file(runner: _CliRunner, tmp_path: Path, earlier: bytes | None) -> None:
    """A tar that exits 2 after writing changes nothing in the output directory."""
    out = tmp_path / "out"
    out.mkdir()
    if earlier is not None:
        (out / _EXPECTED_NAME).write_bytes(earlier)

    with patch("bakar.commands.mirror.subprocess.run", _make_broken_tar_run(2)):
        result = runner.invoke(app, ["mirror", _URL, "--output-dir", str(out)])

    assert result.exit_code == 2, result.output
    assert {p.name: p.read_bytes() for p in out.iterdir()} == ({} if earlier is None else {_EXPECTED_NAME: earlier})


def test_interrupted_failed_tar_leaves_no_temporary_file(runner: _CliRunner, tmp_path: Path) -> None:
    """Ctrl-C during the tar call leaves no ``.tmp`` file behind."""
    out = tmp_path / "out"

    with patch("bakar.commands.mirror.subprocess.run", _make_broken_tar_run(KeyboardInterrupt)):
        try:
            result = runner.invoke(app, ["mirror", _URL, "--output-dir", str(out)])
        except KeyboardInterrupt:
            pass
        else:
            assert result.exit_code != 0, result.output

    assert list(out.iterdir()) == []


def test_tarball_mode_follows_the_umask(runner: _CliRunner, tmp_path: Path) -> None:
    """The finished tarball is readable by whoever the umask lets read it."""
    url = _local_repo_url(tmp_path)
    previous = os.umask(0o022)
    try:
        result = runner.invoke(app, ["mirror", url, "--output-dir", str(tmp_path / "out")])
    finally:
        os.umask(previous)

    assert result.exit_code == 0, result.output
    assert stat.S_IMODE((tmp_path / "out" / mirror_tarball_name(url)).stat().st_mode) == 0o644


def _local_repo_url(root: Path) -> str:
    """Create a one-commit repository below *root* and return its ``file://`` URL."""
    repo = root / "upstream"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "file.txt").write_text("content\n")
    subprocess.run(["git", "-C", str(repo), "add", "file.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "--no-gpg-sign", "-m", "initial"], check=True)
    return repo.as_uri()


def _assert_tarball_written(result, dest: Path) -> None:
    assert result.exit_code == 0, result.output
    assert str(dest) in result.output
    with tarfile.open(dest) as tar:
        assert "./HEAD" in tar.getnames()


def test_relative_output_dir_receives_the_tarball(
    runner: _CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``--output-dir out`` is read against the caller's directory, not the clone."""
    url = _local_repo_url(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "500")

    result = runner.invoke(app, ["mirror", url, "--output-dir", "out"])

    _assert_tarball_written(result, tmp_path / "out" / mirror_tarball_name(url))


def test_relative_dl_dir_setting_is_refused(
    runner: _CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, user_config_file: Path
) -> None:
    """A relative ``dl_dir`` setting stops the command instead of writing beside the caller."""
    url = _local_repo_url(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / ".bakar.toml").write_text("")
    user_config_file.write_text('[build]\ndl_dir = "downloads"\n')
    monkeypatch.chdir(workspace)
    monkeypatch.setenv("COLUMNS", "500")

    result = runner.invoke(app, ["mirror", url])

    assert result.exit_code == 2, result.output
    assert "'dl_dir' must be an absolute path" in result.output
    assert not (workspace / "downloads").exists()


def test_relative_output_through_a_symlink_keeps_the_typed_path(
    runner: _CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A symbolic link given as output directory is reported as typed."""
    url = _local_repo_url(tmp_path)
    (tmp_path / "target").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "target")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "500")

    result = runner.invoke(app, ["mirror", url, "--output-dir", "link"])

    _assert_tarball_written(result, tmp_path / "link" / mirror_tarball_name(url))
    assert str(tmp_path / "target") not in result.output


@pytest.mark.unit
def test_tar_uses_committer_date_and_oe_owner(
    runner: _CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """tar is invoked with --mtime <committer-date> and --owner/--group oe:0."""
    monkeypatch.chdir(tmp_path)
    calls: list[list[str]] = []
    date = "Tue, 2 Feb 2021 03:04:05 +0000"
    with patch("bakar.commands.mirror.subprocess.run", _make_fake_run(calls, committer_date=date)):
        result = runner.invoke(app, ["mirror", _URL, "--output-dir", str(tmp_path)])

    assert result.exit_code == 0, result.output
    tar_call = next(c for c in calls if c and c[0] == "tar")
    assert "--mtime" in tar_call
    assert tar_call[tar_call.index("--mtime") + 1] == date
    assert "--owner" in tar_call and tar_call[tar_call.index("--owner") + 1] == "oe:0"
    assert "--group" in tar_call and tar_call[tar_call.index("--group") + 1] == "oe:0"


@pytest.mark.unit
def test_tempdir_removed_after_success(runner: _CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No temporary clone directory remains on disk after a successful run."""
    monkeypatch.chdir(tmp_path)
    created: list[Path] = []
    import tempfile as _tf

    real_mkdtemp = _tf.mkdtemp

    def tracking_mkdtemp(*args, **kwargs):
        d = real_mkdtemp(*args, **kwargs)
        created.append(Path(d))
        return d

    calls: list[list[str]] = []
    with (
        patch("bakar.commands.mirror.subprocess.run", _make_fake_run(calls)),
        patch("bakar.commands.mirror.tempfile.mkdtemp", tracking_mkdtemp),
    ):
        result = runner.invoke(app, ["mirror", _URL, "--output-dir", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert created, "mkdtemp was not called"
    assert not created[0].exists()


@pytest.mark.unit
def test_clone_failure_propagates_nonzero(runner: _CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A failed git clone exits non-zero rather than reporting success."""
    monkeypatch.chdir(tmp_path)

    def fail_run(argv, *args, **kwargs):
        return _FakeProc(returncode=128, stderr="fatal: repository not found")

    with patch("bakar.commands.mirror.subprocess.run", fail_run):
        result = runner.invoke(app, ["mirror", _URL, "--output-dir", str(tmp_path)])

    assert result.exit_code != 0


@pytest.mark.unit
def test_missing_binary_exits_with_clear_error(
    runner: _CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A missing git or tar binary exits non-zero with an install hint, not a traceback."""
    monkeypatch.chdir(tmp_path)
    with patch("bakar.commands.mirror.shutil.which", return_value=None):
        result = runner.invoke(app, ["mirror", _URL, "--output-dir", str(tmp_path)])

    assert result.exit_code != 0
    assert "not found on PATH" in result.output


# ---------------------------------------------------------------------------
# BitBake's name rule (lib/bb/fetch/git.py, urldata_init)
# ---------------------------------------------------------------------------

_SECRET = "s3cr3t"


@pytest.mark.parametrize(
    ("url", "stem"),
    [
        (f"https://user:{_SECRET}@host.example/group/repo.git", "host.example.group.repo.git"),
        (f"https://user:{_SECRET}@host.example:8443/repo.git", "host.example.8443.repo.git"),
        (f"https://user:{_SECRET}@x@host.example/repo.git", "host.example.repo.git"),
        (f"https://user:a;{_SECRET}@host.example/repo.git", "host.example.repo.git"),
        ("ssh://git@host.example/repo.git", "host.example.repo.git"),
        ("git@host.example:group/repo.git", "host.example.group.repo.git"),
        ("git@host.example:/srv/repo.git", "host.example.srv.repo.git"),
    ],
)
def test_name_has_no_userinfo(url: str, stem: str) -> None:
    """The host goes in without its user, so a password never lands in a file name."""
    assert mirror_tarball_name(url) == f"git2_{stem}.tar.gz"


@pytest.mark.parametrize(
    ("url", "stem"),
    [
        ("file:///srv/repo.git", "srv.repo.git"),
        ("/srv/repo.git", "srv.repo.git"),
        ("file:///.hidden/repo.git", ".hidden.repo.git"),
        ("https://host.example/a*b/my repo (old).git", "host.example.a.b.my_repo__old_.git"),
        ("https://host.example/my%20repo%28old%29.git", "host.example.my_repo_old_.git"),
        ("https://Host.Example/Group/repo.git", "host.example.Group.repo.git"),
        ("https://host.example/a:b.git", "host.example.a:b.git"),
        ("https://[::1]:8443/repo.git", ".1.8443.repo.git"),
        ("https://host.example/repo.git;branch=main", "host.example.repo.git"),
        ("https://host.example/repo.git?x=1", "host.example.repo.git"),
        ("https://host.example", "host.example."),
    ],
)
def test_name_follows_bitbake_for_special_characters(url: str, stem: str) -> None:
    """Each expected stem is what BitBake computes for the same host and path."""
    assert mirror_tarball_name(url) == f"git2_{stem}.tar.gz"


# ---------------------------------------------------------------------------
# Credentials, refusals, termination and printing
# ---------------------------------------------------------------------------


def _rewrite_url(monkeypatch: pytest.MonkeyPatch, url: str, target: str, **extra: str) -> None:
    """Make git read *url* from *target*, still recording *url* as the remote."""
    settings = {f"url.{target}.insteadOf": url, **extra}
    monkeypatch.setenv("GIT_CONFIG_COUNT", str(len(settings)))
    for index, (key, value) in enumerate(settings.items()):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{index}", key)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{index}", value)


@pytest.mark.parametrize("remote", ["origin", "upstream"])
def test_packed_config_has_no_userinfo(
    runner: _CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, remote: str
) -> None:
    """No packed file holds the password, whatever name the user's git gives the remote."""
    url = f"https://user:{_SECRET}@host.example/repo.git"
    extra = {"clone.defaultRemoteName": remote, "remote.aaa.fetch": "+refs/pull/*/head:refs/remotes/aaa/*"}
    _rewrite_url(monkeypatch, url, _local_repo_url(tmp_path), **extra)
    out = tmp_path / "out"

    result = runner.invoke(app, ["mirror", url, "--output-dir", str(out)])

    assert result.exit_code == 0, result.output
    assert _SECRET not in result.output
    (tarball,) = out.iterdir()
    unpacked = tmp_path / "unpacked"
    with tarfile.open(tarball) as tar:
        tar.extractall(unpacked, filter="data")
    files = {str(p.relative_to(unpacked)): p.read_bytes() for p in unpacked.rglob("*") if p.is_file()}
    assert [name for name, data in files.items() if _SECRET.encode() in data] == []
    assert b"url = https://host.example/repo.git\n" in files["config"]


def test_clone_failure_masks_userinfo(runner: _CliRunner, tmp_path: Path) -> None:
    """git's error text can repeat the URL; its credential is not printed."""
    url = f"https://user:{_SECRET}@host.example/repo.git"

    def fail_run(argv, *args, **kwargs):
        return _FakeProc(returncode=128, stderr=f"fatal: unable to access '{url}/'")

    with patch("bakar.commands.mirror.subprocess.run", fail_run):
        result = runner.invoke(app, ["mirror", url, "--output-dir", str(tmp_path)])

    assert result.exit_code == 128
    assert _SECRET not in result.output
    assert "host.example/repo.git" in result.output


@pytest.mark.parametrize("dangling", [False, True])
def test_symlinked_destination_is_refused(
    runner: _CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, dangling: bool
) -> None:
    """A linked premirror entry stays a link, and the message names what it points to."""
    monkeypatch.setenv("COLUMNS", "40")
    shared = tmp_path / "shared [hub]" / _EXPECTED_NAME
    shared.parent.mkdir()
    if not dangling:
        shared.write_bytes(b"shared")
    out = tmp_path / "out"
    out.mkdir()
    (out / _EXPECTED_NAME).symlink_to(shared)
    calls: list[list[str]] = []

    with patch("bakar.commands.mirror.subprocess.run", _make_fake_run(calls)):
        result = runner.invoke(app, ["mirror", _URL, "--output-dir", str(out)])

    assert result.exit_code == 1, result.output
    assert str(shared) in result.output
    assert calls == []
    assert (out / _EXPECTED_NAME).readlink() == shared


def test_longest_name_is_written(runner: _CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A final name of exactly 255 bytes works: the temporary name is not longer."""
    stem = "https://host.example/g/"
    url = stem + "r" * (255 - len(mirror_tarball_name(stem)))
    assert len(mirror_tarball_name(url)) == 255
    _rewrite_url(monkeypatch, url, _local_repo_url(tmp_path))

    result = runner.invoke(app, ["mirror", url, "--output-dir", str(tmp_path / "out")])

    assert result.exit_code == 0, result.output
    assert [p.name for p in (tmp_path / "out").iterdir()] == [mirror_tarball_name(url)]


def test_too_long_name_is_reported_before_the_clone(runner: _CliRunner, tmp_path: Path) -> None:
    """The limit counts bytes, not characters."""
    calls: list[list[str]] = []
    url = "https://host.example/" + "\u00e9" * 120

    with patch("bakar.commands.mirror.subprocess.run", _make_fake_run(calls)):
        result = runner.invoke(app, ["mirror", url, "--output-dir", str(tmp_path)])

    assert result.exit_code == 1, result.output
    assert f"{len(mirror_tarball_name(url).encode())} bytes" in result.output
    assert calls == []


def test_printed_path_is_the_real_path(runner: _CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A narrow console neither wraps the path nor reads it as markup or emoji."""
    monkeypatch.setenv("COLUMNS", "40")
    out = tmp_path / "[red]a[/] :smile: 1234"

    with patch("bakar.commands.mirror.subprocess.run", _make_fake_run([])):
        result = runner.invoke(app, ["mirror", _URL, "--output-dir", str(out)])

    assert result.exit_code == 0, result.output
    assert result.output.strip() == f"wrote {out / _EXPECTED_NAME}"


_SLOW_TOOL = """#!/bin/sh
case "$*" in
  *{match}*) {before} : > "$READY"; exec sleep 60 ;;
esac
exec {real} "$@"
"""


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP], ids=["term", "hup"])
@pytest.mark.parametrize(
    ("tool", "match", "before"),
    [("git", "clone", 'for last; do :; done; mkdir -p "$last";'), ("tar", "-czf", 'printf partial > "$2";')],
    ids=["clone", "pack"],
)
def test_termination_removes_temporary_files(
    tmp_path: Path, number: signal.Signals, tool: str, match: str, before: str
) -> None:
    """A terminated run removes its clone and partial tarball and keeps an earlier tarball."""
    url = _local_repo_url(tmp_path)
    bin_dir, scratch, out, ready = (tmp_path / name for name in ("bin", "scratch", "out", "ready"))
    for directory in (bin_dir, scratch, out):
        directory.mkdir()
    wrapper = bin_dir / tool
    wrapper.write_text(_SLOW_TOOL.format(match=match, before=before, real=shutil.which(tool)))
    wrapper.chmod(0o755)
    earlier = out / mirror_tarball_name(url)
    earlier.write_bytes(b"earlier")
    env = os.environ | {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "TMPDIR": str(scratch),
        "READY": str(ready),
    }

    proc = subprocess.Popen(
        [sys.executable, "-c", "from bakar.cli import app; app()", "mirror", url, "--output-dir", str(out)],
        env=env,
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 30
        while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready.exists(), "the slow tool never started"
        assert list(scratch.glob("bakar-mirror-*"))
        proc.send_signal(number)
        output, _ = proc.communicate(timeout=30)
    finally:
        # The slow tool outlives a run that does not stop it, and it is in this session.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()

    assert proc.returncode == 128 + number, output
    assert list(scratch.glob("bakar-mirror-*")) == []
    assert {p.name: p.read_bytes() for p in out.iterdir()} == {earlier.name: b"earlier"}


def test_ignored_hangup_stays_ignored_and_handlers_are_restored(runner: _CliRunner, tmp_path: Path) -> None:
    """``nohup bakar mirror`` survives the hangup, and the command leaves no handler behind."""
    seen: list[object] = []
    fake = _make_fake_run([])

    def recording_run(argv, *args, **kwargs):
        seen.append(signal.getsignal(signal.SIGHUP))
        return fake(argv, *args, **kwargs)

    before = signal.getsignal(signal.SIGTERM)
    previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        with patch("bakar.commands.mirror.subprocess.run", recording_run):
            result = runner.invoke(app, ["mirror", _URL, "--output-dir", str(tmp_path)])
        after = signal.getsignal(signal.SIGHUP)
    finally:
        signal.signal(signal.SIGHUP, previous)

    assert result.exit_code == 0, result.output
    assert set(seen) == {signal.SIG_IGN}
    assert after is signal.SIG_IGN
    assert signal.getsignal(signal.SIGTERM) is before
