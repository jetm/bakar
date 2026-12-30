"""The password of a cache endpoint reaches no output and no host name lookup."""

from __future__ import annotations

import io
import json
import shlex
import shutil
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import TYPE_CHECKING

import pytest
import questionary
from rich.console import Console
from typer.testing import CliRunner

from bakar import central_service, diagnostics, fmt, settings_edit
from bakar.commands import _init_checklist, _init_features, _init_probes, _init_requirements, monitor
from bakar.commands import init as init_module
from bakar.commands._app import app
from bakar.config import BuildConfig
from bakar.observability import RunLogger
from bakar.probes import BuildDaemonReport, ClusterReport
from bakar.setup import plan as setup_plan
from bakar.setup import runner as setup_runner
from bakar.setup.actions.feature_config import FeatureConfigAction
from bakar.setup.plan import SetupPlan
from bakar.setup.profile import HostProfile
from bakar.steps.kas_dryrun import KasBuildArgs, dry_run_preview_lines, generate_dry_run_script

if TYPE_CHECKING:
    from click.testing import Result

pytestmark = pytest.mark.unit

_ENDPOINT_NAMES = ("BB_HASHSERVE", "BB_HASHSERVE_UPSTREAM", "PRSERV_HOST", "BAKAR_SCCACHE_SCHEDULER_URL")


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BuildConfig:
    for name in _ENDPOINT_NAMES:
        monkeypatch.delenv(name, raising=False)
    return BuildConfig(
        workspace=tmp_path,
        bsp_family="bbsetup",
        machine="qemux86-64",
        distro="poky",
        image="core-image-minimal",
        manifest="",
        repo_url="https://example.invalid/none.git",
        repo_branch="main",
        ccache=False,
    )


def _build_args(cfg: BuildConfig) -> KasBuildArgs:
    cfg.bsp_root.mkdir(parents=True, exist_ok=True)
    kas_yaml = cfg.bsp_root / "build.yml"
    kas_yaml.write_text("header: {}\n", encoding="utf-8")
    overlay = cfg.workspace / "bakar-tuning.yml"
    overlay.write_text("header: {}\n", encoding="utf-8")
    return KasBuildArgs(kas_yaml=kas_yaml, overlay_source=overlay)


@pytest.mark.parametrize("name", _ENDPOINT_NAMES)
@pytest.mark.parametrize(
    ("value", "shown"),
    [
        ("user:hunter2@cache.example:8686", "***@cache.example:8686"),
        ("user:hun@ter2@cache.example:8686", "***@cache.example:8686"),
        ("ws://user:hunter2@cache.example:8686", "ws://***@cache.example:8686"),
        ("cache.example:8686", "cache.example:8686"),
        ("wss://cache.example/ws", "wss://cache.example/ws"),
        ("auto", "auto"),
        ("", ""),
    ],
)
def test_shown_value_masks_an_endpoint_without_a_scheme(name: str, value: str, shown: str) -> None:
    assert fmt.shown_value(name, value) == shown


def test_shown_value_keeps_an_at_sign_in_other_variables() -> None:
    assert fmt.shown_value("BAKAR_NOTE", "someone@example.org") == "someone@example.org"


def _with_endpoints(cfg: BuildConfig, monkeypatch: pytest.MonkeyPatch) -> BuildConfig:
    monkeypatch.setenv("BB_HASHSERVE_UPSTREAM", "user:hunter2@upstream.example:8686")
    return replace(
        cfg,
        bb_hashserve="user:hunter2@hash.example:8686",
        prserv_host="user:hunter2@pr.example:8585",
        sccache_dist=True,
        sccache_scheduler_url="user:hunter2@sched.example:10600",
        parallel_make=4,
        bb_number_threads=4,
    )


