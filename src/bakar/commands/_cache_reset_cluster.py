"""The sccache-dist cluster side of ``bakar clean-cache --full``: ask the nodes, verify the servers.

``_cache_reset`` imports this module, so nothing here may import it back.
"""

from __future__ import annotations

import shutil
import time
from typing import TYPE_CHECKING

import typer

from bakar.commands import _cache_reset_guards
from bakar.commands._app import console
from bakar.fmt import neutralize
from bakar.sccache_cluster import _resolve_secondaries, build_probe_script, parse_build_probe
from bakar.ssh_host import require_ssh_host

if TYPE_CHECKING:
    from collections.abc import Callable

# Post-reset distribution verification: servers re-register with the scheduler a
# few seconds after ``systemctl restart``, so poll rather than probe once.
_DIST_VERIFY_RETRIES = 15
_DIST_VERIFY_INTERVAL = 2.0  # seconds between dist-status polls

# Seconds for a node's answer: its ssh may wait for a typed password, and a loaded /proc scans slowly.
_NODE_ANSWER_TIMEOUT = 300


def _verify_distribution() -> None:
    """Confirm sccache-dist has a ready server after the reset, or warn.

    A cold reset restarts the server; verifying the scheduler sees it again
    before returning stops the command from reporting success while the cluster
    is still down. Non-fatal: re-registration can lag the poll window, so a
    failure is surfaced as a warning rather than a non-zero exit.
    """
    if shutil.which("sccache") is None:
        _cache_reset_guards._log("sccache not on PATH; skipping distribution verification")
        return
    from bakar.probes import probe_cluster

    _cache_reset_guards._log("verifying sccache-dist distribution is back ...")
    for attempt in range(_DIST_VERIFY_RETRIES):
        report = probe_cluster()
        if report.disabled:
            _cache_reset_guards._log("sccache distribution is disabled; skipped distribution verification")
            return
        cap = report.capacity
        if report.reachable and cap is not None and cap.num_servers >= 1:
            _cache_reset_guards._log(f"distribution OK: {cap.num_servers} server(s), {cap.num_cpus} cpus")
            return
        if attempt < _DIST_VERIFY_RETRIES - 1:
            time.sleep(_DIST_VERIFY_INTERVAL)
    console.print(
        "[yellow]warning:[/] sccache-dist reported no ready server after the reset; "
        "distribution may be degraded - check `sccache --dist-status`."
    )


def _valid_nodes(nodes: list[str]) -> list[str]:
    """The *nodes* ssh can take as a destination; every other one is named and dropped."""
    valid: list[str] = []
    for node in nodes:
        try:
            valid.append(require_ssh_host(node, what="secondary node"))
        except ValueError as exc:
            _cache_reset_guards._log(f"{neutralize(exc)}; it will not be reset")
    return valid


def _ask_nodes(nodes: list[str]) -> list[str]:
    """Ask each node for a running bitbake build; return them when every one answered there is none.

    Exits 1, after asking all of them, when a build runs on any node or when one
    could not be asked or gave no clear answer: the reset of the shared sstate
    hurts a build there too.
    """
    from bakar.steps import dispatch_ssh

    valid = _valid_nodes(nodes)
    unanswered = [n for n in nodes if n not in valid]
    building: list[tuple[str, str]] = []
    script = build_probe_script()
    for node in valid:
        _cache_reset_guards._log(f"asking {neutralize(node)} for a running bitbake build ...")
        try:
            # The reset's own ssh may ask for a password, so this one may too.
            proc = dispatch_ssh._ssh_bash_capture(node, script, batch_mode=False, timeout=_NODE_ANSWER_TIMEOUT)
        except OSError as exc:
            why = str(exc)
        else:
            state, evidence = parse_build_probe(proc.stdout)
            # Counts even when ssh failed afterwards: the node did say that it builds.
            if state == "running":
                building.append((node, evidence))
                continue
            if proc.returncode == 0 and state == "idle":
                continue
            if proc.returncode == 0:
                why = "it gave no clear answer"
            else:
                detail = proc.stderr.strip().splitlines()
                why = f"ssh exit {proc.returncode}" + (f": {detail[-1]}" if detail else "")
        unanswered.append(node)
        console.print(
            f"[yellow]could not tell whether a build runs on {neutralize(node)}[/] ({neutralize(why)})",
            highlight=False,
            soft_wrap=True,
        )
    if building:
        for node, evidence in building:
            console.print(
                f"[red]Refusing --full: a bitbake build is running on {neutralize(node)}.[/]\n"
                f"[dim]{neutralize(evidence)}[/]",
                highlight=False,
            )
        console.print(
            "Nothing was removed. Stop the build there (`bakar stop`) and retry, or pass --force to override.",
            highlight=False,
        )
        raise typer.Exit(code=1)
    if unanswered:
        names = ", ".join(neutralize(n) for n in unanswered)
        console.print(
            f"[red]Refusing --full: no answer from secondary node(s) {names}[/]; nothing was removed. "
            "Make them reachable, or set SECONDARY_NODES to the nodes to reset (`none` for no node), "
            "or pass --force to reset without asking.",
            highlight=False,
            soft_wrap=True,
        )
        raise typer.Exit(code=1)
    return valid


def _listed_nodes() -> list[str]:
    """The secondary nodes to ask; exits 1 when they cannot be listed."""
    nodes = _resolve_secondaries()
    if nodes is None:
        console.print(
            "[red]Refusing --full: could not list the secondary build servers[/] "
            "(sccache --dist-status gave no server list); nothing was removed. Set SECONDARY_NODES to name them, "
            "or to `none` when there are none, or pass --force to reset without asking them.",
            highlight=False,
            soft_wrap=True,
        )
        raise typer.Exit(code=1)
    return nodes


def _check_for_builds(list_nodes: Callable[[], list[str]]) -> list[str]:
    """Refuse when a build runs here or a node does not answer that none runs; return the nodes.

    *list_nodes* is called only after this host passed, so a refusal here lists and asks nothing.
    """
    _cache_reset_guards._refuse_if_build_running_here()
    return _ask_nodes(list_nodes())
