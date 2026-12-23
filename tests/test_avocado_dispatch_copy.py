"""A delivered ``--on`` build or query runs a copy of this bakar, or says why the host's own one runs."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from bakar import bsp_detect, self_package
from bakar.steps import avocado_dispatch as ad
from bakar.steps import dispatch_follow, dispatch_ssh, host_copy, repo_reuse
from bakar.steps import remote_dispatch as rd
from bakar.steps.host_copy import CopyProbe
from bakar.steps.host_copy_script import (
    COPY_USE_LOCK_WAIT_SECONDS,
    EXIT_COPY_GONE,
    EXIT_NO_COPY_LOCK,
    HOST_OWN,
    HostBakar,
)
from tests.test_avocado_dispatch import HOST, PINNED, WORKSPACE, Recorder

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

KAS = "kas/machine/m.yml"
COPY = "/home/me/.local/share/bakar/dispatch/0.46.0-0123456789abcdef"
LABEL = "bakar 0.46.0 (bbbbbbbbbbbb)"
SAME_VERSION = "bakar 0.46.0 (aaaaaaaaaaaa)"
OTHER = "bakar 0.39.0 (aaaaaaaaaaaa)"
READY = CopyProbe(host=HOST, state="ready", copy_dir=COPY)
INSTALLABLE = CopyProbe(host=HOST, state="installable", copy_dir=COPY)
# A long reason with a bracket: it must be neither wrapped nor read as markup.
REASON = "pc2 has no [uv] and no Python 3.14 that uv finds (`uv python install 3.14` there adds it) and no flock"
UNAVAILABLE = CopyProbe(host=HOST, state="unavailable", reason=REASON)
FAILURE = "the install on pc2 failed with exit status 1: no [/x] left on the device"
HOST_WRITES = {"install", "ensure_repo", "push", "ensure", "stream", "query"}
NO_COPY = f"bakar could not use a copy of itself on {HOST}: "


class Fake:
    """One delivered build or query with every host contact replaced and recorded in order."""

    def __init__(self, checkout: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.checkout = checkout
        self.rec = Recorder(monkeypatch)
        self.rec.local_version = LABEL
        self.rec.preflight = (True, LABEL)
        self.found = READY
        self.install_failure: str | None = None
        self.query_result = subprocess.CompletedProcess(["ssh"], 0, "value\n", "")
        self.check_result = subprocess.CompletedProcess(["ssh"], 0, "", "")
        self.link_result = subprocess.CompletedProcess(["ssh"], 0, "", "")
        self.query_script = ""
        self.check_timeout = 0.0
        self.options = dispatch_follow.FollowOptions()
        delivery_capture = dispatch_ssh._ssh_bash_capture
        follow = dispatch_follow.run_remote_build

        def probe(host: str) -> CopyProbe:
            assert host == HOST
            self.rec.calls.append(("probe", host))
            return self.found

        def install(found: CopyProbe) -> str | None:
            assert found is self.found
            self.rec.calls.append(("install", found.host))
            return self.install_failure

        def capture(host: str, script: str, **kw: Any) -> subprocess.CompletedProcess[str]:
            if script == "true":
                self.rec.calls.append(("link_check", host))
                return self.link_result
            if script.startswith("cd "):
                self.rec.calls.append(("query", host))
                self.query_script = script
                return self.query_result
            if "git init -q --bare" in script:
                self.rec.calls.append(("ensure_repo", host))
                return subprocess.CompletedProcess(["ssh"], 0, "", "")
            if script.startswith("export PATH=") and "bakar settings get " in script:
                self.rec.calls.append(("copy_check", host))
                self.check_timeout = kw.get("timeout", 0)
                return self.check_result
            return delivery_capture(host, script, **kw)

        def run_remote_build(host: str, script: str, ws: Path, *, options: dispatch_follow.FollowOptions) -> int:
            self.options = options
            return follow(host, script, ws, options=options)

        monkeypatch.setattr(host_copy, "probe", probe)
        monkeypatch.setattr(host_copy, "install", install)
        monkeypatch.setattr(self_package, "running", lambda: SimpleNamespace(label=LABEL))
        monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", capture)
        monkeypatch.setattr(dispatch_follow, "run_remote_build", run_remote_build)

    def request(self, command: str, pinned_repos: dict | None = None) -> ad.AvocadoDispatchRequest:
        return ad.AvocadoDispatchRequest(
            workspace=WORKSPACE,
            checkout=self.checkout,
            worktree=None,
            kas_yaml=self.checkout / KAS,
            kas_arg=KAS,
            local_args=[command, KAS, "--on", HOST],
            release="scarthgap",
            worktree_root=None,
            build_dir_template=None,
            cap_mb=64,
            invoking_cwd=self.checkout,
            pinned_repos=pinned_repos or {},
        )

    def layer(self) -> bsp_detect.LayerRepo:
        return bsp_detect.LayerRepo(
            checkout=self.checkout,
            name="meta-foo",
            dependency={},
            is_linked_worktree=False,
            checkout_name=self.checkout.name,
            branch="main",
            entry=self.checkout / KAS,
        )

    def build(
        self, *, yes: bool = False, dry_run: bool = False, layer: bool = False, pinned_repos: dict | None = None
    ) -> int:
        flags = rd.DispatchFlags(sccache_dist=False, assume_yes=yes, dry_run=dry_run)
        request = self.request("build", pinned_repos)
        if layer:
            return ad.dispatch_layer_build(HOST, request, self.layer(), None, flags)
        return ad.dispatch_avocado_build(HOST, request, flags)

    def query(self) -> ad.QueryOutcome:
        return ad.dispatch_query(HOST, self.request("getvar"))

    def host_events(self) -> list[str]:
        local = {"delivered_name", "snapshot", "snapshot_preview", "local_version", "surface"}
        return [name for name in self.rec.names() if name not in local]


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fake:
    checkout = tmp_path / "wt" / "feature-x"
    (checkout / "kas" / "machine").mkdir(parents=True)
    (checkout / KAS).write_text("header: {version: 14}\n")
    return Fake(checkout, monkeypatch)


def _runs_copy(script: str) -> bool:
    """Whether ``script`` selects the copy and holds its lock; a script naming neither runs the host's own."""
    lines = [*HostBakar(COPY).path_lines(), *HostBakar(COPY).lock_lines()]
    found = [line in script.splitlines() for line in lines]
    assert all(found) or COPY not in script
    return all(found)


