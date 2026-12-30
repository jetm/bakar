"""Unit tests for the qcom sync + setup-env steps.

Mirrors ``tests/test_repo_setup_env.py`` structure and rigor for the
Qualcomm QLI path: ``repo.init_and_sync`` under a ``qcom`` subdir with
no ``--config-name`` flag, and ``qcom_setup_env.run`` sourcing the
repo-sync-produced ``setup-environment`` script with the QLI env set.

The bare ``subprocess.run`` calls are mocked at the module-qualified
path so the surrounding logic executes hermetically under ``tmp_path``.
Assertions inspect recorded argv tokens, the dispatched env dict, raised
exceptions, and on-disk side effects - never call counts alone.
"""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from bakar.config import (
    DEFAULT_QCOM_MANIFEST,
    DEFAULT_QCOM_REPO_BRANCH,
    DEFAULT_QCOM_REPO_URL,
    BuildConfig,
)
from bakar.observability import RunLogger
from bakar.steps import qcom_setup_env as qcom_setup_env_step
from bakar.steps import repo as repo_step

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def _qcom_cfg(workspace: Path) -> BuildConfig:
    """Minimal qcom BuildConfig pointing at a tmp_path workspace."""
    return BuildConfig(
        workspace=workspace,
        bsp_family="qcom",
        machine="exmp-q911",
        distro="qcom-wayland",
        image="qcom-multimedia-image",
        manifest=DEFAULT_QCOM_MANIFEST,
        repo_url=DEFAULT_QCOM_REPO_URL,
        repo_branch=DEFAULT_QCOM_REPO_BRANCH,
    )


def _nxp_cfg(workspace: Path) -> BuildConfig:
    """Minimal NXP BuildConfig - used for the --config-name regression guard."""
    return BuildConfig(
        workspace=workspace,
        bsp_family="nxp",
        machine="imx8mp-var-dart",
        distro="fsl-imx-xwayland",
        image="core-image-minimal",
        manifest="imx-6.6.52-2.2.2.xml",
        repo_url="https://example.invalid/variscite-bsp.git",
        repo_branch="scarthgap",
    )


def _fake_completed(returncode: int = 0) -> MagicMock:
    cp = MagicMock()
    cp.returncode = returncode
    cp.stdout = ""
    cp.stderr = ""
    return cp


class _Recorder:
    """Records the argv (and kwargs) of every ``subprocess.run`` call."""

    def __init__(self, side_effect: object = None, returncode: int = 0) -> None:
        self.calls: list[tuple[tuple, dict]] = []
        self._side_effect = side_effect
        self._returncode = returncode

    def __call__(self, *args: Any, **kwargs: Any) -> MagicMock:
        self.calls.append((args, kwargs))
        if callable(self._side_effect):
            self._side_effect(*args, **kwargs)
        return _fake_completed(self._returncode)

    @property
    def argv_tokens(self) -> list[str]:
        flat: list[str] = []
        for args, _ in self.calls:
            if args and isinstance(args[0], list):
                flat.extend(str(tok) for tok in args[0])
        return flat


class _FakeLogger(RunLogger):
    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict]] = []

    def step_start(self, step: str, **fields: Any) -> None:
        self.events.append(("step_start", step, fields))

    def step_ok(self, step: str, **fields: Any) -> None:
        self.events.append(("step_ok", step, fields))

    def step_fail(self, step: str, reason: str, **fields: Any) -> None:
        self.events.append(("step_fail", step, {"reason": reason, **fields}))

    def warn(self, msg: str, **fields: Any) -> None:
        self.events.append(("warn", msg, fields))


# ---------------------------------------------------------------------------
# local-commit warning and repo count (qcom)
# ---------------------------------------------------------------------------

_REAL_RUN = subprocess.run


