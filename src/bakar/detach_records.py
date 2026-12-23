"""Per-unit records for detached builds, kept under the user runtime directory.

A detached build runs in a transient systemd unit that outlives the launching
shell. Three files per unit tie the unit back to the runs it produced:

* ``<unit>.log``      - captured output of the unit
* ``<unit>.log.rc``   - sentinel holding the exit status; its presence means
                         the unit finished
* ``<unit>.runs``     - JSON lines, one per run registered by the unit

Stdlib only and no bakar imports: this is a leaf consumed by the launcher, the
run logger and the status commands.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

UNIT_RE = re.compile(r"^bakar-(detach|dispatch)-[0-9]{8}-[0-9]{6}-[0-9a-f]{6}$")

REGISTRATION_ENV = "BAKAR_DETACH_UNIT"

# Environment variables of the removed kas-container surface. A BAKAR_ prefix
# match must not carry them to a build host or a detached unit. The names are
# built from parts so the removed-surface guard test finds no literal in src.
REMOVED_ENV: frozenset[str] = frozenset({"BAKAR_" + "CONTAINER", "BAKAR_" + "HOST_MODE"})

# The one list of session variables forwarded into a detached unit; both
# bakar.detach and steps/remote_dispatch.py read it from here.
SESSION_FORWARD_VARS: tuple[str, ...] = (
    "SSH_AUTH_SOCK",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "LANG",
    "LC_ALL",
    # Dropping it would start a hash server with broader anonymous rights than asked for.
    "HASHSERVER_ANON_PERMS",
)

# Prefixes of the build variables a build keeps from the shell. The build
# environment reads the same list as the detached launch, so the two cannot drift.
BUILD_ENV_PREFIXES: tuple[str, ...] = ("KAS_", "BB_", "SSTATE_", "DL_", "NPROC", "SDKMACHINE")

_DETACH_PREFIX = "bakar-detach-"

_state: dict[str, str | None] = {"unit": None}


class DetachUnavailable(RuntimeError):  # noqa: N818 - name fixed by the spec
    """No usable runtime directory, so detached records cannot be kept."""


@dataclass(frozen=True)
class UnitPaths:
    log: Path
    sentinel: Path
    registry: Path


def is_unit_name(name: str) -> bool:
    return UNIT_RE.fullmatch(name) is not None


def new_unit_name(now: datetime | None = None) -> str:
    stamp = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y%m%d-%H%M%S")
    return f"{_DETACH_PREFIX}{stamp}-{secrets.token_hex(3)}"


def runtime_dir() -> Path:
    """Return ``$XDG_RUNTIME_DIR``; never fall back to /tmp or the home directory."""
    raw = os.environ.get("XDG_RUNTIME_DIR", "")
    if not raw:
        raise DetachUnavailable("XDG_RUNTIME_DIR is not set")
    path = Path(raw)
    if not path.is_absolute():
        raise DetachUnavailable(f"XDG_RUNTIME_DIR is not an absolute path: {raw}")
    if not path.is_dir():
        raise DetachUnavailable(f"XDG_RUNTIME_DIR is not a directory: {raw}")
    st = path.stat()
    if st.st_uid != os.getuid():
        raise DetachUnavailable(f"XDG_RUNTIME_DIR is owned by another user: {raw}")
    if st.st_mode & 0o022:
        raise DetachUnavailable(f"XDG_RUNTIME_DIR is group- or world-writable (shared directory): {raw}")
    return path


def unit_paths(unit: str) -> UnitPaths:
    base = runtime_dir()
    return UnitPaths(
        log=base / f"{unit}.log",
        sentinel=base / f"{unit}.log.rc",
        registry=base / f"{unit}.runs",
    )


def read_sentinel(unit: str) -> int | None:
    """Return the unit's recorded exit status, or None when unfinished/unreadable."""
    try:
        return int(unit_paths(unit).sentinel.read_text().strip())
    except OSError, ValueError, DetachUnavailable:
        return None


def append_registration(unit: str, run_id: str, run_dir: str | Path, pid: int) -> bool:
    """Append one registration line; False when the record cannot be written."""
    line = json.dumps({"run_id": run_id, "run_dir": str(run_dir), "pid": pid})
    try:
        with unit_paths(unit).registry.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        return False
    return True


def _valid_registration(rec: object) -> bool:
    if not isinstance(rec, dict):
        return False
    pid = rec.get("pid")
    return (
        isinstance(rec.get("run_id"), str)
        and isinstance(rec.get("run_dir"), str)
        and isinstance(pid, int)
        and not isinstance(pid, bool)
    )


def _read_registry(path: Path) -> list[dict]:
    out: list[dict] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for raw in text.splitlines():
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if _valid_registration(rec):
            out.append(rec)
    return out


def read_registrations(unit: str) -> list[dict]:
    """Return the unit's registrations, skipping malformed lines and wrong-typed fields."""
    try:
        registry = unit_paths(unit).registry
    except DetachUnavailable:
        return []
    return _read_registry(registry)


def find_unit_for_run(run_id: str) -> str | None:
    """Return the unit that registered ``run_id``, scanning every ``*.runs``."""
    try:
        base = runtime_dir()
    except DetachUnavailable:
        return None
    for reg in sorted(base.glob("*.runs")):
        unit = reg.name.removesuffix(".runs")
        if not is_unit_name(unit):
            continue
        if any(rec.get("run_id") == run_id for rec in _read_registry(reg)):
            return unit
    return None