@pytest.mark.parametrize("layer", [False, True])
def test_ready_copy_builds_without_an_install_or_a_check_of_the_hosts_bakar(
    fake: Fake, capsys: pytest.CaptureFixture[str], *, layer: bool
) -> None:
    fake.rec.preflight = (True, OTHER)
    fake.rec.capability_rc = 2

    assert fake.build(layer=layer) == 0

    repo = ["ensure_repo"] if layer else []
    assert fake.host_events() == ["probe", "check_workspace", "copy_check", *repo, "push", "ensure", "stream"]
    assert _runs_copy(fake.rec.remote_script)
    assert fake.options.host_bakar == HostBakar(COPY)
    lines = capsys.readouterr().err.splitlines()
    assert f"  bakar: {LABEL} in {COPY}" in lines
    assert not [line for line in lines if line.startswith("  + ") and COPY in line]


@pytest.mark.parametrize("layer", [False, True])
def test_missing_copy_is_installed_after_every_check_and_before_every_other_write(
    fake: Fake, capsys: pytest.CaptureFixture[str], *, layer: bool
) -> None:
    fake.found = INSTALLABLE

    assert fake.build(layer=layer) == 0

    repo = ["ensure_repo"] if layer else []
    assert fake.host_events() == [
        "probe",
        "check_workspace",
        "install",
        "copy_check",
        *repo,
        "push",
        "ensure",
        "stream",
    ]
    assert _runs_copy(fake.rec.remote_script)
    assert fake.options.host_bakar == HostBakar(COPY)
    lines = capsys.readouterr().err.splitlines()
    assert f"  bakar: {LABEL}, to be installed in {COPY}; the host's own bakar stays unchanged" in lines
    assert COPY in next(line for line in lines if line.startswith("  + "))


@pytest.mark.parametrize("found", [READY, INSTALLABLE, UNAVAILABLE])
@pytest.mark.parametrize("layer", [False, True])
def test_dry_run_writes_nothing_and_names_the_bakar(
    fake: Fake, capsys: pytest.CaptureFixture[str], found: CopyProbe, *, layer: bool
) -> None:
    fake.found = found

    assert fake.build(dry_run=True, layer=layer) == 0

    assert not HOST_WRITES & set(fake.host_events())
    assert f"  bakar: {host_copy.plan_line(found)}" in capsys.readouterr().err.splitlines()


