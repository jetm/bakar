"""Process-tree walking and signalling for the stop path and step child groups.

Leaf module: imports nothing from the bakar package.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence


def read_lock_pid(lock_path: Path) -> int | None:
    """Parse the PID bitbake wrote as the first token of ``bitbake.lock``.

    bitbake creates the lock and writes its PID as a later, separate step, so
    an empty or unparseable lock is a server mid-startup, not a stale
    leftover. Returns ``None`` for a missing or unreadable file, empty
    content, a non-integer first token, or a non-positive pid; callers must
    never treat ``None`` as license to remove the lock.
    """
    try:
        raw = lock_path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return None
    tokens = raw.split()
    if not tokens:
        return None
    try:
        pid = int(tokens[0])
    except ValueError:
        return None
    # -1 and 0 parse as ints but name no process: kill(-1, sig) signals every
    # process the user owns and kill(0, sig) this process's own group.
    if pid <= 0 or pid > _pid_max():
        return None
    return pid


def _pid_max() -> int:
    """The kernel's pid ceiling; 4194304 (the 64-bit default) when unreadable."""
    try:
        return int(Path("/proc/sys/kernel/pid_max").read_text().strip())
    except OSError, ValueError:
        return 4194304


def _read_bitbake_server_pid(run_dir: Path) -> int | None:
    """Read bitbake-server's own PID from ``bitbake.lock``'s first line.

    bb.server.process writes ``os.getpid()`` as the lock file's first
    line/token (see bitbake/lib/bb/server/process.py), and
    bb.daemonize.createDaemon double-forks + calls os.setsid() to start it -
    the server leads a brand-new session, so it is NEVER a member of the
    kas process group ``build.pid`` records. killpg(pgid, ...)
    structurally cannot reach it: the server can (and by design does) outlive
    the client that launched it, e.g. to serve a warm cooker to a later
    bitbake invocation, or here, because something killed the client (a
    SIGQUIT from a job-control keypress) without the server ever seeing an
    interrupt. This is the only liveness signal that actually reaches it.

    Returns None when the lock is missing, empty, or unparseable - already
    exited, or a mid-write race.
    """
    return read_lock_pid(run_dir.parent.parent / "bitbake.lock")


def pid_alive(pid: object) -> bool:
    """Return True while ``pid`` names a live process; send no signal for a bad value.

    Signal 0 to pid ``-1`` or ``0`` succeeds (every process, or this group) and
    ``True`` is pid 1, so only a plain int in ``1.._pid_max()`` is probed.
    """
    if type(pid) is not int or not 0 < pid <= _pid_max():
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError, OverflowError:
        return False
    except PermissionError:
        return True
    return True


def _bitbake_server_alive(run_dir: Path) -> bool:
    """True while bitbake-server's own detached PID (from bitbake.lock) is alive
    AND still identifiably this build's, not a PID the kernel has since
    recycled onto an unrelated process.

    Every caller of this function needs to agree with :func:`_escalate_host`'s
    kill decision, or the two diverge on a recycled PID: escalation correctly
    declines to signal it, while this function - unverified - would keep
    reporting the (unrelated) process as this build still running, forever.
    That reads to an operator as ``bakar stop`` never completing on a
    workspace whose real cooker has, in fact, already exited.
    """
    pid = _read_bitbake_server_pid(run_dir)
    return pid is not None and pid_alive(pid) and _bitbake_server_pid_verified(pid, run_dir.parent.parent)


def _pgid_alive(pgid: int) -> bool:
    """Return True while any member of process group ``pgid`` still exists.

    Uses ``os.killpg(pgid, 0)`` (group semantics) so a build whose leader has
    exited but whose children are still shutting down counts as alive.
    """
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError, OverflowError:
        return False
    except OSError:
        # EPERM: still alive, just owned by someone else.
        return True
    return True