def test_dry_run_preview_masks_endpoints(cfg: BuildConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _with_endpoints(cfg, monkeypatch)
    lines = dry_run_preview_lines(cfg, _build_args(cfg))

    assert "hunter2" not in "\n".join(lines)
    assert "env.BB_HASHSERVE: ***@hash.example:8686" in lines
    assert "env.BB_HASHSERVE_UPSTREAM: ***@upstream.example:8686" in lines
    assert "env.PRSERV_HOST: ***@pr.example:8585" in lines
    assert "env.BAKAR_SCCACHE_SCHEDULER_URL: ***@sched.example:10600" in lines


def test_script_demands_endpoints_with_a_password(cfg: BuildConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _with_endpoints(cfg, monkeypatch)
    script = generate_dry_run_script(cfg, _build_args(cfg))

    assert "hunter2" not in script
    assert "***" not in script
    for name in _ENDPOINT_NAMES:
        assert f'export {name}="${{{name}:?' in script


def test_script_writes_endpoints_without_a_password(cfg: BuildConfig) -> None:
    cfg = replace(cfg, bb_hashserve="hash.example:8686")
    script = generate_dry_run_script(cfg, _build_args(cfg))

    assert f"export BB_HASHSERVE={shlex.quote('hash.example:8686')}" in script.splitlines()


def test_run_env_snapshot_masks_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ENDPOINT_NAMES:
        monkeypatch.setenv(name, "user:hunter2@cache.example:8686")
    with RunLogger(tmp_path / "runs") as log:
        content = log.env_snapshot_path.read_text(encoding="utf-8")

    assert "hunter2" not in content
    assert "BB_HASHSERVE=***@cache.example:8686" in content.splitlines()
    assert "BAKAR_SCCACHE_SCHEDULER_URL=***@cache.example:8686" in content.splitlines()


def _outputs(cfg: BuildConfig, url: str | None, run_dir: Path) -> list[str]:
    """Return the JSON, plain and Rich text of one monitor snapshot."""
    run_dir.mkdir()
    snapshot = monitor._snapshot(run_dir, cfg, url, monitor._DaemonProbe(), monitor._daemon_status(cfg))
    buf = io.StringIO()
    Console(file=buf, width=300, force_terminal=False).print(monitor._render(snapshot))
    return [json.dumps(snapshot), "\n".join(monitor._render_plain(snapshot)), buf.getvalue()]


def test_monitor_masks_endpoints_and_probes_the_host_only(
    cfg: BuildConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probed: list[str | None] = []

    def _listening(host: str, _port: int) -> bool:
        probed.append(host)
        return True

    def _cluster(url: str | None) -> ClusterReport:
        probed.append(url)
        return ClusterReport(reachable=False, capacity=None, error="connection refused")

    monkeypatch.setattr(monitor.hashserv, "central_listening", _listening)
    monkeypatch.setattr(monitor.prserv, "central_listening", _listening)
    monkeypatch.setattr(monitor, "probe_cluster", _cluster)
    monkeypatch.setattr(monitor, "probe_build_daemon", lambda: BuildDaemonReport(running=False))
    cfg = replace(
        cfg,
        bb_hashserve="user:hunter2@hash.example:8686",
        prserv_host="user:hunter2@pr.example:8585",
        sccache_dist=True,
    )
    scheduler = "user:hunter2@sched.example:10600"

    for text in _outputs(cfg, scheduler, tmp_path / "20260101-000000"):
        assert "hunter2" not in text
        assert "***@hash.example:8686" in text
        assert "***@pr.example:8585" in text

    # Only the cluster probe takes the configured value as it is.
    assert probed == ["hash.example", "pr.example", scheduler]


def test_monitor_reports_an_over_long_host_label_as_down(cfg: BuildConfig) -> None:
    """The IDNA codec rejects such a label before any lookup."""
    host = f"{'a' * 70}.example"
    cfg = replace(cfg, bb_hashserve=f"user:hunter2@{host}:8686", prserv_host=f"user:hunter2@{host}:8686")

    assert monitor._daemon_status(cfg) == {
        "hashserv": {"url": f"***@{host}:8686", "running": False},
        "prserv": {"host": f"***@{host}:8686", "running": False},
    }


# --- the endpoint parser and the doctor probe --------------------------------


@pytest.mark.parametrize(
    ("endpoint", "expected"),
    [
        ("user:hunter2@host:8686", ("host", 8686)),
        ("user:hunter2@host", ("host", 1)),
        ("user:hun@ter2@host:8686", ("host", 8686)),
        ("user:hunter2@[::1]:9", ("::1", 9)),
        ("user:hunter2@::1", ("::1", 1)),
        ("[hunter2]@host:8686", ("host", 8686)),
        ("ws://user:hunter2@host:8686", ("host", 8686)),
        ("host:8686", ("host", 8686)),
        ("[::1]:9", ("::1", 9)),
    ],
)
def test_split_host_port_drops_the_credential(endpoint: str, expected: tuple[str, int]) -> None:
    assert diagnostics.split_host_port(endpoint, 1) == expected


@pytest.mark.parametrize(
    ("endpoint", "shown"),
    [
        ("user:hunter2@host:9", "***@host:9"),
        ("user:hunter2@host", "***@host:1"),
        ("ws://user:hunter2@host:9", "***@host:9"),
        ("host:9", "host:9"),
    ],
)
def test_probe_endpoint_probes_the_host_and_shows_a_masked_credential(endpoint: str, shown: str) -> None:
    probed: list[str] = []

    def probe(host: str, _port: int) -> bool:
        probed.append(host)
        return True

    assert diagnostics._probe_endpoint(endpoint, 1, probe) == (True, shown)
    assert probed == ["host"]


# --- bakar init --------------------------------------------------------------

_HASH = "build.bb_hashserve"
_PR = "build.prserv_host"
_SCHEDULER = "build.sccache_scheduler_url"
_HASH_PROMPT = "Central hashserv endpoint"
_PR_PROMPT = "Central PR server host:port"
_BIND_PROMPT = "Address the central services bind to"
_SCHEDULER_PROMPT = "sccache scheduler URL"
_PLAIN_PR = "cache.example:8585"
_SECRET_HASH = "ws://user:hunter2@cache.example:8686"
# BitBake splits these on ``:`` and fails; only a hashserv websocket URL can hold a credential.
_BARE_SECRET = "user:hunter2@cache.example:8686"
_UNUSABLE = [(_HASH, _BARE_SECRET), (_PR, _BARE_SECRET), (_PR, _SECRET_HASH)]


class _Q:
    def __init__(self, answer: object) -> None:
        self._answer = answer

    def ask(self) -> object:
        return self._answer


@pytest.fixture
def init_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    """``bakar init`` with the real endpoint checks and every host access faked."""
    for name in _ENDPOINT_NAMES:
        monkeypatch.delenv(name, raising=False)
    state = SimpleNamespace(
        ws=tmp_path / "ws", probed=[], up=True, features=[], texts={}, prompts=[], selects=[], checks=0
    )
    real_checks = state.real_checks = {"central-hashserv", "central-prserv", "sccache-dist"}
    real_run_all = diagnostics.run_all

    def listening(host: str, _port: int, **_kw: object) -> bool:
        state.probed.append(host)
        return state.up

    def connect(address: tuple[str, int], **_kw: object) -> SimpleNamespace:
        state.probed.append(address[0])
        if not state.up:
            raise OSError("refused")
        return SimpleNamespace(close=lambda: None)

    def run_all(cfg, bsp=None, *, only=frozenset(), **kw):
        state.checks += 1
        faked = [
            diagnostics.CheckResult(name, diagnostics.Severity.WARN, diagnostics.Status.PASS, f"{name} ok")
            for name in sorted(only - real_checks)
        ]
        real = only & real_checks
        return faked + (real_run_all(cfg, bsp, only=real, **kw) if real else [])

    def text(message: str, default: str = "") -> _Q:
        state.prompts.append((message, default))
        for prompt, answers in state.texts.items():
            if message.startswith(prompt) and answers:
                return _Q(answers.pop(0))
        return _Q(default)

    def no_process(*_a: object, **_k: object) -> None:
        raise OSError("no process in this test")

    monkeypatch.setattr(central_service, "is_listening", listening)
    monkeypatch.setattr(diagnostics.socket, "create_connection", connect)
    monkeypatch.setattr(diagnostics.subprocess, "run", no_process)
    monkeypatch.setattr(diagnostics, "run_all", run_all)
    monkeypatch.setattr(
        _init_probes,
        "PROBES",
        MappingProxyType({name: (lambda _c, _v, _i: (True, "ok")) for name in _init_probes.PROBES}),
    )
    monkeypatch.setattr(shutil, "which", lambda name, *_a, **_k: f"/usr/bin/{name}")
    for module in (_init_features, _init_checklist):
        monkeypatch.setattr(module, "central_node_units_enabled", lambda: False)
    monkeypatch.setattr(HostProfile, "detect", classmethod(lambda _cls: object()))
    monkeypatch.setattr(setup_plan, "build", lambda *_a, **_k: SetupPlan(actions=[], advisories=[]))
    monkeypatch.setattr(setup_runner, "_has_passwordless_sudo", lambda: True)
    monkeypatch.setattr(setup_runner, "_run_privileged_script", lambda _ops: None)
    monkeypatch.setattr(setup_runner, "_run_unprivileged", lambda _op: None)
    monkeypatch.setattr(init_module, "sys", SimpleNamespace(stdin=SimpleNamespace(isatty=lambda: True)))
    monkeypatch.setattr(questionary, "text", text)
    monkeypatch.setattr(questionary, "checkbox", lambda _m, choices: _Q(list(state.features)))
    monkeypatch.setattr(questionary, "confirm", lambda _m, default=True: _Q(True))
    monkeypatch.setattr(questionary, "select", lambda _m, choices: _Q(state.selects.pop(0)))
    return state


def _init(state: SimpleNamespace, *args: str, scaffold: bool = True) -> Result:
    runner = CliRunner()
    if scaffold:
        done = runner.invoke(app, ["init", "--family", "generic", "-w", str(state.ws)])
        assert done.exit_code == 0, done.output
    return runner.invoke(app, ["init", "-w", str(state.ws), *args])


def _client_args(hashserve: str = _SECRET_HASH, pr: str = _PLAIN_PR) -> list[str]:
    return ["--feature", "central-client", "--set", f"{_HASH}={hashserve}", "--set", f"{_PR}={pr}"]


def _user_config() -> Path:
    return Path.home() / ".config" / "bakar" / "config.toml"


@pytest.mark.parametrize("up", [True, False])
def test_init_flags_hide_the_password_and_store_it_raw(init_env: SimpleNamespace, *, up: bool) -> None:
    init_env.up = up
    result = _init(init_env, *_client_args())

    assert "hunter2" not in result.output
    assert "***@cache.example" in result.output
    assert init_env.probed
    assert set(init_env.probed) == {"cache.example"}
    if up:
        assert result.exit_code == 0, result.output
        assert settings_edit.get_setting(_HASH) == _SECRET_HASH
    else:
        assert result.exit_code == 1
        assert not _user_config().exists()


@pytest.mark.parametrize(("key", "value"), _UNUSABLE)
def test_init_refuses_an_endpoint_bitbake_cannot_parse(init_env: SimpleNamespace, key: str, value: str) -> None:
    args = _client_args(**{"hashserve" if key == _HASH else "pr": value})
    result = _init(init_env, "--family", "generic", *args, scaffold=False)

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert key in result.output
    assert "hunter2" not in result.output
    assert "cache.example" not in result.output
    assert init_env.probed == []
    assert init_env.checks == 0
    assert not init_env.ws.exists()
    assert not _user_config().exists()


def test_checklist_asks_again_for_an_endpoint_bitbake_cannot_parse(init_env: SimpleNamespace) -> None:
    settings_edit.set_setting(_HASH, _BARE_SECRET)
    init_env.features = ["central-client"]
    init_env.texts = {
        _HASH_PROMPT: ["", _BARE_SECRET, "cache.example:8686"],
        _PR_PROMPT: [_BARE_SECRET, _PLAIN_PR],
    }
    result = _init(init_env)

    assert result.exit_code == 0, result.output
    message, default = next(p for p in init_env.prompts if p[0].startswith(_HASH_PROMPT))
    assert "***@cache.example:8686 cannot be used" in message
    assert default == ""
    assert "hunter2" not in repr(init_env.prompts)
    assert "hunter2" not in result.output
    assert settings_edit.get_setting(_HASH) == "cache.example:8686"
    assert settings_edit.get_setting(_PR) == _PLAIN_PR


@pytest.mark.parametrize("cluster", [True, False])
@pytest.mark.parametrize(("key", "value"), _UNUSABLE)
def test_doctor_fails_an_endpoint_bitbake_cannot_parse_without_a_probe(
    cfg: BuildConfig, monkeypatch: pytest.MonkeyPatch, key: str, value: str, *, cluster: bool
) -> None:
    probed: list[str] = []
    monkeypatch.setattr(central_service, "is_listening", lambda host, *_a, **_k: probed.append(host) or True)
    cfg = replace(cfg, cluster=cluster, **{key.removeprefix("build."): value})
    service = "hashserv" if key == _HASH else "prserv"
    check = f"central-{service}" if cluster else "central-endpoints"
    result = next(r for r in diagnostics.run_all(cfg, only={check}) if r.name == check)

    assert result.status is diagnostics.Status.FAIL
    assert result.severity is (diagnostics.Severity.BLOCK if cluster else diagnostics.Severity.WARN)
    assert f"{service} endpoint {fmt.mask_endpoint(value)}" in result.message
    assert "hunter2" not in repr(result)
    assert probed == []


@pytest.mark.parametrize("up", [True, False])
@pytest.mark.parametrize("url", ["user:hunter2@sched.example:10600", "http://user:hunter2@sched.example:10600"])
def test_init_flags_hide_the_scheduler_password(init_env: SimpleNamespace, url: str, *, up: bool) -> None:
    init_env.up = up
    result = _init(init_env, "--feature", "sccache-dist", "--set", f"{_SCHEDULER}={url}")

    assert "hunter2" not in result.output
    assert "***@sched.example:10600" in result.output
    assert all("@" not in host for host in init_env.probed)


def test_init_masks_both_values_of_an_override_warning(
    cfg: BuildConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No environment variable or workspace key overrides an endpoint today, so the resolver is faked."""
    resolved = replace(cfg, sccache_scheduler_url="env:hunter2@other.example:1")
    monkeypatch.setattr(_init_requirements.config_resolve, "resolve", lambda _request: resolved)
    _, warnings = _init_requirements.proposed_config(
        tmp_path, {_SCHEDULER: "user:hunter2@sched.example:2"}, [], user_config_path=tmp_path / "config.toml"
    )

    assert len(warnings) == 1
    assert "'***@other.example:1'" in warnings[0]
    assert "'***@sched.example:2'" in warnings[0]
    assert "hunter2" not in warnings[0]


@pytest.mark.parametrize("key", [_HASH, _PR, _SCHEDULER])
def test_feature_config_action_describes_a_masked_value_and_writes_the_raw_one(tmp_path: Path, key: str) -> None:
    path = tmp_path / "config.toml"
    action = FeatureConfigAction({key: _BARE_SECRET}, [], path)

    assert f"set {key} = ***@cache.example:8686" in action.describe()
    assert "hunter2" not in action.describe()
    action.apply()
    assert settings_edit.get_setting(key, path) == _BARE_SECRET


@pytest.mark.parametrize(
    ("item", "named"),
    [
        ("build.bb_hashserve:user:hunter2@cache.example:8686", "cache.example"),
        (_BARE_SECRET, "cache.example"),
        ("user:hunter2", "***"),
        ("user:hunter2=@cache.example:8686", "***"),
        ("hunter2=@cache.example:8686", "***"),
        ("p.hunter2=@cache.example:8686", "***"),
        ("build.nonsense=u:hunter2@cache.example:8686", "build.nonsense"),
        (_HASH, _HASH),
        ("build.nonsense=x", "build.nonsense"),
    ],
)
def test_init_refuses_a_bad_set_item_without_the_password(init_env: SimpleNamespace, item: str, named: str) -> None:
    result = _init(init_env, "--feature", "central-client", "--set", item)

    assert result.exit_code == 1
    assert "--set" in result.output
    assert named in result.output
    assert "hunter2" not in result.output


@pytest.mark.parametrize("value", ["***@cache.example:8686", "ws://***@cache.example:8686"])
@pytest.mark.parametrize("key", [_HASH, _PR])
def test_init_refuses_a_replayed_masked_endpoint_before_any_change(
    init_env: SimpleNamespace, key: str, value: str
) -> None:
    args = _client_args(**{"hashserve" if key == _HASH else "pr": value})
    result = _init(init_env, "--family", "generic", *args, scaffold=False)

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert key in result.output
    assert "hunter2" not in result.output
    assert init_env.probed == []
    assert init_env.checks == 0
    assert not init_env.ws.exists()
    assert not _user_config().exists()


def test_init_refuses_a_replayed_masked_url(init_env: SimpleNamespace) -> None:
    args = ("--feature", "sstate-mirror", "--set", "build.sstate_mirror_url=http://***@mirror.example/s")
    assert _init(init_env, *args).exit_code == 1
    assert not _user_config().exists()


@pytest.mark.parametrize("value", ["u:***@cache.example:8686", "***x@cache.example:8686", "***@x@cache.example:8686"])
def test_init_accepts_a_real_credential_holding_asterisks(init_env: SimpleNamespace, value: str) -> None:
    value = f"ws://{value}"
    result = _init(init_env, *_client_args(hashserve=value))
    assert result.exit_code == 0, result.output
    assert settings_edit.get_setting(_HASH) == value


def test_init_refuses_a_bind_host_with_a_credential(init_env: SimpleNamespace) -> None:
    args = ("--family", "generic", "--feature", "central-node", "--set", "central-node.bind_host=user:hunter2@hub")
    result = _init(init_env, *args, scaffold=False)

    assert result.exit_code == 1
    assert "central-node.bind_host" in result.output
    assert "hunter2" not in result.output
    assert "hub" not in result.output
    assert init_env.checks == 0
    assert not init_env.ws.exists()
    assert not _user_config().exists()


def test_checklist_hides_the_password_and_prints_a_masked_replay_line(init_env: SimpleNamespace) -> None:
    init_env.features = ["central-client", "sccache-dist"]
    init_env.texts = {_HASH_PROMPT: [_SECRET_HASH], _PR_PROMPT: [_PLAIN_PR], _SCHEDULER_PROMPT: [_BARE_SECRET]}
    # The doctor check needs a scheme on the scheduler URL; this test is about the output.
    init_env.real_checks.discard("sccache-dist")
    result = _init(init_env)

    assert result.exit_code == 0, result.output
    assert "hunter2" not in result.output
    replay = next(line for line in result.output.splitlines() if line.startswith("bakar init -w"))
    assert f"{_HASH}=ws://***@cache.example:8686" in replay
    assert f"{_SCHEDULER}=***@cache.example:8686" in replay
    assert "Replace ***" in result.output
    assert settings_edit.get_setting(_HASH) == _SECRET_HASH
    assert settings_edit.get_setting(_SCHEDULER) == _BARE_SECRET
    assert set(init_env.probed) == {"cache.example"}


def test_checklist_keeps_a_stored_password_on_enter(init_env: SimpleNamespace) -> None:
    settings_edit.set_setting(_HASH, _SECRET_HASH)
    init_env.features = ["central-client"]
    init_env.texts = {_PR_PROMPT: ["cache.example:8585"]}
    result = _init(init_env)

    assert result.exit_code == 0, result.output
    message, default = next(p for p in init_env.prompts if p[0].startswith(_HASH_PROMPT))
    assert "***@cache.example:8686" in message
    assert default == ""
    assert "hunter2" not in repr(init_env.prompts)
    assert "hunter2" not in result.output
    assert settings_edit.get_setting(_HASH) == _SECRET_HASH


def test_checklist_replaces_a_stored_password_with_a_typed_value(init_env: SimpleNamespace) -> None:
    settings_edit.set_setting(_HASH, _SECRET_HASH)
    init_env.features = ["central-client"]
    init_env.texts = {_HASH_PROMPT: ["new.example:1"], _PR_PROMPT: ["cache.example:8585"]}
    result = _init(init_env)

    assert result.exit_code == 0, result.output
    assert settings_edit.get_setting(_HASH) == "new.example:1"


def test_checklist_masks_an_earlier_entry_when_values_are_reentered(init_env: SimpleNamespace) -> None:
    init_env.up = False
    init_env.features = ["central-client"]
    init_env.texts = {_HASH_PROMPT: [_SECRET_HASH], _PR_PROMPT: [_PLAIN_PR]}
    init_env.selects = [_init_checklist.REENTER, _init_checklist.DROP]
    result = _init(init_env)

    assert result.exit_code == 0, result.output
    asked = [p for p in init_env.prompts if p[0].startswith(_HASH_PROMPT)]
    assert len(asked) == 2
    assert "***@cache.example:8686" in asked[1][0]
    assert asked[1][1] == ""
    assert "hunter2" not in repr(init_env.prompts)
    assert "hunter2" not in result.output


def test_checklist_asks_again_for_a_masked_endpoint(init_env: SimpleNamespace) -> None:
    init_env.features = ["central-client"]
    init_env.texts = {_HASH_PROMPT: ["ws://***@cache.example:8686", _SECRET_HASH], _PR_PROMPT: [_PLAIN_PR]}
    result = _init(init_env)

    assert result.exit_code == 0, result.output
    assert len([p for p in init_env.prompts if p[0].startswith(_HASH_PROMPT)]) == 2
    assert "hunter2" not in result.output
    assert settings_edit.get_setting(_HASH) == _SECRET_HASH


def test_checklist_asks_again_for_a_bind_host_with_a_credential(init_env: SimpleNamespace) -> None:
    init_env.features = ["central-node"]
    init_env.texts = {_BIND_PROMPT: ["user:hunter2@hub", "10.0.0.1"]}
    result = _init(init_env)

    assert result.exit_code == 0, result.output
    assert "hunter2" not in result.output
    assert settings_edit.get_setting(_HASH) == "10.0.0.1:8686"
