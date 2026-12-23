"""The avocado wrapper: the only module that starts avocado or writes stanza text."""

from __future__ import annotations

import ast
import hashlib
import os
import signal
import stat
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml

from bakar.steps.avocado_cli import (
    AVOCADO_COMMANDS,
    AvocadoConfigError,
    OverlayRepo,
    UrlRepo,
    project_config,
    render_overlay_stanza,
    render_url_stanza,
    run_avocado_commands,
)

if TYPE_CHECKING:
    from collections.abc import Generator

pytestmark = pytest.mark.unit

SRC_ROOT = Path(__file__).resolve().parent.parent / "src" / "bakar"
WRAPPER = SRC_ROOT / "steps" / "avocado_cli.py"


def _stub(bin_dir: Path, log: Path, *, fail_on: str | None = None) -> None:
    """Install a stub ``avocado`` that records ``<subcommand> <cwd>`` per call."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / "avocado"
    exe.write_text(
        f'#!/bin/sh\necho "$1 $(pwd)" >> "{log}"\nif [ "$1" = "{fail_on or ""}" ]; then exit 3; fi\nexit 0\n',
        encoding="utf-8",
    )
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)


def _calls(log: Path) -> list[tuple[str, str]]:
    if not log.exists():
        return []
    # tuple(line.split(' ', 1)) is tuple[str, ...]; the annotation says a pair.
    return [tuple(line.split(" ", 1)) for line in log.read_text().splitlines()]  # ty: ignore[invalid-explicit-return]


def _holds_avocado_literal(node: ast.AST) -> bool:
    if not isinstance(node, ast.List | ast.Tuple):
        return False
    return any(isinstance(e, ast.Constant) and e.value == "avocado" for e in node.elts)


def test_only_wrapper_spawns_avocado() -> None:
    offenders = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        if path == WRAPPER:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        # ast.walk yields ast.AST, which does not declare lineno.
        offenders += [f"{path.relative_to(SRC_ROOT)}:{n.lineno}" for n in ast.walk(tree) if _holds_avocado_literal(n)]  # ty: ignore[missing-attribute]
    assert offenders == []
    wrapper_tree = ast.parse(WRAPPER.read_text(encoding="utf-8"))
    assert any(_holds_avocado_literal(n) for n in ast.walk(wrapper_tree))


def test_stanza_has_one_entry_per_non_empty_repo_with_relative_paths(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    delta = tmp_path / "delta"
    project.mkdir()
    repos = [
        OverlayRepo(name="delta-target", path=delta / "target", stages=("rootfs",), package_count=2),
        OverlayRepo(name="delta-sdk", path=delta / "sdk", stages=("sdk",), package_count=0),
        OverlayRepo(name="delta-ext", path=delta / "ext", stages=("ext", "runtime"), package_count=1),
    ]
    text = render_overlay_stanza(project, repos)
    assert text == (
        "repos:\n"
        "  delta-target:\n"
        "    path: ../delta/target\n"
        "    stages: [rootfs]\n"
        "  delta-ext:\n"
        "    path: ../delta/ext\n"
        "    stages: [ext, runtime]\n"
    )


def test_stanza_parses_as_a_map_keyed_by_feed_name(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    repos = [
        OverlayRepo(name="delta-target", path=tmp_path / "d" / "t", stages=("rootfs", "runtime"), package_count=1),
        OverlayRepo(name="delta-sdk", path=tmp_path / "d" / "s", stages=("sdk",), package_count=3),
    ]
    assert yaml.safe_load(render_overlay_stanza(project, repos)) == {
        "repos": {
            "delta-target": {"path": "../d/t", "stages": ["rootfs", "runtime"]},
            "delta-sdk": {"path": "../d/s", "stages": ["sdk"]},
        }
    }


def _url_repos() -> list[UrlRepo]:
    return [
        UrlRepo(
            name="delta-target", url="http://127.0.0.1:8080/2026/edge/target/m", stages=("rootfs",), package_count=2
        ),
        UrlRepo(name="delta-sdk", url="http://127.0.0.1:8080/2026/edge/sdk/m", stages=("sdk",), package_count=0),
        UrlRepo(name="delta-ext", url="http://h:9/x", stages=("ext", "runtime"), package_count=1),
    ]


def test_url_stanza_exact_output_skips_empty_repos() -> None:
    assert render_url_stanza(_url_repos()) == (
        "repos:\n"
        "  delta-target:\n"
        "    url: http://127.0.0.1:8080/2026/edge/target/m\n"
        "    stages: [rootfs]\n"
        "  delta-ext:\n"
        "    url: http://h:9/x\n"
        "    stages: [ext, runtime]\n"
    )


def test_url_stanza_parses_as_a_map_keyed_by_feed_name() -> None:
    assert yaml.safe_load(render_url_stanza(_url_repos())) == {
        "repos": {
            "delta-target": {"url": "http://127.0.0.1:8080/2026/edge/target/m", "stages": ["rootfs"]},
            "delta-ext": {"url": "http://h:9/x", "stages": ["ext", "runtime"]},
        }
    }


def test_url_stanza_is_empty_when_every_repo_is_empty() -> None:
    assert render_url_stanza([UrlRepo(name="a", url="http://h", stages=("t",), package_count=0)]) == ""


def test_stanza_is_empty_when_every_repo_is_empty(tmp_path: Path) -> None:
    repos = [OverlayRepo(name="a", path=tmp_path / "a", stages=("target",), package_count=0)]
    assert render_overlay_stanza(tmp_path, repos) == ""


def test_commands_run_in_order_in_project_dir_and_leave_config_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    config = project / "avocado.yaml"
    config.write_text("distro:\n  release: 2024\n", encoding="utf-8")
    before = hashlib.sha256(config.read_bytes()).hexdigest()
    log = tmp_path / "log"
    _stub(tmp_path / "bin", log)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")

    result = run_avocado_commands(project, timeout=30)

    assert result.ok is True
    assert result.failed_command is None
    assert _calls(log) == [(c, str(project)) for c in ("unlock", "install", "build")]
    assert AVOCADO_COMMANDS == ("unlock", "install", "build")
    assert hashlib.sha256(config.read_bytes()).hexdigest() == before


def test_first_failure_stops_the_sequence_and_names_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    log = tmp_path / "log"
    _stub(tmp_path / "bin", log, fail_on="unlock")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")

    result = run_avocado_commands(project, timeout=30)

    assert result.ok is False
    assert result.failed_command == "unlock"
    assert result.returncode == 3
    assert [c for c, _ in _calls(log)] == ["unlock"]


def test_missing_executable_is_a_failure_not_an_exception(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    result = run_avocado_commands(tmp_path, timeout=30)
    assert result.ok is False
    assert result.failed_command == "unlock"
    assert result.returncode != 0


def test_timeout_kills_the_command_and_reports_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / "avocado"
    exe.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")

    result = run_avocado_commands(tmp_path, timeout=0.2, grace=0.2)

    assert result.ok is False
    assert result.failed_command == "unlock"
    assert result.timed_out is True


_AWKWARD = ["a: b", "has #hash", "it's", "-lead", "", "x:", "true", "123", "tab\there", "[x]", "@at", "100%"]


@pytest.mark.parametrize("awkward", _AWKWARD)
def test_overlay_stanza_round_trips_awkward_paths(tmp_path: Path, awkward: str) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    target = project / awkward if awkward else project / "plain"
    repos = [OverlayRepo(name="d", path=target, stages=("rootfs",), package_count=1)]
    parsed = yaml.safe_load(render_overlay_stanza(project, repos))
    assert parsed["repos"]["d"]["path"] == os.path.relpath(target, project)
    assert parsed["repos"]["d"]["stages"] == ["rootfs"]


@pytest.mark.parametrize("awkward", _AWKWARD)
def test_url_stanza_round_trips_awkward_urls(awkward: str) -> None:
    repos = [UrlRepo(name="d", url=awkward, stages=("sdk",), package_count=1)]
    assert yaml.safe_load(render_url_stanza(repos))["repos"]["d"]["url"] == awkward


def test_plain_paths_stay_unquoted(tmp_path: Path) -> None:
    repos = [OverlayRepo(name="d", path=tmp_path / "d" / "t", stages=("rootfs",), package_count=1)]
    assert "    path: ../d/t\n" in render_overlay_stanza(tmp_path / "proj", repos)


@contextmanager
def _sigint_once_written(pidfile: Path) -> Generator[None]:
    """Send this process SIGINT once the stub has written its pid to ``pidfile``."""

    def interrupt_once_running() -> None:
        for _ in range(200):
            if pidfile.exists() and pidfile.read_text().strip():
                break
            time.sleep(0.05)
        os.kill(os.getpid(), signal.SIGINT)

    # A SIGINT ignored at interpreter start (nohup, background shell) leaves
    # Python without its KeyboardInterrupt handler, so install it explicitly.
    # A background job from fish also starts with SIGINT blocked in the signal
    # mask, which survives exec and is never delivered, so unblock it too.
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    old_mask = signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT})
    try:
        threading.Thread(target=interrupt_once_running, daemon=True).start()
        yield
    finally:
        signal.signal(signal.SIGINT, previous)
        signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)


def test_keyboard_interrupt_terminates_the_child_group_and_reraises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pidfile = tmp_path / "pid"
    exe = bin_dir / "avocado"
    exe.write_text(f'#!/bin/sh\necho $$ > "{pidfile}"\nsleep 30\n', encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")

    with _sigint_once_written(pidfile), pytest.raises(KeyboardInterrupt):
        run_avocado_commands(tmp_path, timeout=30, grace=1)

    child = int(pidfile.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)


def _script(bin_dir: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    """Put a ``/bin/sh`` stub named ``avocado`` with ``body`` first on PATH."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / "avocado"
    exe.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")


