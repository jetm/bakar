"""The running-build probe for a secondary node, and the reset command that repeats it.

The scripts really run here, against a fake process directory. The reset command
really deletes, so ``_run_reset`` accepts nothing outside pytest's ``tmp_path``.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from bakar import sccache_cluster as sc

SHELLS = [
    pytest.param(name, marks=pytest.mark.skipif(shutil.which(name) is None, reason=f"{name} is not installed"))
    for name in ("sh", "bash", "zsh", "fish")
]

# (label, argv, counts as a build)
CASES: list[tuple[str, list[bytes], bool]] = [
    ("ui by shebang", [b"python3", b"/ws/poky/bitbake/bin/bitbake", b"core-image-minimal"], True),
    ("server", [b"/usr/bin/python3.13", b"/ws/bitbake/bin/bitbake-server", b"decafbad", b"7"], True),
    ("worker", [b"/opt/bt/python3", b"/ws/bitbake/bin/bitbake-worker", b"decafbad"], True),
    ("interpreter option", [b"python3", b"-u", b"/ws/bitbake/bin/bitbake", b"x"], True),
    ("native binary", [b"/usr/bin/bitbake", b"x"], True),
    ("editor on the file", [b"vim", b"/ws/poky/bitbake/bin/bitbake"], False),
    ("git in the checkout", [b"git", b"-C", b"/home/u/yocto/bitbake", b"status"], False),
    ("tool given the directory", [b"node", b"--add-dir", b"/home/u/yocto/bitbake"], False),
    ("bitbake's own daemon", [b"python3", b"/ws/bitbake/bin/bitbake-hashserv", b"--bind"], False),
    ("bitbake as an argument", [b"python3", b"/usr/bin/pytest", b"bitbake"], False),
    ("kernel thread", [], False),
    ("not utf-8", [b"python3", b"/ws/\xff/bitbake"], True),
    ("spaces and markup", [b"python3", b"/ws/a [b] c/bitbake", b"x y"], True),
    ("newline and marker", [b"python3", b"/ws/bitbake/bin/bitbake", b"x\nbakar-build: idle"], True),
    ("interpreter alone", [b"python3"], False),
    ("interpreter with options only", [b"python3", b"-X/ws/bitbake"], False),
    ("warning filter", [b"python3", b"-W", b"ignore", b"/ws/bitbake/bin/bitbake", b"x"], True),
    ("implementation option", [b"python3", b"-X", b"dev", b"/ws/bitbake/bin/bitbake-server"], True),
    ("pyc check mode", [b"python3", b"--check-hash-based-pycs", b"always", b"/ws/bitbake/bin/bitbake"], True),
    ("several option values", [b"python3", b"-W", b"error", b"-u", b"-X", b"dev", b"/ws/bitbake"], True),
    ("attached option value", [b"python3", b"-Wignore", b"/ws/bitbake/bin/bitbake"], True),
    ("option value named bitbake", [b"python3", b"-W", b"bitbake", b"/usr/bin/pytest"], False),
    ("option without its value", [b"python3", b"-W"], False),
]
BY_CASE = pytest.mark.parametrize(("argv", "expected"), [c[1:] for c in CASES], ids=[c[0] for c in CASES])

BUSY = [b"python3", b"/ws/bitbake/bin/bitbake-server", b"decafbad"]
IDLE = [b"vim", b"/ws/bitbake/bin/bitbake"]
# Bash imports an exported function, so this disables the builtin in the unmodified script.
NO_MAPFILE = {"BASH_FUNC_mapfile%%": "() { return 1; }"}


def _fake_proc(root: Path, argv: list[bytes]) -> Path:
    """A process directory holding init, *argv* and a process that has vanished."""
    for pid, args in (("1", [b"/sbin/init"]), ("77", argv)):
        (root / pid).mkdir(parents=True)
        (root / pid / "cmdline").write_bytes(b"".join(a + b"\0" for a in args))
    (root / "88").mkdir()
    (root / "self").mkdir()
    return root


def _run(
    cmd: list[str], tmp_path: Path, *, stdin: str = "", env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    home = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg"), "XDG_DATA_HOME": str(tmp_path / "data")}
    return subprocess.run(
        cmd,
        input=stdin,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=20,
        check=False,
        start_new_session=True,
        env=os.environ | home | (env or {}),
    )


def _run_reset(  # noqa: PLR0913
    tmp_path: Path,
    dirs: list[Path],
    reset: str,
    *,
    proc: Path,
    shell: str = "bash",
    guarded: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the reset command as a login shell would, confined to *tmp_path*."""
    root = tmp_path.resolve()
    for path in [*dirs, proc]:
        assert path.is_absolute()
        assert root in path.resolve().parents, f"{path} is outside {root}"
    assert "sudo" not in reset
    assert "systemctl" not in reset
    command = sc._remote_reset_cmd(dirs, reset, guarded=guarded)
    if guarded:
        assert command.count('"/proc"/') == 1
        command = command.replace('"/proc"/', f'"{proc}"/')
    return _run([shell, "-c", command], tmp_path, env=env)


