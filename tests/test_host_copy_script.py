"""The scripts that find, install and run a copy of bakar on another host.

Every script runs through ``bash -s``, as ssh delivers it, with a HOME below
``tmp_path``, a PATH that holds only the tools a test names, and a stub ``uv``
that unpacks the wheel into a real virtual environment.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

import bakar
from bakar.self_package import SelfPackage
from bakar.steps import host_copy_script
from bakar.steps.host_copy_script import (
    COPY_LOCK_FD,
    COPY_MARKER,
    EXIT_COPY_BUSY,
    EXIT_COPY_GONE,
    EXIT_COPY_MISMATCH,
    EXIT_NO_COPY_LOCK,
    HOST_OWN,
    HostBakar,
    copy_lock_path,
    install_script,
    probe_script,
)
from bakar.steps.layer_delivery_remote import build_guard, build_lock_path

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(shutil.which("flock") is None, reason="needs flock"),
]

MINOR = f"{sys.version_info.major}.{sys.version_info.minor}"
MARKER = json.dumps({"key": "k", "label": 'it\'s "$HOME" `x`'})
TOOLS = ("bash", "sh", "flock", "base64", "mkdir", "mv", "git")

# STUB_MODE: ok, fail (after the environment exists), wrong (a dependency version
# nobody asked for), extra (a package nobody asked for).
STUB_UV = f"""\
#!{sys.executable}
import json, os, pathlib, sys, zipfile

def fd(number):
    try:
        return os.readlink(f"/proc/self/fd/{{number}}")
    except OSError:
        return None

args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps({{"args": args, "stdin": fd(0), "lock": fd(6)}}) + "\\n")
if args[:2] == ["python", "find"]:
    print("/usr/bin/some-python")
    sys.exit(int(os.environ.get("STUB_FIND", "0")))

mode = os.environ.get("STUB_MODE", "ok")
env = pathlib.Path(os.environ["UV_TOOL_DIR"], "bakar")
launchers = pathlib.Path(os.environ["UV_TOOL_BIN_DIR"])
site = env / "lib" / "python{MINOR}" / "site-packages"
for directory in (env / "bin", launchers, site):
    directory.mkdir(parents=True, exist_ok=True)
base = pathlib.Path({str(Path(sys.executable).resolve())!r})
(env / "pyvenv.cfg").write_text(f"home = {{base.parent}}\\ninclude-system-site-packages = false\\n")
python = env / "bin" / "python"
python.unlink(missing_ok=True)
python.symlink_to(base)
if mode == "fail":
    sys.exit("error: no solution found")
zipfile.ZipFile(args[-1]).extractall(site)
pins = pathlib.Path(args[args.index("--constraints") + 1]).read_text().split()
if mode == "wrong":
    pins[-1] = pins[-1].split("==")[0] + "==0.0.1"
if mode == "extra":
    pins.append("surprise==1.0")
for pin in pins:
    name, version = pin.split("==")
    # Without a version in its name, a reinstall overwrites it as uv would replace it.
    info = site / f"{{name.replace('-', '_')}}.dist-info"
    info.mkdir(exist_ok=True)
    # The name as many packages spell it; the comparison has to normalise it.
    spelled = name.replace("-", "_").title()
    (info / "METADATA").write_text(f"Metadata-Version: 2.4\\nName: {{spelled}}\\nVersion: {{version}}\\n")