def _git(cwd: Path, *args: str) -> str:
    argv = ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    argv += ["-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args]
    return _REAL_RUN(argv, check=True, capture_output=True, text=True).stdout.strip()


def _layer(path: Path) -> str:
    """A clone-like layer whose only commit is on a remote ref; returns its SHA."""
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "commit", "-q", "--allow-empty", "-m", "upstream")
    sha = _git(path, "rev-parse", "HEAD")
    _git(path, "update-ref", "refs/remotes/origin/main", sha)
    _git(path, "checkout", "-q", "--detach")
    _git(path, "branch", "-q", "-D", "main")
    return sha


def _commit(path: Path) -> str:
    _git(path, "commit", "-q", "--allow-empty", "-m", "local")
    return _git(path, "rev-parse", "HEAD")


def _sync(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    git_error: Exception | None = None,
) -> tuple[list[str], int, list[str]]:
    """Run a qcom sync with ``repo`` faked; return (warnings, repo_count, repo subcommands)."""
    repo_calls: list[str] = []

    def _run(argv: list[str], **kwargs: Any) -> Any:
        if argv[0] == "repo":
            repo_calls.append(argv[1])
            return _fake_completed()
        assert kwargs["timeout"] > 0, f"unbounded git call: {argv!r}"
        if git_error is not None:
            raise git_error
        return _REAL_RUN(argv, **kwargs)

    monkeypatch.setattr(repo_step.subprocess, "run", _run)
    log = _FakeLogger()
    repo_step.init_and_sync(_qcom_cfg(root.parent), log)
    warnings = [ev[1] for ev in log.events if ev[0] == "warn"]
    count = next(ev[2]["repo_count"] for ev in log.events if ev[0] == "step_ok")
    return warnings, count, repo_calls


def test_qcom_sync_warns_for_each_layer_with_unpublished_commits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "qcom"
    _layer(root / "layers" / "clean")
    _layer(root / "layers" / "head-ahead")
    _commit(root / "layers" / "head-ahead")
    # A local branch that is not checked out.
    side = root / "layers" / "side-branch"
    base = _layer(side)
    _git(side, "checkout", "-q", "-b", "topic")
    _commit(side)
    _git(side, "checkout", "-q", base)
    _layer(root / "layers" / "tagged")
    _commit(root / "layers" / "tagged")
    _git(root / "layers" / "tagged", "tag", "v1")
    (root / ".repo").mkdir()

    warnings, count, repo_calls = _sync(root, monkeypatch)

    assert len(warnings) == 2, warnings
    assert warnings[0].startswith("layers/head-ahead holds commits"), warnings
    assert warnings[1].startswith("layers/side-branch holds commits"), warnings
    assert count == 4
    assert repo_calls == ["sync"]


