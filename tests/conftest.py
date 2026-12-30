"""Shared fixtures for the bakar test suite.

Provides hermetic fixtures and sample-content constants consumed by the
Category B logic-module tests (``test_triage``, ``test_workspace``,
``test_layers``) and the Category A command-module tests
(``test_cli_log``, ``test_cli_triage``, etc.).

All fixtures stay rooted in ``tmp_path`` so tests never touch the real
host filesystem. The sample constants intentionally match the parsers
in ``src/bakar``:

- ``MINIMAL_NXP_MANIFEST`` uses ``path=`` and a 40-hex-char ``revision``
  because ``workspace.parse_manifest_pins`` filters on those exact two
  attributes.
- ``SAMPLE_EVENTS_JSONL`` uses ``event``/``step``/``reason`` keys because
  ``run_records.last_run_event`` is given a filter on ``rec.get("event")``
  and ``triage.analyse`` reads ``step``/``reason``.
- ``SAMPLE_KAS_LOG`` includes an ``ERROR: <recipe> do_compile: ...`` line
  matching ``triage._RECIPE_ERROR_RE``.
"""

from __future__ import annotations

import atexit
import contextlib
import gc
import importlib
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest import mock

import pytest
from typer.testing import CliRunner

# git hooks and ``rebase -x`` export the location of the repository they run in,
# and it beats ``git -C <tmp_path>``: fixtures would commit and write config into
# that repository. Dropped at import so module and session fixtures are covered.
for _name in (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CONFIG",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
    "GIT_DIR",
    "GIT_GRAFT_FILE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_NAMESPACE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE",
    "GIT_WORK_TREE",
):
    os.environ.pop(_name, None)

# Record the developer's real home, then point HOME at a throwaway directory
# BEFORE the first ``bakar`` import: several modules compute state locations
# from ``Path.home()`` at import time, and those must land in the session home.
# The value lives in the environment, set once by whichever process imports this
# first (the pytest controller), so xdist workers inherit the real home instead of
# resolving ``Path.home()`` against the session home the controller already set.
os.environ.setdefault("BAKAR_TEST_REAL_HOME", str(Path.home()))
REAL_HOME = Path(os.environ["BAKAR_TEST_REAL_HOME"])
_SESSION_HOME = Path(tempfile.mkdtemp(prefix="bakar-test-home-"))
os.environ["HOME"] = str(_SESSION_HOME)
atexit.register(shutil.rmtree, _SESSION_HOME, ignore_errors=True)
# One root per process (each xdist worker imports this module itself); the
# per-test homes are plain ``mkdtemp`` children of it, so the cost of making one
# does not grow with how many tests already ran, unlike ``mktemp("home")``'s
# numbered-directory scan.
_HOMES_ROOT = Path(tempfile.mkdtemp(prefix="bakar-test-homes-"))
atexit.register(shutil.rmtree, _HOMES_ROOT, ignore_errors=True)

# A CI runner exports COLUMNS and LINES. Rich reads both when a Console is built and
# from then on ignores any later COLUMNS, and the module-level consoles are built by
# the ``bakar`` import below, so the width ``_isolated_home`` sets per test would never
# apply and long temp paths would fold at 80 columns. Dropping both first keeps every
# console following the environment at print time.
os.environ.pop("COLUMNS", None)
os.environ.pop("LINES", None)

# Typer forces a terminal when GITHUB_ACTIONS, FORCE_COLOR or PY_COLORS is set, and NO_COLOR
# only drops colours: bold and dim codes still split ``--container`` into ``-`` + ``-container``
# in captured error output, so plain substring assertions pass locally and fail on the CI
# runner. Typer reads this once, when it first loads its Rich helpers, so set it before any
# command runs.
os.environ["_TYPER_FORCE_DISABLE_TERMINAL"] = "1"

# Environment variables ``_isolated_home`` removes before every test: ones a
# developer's shell may export that point at real paths or change behavior.
# ``BAKAR_``-prefixed names are scrubbed by prefix (see SCRUBBED_ENV_PREFIXES).
SCRUBBED_ENV_NAMES: frozenset[str] = frozenset(
    {
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "XDG_CONFIG_HOME",
        "XDG_STATE_HOME",
        "SSTATE_DIR",
        "DL_DIR",
        "SSTATE_MIRRORS",
        "BUILD_DIR",
        "KAS_CONTAINER_ENGINE",
        "KAS_MACHINE",
        "KAS_TASK",
        "SCCACHE_SERVER_PORT",
        "SCCACHE_ERROR_LOG",
        "SECONDARY_NODES",
        "CLAUDECODE",
        "AVOCADO_TARGET",
        "AVOCADO_DISTRO_RELEASE",
        "AVOCADO_DISTRO_CHANNEL",
        "AVOCADO_RELEASEVER",
        "AVOCADO_SDK_REPO_RELEASE",
        "AVOCADO_DISTRO_ORG",
    }
)
SCRUBBED_ENV_PREFIXES: tuple[str, ...] = ("BAKAR_",)

