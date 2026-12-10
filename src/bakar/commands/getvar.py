"""bakar getvar subcommand - variable resolution and provenance.

Runs ``bitbake-getvar <VAR>`` (no recipe) or ``bitbake-getvar -r <recipe> <VAR>``
inside kas-container to resolve a BitBake variable. With ``--history``, runs
``bitbake -e`` instead and extracts the include-chain source locations via
:func:`bakar.inspect_parse.extract_var_history`.
"""

from __future__ import annotations

import json
import shlex
import tempfile
from dataclasses import dataclass

# Runtime, not TYPE_CHECKING-guarded: ``_GetvarCtx`` annotates a field with
# ``Path``, and a guarded import leaves ``get_type_hints`` on that dataclass
# raising ``NameError``. ``_build_flavors`` and ``_post_build`` carry the same
# note for the same reason. ``TC003`` is already ignored for this package.
from pathlib import Path
from typing import Annotated, NoReturn

import typer
from rich.markup import escape

import bakar.commands._app as _state
from bakar.commands._app import app, console
from bakar.commands._helpers import (
    WorkspaceOption,
    _combine_overlays_with_tuning,
    _normalize_dispatch,
    _overlay_for,
    _resolve_workspace,
    resolve_global_config,
    split_kas_yaml_arg,
)
from bakar.config import BSPSpec, ResolveRequest
from bakar.inspect_parse import extract_var_history
from bakar.kas_errors import classify
from bakar.observability import RunLogger
from bakar.steps.kas_build import (
    KasBuildContext,
    LockHeldByPeerError,
    ShellCapture,
    _lock_refusal_message,
    cache_mount_refusal,
    clear_stale_bitbake_locks,
    peer_lock_reason,
    run_shell_capture,
)


@dataclass(frozen=True, kw_only=True)
class _GetvarCtx:
    """The ten ``getvar`` CLI parameters, packed for :func:`_getvar_impl`.

    Typer cannot bind a dataclass-annotated parameter, so the command keeps
    its annotated parameters and packs these ten here in its body (``--on``
    is handled before the pack and is not a field). Field names
    match the parameter names one-for-one; a transposition is caught by
    ``test_getvar_ctx_carries_every_flag_unchanged``.
    """

    var: str
    kas_yaml: str | None
    recipe: str | None
    unexpanded: bool
    flag: str | None
    history: bool
    manifest: str | None
    machine: str | None
    workspace: Path | None
    output_json: bool


@app.command("getvar")
def getvar(
    var: Annotated[
        str,
        typer.Argument(help="BitBake variable name to resolve (e.g. MACHINE, IMAGE_INSTALL)."),
    ],
    kas_yaml: Annotated[
        str | None,
        typer.Argument(
            help="Optional kas YAML (BYO/bbsetup); supports colon-overlay syntax: machine.yml:overlay.yml.",
        ),
    ] = None,
    recipe: Annotated[
        str | None,
        typer.Option("--recipe", "-r", help="Resolve the variable within this recipe's parse context."),
    ] = None,
    unexpanded: Annotated[
        bool,
        typer.Option(
            "--unexpanded",
            "-u",
            help="Print the value before ${...} expansion (passed to bitbake-getvar as -u).",
        ),
    ] = False,
    flag: Annotated[
        str | None,
        typer.Option(
            "--flag",
            help="Resolve a variable flag instead of the variable itself; equivalent to VAR[FLAG].",
        ),
    ] = None,
    history: Annotated[
        bool,
        typer.Option(
            "--history",
            help="Show where the variable was set across the include chain (uses bitbake -e).",
        ),
    ] = False,
    manifest: Annotated[
        str | None,
        typer.Option("--manifest", "-f", help="Manifest filename used to dispatch BSP family"),
    ] = None,
    machine: Annotated[
        str | None,
        typer.Option("--machine", "-m", help="Override the target machine"),
    ] = None,
    workspace: WorkspaceOption = None,
    output_json: Annotated[
        bool,
        typer.Option("--json", help="Emit a JSON document with keys var, recipe, value/history."),
    ] = False,
    on: Annotated[
        str | None,
        typer.Option(
            "--on",
            help="Run the query on this host (ssh alias or user@ip) in the release workspace the kas file "
            "maps to there. Needs a meta-avocado machine kas file; prints the host's output.",
        ),
    ] = None,
) -> None:
    """Resolve a BitBake variable inside kas-container.

    Without ``--recipe``, runs ``bitbake-getvar <VAR>`` (global context).
    With ``--recipe``, scopes to that recipe's parse context.

    ``--unexpanded`` prints the value before ``${...}`` substitution by
    passing the ``-u`` flag to ``bitbake-getvar``.

    Flag-valued variables are queried either with ``--flag FLAG`` or with
    the inline spelling ``VAR[FLAG]``; both normalise to the same
    ``bitbake-getvar -f FLAG VAR`` call. Supplying both at once exits 2.
    Note that bakar's ``-f`` remains ``--manifest``; ``--flag`` is
    long-only.

    ``--history`` uses ``bitbake -e`` to capture the full include-chain
    history and shows the ordered list of ``file:line`` source locations
    where the variable was set or appended. Prints ``no history recorded``
    and exits 0 when no history comments are present.

    Exits non-zero when the underlying bitbake call fails. Empty output
    from a failing bitbake call is surfaced as an error rather than printed
    as success.

    ``--on HOST`` runs the same query on HOST, in the release workspace the
    meta-avocado kas file maps to, and exits with the host command's status.
    """
    if on is not None:
        _getvar_on(on, kas_yaml, workspace)
    _getvar_impl(
        _GetvarCtx(
            var=var,
            kas_yaml=kas_yaml,
            recipe=recipe,
            unexpanded=unexpanded,
            flag=flag,
            history=history,
            manifest=manifest,
            machine=machine,
            workspace=workspace,
            output_json=output_json,
        )
    )


