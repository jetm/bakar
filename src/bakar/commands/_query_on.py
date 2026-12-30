"""Shared ladder for a read-only query answered on a host with ``--on HOST``.

``getvar`` and the other delivered queries all refuse the same inputs, route the
release the same way and map the outcome kinds to an exit status the same way.
Built as ``_build_dispatch._dispatch_meta_avocado`` builds its request, minus the local
workspace: the routed directory need not exist on this machine.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

import typer
from rich.markup import escape
from rich.text import Text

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


def run_delivered_query(host: str, kas_arg: str | Path, command: Sequence[str], *, name: str) -> int:
    """Run ``command`` (the typed arguments after the program name) on ``host``; return the exit status.

    Argument refusals and preflight failures return 2, a transport failure or
    timeout returns 2 after one line naming the host, a refusal while delivering
    the snapshot returns the delivery's own status (1), and the host command's
    own status is returned otherwise. Never raises ``typer.Exit``.
    """
    from bakar import build_layout
    from bakar.bsp_detect import is_meta_avocado_yaml
    from bakar.commands._build_dispatch import _NO_ROUTING_MSG, _dispatch_user_config
    from bakar.commands._helpers import invoking_cwd, logical_path
    from bakar.commands._workspace import split_kas_yaml_arg
    from bakar.release_workspace import ReleaseRoutingError, map_release
    from bakar.steps import avocado_dispatch, kas_pins
    from bakar.worktree import meta_avocado_checkout, meta_avocado_worktree

    def refuse(message: str) -> int:
        console.print(Text.from_markup(message, style="red", emoji=False), soft_wrap=True)
        return 2

    typed = _typed_kas_arg(kas_arg, command)
    try:
        main_yaml, _extras = split_kas_yaml_arg(typed)
    except typer.Exit as exc:  # it printed why; the helper reports a status instead of raising
        return int(exc.exit_code) or 2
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
            f"{_NO_ROUTING_MSG} (or a \\[workspaces.releases] entry for {escape(repr(release))}): "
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
            build_dir_template=build_layout.worktree_build_template(user_config),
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


def query_kas_argument(kas_yaml: str | Path | None, manifest: str | None) -> tuple[str | Path | None, str | None]:
    """The kas argument of a query and a refusal line, from the positional and ``-f``.

    The positional wins when typed; otherwise the ``-f`` value counts only when it
    names a kas file (``.yml`` or ``.yaml``), so ``-f imx.xml`` stays a plain option.
    """
    from bakar.commands._workspace import is_kas_file_name

    from_manifest = manifest if is_kas_file_name(manifest) else None
    if kas_yaml is not None and from_manifest is not None:
        return kas_yaml, "choose either a positional kas YAML or --manifest, not both"
    return (kas_yaml if kas_yaml is not None else from_manifest), None


def run_query_on(
    host: str,
    *,
    name: str,
    usage: str,
    kas_yaml: str | Path | None,
    manifest: str | None,
    workspace: Path | None,
    refusal: str | None = None,
) -> NoReturn:
    """Answer a query on ``host``: refuse with status 2, or exit with the host command's status."""
    kas_arg, both_typed = query_kas_argument(kas_yaml, manifest)
    message = refusal or both_typed or refuse_query_on(host, kas_arg, workspace, usage)
    if message is None and kas_yaml is None and kas_arg is not None and str(kas_arg) not in sys.argv[1:]:
        # The host re-parses the typed line, so a value glued to its option cannot be forwarded.
        message = "type the kas file as -f FILE or positionally: --on cannot forward --manifest=FILE or -fFILE"
    if message is not None:
        console.print(f"[red]{escape(message)}[/]", soft_wrap=True, emoji=False)
        raise typer.Exit(code=2)
    assert kas_arg is not None  # refuse_query_on refuses a missing kas argument
    raise typer.Exit(code=run_delivered_query(host, kas_arg, sys.argv[1:], name=name))
