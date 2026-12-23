"""Structured logging and run-state tracking.

Each `bakar build` invocation creates a run directory under build/runs/<ts>/
containing:

    events.jsonl    one JSON object per step_start/step_ok/step_fail/step_skip (machine-readable)
    console.log     the same content in human-readable lines
    env.txt         snapshot of BAKAR_*, KAS_*, NPROC, DL_DIR, SSTATE_DIR at start
    kas.log         stdout+stderr from the kas build

This layout lets `bakar triage` post-mortem a failure without re-running
the build: it grep's events.jsonl for the failing step and surfaces the
matching kas.log excerpt plus the bitbake recipe log that triggered it.
"""

from __future__ import annotations

import calendar
import json
import logging
import os
import time
import traceback
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rich.console import Console
from rich.logging import RichHandler
from rich.markup import escape

from bakar import detach_records, eventlog

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

# stderr for the same reason ``commands/_app.py`` uses it, and that module
# carries the full rationale: stdout is reserved for machine-readable payloads,
# so everything a human reads goes here. A RunLogger's output is diagnostics by
# definition, so it never belongs on stdout.
console = Console(stderr=True)

# Run ids start with a UTC timestamp so they share one clock with the remote
# dispatch fence (rendered with `date -u`) and no comparison shifts by the
# host's offset. The format is rendered as a fixed-width
# prefix, so readers slice RUN_ID_TS_LEN chars rather than strptime the whole
# name (the "-PID" suffix would not parse).
RUN_ID_TS_FORMAT = "%Y%m%d-%H%M%S"
RUN_ID_TS_LEN = 15


def run_id_epoch(name: str) -> float | None:
    """Epoch seconds of a run id or run directory name, or None if unparseable."""
    prefix = name[:RUN_ID_TS_LEN]
    # strptime accepts unpadded fields, so enforce the fixed width explicitly.
    if (
        len(prefix) != RUN_ID_TS_LEN
        or not (prefix[:8] + prefix[9:]).isascii()
        or not (prefix[:8] + prefix[9:]).isdigit()
    ):
        return None
    try:
        return float(calendar.timegm(time.strptime(prefix, RUN_ID_TS_FORMAT)))
    except ValueError, OverflowError:
        return None


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _exit_code_for(exc: BaseException) -> int:
    """Map the exception that ended a run to the process exit code the front end returns.

    typer's ``Exit`` is click's ``Exit`` and carries ``exit_code``; read it with
    ``getattr`` so this module imports neither framework.
    """
    code = getattr(exc, "exit_code", None)
    # bool is an int subclass and json.dumps would store True as ``true``, which
    # the status reader rejects; normalise to a plain int.
    if isinstance(code, int):
        return int(code)
    if isinstance(exc, SystemExit):
        if exc.code is None:
            return 0
        return int(exc.code) if isinstance(exc.code, int) else 1
    if isinstance(exc, KeyboardInterrupt):
        return 130
    return 1


def _is_unexpected(exc: BaseException) -> bool:
    """True for an error whose type neither bakar nor its CLI framework defines.

    Such a message says little without the frames it came from. Exits and
    interrupts that are not ``Exception`` subclasses never count.
    """
    package = type(exc).__module__.partition(".")[0]
    return isinstance(exc, Exception) and package not in ("bakar", "click", "typer")