# Variables src/bakar reads that the fixture deliberately leaves alone, each with why.
PASSTHROUGH_ENV_ALLOWLIST: dict[str, str] = {
    "HOME": "the fixture sets it to the per-test home",
    "PATH": "tests need the host toolchain on PATH; fakes prepend to it",
    "PWD": "the shell's cwd mirror; tests that care chdir or monkeypatch it",
    "CI": "a CI runner exports it and the suite is meant to behave the same there",
    "NPROC": "a diagnostics hint with a safe fallback; tests that read it set it",
    "PYTHONMALLOC": "read to forward the interpreter's own setting to a child process",
    "OECORE_NATIVE_SYSROOT": "host-mode build tests locate the pinned buildtools through it; scrubbing it fails them",
    "RSYNC_RSH": "read to forward to rsync; tests that depend on it set it",
    "XDG_RUNTIME_DIR": "points at the session's runtime dir for systemd-run probes, which are stubbed",
}

import bakar.cli  # noqa: E402, F401 - registers all subcommands on the shared app
from bakar import cache_render  # noqa: E402
from bakar.commands._app import app  # noqa: E402
from bakar.config import BuildConfig  # noqa: E402
from bakar.report import ReportSummary  # noqa: E402
from bakar.setup.actions.base import RunCommand, WriteFile  # noqa: E402
from bakar.setup.profile import HostProfile  # noqa: E402
from bakar.steps import build_ui_render  # noqa: E402

# Test modules load tests/_feed_upstream.py through ``pytest_plugins``. pytest
# rewrites asserts only in plugins registered before they are imported, so
# register the helper here or PytestAssertRewriteWarning fires.
pytest.register_assert_rewrite("tests._feed_upstream")

# Prevent Rich from inserting ANSI escape codes into captured CLI output.
# Without this, --help text arrives with mid-token color resets (e.g.
# "--sstate" + ESC[0m + "-mirror"), breaking plain substring assertions.
os.environ.setdefault("NO_COLOR", "1")

# A prepared-host baseline profile: every knob meets its recommended target,
# docker is installed and the user is in its group. The seven ``test_setup_*``
# suites build on this via ``make_host_profile(**overrides)``, each overriding
# the fields its action reads to simulate a specific gap.
_BASE_HOST_PROFILE: dict[str, Any] = {
    "cpu_count": 8,
    "mem_available_gb": 32.0,
    "disk_free_gb": 400.0,
    "distro_id": "arch",
    "pkg_manager": "pacman",
    "inotify_instances": 8192,
    "inotify_watches": 1048576,
    "swappiness": 10,
}


def make_host_profile(**overrides: Any) -> HostProfile:
    """A prepared-host ``HostProfile`` by default; override fields to simulate gaps."""
    return HostProfile(**{**_BASE_HOST_PROFILE, **overrides})


def run_commands(ops: Sequence[RunCommand | WriteFile]) -> list[RunCommand]:
    """Assert every operation is a ``RunCommand`` and return them as such.

    ``Action.operations()`` returns ``list[RunCommand | WriteFile]``, so a test
    reading ``op.argv`` off the result is asserting the shape as well as the
    contents. Stating that as an assertion keeps the claim checked at runtime
    instead of leaving it implicit in an attribute access that would raise
    ``AttributeError`` on a ``WriteFile``.
    """
    commands = []
    for op in ops:
        assert isinstance(op, RunCommand), f"expected a RunCommand operation, got {op!r}"
        commands.append(op)
    return commands


# Minimal NXP BuildConfig defaults (the imx8mp / 6.6.52 / 5.2-f40 host-mode shape
# duplicated verbatim across the kas-env, diagnostics-host, buildtools-provision,
# eventlog-injection, and run-build-host suites). Callers pass ``workspace=`` and
# override any field whose suite-specific value differs, so every constructed
# config stays field-for-field identical to its former local builder.
_BUILD_CONFIG_DEFAULTS: dict[str, Any] = {
    "bsp_family": "nxp",
    "machine": "imx8mp-var-dart",
    "distro": "fsl-imx-xwayland",
    "image": "core-image-minimal",
    "manifest": "imx-6.6.52-2.2.2.xml",
    "repo_url": "https://example.invalid/repo.git",
    "repo_branch": "imx-6.6.52-2.2.2",
}


def make_build_config(**overrides: Any) -> BuildConfig:
    """A minimal NXP ``BuildConfig``; pass ``workspace=`` plus any field overrides."""
    return BuildConfig(**{**_BUILD_CONFIG_DEFAULTS, **overrides})


# A successful-run ``ReportSummary`` shape shared by the report-command tests
# (``test_report``'s ccache cases, ``test_report_buildhistory``, and
# ``test_report_sstate``). Each site overrides the section-specific fields
# (sstate counts, buildhistory packages, ccache/dist maps) it asserts on, so
# every constructed summary stays field-for-field identical to its former local
# builder. ``layers`` is left to the dataclass ``default_factory`` so each
# summary gets a fresh list.
_REPORT_SUMMARY_DEFAULTS: dict[str, Any] = {
    "run_id": "20260527-100000",
    "status": "success",
    "duration_s": 1845.0,
    "deploy_dir": "/work/build/tmp/deploy/images/imx8mp-var-dart",
    "image_size": 123456,
    "build_revision": None,
}


def make_report_summary(**overrides: Any) -> ReportSummary:
    """A success-run ``ReportSummary``; override any field the test asserts on."""
    return ReportSummary(**{**_REPORT_SUMMARY_DEFAULTS, **overrides})