# bitbake-server's argv carries this build's absolute logfile, lock and socket
# paths (bitbake/lib/bb/server/process.py execServer execl). Matching the FULL
# build-specific path - never a bare basename - is what scopes discovery to THIS
# build: a second build on the same host has a different TOPDIR, so its cooker's
# argv references a different bitbake.lock path and can never match here.
_COOKER_ARGV_FILES = ("bitbake.lock", "bitbake.sock", "bitbake-cookerdaemon.log")


_PROC_ROOT = Path("/proc")


# Python options whose value is the next word, which is then not the script.
PYTHON_VALUE_OPTIONS = ("-W", "-X", "--check-hash-based-pycs")


def program_name(argv: Sequence[str]) -> str:
    """Return the basename of the program *argv* runs, ``""`` for an empty argv.

    The program is argument zero, or the script when a Python interpreter runs
    one. A path in any other argument (an editor, git) does not count.
    """
    if not argv:
        return ""
    program = argv[0].rsplit("/", 1)[-1]
    if program.startswith("python"):
        program = _python_script(argv[1:]).rsplit("/", 1)[-1]
    return program


def _python_script(args: Sequence[str]) -> str:
    """Return the first word of an interpreter's *args* that is no option or option value."""
    words = iter(args)
    for word in words:
        if word in PYTHON_VALUE_OPTIONS:
            next(words, None)
        elif not word.startswith("-"):
            return word
    return ""


def _split_cmdline(cmdline: str) -> list[str]:
    """Return the arguments of a :func:`_proc_cmdline` string.

    One without a NUL has no argument boundaries to keep (a single argument, or
    a process that overwrote its command line), so it is split on blanks.
    """
    return cmdline.split("\0") if "\0" in cmdline else cmdline.split()


def _runs_bitbake_server(cmdline: str) -> bool:
    """True when the program that runs is ``bitbake-server``.

    The name in any other argument is only a mention: a ``grep`` for it in the
    cooker log must be neither counted nor signalled.
    """
    return program_name(_split_cmdline(cmdline)) == "bitbake-server"


def _is_server_of(cmdline: str, markers: Sequence[str]) -> bool:
    """True when ``cmdline`` is a ``bitbake-server`` with one of ``markers`` as a whole argument.

    Not a substring match: ``/mnt/ws/build/bitbake.lock`` contains the lock path
    of ``/ws/build`` and belongs to another build.
    """
    return _runs_bitbake_server(cmdline) and not set(markers).isdisjoint(_split_cmdline(cmdline))


def _argv_markers(topdir: Path, names: Sequence[str]) -> list[str]:
    """Return the paths of ``names`` under ``topdir``, as written and as resolved.

    BitBake records the resolved build directory in its server's arguments,
    while a caller may hold a path through a symlink. A path that does not
    resolve is matched as written only.
    """
    topdirs = {topdir}
    with contextlib.suppress(OSError, RuntimeError):
        topdirs.add(topdir.resolve())
    return [str(form / name) for form in topdirs for name in names]


@dataclass(frozen=True)
class _ScopedProcs:
    """The process set attributable to one build dir.

    ``cooker`` is the argv-matched set - the wedged cooker and anything else
    spawned with this build's lock/sock/cookerdaemon.log paths (the lock
    holders). ``all_pids`` is ``cooker`` plus the recorded wrapper-PGID members
    plus the transitive /proc-ppid descendants of both, minus this ``bakar
    stop`` process and its own group. Signalling ``all_pids`` reaches the
    bitbake-worker and reparented-orphan processes that the PGID and lock-PID
    paths miss.
    """

    cooker: frozenset[int]
    all_pids: frozenset[int]


def _all_pids(proc_root: Path = _PROC_ROOT) -> list[int]:
    """Return every numeric PID under ``proc_root`` (/proc); [] on error."""
    try:
        return sorted(int(entry.name) for entry in proc_root.iterdir() if entry.name.isdigit())
    except OSError:
        return []


def _proc_cmdline(pid: int, proc_root: Path = _PROC_ROOT) -> str:
    """Return ``pid``'s NUL-joined argv, or '' when unreadable (gone/EPERM)."""
    try:
        raw = (proc_root / str(pid) / "cmdline").read_bytes()
    except OSError:
        return ""
    return raw.removesuffix(b"\x00").decode("utf-8", "replace")


