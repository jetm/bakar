"""Bounded child-process probes for paths that may sit on a wedged mount.

Every probe forks one child per path and polls the batch against one shared
deadline, so a hung NFS server costs the caller that deadline and never an
uninterruptible wait. Imports only the standard library: the mount-table helpers
in ``bakar.mounts`` and the assessment in ``bakar.cache_mounts`` build on it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from collections.abc import Sequence

# Above systemd's 15-second automount mount timeout on the cluster's fstab
# lines, so a slow-but-successful first mount is not misreported as
# unresponsive. See design.md's "Probe readiness with a statfs child process"
# decision. Defined above :func:`_resolve_bounded`, which needs it as a default
# argument at function-definition time.
CACHE_PROBE_DEADLINE_S = 20.0

# GNU coreutils' stderr text for a path with a missing component, forced to
# English via the child's LC_ALL=C/LANGUAGE=C environment (see probe_statfs
# and _resolve_bounded). Both ``stat -f`` and ``realpath`` render ENOENT via
# the same strerror(3) text, so one constant covers both children. Used to
# distinguish a genuinely absent path - which must NOT block, and for
# _resolve_bounded must still fall back to a lexical comparison target
# rather than losing the answer outright - from every other, more dangerous
# failure (permission denied, a symlink loop, an unexpected error), which
# must fail closed to undetermined instead.
_ENOENT_TEXT = "No such file or directory"

CacheMountState = Literal["ready", "unresponsive", "error", "missing"]


def _lexical_normalize(path: Path) -> Path:
    """Absolute, lexically normalized form of ``path`` with no filesystem access.

    Makes ``path`` absolute against the current working directory when it is
    relative, then collapses ``.``/``..`` components purely by string
    manipulation (``os.path.normpath``). Unlike ``Path.resolve()`` this never
    calls ``os.path.realpath()`` - no ``stat``/``lstat`` touches ``path`` or
    any of its components, so a wedged NFS mount under one of those
    components cannot put the caller into uninterruptible sleep.

    This is deliberately the FALLBACK path now, not the primary one -
    :func:`_resolve_bounded` calls it only when a bounded symlink-resolution
    child exits non-zero for a reason other than a hang (e.g. the path does
    not exist yet), and every caller in this module goes through that
    resolver rather than calling this function to classify a path. Kept
    filesystem-I/O-free because that is exactly the property that makes it a
    safe fallback when the bounded resolution itself could not run to
    completion for any reason short of an outright wedge.
    """
    absolute = path if path.is_absolute() else Path.cwd() / path
    return Path(os.path.normpath(absolute))


_POLL_DELAY_MIN_S = 0.001
_POLL_DELAY_MAX_S = 0.05


def _run_bounded(specs: dict[Path, list[str]], deadline: float) -> dict[Path, tuple[int | None, str, str]]:
    """Fork one child per entry in ``specs``, all bounded by one ``deadline``.

    The single fork/poll/kill loop behind every bounded probe in this module
    (``realpath`` for :func:`_resolve_bounded`, ``stat -f`` for
    :func:`probe_statfs`). ``specs`` maps each target path to the child's full
    argv; callers dedupe paths before building it, so one path gets exactly
    one child. ``deadline`` is an absolute ``time.monotonic()`` value, so a
    caller that runs a second batch (the ``realpath -m`` retry) spends only
    what remains of the original budget, never a fresh one.

    Every child runs with ``LC_ALL=C``/``LANGUAGE=C`` (so stderr text such as
    the ENOENT message is locale-independent) and stdin from ``/dev/null``.
    The loop uses ``poll()``, never ``communicate()`` (which would wait on a
    child stuck in an uninterruptible NFS sleep), until every child exits or
    the deadline passes. Between polls it sleeps with a doubling backoff from
    1 ms up to 50 ms, never past the deadline, so the polls fall at about
    0, 1, 3, 7, 15, 31 and 63 ms and an exited child is seen at most as late as
    the time already elapsed, capped at 50 ms. A child still running then
    gets SIGKILL and exactly
    one bounded ``wait(timeout=0.5)``; one that does not exit even then is
    abandoned rather than waited on further. Every pipe is closed on return.

    Returns, per path, ``(returncode, stdout, stderr)`` with both streams
    decoded as UTF-8 with replacement and read only after the child exited.
    A killed or abandoned child reports ``(None, "", "")``.
    """
    env = {**os.environ, "LC_ALL": "C", "LANGUAGE": "C"}
    procs: dict[Path, subprocess.Popen[bytes]] = {}
    try:
        for path, argv in specs.items():
            procs[path] = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                env=env,
            )
    except BaseException:
        for started in procs.values():
            started.kill()
            try:
                started.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
            if started.stdout is not None:
                started.stdout.close()
            if started.stderr is not None:
                started.stderr.close()
        raise

    exit_codes: dict[Path, int] = {}
    pending = set(procs)
    delay = _POLL_DELAY_MIN_S
    while pending:
        for path in list(pending):
            rc = procs[path].poll()
            if rc is not None:
                exit_codes[path] = rc
                pending.discard(path)
        remaining = deadline - time.monotonic()
        if not pending or remaining <= 0:
            break
        time.sleep(min(delay, remaining))
        delay = min(delay * 2, _POLL_DELAY_MAX_S)

    results: dict[Path, tuple[int | None, str, str]] = {}
    for path in pending:
        proc = procs[path]
        proc.kill()
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass
        results[path] = (None, "", "")

    for path, rc in exit_codes.items():
        proc = procs[path]
        stdout_bytes = proc.stdout.read() if proc.stdout is not None else b""
        stderr_bytes = proc.stderr.read() if proc.stderr is not None else b""
        results[path] = (
            rc,
            (stdout_bytes or b"").decode("utf-8", errors="replace"),
            (stderr_bytes or b"").decode("utf-8", errors="replace"),
        )

    for proc in procs.values():
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()

    return results


def _resolve_bounded(paths: Sequence[Path], *, deadline_s: float = CACHE_PROBE_DEADLINE_S) -> dict[Path, Path | None]:
    """Bounded, concurrent, symlink-following resolution for ``paths``.

    Forks one ``realpath --`` child per path, all at once, and polls them the
    same way :func:`probe_statfs` polls its ``stat -f`` children: never
    ``communicate()`` (which would wait on a child stuck in an uninterruptible
    NFS sleep), just ``poll()`` against a single shared ``deadline_s``, then
    SIGKILL plus one bounded ``wait(timeout=0.5)`` for anything still alive
    past it - a child that does not even respond to SIGKILL within that
    half-second is abandoned rather than waited on further.

    Real symlink resolution needs exactly the ``lstat``-every-component work
    ``Path.resolve()`` does, which is the same call this module replaced with
    :func:`_lexical_normalize` (bug: that swap silently dropped symlink
    resolution outright, fail-opening the ``nfs-safe-lock-clearing`` guard for
    a symlinked build directory whose target lives on NFS). Forking the
    resolution into a bounded child recovers the correct, symlink-aware
    classification for the common (healthy) case while keeping the caller
    itself never blocked past ``deadline_s`` - the property
    ``_lexical_normalize`` alone could not deliver together with correctness.

    ``os.path.islink()``/``os.lstat()`` on the path directly was considered as
    a cheap pre-check to skip the fork when no symlink is present, but it
    carries the identical hang risk this function exists to bound: an
    ``lstat`` still has to traverse every parent directory to locate the
    entry, so a wedged automount ancestor hangs it exactly as it would hang
    ``Path.resolve()``. There is no filesystem-touching operation on ``path``
    that is both cheap AND safe from that hang, so every call pays the fork -
    correctness on this safety-critical (lock-deletion, cache-mount-block)
    path matters more than saving one.

    The plain (no-flags) ``realpath`` fails ENOENT as soon as it reaches a
    missing path component, BEFORE resolving anything past that point - so a
    path with an existing symlink prefix followed by a missing deeper
    component (e.g. ``/local/cache-link/newsubdir/sstate`` where
    ``cache-link`` -> ``/mnt/nfs/share`` and ``newsubdir`` does not exist yet)
    fails without ever following ``cache-link``. Substituting
    :func:`_lexical_normalize` directly for that failure - the fallback this
    function used before this paragraph was added - loses the symlink
    resolution outright and returns the path in its LEXICAL (unfollowed)
    spelling, which then classifies against the wrong mount entry (the local
    filesystem under ``/local`` instead of the NFS share ``cache-link``
    actually points at). So an ENOENT exit from the plain invocation is
    retried, within the same bounded mechanism and the same shared
    ``deadline_s``, with ``realpath -m --`` (``--canonicalize-missing``):
    GNU coreutils resolves every symlink it CAN reach in that mode and only
    leaves the components that do not exist as literal text, which is the
    correct behaviour for a not-yet-created leaf under a real (possibly
    symlinked) ancestor. Measured empirically (not merely per the man page):
    ``realpath -m`` does NOT itself fail ENOENT for a missing component
    (that is precisely what ``-m`` is for), but it also does not reliably
    fail on a genuine symlink loop - it can return exit 0 with the loop's own
    unresolved spelling rather than erroring. That is why the retry is
    ENOENT-gated rather than unconditional: the plain, no-flags call is what
    still catches ELOOP/EACCES/etc and fails those closed below, and ``-m``
    is only ever asked to resolve a path already known (from the first,
    stricter call) to have failed for the benign "missing leaf" reason alone.

    Returns a dict mapping each input path to:

    - its resolved, absolute ``Path`` (following every symlink component;
      GNU ``realpath``'s default mode requires only that all but the LAST
      path component exist, so a not-yet-created leaf - a cache directory
      before its first build - still resolves through any real ancestors and
      exits 0 to do so, without ever needing the ``-m`` retry above);
    - the ``-m`` retry's resolved, absolute ``Path`` when the plain
      invocation exited non-zero with an ENOENT ("No such file or directory")
      stderr AND the retry itself exits 0 - the case above, where a missing
      component sits beneath a symlink the plain call never reached;
    - ``None``, when: the plain invocation's child was still running at the
      deadline (truly wedged); the plain invocation exited non-zero for any
      reason OTHER than ENOENT - permission denied (EACCES), a symlink loop
      (ELOOP), or any other unexpected error whose stderr does not match the
      ENOENT text; or the ENOENT-triggered ``-m`` retry itself timed out or
      exited non-zero. Each of those is a real, current problem with the
      path (or an inability to determine one), and none may be papered over
      with :func:`_lexical_normalize`'s guess at the symlink's own, possibly
      wrong, local spelling - that guess is exactly what reintroduced the
      fail-open bug this function was built to close, through a second code
      path. This is a deliberate sentinel every caller MUST treat as
      "undetermined" - never substitute the lexical path for it - because a
      wedge (or any other unresolved failure) is exactly the case
      :func:`is_path_on_nfs` promises to fail closed on rather than silently
      guess through.
    """
    # Dedupe before spawning: two logical targets that name the identical
    # path (e.g. SSTATE_DIR and DL_DIR configured to the same directory)
    # must not fork a second ``realpath`` child that silently overwrites the
    # first in ``procs`` below - that child would never be polled, reaped on
    # timeout, or have its pipes closed, leaking a subprocess and two fds per
    # duplicate. Every original path (duplicates included) still gets a
    # result via the final broadcast back over ``paths``.
    unique_paths = list(dict.fromkeys(paths))
    deadline = time.monotonic() + deadline_s

    plain_batch = _run_bounded({path: ["realpath", "--", str(path)] for path in unique_paths}, deadline)

    results: dict[Path, Path | None] = {}
    enoent_retry: list[Path] = []
    for path in unique_paths:
        rc, stdout, stderr = plain_batch[path]
        if rc is None:
            results[path] = None
            continue
        if rc == 0:
            text = stdout.strip()
            results[path] = Path(text) if text else _lexical_normalize(path)
            continue
        if _ENOENT_TEXT in stderr:
            # Missing component - could be the leaf, or a component past an
            # unresolved symlink prefix. Retry with -m below rather than
            # assuming the lexical spelling is safe to trust.
            enoent_retry.append(path)
        else:
            # Permission denied, a symlink loop, or any other error this
            # module cannot positively identify as "just missing" - a real,
            # current problem with the path. Fail closed to None exactly
            # like the timeout branch above, rather than trusting the
            # symlink's own (possibly wrong) local spelling - the exact
            # fail-open this function exists to close.
            results[path] = None

    if enoent_retry:
        retry_batch = _run_bounded({path: ["realpath", "-m", "--", str(path)] for path in enoent_retry}, deadline)
        for path in enoent_retry:
            rc, stdout, _stderr = retry_batch[path]
            if rc is None:
                # Still wedged past the (shared) deadline - fail closed.
                results[path] = None
                continue
            if rc == 0:
                text = stdout.strip()
                results[path] = Path(text) if text else _lexical_normalize(path)
            else:
                # -m is not expected to fail for a merely-missing component -
                # a non-zero exit here is some other real problem. Fail
                # closed rather than falling back to the lexical guess this
                # function was built to stop trusting.
                results[path] = None

    return {path: results[path] for path in paths}


def _resolve_one_bounded(path: Path, *, deadline_s: float = CACHE_PROBE_DEADLINE_S) -> Path | None:
    """Single-path convenience wrapper over :func:`_resolve_bounded`."""
    return _resolve_bounded([path], deadline_s=deadline_s)[path]


def probe_statfs(paths: Sequence[Path], *, deadline_s: float) -> dict[Path, tuple[CacheMountState, str]]:
    """Bounded, concurrent readiness probe for ``paths``.

    Starts one ``stat -f`` child per path, all at once, so the whole call is
    bounded by a single shared ``deadline_s`` rather than by N sequential
    per-path timeouts. ``stat -f`` (rather than a plain ``stat``) forces a real
    ``statfs`` syscall, which is what actually triggers a systemd automount and
    forces an NFS server round trip - a path a plain ``stat``/``os.access``
    would silently leave un-mounted. The child's environment forces
    ``LC_ALL=C``/``LANGUAGE=C`` so its stderr text is locale-independent: a
    localized "No such file or directory" would otherwise be misread as a
    generic error rather than a missing path, and a missing-but-not-declared-
    NFS directory must NOT block (see :meth:`CacheMountStatus.blocking`).

    The children run through :func:`_run_bounded`: polled until every child
    exits or the shared deadline passes, and any child still running past the
    deadline is sent SIGKILL and given exactly one bounded
    ``wait(timeout=0.5)`` to be reaped; a child that does not even respond to
    SIGKILL within that half-second (truly wedged in uninterruptible sleep) is
    abandoned rather than waited on further, and is reported ``unresponsive``
    regardless.

    Returns a dict mapping each input path to ``(state, detail)``: ``ready``
    with an empty detail, ``unresponsive`` with an empty detail, ``missing``
    with the child's stripped stderr (which matched the English ENOENT text),
    or ``error`` with the child's stripped stderr (anything else).
    """
    # Dedupe before spawning - see the matching comment in
    # :func:`_resolve_bounded`, which shares this exact leak shape.
    unique_paths = list(dict.fromkeys(paths))
    deadline = time.monotonic() + deadline_s
    batch = _run_bounded({path: ["stat", "-f", "-c", "%T", "--", str(path)] for path in unique_paths}, deadline)

    results: dict[Path, tuple[CacheMountState, str]] = {}
    for path, (rc, _stdout, stderr_text) in batch.items():
        stderr = stderr_text.strip()
        if rc is None:
            results[path] = ("unresponsive", "")
        elif rc == 0:
            results[path] = ("ready", "")
        elif _ENOENT_TEXT in stderr:
            results[path] = ("missing", stderr)
        else:
            results[path] = ("error", stderr)

    return {path: results[path] for path in paths}


def probe_free_bytes(paths: Sequence[Path], *, deadline_s: float) -> dict[Path, int | None]:
    """Bounded, concurrent free-space probe for ``paths``.

    Runs ``stat -f -c '%a %S'`` (available blocks, fundamental block size)
    through :func:`_run_bounded`, one child per unique path, all sharing one
    ``deadline_s``, so a wedged NFS share costs the deadline once rather than
    hanging the caller the way an in-process ``statvfs`` would.

    Returns a dict keyed by the input paths. The value is the byte product of
    the two integers, or ``None`` when the child was killed at the deadline,
    exited non-zero, or printed anything other than two non-negative integers.
    Never raises.
    """
    # A path with an embedded NUL cannot be an argv element; it measures as None
    # without taking the other paths down with it.
    unique_paths = [p for p in dict.fromkeys(paths) if "\x00" not in str(p)]
    deadline = time.monotonic() + deadline_s
    try:
        batch = _run_bounded({path: ["stat", "-f", "-c", "%a %S", "--", str(path)] for path in unique_paths}, deadline)
    except OSError, ValueError:  # the stat binary is missing or cannot be spawned
        return dict.fromkeys(paths)

    results: dict[Path, int | None] = {}
    for path, (rc, stdout, _stderr) in batch.items():
        results[path] = _parse_free_bytes(stdout) if rc == 0 else None
    return {path: results.get(path) for path in paths}


def _parse_free_bytes(stdout: str) -> int | None:
    """Multiply the two non-negative integers ``stat -f -c '%a %S'`` prints."""
    fields = stdout.split()
    if len(fields) != 2 or not all(f.isascii() and f.isdigit() for f in fields):
        return None
    return int(fields[0]) * int(fields[1])


def list_regular_files(paths: Sequence[Path], *, deadline_s: float) -> dict[Path, list[str] | None]:
    """Bounded, concurrent listing of the regular files directly inside each directory.

    Runs one ``find`` child per unique directory through :func:`_run_bounded`,
    all sharing one ``deadline_s``, so a wedged NFS share costs the deadline
    once. Only regular files at depth one are returned: directories, symbolic
    links and deeper entries are excluded.

    The child's stdout goes to a file in a private temporary directory rather
    than the runner's pipe, because the runner reads pipes only after the child
    exits and a large listing would fill the pipe buffer and block until the
    deadline. ``exec`` replaces the shell so the runner's kill reaches ``find``
    itself, not an orphaned grandchild.

    Returns a dict keyed by the input paths. The value is the list of file
    names (NUL-split, decoded with ``os.fsdecode`` so non-UTF-8 bytes survive as
    surrogate escapes for the caller to reject), or ``None`` when the listing
    did not finish within the deadline, the child failed, or it could not
    start. Never raises.
    """
    unique = [p for p in dict.fromkeys(paths) if "\x00" not in str(p)]
    results: dict[Path, list[str] | None] = {}
    if unique:
        deadline = time.monotonic() + deadline_s
        workdir: str | None = None
        try:
            workdir = tempfile.mkdtemp(prefix="bakar-list-")
            outfiles = {path: Path(workdir) / f"{index}.out" for index, path in enumerate(unique)}
            specs = {
                path: [
                    "sh",
                    "-c",
                    'exec find -H "$1" -maxdepth 1 -mindepth 1 -type f -printf "%f\\0" > "$2"',
                    "sh",
                    str(path),
                    str(outfiles[path]),
                ]
                for path in unique
            }
            batch = _run_bounded(specs, deadline)
            for path, (rc, _stdout, _stderr) in batch.items():
                if rc != 0:
                    results[path] = None
                    continue
                raw = outfiles[path].read_bytes()
                results[path] = [os.fsdecode(name) for name in raw.split(b"\0") if name]
        except OSError, ValueError:  # cannot create the workdir, start the children or read a listing
            return dict.fromkeys(paths)
        finally:
            if workdir is not None:
                shutil.rmtree(workdir, ignore_errors=True)
    return {path: results.get(path) for path in paths}
