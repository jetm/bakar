"""A mirrored ``--on`` build runs a copy of this bakar, or says why the host's own one runs."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bakar import self_package
from bakar.steps import dispatch_follow, dispatch_ssh, host_copy
from bakar.steps import remote_dispatch as rd
from bakar.steps.host_copy import CopyProbe
from bakar.steps.host_copy_script import HOST_OWN, HostBakar

pytestmark = pytest.mark.unit

HOST = "pc2"
WS = Path("/srv/work/ws")
COPY = "/home/me/.local/share/bakar/dispatch/0.46.0-0123456789abcdef"
LABEL = "bakar 0.46.0 (bbbbbbbbbbbb)"
OTHER = "bakar 0.39.0 (aaaaaaaaaaaa)"
READY = CopyProbe(host=HOST, state="ready", copy_dir=COPY)
INSTALLABLE = CopyProbe(host=HOST, state="installable", copy_dir=COPY)
# A long reason with a bracket: it must be neither wrapped nor read as markup.
REASON = "pc2 has no [uv] and no Python 3.14 that uv finds (`uv python install 3.14` there adds it) and no flock"
UNAVAILABLE = CopyProbe(host=HOST, state="unavailable", reason=REASON)
FAILURE = "the install on pc2 failed with exit status 1: no [/x] left on the device"


class Dispatch:
    """One mirrored dispatch with every host contact replaced and recorded in order."""

    def __init__(self) -> None:
        self.found = READY
        self.install_failure: str | None = None
        self.host_version = LABEL
        self.events: list[str] = []
        self.script = ""
        self.options = dispatch_follow.FollowOptions()
        self.check_result: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(["ssh"], 0, "", "")

    def capture(self, host: str, script: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert "bakar settings get " in script, "a test must not reach a host"
        assert script.startswith(HostBakar(COPY).path_lines()[0])
        self.events.append("copy_check")
        return self.check_result

    def probe(self, host: str) -> CopyProbe:
        assert host == HOST
        self.events.append("probe")
        return self.found

    def install(self, found: CopyProbe) -> str | None:
        assert found is self.found
        self.events.append("install")
        return self.install_failure

    def preflight(self, host: str) -> tuple[bool, str | None]:
        self.events.append("version")
        return True, self.host_version

    def plan(self, host: str, plan: rd.DispatchPlan) -> None:
        self.events.append("plan")
        self.print_plan(host, plan)

    print_plan = staticmethod(rd.print_dispatch_plan)

    def rsync(self, argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert argv[0] == "rsync"
        self.events.append("rsync")
        return subprocess.CompletedProcess(argv, 0)

    def follow(self, host: str, script: str, ws_root: Path, *, options: dispatch_follow.FollowOptions) -> int:
        self.events.append("build")
        self.script, self.options = script, options
        return 0

    def run(self, *, yes: bool = False, detach: bool = False) -> int:
        return rd.dispatch_remote_build(
            HOST,
            rd.MirrorRequest(ws_root=WS, cwd=WS, local_args=["build", "my.yml", "--on", HOST]),
            rd.DispatchFlags(sccache_dist=False, assume_yes=yes, detach=detach),
        )


@pytest.fixture
def dispatch(monkeypatch: pytest.MonkeyPatch) -> Dispatch:
    fake = Dispatch()

    monkeypatch.setattr(host_copy, "probe", fake.probe)
    monkeypatch.setattr(host_copy, "install", fake.install)
    monkeypatch.setattr(self_package, "running", lambda: SimpleNamespace(label=LABEL))
    monkeypatch.setattr(rd, "preflight_remote", fake.preflight)
    monkeypatch.setattr(rd, "_local_bakar_version", lambda: LABEL)
    monkeypatch.setattr(rd, "print_dispatch_plan", fake.plan)
    monkeypatch.setattr(rd, "subprocess", SimpleNamespace(run=fake.rsync))
    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", fake.capture)
    monkeypatch.setattr(dispatch_follow, "run_remote_build", fake.follow)
    return fake


@pytest.mark.parametrize("detach", [False, True])
def test_ready_copy_builds_without_an_install_or_a_version_check(
    dispatch: Dispatch, capsys: pytest.CaptureFixture[str], *, detach: bool
) -> None:
    dispatch.host_version = OTHER

    assert dispatch.run(detach=detach) == 0

    assert dispatch.events == ["probe", "plan", "copy_check", "rsync", "build"]
    for line in HostBakar(COPY).path_lines():
        assert line in dispatch.script.splitlines()
    assert dispatch.options.host_bakar == HostBakar(COPY)
    assert dispatch.options.detach is detach
    lines = capsys.readouterr().err.splitlines()
    assert f"  bakar: {LABEL} in {COPY}" in lines
    assert not [line for line in lines if line.startswith(f"  + {HOST}:{COPY}")]


def test_missing_copy_is_planned_then_installed_then_the_workspace_is_sent(
    dispatch: Dispatch, capsys: pytest.CaptureFixture[str]
) -> None:
    dispatch.found = INSTALLABLE

    assert dispatch.run() == 0

    assert dispatch.events == ["probe", "plan", "install", "copy_check", "rsync", "build"]
    assert dispatch.options.host_bakar == HostBakar(COPY)
    lines = capsys.readouterr().err.splitlines()
    assert f"  bakar: {LABEL}, to be installed in {COPY}; the host's own bakar stays unchanged" in lines
    writes = [line for line in lines if line.startswith("  + ")]
    assert writes[0].startswith(f"  + {HOST}:{COPY}/: ")
    assert writes[1].startswith(f"  + {WS}/ -> ")


def test_no_copy_possible_and_same_bakar_on_the_host_builds_with_it(
    dispatch: Dispatch, capsys: pytest.CaptureFixture[str]
) -> None:
    dispatch.found = UNAVAILABLE

    assert dispatch.run() == 0

    assert dispatch.events == ["probe", "version", "plan", "rsync", "build"]
    assert dispatch.options.host_bakar == HOST_OWN
    assert "dispatch/0.46.0" not in dispatch.script
    assert f"  bakar: the host's own bakar, because {REASON}" in capsys.readouterr().err.splitlines()


def test_no_copy_possible_and_different_bakar_refuses_before_the_plan(
    dispatch: Dispatch, capsys: pytest.CaptureFixture[str]
) -> None:
    dispatch.found = UNAVAILABLE
    dispatch.host_version = OTHER

    assert dispatch.run() == 1

    assert dispatch.events == ["probe", "version"]
    err = capsys.readouterr().err
    assert "bakar mismatch" in err
    assert err.splitlines()[-1] == f"bakar could not use a copy of itself on {HOST}: {REASON}"


def test_yes_runs_the_hosts_different_bakar_and_the_plan_says_why(
    dispatch: Dispatch, capsys: pytest.CaptureFixture[str]
) -> None:
    dispatch.found = UNAVAILABLE
    dispatch.host_version = OTHER

    assert dispatch.run(yes=True) == 0

    assert dispatch.options.host_bakar == HOST_OWN
    lines = capsys.readouterr().err.splitlines()
    assert "--yes: proceeding despite the bakar mismatch." in lines
    assert f"  bakar: the host's own bakar, because {REASON}" in lines


def test_failed_install_and_different_bakar_sends_nothing(
    dispatch: Dispatch, capsys: pytest.CaptureFixture[str]
) -> None:
    dispatch.found = INSTALLABLE
    dispatch.install_failure = FAILURE
    dispatch.host_version = OTHER

    assert dispatch.run() == 1

    assert dispatch.events == ["probe", "plan", "install", "version"]
    assert capsys.readouterr().err.splitlines()[-1] == f"bakar could not use a copy of itself on {HOST}: {FAILURE}"


@pytest.mark.parametrize(("version", "yes"), [(LABEL, False), (OTHER, True)])
def test_failed_install_says_why_the_hosts_own_bakar_builds(
    dispatch: Dispatch, capsys: pytest.CaptureFixture[str], version: str, *, yes: bool
) -> None:
    dispatch.found = INSTALLABLE
    dispatch.install_failure = FAILURE
    dispatch.host_version = version

    assert dispatch.run(yes=yes) == 0

    assert dispatch.events == ["probe", "plan", "install", "version", "rsync", "build"]
    assert dispatch.options.host_bakar == HOST_OWN
    assert "dispatch/0.46.0" not in dispatch.script
    assert f"bakar: {HOST} runs its own bakar, because {FAILURE}" in capsys.readouterr().err.splitlines()


@pytest.mark.parametrize("detail", ["", "Warning: [old] key\nPermission denied (publickey)."])
@pytest.mark.parametrize("yes", [False, True])
def test_unreachable_host_is_contacted_once(
    dispatch: Dispatch, capsys: pytest.CaptureFixture[str], detail: str, *, yes: bool
) -> None:
    dispatch.found = CopyProbe(host=HOST, state="unreachable", reason=detail)

    assert dispatch.run(yes=yes) == 1

    assert dispatch.events == ["probe"]
    err = capsys.readouterr().err
    assert f"remote preflight failed for {HOST}" in err
    assert err.endswith(f"{detail}\n")


@pytest.mark.parametrize(
    ("result", "rc", "said"),
    [
        (subprocess.CompletedProcess(["ssh"], 2, "", "Invalid bakar config: [/x]\n"), 1, "cannot start"),
        (subprocess.CompletedProcess(["ssh"], 11, "", ""), 11, "could not be used"),
        (subprocess.CompletedProcess(["ssh"], 255, "", "Connection reset\n"), 1, "ssh exit 255"),
        (dispatch_ssh.CaptureTimedOut(["ssh"], 255, "", "could not reach pc2"), 1, "no answer within"),
    ],
)
def test_copy_that_cannot_start_is_found_before_anything_is_mirrored(
    dispatch: Dispatch,
    capsys: pytest.CaptureFixture[str],
    result: subprocess.CompletedProcess[str],
    rc: int,
    said: str,
) -> None:
    dispatch.check_result = result

    assert dispatch.run() == rc

    assert dispatch.events == ["probe", "plan", "copy_check"]
    err = capsys.readouterr().err
    assert said in err
    assert "could not reach" not in err
    if result.returncode == 2:
        assert "Invalid bakar config: [/x]" in err


def test_text_from_the_host_keeps_its_emoji_codes(capsys: pytest.CaptureFixture[str]) -> None:
    rd.report_unreachable(HOST, "motd :smile: [/x]")

    assert "motd :smile: [/x]" in capsys.readouterr().err


def test_unsafe_workspace_is_refused_before_the_look_for_a_copy(dispatch: Dispatch) -> None:
    rc = rd.dispatch_remote_build(
        HOST,
        rd.MirrorRequest(ws_root=Path("/"), cwd=WS, local_args=[]),
        rd.DispatchFlags(sccache_dist=False, assume_yes=True),
    )

    assert (rc, dispatch.events) == (1, [])


def test_plan_prints_the_bakar_line_after_the_workspace(capsys: pytest.CaptureFixture[str]) -> None:
    line = "the host's own bakar, because [/x] " + "long " * 40 + "reason"

    rd.print_dispatch_plan(HOST, rd.DispatchPlan(writes=["/ws"], workspace="/srv/ws", bakar=line))

    lines = capsys.readouterr().err.splitlines()
    assert lines[1:3] == ["  workspace: /srv/ws", f"  bakar: {line}"]


def test_mismatch_text_leaves_the_host_alone_and_names_yes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(rd, "_local_bakar_version", lambda: LABEL)

    assert rd.check_versions(OTHER, assume_yes=False) is False

    text = " ".join(capsys.readouterr().err.split())
    assert "git pull" not in text
    assert "uv tool install" not in text
    assert "own bakar is different" in text
    assert "--yes runs it anyway" in text
    assert LABEL in text
    assert OTHER in text