launcher = launchers / "bakar"
launcher.write_text("#!/bin/sh\\necho copy bakar\\n")
launcher.chmod(0o755)
"""


@dataclass
class Result:
    returncode: int
    stdout: str
    stderr: str


@dataclass
class Host:
    """A pretend build host below ``base``."""

    base: Path
    env: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.home = self.base / "the home's dir"
        self.home.mkdir(parents=True)
        self.bin = self.base / "host-bin"
        self.bin.mkdir()
        for tool in TOOLS:
            found = shutil.which(tool)
            assert found, f"the test machine has no {tool}"
            (self.bin / tool).symlink_to(found)
        self.program("uv", STUB_UV)
        self.program("bakar", "#!/bin/sh\necho own bakar\n")
        self.log = self.base / "uv.log"
        self.env = {
            "HOME": str(self.home),
            "PATH": str(self.bin),
            "STUB_LOG": str(self.log),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
        }

    @property
    def root(self) -> Path:
        return self.home / ".local/share/bakar/dispatch"

    def program(self, name: str, text: str) -> None:
        (self.bin / name).write_text(text)
        (self.bin / name).chmod(0o755)

    def start(self, script: str, **env: str) -> subprocess.Popen[str]:
        """Start ``script`` in a session of its own, with its output in files."""
        with (self.base / "out").open("w") as out, (self.base / "err").open("w") as err:
            process = subprocess.Popen(
                [shutil.which("bash") or "bash", "-s"],
                stdin=subprocess.PIPE,
                stdout=out,
                stderr=err,
                env=self.env | env,
                cwd=self.base,
                text=True,
                start_new_session=True,
            )
        assert process.stdin is not None
        process.stdin.write(script)
        process.stdin.close()
        return process

    def finish(self, process: subprocess.Popen[str]) -> Result:
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            raise
        return Result(process.returncode, (self.base / "out").read_text(), (self.base / "err").read_text())

    def run(self, script: str, **env: str) -> Result:
        return self.finish(self.start(script, **env))

    def uv_calls(self, *command: str) -> list[dict]:
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        calls = [json.loads(line) for line in lines]
        return [call for call in calls if tuple(call["args"][: len(command)]) == command]


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


def _package(extra: bytes = b"") -> SelfPackage:
    init = Path(bakar.__file__).read_bytes() + extra
    files = [("__init__.py", init), ("overlays/o.bbclass", b"FOO = 'a'\n")]
    return SelfPackage(
        label="bakar 1.0",
        identity=bakar.identity_of(files),
        python=MINOR,
        pins=("click==8.4", "typing-extensions==4.15"),
        dist_version="1.0",
        files=tuple(files),
        metadata=b"Metadata-Version: 2.4\nName: bakar\nVersion: 1.0\n",
        entry_points=b"[console_scripts]\nbakar = bakar.cli:main\n",
    )


def _copy(host: Host, package: SelfPackage) -> Path:
    return host.root / package.key


def _install(host: Host, package: SelfPackage, **env: str) -> Result:
    return host.run(install_script(str(_copy(host, package)), package, MARKER), **env)


def _probe(host: Host, package: SelfPackage, **env: str) -> dict[str, list[str]]:
    result = host.run(probe_script(package.key, package.python), **env)
    assert (result.returncode, result.stderr) == (0, "")
    answer: dict[str, list[str]] = {}
    for line in result.stdout.splitlines():
        name, _, value = line.partition("=")
        answer.setdefault(name, []).append(value)
    return answer


def _tree(directory: Path) -> list[str]:
    return sorted(str(path.relative_to(directory)) for path in directory.rglob("*"))


def _is_free(lock: str) -> bool:
    return subprocess.run(["flock", "-n", "-x", lock, "true"], check=False).returncode == 0


def _wait_for(condition: Callable[[], object], what: str) -> None:
    deadline = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.01)


def _dangle(copy: Path) -> None:
    """Do to ``copy`` what a system upgrade does that removes its Python."""
    python = copy / "tools/bakar/bin/python"
    python.unlink()
    python.symlink_to("/nonexistent/python")


# -- the bakar a script runs ---------------------------------------------------


def test_the_hosts_own_bakar_adds_nothing() -> None:
    assert HostBakar() == HOST_OWN
    assert HOST_OWN.path_lines() == []
    assert HOST_OWN.lock_lines() == []
    assert HOST_OWN.script("cd /x && bakar ps") == "cd /x && bakar ps\n"
    assert HOST_OWN.command == "bakar"


def test_a_copy_is_named_by_its_launcher() -> None:
    assert HostBakar("/d/abc").command == "/d/abc/bin/bakar"
    assert copy_lock_path("/d/abc") == "/d/.abc.lock"


def test_numbers_that_other_modules_rely_on() -> None:
    assert COPY_LOCK_FD == 6
    assert (EXIT_COPY_GONE, EXIT_NO_COPY_LOCK, EXIT_COPY_BUSY, EXIT_COPY_MISMATCH) == (11, 12, 13, 14)


def test_a_command_runs_from_the_copy_and_only_the_launcher_is_added_to_path(host: Host) -> None:
    package = _package()
    assert _install(host, package).returncode == 0
    copy = _copy(host, package)
    result = host.run(HostBakar(str(copy)).script("bakar; printf '%s\\n' \"$PATH\"; exit 5"))
    assert (result.returncode, result.stderr) == (5, "")
    assert result.stdout.splitlines() == ["copy bakar", f"{copy}/bin:{host.bin}"]


@pytest.mark.parametrize("damage", ["marker", "interpreter", "everything"])
def test_no_bakar_starts_from_a_copy_that_is_gone(host: Host, damage: str) -> None:
    package = _package()
    _install(host, package)
    copy = _copy(host, package)
    match damage:
        case "marker":
            (copy / COPY_MARKER).unlink()
        case "interpreter":
            _dangle(copy)
        case _:
            host.root.rename(host.base / "removed")
    result = host.run(HostBakar(str(copy)).script("bakar"))
    assert (result.returncode, result.stdout) == (EXIT_COPY_GONE, "")
    assert result.stderr == f"bakar: the copy {copy} is gone; run the command again\n"


def test_no_bakar_starts_when_the_copy_goes_away_during_the_wait_for_the_lock(host: Host) -> None:
    package = _package()
    _install(host, package)
    copy = _copy(host, package)
    lock = Path(copy_lock_path(str(copy)))
    waiting = re.compile(rf"->.*:{lock.stat().st_ino} ")
    with lock.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        process = host.start(HostBakar(str(copy)).script("bakar"))
        _wait_for(lambda: waiting.search(Path("/proc/locks").read_text()), "the script to ask for the lock")
        (copy / COPY_MARKER).unlink()
    result = host.finish(process)
    assert (result.returncode, result.stdout) == (EXIT_COPY_GONE, "")
    assert result.stderr == f"bakar: the copy {copy} is gone; run the command again\n"


def test_a_copy_without_its_launcher_is_not_ready(host: Host) -> None:
    package = _package()
    assert _install(host, package).returncode == 0
    copy = _copy(host, package)
    (copy / "bin/bakar").unlink()

    assert _probe(host, package)["BAKAR_COPY"] == ["absent"]
    result = host.run(HostBakar(str(copy)).script("bakar"))
    assert (result.returncode, result.stdout) == (EXIT_COPY_GONE, "")

    assert _install(host, package).returncode == 0
    assert host.run(HostBakar(str(copy)).script("bakar")).stdout == "copy bakar\n"


@pytest.mark.parametrize("cause", ["held", "cannot be opened"])
def test_no_bakar_starts_without_the_lock(host: Host, cause: str) -> None:
    package = _package()
    _install(host, package)
    copy = _copy(host, package)
    lock = Path(copy_lock_path(str(copy)))
    script = HostBakar(str(copy)).script("bakar")
    assert script.count("-w 60 ") == 1
    script = script.replace("-w 60 ", "-w 0.1 ")
    if cause == "held":
        with lock.open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            result = host.run(script)
    else:
        lock.unlink()
        lock.mkdir()
        result = host.run(script)
    assert (result.returncode, result.stdout) == (EXIT_NO_COPY_LOCK, "")
    assert result.stderr.startswith(f"bakar: the copy {copy} ")
    assert result.stderr.count("\n") == 1


def test_the_lock_file_is_opened_read_write() -> None:
    """NFSv4 refuses a shared lock on a descriptor that is open for writing only."""
    lines = HostBakar("/srv/dispatch/0123456789abcdef").lock_lines()

    assert any(f"exec {COPY_LOCK_FD}<>" in line for line in lines)


def test_the_lock_lines_also_work_as_one_line(host: Host) -> None:
    """The payload of a user unit joins them with ``; ``."""
    package = _package()
    _install(host, package)
    lines = HostBakar(str(_copy(host, package))).lock_lines()
    assert host.run(f"( {'; '.join(lines)}; echo held )\n").stdout == "held\n"


def test_both_locks_are_held_while_a_build_runs_under_the_build_guard(host: Host) -> None:
    package = _package()
    _install(host, package)
    copy = _copy(host, package)
    gate = host.base / "gate"
    os.mkfifo(gate)
    (copy / "bin/bakar").write_text(f"#!/bin/sh\necho started\nread -r _ < {shlex.quote(str(gate))}\necho ended\n")

    worktrees = host.base / "worktrees"
    checkout = worktrees / "w" / "meta-avocado"
    git = ["git", "-C", str(checkout), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    checkout.mkdir(parents=True)
    subprocess.run([*git, "init", "-q"], check=True, env=host.env)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True, env=host.env)
    head = subprocess.run([*git, "rev-parse", "HEAD"], check=True, env=host.env, capture_output=True, text=True)
    guard = build_guard(worktree_root=str(worktrees), name="w", commit=head.stdout.strip())

    process = host.start(HostBakar(str(copy)).script(f"exec {guard} bakar build"))
    locks = (copy_lock_path(str(copy)), build_lock_path(str(worktrees), "w"))
    try:
        _wait_for(lambda: (host.base / "out").read_text() == "started\n", "the build to start")
        assert [_is_free(lock) for lock in locks] == [False, False]
        with gate.open("w") as release:
            release.write("go\n")
    except BaseException:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        raise
    result = host.finish(process)
    assert (result.returncode, result.stdout) == (0, "started\nended\n")
    assert [_is_free(lock) for lock in locks] == [True, True]


# -- the look ------------------------------------------------------------------


def test_probe_of_a_host_that_can_install_changes_nothing(host: Host) -> None:
    package = _package()
    assert _probe(host, package) == {"BAKAR_COPY_ROOT": [str(host.root)], "BAKAR_COPY": ["absent"]}
    assert _tree(host.home) == []
    (call,) = host.uv_calls()
    assert call["args"] == ["python", "find", "--no-cache", "--no-project", "--system", "--no-python-downloads", MINOR]
    assert call["stdin"] == "/dev/null"


def test_probe_uses_the_data_directory_of_the_host(host: Host) -> None:
    answer = _probe(host, _package(), XDG_DATA_HOME="/data dir")
    assert answer["BAKAR_COPY_ROOT"] == ["/data dir/bakar/dispatch"]


def test_probe_of_a_ready_copy_asks_uv_nothing(host: Host) -> None:
    package = _package()
    _install(host, package)
    host.log.unlink()
    assert _probe(host, package) == {"BAKAR_COPY_ROOT": [str(host.root)], "BAKAR_COPY": ["ready"]}
    assert host.uv_calls() == []


@pytest.mark.parametrize("missing", [("uv",), ("flock",), ("base64",), ("uv", "flock", "base64")])
def test_probe_names_each_missing_tool(host: Host, missing: tuple[str, ...]) -> None:
    for tool in missing:
        (host.bin / tool).unlink()
    answer = _probe(host, _package())
    assert answer["BAKAR_COPY"] == ["absent"]
    assert answer["BAKAR_MISSING"] == list(missing)


def test_probe_names_a_missing_python(host: Host) -> None:
    answer = _probe(host, _package(), STUB_FIND="2")
    assert answer["BAKAR_COPY"] == ["absent"]
    assert answer["BAKAR_MISSING"] == [f"python{MINOR}"]


def test_probe_of_a_copy_with_a_dangling_interpreter_says_absent(host: Host) -> None:
    package = _package()
    _install(host, package)
    _dangle(_copy(host, package))
    assert _probe(host, package)["BAKAR_COPY"] == ["absent"]


# -- the install ---------------------------------------------------------------


def test_install_makes_a_ready_copy(host: Host) -> None:
    package = _package()
    result = _install(host, package)
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    copy = _copy(host, package)
    assert sorted(path.name for path in host.root.iterdir()) == sorted([f".{package.key}.lock", package.key])
    assert sorted(path.name for path in copy.iterdir()) == sorted(
        ["bin", "tools", "pins.txt", package.wheel_name, COPY_MARKER]
    )
    assert (copy / package.wheel_name).read_bytes() == package.wheel()
    assert (copy / "pins.txt").read_text().splitlines() == list(package.pins)
    assert (copy / COPY_MARKER).read_text() == f"{MARKER}\n"
    assert _probe(host, package)["BAKAR_COPY"] == ["ready"]


def test_install_calls_uv_without_a_python_download_the_script_or_the_lock(host: Host) -> None:
    package = _package()
    _install(host, package)
    copy = _copy(host, package)
    (call,) = host.uv_calls("tool", "install")
    assert call == {
        "args": [
            *("tool", "install", "--quiet", "--no-progress", "--force", "--no-python-downloads"),
            *("--python", MINOR, "--constraints", f"{copy}/pins.txt", f"{copy}/{package.wheel_name}"),
        ],
        "stdin": "/dev/null",
        "lock": None,
    }


def test_the_comparison_runs_without_the_script_or_the_lock(host: Host) -> None:
    record = host.base / "fds"
    package = _package(
        b"\nimport os\n"
        b"with open(os.environ['FDS'], 'w') as _f:\n"
        b"    _f.write(os.readlink('/proc/self/fd/0') + ' ' + ' '.join(\n"
        b"        os.path.realpath(f'/proc/self/fd/{n}') for n in os.listdir('/proc/self/fd')))\n"
    )
    assert _install(host, package, FDS=str(record)).returncode == 0
    seen = record.read_text()
    assert seen.startswith("/dev/null ")
    assert ".lock" not in seen


def test_install_of_a_ready_copy_does_nothing(host: Host) -> None:
    package = _package()
    _install(host, package)
    before = _tree(host.home)
    host.log.unlink()
    # A build that runs from the copy holds it shared, and must not make this wait.
    with Path(copy_lock_path(str(_copy(host, package)))).open("a") as held:
        fcntl.flock(held, fcntl.LOCK_SH)
        assert _install(host, package).returncode == 0
    assert host.uv_calls() == []
    assert _tree(host.home) == before


def test_install_gives_up_when_the_lock_stays_held(host: Host) -> None:
    package = _package()
    copy = _copy(host, package)
    host.root.mkdir(parents=True)
    with Path(copy_lock_path(str(copy))).open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        result = host.run(install_script(str(copy), package, MARKER, lock_wait_seconds=1))
    assert result.returncode == EXIT_COPY_BUSY
    assert result.stderr.startswith(f"bakar: the copy {copy} ")
    assert host.uv_calls() == []
    assert " -w 60 " in install_script(str(copy), package, MARKER)


def test_the_second_of_two_installs_finds_the_copy_ready(host: Host) -> None:
    package = _package()
    copy = _copy(host, package)
    _install(host, package)
    marker, aside = copy / COPY_MARKER, host.base / "aside"
    marker.rename(aside)
    host.log.unlink()
    lock = Path(copy_lock_path(str(copy)))
    waiting = re.compile(rf"->.*:{lock.stat().st_ino} ")
    with lock.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        process = host.start(install_script(str(copy), package, MARKER))
        _wait_for(lambda: waiting.search(Path("/proc/locks").read_text()), "the install to ask for the lock")
        aside.rename(marker)
    assert host.finish(process).returncode == 0
    assert host.uv_calls() == []


def test_install_survives_a_prune_that_removed_the_directory_during_the_wait(host: Host) -> None:
    package = _package()
    copy = _copy(host, package)
    host.root.mkdir(parents=True)
    lock = Path(copy_lock_path(str(copy)))
    with lock.open("a") as held:
        waiting = re.compile(rf"->.*:{lock.stat().st_ino} ")
        fcntl.flock(held, fcntl.LOCK_EX)
        process = host.start(install_script(str(copy), package, MARKER))
        _wait_for(lambda: waiting.search(Path("/proc/locks").read_text()), "the install to ask for the lock")
        if copy.exists():
            copy.rmdir()
    assert host.finish(process).returncode == 0
    assert _probe(host, package)["BAKAR_COPY"] == ["ready"]


def test_install_that_fails_in_uv_leaves_no_marker(host: Host) -> None:
    package = _package()
    result = _install(host, package, STUB_MODE="fail")
    assert result.returncode not in (0, EXIT_COPY_BUSY, EXIT_COPY_MISMATCH)
    assert "error: no solution found" in result.stderr
    assert not (_copy(host, package) / COPY_MARKER).exists()
    assert _probe(host, package)["BAKAR_COPY"] == ["absent"]


@pytest.mark.parametrize(
    ("mode", "difference"),
    [
        ("wrong", "typing-extensions 0.0.1, expected 4.15"),
        ("extra", "surprise 1.0, expected none"),
    ],
)
def test_install_refuses_other_packages_than_the_running_ones(host: Host, mode: str, difference: str) -> None:
    package = _package()
    result = _install(host, package, STUB_MODE=mode)
    assert result.returncode == EXIT_COPY_MISMATCH
    assert difference in result.stderr
    assert "click" not in result.stderr
    assert _probe(host, package)["BAKAR_COPY"] == ["absent"]


@pytest.mark.parametrize(("changed", "value"), [("identity", "000000000000"), ("python", "3.1")])
def test_install_refuses_other_code_or_another_python(host: Host, changed: str, value: str) -> None:
    package = replace(_package(), **{changed: value})
    result = _install(host, package)
    assert result.returncode == EXIT_COPY_MISMATCH
    assert f"expected {value}" in result.stderr
    assert _probe(host, package)["BAKAR_COPY"] == ["absent"]


@pytest.mark.parametrize(("mode", "status"), [("fail", 1), ("wrong", EXIT_COPY_MISMATCH)])
def test_a_stale_marker_does_not_vouch_for_a_failed_reinstall(host: Host, mode: str, status: int) -> None:
    """uv recreates the interpreter, which alone would make the old marker count again."""
    package = _package()
    _install(host, package)
    copy = _copy(host, package)
    _dangle(copy)
    assert _install(host, package, STUB_MODE=mode).returncode == status
    assert os.access(copy / "tools/bakar/bin/python", os.X_OK)
    assert not (copy / COPY_MARKER).exists()
    assert (copy / f"{COPY_MARKER}.old").exists()
    assert _probe(host, package)["BAKAR_COPY"] == ["absent"]
    assert _install(host, package).returncode == 0
    assert _probe(host, package)["BAKAR_COPY"] == ["ready"]


def test_install_stops_when_a_stale_marker_cannot_be_put_aside(host: Host) -> None:
    package = _package()
    _install(host, package)
    copy = _copy(host, package)
    _dangle(copy)
    host.log.unlink()
    (host.bin / "mv").unlink()
    host.program("mv", "#!/bin/sh\necho no >&2\nexit 1\n")
    assert _install(host, package).returncode == 1
    assert host.uv_calls() == []
    assert _probe(host, package)["BAKAR_COPY"] == ["absent"]


def test_the_module_holds_no_removal_and_adds_no_environment_programs_to_path() -> None:
    source = Path(host_copy_script.__file__).read_text()
    assert not re.search(r"(^|[^a-z])rm -|--delete|git clean|\bunlink\b|\brmdir\b", source, re.MULTILINE)
    assert not re.search(r"PATH=.*tools/bakar/bin", source)