# Plain-mode glyph icons that must never leak into no-ANSI/no-glyph assertions.
# Shared by test_ci_output_mode.py, test_monitor_plain.py, test_build_ui_plain.py
# (each previously carried its own identical copy of this tuple).
_GLYPHS = (
    build_ui_render._ICON_COMPILE,
    build_ui_render._ICON_FETCH,
    build_ui_render._ICON_CONFIGURE,
    build_ui_render._ICON_PACKAGE,
    build_ui_render._ICON_SETSCENE,
    build_ui_render._ICON_TIMER,
    build_ui_render._ICON_DRIFT,
    # Cache-backend "none" badge glyph (nf-fa-ban) - rendered only in the Rich
    # make_renderable() task table, never in plain_status_line()'s ASCII
    # cache_backend= token.
    cache_render._BACKEND_BAN_GLYPH,
)

# Synthetic `bakar monitor` snapshot + CLI-invocation helper shared by
# test_ci_output_mode.py and test_monitor_plain.py. Carries non-empty
# daemons/running/failures so it exercises both the --json equality check and
# the plain-render field assertions in test_monitor_plain.py.
MONITOR_SNAPSHOT = {
    "run": "20260101-000000",
    "cluster": {
        "reachable": True,
        "error": None,
        "capacity": {"num_servers": 1, "num_cpus": 8, "in_progress": 0, "servers": []},
    },
    "build_daemon": None,
    "ccache": None,
    "daemons": {
        "hashserv": {"url": "ws://h:8686", "running": True},  # nosemgrep
        "prserv": {"host": "h:8585", "running": False},
    },
    "build": {
        "live": True,
        "outcome": None,
        "elapsed_seconds": 61,
        "tasks_done": 10,
        "tasks_total": 100,
        "tasks_remaining": 90,
        "tasks_running": 3,
        "tasks_failed": 1,
        "tasks_setscene_rerun": 2,
        "running": [{"recipe": "foo", "task": "do_compile", "cache_backend": None}],
        "failures": [{"recipe": "bar", "task": "do_install"}],
    },
    "kas_errors": [],
}


def _invoke_monitor(args, tmp_path):
    """Invoke the CLI with monitor-command args against MONITOR_SNAPSHOT."""
    cfg = mock.Mock(runs_dir=tmp_path)
    with (
        mock.patch("bakar.commands.monitor.resolve_global_config", return_value=cfg),
        mock.patch("bakar.commands.monitor._resolve_workspace", return_value=tmp_path),
        mock.patch("bakar.commands.monitor._bsp_from_cwd", return_value="nxp"),
        mock.patch("bakar.commands.monitor._resolve_run_dir", return_value=tmp_path),
        mock.patch("bakar.commands.monitor._daemon_status", return_value={}),
        mock.patch("bakar.commands.monitor._resolve_scheduler_url", return_value=None),
        mock.patch("bakar.commands.monitor._snapshot", return_value=dict(MONITOR_SNAPSHOT)),
        mock.patch("bakar.commands.monitor._recent_kas_errors", return_value=[]),
    ):
        return CliRunner().invoke(app, args)


@pytest.fixture(autouse=True)
def _reset_invocation_cwd():
    """Clear ``_workspace._INVOCATION`` around every test.

    The ``-w`` callback (``_enter_workspace``) records the pre-chdir cwd in the
    module-global ``_INVOCATION`` so ``_bsp_from_cwd`` can read it. Direct
    ``_bsp_from_cwd`` unit tests do not go through the callback, so without this
    reset a prior test's captured cwd leaks into them under ``pytest-randomly``.
    """
    from bakar.commands._helpers import _INVOCATION

    _INVOCATION.clear()
    yield
    _INVOCATION.clear()


@pytest.fixture(autouse=True)
def _reset_routing_env(monkeypatch):
    """Clear the process-wide routing variables around every test.

    ``_resolve_workspace`` sets ``BAKAR_REPO_POLICY=reuse`` in ``os.environ`` when
    it routes a build, and a dispatched build reads ``BAKAR_WORKTREE_BUILD_DIR``.
    A test that routes without isolating them leaks the reuse policy into later
    tests, which then build an overlay their mocks do not expect.
    """
    monkeypatch.delenv("BAKAR_REPO_POLICY", raising=False)
    monkeypatch.delenv("BAKAR_WORKTREE_BUILD_DIR", raising=False)


@pytest.fixture(autouse=True)
def _release_in_use_holds():
    """Drop the process-long whole-run locks a test took, before and after it.

    ``hold_workspace_in_use`` keeps its file open in ``repo_reuse._IN_USE_HELD`` for
    the life of the process, as a build needs. A reuse-policy test that builds
    without releasing it leaves the entry and an open file behind, so a later test
    asserting on the held set sees it under ``pytest-randomly`` order, and the
    interpreter reports the files as unclosed at exit.
    """
    from bakar.steps import repo_reuse

    def _drop() -> None:
        for fh in repo_reuse._IN_USE_HELD.values():
            fh.close()
        repo_reuse._IN_USE_HELD.clear()

    _drop()
    yield
    _drop()


@pytest.fixture(autouse=True)
def _restore_global_options():
    """Restore the root callback's published module globals after every test.

    ``_main_impl`` publishes the parsed global flags as ``_GLOBAL_OPTIONS`` and
    ``_USER_CONFIG`` module globals, so every ``CliRunner().invoke(app, ...)``
    overwrites them for good. Without a restore the last invoking test's flags
    (``--sccache-scheduler``, ``--no-scope``, ``--mold``, ``--host``) leak into
    later tests that read the defaults, depending on ``pytest-randomly`` order.
    """
    import bakar.commands._app as _state

    saved = (_state._GLOBAL_OPTIONS, _state._USER_CONFIG)
    yield
    _state._GLOBAL_OPTIONS, _state._USER_CONFIG = saved