def test_project_config_returns_the_composed_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    config = project / "avocado.yaml"
    config.write_text("not: [parsed\n", encoding="utf-8")
    log = tmp_path / "log"
    _script(
        tmp_path / "bin",
        monkeypatch,
        # Field 6 of /proc/<pid>/stat is the session id.
        f'echo "$*|$(pwd)|$MARKER|$$|$(cut -d" " -f6 /proc/$$/stat)" > "{log}"\n'
        'echo "warming up" >&2\n'
        """echo '{"default_target": "m", "detail": {"sdk": {}}}'""",
    )
    monkeypatch.setenv("MARKER", "from-caller")

    assert project_config(project) == {"default_target": "m", "detail": {"sdk": {}}}

    argv, cwd, marker, pid, sid = log.read_text().strip().split("|")
    assert argv == "config show --detail --output json"
    assert cwd == str(project)
    assert marker == "from-caller"
    assert sid == pid
    assert config.read_text(encoding="utf-8") == "not: [parsed\n"


def test_project_config_without_avocado_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    with pytest.raises(AvocadoConfigError, match="not on the search path"):
        project_config(tmp_path)


def test_project_config_in_a_missing_directory_does_not_blame_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _script(tmp_path / "bin", monkeypatch, "echo '{}'")
    with pytest.raises(AvocadoConfigError, match="could not start") as caught:
        project_config(tmp_path / "gone")
    assert "search path" not in str(caught.value)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            "echo 'Error: first' >&2; echo 'no such target' >&2; echo >&2; exit 2",
            "avocado config show failed: no such target",
        ),
        ("echo 'only on stdout'; exit 1", "avocado config show failed: only on stdout"),
        ("exit 4", "avocado config show failed: exit status 4"),
        (f"echo '{'x' * 400}' >&2; exit 1", f"avocado config show failed: {'x' * 300}"),
        ("echo '{}'; echo boom >&2; exit 1", "avocado config show failed: boom"),
        ("exit 0", "avocado config show printed no JSON object"),
        ("echo 'not json'", "avocado config show printed no JSON object"),
        ("echo '[1]'", "avocado config show printed no JSON object"),
    ],
)
def test_project_config_failures_have_one_line_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, expected: str
) -> None:
    _script(tmp_path / "bin", monkeypatch, body)
    with pytest.raises(AvocadoConfigError) as caught:
        project_config(tmp_path)
    assert str(caught.value) == expected


def test_project_config_timeout_ends_the_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pidfile = tmp_path / "pid"
    _script(tmp_path / "bin", monkeypatch, f'echo $$ > "{pidfile}"\nsleep 30')

    with pytest.raises(AvocadoConfigError, match="no answer within 2s"):
        project_config(tmp_path, timeout=2)

    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)


def test_project_config_keyboard_interrupt_ends_the_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pidfile = tmp_path / "pid"
    _script(tmp_path / "bin", monkeypatch, f'echo $$ > "{pidfile}"\nsleep 30')

    with _sigint_once_written(pidfile), pytest.raises(KeyboardInterrupt):
        project_config(tmp_path, timeout=20)

    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)
