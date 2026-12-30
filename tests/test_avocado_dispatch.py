"""Tests for ``bakar.steps.avocado_dispatch`` with every ssh, git and subprocess call mocked."""

from __future__ import annotations

import datetime
import hashlib
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from bakar import bsp_detect as bsp_detect_mod
from bakar.release_workspace import sanitize_delivered_name
from bakar.steps import (
    avocado_argv,
    dispatch_follow,
    dispatch_ssh,
    layer_delivery,
    layer_delivery_remote,
    remote_dispatch,
)
from bakar.steps import avocado_dispatch as ad
from bakar.steps.repo_reuse import PATCHES_BLOCKING

pytestmark = pytest.mark.unit

HOST = "pc2"
COMMIT = "a" * 40
WORKSPACE = Path("/srv/ws/scarthgap")


class Recorder:
    """Install mocks for every external call and record them in order."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.push_env: Any = None
        self.preflight: tuple[bool, str | None] = (True, "bakar 1.0")
        self.local_version: str | None = "bakar 1.0"
        self.workspace_error: str | None = None
        self.snapshot = False
        self.push_rc = 0
        self.core_ssh_command = ""
        self.ensure_rc = 0
        self.capability_rc = 0
        self.capability_stderr = ""
        self.untracked: list[str] = []
        self.removed: list[str] = []
        self.unsent: list[str] = []
        self.held_back_seen: list[tuple[str, list[str]]] = []
        self.stream: tuple[int, list[str], bool] | type[BaseException] = (0, ["ok\n"], True)
        self.ensure_script = ""
        self.capability_script = ""
        self.remote_script = ""
        self.probe_script = ""
        # index -> tab-joined "exists head clean pin_present side_exists side_head side_clean" fields
        self.probe_rows: dict[int, str] = {}
        self.probe_error: int | None = None
        self.probe_stderr = "ssh: broken"

        def preflight(host: str) -> tuple[bool, str | None]:
            self.calls.append(("preflight", host))
            return self.preflight

        def local_version() -> str | None:
            self.calls.append(("local_version", None))
            return self.local_version

        def check_ws(host: str, workspace: str, release: str) -> None:
            self.calls.append(("check_workspace", (host, workspace, release)))
            if self.workspace_error:
                raise remote_dispatch.DispatchError(self.workspace_error)

        def name(checkout: Path, worktree: Any) -> str:
            self.calls.append(("delivered_name", (checkout, worktree)))
            return "feature-x"

        def snapshot(checkout: Path, *, cap_mb: int, held_back: Any = ()) -> tuple[str, bool]:
            self.calls.append(("snapshot", (checkout, cap_mb)))
            self.held_back_seen.append(("snapshot", list(held_back)))
            return COMMIT, self.snapshot

        def preview(checkout: Path, *, cap_mb: int, held_back: Any = ()) -> layer_delivery.SnapshotPreview:
            self.calls.append(("snapshot_preview", (checkout, cap_mb)))
            self.held_back_seen.append(("snapshot_preview", list(held_back)))
            carried = [p for p in self.untracked if p not in set(held_back)]
            return layer_delivery.SnapshotPreview(head=COMMIT, dirty=self.snapshot, untracked=carried)

        def run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if argv[-3:] == ["config", "--get", "core.sshCommand"]:
                return subprocess.CompletedProcess(argv, 0 if self.core_ssh_command else 1, self.core_ssh_command, "")
            self.calls.append(("push", argv))
            self.push_env = kw.get("env")
            return subprocess.CompletedProcess(argv, self.push_rc)

        def untracked(checkout: Path) -> list[str]:
            # Not in `calls`: a meta-avocado delivery lists the untracked files before the
            # snapshot to compute the hold-back, so the call order stays the pinned one.
            return self.untracked

        def capture(host: str, script: str, **_kw: Any) -> subprocess.CompletedProcess[str]:
            if script.startswith("bakar settings get "):
                self.calls.append(("capability", host))
                self.capability_script = script
                return subprocess.CompletedProcess(["ssh"], self.capability_rc, "", self.capability_stderr)
            if "BAKAR_PIN" in script:
                self.calls.append(("pin_probe", host))
                self.probe_script = script
                if self.probe_error is not None:
                    return subprocess.CompletedProcess(["ssh"], self.probe_error, "", self.probe_stderr)
                rows = [f"BAKAR_PIN\t{i}\t{row}" for i, row in sorted(self.probe_rows.items())]
                rows.append(f"BAKAR_PIN_DONE\t{len(self.probe_rows)}")
                return subprocess.CompletedProcess(["ssh"], 0, "\n".join(rows) + "\n", "")
            self.calls.append(("ensure", host))
            self.ensure_script = script
            return subprocess.CompletedProcess(["ssh"], self.ensure_rc, "", "boom")

        def stream(host: str, script: str) -> tuple[int, list[str], bool]:
            self.calls.append(("stream", host))
            self.remote_script = script
            if isinstance(self.stream, type):
                raise self.stream()
            return self.stream

        def surface(host: str, ws: Path, captured: list[str], rc: int, *, triage_command: Any = None) -> None:
            self.calls.append(("surface", (host, ws, rc)))

        def no_prompt(*_a: Any, **_kw: Any) -> bool:
            raise AssertionError("dispatch must not prompt")

        monkeypatch.setattr(remote_dispatch, "preflight_remote", preflight)
        monkeypatch.setattr(remote_dispatch, "_local_bakar_version", local_version)
        monkeypatch.setattr(remote_dispatch, "check_remote_workspace", check_ws)
        monkeypatch.setattr(layer_delivery, "delivered_name", name)
        monkeypatch.setattr(layer_delivery, "snapshot_commit", snapshot)
        monkeypatch.setattr(layer_delivery, "snapshot_preview", preview)
        monkeypatch.setattr(layer_delivery, "snapshot_untracked_paths", untracked, raising=False)
        monkeypatch.setattr(layer_delivery, "undelivered_repos", lambda _checkout: self.unsent)
        monkeypatch.setattr(
            layer_delivery,
            "snapshot_plan_paths",
            lambda _checkout, untracked, held_back=(): [
                p for p in dict.fromkeys([*self.removed, *untracked]) if p not in set(held_back)
            ],
            raising=False,
        )
        monkeypatch.delenv("BAKAR_REPO_POLICY", raising=False)
        monkeypatch.setattr(ad.subprocess, "run", run)
        monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", capture)
        monkeypatch.setattr(dispatch_follow, "_stream_remote_build", stream)
        monkeypatch.setattr(dispatch_follow, "_surface_run_id", surface)
        monkeypatch.setattr(ad.socket, "gethostname", lambda: "pc1")
        monkeypatch.setattr("typer.confirm", no_prompt)
        monkeypatch.setattr("builtins.input", no_prompt)

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]


@pytest.fixture
def rec(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    return Recorder(monkeypatch)


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    co = tmp_path / "wt" / "feature-x"
    (co / "kas" / "machine").mkdir(parents=True)
    (co / "kas" / "machine" / "m.yml").write_text("header: {version: 14}\n")
    (co / "kas" / "extra.yml").write_text("header: {version: 14}\n")
    return co


def _dispatch(checkout: Path, kas_arg: str, local_args: list[str], **overrides: Any) -> int:
    kwargs: dict[str, Any] = {
        "workspace": WORKSPACE,
        "checkout": checkout,
        "worktree": None,
        "kas_yaml": checkout / "kas" / "machine" / "m.yml",
        "kas_arg": kas_arg,
        "local_args": local_args,
        "release": "scarthgap",
        "worktree_root": None,
        "build_dir_template": None,
        "cap_mb": 64,
        "invoking_cwd": checkout,
        "pinned_repos": {},
    }
    flags = {
        "sccache_dist": overrides.pop("sccache_dist", False),
        "assume_yes": overrides.pop("assume_yes", False),
        "dry_run": overrides.pop("dry_run", False),
    }
    kwargs.update(overrides)
    return ad.dispatch_avocado_build(HOST, ad.AvocadoDispatchRequest(**kwargs), remote_dispatch.DispatchFlags(**flags))


def _remote_argv_line(script: str) -> str:
    # The build guard wraps the build either as `flock -s <lock> bash -c ...`
    # or as `bash -c '<script>' <lock> ...`; the build line starts with either.
    return next(
        line
        for line in script.splitlines()
        if " bakar " in line and line.lstrip().startswith(("exec flock", "exec bash -c"))
    )


def test_call_order_and_success(rec: Recorder, checkout: Path) -> None:
    rc = _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml", "--on", HOST])
    assert rc == 0
    assert rec.names() == [
        "delivered_name",
        "snapshot",
        "preflight",
        "local_version",
        "capability",
        "check_workspace",
        "push",
        "ensure",
        "stream",
        "surface",
    ]
    assert ("check_workspace", (HOST, str(WORKSPACE), "scarthgap")) in rec.calls
    assert ("surface", (HOST, WORKSPACE / "build-m-feature-x", 0)) in rec.calls


@pytest.mark.parametrize(
    "failure",
    ["preflight", "version", "capability", "workspace"],
)
def test_no_remote_write_when_a_check_fails(rec: Recorder, checkout: Path, failure: str) -> None:
    if failure == "preflight":
        rec.preflight = (False, "unreachable")
    elif failure == "version":
        rec.preflight = (True, "bakar 2.0")
    elif failure == "capability":
        rec.capability_rc = 2
    else:
        rec.workspace_error = "release mismatch"
    rc = _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml", "--on", HOST])
    assert rc == 1
    assert "push" not in rec.names()
    assert "ensure" not in rec.names()
    assert "stream" not in rec.names()


def test_version_mismatch_proceeds_with_yes(rec: Recorder, checkout: Path) -> None:
    rec.preflight = (True, "bakar 2.0")
    rc = _dispatch(
        checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml", "--on", HOST, "--yes"], assume_yes=True
    )
    assert rc == 0
    assert "push" in rec.names()


@pytest.mark.parametrize(("remote_version", "assume_yes"), [("bakar 1.0", False), ("bakar 2.0", True)])
def test_old_remote_bakar_is_refused_even_with_yes(
    rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str], remote_version: str, assume_yes: bool
) -> None:
    # A remote bakar from before release-workspace dispatch would run plain kas
    # and move the shared clones; --yes overrides only the version check.
    rec.preflight = (True, remote_version)
    rec.capability_rc = 2
    rec.capability_stderr = "Unknown key: dispatch.snapshot_untracked_cap_mb\n"
    rc = _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"], assume_yes=assume_yes)
    err = " ".join(capsys.readouterr().err.split())
    assert rc == 1
    assert f"could not confirm that the bakar on {HOST} supports release-workspace dispatch" in err
    assert "(exit 2): Unknown key: dispatch.snapshot_untracked_cap_mb;" in err
    assert "if that bakar predates this feature, update it" in err
    assert "--yes does not override this" in err
    assert rec.capability_script.strip() == "bakar settings get dispatch.snapshot_untracked_cap_mb"
    assert not {"check_workspace", "push", "ensure", "stream"} & set(rec.names())


@pytest.mark.parametrize("assume_yes", [False, True])
def test_remote_config_error_is_shown_not_called_old(
    rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str], assume_yes: bool
) -> None:
    # A current remote bakar with a broken config fails the probe too; its own
    # error is shown so the advice does not claim the bakar is outdated.
    rec.capability_rc = 1
    rec.capability_stderr = "".join(f"Invalid bakar config: line {n}\n" for n in range(1, 8))
    rc = _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"], assume_yes=assume_yes)
    err = " ".join(capsys.readouterr().err.split())
    assert rc == 1
    assert f"could not confirm that the bakar on {HOST} supports release-workspace dispatch (exit 1)" in err
    assert "Invalid bakar config: line 1" in err
    assert "Invalid bakar config: line 5" in err
    assert "line 6" not in err
    assert "predates release-workspace dispatch" not in err
    assert "--yes does not override this" in err
    assert not {"check_workspace", "push", "ensure", "stream"} & set(rec.names())


def test_capability_probe_ssh_failure_is_reported_as_such(
    rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rec.capability_rc = 255
    rec.capability_stderr = "Connection refused\n"
    assert _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"]) == 1
    err = capsys.readouterr().err
    assert f"could not probe the bakar on {HOST}" in err
    assert "Connection refused" in err
    assert "could not confirm" not in err
    assert "push" not in rec.names()


def test_repo_policy_typo_exits_2_before_any_ssh(
    rec: Recorder, checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("BAKAR_REPO_POLICY", "reuze")
    rc = _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"])
    assert rc == 2
    assert "'reuze' is not a repository policy" in capsys.readouterr().err
    assert rec.calls == []


@pytest.mark.parametrize("policy", ["kas", "reuse", ""])
def test_valid_local_repo_policy_dispatches(
    rec: Recorder, checkout: Path, monkeypatch: pytest.MonkeyPatch, policy: str
) -> None:
    monkeypatch.setenv("BAKAR_REPO_POLICY", policy)
    assert _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"]) == 0
    # The remote is always told to reuse, whatever the local policy is.
    assert "BAKAR_REPO_POLICY=reuse" in rec.remote_script


def test_relative_worktree_root_exits_2_before_any_ssh(
    rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"], worktree_root=Path("wt"))
    assert rc == 2
    assert "[dispatch] worktree_root" in capsys.readouterr().err
    assert rec.calls == []


def test_push_targets_remote_clone_and_ref(rec: Recorder, checkout: Path) -> None:
    _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"])
    push = next(argv for name, argv in rec.calls if name == "push")
    assert push[:3] == ["git", "-C", str(checkout)]
    assert f"ssh://{HOST}{WORKSPACE}/meta-avocado" in push
    assert push[-1] == f"{COMMIT}:refs/bakar/feature-x/{COMMIT[:12]}"


def test_push_bounds_ssh_when_user_sets_none(rec: Recorder, checkout: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.delenv("GIT_SSH", raising=False)
    _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"])
    cmd = rec.push_env["GIT_SSH_COMMAND"]
    for opt in ("BatchMode=yes", "ConnectTimeout=15", "ServerAliveInterval=15", "ServerAliveCountMax=4"):
        assert opt in cmd


def test_push_keeps_user_git_ssh_command(rec: Recorder, checkout: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -i mykey")
    _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"])
    assert rec.push_env["GIT_SSH_COMMAND"] == "ssh -i mykey"


def test_push_keeps_user_git_ssh(rec: Recorder, checkout: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.setenv("GIT_SSH", "/usr/local/bin/my-ssh")
    _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"])
    assert "GIT_SSH_COMMAND" not in rec.push_env
    assert rec.push_env["GIT_SSH"] == "/usr/local/bin/my-ssh"


def test_push_keeps_core_ssh_command(rec: Recorder, checkout: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.delenv("GIT_SSH", raising=False)
    rec.core_ssh_command = "ssh -F /home/u/cfg\n"
    _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"])
    assert "GIT_SSH_COMMAND" not in rec.push_env


def test_ensure_script_gets_the_long_timeout(checkout: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    rec = Recorder(monkeypatch)

    def capture(host: str, script: str, **kw: Any) -> subprocess.CompletedProcess[str]:
        if not script.startswith("bakar settings get "):
            seen.update(kw)
        return subprocess.CompletedProcess(["ssh"], 0, "", "")

    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", capture)
    _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"])
    assert rec.push_env is not None
    assert seen["timeout"] == remote_dispatch.DELIVERY_SCRIPT_TIMEOUT_SECONDS
    assert remote_dispatch.DELIVERY_SCRIPT_TIMEOUT_SECONDS > dispatch_ssh.PROBE_TIMEOUT_SECONDS


def test_push_failure_stops_before_ensure(rec: Recorder, checkout: Path) -> None:
    rec.push_rc = 128
    rc = _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"])
    assert rc == 128
    assert "ensure" not in rec.names()
    assert "stream" not in rec.names()


def test_push_failure_from_shallow_checkout_names_the_host_fetch(
    rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    rec.push_rc = 1
    monkeypatch.setattr("bakar.steps.layer_delivery.is_shallow", lambda _checkout: True)
    _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"])
    out = capsys.readouterr().err
    assert "shallow" in out
    assert "git -C" in out
    assert "fetch" in out


@pytest.mark.parametrize("snapshot", [False, True])
def test_marker_inputs(rec: Recorder, checkout: Path, snapshot: bool) -> None:
    rec.snapshot = snapshot
    _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"])
    script = rec.ensure_script
    assert "pc1" in script
    assert str(checkout) in script
    assert f'"snapshot": {"true" if snapshot else "false"}' in script
    assert f"{WORKSPACE}/.bakar/worktrees" in script


def test_ensure_failure_reports_reason(rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rec.ensure_rc = 5
    rc = _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"])
    assert rc == 5
    assert "stream" not in rec.names()
    err = capsys.readouterr().err
    assert "another" in err.lower() or "marker" in err.lower()


def test_remote_argv_cwd_and_env(rec: Recorder, checkout: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KAS_WORK_DIR", "/local/ws")
    monkeypatch.setenv("BAKAR_FOO", "bar")
    local = [
        "build",
        str(checkout / "kas" / "machine" / "m.yml"),
        "-w",
        "/local/ws",
        "--workspace=/x",
        "--on",
        HOST,
        "-y",
    ]
    rc = _dispatch(
        checkout,
        str(checkout / "kas" / "machine" / "m.yml"),
        local,
        worktree_root=Path("/srv/wt"),
        build_dir_template="b-{worktree}-{stem}",
    )
    assert rc == 0
    script = rec.remote_script
    assert "cd /srv/wt/feature-x/meta-avocado" in script
    assert "BAKAR_REPO_POLICY=reuse" in script
    assert "BAKAR_WORKTREE_BUILD_DIR=b-feature-x-{stem}" in script
    assert "BAKAR_FOO=bar" in script
    assert "KAS_WORK_DIR" not in script
    assert "BAKAR_SCCACHE_DIST=0" in script
    line = _remote_argv_line(script)
    assert line.endswith("bakar build kas/machine/m.yml")
    assert str(checkout) not in line
    assert "-w" not in line.split()
    assert "--on" not in line


def test_colon_joined_relative_kas_arg(rec: Recorder, checkout: Path) -> None:
    cwd = checkout / "kas"
    kas_arg = "machine/m.yml:extra.yml"
    rc = _dispatch(checkout, kas_arg, ["build", kas_arg], invoking_cwd=cwd)
    assert rc == 0
    assert _remote_argv_line(rec.remote_script).endswith("bakar build kas/machine/m.yml:kas/extra.yml")


def test_kas_segment_outside_checkout_exits_2(rec: Recorder, checkout: Path, tmp_path: Path) -> None:
    outside = tmp_path / "other.yml"
    outside.write_text("header: {version: 14}\n")
    kas_arg = f"kas/machine/m.yml:{outside}"
    rc = _dispatch(checkout, kas_arg, ["build", kas_arg])
    assert rc == 2
    assert rec.calls == []


def _rewritten_argv(local: list[str], kas_arg: str, checkout: Path, cwd: Path) -> list[str]:
    return avocado_argv.build_remote_argv(local, kas_arg, avocado_argv.rewrite_kas_arg(kas_arg, checkout, cwd))


def test_getvar_argv_strips_dispatch_options_and_rewrites_every_segment(checkout: Path) -> None:
    kas_arg = f"{checkout}/kas/machine/m.yml:{checkout}/kas/extra.yml"
    local = ["--verbose", "getvar", "--on", HOST, "-y", "--detach", "-w", "/ws", kas_arg, "DISTRO_VERSION", "-r", "foo"]
    assert _rewritten_argv(local, kas_arg, checkout, checkout) == [
        "--verbose",
        "getvar",
        "kas/machine/m.yml:kas/extra.yml",
        "DISTRO_VERSION",
        "-r",
        "foo",
    ]


def test_bitbake_argv_strips_dispatch_options_and_keeps_command_tail(checkout: Path) -> None:
    kas_arg = str(checkout / "kas" / "machine" / "m.yml")
    local = ["bitbake", kas_arg, "--yes", "--on=" + HOST, "-c", "cleansstate", "htop"]
    assert _rewritten_argv(local, kas_arg, checkout, checkout) == [
        "bitbake",
        "kas/machine/m.yml",
        "-c",
        "cleansstate",
        "htop",
    ]


def test_inspect_argv_rewrites_a_kas_stack_typed_after_f(checkout: Path) -> None:
    kas_arg = f"{checkout}/kas/machine/m.yml:{checkout}/kas/extra.yml"
    local = ["inspect", "busybox", "-f", kas_arg, "--on", HOST]
    assert _rewritten_argv(local, kas_arg, checkout, checkout) == [
        "inspect",
        "busybox",
        "-f",
        "kas/machine/m.yml:kas/extra.yml",
    ]


def test_build_argv_is_unchanged_by_the_generic_cases(checkout: Path) -> None:
    kas_arg = str(checkout / "kas" / "machine" / "m.yml")
    local = ["build", kas_arg, "--on", HOST, "-y", "-w", "/ws"]
    assert _rewritten_argv(local, kas_arg, checkout, checkout) == ["build", "kas/machine/m.yml"]


def test_plan_printed_without_prompt(rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rec.snapshot = True
    rec.untracked = ["notes.txt", "kas/new.yml"]
    _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"])
    err = " ".join(capsys.readouterr().err.split())
    root = f"{WORKSPACE}/.bakar/worktrees"
    assert "dispatch plan" in err
    assert f"{root}/feature-x/meta-avocado" in err
    assert f"{WORKSPACE}/meta-avocado/.git/worktrees" in err
    assert "bakar-delivered.json" in err
    assert f"bookkeeping files in {root} (created if missing)" in err
    assert ".feature-x.lock, .feature-x.pending, .feature-x.build.lock" in err
    assert f"refs/bakar/feature-x/{COMMIT[:12]}" in err
    assert f"{WORKSPACE}/build-m-feature-x" in err
    assert "snapshot of uncommitted changes: yes" in err
    assert "untracked paths the snapshot carries: notes.txt kas/new.yml" in err
    assert "nothing is deleted" in err


def test_plan_lists_the_paths_removed_from_the_index(
    rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rec.snapshot = True
    rec.untracked = ["notes.txt"]
    rec.removed = ["conf/local.log"]
    _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"])
    err = " ".join(capsys.readouterr().err.split())
    assert "untracked paths the snapshot carries: conf/local.log notes.txt" in err


def test_plan_lists_at_most_twenty_untracked_paths(
    rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rec.snapshot = True
    rec.untracked = [f"f{i:02d}" for i in range(23)]
    _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"])
    err = capsys.readouterr().err
    assert "f19" in err
    assert "f20" not in err
    assert "and 3 more" in err


def test_plan_names_no_untracked_paths_without_a_snapshot(
    rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rec.untracked = ["never-shown"]
    _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"])
    assert "untracked" not in capsys.readouterr().err


def test_interrupted_stream_returns_130(
    rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # run_remote_build resets the unit-seen flag before streaming, so the stream
    # itself must record that a unit was announced; monkeypatch restores the flag.
    monkeypatch.setattr(dispatch_follow._stream_state, "unit_seen", False)

    class _InterruptAfterUnit(KeyboardInterrupt):
        def __init__(self) -> None:
            dispatch_follow._stream_state.unit_seen = True
            super().__init__()

    rec.stream = _InterruptAfterUnit
    rc = _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"])
    assert rc == 130
    err = capsys.readouterr().err
    assert f"bakar stop --on {HOST}" in err
    assert "bakar triage" in err
    assert "surface" not in rec.names()


def test_lost_stream_skips_run_id(rec: Recorder, checkout: Path) -> None:
    rec.stream = (255, [], False)
    rc = _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"])
    assert rc == dispatch_follow._DISPATCH_LOST_EXIT
    assert "surface" not in rec.names()


def test_remote_failure_rc_propagates(rec: Recorder, checkout: Path) -> None:
    rec.stream = (1, ["Run `bakar triage 20260101-000000-4242` for details.\n"], True)
    rc = _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"])
    assert rc == 1
    assert ("surface", (HOST, WORKSPACE / "build-m-feature-x", 1)) in rec.calls


def test_unusable_name_exits_2_before_any_remote_write(
    rec: Recorder, checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def unusable(_checkout: Path, _worktree: Any) -> str:
        return sanitize_delivered_name("...")

    monkeypatch.setattr(layer_delivery, "delivered_name", unusable)
    rc = _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml", "--on", HOST])
    assert rc == 2
    assert "no usable characters" in capsys.readouterr().err
    # Refused before the host is contacted at all, not only before a write.
    assert not {"snapshot", "preflight", "capability", "check_workspace", "push", "ensure", "stream"} & set(rec.names())


def test_snapshot_failure_exits_1_before_any_ssh(
    rec: Recorder, checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def too_big(_checkout: Path, *, cap_mb: int, held_back: Any = ()) -> tuple[str, bool]:
        raise layer_delivery.DeliveryError("untracked files exceed the cap")

    monkeypatch.setattr(layer_delivery, "snapshot_commit", too_big)
    rc = _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"])
    assert rc == 1
    assert "untracked files exceed the cap" in capsys.readouterr().err
    assert rec.names() == ["delivered_name"]


def test_hyphen_host_rejected(rec: Recorder, checkout: Path) -> None:
    rc = ad.dispatch_avocado_build(
        "-oProxyCommand=x",
        ad.AvocadoDispatchRequest(
            workspace=WORKSPACE,
            checkout=checkout,
            worktree=None,
            kas_yaml=checkout / "kas" / "machine" / "m.yml",
            kas_arg="kas/machine/m.yml",
            local_args=["build", "kas/machine/m.yml"],
            release="scarthgap",
            worktree_root=None,
            build_dir_template=None,
            cap_mb=64,
            invoking_cwd=checkout,
        ),
        remote_dispatch.DispatchFlags(sccache_dist=False, assume_yes=False),
    )
    assert rc == 1
    # Only the local name and snapshot ran; nothing reached ssh or git push.
    assert not {"preflight", "capability", "check_workspace", "push", "ensure", "stream"} & set(rec.names())


def test_strip_workspace_option_forms() -> None:
    args = ["build", "-w", "/a", "--workspace", "/b", "--workspace=/c", "-w/d", "k.yml"]
    assert avocado_argv.strip_workspace_option(args) == ["build", "k.yml"]


def test_strip_workspace_option_in_short_clusters() -> None:
    assert avocado_argv.strip_workspace_option(["build", "-kw", "/a", "k.yml"]) == ["build", "-k", "k.yml"]
    assert avocado_argv.strip_workspace_option(["build", "-kw/a", "k.yml"]) == ["build", "-k", "k.yml"]
    assert avocado_argv.strip_workspace_option(["build", "-nk", "k.yml"]) == ["build", "-nk", "k.yml"]


def test_remote_env_names_the_build_dir_with_the_worktree_filled_in() -> None:
    # The checkout directory is always meta-avocado, so a host reading {worktree}
    # from it would give every dispatch one shared build directory.
    kw = {"kas_arg": "kas/machine/m.yml", "workspace": "/srv/ws/scarthgap"}
    assert avocado_argv.remote_env(None, "feature-x", **kw)["BAKAR_WORKTREE_BUILD_DIR"] == "build-{stem}-feature-x"
    assert avocado_argv.remote_env("b-{stem}", "feature-x", **kw)["BAKAR_WORKTREE_BUILD_DIR"] == "b-{stem}"
    assert avocado_argv.remote_env("{worktree}/{stem}", "w1", **kw)["BAKAR_WORKTREE_BUILD_DIR"] == "w1/{stem}"


def test_remote_env_does_not_forward_removed_container_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BAKAR_" + "CONTAINER", "1")
    monkeypatch.setenv("BAKAR_" + "HOST_MODE", "0")
    monkeypatch.setenv("BAKAR_OTHER", "1")
    env = avocado_argv.remote_env(None, "feature-x", kas_arg="kas/machine/m.yml", workspace="/srv/ws/scarthgap")
    assert env["BAKAR_OTHER"] == "1"
    assert not {"BAKAR_" + "CONTAINER", "BAKAR_" + "HOST_MODE"} & env.keys()


def test_remote_env_does_not_forward_host_local_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KAS_REPO_REF_DIR", "/srv/only-here/refs")
    env = avocado_argv.remote_env(None, "feature-x", kas_arg="kas/machine/m.yml", workspace="/srv/ws/scarthgap")
    assert "KAS_REPO_REF_DIR" not in env


def test_remote_env_carries_the_dispatch_kas_and_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BAKAR_DISPATCH_KAS", "/local/leak.yml")
    monkeypatch.setenv("BAKAR_DISPATCH_WORKSPACE", "/local/leak-ws")
    env = avocado_argv.remote_env(None, "feature-x", kas_arg="kas/machine/m.yml", workspace="/srv/ws/scarthgap")
    assert env["BAKAR_DISPATCH_KAS"] == "kas/machine/m.yml"
    assert env["BAKAR_DISPATCH_WORKSPACE"] == "/srv/ws/scarthgap"
    assert env["BAKAR_REPO_POLICY"] == "reuse"
    assert env["BAKAR_WORKTREE_BUILD_DIR"] == "build-{stem}-feature-x"


def test_meta_avocado_dispatch_forwards_the_rewritten_kas_and_workspace(
    rec: Recorder, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BAKAR_DISPATCH_KAS", "/local/leak.yml")
    kas = str(checkout / "kas" / "machine" / "m.yml")
    assert _dispatch(checkout, kas, ["build", kas, "--on", HOST, "-y"]) == 0
    script = rec.remote_script
    # absolute, so a later `feed describe` from the login directory resolves it
    assert "BAKAR_DISPATCH_KAS=/srv/ws/scarthgap/.bakar/worktrees/feature-x/meta-avocado/kas/machine/m.yml" in script
    assert f"BAKAR_DISPATCH_WORKSPACE={WORKSPACE}" in script
    assert "/local/leak.yml" not in script


def test_layer_dispatch_forwards_the_rewritten_kas_and_workspace(
    lrec: LayerRec, layer: Any, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BAKAR_DISPATCH_WORKSPACE", "/local/leak-ws")
    kas = str(checkout / "kas" / "machine" / "m.yml")
    assert _layer_dispatch(checkout, layer, kas, ["build", kas, "--on", HOST, "-y"]) == 0
    script = lrec.rec.remote_script
    assert "BAKAR_DISPATCH_KAS=/srv/ws/scarthgap/.bakar/worktrees/meta-foo/main/meta-foo/kas/machine/m.yml" in script
    assert f"BAKAR_DISPATCH_WORKSPACE={WORKSPACE}" in script
    assert "/local/leak-ws" not in script


@pytest.mark.parametrize(
    "forbidden", ["rm ", "worktree remove", "worktree prune", "reset --hard", "clean -f", "--force"]
)
def test_dispatched_scripts_carry_no_destructive_command(rec: Recorder, checkout: Path, forbidden: str) -> None:
    assert _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml", "--on", HOST]) == 0
    assert forbidden not in rec.ensure_script
    assert forbidden not in rec.remote_script


# Fragments of a command that deletes, moves or prunes on the host. A delivered
# script carrying any of them could cost the shared workspace data.
_DESTRUCTIVE = (
    "rm ",
    " gc",
    "rmdir",
    " mv ",
    "unlink",
    "--prune",
    "--del",
    "reset --hard",
    "worktree remove",
    "worktree prune",
    "--force",
)


@settings(max_examples=25, deadline=None)
@given(
    snapshot=st.booleans(),
    assume_yes=st.booleans(),
    worktree_root=st.sampled_from([None, Path("/srv/wt"), Path("/home/u/.bakar wt")]),
    build_dir_template=st.sampled_from([None, "b-{worktree}-{stem}"]),
    sccache_dist=st.booleans(),
)
def test_every_avocado_dispatch_plan_and_script_is_non_destructive(  # noqa: PLR0913 - one argument per hypothesis strategy
    tmp_path_factory: pytest.TempPathFactory,
    snapshot: bool,
    assume_yes: bool,
    worktree_root: Path | None,
    build_dir_template: str | None,
    sccache_dist: bool,
) -> None:
    built: list[remote_dispatch.DispatchPlan] = []

    # __init__ rather than __post_init__: the base dataclass's generated __init__
    # only calls a __post_init__ that existed when it was decorated.
    class _Recording(remote_dispatch.DispatchPlan):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            built.append(self)

    co = tmp_path_factory.mktemp("prop") / "feature-x"
    with pytest.MonkeyPatch.context() as mp:
        rec = Recorder(mp)
        rec.snapshot = snapshot
        rec.untracked = ["notes.txt"]
        mp.setattr(remote_dispatch, "DispatchPlan", _Recording)
        rc = _dispatch(
            co,
            "kas/machine/m.yml",
            ["build", "kas/machine/m.yml", "--on", HOST],
            assume_yes=assume_yes,
            worktree_root=worktree_root,
            build_dir_template=build_dir_template,
            sccache_dist=sccache_dist,
        )
    assert rc == 0
    assert len(built) == 1
    assert all(plan.deletes == [] for plan in built)
    assert rec.ensure_script and rec.remote_script
    for fragment in _DESTRUCTIVE:
        assert fragment not in rec.ensure_script, fragment
        assert fragment not in rec.remote_script, fragment


def _config_answer(monkeypatch: pytest.MonkeyPatch, answer: Any) -> None:
    def run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(subprocess, "run", run)


@pytest.mark.parametrize(
    "error", [subprocess.TimeoutExpired(["git"], 10), FileNotFoundError("git")], ids=["timeout", "oserror"]
)
def test_unreadable_core_ssh_command_counts_as_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    _config_answer(monkeypatch, error)
    assert ad._user_ssh_configured(tmp_path, {}) is True


def test_absent_core_ssh_command_is_not_configured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config_answer(monkeypatch, subprocess.CompletedProcess(["git"], 1, "", ""))
    assert ad._user_ssh_configured(tmp_path, {}) is False


def test_set_core_ssh_command_is_configured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config_answer(monkeypatch, subprocess.CompletedProcess(["git"], 0, "ssh -F cfg\n", ""))
    assert ad._user_ssh_configured(tmp_path, {}) is True


def test_git_failure_other_than_absent_key_counts_as_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config_answer(monkeypatch, subprocess.CompletedProcess(["git"], 128, "", "fatal: not a git repository"))
    assert ad._user_ssh_configured(tmp_path, {}) is True


def test_env_ssh_command_wins_without_asking_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config_answer(monkeypatch, AssertionError("git must not be asked"))
    assert ad._user_ssh_configured(tmp_path, {"GIT_SSH_COMMAND": "ssh -i k"}) is True
    assert ad._user_ssh_configured(tmp_path, {"GIT_SSH": "/bin/ssh"}) is True


def test_push_ssh_command_is_built_from_the_shared_bounds() -> None:
    expected = " ".join(["ssh", *dispatch_ssh.SSH_BOUND_OPTS, "-o", "BatchMode=yes"])
    assert expected == ad._PUSH_SSH_COMMAND


def test_delivery_script_timeout_says_the_host_answered_and_the_script_may_still_run(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rec = Recorder(monkeypatch)

    def capture(host: str, script: str, **_kw: Any) -> subprocess.CompletedProcess[str]:
        if script.startswith("bakar settings get "):
            return subprocess.CompletedProcess(["ssh"], 0, "", "")
        timed_out = dispatch_ssh.CaptureTimedOut(["ssh"], 255, "", "could not reach pc2: no response within 600s")
        timed_out.timeout = 600.0
        return timed_out

    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", capture)
    rc = _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"])
    out = capsys.readouterr().err
    assert rc == 255
    assert "stream" not in rec.names()
    assert "did not finish within 600s" in out
    assert "may still be running" in out
    assert "delivery lock" in out
    assert "could not reach" not in out
    assert "exit status 255" not in out


PIN_A = "1" * 40
PIN_B = "2" * 40
OTHER = "9" * 40
PINNED = {
    "meta-a": {"url": "https://example.invalid/a.git", "commit": PIN_A},
    "meta-b": {"url": "https://example.invalid/b.git", "commit": PIN_B},
}
ARGV = ["build", "kas/machine/m.yml", "--on", HOST]


def _frozen(pin: str) -> str:
    return f"1\t{pin}\t1\t1\t0\t-\t-"


def test_stale_pins_refused_before_push(rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Both shared clones are off their pins and each already has a dirty side checkout.
    rec.probe_rows = {0: f"1\t{OTHER}\t1\t1\t1\t{OTHER}\t0", 1: f"1\t{OTHER}\t1\t1\t1\t{OTHER}\t0"}
    rc = _dispatch(checkout, "kas/machine/m.yml", ARGV, pinned_repos=PINNED)
    out = " ".join(capsys.readouterr().err.split())
    assert rc == 1
    assert not {"push", "ensure", "stream"} & set(rec.names())
    assert "meta-a" in out
    assert "meta-b" in out
    # The console wraps the long path, so the unwrapped message is checked by its pieces.
    assert "Move the clean clones to their pins with: bakar sync" in out
    assert f"kas/machine/m.yml --on {HOST}" in out.replace("/ kas", "/kas")


PATCHED = {
    "meta-a": {
        **PINNED["meta-a"],
        "patches": {"rust-lints": {"repo": "meta-avocado", "path": "kas/patches/meta-a/rust-lints"}},
    },
    "meta-b": PINNED["meta-b"],
}
NULLED = {"meta-a": {**PINNED["meta-a"], "patches": {"rust-lints": None}}, "meta-b": PINNED["meta-b"]}


def test_patched_frozen_clone_refused_before_push(
    rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rec.probe_rows = {0: _frozen(PIN_A), 1: _frozen(PIN_B)}
    rc = _dispatch(checkout, "kas/machine/m.yml", ARGV, pinned_repos=PATCHED)
    out = " ".join(capsys.readouterr().err.split())
    assert rc == 1
    assert not {"push", "ensure", "stream"} & set(rec.names())
    assert "meta-a" in out
    assert PATCHES_BLOCKING in out
    assert "bbappend" in out
    assert "always runs under the reuse policy" in out
    assert "Move the clean clones to their pins" not in out
    assert "meta-b (" not in out


def test_nulled_patch_entries_do_not_stop_dispatch(rec: Recorder, checkout: Path) -> None:
    rec.probe_rows = {0: _frozen(PIN_A), 1: _frozen(PIN_B)}
    assert _dispatch(checkout, "kas/machine/m.yml", ARGV, pinned_repos=NULLED) == 0
    assert "push" in rec.names()


def test_pins_ok_dispatch_proceeds(rec: Recorder, checkout: Path) -> None:
    rec.probe_rows = {0: _frozen(PIN_A), 1: _frozen(PIN_B)}
    assert _dispatch(checkout, "kas/machine/m.yml", ARGV, pinned_repos=PINNED) == 0
    assert "pin_probe" in rec.names()
    assert "push" in rec.names()


def test_side_repos_listed_in_plan(rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # meta-a is off its pin with no side checkout yet: the build will create one, which does not stop dispatch.
    rec.probe_rows = {0: f"1\t{OTHER}\t1\t1\t0\t-\t-", 1: _frozen(PIN_B)}
    assert _dispatch(checkout, "kas/machine/m.yml", ARGV, pinned_repos=PINNED) == 0
    out = capsys.readouterr().err
    assert "side checkouts the host build will use:" in out
    assert "meta-a" in out.split("side checkouts the host build will use:")[1]
    assert "meta-b" not in out.split("side checkouts the host build will use:")[1].split("snapshot")[0]


def test_incomplete_pin_probe_refuses(rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rec.probe_error = 255
    rc = _dispatch(checkout, "kas/machine/m.yml", ARGV, pinned_repos=PINNED)
    out = " ".join(capsys.readouterr().err.split())
    assert rc == 1
    assert f"the shared-clone pin check on {HOST} did not complete:" in out
    assert not {"push", "ensure", "stream"} & set(rec.names())


def test_incomplete_pin_probe_does_not_print_host_control_characters(
    rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rec.probe_error = 255
    rec.probe_stderr = "ssh: \x1b]0;pwned\x07broken\x1b[2J"
    rc = _dispatch(checkout, "kas/machine/m.yml", ARGV, pinned_repos=PINNED)
    err = capsys.readouterr().err
    assert rc == 1
    assert "\x1b]0;pwned" not in err
    assert "\x1b[2J" not in err
    assert "pwned" in err


def test_pin_check_runs_after_workspace_check(rec: Recorder, checkout: Path) -> None:
    rec.probe_rows = {0: _frozen(PIN_A), 1: _frozen(PIN_B)}
    _dispatch(checkout, "kas/machine/m.yml", ARGV, pinned_repos=PINNED)
    names = rec.names()
    assert names.index("check_workspace") < names.index("pin_probe") < names.index("push")
    # A refused workspace never reaches the pin probe.
    rec.calls.clear()
    rec.workspace_error = "release mismatch"
    _dispatch(checkout, "kas/machine/m.yml", ARGV, pinned_repos=PINNED)
    assert "pin_probe" not in rec.names()


def test_yes_does_not_bypass_pin_check(rec: Recorder, checkout: Path) -> None:
    rec.probe_rows = {0: f"1\t{OTHER}\t1\t1\t1\t{OTHER}\t0", 1: _frozen(PIN_B)}
    rc = _dispatch(checkout, "kas/machine/m.yml", [*ARGV, "--yes"], pinned_repos=PINNED, assume_yes=True)
    assert rc == 1
    assert "pin_probe" in rec.names()
    assert not {"push", "ensure", "stream"} & set(rec.names())


def test_plan_names_workspace_and_source(rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _dispatch(checkout, "kas/machine/m.yml", ARGV, workspace_source="--workspace flag") == 0
    assert f"{WORKSPACE} (--workspace flag)" in capsys.readouterr().err
    assert _dispatch(checkout, "kas/machine/m.yml", ARGV) == 0
    assert f"{WORKSPACE} (release routing)" in capsys.readouterr().err


_WRITES = {"push", "ensure", "stream", "surface", "snapshot"}


def test_dry_run_stale_prints_table_and_exits_1_without_push(
    rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rec.probe_rows = {0: f"1\t{OTHER}\t1\t1\t1\t{OTHER}\t0", 1: _frozen(PIN_B)}
    rc = _dispatch(checkout, "kas/machine/m.yml", ARGV, pinned_repos=PINNED, dry_run=True)
    out = " ".join(capsys.readouterr().err.split())
    assert rc == 1
    assert not _WRITES & set(rec.names())
    assert "meta-a" in out
    assert "meta-b" in out
    assert "shared-clone pin states on the host:" in out
    assert "Move the clean clones to their pins with: bakar sync" in out
    assert "dry run: nothing was pushed" not in out
    # The plan, with its workspace line, is printed before the refusal.
    assert f"{WORKSPACE} (release routing)" in out


def test_dry_run_patched_frozen_clone_prints_table_and_refuses(
    rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rec.probe_rows = {0: _frozen(PIN_A), 1: _frozen(PIN_B)}
    rc = _dispatch(checkout, "kas/machine/m.yml", ARGV, pinned_repos=PATCHED, dry_run=True)
    out = " ".join(capsys.readouterr().err.split())
    assert rc == 1
    assert not _WRITES & set(rec.names())
    assert "shared-clone pin states on the host:" in out
    assert PATCHES_BLOCKING in out


def test_dry_run_clean_exits_0_without_push(rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rec.probe_rows = {0: _frozen(PIN_A), 1: _frozen(PIN_B)}
    rc = _dispatch(checkout, "kas/machine/m.yml", ARGV, pinned_repos=PINNED, dry_run=True)
    out = " ".join(capsys.readouterr().err.split())
    assert rc == 0
    assert not _WRITES & set(rec.names())
    assert {"preflight", "capability", "check_workspace", "pin_probe"} <= set(rec.names())
    assert f"dry run: nothing was pushed or created on {HOST}" in out
    assert f"refs/bakar/feature-x/{COMMIT[:12]}" in out
    assert f"{WORKSPACE} (release routing)" in out


def test_dry_run_does_not_write_snapshot_object(
    rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rec.snapshot = True
    rec.untracked = ["notes.txt"]
    rc = _dispatch(checkout, "kas/machine/m.yml", ARGV, dry_run=True)
    out = " ".join(capsys.readouterr().err.split())
    assert rc == 0
    assert "snapshot" not in rec.names()
    assert "snapshot_preview" in rec.names()
    assert f"<snapshot of HEAD {COMMIT[:12]}, computed at dispatch>" in out
    assert "notes.txt" in out


CORE_PINNED = {
    "bitbake": {"url": "https://example.invalid/bitbake.git", "commit": PIN_A},
    "openembedded-core": {"url": "https://example.invalid/oe-core.git", "commit": PIN_B},
}


def _core_off_pin(rec: Recorder) -> None:
    # bitbake is frozen; openembedded-core is clean but off its pin, with no side checkout yet.
    rec.probe_rows = {0: _frozen(PIN_A), 1: f"1\t{OTHER}\t1\t1\t0\t-\t-"}


def test_precheck_pairs_core(rec: Recorder, checkout: Path) -> None:
    _core_off_pin(rec)
    assert _dispatch(checkout, "kas/machine/m.yml", ARGV, pinned_repos=CORE_PINNED) == 0
    assert "push" in rec.names()


def test_plan_side_checkout_line_replaces_control_characters(
    rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    evil = "meta-\x1b[2Ka"
    pinned = {evil: PINNED["meta-a"], "meta-b": PINNED["meta-b"]}
    rec.probe_rows = {0: f"1\t{OTHER}\t1\t1\t0\t-\t-", 1: _frozen(PIN_B)}
    assert _dispatch(checkout, "kas/machine/m.yml", ARGV, pinned_repos=pinned) == 0
    out = capsys.readouterr().err
    assert "\x1b[2K" not in out
    assert "meta-?[2Ka" in out


# Golden outputs of a meta-avocado dispatch, recorded before the dispatch core was split from its
# target description. They pin the rendered plan, the push argv and the remote scripts byte for byte.
# The plan is compared with whitespace collapsed because rich wraps it at the terminal width.
GOLDEN_PLAN = (
    "dispatch plan -> pc2 workspace: /srv/ws/scarthgap (release routing) "
    "bakar: the host's own bakar, because the test suite offers no copy "
    "+ worktree /srv/ws/scarthgap/.bakar/worktrees/feature-x/meta-avocado (created, or moved to the delivered commit), "
    "with its git admin directory an entry under /srv/ws/scarthgap/meta-avocado/.git/worktrees "
    "holding the delivery marker bakar-delivered.json "
    "+ bookkeeping files in /srv/ws/scarthgap/.bakar/worktrees (created if missing): "
    ".feature-x.lock, .feature-x.pending, .feature-x.build.lock "
    "+ ref refs/bakar/feature-x/aaaaaaaaaaaa in /srv/ws/scarthgap/meta-avocado "
    "+ build directory /srv/ws/scarthgap/build-m-feature-x "
    "nothing is deleted on the host "
    "snapshot of uncommitted changes: yes "
    "untracked paths the snapshot carries: notes.txt kas/new.yml"
)
GOLDEN_PUSH = [
    "git",
    "-C",
    "<CO>",
    "push",
    "--receive-pack=git -c receive.autogc=false receive-pack",
    "ssh://pc2/srv/ws/scarthgap/meta-avocado",
    f"{COMMIT}:refs/bakar/feature-x/{COMMIT[:12]}",
]
GOLDEN_SHA = {
    "capability": "1c78548f9ee41f8131ce5f7d1753a22388d8874806cb0e633c1fd132873e38c6",
    "ensure": "664e77324f24272d3650ef475911d53627c32ffaa4bd55071616730a77492f35",
    "remote": "47953875b46ee6245df1b4c7241ff7f87cdfe27ce2a8a5585526dcde3ad83740",
}


class _FrozenDatetime:
    @staticmethod
    def now(_tz: object = None) -> datetime.datetime:
        return datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.UTC)


def _golden_run(
    rec: Recorder, checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[str, list[str], dict[str, str]]:
    for key in [k for k in os.environ if k.startswith(("BAKAR_", "KAS_"))]:
        monkeypatch.delenv(key)
    monkeypatch.setattr(layer_delivery_remote, "datetime", _FrozenDatetime)
    rec.snapshot = True
    rec.untracked = ["notes.txt", "kas/new.yml"]
    kas = "kas/machine/m.yml"
    assert _dispatch(checkout, kas, ["build", kas, "--on", HOST], pinned_repos={}) == 0
    co = str(checkout)

    def norm(text: str) -> str:
        return text.replace(os.path.realpath(co), "<CO>").replace(co, "<CO>")

    def sha(text: str) -> str:
        # A detached run names its systemd unit after the wall clock and a random suffix.
        stable = re.sub(r"bakar-dispatch-\d{8}-\d{6}-[0-9a-f]{6}", "bakar-dispatch-<ID>", norm(text))
        return hashlib.sha256(stable.encode()).hexdigest()

    push = [norm(a) for a in next(a for n, a in rec.calls if n == "push")]
    plan = " ".join(norm(capsys.readouterr().err).split())
    shas = {
        "capability": sha(rec.capability_script),
        "ensure": sha(rec.ensure_script),
        "remote": sha(rec.remote_script),
    }
    return plan, push, shas


def test_golden_meta_avocado_dispatch_outputs(
    rec: Recorder, checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plan, push, shas = _golden_run(rec, checkout, monkeypatch, capsys)
    assert plan == GOLDEN_PLAN
    assert push == GOLDEN_PUSH
    assert shas == GOLDEN_SHA


# --- layer-repository dispatch ---------------------------------------------

LAYER_NAME = "meta-foo"
LAYER_WRITES = {"ensure_repo", "push", "ensure", "stream"}
LAYER_ARGV = ["build", "kas/machine/m.yml", "--on", HOST]


class LayerRec:
    """A :class:`Recorder` that also tells the bare-repository script from the worktree script."""

    def __init__(self, rec: Recorder, monkeypatch: pytest.MonkeyPatch) -> None:
        self.rec = rec
        self.repo_rc = 0
        self.repo_script = ""
        inner = dispatch_ssh._ssh_bash_capture

        def capture(host: str, script: str, **kw: Any) -> subprocess.CompletedProcess[str]:
            if "git init -q --bare" in script:
                rec.calls.append(("ensure_repo", host))
                self.repo_script = script
                return subprocess.CompletedProcess(["ssh"], self.repo_rc, "", "not bare")
            return inner(host, script, **kw)

        monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", capture)


@pytest.fixture
def lrec(rec: Recorder, monkeypatch: pytest.MonkeyPatch) -> LayerRec:
    return LayerRec(rec, monkeypatch)


@pytest.fixture
def layer(checkout: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from bakar import bsp_detect

    found = bsp_detect.LayerRepo(
        checkout=checkout,
        name=LAYER_NAME,
        dependency={},
        is_linked_worktree=False,
        checkout_name=checkout.name,
        branch="main",
        entry=checkout / "kas" / "machine" / "m.yml",
    )
    monkeypatch.setattr(bsp_detect, "layer_repo_of", lambda _kas, **_kw: found)
    return found


def _layer_dispatch(checkout: Path, layer: Any, kas_arg: str, local_args: list[str], **overrides: Any) -> int:
    layer_repo_dir = overrides.pop("layer_repo_dir", None)
    kwargs: dict[str, Any] = {
        "workspace": WORKSPACE,
        "checkout": checkout,
        "worktree": None,
        "kas_yaml": checkout / "kas" / "machine" / "m.yml",
        "kas_arg": kas_arg,
        "local_args": local_args,
        "release": "scarthgap",
        "worktree_root": None,
        "build_dir_template": None,
        "cap_mb": 64,
        "invoking_cwd": checkout,
        "workspace_source": "[workspaces] template",
    }
    flags = {
        "sccache_dist": overrides.pop("sccache_dist", False),
        "assume_yes": overrides.pop("assume_yes", False),
        "dry_run": overrides.pop("dry_run", False),
    }
    kwargs.update(overrides)
    return ad.dispatch_layer_build(
        HOST,
        ad.AvocadoDispatchRequest(**kwargs),
        layer,
        layer_repo_dir,
        remote_dispatch.DispatchFlags(**flags),
    )


def test_layer_call_order_and_probe_command(lrec: LayerRec, layer: Any, checkout: Path) -> None:
    rc = _layer_dispatch(checkout, layer, "kas/machine/m.yml", LAYER_ARGV)
    assert rc == 0
    assert lrec.rec.names() == [
        "snapshot",
        "preflight",
        "local_version",
        "capability",
        "check_workspace",
        "ensure_repo",
        "push",
        "ensure",
        "stream",
        "surface",
    ]
    assert lrec.rec.capability_script == "bakar settings get dispatch.layer_repo_dir\n"
    assert ("check_workspace", (HOST, str(WORKSPACE), "scarthgap")) in lrec.rec.calls


def test_layer_bare_repository_is_the_push_target_and_never_meta_avocado(
    lrec: LayerRec, layer: Any, checkout: Path
) -> None:
    bare = f"{WORKSPACE}/.bakar/layers/{LAYER_NAME}.git"
    assert _layer_dispatch(checkout, layer, "kas/machine/m.yml", LAYER_ARGV) == 0
    push = next(a for n, a in lrec.rec.calls if n == "push")
    assert f"ssh://{HOST}{bare}" in push
    assert f"{COMMIT}:refs/bakar/main/{COMMIT[:12]}" in push
    assert "--force" not in push
    assert not any("meta-avocado" in arg for arg in push)
    assert lrec.repo_script == layer_delivery_remote.ensure_bare_repo_script(bare)
    ensure = lrec.rec.ensure_script
    assert f"repo_git={bare}\n" in ensure
    assert 'git -C "$repo_git" worktree add' in ensure
    assert f"root={WORKSPACE}/.bakar/worktrees/{LAYER_NAME}\n" in ensure
    assert "meta-avocado" not in ensure


def test_layer_repo_dir_setting_and_worktree_root_are_honoured(lrec: LayerRec, layer: Any, checkout: Path) -> None:
    rc = _layer_dispatch(
        checkout,
        layer,
        "kas/machine/m.yml",
        LAYER_ARGV,
        layer_repo_dir=Path("/srv/layers"),
        worktree_root=Path("/srv/wt"),
    )
    assert rc == 0
    push = next(a for n, a in lrec.rec.calls if n == "push")
    assert f"ssh://{HOST}/srv/layers/{LAYER_NAME}.git" in push
    assert f"root=/srv/wt/{LAYER_NAME}\n" in lrec.rec.ensure_script
    assert f"cd /srv/wt/{LAYER_NAME}/main/{LAYER_NAME} || exit 1" in lrec.rec.remote_script


def test_layer_remote_command_drops_local_workspace_and_passes_the_routed_one(
    lrec: LayerRec, layer: Any, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KAS_WORK_DIR", "/local/ws")
    kas = str(checkout / "kas" / "machine" / "m.yml")
    local = ["build", kas, "-w", "/local/ws", "--workspace=/x", "--on", HOST, "-y"]
    assert _layer_dispatch(checkout, layer, kas, local, build_dir_template="b-{worktree}-{stem}") == 0
    script = lrec.rec.remote_script
    line = _remote_argv_line(script)
    assert line.endswith(f"bakar build kas/machine/m.yml --workspace {WORKSPACE}")
    assert "/local/ws" not in line
    assert "/x" not in line.split()
    assert "-w" not in line.split()
    assert "--on" not in line
    assert "BAKAR_REPO_POLICY=reuse" in script
    assert f"BAKAR_WORKTREE_BUILD_DIR=b-{LAYER_NAME}-main-{{stem}}" in script
    assert "KAS_WORK_DIR" not in script


def test_layer_workspace_option_stays_before_a_terminator(lrec: LayerRec, layer: Any, checkout: Path) -> None:
    local = ["build", "kas/machine/m.yml", "--on", HOST, "--", "bitbake", "x"]
    assert _layer_dispatch(checkout, layer, "kas/machine/m.yml", local) == 0
    line = _remote_argv_line(lrec.rec.remote_script)
    assert line.endswith(f"bakar build kas/machine/m.yml --workspace {WORKSPACE} -- bitbake x")


def test_layer_kas_segment_outside_the_checkout_is_refused_before_any_call(
    lrec: LayerRec, layer: Any, checkout: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    outside = tmp_path / "other.yml"
    outside.write_text("header: {version: 14}\n")
    kas_arg = f"kas/machine/m.yml:{outside}"
    assert _layer_dispatch(checkout, layer, kas_arg, ["build", kas_arg]) == 2
    assert lrec.rec.calls == []
    err = " ".join(capsys.readouterr().err.split())
    assert "would not exist in the delivered worktree" in err
    assert "layer repository checkout" in err


@pytest.mark.parametrize("assume_yes", [False, True])
def test_layer_old_host_bakar_is_refused_even_with_yes(
    lrec: LayerRec, layer: Any, checkout: Path, capsys: pytest.CaptureFixture[str], assume_yes: bool
) -> None:
    lrec.rec.capability_rc = 2
    lrec.rec.capability_stderr = "Unknown key: dispatch.layer_repo_dir\n"
    rc = _layer_dispatch(checkout, layer, "kas/machine/m.yml", LAYER_ARGV, assume_yes=assume_yes)
    err = " ".join(capsys.readouterr().err.split())
    assert rc == 1
    assert "supports layer-repository dispatch" in err
    assert "does not know dispatch.layer_repo_dir" in err
    assert "update bakar on the host" in err
    assert "layer entry with the kas policy" in err
    # The meta-avocado wording does not apply to a layer dispatch.
    assert "release-workspace dispatch" not in err
    assert "BAKAR_REPO_POLICY" not in err
    assert "--yes does not override this" in err
    assert not ({"check_workspace"} | LAYER_WRITES) & set(lrec.rec.names())


def test_layer_probe_ssh_failure_is_not_reported_as_an_outdated_bakar(
    lrec: LayerRec, layer: Any, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lrec.rec.capability_rc = 255
    lrec.rec.capability_stderr = "Connection refused\n"
    assert _layer_dispatch(checkout, layer, "kas/machine/m.yml", LAYER_ARGV, assume_yes=True) == 1
    err = capsys.readouterr().err
    assert f"could not probe the bakar on {HOST}" in err
    assert "update it" not in err
    assert "could not confirm" not in err
    assert not ({"check_workspace"} | LAYER_WRITES) & set(lrec.rec.names())


def test_layer_workspace_mismatch_refuses_before_any_write(lrec: LayerRec, layer: Any, checkout: Path) -> None:
    lrec.rec.workspace_error = "workspace declares another release"
    assert _layer_dispatch(checkout, layer, "kas/machine/m.yml", LAYER_ARGV) == 1
    assert not LAYER_WRITES & set(lrec.rec.names())


def test_layer_repository_path_that_is_not_bare_stops_before_the_push(
    lrec: LayerRec, layer: Any, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lrec.repo_rc = layer_delivery_remote.EXIT_NOT_BARE
    rc = _layer_dispatch(checkout, layer, "kas/machine/m.yml", LAYER_ARGV)
    assert rc == layer_delivery_remote.EXIT_NOT_BARE
    assert "is not a bare repository" in capsys.readouterr().err
    assert not {"push", "ensure", "stream"} & set(lrec.rec.names())


def _host_build_dir(layer: Any, delivered: str, template: str | None = None) -> str:
    """The build directory the host's own naming gives the layer worktree delivered as ``delivered``.

    The host's worktree is a linked worktree of the bare repository at
    ``<root>/<layer name>/<delivered>``, so it is built by hand here as the
    host's ``layer_repo_of`` would return it, not derived from the local checkout.
    """
    from bakar import build_layout

    host = bsp_detect_mod.LayerRepo(
        checkout=Path(f"/srv/wt/{layer.name}/{delivered}"),
        name=layer.name,
        dependency={},
        is_linked_worktree=True,
        checkout_name=delivered,
        branch=delivered,
        entry=Path(f"/srv/wt/{layer.name}/{delivered}/kas/machine/m.yml"),
    )
    # Path | None is not narrowed before it reaches Path.
    return build_layout.layer_build_dir_name(host, host.entry, template)  # ty: ignore[invalid-argument-type]


def _planned_build_dir(capsys: pytest.CaptureFixture[str], workspace: Path) -> str:
    err = " ".join(capsys.readouterr().err.split())
    match = re.search(rf"build directory {re.escape(str(workspace))}/(\S+)", err)
    assert match is not None, err
    return match.group(1)


@pytest.mark.parametrize("linked", [False, True])
def test_layer_plan_names_the_host_build_directory_for_either_local_checkout(
    lrec: LayerRec, layer: Any, checkout: Path, capsys: pytest.CaptureFixture[str], linked: bool
) -> None:
    from dataclasses import replace

    local = replace(layer, is_linked_worktree=linked, checkout_name="wt-one", branch="feat-x")
    assert _layer_dispatch(checkout, local, "kas/machine/m.yml", LAYER_ARGV) == 0
    delivered = "wt-one" if linked else "feat-x"
    expected = _host_build_dir(local, delivered)
    assert expected == f"build-m-{LAYER_NAME}-{delivered}"
    assert _planned_build_dir(capsys, WORKSPACE) == expected
    assert ("surface", (HOST, WORKSPACE / expected, 0)) in lrec.rec.calls


def test_layer_plan_build_directory_uses_the_sanitised_delivered_name(
    lrec: LayerRec, layer: Any, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from dataclasses import replace

    local = replace(layer, branch="feat/odd name")
    assert _layer_dispatch(checkout, local, "kas/machine/m.yml", LAYER_ARGV) == 0
    delivered = layer_delivery.layer_delivery_name(local)
    assert delivered != "feat/odd name"
    assert _planned_build_dir(capsys, WORKSPACE) == _host_build_dir(local, delivered)


def _host_resolved_build_dir(script: str, layer_name: str, delivered: str) -> str:
    """The directory a host bakar of any version picks for the delivered layer, given the dispatched script.

    The host reads ``BAKAR_WORKTREE_BUILD_DIR`` from the script and names the build
    from the layer worktree it sits in: ``<root>/<layer>/<delivered>/<layer>``, so
    its checkout directory is the layer's name.
    """
    from bakar import build_layout

    # The assignment sits inside nested shell quoting, so the quote characters around it are skipped.
    match = re.search(r"BAKAR_WORKTREE_BUILD_DIR=([^\s'\"]+)", script)
    assert match is not None, script
    template = match.group(1)
    checkout = Path(f"/srv/wt/{layer_name}/{delivered}/{layer_name}")
    host = bsp_detect_mod.LayerRepo(
        checkout=checkout,
        name=layer_name,
        dependency={},
        is_linked_worktree=True,
        checkout_name=checkout.name,
        branch=delivered,
        entry=checkout / "kas" / "machine" / "m.yml",
    )
    # Path | None is not narrowed before it reaches Path.
    return build_layout.layer_build_dir_name(host, host.entry, template)  # ty: ignore[invalid-argument-type]


def _layer_dispatch_build_dir(
    lrec: LayerRec, layer: Any, checkout: Path, capsys: pytest.CaptureFixture[str], **overrides: Any
) -> tuple[str, str]:
    """Dispatch ``layer`` and return the planned build directory and the one the host resolves."""
    from dataclasses import replace

    layer = replace(layer, **overrides)
    assert _layer_dispatch(checkout, layer, "kas/machine/m.yml", LAYER_ARGV) == 0
    planned = _planned_build_dir(capsys, WORKSPACE)
    delivered = layer_delivery.layer_delivery_name(layer)
    resolved = _host_resolved_build_dir(lrec.rec.remote_script, layer.name, delivered)
    assert ("surface", (HOST, WORKSPACE / planned, 0)) in lrec.rec.calls
    return planned, resolved


def test_layer_plan_prints_the_directory_the_host_resolves_and_the_run_id_lookup_reads(
    lrec: LayerRec, layer: Any, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Requirements (d) and (e): the host builds in what the dispatched template
    # renders to, with no help from a host-side naming change.
    planned, resolved = _layer_dispatch_build_dir(lrec, layer, checkout, capsys)
    assert planned == resolved == f"build-m-{LAYER_NAME}-main"


def test_layer_same_layer_under_two_delivered_names_gets_two_build_directories(
    lrec: LayerRec, layer: Any, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    one = _layer_dispatch_build_dir(lrec, layer, checkout, capsys, branch="one")
    two = _layer_dispatch_build_dir(lrec, layer, checkout, capsys, branch="two")
    assert one[0] == one[1] != two[0]
    assert two[0] == two[1]


def test_layer_two_layers_under_one_delivered_name_get_two_build_directories(
    lrec: LayerRec, layer: Any, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    foo = _layer_dispatch_build_dir(lrec, layer, checkout, capsys)
    bar = _layer_dispatch_build_dir(lrec, layer, checkout, capsys, name="meta-bar")
    assert foo[0] == foo[1] != bar[0]
    assert bar[0] == bar[1]


def test_layer_and_meta_avocado_with_one_stem_get_two_build_directories(
    lrec: LayerRec, layer: Any, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    layer_dir, _ = _layer_dispatch_build_dir(lrec, layer, checkout, capsys, branch="feature-x")
    assert _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml", "--on", HOST]) == 0
    meta_dir = _planned_build_dir(capsys, WORKSPACE)
    assert meta_dir == "build-m-feature-x"
    assert layer_dir == f"build-m-{LAYER_NAME}-feature-x"


def test_layer_checkout_directory_is_the_layer_name_never_meta_avocado(
    lrec: LayerRec, layer: Any, checkout: Path
) -> None:
    # The host recognises a meta-avocado checkout by a directory of that name, so a
    # layer delivered below one would no longer be classified as a layer.
    assert _layer_dispatch(checkout, layer, "kas/machine/m.yml", LAYER_ARGV) == 0
    delivered = f"{WORKSPACE}/.bakar/worktrees/{LAYER_NAME}/main/{LAYER_NAME}"
    assert f'dest="$root/$name/{LAYER_NAME}"' in lrec.rec.ensure_script
    assert f"cd {delivered}" in lrec.rec.remote_script
    # The build guard checks the same path, not a meta-avocado one.
    assert lrec.rec.remote_script.count(delivered) >= 2
    assert "meta-avocado" not in lrec.rec.remote_script


def test_layer_named_meta_avocado_is_refused_before_the_host_is_contacted(
    lrec: LayerRec, layer: Any, checkout: Path
) -> None:
    from dataclasses import replace

    assert _layer_dispatch(checkout, replace(layer, name="meta-avocado"), "kas/machine/m.yml", LAYER_ARGV) == 2
    assert lrec.rec.names() == []


def test_layer_plan_lines(lrec: LayerRec, layer: Any, checkout: Path, capsys: pytest.CaptureFixture[str]) -> None:
    lrec.rec.snapshot = True
    lrec.rec.untracked = ["notes.txt"]
    assert _layer_dispatch(checkout, layer, "kas/machine/m.yml", LAYER_ARGV) == 0
    err = " ".join(capsys.readouterr().err.split())
    root = f"{WORKSPACE}/.bakar/worktrees/{LAYER_NAME}"
    build_dir = _host_build_dir(layer, "main")
    assert build_dir == f"build-m-{LAYER_NAME}-main"
    assert err.index(f"workspace: {WORKSPACE} ([workspaces] template)") < err.index("+ ")
    assert f"bare repository {WORKSPACE}/.bakar/layers/{LAYER_NAME}.git (created if absent)" in err
    assert f"worktree {root}/main/{LAYER_NAME} " in err
    assert f"an entry under {WORKSPACE}/.bakar/layers/{LAYER_NAME}.git/worktrees holding the delivery marker" in err
    assert f"bookkeeping files in {root}" in err
    assert f"build directory {WORKSPACE}/{build_dir}" in err
    assert "shared-clone pin check runs on the host when the build starts" in err
    assert "snapshot of uncommitted changes: yes" in err
    assert "nothing is deleted" in err
    assert ("surface", (HOST, WORKSPACE / build_dir, 0)) in lrec.rec.calls
    # The host classifies its own shared clones at build start; no probe from here.
    assert "pin_probe" not in lrec.rec.names()


def test_layer_dry_run_stops_after_the_probe_and_workspace_check(
    lrec: LayerRec, layer: Any, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _layer_dispatch(checkout, layer, "kas/machine/m.yml", LAYER_ARGV, dry_run=True) == 0
    assert lrec.rec.names() == ["snapshot_preview", "preflight", "local_version", "capability", "check_workspace"]
    out = " ".join(capsys.readouterr().err.split())
    assert out.rstrip().endswith(f"dry run: nothing was pushed or created on {HOST}")


def test_layer_dry_run_prints_the_plan_before_a_workspace_refusal(
    lrec: LayerRec, layer: Any, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lrec.rec.workspace_error = "workspace declares another release"
    assert _layer_dispatch(checkout, layer, "kas/machine/m.yml", LAYER_ARGV, dry_run=True) == 1
    out = " ".join(capsys.readouterr().err.split())
    assert out.index("dispatch plan") < out.index("remote workspace check failed")
    assert not LAYER_WRITES & set(lrec.rec.names())


def test_layer_plan_and_scripts_are_non_destructive(lrec: LayerRec, layer: Any, checkout: Path) -> None:
    assert _layer_dispatch(checkout, layer, "kas/machine/m.yml", LAYER_ARGV) == 0
    push = next(a for n, a in lrec.rec.calls if n == "push")
    assert not {"--force", "-f", "--delete", "--prune", "--mirror", "--force-with-lease"} & set(push)
    for script in (lrec.repo_script, lrec.rec.ensure_script):
        assert not re.search(r"\brm\b|worktree (remove|prune)|--force|git gc|branch -[dD]", script)


def _write_kas(path: Path, text: str = "header: {version: 14}\n") -> None:
    path.write_text(text)


def test_referenced_untracked_overlay_is_carried_and_unreferenced_kas_file_is_held_back(
    rec: Recorder, checkout: Path
) -> None:
    _write_kas(checkout / "kas" / "overlay.yml")
    _write_kas(checkout / "kas" / "stray.yml")
    rec.snapshot = True
    rec.untracked = ["kas/overlay.yml", "kas/stray.yml", "recipes/new.bb"]
    rc = _dispatch(checkout, "kas/machine/m.yml:kas/overlay.yml", ["build", "kas/machine/m.yml:kas/overlay.yml"])
    assert rc == 0
    assert rec.held_back_seen == [("snapshot", ["kas/stray.yml"])]


def test_overlay_included_by_a_named_file_is_not_held_back(rec: Recorder, checkout: Path) -> None:
    _write_kas(checkout / "kas" / "machine" / "m.yml", "header: {version: 14, includes: [kas/inc.yml]}\n")
    _write_kas(checkout / "kas" / "inc.yml")
    rec.snapshot = True
    rec.untracked = ["kas/inc.yml"]
    assert _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"]) == 0
    assert rec.held_back_seen == [("snapshot", [])]


def test_dry_run_previews_with_the_same_hold_back(rec: Recorder, checkout: Path) -> None:
    _write_kas(checkout / "kas" / "stray.yml")
    rec.snapshot = True
    rec.untracked = ["kas/stray.yml", "notes.txt"]
    assert _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"], dry_run=True) == 0
    assert rec.held_back_seen == [("snapshot_preview", ["kas/stray.yml"])]
    assert "snapshot" not in rec.names()


def test_layer_delivery_passes_no_hold_back(rec: Recorder, checkout: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_kas(checkout / "kas" / "stray.yml")
    rec.snapshot = True
    rec.untracked = ["kas/stray.yml"]
    request = ad.AvocadoDispatchRequest(
        workspace=WORKSPACE,
        checkout=checkout,
        worktree=None,
        kas_yaml=checkout / "kas" / "machine" / "m.yml",
        kas_arg="kas/machine/m.yml",
        local_args=["build", "kas/machine/m.yml"],
        release="scarthgap",
        worktree_root=None,
        build_dir_template=None,
        cap_mb=64,
        invoking_cwd=checkout,
        checkout_label=ad._LAYER_LABEL,
    )
    seen: list[int] = []

    # A layer delivery must call the snapshot functions without the keyword.
    def strict(_checkout: Path, *, cap_mb: int) -> tuple[str, bool]:
        seen.append(cap_mb)
        raise layer_delivery.DeliveryError("stop after the snapshot call")

    monkeypatch.setattr(layer_delivery, "snapshot_commit", strict)
    flags = remote_dispatch.DispatchFlags(sccache_dist=False, assume_yes=False)
    assert ad._deliver(HOST, request, flags, ad._meta_avocado_target) == 1
    assert seen == [64]


def _stray_files(checkout: Path, count: int) -> list[str]:
    names = [f"kas/stray{i:02d}.yml" for i in range(count)]
    for name in names:
        _write_kas(checkout / name)
    return names


def test_plan_lists_the_held_back_kas_files_after_the_untracked_block(
    rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _stray_files(checkout, 1)
    rec.snapshot = True
    rec.untracked = ["notes.txt", "kas/stray00.yml"]
    _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"])
    err = " ".join(capsys.readouterr().err.split())
    heading = "untracked kas files the stack does not include, not delivered: kas/stray00.yml"
    assert heading in err
    assert err.index("untracked paths the snapshot carries: notes.txt") < err.index(heading)
    carried = err.split("untracked paths the snapshot carries:")[1].split("untracked kas files")[0]
    assert "kas/stray00.yml" not in carried


def test_plan_caps_the_held_back_list_at_twenty(
    rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rec.untracked = _stray_files(checkout, 23)
    rec.snapshot = True
    _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"])
    err = capsys.readouterr().err
    assert "kas/stray19.yml" in err
    assert "kas/stray20.yml" not in err
    assert "and 3 more" in err


@pytest.mark.parametrize("dry_run", [True, False])
def test_plan_submodule_warning(
    rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str], dry_run: bool
) -> None:
    rec.unsent = ["lib/vendored"]
    assert _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"], dry_run=dry_run) == 0
    err = " ".join(capsys.readouterr().err.split())
    assert "warning: content of these submodules and nested repositories is not delivered: lib/vendored" in err


def test_plan_is_unchanged_when_nothing_is_held_back(
    rec: Recorder, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rec.snapshot = True
    rec.untracked = ["notes.txt", "kas/new.yml"]
    _dispatch(checkout, "kas/machine/m.yml", ["build", "kas/machine/m.yml"])
    err = capsys.readouterr().err
    assert "not delivered" not in err
    assert "held back" not in err


def test_query_preflight_refuses_whitespace_host_without_traceback_or_ssh(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("a subprocess was started for an unsafe host")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    assert ad._query_preflight("a b") is False
    out = " ".join(capsys.readouterr().err.split())
    assert "remote preflight failed" in out
    assert "whitespace" in out
    assert "Traceback" not in out


def test_query_preflight_prints_a_bracketed_dash_host_literally(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("a subprocess was started for an unsafe host")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    assert ad._query_preflight("-[/x]") is False
    out = " ".join(capsys.readouterr().err.split())
    assert "-[/x]" in out
    assert "must not begin with" in out


def test_capability_probe_failure_with_a_bracketed_host_does_not_raise(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        dispatch_ssh, "_ssh_bash_capture", lambda host, cmd, **kw: subprocess.CompletedProcess(["ssh"], 255, "", "")
    )
    assert ad._check_remote_capability("h[/x]", "some.key") == 255
    assert "h[/x]" in capsys.readouterr().err
