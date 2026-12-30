"""Persist and summarize the artifacts of a finished kas run.

Split out of :mod:`bakar.steps.kas_build`, which imports this module, so nothing
here may import ``kas_build``. ``kas_build`` reads these names through the module
object (``kas_artifacts.persist_run_artifacts``), so a test patches them here.
"""

from __future__ import annotations

import json
import shutil
import socket
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from bakar import native_ledger, native_provenance
from bakar.buildtools import resolve_oe_core_release_key
from bakar.fmt import neutralize
from bakar.observability import run_id_epoch

if TYPE_CHECKING:
    from pathlib import Path

    from bakar.config import BuildConfig
    from bakar.observability import RunLogger


def _find_oe_eventlog(cfg: BuildConfig, log: RunLogger) -> Path | None:
    """Return the bitbake event log from OE-core's default location, or None.

    OE-core's bitbake.conf sets:
        BB_DEFAULT_EVENTLOG ?= "${LOG_DIR}/eventlog/${DATETIME}.json"
    The tuning overlays declare ``BB_DEFAULT_EVENTLOG: null`` in their kas
    ``env:`` section, which makes kas whitelist the var in
    BB_ENV_PASSTHROUGH_ADDITIONS so the environment injection reaches
    bitbake's data store and the log lands at the run-dir path the live
    tailer follows. When that chain is broken (a build without the bakar
    overlay, or an older generated YAML), bitbake falls back to the ?=
    default and writes to
    ``bsp_root/build/tmp/log/eventlog/YYYYMMDDHHMMSS.json`` instead.

    Returns the newest JSON file in that directory whose mtime is at or after
    the build start time (derived from log.run_id, which is generated at
    RunLogger construction time before any subprocess is launched). Falls back
    to run_dir.stat().st_mtime - 60 when the run_id cannot be parsed.

    Using run_id rather than run_dir.stat().st_mtime avoids a race where the
    run dir's mtime is updated by the final events.jsonl write *after* bitbake
    finishes writing its event log, making the log appear older than the
    watermark.

    run_id is ``YYYYMMDD-HHMMSS-<pid>`` (the pid suffix disambiguates two
    builds started in the same second - see RunLogger.run_id), so only the
    leading 15-char timestamp is parsed; the pid carries no timing information.
    """
    eventlog_dir = cfg.resolved_tmpdir / "log" / "eventlog"
    if not eventlog_dir.is_dir():
        return None
    watermark = run_id_epoch(log.run_id)
    if watermark is None:
        watermark = log.run_dir.stat().st_mtime - 60
    entries: list[tuple[float, Path]] = []
    for p in eventlog_dir.glob("*.json"):
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        if mtime >= watermark:
            entries.append((mtime, p))
    if not entries:
        return None
    return max(entries)[1]


def copy_oe_eventlog_to_run_dir(cfg: BuildConfig, log: RunLogger) -> bool:
    """Copy the OE-core event log to the run dir when our expected path is absent.

    Returns True when a file was copied, False otherwise.  Callers should call
    this before ``log.persist_bitbake_events()`` so the normalizer finds the file
    at the expected path.
    """
    if log.eventlog_path.is_file():
        return False
    oe_log = _find_oe_eventlog(cfg, log)
    if oe_log is None:
        return False
    shutil.copy2(oe_log, log.eventlog_path)
    return True


@dataclass(frozen=True)
class NativeRunSummary:
    """Native/cross task counts of one finished run, read from its bitbake-events artifact."""

    executed: int
    restored: int


def _load_events_artifact(log: RunLogger) -> dict[str, Any] | None:
    """Return the run's normalized bitbake-events artifact, or None when absent or unreadable."""
    try:
        artifact = json.loads(log.bitbake_events_path.read_text())
    except OSError, ValueError:
        return None
    return artifact if isinstance(artifact, dict) else None


