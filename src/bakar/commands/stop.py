"""bakar stop subcommand - gracefully halt a running build."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
from rich.markup import escape

import bakar.commands._app as _state
from bakar import build_stop, launch_record, lock_gate, proc_tree, run_discovery
from bakar.commands._app import app, console
from bakar.commands._helpers import (
    WorkspaceOption,
    _find_workspace_from_cwd,
    _normalize_dispatch,
    _resolve_workspace,
    split_kas_yaml_arg,
)
from bakar.commands._run_roots import _run_started_epoch
from bakar.commands.ps import _recorded_identity
from bakar.config import BSPSpec, ResolveRequest
from bakar.config_resolve import resolve
from bakar.fmt import fmt_duration, neutralize
from bakar.release_workspace import ReleaseRoutingError
from bakar.steps import dispatch_stop, lock_marker

if TYPE_CHECKING:
    from bakar.config import BuildConfig
    from bakar.vendor_config import BspFamily

# Matches config.py's stop_grace_seconds default. A remote stop resolves no
# BuildConfig - the build is on the other host - so the configured value is not
# reachable here and the default has to be restated.
_REMOTE_STOP_GRACE_SECONDS = 30


def _is_tty() -> bool:
    """Return True when stdin is a TTY. Extracted for testability, matching
    ``commands/presets.py``'s ``_is_tty()`` - a bare ``sys.stdin.isatty()``
    call can't be monkeypatched once ``CliRunner`` has swapped ``sys.stdin``
    for its own captured-input stream.
    """
    return sys.stdin.isatty()


def _confirm_remote(handle: str) -> bool:
    """Ask before stopping a remote build that no selector named.

    Without a TTY nobody can answer, so the answer is no.
    """
    if not _is_tty():
        return False
    return typer.confirm(f"Stop {handle}?", default=False)


def _run_machine(candidate: run_discovery.RunCandidate) -> str:
    """Return the machine recorded with the run, as ``bakar ps`` shows it."""
    return _recorded_identity(candidate.run_dir, candidate.root.family, candidate.cfg.machine)[1]


def _run_row(candidate: run_discovery.RunCandidate, now: float) -> str:
    """Return the identifying row of a run: run id, family, machine, elapsed time."""
    start = _run_started_epoch(candidate.run_dir)
    elapsed = fmt_duration(max(0.0, now - start)) if start is not None else "unknown"
    return (
        f"{escape(candidate.run_dir.name)}  family={escape(candidate.root.family)}  "
        f"machine={escape(_run_machine(candidate))}  elapsed={elapsed}"
    )


def _confirm_host_wide(candidate: run_discovery.RunCandidate) -> bool:
    """Ask before stopping a run outside the caller's own workspace.

    Prints the same identifying row the multi-build listing uses (run id,
    family, machine, elapsed time), then prompts with ``typer.confirm``. On a
    non-interactive terminal (no TTY), the row is still printed but
    ``typer.confirm`` is never called - a non-interactive caller has no way to
    answer, so it must refuse rather than block on input. Reuses the module's
    ``_is_tty`` rather than ``sys.stdin.isatty()`` directly, matching
    ``_is_tty``'s own docstring: a direct stdlib call cannot be monkeypatched
    once the CLI test runner has swapped stdin.
    """
    console.print(f"  {_run_row(candidate, time.time())}")
    if not _is_tty():
        return False
    return typer.confirm(f"Stop {candidate.run_dir.name}?", default=False)


def _print_skipped_root(skipped_root: run_discovery.SkippedRoot) -> None:
    """Print why a root was excluded from discovery by the lock-ownership gate.

    When the refusal names a marker, the manual-clear sentence follows so the
    user can act on the refusal instead of only learning which host holds it.
    """
    refusal = skipped_root.refusal
    if refusal.reason == "peer-held":
        host = neutralize(refusal.host) if refusal.host else "another host"
        text = (
            f"[yellow]{neutralize(skipped_root.root.bsp_root)} is owned by {host}; "
            "run `bakar stop` there to check for a live build"
        )
    else:
        text = (
            f"[yellow]cannot confirm ownership of {neutralize(skipped_root.root.bsp_root)} "
            f"({neutralize(refusal.reason)}); it was not checked for a live build"
        )
    if refusal.marker is not None and refusal.reason in ("peer-held", "unattributable"):
        text += ". " + neutralize(lock_gate.manual_clear_hint(refusal.marker))
    console.print(text + "[/]", soft_wrap=True, highlight=False)


def _stop_matched_run(
    run_id: str,
    *,
    candidates: list[run_discovery.RunCandidate],
    live_run_dirs: set[Path],
    skipped: list[run_discovery.SkippedRoot],
    force: bool,
    timeout: float | None,
    scope_desc: str = "in this workspace",
    confirm: Callable[[run_discovery.RunCandidate], bool] | None = None,
) -> bool:
    """Resolve ``run_id`` against an already-scanned candidate set and stop it if live.

    Shared by the ``--run`` flag path and the interactive numbered-pick path so
    there is exactly one stop-dispatch code path regardless of how the run id
    was chosen. The scan itself is done by the caller, not here - both callers
    already have the ``RunScan``/``live`` data in hand, and scanning twice per
    invocation is wasted work. Exits nonzero via ``typer.Exit`` when the id has
    no match, matches more than one candidate, or matches a run that is not
    currently live. The ambiguous-match refusal applies to every caller of this
    function, not only the host-wide path that motivated adding it - a
    workspace-scoped caller's candidate set was always susceptible to the same
    same-second run-id collision, just across a smaller number of family roots.
    """
    # Exact-match against the UNFILTERED candidate set, not the live-only one -
    # the unfiltered set is what lets "no match anywhere" and "match but not
    # live" be told apart. A live-only lookup would report both cases
    # identically as "no match".
    matches = [c for c in candidates if c.run_dir.name == run_id]
    if len(matches) > 1:
        # Host-wide discovery merges candidates from every topdir on the
        # host, so a name collision here is a distinct case from the
        # workspace-scoped caller's own candidate set, which is bounded to
        # one workspace's own family roots. Refuse rather than picking the
        # first match: the two candidates are different builds, and there is
        # no basis in the run id alone for choosing between them.
        console.print(f"[red]{run_id!r} matched more than one build {scope_desc}; refusing to guess which one[/].")
        raise typer.Exit(code=1)
    match = matches[0] if matches else None
    if match is None:
        # A root the NFS lock-ownership gate refused is excluded from
        # candidates entirely, so "no match" here can genuinely mean
        # "the id lives on a root we were never allowed to look at" - surface
        # that instead of letting it read identically to "no such id anywhere".
        for skipped_root in skipped:
            _print_skipped_root(skipped_root)
        console.print(f"[red]no run matching {run_id!r} found {scope_desc}[/].")
        raise typer.Exit(code=1)
    if match.run_dir not in live_run_dirs:
        console.print(f"[red]run {run_id} is not currently live[/].")
        raise typer.Exit(code=1)
    if confirm is not None and not confirm(match):
        console.print(f"[red]not stopping {run_id}[/].")
        raise typer.Exit(code=1)
    grace_seconds = timeout if timeout is not None else match.cfg.stop_grace_seconds
    return build_stop.stop_run(match.run_dir, match.cfg, force=force, grace_seconds=grace_seconds)


def _survivors(
    candidates: list[run_discovery.RunCandidate],
    live: list[run_discovery.RunCandidate],
    run_id: str | None = None,
) -> tuple[list[run_discovery.RunCandidate], set[Path]]:
    """Runs whose launcher ended while a recorded process of theirs still lives, and the held runs dirs.

    One per build directory: the run named ``run_id``, else the newest, because
    two runs can record the same bitbake server. A build directory with a run
    in ``live`` is left out, since that build can use the server too. So is one
    that another bakar command holds, a query for example; that one is
    reported and its runs dir returned in the second value.
    """
    busy = {candidate.run_dir.parent for candidate in live}
    newest: dict[Path, run_discovery.RunCandidate] = {}
    for candidate in candidates:
        run_dir = candidate.run_dir
        if run_dir.parent in busy or (run_id is not None and run_dir.name != run_id):
            continue
        if launch_record.read_launch_record(run_dir).mode == "host" and launch_record.live_procs(run_dir):
            newest[run_dir.parent] = candidate
    found: list[run_discovery.RunCandidate] = []
    held: set[Path] = set()
    for runs_dir, candidate in newest.items():
        holder = lock_marker.other_marker_holder(lock_gate.lock_marker_path(candidate.cfg))
        if holder is None:
            found.append(candidate)
            continue
        held.add(runs_dir)
        console.print(
            f"[yellow]not stopping what is left of {escape(candidate.run_dir.name)}[/]: "
            f"another bakar command (pid {holder}) uses {neutralize(runs_dir.parent)}",
            soft_wrap=True,
            highlight=False,
        )
    return found, held


def _host_wide_candidates(
    run_id: str | None = None,
) -> tuple[list[run_discovery.RunCandidate], list[run_discovery.SkippedRoot]]:
    """Scan every live, host-mode build on this host, not just one workspace.

    Calls :func:`proc_tree._discover_host_cookers` to find every topdir
    carrying a running bitbake cooker anywhere on the host, then re-scans
    each topdir's own ``runs/`` directory directly via
    :func:`run_discovery.enumerate_workspace_runs` - never
    :func:`run_discovery.correlate_host_discoveries`, which internally discards
    the skipped-root list this helper needs in order to surface a peer-held
    root's ownership warning.

    Every topdir's :attr:`run_discovery.RunScan.skipped` entries are combined
    into one ``skipped`` list, and every topdir's candidates that are both
    host-mode (``read_launch_record(...).mode == "host"``) and live
    (:func:`run_discovery.is_candidate_live`) are combined into one
    ``candidates`` list, followed by the survivors (:func:`_survivors`, which
    ``run_id`` is passed to). The mode filter is required, not optional: a single
    topdir's ``runs/`` can hold runs launched by an older bakar with a
    different recorded mode, and ``enumerate_workspace_runs`` does not itself
    filter by mode. Checked in that order - mode before liveness - so a
    candidate the mode filter would discard anyway never pays for a liveness
    check.
    """
    discovered = proc_tree._discover_host_cookers()
    scanned: list[run_discovery.RunCandidate] = []
    skipped: list[run_discovery.SkippedRoot] = []
    for topdir in discovered:
        scan = run_discovery.enumerate_workspace_runs(topdir / "runs", user_config=_state._USER_CONFIG)
        skipped.extend(scan.skipped)
        scanned.extend(c for c in scan.candidates if launch_record.read_launch_record(c.run_dir).mode == "host")
    live = [candidate for candidate in scanned if run_discovery.is_candidate_live(candidate)]
    survivors, _held = _survivors(scanned, live, run_id)
    return live + survivors, skipped


def _host_wide_fallback_applies(workspace: Path | None, kas_yaml: Path | None) -> bool:
    """True when a bare, no-workspace invocation should search the whole host.

    All three must hold: no explicit ``--workspace`` was passed, no kas file
    was named (it limits the stop to its own build directory), and the cwd walk
    (:func:`_find_workspace_from_cwd`) finds no workspace either.
    """
    if workspace is not None or kas_yaml is not None:
        return False
    return _find_workspace_from_cwd() is None


def _resolve_stop_config(ws: Path, family: BspFamily, kas_yaml: Path | None, manifest: str | None) -> BuildConfig:
    """The configuration the command line resolves to, which names one build directory."""
    return resolve(
        ResolveRequest(
            workspace=ws,
            bsp_family=family,
            spec=BSPSpec(manifest=manifest),
            kas_yaml=kas_yaml,
            user_config=_state._USER_CONFIG,
        )
    )


def _named_kas_config(ws: Path, family: BspFamily, kas_yaml: Path, manifest: str | None) -> BuildConfig | None:
    """The configuration of a named kas file, or None when the file gives no build directory.

    A layer file that cannot be routed has no ``bsp_root``; the reason is
    printed here.
    """
    cfg = _resolve_stop_config(ws, family, kas_yaml, manifest)
    try:
        _ = cfg.bsp_root
    except ReleaseRoutingError as exc:
        console.print(
            f"[yellow]no build directory for this kas file[/]: {escape(str(exc))}",
            soft_wrap=True,
            highlight=False,
        )
        return None
    return cfg


def _stop_candidate(candidate: run_discovery.RunCandidate, *, force: bool, timeout: float | None) -> None:
    """Stop one run the caller has already settled on; exit 1 when it does not stop."""
    grace_seconds = timeout if timeout is not None else candidate.cfg.stop_grace_seconds
    if not build_stop.stop_run(candidate.run_dir, candidate.cfg, force=force, grace_seconds=grace_seconds):
        raise typer.Exit(code=1)


def _stop_build_dir(cfg: BuildConfig, *, force: bool, timeout: float | None) -> None:
    """Stop whatever runs in the build directory of ``cfg``; exit 1 when nothing was stopped."""
    grace_seconds = timeout if timeout is not None else cfg.stop_grace_seconds
    if not build_stop.stop_build(cfg.bsp_root, cfg, force=force, grace_seconds=grace_seconds):
        raise typer.Exit(code=1)


def _refuse_local_selectors(kas_yaml: Path | None, workspace: Path | None, manifest: str | None) -> None:
    """Exit 2 when an argument that names a local path is combined with ``--on``."""
    for given, label in (
        (kas_yaml, "the positional kas YAML"),
        (workspace, "-w/--workspace"),
        (manifest, "-f/--manifest"),
    ):
        if given is not None:
            print(f"bakar stop: {label} names a local path and cannot be combined with --on", file=sys.stderr)
            raise typer.Exit(code=2)


def _stop_on_host(on: str, *, run_id: str | None, all_units: bool, force: bool, timeout: float | None) -> None:
    """Stop the detached build, or with ``all_units`` every one, dispatched to ``on``."""
    if run_id is not None and all_units:
        print("bakar stop: --run stops one build and --all stops every one; choose one of them", file=sys.stderr)
        raise typer.Exit(code=2)
    grace = timeout if timeout is not None else _REMOTE_STOP_GRACE_SECONDS
    if not dispatch_stop.stop_remote_dispatch(
        on, force=force, grace_seconds=grace, stop_all=all_units, selector=run_id, confirm=_confirm_remote
    ):
        raise typer.Exit(code=1)


def _pick_live_build(live: list[run_discovery.RunCandidate], where: str) -> run_discovery.RunCandidate:
    """List two or more live builds and return the one picked at a terminal.

    Without a TTY nobody can pick, so the listing ends in a refusal (exit 1).
    """
    now = time.time()
    rows = [_run_row(candidate, now) for candidate in live]
    console.print(f"[yellow]{len(live)} live builds are running {where}[/]:")
    if not _is_tty():
        for row in rows:
            console.print(f"  {row}")
        console.print("refusing to stop more than one - pick one:  bakar stop --run <id>")
        raise typer.Exit(code=1)
    for i, row in enumerate(rows, start=1):
        console.print(f"  [{i}] {row}")
    choice = typer.prompt("Stop which build", type=int)
    if choice < 1 or choice > len(live):
        console.print(f"[red]{choice} is not a valid choice[/].")
        raise typer.Exit(code=1)
    return live[choice - 1]


def _stop_host_wide_run(run_id: str, *, force: bool, timeout: float | None) -> None:
    """Stop the run named by ``--run`` when no workspace is known.

    Searches every live host-mode build on this host rather than exiting with
    "Not inside a BSP workspace" for an operator who has simply lost track of
    which directory they are in.
    """
    candidates, skipped = _host_wide_candidates(run_id)
    stopped = _stop_matched_run(
        run_id,
        candidates=candidates,
        live_run_dirs={c.run_dir for c in candidates},
        skipped=skipped,
        scope_desc="among live builds on this host",
        confirm=(None if force else _confirm_host_wide),
        force=force,
        timeout=timeout,
    )
    if not stopped:
        raise typer.Exit(code=1)


def _stop_host_wide_unnamed(*, force: bool, timeout: float | None) -> None:
    """Stop a live build on this host when neither a workspace nor ``--run`` was given.

    Mirrors :func:`_stop_live_in_workspace` but host-wide. Warnings for skipped
    (peer-held / unconfirmable) roots print unconditionally, before branching
    on candidate count.

    Unlike the workspace-scoped sole-live-build path (which stops with no
    prompt), a build found host-wide is not guaranteed to belong to the
    invoking operator - always confirm, regardless of ``--force``. There is no
    explicit ``--run`` id on this path for the operator to have already
    committed to.
    """
    candidates, skipped = _host_wide_candidates()
    for skipped_root in skipped:
        _print_skipped_root(skipped_root)
    if not candidates:
        console.print("no running build found")
        raise typer.Exit(code=1)
    sole = len(candidates) == 1
    chosen = candidates[0] if sole else _pick_live_build(candidates, "on this host")
    if not _confirm_host_wide(chosen):
        console.print(f"[red]not stopping {escape(chosen.run_dir.name)}[/].")
        if sole:
            console.print(f"  bakar stop --run {escape(chosen.run_dir.name)}")
        raise typer.Exit(code=1)
    _stop_candidate(chosen, force=force, timeout=timeout)


def _stop_scoped_run(run_id: str, scope: Path, scope_desc: str, *, force: bool, timeout: float | None) -> None:
    """Stop the run named by ``--run`` inside ``scope``, a workspace or one runs dir."""
    scan = run_discovery.enumerate_workspace_runs(scope, user_config=_state._USER_CONFIG)
    # A single membership check against the live runs in
    # _stop_matched_run answers whether the target is running.
    live = run_discovery.live_workspace_runs(scope, user_config=_state._USER_CONFIG)
    survivors, _held = _survivors(scan.candidates, live, run_id)
    stopped = _stop_matched_run(
        run_id,
        candidates=scan.candidates,
        live_run_dirs={c.run_dir for c in [*live, *survivors]},
        skipped=scan.skipped,
        scope_desc=scope_desc,
        force=force,
        timeout=timeout,
    )
    if not stopped:
        raise typer.Exit(code=1)


def _stop_live_in_workspace(ws: Path, *, force: bool, timeout: float | None) -> set[Path] | None:
    """Stop the live build of ``ws`` when neither ``--run`` nor a kas file was given.

    Discovers what is actually live across every family root. Exactly one live
    build is stopped directly - no listing, no prompt, matching what an
    operator expects from a bare `bakar stop`. Two or more is ambiguous (which
    one?): an interactive terminal gets a numbered pick, everything else gets a
    refuse-and-list, mirroring `stop_remote_dispatch`'s multi-unit refusal
    shape. A survivor of an earlier stop counts as a live build here.

    Returns None once a build was stopped. With zero live builds it returns the
    held runs dirs of :func:`_survivors`, which the caller must leave alone
    when it falls back to the single-root `stop_build` call, including that
    call's own stale-lock-cleanup path and messaging.
    """
    scan = run_discovery.enumerate_workspace_runs(ws, user_config=_state._USER_CONFIG)
    # A root the NFS lock-ownership gate refuses is excluded from `live`
    # entirely, so surface it explicitly here - otherwise a peer-held root
    # hiding a real build is indistinguishable from a root with genuinely
    # nothing running, in every branch below (zero, one, or two-or-more live).
    for skipped_root in scan.skipped:
        _print_skipped_root(skipped_root)
    live = run_discovery.live_workspace_runs(ws, user_config=_state._USER_CONFIG)
    survivors, held = _survivors(scan.candidates, live)
    live = [*live, *survivors]
    if not live:
        return held
    if len(live) == 1:
        _stop_candidate(live[0], force=force, timeout=timeout)
        return None
    # Translate the pick to a run id and dispatch through the exact same code
    # path the non-interactive `--run` flag uses - there is no separate
    # stopping logic for the interactive case.
    stopped = _stop_matched_run(
        _pick_live_build(live, "in this workspace").run_dir.name,
        candidates=scan.candidates,
        live_run_dirs={c.run_dir for c in live},
        skipped=scan.skipped,
        force=force,
        timeout=timeout,
    )
    if not stopped:
        raise typer.Exit(code=1)
    return None


@app.command("stop")
def stop(
    kas_yaml: Annotated[
        Path | None,
        typer.Argument(
            exists=False,
            help=(
                "Optional kas YAML, including the colon-joined overlay form "
                "accepted by `bakar build`. Pass the same spec that started the build."
            ),
        ),
    ] = None,
    workspace: WorkspaceOption = None,
    manifest: Annotated[
        str | None,
        typer.Option("--manifest", "-f", help="Manifest filename used to resolve the BSP family"),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Skip the SIGINT grace period and escalate straight to SIGTERM"),
    ] = False,
    timeout: Annotated[
        float | None,
        typer.Option(
            "--timeout",
            help=(
                "Auto-escalate to SIGTERM->SIGKILL after this many seconds of graceful "
                "waiting instead of waiting unbounded for a Ctrl-C. Overrides "
                "build.stop_grace_seconds; 0 forces the unbounded wait."
            ),
        ),
    ] = None,
    on: Annotated[
        str | None,
        typer.Option(
            "--on",
            help=(
                "Stop the detached build dispatched to this host with `bakar build --on <host>`. "
                "Name one with --run, or add --all to stop every one. Without either, a lone build "
                "is confirmed on a terminal and refused elsewhere. Takes no kas YAML, -f or -w."
            ),
        ),
    ] = None,
    all_units: Annotated[
        bool,
        typer.Option(
            "--all",
            help=(
                "Only with --on: stop every detached build on the host instead of refusing "
                "when more than one is running. On a shared builder the others are "
                "someone else's build."
            ),
        ),
    ] = False,
    run_id: Annotated[
        str | None,
        typer.Option(
            "--run",
            help=(
                "Stop the run whose run directory name exactly matches this id, "
                "resolved against every family root in the workspace, or against the "
                "build directory of the kas YAML when one is given. Useful when more than "
                "one build is live in the same workspace at once. With --on, a run id "
                "or the unit name `bakar build --on <host> --detach` prints, resolved on that host."
            ),
        ),
    ] = None,
) -> None:
    """Gracefully stop the running build for this workspace's BSP.

    Pass a positional kas YAML for BYO builds (`bakar stop my.yml`), or the
    same colon-joined spec that started the build
    (`bakar stop machine.yml:feature.yml`). Only the build directory of that
    file is then looked at, also with `--run`.

    Runs live under `<bsp_root>/<build_dir_name>/runs/`, and `bsp_root`
    depends on the family the head YAML resolves to - for a meta-avocado build
    that is `workspace/build-<yaml-stem>`, NOT the YAML's own parent, since
    those YAMLs live inside the `meta-avocado/` source tree. Passing the
    generated `build-<machine>/avocado-bakar.yml` instead of the source YAML
    resolves a different family and therefore a different (empty) runs dir.
    """
    # A remote build runs under a transient unit on the other host and outlives
    # the terminal that dispatched it, so nothing local identifies it: no run
    # dir, no PID file, no workspace to resolve. Short-circuit before any of that
    # is looked up - this is routinely typed from wherever the user happens to
    # be, having lost the dispatching terminal.
    if all_units and on is None:
        print("bakar stop: --all stops every build dispatched to a host and needs --on", file=sys.stderr)
        raise typer.Exit(code=2)
    if on is not None:
        _refuse_local_selectors(kas_yaml, workspace, manifest)
        _stop_on_host(on, run_id=run_id, all_units=all_units, force=force, timeout=timeout)
        return

    # Split the colon-joined overlay form before dispatching, exactly as `build`
    # does. Stopping a build is done by re-typing the spec that started it, and
    # that spec is routinely `machine.yml:feature-a.yml:feature-b.yml`. Unsplit,
    # the whole string reaches _dispatch_from_yaml as one Path, fails is_file()
    # and exits 2 with "kas YAML not found" - so a build launched with overlays
    # had no supported way to be stopped. Extras are discarded: only the head
    # YAML determines the family and therefore where the run dir lives.
    kas_yaml, _extra_overlays = split_kas_yaml_arg(kas_yaml)
    family, _bsp, kas_yaml, manifest = _normalize_dispatch(kas_yaml, manifest)

    # Checked ahead of `_resolve_workspace` because that call itself exits 2 on
    # exactly this condition - it must never run on this branch.
    if _host_wide_fallback_applies(workspace, kas_yaml):
        if run_id is not None:
            _stop_host_wide_run(run_id, force=force, timeout=timeout)
        else:
            _stop_host_wide_unnamed(force=force, timeout=timeout)
        return

    ws = _resolve_workspace(workspace, kas_yaml=kas_yaml, family=family, strict_routing=False)

    if run_id is not None:
        scope, scope_desc = ws, "in this workspace"
        if kas_yaml is not None and (named := _named_kas_config(ws, family, kas_yaml, manifest)) is not None:
            scope = named.runs_dir.absolute()
            scope_desc = f"in the build directory of {escape(kas_yaml.name)}"
        _stop_scoped_run(run_id, scope, scope_desc, force=force, timeout=timeout)
        return

    if kas_yaml is not None:
        # A named kas file picks its build directory, whatever else is live.
        cfg = _named_kas_config(ws, family, kas_yaml, manifest)
        if cfg is None:
            console.print("name the run to stop:  bakar stop --run <id>", highlight=False)
            raise typer.Exit(code=1)
        runs = cfg.runs_dir.iterdir() if cfg.runs_dir.is_dir() else ()
        holder = lock_marker.other_marker_holder(lock_gate.lock_marker_path(cfg))
        states = (launch_record.is_build_running(d) for d in runs)
        # The group alone is not the build: its leader must still be the recorded one.
        if holder is not None and not any(alive and leader_ok for alive, _pgid, leader_ok in states):
            console.print(
                f"[yellow]not stopping[/]: another bakar command (pid {holder}) uses {neutralize(cfg.runs_dir.parent)}",
                soft_wrap=True,
                highlight=False,
            )
            raise typer.Exit(code=1)
        _stop_build_dir(cfg, force=force, timeout=timeout)
        return

    held = _stop_live_in_workspace(ws, force=force, timeout=timeout)
    if held is None:
        return
    cfg = _resolve_stop_config(ws, family, kas_yaml, manifest)
    if cfg.runs_dir in held:
        # stop_build would pick the survivor that _survivors just left alone.
        raise typer.Exit(code=1)
    _stop_build_dir(cfg, force=force, timeout=timeout)
