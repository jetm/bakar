"""bakar ps subcommand - host-wide listing of the live bakar builds.

Unlike every other bakar command, ``ps`` performs no workspace resolution of
any kind: it never looks up a workspace or resolves a
:class:`~bakar.config.BuildConfig` from the current directory, so it runs
correctly from anywhere on the host, including outside any bakar workspace.

Aggregates group 13's host-wide discovery from :mod:`bakar.run_discovery`:

- host-mode builds, found by a ``/proc`` walk for bitbake cooker argv markers
  (``_discover_host_cookers``) and correlated to their live run directories
  (``correlate_host_discoveries``);
- detached or dispatched builds whose unit is active but has not started
  bitbake yet (``detach_records.active_units``), as ``unit`` rows with unknown
  family and machine, skipped when their run id is already a row.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape

import bakar.commands._app as _state
from bakar import detach_records, observability, proc_tree, run_discovery
from bakar.commands._app import app, console
from bakar.commands._helpers import _run_started_epoch
from bakar.fmt import fmt_duration

_UNKNOWN = "unknown"


@dataclass(frozen=True)
class _Row:
    """One rendered ``bakar ps`` row."""

    run_id: str
    mode: str
    family: str
    machine: str
    elapsed_seconds: float


def _elapsed_seconds(run_dir: Path | None, now: float) -> float:
    """Elapsed seconds since ``run_dir`` started, or ``0`` when unknown.

    Wraps :func:`bakar.commands._helpers._run_started_epoch`, which returns
    ``None`` when the run-dir name does not parse (or ``run_dir`` is
    unavailable, e.g. a row whose run directory could not be resolved).
    The conversion of that absent value to the literal ``0`` happens HERE,
    in this command's own row-building code, not inside the shared helper.
    """
    if run_dir is None:
        return 0
    started = _run_started_epoch(run_dir)
    if started is None:
        return 0
    return max(0.0, now - started)


def _recorded_identity(run_dir: Path | None, family: str, machine: str) -> tuple[str, str]:
    """Return the ``(family, machine)`` to report for a run.

    Prefers the run's own ``build_config`` record; a ``run_dir`` of None skips
    the lookup. A machine of the placeholder ``generic`` is reported as
    ``unknown`` whichever source it came from.
    """
    if run_dir is not None:
        try:
            record = observability.last_build_config(run_dir)
        except OSError:
            record = None
        if record is not None:
            rec_family, rec_machine = record.get("family"), record.get("machine")
            if isinstance(rec_family, str) and rec_family:
                family = rec_family
            if isinstance(rec_machine, str) and rec_machine:
                machine = rec_machine
    return family, _UNKNOWN if machine == "generic" else machine


def _collect_rows() -> list[_Row]:
    """Aggregate group 13's deduplicated host-wide discovery into display rows.

    Performs no workspace resolution: every discovery call here is host-wide
    (a ``/proc`` walk), so this runs correctly from any directory.
    """
    now = time.time()

    discovered = proc_tree._discover_host_cookers()
    host_candidates = run_discovery.correlate_host_discoveries(discovered, user_config=_state._USER_CONFIG)

    rows: list[_Row] = []
    for host_candidate in host_candidates:
        family, machine = _recorded_identity(
            host_candidate.run_dir, host_candidate.root.family, host_candidate.cfg.machine
        )
        rows.append(
            _Row(
                run_id=host_candidate.run_dir.name,
                mode="host",
                family=family,
                machine=machine,
                elapsed_seconds=_elapsed_seconds(host_candidate.run_dir, now),
            )
        )
    seen = {row.run_id for row in rows}
    for unit in detach_records.active_units():
        latest = next(
            (rec for rec in reversed(detach_records.read_registrations(unit)) if isinstance(rec.get("run_id"), str)),
            None,
        )
        run_id = latest["run_id"] if latest is not None else unit
        if run_id in seen:
            continue
        seen.add(run_id)
        run_dir = latest.get("run_dir") if latest is not None else None
        rows.append(
            _Row(
                run_id=run_id,
                mode="unit",
                family=_UNKNOWN,
                machine=_UNKNOWN,
                elapsed_seconds=_elapsed_seconds(Path(run_dir) if isinstance(run_dir, str) else None, now),
            )
        )
    return rows


@app.command("ps")
def ps(
    json_out: Annotated[
        bool,
        typer.Option("--json", help="Emit a JSON array to stdout instead of plain text."),
    ] = False,
    on: Annotated[
        str | None,
        typer.Option("--on", help="List the builds on this host over ssh instead of locally."),
    ] = None,
) -> None:
    """List the live bakar builds on this host.

    Directory-independent: performs no workspace resolution and runs
    correctly from anywhere, including outside any bakar workspace. Combines
    host-mode builds (``host``, discovered by scanning ``/proc`` for bitbake
    cookers) and ``unit`` rows: a detached or dispatched build whose
    unit is active but has not started bitbake yet, with unknown family and
    machine. A foreground local build still in doctor or sync is not listed.
    One row per listed build - run id, mode, family, and machine. With
    ``--json`` each row is emitted as an object with exactly five fields
    (``run_id``, ``mode``, ``family``, ``machine``, ``elapsed_seconds`` as a
    JSON integer); an empty result emits ``[]``. ``--on HOST`` runs ``bakar
    ps`` on that host over ssh and mirrors its output and exit status.
    """
    if on is not None:
        from bakar.commands.status import REMOTE_STATUS_TIMEOUT, run_on_host

        raise typer.Exit(
            code=run_on_host(
                on,
                "ps",
                ["--json"] if json_out else [],
                None,
                capture_timeout=REMOTE_STATUS_TIMEOUT,
                transport_exit=2,
            )
        )
    rows = _collect_rows()
    if json_out:
        print(
            json.dumps(
                [
                    {
                        "run_id": row.run_id,
                        "mode": row.mode,
                        "family": row.family,
                        "machine": row.machine,
                        "elapsed_seconds": int(row.elapsed_seconds),
                    }
                    for row in rows
                ]
            )
        )
        return
    if not rows:
        console.print("no bakar builds running")
        return
    for row in rows:
        console.print(
            f"{escape(row.run_id)}  mode={row.mode}  family={escape(row.family)}  "
            f"machine={escape(row.machine)}  elapsed={fmt_duration(row.elapsed_seconds)}"
        )
