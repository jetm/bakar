"""Shared ladder for a read-only query answered on a host with ``--on HOST``.

``getvar`` and the other delivered queries all refuse the same inputs, route the
release the same way and map the outcome kinds to an exit status the same way.
Built as ``build._dispatch_meta_avocado`` builds its request, minus the local
workspace: the routed directory need not exist on this machine.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import typer
from rich.markup import escape

from bakar.commands._app import console

if TYPE_CHECKING:
    from collections.abc import Sequence


def refuse_query_on(host: str, kas_arg: str | Path | None, workspace: Path | None, usage: str) -> str | None:
    """One refusal line for an unusable ``--on`` request, or None when it may proceed.

    ``usage`` is the calling command's one-line usage string. The line is plain
    text: escape it before printing it through a markup-aware console.
    """
    if host.startswith("-"):
        return f"--on host {host!r} begins with '-'"
    if workspace is not None:
        return "-w cannot be combined with --on: the release maps to the workspace on the host"
    if kas_arg is None:
        return f"--on needs a meta-avocado kas file: {usage}"
    return None


def _typed_kas_arg(kas_arg: str | Path, command: Sequence[str]) -> str:
    """The token of ``command`` that names ``kas_arg``, as the user typed it.

    A path-typed argument drops a leading ``./``, the forwarded command line keeps
    it, so tokens are compared as paths and the typed spelling is returned.
    """
    wanted = Path(str(kas_arg))
    for token in command:
        if token == str(kas_arg) or Path(token) == wanted:
            return token
    return str(kas_arg)


def run_delivered_query(host: str, kas_arg: str | Path, command: Sequence[str]) -> int:
    """Run ``command`` (the typed arguments after the program name) on ``host``; return the exit status.

    Argument refusals and preflight failures return 2, a transport failure or
    timeout returns 2 after one line naming the host, a refusal while delivering
    the snapshot returns the delivery's own status (1), and the host command's
    own status is returned otherwise. Never raises ``typer.Exit``.
    """
    from bakar import config as config_mod
    from bakar.bsp_detect import is_meta_avocado_yaml, meta_avocado_checkout, meta_avocado_worktree
    from bakar.commands._helpers import invoking_cwd, logical_path
    from bakar.commands._workspace import split_kas_yaml_arg
    from bakar.commands.build import _NO_ROUTING_MSG, _dispatch_user_config
    from bakar.release_workspace import ReleaseRoutingError, map_release
    from bakar.steps import avocado_dispatch, kas_pins

    def refuse(message: str) -> int:
        console.print(f"[red]{message}[/]", soft_wrap=True)
        return 2

    typed = _typed_kas_arg(kas_arg, command)
    try:
        main_yaml, _extras = split_kas_yaml_arg(typed)
    except typer.Exit as exc:  # it printed why; the helper reports a status instead of raising
        return int(exc.exit_code) or 2
    name = command[0] if command else "query"
    if not is_meta_avocado_yaml(main_yaml):
        return refuse(f"{escape(name)} --on supports meta-avocado machine kas files only, not {escape(str(main_yaml))}")
    checkout = meta_avocado_checkout(main_yaml)
    if checkout is None:
        return refuse(f"cannot dispatch {escape(str(main_yaml))}: no meta-avocado checkout holds it.")
    user_config = _dispatch_user_config()
    if user_config is None:
        return 2
    if not (user_config.workspaces_template or user_config.workspaces_releases):
        return refuse(f"{_NO_ROUTING_MSG}: it names the release workspace on {escape(host)}.")
    try:
        release, repos = kas_pins.probe_pins(main_yaml, checkout)
        routed = map_release(release, user_config.workspaces_template, user_config.workspaces_releases)
    except ReleaseRoutingError as exc:
        return refuse(f"Cannot route {escape(str(main_yaml))} to a release workspace: {escape(str(exc))}")
    if routed is None:
        return refuse(
            f"{_NO_ROUTING_MSG} (or a \\[workspaces.releases] entry for {release!r}): "
            f"it names the release workspace on {escape(host)}."
        )
    worktree_root = user_config.dispatch_worktree_root
    outcome = avocado_dispatch.dispatch_query(
        host,
        avocado_dispatch.AvocadoDispatchRequest(
            workspace=routed,
            checkout=logical_path(checkout),
            worktree=meta_avocado_worktree(main_yaml),
            kas_yaml=main_yaml,
            kas_arg=typed,
            local_args=list(command),
            release=release,
            worktree_root=Path(worktree_root) if worktree_root else None,
            build_dir_template=config_mod.worktree_build_template(user_config),
            cap_mb=user_config.dispatch_snapshot_untracked_cap_mb,
            invoking_cwd=invoking_cwd(),
            pinned_repos=repos,
            workspace_source="[workspaces] template",
        ),
    )
    if outcome.kind == "preflight":
        return 2
    if outcome.kind in ("transport", "timeout"):
        detail = (
            f"timed out after {avocado_dispatch.QUERY_CAPTURE_TIMEOUT_SECONDS} s"
            if outcome.kind == "timeout"
            else "ssh failed"
        )
        typer.echo(f"{name} --on {host}: {detail}", err=True)
        return 2
    typer.echo(outcome.stdout, nl=False)
    typer.echo(outcome.stderr, nl=False, err=True)
    return outcome.rc