@pytest.fixture(autouse=True)
def _reset_issued_run_ids():
    """Forget the run ids earlier tests issued in this process.

    ``RunLogger`` moves a repeated id a second ahead, so a worker that builds
    many loggers within a second would date a later test's run in the future.
    """
    from bakar import observability

    observability._issued_run_ids.clear()


@pytest.fixture(autouse=True)
def _default_sigint():
    """Give every test a deliverable SIGINT with Python's handler, then restore both.

    A run started with SIGINT ignored (nohup, a background shell) leaves Python
    without the handler that raises ``KeyboardInterrupt``, and a background job
    from fish also starts with the signal blocked. Children inherit both, so the
    interrupt tests fail. Autouse because those tests are spread over several
    modules.
    """
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    old_mask = signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT})
    yield
    signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
    signal.signal(signal.SIGINT, previous)


def home_constants(home: Path) -> list[tuple[str, str, Path]]:
    """Every module-level constant derived from the home, as ``(module, attr, value)``."""
    state = home / ".local" / "state" / "bakar"
    buildtools = home / ".local" / "share" / "bakar" / "buildtools"
    return [
        ("bakar.daemon_log", "STATE_DIR", state),
        ("bakar.central_service", "_STATE_DIR", state),
        ("bakar.sccache_server", "_STATE_DIR", state),
        ("bakar.task_timings", "TIMINGS_DIR", home / ".local/state/bakar/task-timings"),
        ("bakar.task_timings", "DEFAULT_TIMINGS_PATH", home / ".local/state/bakar/task-timings.json"),
        ("bakar.steps.bitbake_override", "DEFAULT_OVERRIDE_REPO", home / "repos" / "personal" / "yocto" / "bitbake"),
        ("bakar.setup.actions.tools", "DEFAULT_BUILDTOOLS_DIR", buildtools),
        ("bakar.setup.plan", "DEFAULT_BUILDTOOLS_DIR", buildtools),
    ]


@pytest.fixture(autouse=True)
def _isolated_home(request, monkeypatch):
    """Give every test a fresh empty home, or the real one under ``real_home``.

    The import-time constants were computed under the session home, so they are
    repointed on every test: at a fresh per-test home normally, back at the
    real home for a ``real_home``-marked test. monkeypatch restores them.
    """
    if request.node.get_closest_marker("real_home"):
        home = REAL_HOME
    else:
        # Variables the developer's shell may export point at real paths; the code
        # under test would create state there (sstate, dl, ccache) if left set.
        for name in SCRUBBED_ENV_NAMES:
            monkeypatch.delenv(name, raising=False)
        # ``build --machine`` sets this one; register it so the value is undone.
        monkeypatch.setenv("KAS_MACHINE", "")
        monkeypatch.delenv("KAS_MACHINE")
        for name in [n for n in os.environ if n.startswith(SCRUBBED_ENV_PREFIXES) and n != "BAKAR_TEST_REAL_HOME"]:
            monkeypatch.delenv(name)
        home = Path(tempfile.mkdtemp(dir=_HOMES_ROOT))
        # git reads identity and commit signing from the developer's global config
        # (home and XDG); give fixtures that run ``git commit`` a neutral one.
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
        # Rich wraps console output at 80 columns when no terminal is attached, and a
        # pytest temp path under a long worker or user name pushes expected text
        # across the wrap point.
        monkeypatch.setenv("COLUMNS", "500")
        for who in ("AUTHOR", "COMMITTER"):
            monkeypatch.setenv(f"GIT_{who}_NAME", "bakar-test")
            monkeypatch.setenv(f"GIT_{who}_EMAIL", "bakar-test@example.invalid")
    monkeypatch.setenv("HOME", str(home))
    for module, attr, value in home_constants(home):
        monkeypatch.setattr(importlib.import_module(module), attr, value)
    return home


@pytest.fixture
def user_config_file() -> Path:
    """Path of the isolated ``$HOME/.config/bakar/config.toml``, parents created."""
    path = Path(os.environ["HOME"]) / ".config" / "bakar" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture(autouse=True)
def _no_user_workspaces(monkeypatch):
    """Route every test through an empty user config unless it injects its own.

    Routing reads ``~/.config/bakar/config.toml``; a real ``[workspaces]`` table
    there would make any meta-avocado test run a real ``kas dump`` probe. Tests
    that exercise routing patch these names themselves, which overrides this.
    """
    from bakar.user_config import UserConfig

    monkeypatch.setattr("bakar.commands._workspace.load_user_config", UserConfig)
    monkeypatch.setattr("bakar.commands.triage.load_user_config", UserConfig)


@pytest.fixture(autouse=True)
def _no_systemd_scope_probe(request, monkeypatch):
    """Default ``build_scope.systemd_run_available`` to False across the suite.

    The real implementation runs a live ``systemd-run --user --scope -- true``
    probe (cached via ``functools.cache``), which both spawns a real transient
    scope as a test side effect and collides with tests that fake
    ``subprocess.Popen``: the probe's ``subprocess.run`` then hits the fake proc
    (no ``__exit__``) and raises, flakily, depending on whether ``pytest-randomly``
    warmed the cache first. Stubbing it False makes every build-driving test run
    unscoped and deterministic. ``test_build_scope`` exercises the real gate and
    manages this itself, so it is exempt.
    """
    if "test_build_scope" in request.module.__name__:
        yield
        return
    import bakar.build_scope as _build_scope

    monkeypatch.setattr(_build_scope, "systemd_run_available", lambda: False)
    yield