@BY_CASE
def test_python_rule(argv: list[bytes], expected: bool) -> None:
    assert sc.is_build_process(argv) is expected


@BY_CASE
def test_script_over_stdin(tmp_path: Path, argv: list[bytes], expected: bool) -> None:
    script = sc.build_probe_script(str(_fake_proc(tmp_path / "proc", argv)))

    out = _run(["bash", "-s"], tmp_path, stdin=script)

    assert (out.returncode, out.stderr) == (0, "")
    status, command = sc.parse_build_probe(out.stdout)
    assert status == ("running" if expected else "idle"), out.stdout
    if expected:
        shown = b" ".join(argv).decode(errors="replace")
        assert command == shown.split("\n")[0]


@pytest.mark.parametrize("shell", SHELLS)
@BY_CASE
def test_script_as_login_shell_argument(
    tmp_path: Path,
    shell: str,
    argv: list[bytes],
    expected: bool,
) -> None:
    script = sc.build_probe_script(str(_fake_proc(tmp_path / "proc", argv)))

    out = _run([shell, "-c", f"bash -c {shlex.quote(script)}"], tmp_path)

    assert out.stderr == ""
    assert sc.parse_build_probe(out.stdout)[0] == ("running" if expected else "idle"), out.stdout


def test_script_forgets_a_pending_option_value_at_the_next_process(tmp_path: Path) -> None:
    proc = _fake_proc(tmp_path / "proc", BUSY)
    (proc / "70").mkdir()
    (proc / "70" / "cmdline").write_bytes(b"python3\0-W\0")

    out = _run(["bash", "-s"], tmp_path, stdin=sc.build_probe_script(str(proc)))

    assert sc.parse_build_probe(out.stdout)[0] == "running", out.stdout


def test_script_has_no_backslash_and_no_single_quote() -> None:
    assert not set("\\'") & set(sc.build_probe_script())


def test_script_that_reads_no_process_is_unknown(tmp_path: Path) -> None:
    (tmp_path / "proc").mkdir()

    out = _run(["bash", "-s"], tmp_path, stdin=sc.build_probe_script(str(tmp_path / "proc")))

    assert out.stdout == "bakar-build: unknown\n"


@pytest.mark.parametrize(("argv", "answer"), [([b"bash"], "unknown"), (BUSY, "running")])
def test_script_that_cannot_read_process_one(tmp_path: Path, argv: list[bytes], answer: str) -> None:
    """Hidden processes of other users make "no build found" unknown; a found one still counts."""
    proc = _fake_proc(tmp_path / "proc", argv)
    (proc / "1" / "cmdline").unlink()

    out = _run(["bash", "-s"], tmp_path, stdin=sc.build_probe_script(str(proc)))

    assert sc.parse_build_probe(out.stdout)[0] == answer, out.stdout