def test_qcom_sync_is_quiet_for_commits_pinned_by_the_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A SHA pin with no remote ref, reached through an include and a local manifest."""
    root = tmp_path / "qcom"
    _layer(root / "layers" / "included")
    included = _commit(root / "layers" / "included")
    _layer(root / "layers" / "local")
    local = _commit(root / "layers" / "local")
    manifests = root / ".repo" / "manifests"
    manifests.mkdir(parents=True)
    (root / ".repo" / "manifest.xml").write_text('<manifest><include name="real.xml"/></manifest>')
    (manifests / "real.xml").write_text(f'<manifest><project name="a" revision="{included}"/></manifest>')
    (root / ".repo" / "local_manifests").mkdir()
    (root / ".repo" / "local_manifests" / "x.xml").write_text(
        f'<manifest><extend-project name="b" revision="{local}"/></manifest>'
    )

    warnings, _, _ = _sync(root, monkeypatch)

    assert warnings == []


def test_qcom_sync_takes_layers_from_project_list_and_neutralizes_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "qcom"
    _layer(root / "meta-[red]x")
    _commit(root / "meta-[red]x")
    _layer(root / "layers" / "unlisted")
    _commit(root / "layers" / "unlisted")
    (root / ".repo").mkdir()
    (root / ".repo" / "project.list").write_text("meta-[red]x\n")

    warnings, count, _ = _sync(root, monkeypatch)

    assert len(warnings) == 1, warnings
    assert warnings[0].startswith("meta-\\[red]x holds commits"), warnings
    assert count == 1


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired(["git"], 1), OSError("no git")])
def test_qcom_sync_runs_when_git_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    root = tmp_path / "qcom"
    _layer(root / "layers" / "a")
    (root / ".repo").mkdir()

    warnings, _, repo_calls = _sync(root, monkeypatch, git_error=error)

    assert warnings == ["could not check layers/a for local commits before repo sync"]
    assert repo_calls == ["sync"]


# ---------------------------------------------------------------------------
# repo.init_and_sync (qcom)
# ---------------------------------------------------------------------------


def test_qcom_repo_init_omits_config_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """qcom ``repo init`` must NOT carry ``--config-name`` (NXP/Variscite only).

    The qcom init argv is ``repo init -u <url> -b <branch> -m <manifest>``
    with the manifest and branch threaded through from cfg.
    """
    qcom = tmp_path / "qcom"
    qcom.mkdir()

    cfg = _qcom_cfg(tmp_path)
    log = _FakeLogger()
    recorder = _Recorder(returncode=0)
    monkeypatch.setattr(repo_step.subprocess, "run", recorder)

    repo_step.init_and_sync(cfg, log, force_init=True)

    argv_subcmds = [call[0][0][1] for call in recorder.calls]
    assert argv_subcmds == ["init", "sync"], f"unexpected subcommand order: {argv_subcmds!r}"
    init_argv = recorder.calls[0][0][0]
    assert "--config-name" not in init_argv, f"qcom init must not carry --config-name: {init_argv!r}"
    assert cfg.manifest in init_argv, f"manifest missing from qcom init argv: {init_argv!r}"
    assert cfg.repo_branch in init_argv, f"branch missing from qcom init argv: {init_argv!r}"
    assert cfg.repo_url in init_argv, f"repo url missing from qcom init argv: {init_argv!r}"


def test_qcom_repo_uses_qcom_subdir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``init_and_sync`` must run under ``<workspace>/qcom`` for the qcom family."""
    qcom = tmp_path / "qcom"
    qcom.mkdir()
    (qcom / ".repo").mkdir()

    cfg = _qcom_cfg(tmp_path)
    log = _FakeLogger()
    recorder = _Recorder(returncode=0)
    monkeypatch.setattr(repo_step.subprocess, "run", recorder)

    repo_step.init_and_sync(cfg, log, force_init=False)

    # Only sync fires (`.repo/` exists, no force); it must run under qcom/.
    assert len(recorder.calls) == 1, f"expected sync-only, got {recorder.calls!r}"
    sync_cwd = recorder.calls[0][1]["cwd"]
    assert sync_cwd == qcom, f"expected sync cwd {qcom!r}, got {sync_cwd!r}"