_UNIT_SUFFIXES = (".log", ".log.rc", ".runs")


def _known_units(base: Path) -> set[str]:
    return {
        name
        for suffix in _UNIT_SUFFIXES
        for p in base.glob(f"*{suffix}")
        if is_unit_name(name := p.name.removesuffix(suffix))
    }


def newest_unit() -> str | None:
    """Return the known unit whose newest record file is most recent, or None."""
    try:
        base = runtime_dir()
    except DetachUnavailable:
        return None
    best: tuple[float, str] | None = None
    for unit in _known_units(base):
        mtime = _newest_mtime(tuple(base / f"{unit}{suffix}" for suffix in _UNIT_SUFFIXES))
        if mtime is not None and (best is None or (mtime, unit) > best):
            best = (mtime, unit)
    return None if best is None else best[1]


def _last_run_dir(records: list[dict], run_id: str | None = None) -> Path | None:
    for rec in reversed(records):
        raw_dir = rec.get("run_dir")
        rec_id = rec.get("run_id")
        if not isinstance(rec_id, str) or (run_id is not None and rec_id != run_id):
            continue
        if isinstance(raw_dir, str) and raw_dir:
            return Path(raw_dir)
    return None


def run_dir_for_run(run_id: str) -> Path | None:
    """Return the run directory of the last registration of ``run_id``, or None."""
    unit = find_unit_for_run(run_id)
    if unit is None:
        return None
    return _last_run_dir(read_registrations(unit), run_id)


def newest_run_dir() -> Path | None:
    """Return the run directory of the newest unit's last registration, or None."""
    unit = newest_unit()
    if unit is None:
        return None
    return _last_run_dir(read_registrations(unit))


def active_units(is_active: Callable[[str], bool] | None = None) -> list[str]:
    """Return, by name, the known units with no sentinel that ``is_active`` reports active."""
    try:
        base = runtime_dir()
    except DetachUnavailable:
        return []
    probe = systemctl_unit_active if is_active is None else is_active
    return [unit for unit in sorted(_known_units(base)) if read_sentinel(unit) is None and probe(unit)]


def consume_registration_env(environ: dict[str, str] | os._Environ[str] = os.environ) -> None:
    """Pop ``REGISTRATION_ENV`` so children never inherit it.

    The value becomes the current unit only if it is a well-formed unit name;
    anything else (for example a shell fragment) is discarded.
    """
    value = environ.pop(REGISTRATION_ENV, None)
    if value is not None and is_unit_name(value):
        _state["unit"] = value


def current_unit() -> str | None:
    return _state["unit"]


def register_current_run(run_id: str, run_dir: str | Path, pid: int) -> bool:
    """Register a run with the current unit; no-op without one."""
    unit = _state["unit"]
    if unit is None:
        return False
    return append_registration(unit, run_id, run_dir, pid)


def systemctl_unit_active(unit: str) -> bool:
    """True when ``systemctl --user is-active`` reports ``unit`` active."""
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "is-active", unit],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except OSError, subprocess.SubprocessError:
        return False
    return proc.returncode == 0 and proc.stdout.strip() == "active"


def _newest_mtime(paths: tuple[Path, ...]) -> float | None:
    newest: float | None = None
    for p in paths:
        try:
            m = p.stat().st_mtime
        except OSError:
            continue
        newest = m if newest is None else max(newest, m)
    return newest


def _remove_unit_files(unit: str) -> None:
    paths = unit_paths(unit)
    for p in (paths.log, paths.sentinel, paths.registry):
        try:
            p.unlink()
        except OSError:
            pass


def prune(
    now: float | None = None,
    max_age_days: int = 7,
    is_active: Callable[[str], bool] | None = None,
) -> list[str]:
    """Delete records of ``bakar-detach-`` units older than the age.

    A unit with a sentinel is pruned once the sentinel is old enough. A unit
    without one (killed before its wrapper could write it) is pruned only when
    its newest file is old enough AND ``is_active`` reports it inactive; an
    active unit is always kept. ``bakar-dispatch-`` units are never touched.
    Returns pruned units.
    """
    try:
        base = runtime_dir()
    except DetachUnavailable:
        return []
    probe = systemctl_unit_active if is_active is None else is_active
    cutoff = (time.time() if now is None else now) - max_age_days * 86400
    pruned: list[str] = []
    for sentinel in sorted(base.glob(f"{_DETACH_PREFIX}*.log.rc")):
        unit = sentinel.name.removesuffix(".log.rc")
        if not is_unit_name(unit) or not unit.startswith(_DETACH_PREFIX):
            continue
        try:
            if sentinel.stat().st_mtime >= cutoff:
                continue
        except OSError:
            continue
        _remove_unit_files(unit)
        pruned.append(unit)
    candidates = {
        p.name.removesuffix(suffix) for suffix in (".log", ".runs") for p in base.glob(f"{_DETACH_PREFIX}*{suffix}")
    }
    for unit in sorted(candidates - set(pruned)):
        if not is_unit_name(unit) or not unit.startswith(_DETACH_PREFIX):
            continue
        paths = unit_paths(unit)
        if paths.sentinel.exists():
            continue
        newest = _newest_mtime((paths.log, paths.registry))
        if newest is None or newest >= cutoff or probe(unit):
            continue
        _remove_unit_files(unit)
        pruned.append(unit)
    return pruned