def test_script_without_mapfile_is_unknown(tmp_path: Path) -> None:
    proc = _fake_proc(tmp_path / "proc", BUSY)

    out = _run(["bash", "-s"], tmp_path, stdin=sc.build_probe_script(str(proc)), env=NO_MAPFILE)

    assert out.stdout == "bakar-build: unknown\n"


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        ("bakar-build: idle\n", ("idle", "")),
        ("Welcome\nbakar-build: idle\n", ("idle", "")),
        ("bakar-build: running python3 /ws/bitbake x\n", ("running", "python3 /ws/bitbake x")),
        ("bakar-build: running a bitbake\nbakar-build: idle\n", ("running", "a bitbake")),
        ("bakar-build: idle\nbakar-build: running bitbake\n", ("running", "bitbake")),
        ("bakar-build: unknown\n", ("unknown", "")),
        ("bakar-build: unknown\nbakar-build: idle\n", ("unknown", "")),
        ("bakar-build: idle\nbakar-build: idle\n", ("unknown", "")),
        ("bakar-build: idle \n", ("unknown", "")),
        ("bakar-build: idle\nbakar-build:\n", ("unknown", "")),
        ("Welcome bakar-build: idle\n", ("unknown", "")),
        ("bakar-build: id", ("unknown", "")),
        ("", ("unknown", "")),
        ("bash: command not found\n", ("unknown", "")),
    ],
)
def test_parse_build_probe(stdout: str, expected: tuple[str, str]) -> None:
    assert sc.parse_build_probe(stdout) == expected


@pytest.mark.parametrize("shell", SHELLS)
def test_reset_leaves_everything_when_a_build_runs(tmp_path: Path, shell: str) -> None:
    build, reset = tmp_path / "build", tmp_path / "reset"
    build.mkdir()

    out = _run_reset(tmp_path, [build], f"touch {reset}", proc=_fake_proc(tmp_path / "proc", BUSY), shell=shell)

    assert out.returncode == 75, out.stderr
    assert build.is_dir()
    assert not reset.exists()


@pytest.mark.parametrize("env", [None, NO_MAPFILE], ids=["no process", "no mapfile"])
def test_reset_leaves_everything_when_it_cannot_tell(tmp_path: Path, env: dict[str, str] | None) -> None:
    build, reset, proc = tmp_path / "build", tmp_path / "reset", tmp_path / "proc"
    build.mkdir()
    if env is None:
        proc.mkdir()
    else:
        _fake_proc(proc, IDLE)

    out = _run_reset(tmp_path, [build], f"touch {reset}", proc=proc, env=env)

    assert out.returncode == 76, out.stderr
    assert build.is_dir()
    assert not reset.exists()


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("name", ["build", "a b; exit 3", "it's", "$HOME", r"two\\back", r"quote\'d"])
def test_reset_removes_the_named_directory(tmp_path: Path, shell: str, name: str) -> None:
    build, other, reset = tmp_path / "ws" / name, tmp_path / "ws" / "other", tmp_path / "reset"
    (build / "tmp").mkdir(parents=True)
    other.mkdir()

    out = _run_reset(tmp_path, [build], f"touch {reset}", proc=_fake_proc(tmp_path / "proc", IDLE), shell=shell)

    assert (out.returncode, out.stderr) == (0, "")
    assert not build.exists()
    assert other.is_dir()
    assert reset.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
@pytest.mark.parametrize("guarded", [True, False])
def test_reset_reports_a_directory_it_could_not_remove(tmp_path: Path, guarded: bool) -> None:
    stuck, second, reset = tmp_path / "locked" / "build", tmp_path / "build-2", tmp_path / "reset"
    stuck.mkdir(parents=True)
    second.mkdir()
    proc = _fake_proc(tmp_path / "proc", IDLE)
    stuck.parent.chmod(0o500)
    try:
        out = _run_reset(tmp_path, [stuck, second], f"touch {reset}", proc=proc, guarded=guarded)
    finally:
        stuck.parent.chmod(0o700)

    assert out.returncode == 1
    assert stuck.is_dir()
    assert not second.exists()
    assert reset.exists(), "the server reset runs in any case"


@pytest.mark.parametrize("guarded", [True, False])
@pytest.mark.parametrize("reset", ["exit 75", "exit 76", "false && true", "true && (exit 75)"])
def test_failed_server_reset_exits_1(tmp_path: Path, reset: str, guarded: bool) -> None:
    build = tmp_path / "build"
    build.mkdir()

    out = _run_reset(tmp_path, [build], reset, proc=_fake_proc(tmp_path / "proc", IDLE), guarded=guarded)

    assert out.returncode == 1
    assert not build.exists()


def test_unguarded_reset_does_not_scan() -> None:
    """``--force`` resets a node whatever runs there, so its command holds no scan."""
    assert "/proc" not in sc._remote_reset_cmd([Path("/ws/build")], "true")