def test_qcom_repo_sync_wipes_existing_build_conf(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pre-existing ``qcom/build/conf/`` must be removed before sync."""
    qcom = tmp_path / "qcom"
    qcom.mkdir()
    (qcom / ".repo").mkdir()
    build_conf = qcom / "build" / "conf"
    build_conf.mkdir(parents=True)
    (build_conf / "bblayers.conf").write_text("# stale\n", encoding="utf-8")

    cfg = _qcom_cfg(tmp_path)
    log = _FakeLogger()
    recorder = _Recorder(returncode=0)
    monkeypatch.setattr(repo_step.subprocess, "run", recorder)

    repo_step.init_and_sync(cfg, log, force_init=False)

    assert not build_conf.exists(), "expected qcom build/conf/ wiped, but it survived"


def test_nxp_repo_init_still_includes_config_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression guard: the generalization must NOT drop ``--config-name`` for NXP."""
    nxp = tmp_path / "nxp"
    nxp.mkdir()

    cfg = _nxp_cfg(tmp_path)
    log = _FakeLogger()
    recorder = _Recorder(returncode=0)
    monkeypatch.setattr(repo_step.subprocess, "run", recorder)

    repo_step.init_and_sync(cfg, log, force_init=True)

    init_argv = recorder.calls[0][0][0]
    assert "--config-name" in init_argv, f"NXP init must keep --config-name: {init_argv!r}"
    # And it must run under nxp/.
    assert recorder.calls[0][1]["cwd"] == nxp, f"expected NXP cwd {nxp!r}, got {recorder.calls[0][1]['cwd']!r}"


# ---------------------------------------------------------------------------
# setup_env failures end in one error
# ---------------------------------------------------------------------------


def _script_cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str | None) -> BuildConfig:
    """A qcom cfg whose ``setup-environment`` holds ``body``, run by a real bash without buildtools."""
    (tmp_path / "qcom").mkdir()
    if body is not None:
        (tmp_path / "qcom" / "setup-environment").write_text(body)
    monkeypatch.setattr(qcom_setup_env_step, "qcom_buildtools_prefix", lambda *_a, **_kw: "")
    return _qcom_cfg(tmp_path)


def test_step_fail_carries_script_status_and_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    body = "echo 'fetch https://u:hunter2@host/x failed' >&2\nprintf '\\033[31mlast cause\\n' >&2\nreturn 3\n"
    cfg = _script_cfg(tmp_path, monkeypatch, body)
    log = _FakeLogger()

    with pytest.raises(RuntimeError) as exc_info:
        qcom_setup_env_step.run(cfg, log)

    assert isinstance(exc_info.value, qcom_setup_env_step.SetupEnvError)
    script = str(tmp_path / "qcom" / "setup-environment")
    message = str(exc_info.value)
    assert message.splitlines() == [
        f"{script} exited with status 3",
        "fetch https://***@host/x failed",
        "last cause",
    ]
    fails = [ev for ev in log.events if ev[0] == "step_fail"]
    assert [ev[1] for ev in fails] == ["setup_env"]
    assert fails[0][2]["script"] == script
    assert fails[0][2]["returncode"] == 3
    assert fails[0][2]["error"] == message
    # The script's stderr is still shown as it runs.
    assert "last cause" in capfd.readouterr().err


@pytest.mark.parametrize(
    ("body", "expected"),
    [(None, FileNotFoundError), ("true\n", RuntimeError)],
    ids=["no-script", "no-bblayers"],
)
def test_step_fail_for_missing_script_or_bblayers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    body: str | None,
    expected: type[Exception],
) -> None:
    cfg = _script_cfg(tmp_path, monkeypatch, body)
    log = _FakeLogger()

    with pytest.raises(qcom_setup_env_step.SetupEnvError) as exc_info:
        qcom_setup_env_step.run(cfg, log)

    assert isinstance(exc_info.value, expected)
    assert [ev[1] for ev in log.events if ev[0] == "step_fail"] == ["setup_env"]