def _proc_ppid(pid: int, proc_root: Path = _PROC_ROOT) -> int | None:
    """Return ``pid``'s parent PID from /proc/<pid>/status, or None on error."""
    try:
        raw = (proc_root / str(pid) / "status").read_text()
    except OSError:
        return None
    for line in raw.splitlines():
        if line.startswith("PPid:"):
            fields = line.split()
            if len(fields) < 2:
                return None
            try:
                return int(fields[1])
            except ValueError:
                return None
    return None


def _stat_after_name(pid: int, proc_root: Path) -> list[str]:
    """Fields 3 and up of ``/proc/<pid>/stat``; [] when unreadable."""
    try:
        raw = (proc_root / str(pid) / "stat").read_bytes()
    except OSError:
        return []
    # The command name, in parentheses, may itself hold spaces, ")" and any byte.
    return raw.decode("utf-8", "replace").rpartition(")")[2].split()


def boot_id(proc_root: Path = _PROC_ROOT) -> str | None:
    """Return the kernel's id for this boot, or None when unreadable."""
    try:
        return (proc_root / "sys/kernel/random/boot_id").read_text().strip() or None
    except OSError, ValueError:
        return None


def proc_start_ticks(pid: int, proc_root: Path = _PROC_ROOT) -> int | None:
    """Return when ``pid`` started, in clock ticks since boot, or None when unreadable.

    Together with :func:`boot_id` and the pid this names one process: the value
    does not move with the wall clock, and a reused pid has another one. A
    zombie still has it.
    """
    try:
        return int(_stat_after_name(pid, proc_root)[19])
    except ValueError, IndexError:
        return None


def identity_alive(pid: int, start: int, proc_root: Path = _PROC_ROOT) -> bool:
    """True while ``pid`` is the process that started at ``start`` ticks and is no zombie.

    The caller must know that ``start`` was taken in the current boot.
    """
    fields = _stat_after_name(pid, proc_root)
    try:
        return int(fields[19]) == start and fields[0] not in ("Z", "X")
    except ValueError, IndexError:
        return False


def _proc_started(pid: int, proc_root: Path = _PROC_ROOT) -> float | None:
    """Return when ``pid`` started, in seconds since the epoch, or None when unreadable."""
    ticks = proc_start_ticks(pid, proc_root)
    if ticks is None:
        return None
    try:
        boot = next(line for line in (proc_root / "stat").read_text().splitlines() if line.startswith("btime "))
        return int(boot.split()[1]) + ticks / os.sysconf("SC_CLK_TCK")
    except OSError, ValueError, IndexError, StopIteration:
        return None


@dataclass(frozen=True, kw_only=True, slots=True)
class _ProcView:
    """How the reaper observes /proc, and which process is the observer itself."""

    self_pid: int | None = None
    self_pgid: int | None = None
    pids_reader: Callable[[], list[int]] = _all_pids
    cmdline_reader: Callable[[int], str] = _proc_cmdline
    ppid_reader: Callable[[int], int | None] = _proc_ppid
    pgid_reader: Callable[[int], int] = os.getpgid


_LIVE_PROC_VIEW = _ProcView()