def _capture_native_ledger(cfg: BuildConfig, log: RunLogger, artifact: dict[str, Any], sstate_dir: Path) -> None:
    """Copy the run's executed native signatures into the ledger; a failure is one console line."""
    try:
        result = native_ledger.capture_run(
            artifact,
            roots=native_ledger.stamp_roots(cfg.resolved_tmpdir, cfg.bsp_root / cfg.build_dir_name),
            sstate_dir=sstate_dir,
            run_dir=log.run_dir,
        )
        if result.failed or result.invalid or result.manifest_failed:
            log.warn(
                "native signature ledger could not be written: "
                f"{result.failed} failed, {result.invalid} invalid, {result.missing} missing"
                f"{', run manifest not written' if result.manifest_failed else ''}"
            )
    except Exception as exc:  # noqa: BLE001 - best-effort capture must never fail a completed build
        log.warn(f"native signature ledger could not be written: {neutralize(exc)}")


def _write_native_record(cfg: BuildConfig, log: RunLogger, artifact: dict[str, Any], sstate_dir: Path) -> None:
    """Publish the revision-set record for this run; a failure is one console line."""
    try:
        build = artifact.get("build")
        outcome = build.get("outcome") if isinstance(build, dict) else None
        snapshot = native_provenance.snapshot_repos(cfg.workspace, cfg.bsp_root, probe_timeout=10.0)
        written = native_provenance.write_record(
            native_provenance.RecordLocation(
                sstate_dir=sstate_dir, release_key=resolve_oe_core_release_key(cfg.workspace)
            ),
            snapshot,
            sighting=native_provenance.Sighting(
                node=socket.gethostname(), run_id=log.run_id, outcome=str(outcome), now=datetime.now(UTC)
            ),
        )
    except Exception as exc:  # noqa: BLE001 - best-effort capture must never fail a completed build
        log.warn(f"native revision record could not be written: {neutralize(exc)}")
        return
    # write_record returns None both when no repository is readable (nothing to
    # record, so nothing to warn about) and when the write failed; only the
    # second is actionable.
    if written is None and any(not repo.unreadable for repo in snapshot.repos):
        log.warn(f"native revision record could not be written: cannot write under {neutralize(sstate_dir)}")


def persist_run_artifacts(
    cfg: BuildConfig, log: RunLogger, *, timings_path: Path | None = None, exit_status: int = 0
) -> NativeRunSummary | None:
    """Copy and normalize a completed run's artifacts, tolerating any failure.

    Wraps ``copy_oe_eventlog_to_run_dir``, ``log.persist_bitbake_events()``, and
    (when ``timings_path`` is given) ``log.persist_task_timings(timings_path)``
    in one best-effort block. A completed command must not crash on persist
    failure, so any exception is caught and reported as a warning rather than
    propagated. ``exit_status`` is the run's exit status; a nonzero one keeps
    the persisted outcome, and the revision record, from reading as success.

    Then, from the persisted artifact, captures the native signature ledger and
    the revision record (only when an effective sstate directory is set) and
    returns the native/cross task counts. Returns None only when no artifact
    was available; the counts do not depend on sstate.
    """
    try:
        copy_oe_eventlog_to_run_dir(cfg, log)
        log.persist_bitbake_events(exit_status=exit_status)
        if timings_path is not None:
            log.persist_task_timings(timings_path)
    except Exception as exc:  # noqa: BLE001 - defense-in-depth; a completed command must not crash on persist failure
        log.warn(f"failed to persist run artifacts: {neutralize(exc)}")
        return None
    artifact = _load_events_artifact(log)
    if artifact is None:
        return None
    try:
        sstate_dir = native_ledger.effective_sstate_dir(cfg.sstate_dir)
    except Exception as exc:  # noqa: BLE001 - an unresolvable sstate path must not fail a completed build
        log.warn(f"native capture skipped, sstate directory unresolved: {neutralize(exc)}")
        sstate_dir = None
    if sstate_dir is not None:
        _capture_native_ledger(cfg, log, artifact, sstate_dir)
        _write_native_record(cfg, log, artifact, sstate_dir)
    try:
        return NativeRunSummary(
            executed=len(native_ledger.executed_native_tasks(artifact)),
            restored=native_ledger.restored_native_count(artifact),
        )
    except Exception:  # noqa: BLE001 - a malformed artifact must not fail a completed build
        return None