@pytest.mark.parametrize("kind", ["setup-env", "release-routing"])
def test_step_fail_error_is_printed_unwrapped_by_main(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    from bakar import cli
    from bakar.release_workspace import ReleaseRoutingError

    cause = "[red] a:bug:b " + "word " * 60 + "end"
    errors = {
        "setup-env": qcom_setup_env_step.SetupEnvError(f"script exited with status 3\n{cause}"),
        "release-routing": ReleaseRoutingError(cause),
    }

    def _raise(**_kw: Any) -> int:
        raise errors[kind]

    monkeypatch.setattr(cli, "app", _raise)

    assert cli.main() == 1
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert text == f"Error: {errors[kind]}\n"


# ---------------------------------------------------------------------------
# qcom_setup_env.run
# ---------------------------------------------------------------------------


def test_qcom_setup_env_missing_script_raises_filenotfound(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``qcom_setup_env.run`` raises ``FileNotFoundError`` when the script is absent."""
    qcom = tmp_path / "qcom"
    qcom.mkdir()
    # Intentionally no setup-environment script.

    cfg = _qcom_cfg(tmp_path)
    log = _FakeLogger()
    recorder = _Recorder(returncode=0)
    monkeypatch.setattr(qcom_setup_env_step.subprocess, "run", recorder)

    with pytest.raises(FileNotFoundError) as exc_info:
        qcom_setup_env_step.run(cfg, log)

    assert "setup-environment" in str(exc_info.value), (
        f"FileNotFoundError should reference the missing script, got: {exc_info.value!s}"
    )
    assert recorder.calls == [], f"subprocess.run should not fire when script is missing, got {recorder.calls!r}"


def test_qcom_setup_env_success_sets_qli_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Success path: script present + subprocess writes bblayers.conf.

    The dispatched argv must go through bash and reference the
    ``setup-environment`` script; the env must carry MACHINE, DISTRO,
    QCOM_SELECTED_BSP=custom, and EXTRALAYERS.
    """
    qcom = tmp_path / "qcom"
    qcom.mkdir()
    script = qcom / "setup-environment"
    script.write_text("#!/bin/sh\n")

    cfg = _qcom_cfg(tmp_path)
    log = _FakeLogger()

    def _drop_bblayers(*args: Any, **kwargs: Any) -> None:
        cfg.bblayers_conf.parent.mkdir(parents=True, exist_ok=True)
        cfg.bblayers_conf.write_text("# generated by setup-environment\n")

    recorder = _Recorder(side_effect=_drop_bblayers, returncode=0)
    monkeypatch.setattr(qcom_setup_env_step.subprocess, "run", recorder)

    qcom_setup_env_step.run(cfg, log)

    assert len(recorder.calls) == 1, f"expected exactly one subprocess.run call, got {len(recorder.calls)}"
    argv = recorder.calls[0][0][0]
    assert argv[0] == "bash", f"expected bash invocation, got argv[0]={argv[0]!r}"
    assert any(str(script) in tok for tok in argv), f"script path missing from argv: {argv!r}"

    env = recorder.calls[0][1]["env"]
    assert env["MACHINE"] == cfg.machine, f"MACHINE not set: {env!r}"
    assert env["DISTRO"] == cfg.distro, f"DISTRO not set: {env!r}"
    assert env["QCOM_SELECTED_BSP"] == "custom", f"QCOM_SELECTED_BSP not set: {env!r}"
    assert env["EXTRALAYERS"] == "meta-qcom-qim-product-sdk meta-innodisk-iq", f"EXTRALAYERS not set: {env!r}"
    assert "HOME" in env and "PATH" in env, f"HOME/PATH missing from env: {env!r}"

    assert any(ev[0] == "step_ok" for ev in log.events), f"expected step_ok event, got: {log.events!r}"


def test_qcom_setup_env_missing_bblayers_after_success_raises_runtimeerror(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """subprocess returns 0 but bblayers.conf was not produced -> RuntimeError."""
    qcom = tmp_path / "qcom"
    qcom.mkdir()
    script = qcom / "setup-environment"
    script.write_text("#!/bin/sh\n")

    cfg = _qcom_cfg(tmp_path)
    log = _FakeLogger()
    recorder = _Recorder(returncode=0)
    monkeypatch.setattr(qcom_setup_env_step.subprocess, "run", recorder)

    with pytest.raises(RuntimeError) as exc_info:
        qcom_setup_env_step.run(cfg, log)

    assert "bblayers.conf" in str(exc_info.value), (
        f"RuntimeError should reference bblayers.conf, got: {exc_info.value!s}"
    )
    assert len(recorder.calls) == 1, f"expected subprocess.run to have fired once, got {recorder.calls!r}"