def _collect_build_pids(
    topdir: Path,
    pgid: int | None,
    view: _ProcView = _LIVE_PROC_VIEW,
) -> _ScopedProcs:
    """Collect the process set attributable to the build rooted at ``topdir``.

    Seeds are the argv-matched cooker (a ``bitbake-server`` whose cmdline references
    this build's lock/sock/cookerdaemon.log path) plus the recorded wrapper-PGID
    members. The result adds their transitive /proc-ppid descendants (workers,
    task subprocesses, orphans reparented to init that are still descendants),
    then drops this ``bakar stop`` process and its own group so the reaper can
    never signal itself. The readers are injectable so the /proc walk is
    unit-testable against a fake procfs without real processes.
    """
    resolved_self_pid = os.getpid() if view.self_pid is None else view.self_pid
    resolved_self_pgid = os.getpgrp() if view.self_pgid is None else view.self_pgid
    markers = _argv_markers(topdir, _COOKER_ARGV_FILES)

    pids = view.pids_reader()
    cmdlines = {pid: view.cmdline_reader(pid) for pid in pids}
    cooker = {pid for pid in pids if _is_server_of(cmdlines[pid], markers)}

    seeds = set(cooker)
    if pgid is not None and pgid > 0:
        for pid in pids:
            try:
                if view.pgid_reader(pid) == pgid:
                    seeds.add(pid)
            except OSError:
                continue

    if not seeds:
        # cooker is a subset of seeds, so an empty seed set means no cooker and
        # no group member - nothing attributable to this build. Skip the ppid
        # walk entirely (the common clean-tree and hermetic-test case).
        return _ScopedProcs(cooker=frozenset(), all_pids=frozenset())

    children: dict[int, list[int]] = {}
    for pid in pids:
        parent = view.ppid_reader(pid)
        if parent is not None:
            children.setdefault(parent, []).append(pid)

    reached = set(seeds)
    stack = list(seeds)
    while stack:
        current = stack.pop()
        for child in children.get(current, ()):
            if child not in reached:
                reached.add(child)
                stack.append(child)

    def _is_self(pid: int) -> bool:
        if pid == resolved_self_pid:
            return True
        try:
            return view.pgid_reader(pid) == resolved_self_pgid
        except OSError:
            return False

    return _ScopedProcs(
        cooker=frozenset(pid for pid in cooker if not _is_self(pid)),
        all_pids=frozenset(pid for pid in reached if not _is_self(pid)),
    )


def _discover_host_cookers(
    *,
    pids_reader: Callable[[], list[int]] = _all_pids,
    cmdline_reader: Callable[[int], str] = _proc_cmdline,
) -> dict[Path, frozenset[int]]:
    """Scan every PID on the host for a bitbake cooker's argv markers.

    Unlike :func:`_collect_build_pids`, this takes no ``topdir`` up front - it
    walks every host PID looking for the three bare marker filenames
    (``bitbake.lock``, ``bitbake.sock``, ``bitbake-cookerdaemon.log``)
    at the end of an argument of a ``bitbake-server`` process, rather than a full
    path under one known build dir. For each match the topdir is recovered by stripping the
    trailing marker filename off the matched path (``.../nxp/build/
    bitbake.lock`` -> ``.../nxp/build``).

    A ``bitbake-worker`` subprocess is spawned with piped file descriptors
    and carries no lock/socket/log path in its own argv, so the same argv
    match that discovers a topdir also identifies its cooker - there is no
    separate worker-exclusion step. This is treated as a verified assumption
    here, checked by a dedicated multi-worker test rather than asserted only
    in this docstring.

    A PID whose cmdline cannot be read (permission denied on a multi-user
    host) resolves to ``""`` from ``cmdline_reader`` and is skipped, not
    raised on.

    Returns a dict mapping each discovered topdir to the frozenset of cooker
    PID(s) whose argv matched there. Deduplication across topdirs (e.g. the
    same build discovered via both its lock and its log path) and
    correlation with a recorded run_id are out of scope - later tasks own
    those.
    """
    discovered: dict[Path, set[int]] = {}
    for pid in pids_reader():
        # Guards the call site itself rather than trusting the documented
        # "never raises" contract alone: the default `_proc_cmdline` already
        # honors it, but `cmdline_reader` is an injectable parameter with no
        # type-level enforcement, and one PID's unreadable cmdline must not
        # abort the whole host-wide scan.
        try:
            cmdline = cmdline_reader(pid)
        except OSError:
            continue
        if not _runs_bitbake_server(cmdline):
            continue
        for token in _split_cmdline(cmdline):
            for marker in _COOKER_ARGV_FILES:
                suffix = f"/{marker}"
                if token.endswith(suffix):
                    topdir = Path(token[: -len(suffix)])
                    discovered.setdefault(topdir, set()).add(pid)
                    break

    return {topdir: frozenset(pids) for topdir, pids in discovered.items()}


