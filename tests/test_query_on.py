"""The shared helper for delivered ``--on`` queries: refusals send nothing, outcomes map to an exit status.

``dispatch_query`` is replaced with a fake that records the request, so no ssh runs.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, Literal

import pytest
import typer

from bakar.commands import _query_on
from bakar.steps import avocado_dispatch
from tests.test_cli_sync import _patch_pins

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

USAGE = "bakar graph TARGET KAS --on HOST"


@pytest.fixture
def host_run(meta_avocado_worktree_layout, monkeypatch: pytest.MonkeyPatch):
    from bakar.user_config import UserConfig

    lay = meta_avocado_worktree_layout
    _patch_pins(monkeypatch, "0" * 40)
    cfg = UserConfig(workspaces_releases={"wrynose": str(lay.ws)})
    monkeypatch.setattr("bakar.commands._app._USER_CONFIG", cfg)

    class Run:
        outcome = avocado_dispatch.QueryOutcome(kind="ran", rc=0)
        calls: ClassVar[list[tuple[str, avocado_dispatch.AvocadoDispatchRequest]]] = []
        kas_yaml: Path = lay.kas_yaml

    def fake_query(host, request, **_kw):
        Run.calls.append((host, request))
        return Run.outcome

    Run.calls = []
    monkeypatch.setattr(avocado_dispatch, "dispatch_query", fake_query)
    return Run


def test_refuse_accepts_a_good_request() -> None:
    assert _query_on.refuse_query_on("pc2", "kas/m.yml", None, USAGE) is None


def test_refuse_dash_host() -> None:
    message = _query_on.refuse_query_on("-oProxy=x", "kas/m.yml", None, USAGE)
    assert message is not None
    assert "begins with '-'" in message
    assert "\n" not in message


def test_refuse_workspace(tmp_path: Path) -> None:
    message = _query_on.refuse_query_on("pc2", "kas/m.yml", tmp_path, USAGE)
    assert message is not None
    assert "-w cannot be combined with --on" in message


def test_refuse_missing_kas_names_the_usage() -> None:
    message = _query_on.refuse_query_on("pc2", None, None, USAGE)
    assert message is not None
    assert "needs a meta-avocado kas file" in message
    assert USAGE in message


def test_run_passes_streams_and_status(host_run, capsys: pytest.CaptureFixture[str]) -> None:
    host_run.outcome = avocado_dispatch.QueryOutcome(kind="ran", rc=3, stdout="out\n", stderr="err\n")
    command = ["graph", "busybox", str(host_run.kas_yaml), "--on", "pc2"]

    rc = _query_on.run_delivered_query("pc2", str(host_run.kas_yaml), command)

    assert rc == 3
    captured = capsys.readouterr()
    assert captured.out == "out\n"
    assert captured.err == "err\n"
    ((host, request),) = host_run.calls
    assert host == "pc2"
    assert request.local_args == command
    assert request.kas_arg == str(host_run.kas_yaml)


def test_dot_slash_form_matches(host_run) -> None:
    kas = host_run.kas_yaml
    typed = "./" + kas.name
    command = ["inspect", "busybox", typed, "--on", "pc2"]
    import os

    cwd = os.getcwd()
    os.chdir(kas.parent)
    try:
        rc = _query_on.run_delivered_query("pc2", str(kas.name), command)
    finally:
        os.chdir(cwd)

    assert rc == 0
    ((_host, request),) = host_run.calls
    assert request.kas_arg == typed


@pytest.mark.parametrize("kind", ["transport", "timeout"])
def test_transport_and_timeout_exit_2_with_one_line(
    host_run, capsys: pytest.CaptureFixture[str], kind: Literal["transport", "timeout"]
) -> None:
    host_run.outcome = avocado_dispatch.QueryOutcome(kind=kind, rc=255, stderr="")

    rc = _query_on.run_delivered_query("pc2", str(host_run.kas_yaml), ["graph", str(host_run.kas_yaml)])

    assert rc == 2
    err = capsys.readouterr().err
    assert err.count("\n") == 1
    assert "pc2" in err
    if kind == "timeout":
        assert "900" in err


def test_preflight_is_2_without_a_message(host_run, capsys: pytest.CaptureFixture[str]) -> None:
    host_run.outcome = avocado_dispatch.QueryOutcome(kind="preflight", rc=2)

    assert _query_on.run_delivered_query("pc2", str(host_run.kas_yaml), ["x", str(host_run.kas_yaml)]) == 2
    assert capsys.readouterr().err == ""


def test_refused_keeps_its_status(host_run) -> None:
    host_run.outcome = avocado_dispatch.QueryOutcome(kind="refused", rc=1)

    assert _query_on.run_delivered_query("pc2", str(host_run.kas_yaml), ["x", str(host_run.kas_yaml)]) == 1


def test_non_meta_avocado_file_is_refused_with_nothing_sent(host_run, tmp_path: Path) -> None:
    other = tmp_path / "other" / "byo.yml"
    other.parent.mkdir()
    other.write_text("header:\n  version: 16\n")

    rc = _query_on.run_delivered_query("pc2", str(other), ["x", str(other)])

    assert rc == 2
    assert host_run.calls == []


def test_never_raises_typer_exit_on_a_refusal(host_run, tmp_path: Path) -> None:
    missing = tmp_path / "nope.yml"
    try:
        rc = _query_on.run_delivered_query("pc2", str(missing), ["x", str(missing)])
    except typer.Exit:  # pragma: no cover
        pytest.fail("raised typer.Exit")
    assert rc == 2
    assert host_run.calls == []


def _run_on(
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    *,
    name: str = "inspect",
    kas_yaml: str | None = None,
    manifest: str | None = None,
    refusal: str | None = None,
) -> int:
    monkeypatch.setattr("sys.argv", ["bakar", *argv])
    with pytest.raises(typer.Exit) as exc:
        _query_on.run_query_on(
            "pc2", name=name, usage=USAGE, kas_yaml=kas_yaml, manifest=manifest, workspace=None, refusal=refusal
        )
    return int(exc.value.exit_code)


def test_run_query_on_takes_f_as_the_kas_argument(host_run, monkeypatch: pytest.MonkeyPatch) -> None:
    kas = str(host_run.kas_yaml)

    rc = _run_on(monkeypatch, ["inspect", "-f", kas, "--on", "pc2"], manifest=kas)

    assert rc == 0
    ((_host, request),) = host_run.calls
    assert request.kas_arg == kas


def test_run_query_on_refuses_a_positional_with_f(
    host_run, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    kas = str(host_run.kas_yaml)

    rc = _run_on(monkeypatch, ["inspect", kas, "-f", "x.yml", "--on", "pc2"], kas_yaml=kas, manifest="x.yml")

    assert rc == 2
    assert "choose either a positional kas YAML or --manifest, not both" in capsys.readouterr().err
    assert host_run.calls == []


@pytest.mark.parametrize("typed", ["--manifest={}", "-f{}"])
def test_run_query_on_refuses_a_glued_f_value(
    host_run, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], typed: str
) -> None:
    kas = str(host_run.kas_yaml)

    rc = _run_on(monkeypatch, ["inspect", typed.format(kas), "--on", "pc2"], manifest=kas)

    assert rc == 2
    out = capsys.readouterr().err
    assert "cannot forward --manifest=FILE or -fFILE" in out
    assert host_run.calls == []


def test_run_query_on_caller_refusal_wins(
    host_run, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    kas = str(host_run.kas_yaml)

    rc = _run_on(monkeypatch, ["inspect", kas, "-f", "x.yml"], kas_yaml=kas, manifest="x.yml", refusal="caller says no")

    assert rc == 2
    assert "caller says no" in capsys.readouterr().err
    assert host_run.calls == []


def test_run_query_on_forwards_a_non_kas_f_value(host_run, monkeypatch: pytest.MonkeyPatch) -> None:
    kas = str(host_run.kas_yaml)

    rc = _run_on(monkeypatch, ["inspect", kas, "-f", "imx.xml", "--on", "pc2"], kas_yaml=kas, manifest="imx.xml")

    assert rc == 0
    ((_host, request),) = host_run.calls
    assert request.local_args == ["inspect", kas, "-f", "imx.xml", "--on", "pc2"]


def test_run_query_on_refusal_names_the_command_after_host(
    host_run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    other = tmp_path / "other" / "byo.yml"
    other.parent.mkdir()
    other.write_text("header:\n  version: 16\n")

    rc = _run_on(
        monkeypatch,
        ["--host", "layers", "inspect", str(other), "--on", "pc2"],
        name="layers inspect",
        kas_yaml=str(other),
    )

    assert rc == 2
    assert capsys.readouterr().err.startswith("layers inspect --on supports meta-avocado")
    assert host_run.calls == []


def test_timeout_line_carries_the_given_name(host_run, capsys: pytest.CaptureFixture[str]) -> None:
    host_run.outcome = avocado_dispatch.QueryOutcome(kind="timeout", rc=255, stderr="")

    rc = _query_on.run_delivered_query(
        "pc2", str(host_run.kas_yaml), ["--host", "layers", "inspect"], name="layers inspect"
    )

    assert rc == 2
    assert capsys.readouterr().err.startswith("layers inspect --on pc2")


def test_without_a_name_the_first_token_still_names_the_command(host_run, capsys: pytest.CaptureFixture[str]) -> None:
    host_run.outcome = avocado_dispatch.QueryOutcome(kind="timeout", rc=255, stderr="")

    _query_on.run_delivered_query("pc2", str(host_run.kas_yaml), ["graph", str(host_run.kas_yaml)])

    assert capsys.readouterr().err.startswith("graph --on pc2")