def _absolute_or_none(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        return str(Path(path).absolute())
    except OSError, TypeError, ValueError:
        return None


@dataclass
class RunLogger:
    """Writes both structured JSONL and a human log for one `bakar` run.

    Use as a context manager:

        with RunLogger(runs_dir) as log:
            log.step_start("repo_sync", machine=cfg.machine)
            ...
            log.step_ok("repo_sync", repos_count=24)
    """

    runs_dir: Path
    # The timestamp alone has 1-second resolution and no per-process component,
    # so two builds starting in the same wall-clock second on one host (two pool
    # slots, a fan-out preset) would generate the identical run_id - and since
    # this value also becomes the label every escalation path resolves a
    # build's processes by, a collision lets one build's timeout stop a
    # DIFFERENT live build. The pid suffix is unique per host for
    # the lifetime of both processes, which is exactly the window a collision
    # would need. Consumers that parse the leading timestamp back out (there is
    # no reader of the suffix) must slice the first 15 chars rather than
    # strptime the whole string - see commands/_helpers.py's
    # _run_started_epoch and steps/kas_build.py's _find_oe_eventlog.
    run_id: str = field(default_factory=lambda: f"{datetime.now(UTC):{RUN_ID_TS_FORMAT}}-{os.getpid()}")
    # Monotonic stamp at construction (start of the `bakar` run, before doctor),
    # so the build UI's global timer can count from the command invocation.
    start_monotonic: float = field(default_factory=time.monotonic)
    _events_fh: Any = None
    # Optional per-instance render console. When None, ``console`` falls back to the
    # shared module-level Console. Plain mode supplies a no-color one so all run output
    # (status lines, out-of-Live summary/hint lines, layer tables) is ANSI-free.
    render_console: Console | None = None
    # Recorded in ``run_end`` when the block ends without raising, so a caller that
    # returns a failure instead of raising still ends the run failed.
    exit_status: int = 0
    _logger: logging.Logger = field(init=False, repr=False)

    @property
    def run_dir(self) -> Path:
        return self.runs_dir / self.run_id

    @property
    def events_path(self) -> Path:
        return self.run_dir / "events.jsonl"

    @property
    def console_path(self) -> Path:
        return self.run_dir / "console.log"

    @property
    def kas_log_path(self) -> Path:
        return self.run_dir / "kas.log"

    @property
    def env_snapshot_path(self) -> Path:
        return self.run_dir / "env.txt"

    @property
    def eventlog_path(self) -> Path:
        return self.run_dir / "bitbake_eventlog.json"

    @property
    def bitbake_events_path(self) -> Path:
        return self.run_dir / "bitbake-events.json"

    @property
    def sccache_stats_path(self) -> Path:
        return self.run_dir / "sccache-stats.json"

    @property
    def ccache_stats_path(self) -> Path:
        return self.run_dir / "ccache-stats.json"

    @property
    def psi_samples_path(self) -> Path:
        return self.run_dir / "psi-samples.json"

    @property
    def disk_samples_path(self) -> Path:
        return self.run_dir / "disk-samples.json"

    @property
    def console(self) -> Console:
        """The Rich console the log handler writes to.

        A ``Live`` display should be created on this same console so its
        in-place renders coordinate with log output (clear, print above,
        re-render) instead of colliding on the same line.

        Returns the per-instance ``render_console`` when one was supplied (plain mode
        passes a no-color console), else the shared module-level console.
        """
        return self.render_console if self.render_console is not None else console

    def __enter__(self) -> RunLogger:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self._events_fh = self.events_path.open("w")
        self._logger = logging.getLogger(f"bakar.run.{self.run_id}")
        self._logger.setLevel(logging.DEBUG)
        self._logger.handlers.clear()
        rich_h = RichHandler(console=self.console, show_time=False, show_path=False, markup=True)
        rich_h.setLevel(logging.INFO)
        file_h = logging.FileHandler(self.console_path)
        file_h.setLevel(logging.DEBUG)
        file_h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        self._logger.addHandler(rich_h)
        self._logger.addHandler(file_h)
        self._snapshot_env()
        self._emit("run_start", run_id=self.run_id)
        try:
            registered = detach_records.register_current_run(self.run_id, self.run_dir, os.getpid())
        except Exception as exc:  # noqa: BLE001 - registration must never break a build
            self.warn(f"detach registration failed: {exc}")
        else:
            if not registered and detach_records.current_unit() is not None:
                self.warn("detach registration could not be written")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc is not None:
            code = _exit_code_for(exc)
            message = str(exc)
            self._emit("run_error", error=message, error_type=exc_type.__name__, exit_code=code)
            # An Exit or SystemExit raised with a code stringifies to that code,
            # so equal text is a deliberate exit, not a message.
            if code != 0:
                if _is_unexpected(exc):
                    self._console_error(exc_type.__name__, "".join(traceback.format_exception(exc)))
                elif message and message != str(code):
                    self._console_error(exc_type.__name__, f"{exc_type.__name__}: {message}\n")
        else:
            self._emit("run_end", exit_code=self.exit_status)
        if self._events_fh is not None:
            self._events_fh.close()
        for h in list(self._logger.handlers):
            h.close()
            self._logger.removeHandler(h)

    def _emit(self, event: str, **fields: Any) -> None:
        rec = {"ts": _utc_now_iso(), "event": event, **fields}
        # Best-effort: a write failure (ENOSPC, a closed fd) must not re-raise.
        # Every persist_* method reports failures via warn() -> _emit(), which
        # hits this same write - swallowing here keeps the documented "Never
        # raises" contract instead of re-raising through the error-reporting
        # path. Report the drop through the logger only, never back through
        # warn()/_emit().
        try:
            self._events_fh.write(json.dumps(rec, default=str) + "\n")
            self._events_fh.flush()
        except (OSError, ValueError) as exc:
            self._logger.warning(f"failed to write event {event!r}: {exc}")

    def _snapshot_env(self) -> None:
        keep_prefixes = ("BAKAR_", "KAS_", "BB_", "DL_", "SSTATE_", "NPROC", "MACHINE", "DISTRO")
        lines = [f"{k}={v}" for k, v in sorted(os.environ.items()) if k.startswith(keep_prefixes)]
        self.env_snapshot_path.write_text("\n".join(lines) + "\n")

    # Public API -----------------------------------------------------------

    def info(self, msg: str, **fields: Any) -> None:
        self._logger.info(msg)
        self._emit("info", message=msg, **fields)

    def warn(self, msg: str, **fields: Any) -> None:
        self._logger.warning(msg)
        self._emit("warn", message=msg, **fields)

    def error(self, msg: str, **fields: Any) -> None:
        self._logger.error(msg)
        self._emit("error", message=msg, **fields)

    def _console_header(self, step: str) -> None:
        """Append a timestamped phase-boundary header to console.log only.

        Writes directly to the file to avoid routing through the logging
        handlers, which would also emit to the Rich/stderr console.

        Best-effort like :meth:`_emit`: a full disk (ENOSPC) must not turn a
        step record into an exception, since post-build steps log after
        "build succeeded" and a raise there would change the exit code.
        """
        ts = _utc_now_iso()
        line = f"── [{ts}] {step} ──\n"
        try:
            with self.console_path.open("a") as fh:
                fh.write(line)
        except OSError as exc:
            self._logger.warning(f"failed to write console header for {step!r}: {exc}")

    def _console_error(self, error_type: str, text: str) -> None:
        """Append the error that ended the run to console.log only.

        Writes directly to the file like :meth:`_console_header`: the logger's
        handlers would repeat the text on the live console, where the
        foreground traceback already shows it. Best-effort for the same reason.
        """
        self._console_header("run_error")
        try:
            with self.console_path.open("a") as fh:
                fh.write(text)
        except (OSError, ValueError) as exc:
            # ValueError covers UnicodeEncodeError: a message carrying a
            # surrogate-escaped (non-UTF-8) path must not replace the real exception.
            self._logger.warning(f"failed to write console error for {error_type!r}: {exc}")

    def step_start(self, step: str, **fields: Any) -> None:
        self._console_header(step)
        self._logger.info(f"[cyan]→[/] {step}")
        self._emit("step_start", step=step, **fields)

    def step_ok(self, step: str, **fields: Any) -> None:
        self._console_header(step)
        self._logger.info(f"[green]✓[/] {step}")
        self._emit("step_ok", step=step, **fields)

    def step_skip(self, step: str, reason: str, **fields: Any) -> None:
        self._logger.info(f"[yellow]↷[/] {escape(step)} ({escape(reason)})")
        self._emit("step_skip", step=step, reason=reason, **fields)

    def step_fail(self, step: str, reason: str, **fields: Any) -> None:
        self._console_header(step)
        self._logger.error(f"[red]✗[/] {escape(step)}: {escape(reason)}")
        self._emit("step_fail", step=step, reason=reason, **fields)

    def build_paths(self, tmpdir: Path | None, sstate_dir: Path | None) -> None:
        """Record the build's TMPDIR and SSTATE_DIR as one ``build_paths`` event.

        ``bakar status --detail`` reads this back to measure free space on the
        filesystems the build actually writes. Never raises: the write goes
        through the best-effort :meth:`_emit`, and a path that cannot be made
        absolute (a deleted cwd) is recorded as null rather than raising.
        """
        self._emit("build_paths", tmpdir=_absolute_or_none(tmpdir), sstate_dir=_absolute_or_none(sstate_dir))

    def build_config(self, family: str, machine: str, mode: str, work_mount: Path | None) -> None:
        """Record the build's family, machine, mode and work mount as one ``build_config`` event.

        ``bakar ps`` and ``bakar triage`` read this back to name the build's
        machine and to map its ``/work`` paths. An empty or ``generic`` machine
        is recorded as ``unknown``. Never raises: the
        write goes through the best-effort :meth:`_emit`, and a path that cannot
        be made absolute is recorded as null.
        """
        self._emit(
            "build_config",
            family=family,
            machine="unknown" if machine in ("", "generic") else machine,
            mode=mode,
            work_mount=_absolute_or_none(work_mount),
        )

    def feed_ready(self, recipes: list[str] | tuple[str, ...], codename: str | None) -> None:
        """Record the recipes a feed-ready build was narrowed to as one ``feed_ready`` event.

        The host's describe step reads this back to refuse recipes the run did
        not build. Unlike :meth:`_emit` this raises ``OSError`` when the
        events file cannot be written: a lost record would make describe accept
        any recipe, so the build must stop instead.
        """
        rec = {"ts": _utc_now_iso(), "event": "feed_ready", "recipes": list(recipes), "codename": codename}
        if self._events_fh is None:
            raise OSError(f"cannot record feed_ready: {self.events_path} is not open")
        try:
            self._events_fh.write(json.dumps(rec) + "\n")
            self._events_fh.flush()
        except ValueError as exc:  # a closed file object
            raise OSError(f"cannot record feed_ready in {self.events_path}: {exc}") from exc

    def check_start(self, check: str) -> None:
        """Emit a ``check_start`` event only - no console output.

        Doctor checks are already presented in a summary table once they
        finish, so unlike :meth:`step_start` this writes only to the event
        log and skips both the console-log header and the Rich log line.
        """
        self._emit("check_start", check=check)

    def check_end(self, check: str, *, status: str, severity: str, seconds: float) -> None:
        """Emit a ``check_end`` event only - no console output.

        See :meth:`check_start`: the doctor table already prints the result,
        so this writes only to the event log.
        """
        self._emit("check_end", check=check, status=status, severity=severity, seconds=seconds)

    def persist_bitbake_events(self) -> None:
        """Normalize the raw bitbake event log into ``bitbake-events.json``.

        Best-effort: when the raw log is absent or empty, nothing is written
        and no event is emitted. Never raises.
        """
        raw = self.eventlog_path
        # Best-effort: a missing/rotated raw log, a decode/parse error in a
        # corrupt log, or a write failure must not crash an otherwise-completed
        # build at the persistence step. The is_file()/stat() preflight lives
        # inside the try so a TOCTOU race (the log removed or rotated between
        # the check and the stat) is a no-op rather than a crash.
        try:
            if not raw.is_file() or raw.stat().st_size == 0:
                return
            artifact = eventlog.normalize(raw)
            artifact["build"]["run_id"] = self.run_id
            self.bitbake_events_path.write_text(json.dumps(artifact, default=str))
        except (OSError, ValueError) as exc:
            self.warn(f"failed to persist bitbake-events.json: {exc}")
            return
        self.step_ok("bitbake_events", path=str(self.bitbake_events_path))

    def persist_sccache_stats(self, doc: dict[str, Any] | None) -> None:
        """Persist the build-end sccache daemon stats as ``sccache-stats.json``.

        Serializes the ``daemon_doc`` dict (carrying the per-language
        ``hits_by_lang``/``misses_by_lang`` breakdown and per-node
        distribution) so ``bakar report`` can present it post-build without a
        live daemon. Best-effort: a ``None`` doc (no running daemon) or a
        write failure is a no-op. Never raises.
        """
        if not doc:
            return
        try:
            self.sccache_stats_path.write_text(json.dumps(doc, default=str))
        except (OSError, ValueError) as exc:
            self.warn(f"failed to persist sccache-stats.json: {exc}")
            return
        self.step_ok("sccache_stats", path=str(self.sccache_stats_path))

    def persist_ccache_stats(self, doc: dict[str, Any] | None) -> None:
        """Persist the build-end ccache stats as ``ccache-stats.json``.

        Serializes the ``ccache_doc`` dict it is GIVEN verbatim (whatever keys
        the caller supplies, including a ``window`` key when present). Delta
        math and window synthesis live in the caller (``cache_delta``); this
        writer only serializes. Best-effort: a ``None``/empty doc or a write
        failure is a no-op. Never raises.
        """
        if not doc:
            return
        try:
            self.ccache_stats_path.write_text(json.dumps(doc, default=str))
        except (OSError, ValueError) as exc:
            self.warn(f"failed to persist ccache-stats.json: {exc}")
            return
        self.step_ok("ccache_stats", path=str(self.ccache_stats_path))

    def _persist_json_samples(self, samples: list[dict[str, Any]] | None, path: Path, step_name: str) -> None:
        """Write ``samples`` to ``path`` as JSON and announce ``step_name``.

        Shared by :meth:`persist_psi_samples` and :meth:`persist_disk_samples` -
        both write a plain list of host-side samples to a sibling file with the
        same empty/write-failure handling. Best-effort: an empty/``None`` list
        or a write failure is a no-op. Never raises.
        """
        if not samples:
            return
        try:
            path.write_text(json.dumps(samples, default=str))
        except (OSError, ValueError) as exc:
            self.warn(f"failed to persist {path.name}: {exc}")
            return
        self.step_ok(step_name, path=str(path))

    def persist_psi_samples(self, samples: list[dict[str, Any]] | None) -> None:
        """Persist host-side PSI samples collected during the build as ``psi-samples.json``.

        Each sample is a plain ``{"ts": <iso>, <dim>: <avg10 or None>, ...}`` dict
        taken at the same cadence the live ``_autocalibrate_psi`` sampler already
        polls ``/proc/pressure`` at. This is a sibling file, not part of the
        normalized ``bitbake-events.json`` artifact - PSI sampling is bakar's own
        host-side cadence, not a bitbake event, so it does not belong in the
        event-derived schema.
        """
        self._persist_json_samples(samples, self.psi_samples_path, "psi_samples")

    def persist_disk_samples(self, samples: list[dict[str, Any]] | None) -> None:
        """Persist host-side disk-usage samples collected during the build as ``disk-samples.json``.

        Each sample is a plain ``{"time": <epoch seconds>, "used_bytes": <int>}``
        dict taken at the same cadence the PSI sampler polls at (see
        ``persist_psi_samples``). This is a sibling file, not part of the
        normalized ``bitbake-events.json`` artifact - disk sampling is bakar's
        own host-side cadence, not a bitbake event. ``bakar.insights_disk``
        consumes this exact shape (``disk_report``'s ``disk_samples`` param)
        directly, taking the earliest and latest by ``time`` to compute growth.
        """
        self._persist_json_samples(samples, self.disk_samples_path, "disk_samples")

    def persist_task_timings(self, timings_path: Path | None = None) -> None:
        """Accumulate this run's task durations into the global baseline store.

        Best-effort: reads the normalized ``bitbake-events.json`` artifact
        written by :meth:`persist_bitbake_events` and folds its per-task
        durations into the shared timings file. The ``task_timings`` import is
        function-local to keep the dependency off the module import path and
        avoid any cycle. Never raises - a failure here must not break an
        otherwise-completed build.
        """
        from bakar import task_timings

        try:
            task_timings.update_from_events(
                self.bitbake_events_path,
                timings_path or task_timings.DEFAULT_TIMINGS_PATH,
            )
        except (OSError, ValueError) as exc:  # best-effort; must never break a build
            self.warn(f"failed to persist task timings: {exc}")


@dataclass
class RunEventStats:
    """Out-parameter recording how many ``events.jsonl`` lines failed to parse.

    The readers below skip an unparseable line so an interrupted build - whose
    log ends in a half-written record - still reads back from its intact
    prefix. The cost of skipping is that a wholly corrupt log looks exactly
    like an empty one. A caller that needs to tell those apart passes an
    instance here and reads ``skipped`` afterwards.
    """

    skipped: int = 0


def iter_run_events(
    events_path: Path,
    *,
    stats: RunEventStats | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield every parsed record in ``events.jsonl``, in file order.

    A line that is not a JSON object is skipped and reading continues with the
    remainder; pass ``stats`` to learn how many were dropped. A missing file
    yields nothing, which is not a skip - there were no lines to drop.
    """
    if not events_path.is_file():
        return
    # errors="replace" because a build killed mid-write can leave a partial
    # UTF-8 sequence at EOF; that must degrade to one unparseable line rather
    # than making the whole intact prefix unreadable.
    with events_path.open(encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                if stats is not None:
                    stats.skipped += 1
                continue
            if not isinstance(rec, dict):
                if stats is not None:
                    stats.skipped += 1
                continue
            yield rec


def last_run_event(
    events_path: Path,
    predicate: Callable[[dict[str, Any]], bool],
    *,
    stats: RunEventStats | None = None,
) -> dict[str, Any] | None:
    """Return the last record in ``events.jsonl`` satisfying ``predicate``.

    Shares :func:`iter_run_events`' skip policy, including ``stats``.
    """
    last: dict[str, Any] | None = None
    for rec in iter_run_events(events_path, stats=stats):
        if predicate(rec):
            last = rec
    return last


def _recorded_path(value: object) -> Path | None:
    if not isinstance(value, str) or not value:
        return None
    path = Path(value)
    return path if path.is_absolute() else None


def last_build_paths(run_dir: Path) -> tuple[Path | None, Path | None]:
    """Return ``(tmpdir, sstate_dir)`` from the run's last ``build_paths`` event.

    A value that is not a non-empty absolute path string reads back as None, and
    a missing ``events.jsonl`` or a run that never recorded the event gives
    ``(None, None)``.
    """
    rec = last_run_event(run_dir / "events.jsonl", lambda r: r.get("event") == "build_paths")
    if rec is None:
        return None, None
    return _recorded_path(rec.get("tmpdir")), _recorded_path(rec.get("sstate_dir"))


def last_build_config(run_dir: Path) -> dict[str, object] | None:
    """Return the run's last ``build_config`` event as a dict, or None.

    The dict carries ``family``, ``machine``, ``mode`` and ``work_mount``.
    ``work_mount`` is None unless it is a non-empty absolute path string. A
    missing ``events.jsonl`` or a run that never recorded the event gives None.
    """
    rec = last_run_event(run_dir / "events.jsonl", lambda r: r.get("event") == "build_config")
    if rec is None:
        return None
    return {
        "family": rec.get("family"),
        "machine": rec.get("machine"),
        "mode": rec.get("mode"),
        "work_mount": _recorded_path(rec.get("work_mount")),
    }


def last_feed_ready(run_dir: Path) -> dict[str, object] | None:
    """Return the run's last ``feed_ready`` event as a dict, or None.

    The dict carries ``recipes`` (a non-empty list of non-empty strings) and
    ``codename`` (None unless a string). A missing ``events.jsonl``, a run
    that never recorded the event, or a latest event whose ``recipes`` is
    malformed gives None.
    """
    rec = last_run_event(run_dir / "events.jsonl", lambda r: r.get("event") == "feed_ready")
    if rec is None:
        return None
    recipes = rec.get("recipes")
    if not isinstance(recipes, list) or not recipes or not all(isinstance(r, str) and r for r in recipes):
        return None
    codename = rec.get("codename")
    return {"recipes": list(recipes), "codename": codename if isinstance(codename, str) else None}


STOP_REQUEST_FILENAME = "stop-request.json"
STOP_REQUEST_BY = "bakar stop"
STOPPED_STEP = "stopped"
STOPPED_ERROR = "stopped by bakar stop"


def write_stop_request(run_dir: Path, *, force: bool = False) -> bool:
    """Record that ``bakar stop`` is about to signal this run's build.

    The record goes into its own file, never ``events.jsonl``, which only the
    running ``RunLogger`` appends to. The write is a temp file plus
    ``os.replace`` so a reader never sees a partial record. Returns False
    without raising when ``run_dir`` is not a directory or any OSError occurs.
    """
    if not run_dir.is_dir():
        return False
    record = {"requested_at": _utc_now_iso(), "by": STOP_REQUEST_BY, "force": force}
    tmp = run_dir / f".stop-request.{os.getpid()}.tmp"
    try:
        tmp.write_text(json.dumps(record) + "\n")
        os.replace(tmp, run_dir / STOP_REQUEST_FILENAME)
    except OSError:
        tmp.unlink(missing_ok=True)
        return False
    return True


def read_stop_request(run_dir: Path) -> dict | None:
    """Return the run's stop-request record, or None when absent or unusable."""
    try:
        data = json.loads((run_dir / STOP_REQUEST_FILENAME).read_text())
    except OSError, ValueError:
        return None
    return data if isinstance(data, dict) else None


def run_has_ended(run_dir: Path) -> bool:
    """True when the run's event log already holds a ``run_end`` or ``run_error`` event."""
    return last_run_event(run_dir / "events.jsonl", lambda r: r.get("event") in ("run_end", "run_error")) is not None


def terminal_exit_code(run_dir: Path) -> int | None:
    """The exit code of the run's last ``run_end`` or ``run_error`` event.

    None when there is no such event, or its ``exit_code`` is absent, not an integer or a boolean.
    """
    rec = last_run_event(run_dir / "events.jsonl", lambda r: r.get("event") in ("run_end", "run_error"))
    if rec is None:
        return None
    code = rec.get("exit_code")
    # bool is an int subclass; a boolean is not a recorded exit status.
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    return None


def _record_epoch(rec: dict[str, Any]) -> float | None:
    """Epoch seconds of a record's ISO-8601 ``ts``, or None when it does not parse."""
    ts = rec.get("ts")
    if not isinstance(ts, str):
        return None
    try:
        parsed = datetime.fromisoformat(ts)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def run_ended_at(run_dir: Path) -> float | None:
    """Epoch seconds of the run's last ``run_end`` or ``run_error`` record.

    None when the log holds no such record or that record's ``ts`` does not parse.
    """
    rec = last_run_event(run_dir / "events.jsonl", lambda r: r.get("event") in ("run_end", "run_error"))
    return None if rec is None else _record_epoch(rec)


def last_record_at(run_dir: Path) -> float | None:
    """Epoch seconds of the last record in ``events.jsonl`` whose ``ts`` parses."""
    last: float | None = None
    for rec in iter_run_events(run_dir / "events.jsonl"):
        epoch = _record_epoch(rec)
        if epoch is not None:
            last = epoch
    return last


def frontend_pid(run_id: str) -> int | None:
    """The front-end pid a run id embeds: the integer after its last hyphen."""
    tail = run_id.rsplit("-", 1)[-1]
    return int(tail) if tail.isdecimal() and "-" in run_id else None


def frontend_alive(run_dir: Path) -> bool:
    """True while the run's front-end process is alive and is a bakar process.

    The cmdline check guards against the pid having been reused by something
    unrelated after the front end died.
    """
    pid = frontend_pid(run_dir.name)
    if pid is None or pid <= 0:
        return False
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    return b"bakar" in cmdline


def step_fail_text(rec: dict) -> str | None:
    """Return the failure text of a ``step_fail`` record, preferring ``error``."""
    for key in ("error", "reason"):
        value = rec.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def run_error_failure(rec: dict) -> tuple[str, str | None] | None:
    """Return ``(error_type, error_text)`` of a ``run_error`` record, or None without a type."""
    error_type = rec.get("error_type")
    if not isinstance(error_type, str) or not error_type:
        return None
    text = rec.get("error")
    return error_type, text if isinstance(text, str) and text else None