def _kill_pid(pid: int, sig: int) -> bool:
    """``os.kill`` ``pid`` with ``sig``, guarding the dangerous pids.

    A ``pid <= 0`` is refused outright, like :func:`_killpg` refuses a
    non-positive group id: ``kill(-1, ...)`` signals every process the user can
    reach and ``kill(0, ...)`` this process's own group. Returns True when the
    signal was delivered, False when the process is gone, denied, or refused.
    """
    if pid <= 0:
        return False
    try:
        os.kill(pid, sig)
    except OSError:
        return False
    return True


def _killpg(pgid: int, sig: int) -> bool:
    """``os.killpg`` ``pgid`` with ``sig``, guarding the dangerous group ids.

    A ``pgid <= 0`` is refused outright: ``killpg(0, ...)`` would signal this
    ``bakar stop`` process's own group and ``killpg(-1, ...)`` every process the
    user can reach. Returns True when the signal was delivered, False when the
    group is gone, denied, or refused by the guard.
    """
    if pgid <= 0:
        return False
    try:
        os.killpg(pgid, sig)
    except OSError:
        return False
    return True


def terminate_group(proc: subprocess.Popen[bytes], *, grace: float) -> None:
    """Stop and reap ``proc`` through its own process group, and only that group.

    SIGTERM, then SIGKILL after ``grace`` seconds. A child that does not lead
    its group is neither signalled nor waited on.
    """
    # The child leads its own session, so its group holds only itself and its
    # descendants; refuse to signal anything else.
    try:
        if os.getpgid(proc.pid) != proc.pid:
            return
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()


def _host_build_alive(pgid: int | None, run_dir: Path) -> bool:
    """True while ANY part of the host build still runs.

    Checks three layers so a wedged cooker whose wrapper already died still
    reads as alive: the wrapper process group, bitbake-server's detached PID
    from ``bitbake.lock``, and the argv-scoped cooker set (which catches a
    cooker whose lock first line is unreadable).
    """
    if pgid is not None and pgid > 0 and _pgid_alive(pgid):
        return True
    if _bitbake_server_alive(run_dir):
        return True
    return bool(_collect_build_pids(run_dir.parent.parent, None).cooker)


def _bitbake_server_pid_verified(bb_pid: int, topdir: Path) -> bool:
    """True unless ``bb_pid`` is POSITIVELY known not to be this build's own
    bitbake-server.

    ``_read_bitbake_server_pid`` returns a raw PID parsed from ``bitbake.lock``,
    with no check tying that number back to a live bitbake-server process. The
    gap between reading the lock and signalling widens with every escalation
    ladder this ladder now feeds (a 900s capture timeout routes here too), and
    across a wide enough gap the kernel can recycle that PID onto an unrelated
    process - SIGKILL-ing it would kill something this build never launched.
    bitbake's own execServer (bb.server.process) execs with the lock file's and
    socket's absolute paths as literal argv tokens, so a genuine bitbake-server
    always carries one; anything else reading at that PID does not.

    Returns False only on positive evidence: the PID has already exited, or its
    live cmdline is not a bitbake-server naming this lock/sock path. An UNREADABLE cmdline
    (``/proc`` mounted ``hidepid=1``/``2``, the cooker running as another uid) is
    not that evidence - conflating "could not verify" with "verified not ours"
    would silently disable this layer on any host with a restricted ``/proc``,
    and :func:`_bitbake_server_alive` would then report a live cooker as
    running forever with no path left to ever kill it. An unreadable cmdline
    therefore falls back to True: the escalation ladder accepts the same
    residual recycled-PID risk this function otherwise closes, rather than
    trade a rare bad kill for a permanently stuck lock.
    """
    if not pid_alive(bb_pid):
        return False
    cmdline = _proc_cmdline(bb_pid)
    if not cmdline:
        return True
    markers = _argv_markers(topdir, ("bitbake.lock", "bitbake.sock"))
    return _is_server_of(cmdline, markers)