@pytest.mark.parametrize("layer", [False, True])
def test_dry_run_refuses_a_ready_copy_that_cannot_start(
    fake: Fake, capsys: pytest.CaptureFixture[str], *, layer: bool
) -> None:
    fake.check_result = subprocess.CompletedProcess(["ssh"], 2, "", "Invalid bakar config: bad\n")

    assert fake.build(dry_run=True, layer=layer) == 1

    assert not HOST_WRITES & set(fake.host_events())
    err = capsys.readouterr().err
    assert "Invalid bakar config: bad" in err
    assert "dry run:" not in err


def test_refused_workspace_leaves_no_copy(fake: Fake) -> None:
    fake.found = INSTALLABLE
    fake.rec.workspace_error = "release mismatch"

    assert fake.build(yes=True) == 1
    assert fake.query() == ad.QueryOutcome(kind="refused", rc=1)

    assert not HOST_WRITES & set(fake.host_events())


def test_refused_pin_check_leaves_no_copy(fake: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    fake.found = INSTALLABLE
    blocking = SimpleNamespace(state="off", blocking="off its pin")
    monkeypatch.setattr(repo_reuse, "pinned_entries", lambda _repos, _ws: [object()])
    monkeypatch.setattr(ad.pin_probe, "probe_host", lambda _host, _entries: [])
    monkeypatch.setattr(repo_reuse, "classify_facts", lambda *_a, **_kw: [blocking])
    monkeypatch.setattr(repo_reuse, "render_refusal", lambda _states, repair: repair)

    assert fake.build(yes=True, pinned_repos={"r": {}}) == 1

    assert not HOST_WRITES & set(fake.host_events())


@pytest.mark.parametrize(("version", "yes"), [(LABEL, False), (OTHER, True)])
def test_no_copy_possible_checks_the_hosts_bakar_and_builds_with_it(fake: Fake, version: str, *, yes: bool) -> None:
    fake.found = UNAVAILABLE
    fake.rec.preflight = (True, version)

    assert fake.build(yes=yes) == 0

    assert fake.host_events() == ["probe", "preflight", "capability", "check_workspace", "push", "ensure", "stream"]
    assert not _runs_copy(fake.rec.remote_script)
    assert fake.options.host_bakar == HOST_OWN


@pytest.mark.parametrize(("version", "yes"), [(LABEL, False), (OTHER, True)])
def test_failed_install_checks_the_hosts_bakar_and_builds_with_it(
    fake: Fake, capsys: pytest.CaptureFixture[str], version: str, *, yes: bool
) -> None:
    fake.found, fake.install_failure = INSTALLABLE, FAILURE
    fake.rec.preflight = (True, version)

    assert fake.build(yes=yes) == 0

    assert fake.host_events() == [
        "probe",
        "check_workspace",
        "install",
        "preflight",
        "capability",
        "push",
        "ensure",
        "stream",
    ]
    assert not _runs_copy(fake.rec.remote_script)
    assert fake.options.host_bakar == HOST_OWN
    assert f"bakar: {HOST} runs its own bakar, because {FAILURE}" in capsys.readouterr().err.splitlines()


@pytest.mark.parametrize(("found", "why"), [(UNAVAILABLE, REASON), (INSTALLABLE, FAILURE)])
@pytest.mark.parametrize("yes", [False, True])
@pytest.mark.parametrize("layer", [False, True])
def test_hosts_bakar_without_the_capability_is_refused_with_yes_too(  # noqa: PLR0913 - one argument per case
    fake: Fake, capsys: pytest.CaptureFixture[str], found: CopyProbe, why: str, *, yes: bool, layer: bool
) -> None:
    fake.found, fake.install_failure = found, FAILURE
    fake.rec.capability_rc = 2

    assert fake.build(yes=yes, layer=layer) == 1

    assert not (HOST_WRITES - {"install"}) & set(fake.host_events())
    err = capsys.readouterr().err
    assert NO_COPY + why in err.splitlines()
    text = " ".join(err.split())
    assert "--yes does not override this" in text
    assert "install uv on the host" in text
    assert "git pull" not in text
    assert "uv tool install" not in text


@pytest.mark.parametrize(("found", "why"), [(UNAVAILABLE, REASON), (INSTALLABLE, FAILURE)])
def test_different_bakar_on_the_host_refuses_a_build(
    fake: Fake, capsys: pytest.CaptureFixture[str], found: CopyProbe, why: str
) -> None:
    fake.found, fake.install_failure = found, FAILURE
    fake.rec.preflight = (True, OTHER)

    assert fake.build() == 1

    assert not (HOST_WRITES - {"install"}) & set(fake.host_events())
    assert capsys.readouterr().err.splitlines()[-1] == NO_COPY + why


@pytest.mark.parametrize("dry_run", [False, True])
def test_unreachable_host_is_contacted_once_by_a_build(
    fake: Fake, capsys: pytest.CaptureFixture[str], *, dry_run: bool
) -> None:
    detail = "Warning: [old] key\nPermission denied (publickey)."
    fake.found = CopyProbe(host=HOST, state="unreachable", reason=detail)

    assert fake.build(yes=True, dry_run=dry_run) == 1

    assert fake.host_events() == ["probe"]
    err = capsys.readouterr().err
    assert f"remote preflight failed for {HOST}" in err
    assert err.endswith(f"{detail}\n")


@pytest.mark.parametrize(
    ("detail", "shown"),
    [("", "check connectivity"), ("Connection [/x] refused\nsecond line", "Connection [/x] refused")],
)
def test_unreachable_host_is_one_line_for_a_query(
    fake: Fake, capsys: pytest.CaptureFixture[str], detail: str, shown: str
) -> None:
    fake.found = CopyProbe(host=HOST, state="unreachable", reason=detail)

    assert fake.query() == ad.QueryOutcome(kind="preflight", rc=2)

    assert fake.host_events() == ["probe"]
    (line,) = capsys.readouterr().err.splitlines()
    assert line.startswith(f"remote preflight failed for {HOST}: {shown}")


def test_query_runs_the_ready_copy_whatever_the_host_has(fake: Fake, capsys: pytest.CaptureFixture[str]) -> None:
    fake.rec.preflight = (True, OTHER)
    fake.rec.capability_rc = 2

    assert fake.query() == ad.QueryOutcome(kind="ran", rc=0, stdout="value\n")

    assert fake.host_events() == ["probe", "check_workspace", "copy_check", "push", "ensure", "query"]
    assert _runs_copy(fake.query_script)
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("layer", [False, True])
def test_a_copy_that_cannot_start_stops_before_any_delivery_write(
    fake: Fake, capsys: pytest.CaptureFixture[str], *, layer: bool
) -> None:
    fake.check_result = subprocess.CompletedProcess(["ssh"], 2, "", "Invalid bakar config: [/x] bad\n")

    assert fake.build(layer=layer) == 1

    assert not {"ensure_repo", "push", "ensure", "stream"} & set(fake.host_events())
    err = capsys.readouterr().err
    assert "nothing was delivered" in err
    assert "Invalid bakar config: [/x] bad" in err


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (255, (ad.QueryOutcome(kind="preflight", rc=2), 1, "could not check the copy of bakar")),
        (EXIT_COPY_GONE, (ad.QueryOutcome(kind="refused", rc=2), EXIT_COPY_GONE, "could not be used")),
        (EXIT_NO_COPY_LOCK, (ad.QueryOutcome(kind="refused", rc=2), EXIT_NO_COPY_LOCK, "could not be used")),
        (2, (ad.QueryOutcome(kind="refused", rc=1), 1, "cannot start")),
    ],
)
def test_a_failed_copy_check_keeps_its_cause(
    fake: Fake, capsys: pytest.CaptureFixture[str], status: int, expected: tuple[ad.QueryOutcome, int, str]
) -> None:
    outcome, build_rc, said = expected
    fake.check_result = subprocess.CompletedProcess(["ssh"], status, "", "")

    assert fake.query() == outcome
    assert said in capsys.readouterr().err
    assert fake.build() == build_rc
    assert not {"push", "ensure", "stream", "query"} & set(fake.host_events())