@pytest.fixture(autouse=True, scope="session")
def _no_host_copy():
    """Make ``host_copy.probe`` say that no copy is possible, on every host.

    The real one opens an ssh connection. With this answer an ``--on`` command
    takes the check of the host's own bakar, which most ``--on`` tests are about.
    Session scope, because a test that calls ``monkeypatch.undo()`` would
    otherwise get the real function back. ``test_host_copy`` imports the real
    functions by name; a test that wants a copy patches ``host_copy.probe``.
    """
    from bakar.steps import host_copy

    def probe(host: str) -> host_copy.CopyProbe:
        return host_copy.CopyProbe(host=host, state="unavailable", reason="the test suite offers no copy")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(host_copy, "probe", probe)
        yield


if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator, Sequence

# Two synthetic projects pinned to 40-hex-char SHAs.  parse_manifest_pins
# only emits pins whose revision matches _HEX40_RE, so the SHAs below are
# deliberately literal 40-char hex strings.
MINIMAL_NXP_MANIFEST = """\
<?xml version="1.0" encoding="UTF-8"?>
<manifest>
  <remote name="freescale" fetch="https://github.com/nxp-imx"/>
  <default revision="master" remote="freescale" sync-j="4"/>
  <project path="sources/poky" name="poky" revision="{sha_a}"/>
  <project path="sources/meta-imx" name="meta-imx" revision="{sha_b}"/>
</manifest>
""".format(sha_a="a" * 40, sha_b="b" * 40)

# Two JSON lines: a step_start and a matching step_fail for the same
# step. run_records.last_run_event scans for event=="step_fail" and
# triage.analyse() reads step/reason off the resulting record.
SAMPLE_EVENTS_JSONL = (
    '{"event": "step_start", "step": "kas-build", "ts": "2026-05-29T12:00:00Z"}\n'
    '{"event": "step_fail", "step": "kas-build", "reason": "bitbake exited 1", '
    '"ts": "2026-05-29T12:05:00Z"}\n'
)

# Includes one line matching _RECIPE_ERROR_RE (recipe + do_compile +
# message) plus surrounding context so _scan_recipe_errors finds exactly
# one RecipeError and _tail has multiple lines to slice.
SAMPLE_KAS_LOG = """\
NOTE: Resolving any missing task queue dependencies
Initialising tasks: 100% |#######################################| Time: 0:00:03
NOTE: Executing Tasks
ERROR: linux-imx-6.6.52+gitAUTOINC+a1b2c3d4e5-r0 do_compile: Function failed: do_compile
ERROR: Logfile of failure stored in: /work/tmp/work/linux-imx/temp/log.do_compile.12345
NOTE: Tasks Summary: Attempted 4321 tasks of which 4320 didn't need to be rerun and 1 failed.
"""

# Two recipes whose TASK graph is a DAG but whose PN collapse is cyclic: a's
# do_configure needs b's sysroot while b's do_package needs a's.  This is the
# shape every real OE graph has - shared between test_graph_analyze.py (which
# guards both directions with test_task_level_dag_survives_a_cyclic_pn_collapse)
# and test_cli_graph.py, so an edit to the shape cannot drift between them.
PN_CYCLE_TASK_DAG_DOT = (
    'digraph depends {\n"a.do_configure" -> "b.do_populate_sysroot"\n"b.do_package" -> "a.do_populate_sysroot"\n}\n'
)


@pytest.fixture
def nfs_probe(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool | None], None]:
    """Return a setter that fixes the NFS probe answer the lock gate sees.

    lock_gate calls ``mounts.is_path_on_nfs`` through the module, so patching
    the definer is the seam it observes.
    """

    def _set(answer: bool | None) -> None:
        monkeypatch.setattr("bakar.mounts.is_path_on_nfs", lambda _p: answer)

    return _set


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def fake_workspace(tmp_path: Path) -> Path:
    """Minimal NXP workspace: ``.bakar.toml`` marker, ``nxp/`` subdir, manifest."""
    (tmp_path / ".bakar.toml").write_text("")
    nxp = tmp_path / "nxp"
    nxp.mkdir()
    (nxp / "imx-6.1.55-2.2.0.xml").write_text(MINIMAL_NXP_MANIFEST)
    return tmp_path


@pytest.fixture
def nxp_workspace(tmp_path: Path) -> Path:
    """Minimal NXP workspace: an ``nxp/`` subdir so workspace detection picks nxp."""
    (tmp_path / "nxp").mkdir()
    return tmp_path


@pytest.fixture
def fake_run_dir(tmp_path: Path) -> Path:
    """Synthetic build run dir with ``events.jsonl`` and ``kas.log``."""
    run = tmp_path / "build" / "runs" / "20260529-120000"
    run.mkdir(parents=True)
    (run / "events.jsonl").write_text(SAMPLE_EVENTS_JSONL)
    (run / "kas.log").write_text(SAMPLE_KAS_LOG)
    return run