def _getvar_on(host: str, kas_yaml: str | None, workspace: Path | None) -> NoReturn:
    """Run the query on ``host`` and exit with its status; refusals exit 2 before anything is sent.

    Built as ``build._dispatch_meta_avocado`` builds its request, minus the
    local workspace: the routed directory need not exist on this machine.
    ``dispatch_query`` strips ``--on`` from the argv the host runs.
    """
    import sys

    from bakar import config as config_mod
    from bakar.bsp_detect import is_meta_avocado_yaml, meta_avocado_checkout, meta_avocado_worktree
    from bakar.commands._helpers import invoking_cwd, logical_path
    from bakar.commands.build import _NO_ROUTING_MSG, _dispatch_user_config
    from bakar.release_workspace import ReleaseRoutingError, map_release
    from bakar.steps import avocado_dispatch, kas_pins

    def refuse(message: str) -> NoReturn:
        console.print(f"[red]{message}[/]")
        raise typer.Exit(code=2)

    if host.startswith("-"):
        refuse(f"--on host {escape(host)!r} begins with '-'")
    if workspace is not None:
        refuse("-w cannot be combined with --on: the release maps to the workspace on the host")
    if kas_yaml is None:
        refuse("--on needs a meta-avocado kas file: bakar getvar VAR KAS --on HOST")
    main_yaml, _extras = split_kas_yaml_arg(kas_yaml)
    if not is_meta_avocado_yaml(main_yaml):
        refuse(f"getvar --on supports meta-avocado machine kas files only, not {escape(str(main_yaml))}")
    checkout = meta_avocado_checkout(main_yaml)
    if checkout is None:
        refuse(f"cannot dispatch {escape(str(main_yaml))}: no meta-avocado checkout holds it.")
    user_config = _dispatch_user_config()
    if user_config is None:
        raise typer.Exit(code=2)
    if not (user_config.workspaces_template or user_config.workspaces_releases):
        refuse(f"{_NO_ROUTING_MSG}: it names the release workspace on {escape(host)}.")
    try:
        release, repos = kas_pins.probe_pins(main_yaml, checkout)
        routed = map_release(release, user_config.workspaces_template, user_config.workspaces_releases)
    except ReleaseRoutingError as exc:
        refuse(f"Cannot route {escape(str(main_yaml))} to a release workspace: {escape(str(exc))}")
    if routed is None:
        refuse(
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
            kas_arg=kas_yaml,
            local_args=sys.argv[1:],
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
        raise typer.Exit(code=2)
    if outcome.kind in ("transport", "timeout"):
        detail = outcome.stderr.strip().splitlines()[0] if outcome.kind == "timeout" else "ssh failed"
        typer.echo(f"getvar --on {host}: {detail}", err=True)
        raise typer.Exit(code=2)
    typer.echo(outcome.stdout, nl=False)
    typer.echo(outcome.stderr, nl=False, err=True)
    raise typer.Exit(code=outcome.rc)


def _getvar_impl(ctx: _GetvarCtx) -> None:
    """Resolve the variable described by ``ctx``.

    Split out of :func:`getvar` so the command holds only its ten annotated
    Typer parameters. Kept in this module because the tests patch
    ``run_shell_capture`` as a bare name here.
    """
    var, flag = _normalize_flag_query(ctx.var, ctx.flag)

    # ``--history`` reads the include chain out of ``bitbake -e``, which
    # records variable assignments and has no per-flag history. Refuse the
    # combination rather than silently answering for the bare name.
    if flag and ctx.history:
        console.print("[red]--history cannot be combined with a variable flag query[/]")
        raise typer.Exit(code=2)

    main_yaml, user_extras = split_kas_yaml_arg(ctx.kas_yaml)
    family, bsp, main_yaml, manifest = _normalize_dispatch(main_yaml, ctx.manifest)
    ws = _resolve_workspace(ctx.workspace, kas_yaml=main_yaml, family=family)
    cfg = resolve_global_config(
        ResolveRequest(
            workspace=ws,
            bsp_family=family,
            spec=BSPSpec(manifest=manifest, machine=ctx.machine),
            kas_yaml=main_yaml,
            user_config=_state._USER_CONFIG,
        )
    )
    overlay_source = _overlay_for(bsp)
    extra_overlays = _combine_overlays_with_tuning(user_extras, cfg)
    # Refuse before RunLogger, not inside it. run_shell_capture performs the
    # same checks, but only after __enter__ has created runs/<timestamp>/ -
    # so a getvar issued against a live build left an empty run directory
    # with no kas.log, and `ls -t runs/ | head -1` then picked that instead
    # of the running build's own directory. getvar is a read-only query and
    # has nothing to report when it cannot start, so it should leave no
    # trace at all.
    refusal = cache_mount_refusal(cfg)
    if refusal is not None:
        console.print(f"[red]{escape(refusal)}[/]")
        raise typer.Exit(1)

    try:
        lock_outcome = clear_stale_bitbake_locks(cfg)
    except LockHeldByPeerError as exc:
        console.print(f"[red]{peer_lock_reason(exc)}[/]")
        raise typer.Exit(1) from exc
    if lock_outcome.refusal is not None:
        console.print(f"[red]{_lock_refusal_message(lock_outcome.refusal)}[/]")
        raise typer.Exit(1)

    # getvar is not a build: an ephemeral run dir keeps it out of the build
    # directory's runs/, so `report`, `triage` and `feed refresh --from` never
    # see it as the newest run. Its log files are discarded with the dir.
    with tempfile.TemporaryDirectory() as runs_tmp, RunLogger(runs_dir=Path(runs_tmp)) as log:
        kas_ctx = KasBuildContext(cfg, log, cfg.kas_yaml, overlay_source, extra_overlays=extra_overlays)

        if ctx.history:
            _run_history(kas_ctx, log, var, ctx.recipe, ctx.output_json)
        else:
            _run_getvar(kas_ctx, log, var, ctx.recipe, ctx.unexpanded, ctx.output_json, flag)


def _normalize_flag_query(var: str, flag: str | None) -> tuple[str, str | None]:
    """Fold the inline ``VAR[FLAG]`` spelling into the ``--flag`` form.

    Both spellings must reach :func:`_run_getvar` as the same
    ``(name, flag)`` pair so there is only one query path. Supplying both
    at once is ambiguous rather than redundant - ``FOO[a] --flag b`` has no
    sensible reading - so it exits 2.
    """
    if "[" not in var:
        return var, flag

    name, _, bracketed = var.partition("[")
    inline_flag = bracketed.removesuffix("]") if bracketed.endswith("]") else ""
    if not name or not inline_flag:
        console.print(f"[red]malformed variable flag syntax:[/] {escape(var)} (expected VAR[FLAG])")
        raise typer.Exit(code=2)

    if flag is not None:
        console.print("[red]pass either --flag or the inline VAR[FLAG] form, not both[/]")
        raise typer.Exit(code=2)

    return name, inline_flag


def _report_failure(
    tool: str,
    rc: int,
    captures: list[str],
    output_json: bool,
    doc: dict,
) -> NoReturn:
    """Reproduce a failed kas/bitbake invocation verbatim and exit ``rc``.

    The captured text is emitted through :func:`typer.echo` rather than the
    Rich console on purpose. Rich wraps at width 80 when stdout is not a
    TTY and consumes ``[...]`` as markup, which is what reduced a kas
    ``RepoRefError`` to the orphan fragment ``<sha> as commit`` and dropped
    the repository and branch names identifying it as a checkout failure.

    The phase label from :func:`bakar.kas_errors.classify` precedes the
    verbatim block so the attribution is read first no matter how long the
    error runs. Diagnostics go to stderr; only the ``--json`` error
    document goes to stdout, keeping that stream a single well-formed
    document.
    """
    error_text = "\n".join(part.rstrip("\n") for part in captures if part.strip())
    phase = classify(error_text)

    typer.echo(f"{tool} failed (exit {rc}) [phase: {phase}]", err=True)
    if error_text:
        typer.echo(error_text, err=True)

    if output_json:
        doc["phase"] = phase
        doc["error"] = error_text
        typer.echo(json.dumps(doc, indent=2))

    raise typer.Exit(code=rc)


def _run_getvar(
    kas_ctx: KasBuildContext,
    log: RunLogger,
    var: str,
    recipe: str | None,
    unexpanded: bool,
    output_json: bool,
    flag: str | None = None,
) -> None:
    """Run ``bitbake-getvar`` and print the result."""
    # Build the bitbake-getvar command.
    # --value: print the bare value with no provenance comment block.
    # --ignore-undefined: an unset variable is an empty value, not an error.
    # -u: print unexpanded value (bitbake rejects it without --value).
    # -r <recipe>: scope to recipe parse context.
    # -f <flag>: read a variable flag (bitbake's own short option, unrelated
    #   to bakar's -f/--manifest).
    parts = ["bitbake-getvar", "--value", "--ignore-undefined"]
    if unexpanded:
        parts.append("-u")
    if flag is not None:
        parts += ["-f", shlex.quote(flag)]
    if recipe:
        parts += ["-r", shlex.quote(recipe)]
    parts.append(shlex.quote(var))
    command = " ".join(parts)

    # kas writes its own INFO progress chatter to stderr. Split it into a
    # sibling capture so the stdout file holds nothing but the value.
    capture_path = log.run_dir / f"getvar-{var}.log"
    err_path = log.run_dir / f"getvar-{var}.err"
    rc = run_shell_capture(
        kas_ctx, command, ShellCapture(stdout_path=capture_path, step="getvar", stderr_path=err_path)
    )

    raw = capture_path.read_text(errors="replace") if capture_path.exists() else ""

    if rc != 0:
        diagnostics = err_path.read_text(errors="replace") if err_path.exists() else ""
        err_doc: dict = {"var": var}
        if flag is not None:
            err_doc["flag"] = flag
        if recipe:
            err_doc["recipe"] = recipe
        _report_failure("bitbake-getvar", rc, [diagnostics, raw], output_json, err_doc)

    # ``--value`` makes bitbake print the bare value and nothing else. Drop only
    # the single trailing newline it adds - a multi-line value (a shell function
    # body) may legitimately end in blank lines.
    value = raw.removesuffix("\n")

    if output_json:
        doc: dict = {"var": var, "value": value}
        if flag is not None:
            doc["flag"] = flag
        if recipe:
            doc["recipe"] = recipe
        typer.echo(json.dumps(doc, indent=2))
    else:
        typer.echo(value)


def _run_history(
    kas_ctx: KasBuildContext,
    log: RunLogger,
    var: str,
    recipe: str | None,
    output_json: bool,
) -> None:
    """Run ``bitbake -e`` and extract the variable's include-chain history."""
    parts = ["bitbake", "-e"]
    if recipe:
        parts.append(shlex.quote(recipe))
    command = " ".join(parts)

    capture_path = log.run_dir / f"getvar-history-{var}.log"
    err_path = log.run_dir / f"getvar-history-{var}.err"
    rc = run_shell_capture(
        kas_ctx, command, ShellCapture(stdout_path=capture_path, step="getvar_history", stderr_path=err_path)
    )

    env_text = capture_path.read_text(errors="replace") if capture_path.exists() else ""

    if rc != 0:
        diagnostics = err_path.read_text(errors="replace") if err_path.exists() else ""
        err_doc: dict = {"var": var}
        if recipe:
            err_doc["recipe"] = recipe
        _report_failure("bitbake -e", rc, [diagnostics, env_text], output_json, err_doc)

    locations = extract_var_history(env_text, var)

    if output_json:
        doc: dict = {"var": var, "history": locations}
        if recipe:
            doc["recipe"] = recipe
        typer.echo(json.dumps(doc, indent=2))
        return

    if not locations:
        typer.echo("no history recorded")
    else:
        console.print(f"[bold]{escape(var)}[/] history (include-chain order):")
        for loc in locations:
            typer.echo(f"  {loc}")