def test_a_slow_copy_check_is_not_called_an_ssh_failure_and_outlasts_the_lock_wait(
    fake: Fake, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.check_result = dispatch_ssh.CaptureTimedOut(["ssh"], 255, "", "could not reach pc2: no response")

    assert fake.build() == 1
    assert fake.query() == ad.QueryOutcome(kind="preflight", rc=2)

    err = capsys.readouterr().err
    assert "no answer within" in err
    assert "ssh exit 255" not in err
    assert "could not reach" not in err
    assert fake.check_timeout > COPY_USE_LOCK_WAIT_SECONDS


@pytest.mark.parametrize("status", [EXIT_COPY_GONE, EXIT_NO_COPY_LOCK, 255])
def test_a_dry_run_refusal_exits_1_whatever_the_check_returned(fake: Fake, status: int) -> None:
    fake.check_result = subprocess.CompletedProcess(["ssh"], status, "", "")

    assert fake.build(dry_run=True) == 1


def test_query_installs_a_missing_copy_before_the_push(fake: Fake) -> None:
    fake.found = INSTALLABLE

    assert fake.query().kind == "ran"

    assert fake.host_events() == ["probe", "check_workspace", "install", "copy_check", "push", "ensure", "query"]
    assert _runs_copy(fake.query_script)


@pytest.mark.parametrize(
    ("found", "events"),
    [
        (UNAVAILABLE, ["probe", "preflight", "capability", "check_workspace", "push", "ensure", "query"]),
        (INSTALLABLE, ["probe", "check_workspace", "install", "preflight", "capability", "push", "ensure", "query"]),
    ],
)
def test_query_falls_back_to_a_checked_bakar_of_the_host(fake: Fake, found: CopyProbe, events: list[str]) -> None:
    fake.found, fake.install_failure = found, FAILURE

    assert fake.query().kind == "ran"

    assert fake.host_events() == events
    assert not _runs_copy(fake.query_script)


@pytest.mark.parametrize(("found", "why"), [(UNAVAILABLE, REASON), (INSTALLABLE, FAILURE)])
def test_query_without_the_capability_is_refused(
    fake: Fake, capsys: pytest.CaptureFixture[str], found: CopyProbe, why: str
) -> None:
    fake.found, fake.install_failure = found, FAILURE
    fake.rec.capability_rc = 2

    assert fake.query() == ad.QueryOutcome(kind="refused", rc=1)

    assert not (HOST_WRITES - {"install"}) & set(fake.host_events())
    assert NO_COPY + why in capsys.readouterr().err.splitlines()


@pytest.mark.parametrize(("found", "why"), [(UNAVAILABLE, REASON), (INSTALLABLE, FAILURE)])
def test_query_refused_for_the_version_exits_2_and_names_the_reason_on_its_line(
    fake: Fake, capsys: pytest.CaptureFixture[str], found: CopyProbe, why: str
) -> None:
    fake.found, fake.install_failure = found, FAILURE
    fake.rec.preflight = (True, OTHER)

    assert fake.query() == ad.QueryOutcome(kind="preflight", rc=2)

    assert not (HOST_WRITES - {"install"}) & set(fake.host_events())
    (line,) = capsys.readouterr().err.splitlines()
    assert "bakar mismatch" in line
    assert why in line
    assert "install uv on the host" in line
    assert "git pull" not in line
    assert "uv tool install" not in line


def test_query_that_loses_the_host_after_the_look_prints_one_line_with_the_reason(
    fake: Fake, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.found = UNAVAILABLE
    fake.rec.preflight = (False, "Connection refused\nsecond line")

    assert fake.query() == ad.QueryOutcome(kind="preflight", rc=2)

    (line,) = capsys.readouterr().err.splitlines()
    assert "Connection refused" in line
    assert REASON in line


def test_query_warns_about_another_build_of_the_same_version_with_the_reason(
    fake: Fake, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.found = UNAVAILABLE
    fake.rec.preflight = (True, SAME_VERSION)

    assert fake.query().kind == "ran"

    (line,) = capsys.readouterr().err.splitlines()
    assert "same version, different build" in line
    assert REASON in line


@pytest.mark.parametrize("status", [EXIT_COPY_GONE, EXIT_NO_COPY_LOCK])
def test_query_whose_copy_went_away_is_refused_with_its_line(
    fake: Fake, capsys: pytest.CaptureFixture[str], status: int
) -> None:
    message = f"bakar: the copy {COPY} is gone; run the command again"
    fake.query_result = subprocess.CompletedProcess(["ssh"], status, "", f"motd\n{message}\n")

    assert fake.query() == ad.QueryOutcome(kind="refused", rc=2)

    assert capsys.readouterr().err.splitlines() == [message]


def test_the_same_status_from_the_hosts_own_bakar_is_its_result(fake: Fake) -> None:
    fake.found = UNAVAILABLE
    fake.query_result = subprocess.CompletedProcess(["ssh"], EXIT_COPY_GONE, "", "x\n")

    assert fake.query() == ad.QueryOutcome(kind="ran", rc=EXIT_COPY_GONE, stderr="x\n")


_CHECK_REMOTE_WORKSPACE = rd.check_remote_workspace


def _timed_out() -> subprocess.CompletedProcess[str]:
    result = dispatch_ssh.CaptureTimedOut(["ssh"], 255, "", "could not reach pc2: no response within 60s")
    result.timeout = 60.0
    return result


def _answer_scripts_starting(monkeypatch: pytest.MonkeyPatch, start: str, result: object) -> None:
    """Answer every captured script that begins with ``start``; pass the others on."""
    passed_on = dispatch_ssh._ssh_bash_capture

    def capture(host: str, script: str, **kw: Any) -> Any:
        return result if script.startswith(start) else passed_on(host, script, **kw)

    monkeypatch.setattr(dispatch_ssh, "_ssh_bash_capture", capture)


def test_a_slow_capability_probe_is_not_called_an_ssh_failure(
    fake: Fake, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.found = UNAVAILABLE
    _answer_scripts_starting(monkeypatch, "bakar settings get ", _timed_out())

    assert fake.build() == 1

    err = capsys.readouterr().err
    assert "no answer within 60s" in err
    assert "ssh exit 255" not in err
    assert "could not reach" not in err


def test_query_that_loses_ssh_at_the_capability_probe_exits_2(fake: Fake, capsys: pytest.CaptureFixture[str]) -> None:
    fake.found = UNAVAILABLE
    fake.rec.capability_rc = 255

    assert fake.query() == ad.QueryOutcome(kind="preflight", rc=2)


@pytest.mark.parametrize("result", [subprocess.CompletedProcess(["ssh"], 255, "", "Connection reset\n"), _timed_out()])
def test_query_that_loses_ssh_at_the_workspace_check_exits_2(
    fake: Fake,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    result: subprocess.CompletedProcess[str],
) -> None:
    monkeypatch.setattr(rd, "check_remote_workspace", _CHECK_REMOTE_WORKSPACE)
    _answer_scripts_starting(monkeypatch, "ws=", result)

    assert fake.query() == ad.QueryOutcome(kind="preflight", rc=2)
    assert fake.build() == 1

    err = capsys.readouterr().err
    assert "could not inspect" in err
    if isinstance(result, dispatch_ssh.CaptureTimedOut):
        assert "no answer within 60s" in err
        assert "ssh exit 255" not in err


def test_query_that_loses_ssh_at_the_pin_check_exits_2(fake: Fake) -> None:
    fake.rec.probe_error = 255

    assert ad.dispatch_query(HOST, fake.request("getvar", PINNED)) == ad.QueryOutcome(kind="preflight", rc=2)
    assert fake.build(pinned_repos=PINNED) == 1


@pytest.mark.parametrize(
    ("push_rc", "ensure_rc", "outcome", "build_rc"),
    [
        (128, 0, ad.QueryOutcome(kind="refused", rc=1), 128),
        (0, 5, ad.QueryOutcome(kind="refused", rc=1), 5),
        (0, 255, ad.QueryOutcome(kind="preflight", rc=2), 255),
    ],
)
def test_a_query_delivery_failure_exits_1_or_2(
    fake: Fake, push_rc: int, ensure_rc: int, outcome: ad.QueryOutcome, build_rc: int
) -> None:
    fake.rec.push_rc = push_rc
    fake.rec.ensure_rc = ensure_rc

    assert fake.query() == outcome
    assert fake.build() == build_rc


def test_a_query_whose_push_loses_the_host_exits_2(fake: Fake, capsys: pytest.CaptureFixture[str]) -> None:
    """git reports a dropped ssh as 128, the same as a push the host rejected."""
    fake.rec.push_rc = 128
    fake.link_result = subprocess.CompletedProcess(["ssh"], 255, "", "")

    assert fake.query() == ad.QueryOutcome(kind="preflight", rc=2)
    assert f"{HOST} stopped answering over ssh" in capsys.readouterr().err
    assert fake.build() == 128