@pytest.fixture(autouse=True)
def _fake_buildtools_toolchain(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make host-mode builds find a pinned buildtools-extended toolchain.

    Host builds now refuse to fall back to the system gcc: ``_build_env`` calls
    ``_provision_buildtools`` which raises when no toolchain is detected. The
    suite's host-mode env-emission tests don't care about provisioning, so this
    autouse fixture sets ``OECORE_NATIVE_SYSROOT`` to a temp sysroot carrying a
    stub gcc. Tests that specifically exercise the missing-toolchain path
    (``test_buildtools_provision.py``) clear these vars in their own autouse
    fixture, which runs after this one and wins.
    """
    sysroot = tmp_path_factory.mktemp("buildtools-sysroot")
    gcc = sysroot / "usr" / "bin" / "gcc"
    gcc.parent.mkdir(parents=True, exist_ok=True)
    gcc.write_text("#!/bin/sh\n")
    monkeypatch.setenv("OECORE_NATIVE_SYSROOT", str(sysroot))


@dataclass(frozen=True)
class MetaAvocadoWorktreeLayout:
    ws: Path
    main: Path
    worktree: Path
    kas_yaml: Path


@pytest.fixture
def meta_avocado_worktree_layout(tmp_path: Path) -> MetaAvocadoWorktreeLayout:
    """A workspace whose ``meta-avocado`` is a real git repo with one linked worktree."""
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
    ident = ["-c", "user.email=t@example.invalid", "-c", "user.name=t"]

    def git(*args: str) -> None:
        subprocess.run(["git", *ident, *args], check=True, capture_output=True, env=env)

    ws = tmp_path / "ws"
    (ws / "openembedded-core" / "meta" / "conf").mkdir(parents=True)
    (ws / ".bakar.toml").write_text("")
    (ws / "openembedded-core" / "meta" / "conf" / "layer.conf").write_text('LAYERSERIES_CORENAMES = "wrynose"\n')
    main = ws / "meta-avocado"
    (main / "kas" / "machine").mkdir(parents=True)
    git("init", "-q", "-b", "main", str(main))
    (main / "kas" / "machine" / "m.yml").write_text(
        "header:\n  version: 16\nmachine: qemux86-64\nrepos:\n  meta-avocado:\n    path: meta-avocado\n"
    )
    git("-C", str(main), "add", "-A")
    git("-C", str(main), "commit", "-q", "-m", "init")
    worktree = tmp_path / "root" / ".worktrees" / "meta-avocado" / "wt1"
    worktree.parent.mkdir(parents=True)
    git("-C", str(main), "worktree", "add", "-q", str(worktree), "-b", "wt1")
    return MetaAvocadoWorktreeLayout(
        ws=ws, main=main, worktree=worktree, kas_yaml=worktree / "kas" / "machine" / "m.yml"
    )


_CHILD_READY_TIMEOUT_S = 5.0
_SLEEP_SCRIPT = "import time; time.sleep(60)"


@contextlib.contextmanager
def _live_child(*extra_argv: str, script_file: Path | None = None) -> Generator[subprocess.Popen[bytes]]:
    """Start a sleeping child in its own session, yield it once /proc shows ``extra_argv``.

    With ``script_file`` the child runs that file instead of ``-c``, so the
    program it runs is the file's name, not merely a word on its command line.

    ``Popen`` returns before the child's ``/proc/<pid>/cmdline`` is guaranteed
    to carry the final argv under load, and the bitbake liveness probe reads
    exactly that file. Polling (bounded) until every expected word is
    visible removes the race; a timeout fails the test with the cmdline seen.
    Teardown signals only the child's own process group.
    """
    program = ["-c", _SLEEP_SCRIPT] if script_file is None else [str(script_file)]
    wanted = extra_argv if script_file is None else (str(script_file), *extra_argv)
    child = subprocess.Popen(
        [sys.executable, *program, *extra_argv],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert os.getpgid(child.pid) == child.pid  # fresh session leader
        deadline = time.monotonic() + _CHILD_READY_TIMEOUT_S
        cmdline = ""
        while True:
            try:
                raw = Path(f"/proc/{child.pid}/cmdline").read_bytes()
                cmdline = raw.replace(b"\x00", b" ").decode(errors="replace")
            except OSError:
                cmdline = ""
            if child.poll() is None and all(word in cmdline for word in wanted):
                break
            if time.monotonic() > deadline:
                pytest.fail(
                    f"child {child.pid} not ready within {_CHILD_READY_TIMEOUT_S}s "
                    f"(alive={child.poll() is None}, cmdline={cmdline!r}, wanted={wanted!r})"
                )
            time.sleep(0.01)
        yield child
    finally:
        if child.poll() is None and os.getpgid(child.pid) == child.pid:
            os.killpg(child.pid, signal.SIGTERM)
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            if os.getpgid(child.pid) == child.pid:
                os.killpg(child.pid, signal.SIGKILL)
            child.wait()


def _live_bitbake(directory: Path, *args: str) -> contextlib.AbstractContextManager[subprocess.Popen[bytes]]:
    """A sleeping child whose program is ``bitbake``: a file of that name in ``directory``."""
    script_file = directory / "bitbake"
    script_file.write_text(_SLEEP_SCRIPT)
    return _live_child(*args, script_file=script_file)


@pytest.fixture
def live_child(
    tmp_path_factory: pytest.TempPathFactory,
) -> Callable[..., contextlib.AbstractContextManager[subprocess.Popen[bytes]]]:
    """Factory for ``_live_child``: ``with live_child("kas-container") as child:``.

    A leading ``"bitbake"`` makes the child's program BitBake (see ``_live_bitbake``).
    """

    def _factory(*extra_argv: str) -> contextlib.AbstractContextManager[subprocess.Popen[bytes]]:
        if extra_argv[:1] == ("bitbake",):
            return _live_bitbake(tmp_path_factory.mktemp("live-child"), *extra_argv[1:])
        return _live_child(*extra_argv)

    return _factory


@pytest.fixture
def bitbake_child(tmp_path_factory: pytest.TempPathFactory) -> Iterator[subprocess.Popen[bytes]]:
    """A live child running a file named ``bitbake``."""
    with _live_bitbake(tmp_path_factory.mktemp("bitbake-child")) as child:
        yield child


# A stand-in bitbake-server: argv[1] picks its children, argv[2] is a sentinel it
# creates once they exist. "worker" execs a bitbake-worker-like child; "service"
# forks without exec, the way bitbake autostarts hashserv under BB_HASHSERVE=auto.
# Every child stays in the server's process group, so teardown reaches it.
_FAKE_BITBAKE_SERVER = """\
import os, subprocess, sys, time
mode, ready = sys.argv[1], sys.argv[2]
if mode == "worker":
    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "bitbake-worker", "decafbad"])
