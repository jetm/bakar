"""The ``--on`` argv round trip through the real click tree.

    typed argv --(build_remote_argv | strip_dispatch_options)--> remote argv --(real click tree)--> params

Nothing here runs a command body: ``make_context`` and ``resolve_command`` only parse. Parameter values are
compared, never just exceptions, because a swapped positional order parses silently.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
import typer.main

from bakar.cli import app
from bakar.commands import _workspace
from bakar.steps import avocado_argv
from bakar.steps import remote_dispatch as rd

KAS = "main.yml:overlay.yml"
REWRITTEN = "kas/main.yml:kas/overlay.yml"

# (typed tokens without --on, the command path that must resolve, a param that must survive the strip)
ROUND_TRIP = {
    "getvar": (["getvar", "-u", "-r", "busybox", "--history", "VAR", KAS], ("getvar",), ("recipe", "busybox")),
    "show": (["show", KAS], ("show",), ("kas_yaml", REWRITTEN)),
    "dump": (["dump", "-o", "out.yml", KAS], ("dump",), ("kas_yaml", REWRITTEN)),
    "graph": (["graph", "busybox", KAS], ("graph",), ("recipe", "busybox")),
    "inspect": (["inspect", "-r", "busybox", KAS], ("inspect",), ("recipe", "busybox")),
    "diffsigs": (["diffsigs", "busybox", "do_compile", KAS], ("diffsigs",), ("task", "do_compile")),
    "bitbake": (["bitbake", "-kc", "listtasks", "busybox", KAS], ("bitbake",), ("task", "listtasks")),
    "layers-inspect": (["layers", "inspect", KAS], ("layers", "inspect"), ("kas_yaml", REWRITTEN)),
    "layers-status": (["layers", "status", KAS], ("layers", "status"), ("kas_yaml", REWRITTEN)),
    "build": (["build", "-nk", "-t", "weston", KAS], ("build",), ("target", "weston")),
}

# Commands declaring --on that build their remote argv from parsed values, or send none.
BUILT_FROM_PARSED = {"status", "wait", "ps", "triage", "report", "insights", "log"}
SENDS_NO_ARGV = {"stop", "drift", "sync"}


@pytest.fixture(scope="module")
def root() -> Any:
    return typer.main.get_command(app)


def resolve(root: Any, argv: list[str]) -> Any:
    """Parse ``argv`` (what the remote bakar receives after the program name); return the leaf Context.

    The root parses any leading global flag first (``resolve_command`` alone raises NoSuchCommand on
    ``--mold``); the subcommand then sits in the root context's ``_protected_args`` (private; the public
    ``protected_args`` is deprecated since click 8.2). Duck-typed so it survives Typer vendoring click.
    """
    ctx = root.make_context("bakar", list(argv))
    group, rest = root, [*ctx._protected_args, *ctx.args]
    while True:
        name, cmd, rest = group.resolve_command(ctx, rest)
        assert cmd is not None, argv
        if not hasattr(cmd, "resolve_command"):
            return cmd.make_context(name, rest, parent=ctx)
        # A group (layers) has no options of its own, so descend without parsing it.
        group, ctx = cmd, cmd.context_class(cmd, info_name=name, parent=ctx)


def leaf_path(ctx: Any) -> tuple[str, ...]:
    path = [ctx.info_name]
    parent = ctx.parent
    while parent is not None and parent.parent is not None:
        path.insert(0, parent.info_name)
        parent = parent.parent
    return tuple(path)


def place_on(tokens: list[str], depth: int, position: str, joined: bool) -> list[str]:
    """Insert `--on pc2` (or `--on=pc2`) first, before the final token (the kas argument) or last."""
    on = ["--on=pc2"] if joined else ["--on", "pc2"]
    body = tokens[depth:]
    index = {"first": 0, "middle": max(len(body) - 1, 0), "last": len(body)}[position]
    return [*tokens[:depth], *body[:index], *on, *body[index:]]


def non_dispatch_params(ctx: Any) -> dict[str, Any]:
    return {k: v for k, v in ctx.params.items() if k not in {"on", "kas_yaml"}}


@pytest.mark.parametrize("joined", [False, True], ids=["--on X", "--on=X"])
@pytest.mark.parametrize("position", ["first", "middle", "last"])
@pytest.mark.parametrize("name", sorted(ROUND_TRIP))
def test_roundtrip_keeps_every_parameter(root: Any, name: str, position: str, joined: bool) -> None:
    tokens, path, (key, expected) = ROUND_TRIP[name]
    typed = place_on(tokens, len(path), position, joined)
    remote = avocado_argv.build_remote_argv(typed, KAS, REWRITTEN)
    assert "--on" not in remote
    assert "--on=pc2" not in remote
    assert "pc2" not in remote
    remote_ctx = resolve(root, remote)
    assert leaf_path(remote_ctx) == path
    assert remote_ctx.params[key] == expected
    assert remote_ctx.params.get("on") is None
    # The typed line parses locally to the same values except for `on` and the rewritten kas token.
    typed_ctx = resolve(root, typed)
    assert typed_ctx.params["on"] == "pc2"
    assert typed_ctx.params["kas_yaml"] == KAS
    assert remote_ctx.params["kas_yaml"] == REWRITTEN
    assert non_dispatch_params(remote_ctx) == non_dispatch_params(typed_ctx)


def test_getvar_with_a_colon_joined_stack_keeps_variable_and_rewritten_stack(root: Any) -> None:
    typed = ["getvar", "DISTRO_VERSION", KAS, "--on", "pc2"]
    remote = avocado_argv.build_remote_argv(typed, KAS, REWRITTEN)
    assert remote == ["getvar", "DISTRO_VERSION", REWRITTEN]
    ctx = resolve(root, remote)
    assert ctx.params["var"] == "DISTRO_VERSION"
    assert ctx.params["kas_yaml"] == REWRITTEN
    assert ctx.params["on"] is None


def test_bitbake_with_a_colon_joined_stack_keeps_target_and_rewritten_stack(root: Any) -> None:
    typed = ["bitbake", "busybox", KAS, "--on", "pc2"]
    remote = avocado_argv.build_remote_argv(typed, KAS, REWRITTEN)
    assert remote == ["bitbake", "busybox", REWRITTEN]
    ctx = resolve(root, remote)
    assert ctx.params["target"] == "busybox"
    assert ctx.params["kas_yaml"] == REWRITTEN
    assert ctx.params["on"] is None


def test_roundtrip_fails_when_the_kas_argument_is_not_rewritten(root: Any) -> None:
    # Guards the table above: an unrewritten stack would leave the typed (local) paths in the remote argv.
    remote = rd.strip_dispatch_options(["show", KAS, "--on", "pc2"])
    assert resolve(root, remote).params["kas_yaml"] == KAS != REWRITTEN


def test_positional_order_is_pinned_by_params_not_by_exception(root: Any) -> None:
    # KAS before VAR parses silently: getvar takes any string as VAR.
    remote = avocado_argv.build_remote_argv(["getvar", KAS, "DISTRO_VERSION", "--on", "pc2"], KAS, REWRITTEN)
    ctx = resolve(root, remote)
    assert (ctx.params["var"], ctx.params["kas_yaml"]) == (REWRITTEN, "DISTRO_VERSION")


def test_strip_dispatch_options_alone_leaves_the_kas_argument_untouched(root: Any) -> None:
    remote = rd.strip_dispatch_options(["getvar", "DISTRO_VERSION", KAS, "--on", "pc2", "-y"])
    assert remote == ["getvar", "DISTRO_VERSION", KAS]
    ctx = resolve(root, remote)
    assert (ctx.params["var"], ctx.params["kas_yaml"], ctx.params["on"]) == ("DISTRO_VERSION", KAS, None)


def test_dash_y_is_rejected_locally_by_a_query_command(root: Any) -> None:
    # `-y/--yes` is declared by `build` only; click's exception is matched by name, as cli.py does.
    with pytest.raises(Exception) as caught:
        resolve(root, ["getvar", "DISTRO_VERSION", KAS, "--on", "pc2", "-y"])
    assert type(caught.value).__name__ == "NoSuchOption"


def test_build_dash_y_cluster_is_stripped_and_the_remote_parse_has_yes_false(root: Any) -> None:
    ctx = resolve(
        root, avocado_argv.build_remote_argv(["build", "-nky", KAS, "--on", "pc2", "--detach"], KAS, REWRITTEN)
    )
    assert ctx.params["kas_yaml"] == REWRITTEN
    assert ctx.params["detach"] is False
    assert ctx.params["yes"] is False
    assert ctx.params["dry_run"] is True
    assert ctx.params["on"] is None


def test_leading_global_flags_survive_the_strip_and_parse_at_the_root(root: Any) -> None:
    typed = ["--mold", "--sccache-scheduler", "sched:1", "getvar", "V", KAS, "--on", "pc2"]
    remote = avocado_argv.build_remote_argv(typed, KAS, REWRITTEN)
    assert remote == ["--mold", "--sccache-scheduler", "sched:1", "getvar", "V", REWRITTEN]
    ctx = resolve(root, remote)
    assert ctx.parent.params["mold"] is True
    assert ctx.parent.params["sccache_scheduler"] == "sched:1"
    assert ctx.params["var"] == "V"
    # Without the root context a leading global flag is not a command.
    with pytest.raises(Exception) as caught:
        root.resolve_command(root.context_class(root, info_name="bakar"), remote)
    assert type(caught.value).__name__ == "NoSuchCommand"


def test_workspace_option_chdirs_while_parsing(root: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # WorkspaceOption is eager and its callback os.chdir()s during make_context: pin the cwd and the module
    # global _INVOCATION so later tests do not run from the workspace.
    start = tmp_path / "start"
    ws = tmp_path / "ws"
    start.mkdir()
    ws.mkdir()
    monkeypatch.chdir(start)
    monkeypatch.setattr(_workspace, "_INVOCATION", {})
    ctx = resolve(root, ["getvar", "V", KAS, "-w", str(ws), "--on", "pc2"])
    assert Path.cwd() == ws.resolve()
    assert ctx.params["workspace"] == ws.resolve()


def test_stripping_w_means_the_remote_parse_never_chdirs(
    root: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(_workspace, "_INVOCATION", {})
    remote = avocado_argv.build_remote_argv(
        ["getvar", "V", KAS, "-w", str(tmp_path / "gone"), "--on", "pc2"], KAS, REWRITTEN
    )
    ctx = resolve(root, remote)
    assert ctx.params["workspace"] is None
    assert Path.cwd() == tmp_path.resolve()
    assert "cwd" not in _workspace._INVOCATION


def test_nonexistent_workspace_is_a_bad_parameter_from_the_callback(
    root: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(_workspace, "_INVOCATION", {})
    with pytest.raises(Exception) as caught:
        resolve(root, ["getvar", "V", KAS, "-w", str(tmp_path / "missing")])
    assert type(caught.value).__name__ == "BadParameter"
    assert Path.cwd() == tmp_path.resolve()


def test_missing_required_positional_is_a_missing_parameter(root: Any) -> None:
    with pytest.raises(Exception) as caught:
        resolve(root, rd.strip_dispatch_options(["getvar", "--on", "pc2"]))
    assert type(caught.value).__name__ == "MissingParameter"


def test_a_plain_roundtrip_leaves_the_cwd_alone(root: Any) -> None:
    before = os.getcwd()
    resolve(root, avocado_argv.build_remote_argv(["show", KAS, "--on", "pc2"], KAS, REWRITTEN))
    assert os.getcwd() == before


def commands_declaring_on(group: Any, prefix: tuple[str, ...] = ()) -> dict[tuple[str, ...], Any]:
    found: dict[tuple[str, ...], Any] = {}
    for name, cmd in group.commands.items():
        path = (*prefix, name)
        if hasattr(cmd, "commands"):
            found.update(commands_declaring_on(cmd, path))
        elif any("--on" in getattr(p, "opts", []) for p in cmd.params):
            found[path] = cmd
    return found


def test_every_command_declaring_on_is_in_the_table_or_a_named_set(root: Any) -> None:
    declared = {" ".join(path) for path in commands_declaring_on(root)}
    covered = {" ".join(path) for _, path, _ in ROUND_TRIP.values()} | BUILT_FROM_PARSED | SENDS_NO_ARGV
    assert declared - covered == set(), "new --on command: add it to ROUND_TRIP or a named set"
    assert covered - declared == set(), "a covered command no longer declares --on"