elif mode == "service" and os.fork() == 0:
    time.sleep(60)
    os._exit(0)
open(ready, "w").close()
time.sleep(60)
"""


@contextlib.contextmanager
def _bitbake_server(
    argv_build_dir: Path | str, ready_dir: Path, *, children: str = "none"
) -> Generator[subprocess.Popen[bytes]]:
    """Start a fake bitbake-server whose argv carries ``argv_build_dir``'s lock paths.

    The argv mirrors bb.server.process: the interpreter runs a script named
    ``bitbake-server`` (lock, socket and cookerdaemon log as absolute paths), and
    the server leads its own session the way bb.daemonize does. Yields once the
    requested children exist.
    """
    build = str(argv_build_dir)
    ready = ready_dir / f"server-ready-{children}-{time.monotonic_ns()}"
    script_file = ready_dir / "bitbake-server"
    script_file.write_text(_FAKE_BITBAKE_SERVER)
    argv = (
        children,
        str(ready),
        "decafbad",
        f"{build}/bitbake-cookerdaemon.log",
        f"{build}/bitbake.lock",
        f"{build}/bitbake.sock",
        "0",
    )
    with _live_child(*argv, script_file=script_file) as server:
        deadline = time.monotonic() + 2 * _CHILD_READY_TIMEOUT_S
        while not ready.exists():
            if server.poll() is not None or time.monotonic() > deadline:
                pytest.fail(f"fake bitbake-server {server.pid} did not start its children ({children})")
            time.sleep(0.01)
        yield server


@pytest.fixture
def bitbake_server(
    tmp_path_factory: pytest.TempPathFactory,
) -> Callable[..., contextlib.AbstractContextManager[subprocess.Popen[bytes]]]:
    """Factory: ``with bitbake_server(build_dir, children="worker") as server:``.

    ``children`` is ``"none"``, ``"worker"`` or ``"service"`` (a forked hashserv).
    """
    ready_dir = tmp_path_factory.mktemp("bitbake-server")

    def _factory(
        argv_build_dir: Path | str, *, children: str = "none"
    ) -> contextlib.AbstractContextManager[subprocess.Popen[bytes]]:
        return _bitbake_server(argv_build_dir, ready_dir, children=children)

    return _factory


class ClickTreeCache:
    """Reuse the built Click command tree across ``CliRunner.invoke`` calls.

    ``typer.testing.CliRunner.invoke`` rebuilds the tree from the Typer app on
    every call. The cache hands back a stored tree only for the same app
    object, and keeps a strong reference to that app so its ``id`` cannot be
    recycled by a different app while the entry lives.
    """

    def __init__(self) -> None:
        self._original: Callable[..., object] | None = None
        self._trees: dict[int, tuple[object, object]] = {}

    def _get_command(self, app: object) -> Any:
        assert self._original is not None
        entry = self._trees.get(id(app))
        if entry is not None and entry[0] is app:
            return entry[1]
        command = self._original(app)
        self._trees[id(app)] = (app, command)
        return command

    def pytest_configure(self, config: pytest.Config) -> None:
        import typer.testing

        self._original = typer.testing._get_command
        # Patches a library attribute by assignment.
        typer.testing._get_command = self._get_command  # ty: ignore[invalid-assignment]

    def pytest_unconfigure(self, config: pytest.Config) -> None:
        import typer.testing

        if self._original is not None:
            # Patches a library attribute by assignment.
            typer.testing._get_command = self._original  # ty: ignore[invalid-assignment]
            self._original = None
        self._trees.clear()


class HarnessGcPause:
    """Pause the cyclic collector while tests are collected, then freeze survivors."""

    @pytest.hookimpl(wrapper=True)
    def pytest_collection(self, session: pytest.Session):
        gc.disable()
        try:
            return (yield)
        finally:
            gc.enable()
            gc.collect()
            gc.freeze()


_SLOWEST_TESTS_FILE = Path(__file__).with_name("slowest_tests.txt")


def _chunk_sizes(total: int, workers: int) -> list[int]:
    """Sizes of the contiguous chunks xdist's worksteal scheduler deals at startup.

    It sends each node ``len(pending) // nodes_remaining`` of what is still unsent
    (``xdist/scheduler/worksteal.py``, ``schedule``), so the first chunk is the
    smallest and the last absorbs the remainder.
    """
    sizes = []
    pending = total
    for done in range(workers):
        size = pending // (workers - done)
        sizes.append(size)
        pending -= size
    return sizes


def slowest_first_order(nodeids: Sequence[str], slowest: Sequence[str], workers: int) -> list[int]:
    """Return a permutation of ``range(len(nodeids))`` that heads each worker's chunk with slow tests.

    The listed test of rank ``k`` among those present goes to chunk ``k % workers`` at
    offset ``k // workers`` from its head, so every worker starts with an equal
    round-robin share of the slowest tests. Every other test keeps its relative order.
    The result depends only on its arguments, which is what lets each xdist worker
    compute the same order independently. Listed ids that were not collected are
    skipped. A chunk too small for its share (tiny runs only) still takes its whole
    share at its head, so the overflow spills into the next chunk's head and shifts
    the later boundaries; the result stays a permutation.
    """
    workers = max(workers, 1)
    rank = {nodeid: i for i, nodeid in enumerate(slowest)}
    slow = sorted((i for i, nodeid in enumerate(nodeids) if nodeid in rank), key=lambda i: rank[nodeids[i]])
    slow_set = set(slow)
    rest = [i for i in range(len(nodeids)) if i not in slow_set]
    out: list[int] = []
    taken = 0
    for chunk, size in enumerate(_chunk_sizes(len(nodeids), workers)):
        share = slow[chunk::workers]
        out.extend(share)
        fill = max(size - len(share), 0)
        out.extend(rest[taken : taken + fill])
        taken += fill
    out.extend(rest[taken:])
    return out


def stale_slowest_ids(nodeids: Sequence[str], slowest: Sequence[str], root: Path) -> list[str]:
    """Listed ids that no longer exist: the module is gone, or it was collected without the id.

    A listed id whose module was not collected at all is not stale when the file is still
    on disk, so a run of a few modules stays quiet.
    """
    collected = set(nodeids)
    collected_modules = {nodeid.split("::", maxsplit=1)[0] for nodeid in nodeids}
    stale = []
    for nodeid in slowest:
        if nodeid in collected:
            continue
        module = nodeid.split("::", maxsplit=1)[0]
        if module in collected_modules or not (root / module).is_file():
            stale.append(nodeid)
    return stale


def selection_is_narrowed(keyword: str, markexpr: str, deselect: Sequence[str] | None, args: Sequence[str]) -> bool:
    """True when ``-k``, ``-m``, ``--deselect`` or a ``file::test`` argument may have removed collected items.

    Those filters run before the ``trylast`` dealing hook sees the items, so a listed id that is
    missing from a module that was still collected is a deliberate omission, not a stale entry.
    """
    return bool(keyword or markexpr or deselect or any("::" in arg for arg in args))


class SlowestFirstDealing:
    """Head every xdist worker's initial chunk with its share of the slowest tests."""

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, config: pytest.Config, items: list[pytest.Item]) -> None:
        """Reorder under xdist only; ``trylast`` runs after pytest-randomly's shuffle.

        Tests are only moved, never dropped or renamed. A listed id that is no longer
        collected is reported as a warning, never a failure, and only on a run that no
        selection option narrowed. Under ``--lf``/``--ff`` the deselection runs after this
        hook, so the chunk heads are placed for the full order and some land in slots the
        run drops: placement is lost there, the order stays a valid permutation.
        """
        if "PYTEST_XDIST_WORKER" not in os.environ or not _SLOWEST_TESTS_FILE.is_file():
            return
        slowest = [line for line in _SLOWEST_TESTS_FILE.read_text().splitlines() if line and not line.startswith("#")]
        nodeids = [it.nodeid for it in items]
        narrowed = selection_is_narrowed(
            config.option.keyword, config.option.markexpr, config.option.deselect, config.args
        )
        stale = [] if narrowed else stale_slowest_ids(nodeids, slowest, config.rootpath)
        if stale:
            warnings.warn(
                pytest.PytestWarning(
                    f"tests/slowest_tests.txt lists {len(stale)} test id(s) that are not collected "
                    f"(regenerate with tests/regen_slowest_tests.py): {', '.join(stale)}"
                ),
                stacklevel=1,
            )
        workers = int(os.environ.get("PYTEST_XDIST_WORKER_COUNT", "1"))
        items[:] = [items[i] for i in slowest_first_order(nodeids, slowest, workers)]


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None):
    """Run each test in an empty directory of its own, outside the checkout.

    Commands search for a workspace above the working directory, so a test run
    from a checkout below a BSP workspace would clean that workspace's real data.
    A hook and not a fixture: it also covers module fixtures and teardown, and a
    fixture built on ``monkeypatch.chdir`` would be reverted by the tests that
    call ``monkeypatch.undo()``. The directory is not the per-test home, because
    the cleaner refuses a home.
    """
    with contextlib.chdir(tempfile.mkdtemp(dir=_HOMES_ROOT)):
        return (yield)


def pytest_configure(config: pytest.Config) -> None:
    # Registered by name so ``-p no:bakar_click_cache`` disables it.
    config.pluginmanager.register(ClickTreeCache(), "bakar_click_cache")
    # Registered by name so ``-p no:bakar_harness_gc`` disables it.
    config.pluginmanager.register(HarnessGcPause(), "bakar_harness_gc")
    # Registered by name so ``-p no:bakar_slowest_first`` disables it.
    config.pluginmanager.register(SlowestFirstDealing(), "bakar_slowest_first")
