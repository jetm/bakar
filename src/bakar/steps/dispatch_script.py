"""Host-free builders for the bash scripts an ``--on`` dispatch runs on the remote."""

from __future__ import annotations

import re
import secrets
import shlex
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from bakar import detach_records
from bakar.build_scope import UNIT_STOP_SECONDS
from bakar.detach import escape_for_systemd_run
from bakar.observability import RUN_ID_TS_FORMAT
from bakar.steps.host_copy_script import HOST_OWN, HostBakar

if TYPE_CHECKING:
    from pathlib import Path

# A detached dispatch on a host that cannot create a user unit: the script prints
# this and exits _NO_UNIT_EXIT instead of running the build in the foreground.
_NO_UNIT_MARKER = "BAKAR_DISPATCH_NO_UNIT=1"
_NO_UNIT_EXIT = 97

# What `dispatch_unit_name` can produce. A unit name a host reports that fails the
# full match came from somewhere other than the launch script and is not used.
_DISPATCH_UNIT_NAME_RE = re.compile(r"[A-Za-z0-9._-]+")

# A name bash accepts in `export`; env(1) and the kernel accept more.
_EXPORTABLE_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# Where a detached dispatch parks its log and exit-code sentinel. NOT the
# workspace: the next `--on` dispatch mirrors the workspace over it, so a log
# living there would be overwritten by the very next build - and `bakar stop --on`
# has to find the sentinel of a build whose workspace has already moved on.
#
# NOT /tmp either, which is what this used to be. /tmp is drwxrwxrwt, the log
# path is disclosed in the transient unit's argv (world-readable via /proc), and
# the `.rc` sentinel does not exist until the build ENDS - so any other local
# user had the whole build duration to `printf '0\n' > /tmp/<name>.log.rc` and
# make a failed build report success, or to pre-place a symlink there and get a
# truncate primitive pointed anywhere the build user can write.
# $XDG_RUNTIME_DIR is 0700 and per-user, so neither is reachable.
#
# Its value is a property of the remote session, so this is a shell EXPRESSION
# the remote bash expands, not a path the dispatcher can compute. That costs
# nothing here: the detached branch is already gated on XDG_RUNTIME_DIR being
# non-empty (its systemd-run probe needs it), so it is guaranteed set wherever
# this is used, and the launch script reports the EXPANDED path back in its
# BAKAR_DISPATCH_LOG marker so the follower and `stop` resolve the same file.
_DISPATCH_LOG_DIR_EXPR = '"$XDG_RUNTIME_DIR"'


def remote_log_expr(unit: str) -> str:
    """Return the remote shell expression for ``unit``'s detached dispatch log.

    Derived from the unit name rather than echoed back and parsed, so the script
    that writes the log and the marker that reports it agree without a round
    trip. ``unit`` is quoted for the same reason its siblings in the generated
    script are: it is public API, and an unquoted interpolation into a `>`
    redirect is a shell-injection hole waiting for the first caller that passes
    something other than :func:`dispatch_unit_name`'s output.
    """
    return f"{_DISPATCH_LOG_DIR_EXPR}/{shlex.quote(f'{unit}.log')}"


# Session environment forwarded into the transient unit, beyond PATH. A
# transient unit inherits the USER MANAGER's environment, not this ssh session's,
# so the old coupled `exec` form carried these silently and the detached form
# dropped them just as silently: a `SRC_URI = "git://...;protocol=ssh"` fetch
# with an agent-forwarded key, or any fetch through a corporate proxy, breaks on
# the detached path ONLY - i.e. exactly on the hosts this feature targets.
#
# An allowlist rather than a wholesale copy of the ssh environment: the unit
# outlives the session, and dragging that session's whole environment into a
# long-lived unit is how a stale DISPLAY or SSH_CONNECTION ends up confusing a
# build hours after the session that set them is gone.
#
# The list itself is `detach_records.SESSION_FORWARD_VARS`, shared with the
# local detach path so the two cannot drift apart.


def dispatch_unit_name(now: datetime | None = None) -> str:
    """Return a fresh transient-unit name for one remote dispatch.

    The timestamp is the DISPATCHER's clock, unlike the ``BAKAR_DISPATCH_START``
    marker below: this string is never compared against a remote run-id, it only
    has to be unique per dispatch. The random suffix covers two dispatchers
    hitting the same host within the same second, which the timestamp alone
    would collide on.
    """
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    return f"bakar-dispatch-{stamp}-{secrets.token_hex(3)}"


@dataclass(frozen=True, kw_only=True, slots=True)
class RemoteScriptSpec:
    """The remote build command a dispatch script runs: argv, cwd, environment and guard.

    ``detach`` marks a ``--detach`` dispatch: the script then refuses, rather than
    running the build in the foreground, when the host cannot create a user unit.
    ``host_bakar`` is the bakar both scripts run: the host's own, or a copy that is
    held against removal while its bakar runs.
    """

    remote_argv: list[str]
    cwd: Path
    env_vars: dict[str, str]
    sccache_off: bool
    guard: str | None = None
    detach: bool = False
    host_bakar: HostBakar = HOST_OWN


def _forwarded_env(spec: RemoteScriptSpec) -> dict[str, str]:
    """Return the variables the script exports, sorted by name, ``BAKAR_SCCACHE_DIST=0`` last when ``sccache_off``.

    ``BAKAR_DETACH_UNIT`` is left out: only the detached branch sets it, to its own unit.
    """
    env = {name: spec.env_vars[name] for name in sorted(spec.env_vars) if name != detach_records.REGISTRATION_ENV}
    if spec.sccache_off:
        env.pop("BAKAR_SCCACHE_DIST", None)
        env["BAKAR_SCCACHE_DIST"] = "0"
    return env


def _export_lines(env: dict[str, str]) -> list[str]:
    """Return the lines that export ``env`` in the script's own shell.

    ``export`` is a builtin and the script arrives over stdin, so no value lands on
    a command line, which other users of the host can read. A name bash cannot
    export stops the script; the check is made here because bash's own error
    message would print the value.
    """
    bad = [name for name in env if not _EXPORTABLE_NAME_RE.fullmatch(name)]
    if bad:
        message = f"bakar: cannot forward {', '.join(bad)}: not a variable name bash can export; unset it and retry"
        return [f"echo {shlex.quote(message)} >&2", "exit 1"]
    return [f"export {shlex.quote(f'{name}={value}')} || exit 1" for name, value in env.items()]


def _guarded_bakar_command(spec: RemoteScriptSpec) -> str:
    """Return ``[guard] bakar <argv>`` as one shell-quoted command line, without any variable."""
    return " ".join([*([spec.guard] if spec.guard else []), "bakar", shlex.join(spec.remote_argv)])


def build_query_script(spec: RemoteScriptSpec) -> str:
    """Generate the host script that runs one command inside the delivered worktree.

    It changes into ``spec.cwd`` and ``exec``s the command under ``spec.guard``, so
    it holds the shared build lock a delivered build holds (a later delivery that
    must move the worktree waits for it) and refuses with the guard's own statuses
    when the worktree moved. The environment is the one a delivered build gets.

    Unlike :func:`build_remote_script` it prints no markers and launches no unit:
    stdout and stderr are the command's own and the exit status is its status.
    It deletes nothing.
    """
    if not spec.guard:
        raise ValueError("a query script needs the delivered worktree's build guard")
    return "\n".join(
        [
            f"cd {shlex.quote(str(spec.cwd))} || exit 1",
            *_export_lines(_forwarded_env(spec)),
            *spec.host_bakar.path_lines(),
            *spec.host_bakar.lock_lines(),
            "exec " + _guarded_bakar_command(spec),
        ]
    )


def build_remote_script(spec: RemoteScriptSpec, *, unit: str | None = None) -> str:
    """Generate the bash script fed to ``ssh <host> bash -s`` over stdin.

    ``spec.guard``, already shell-quoted, is a command prefix the build runs under
    (the delivered worktree's shared build lock).

    The script changes into the invoking cwd (replicated on the identical-path
    remote), echoes a machine-clock dispatch-start marker, exports the forwarded
    variables and runs ``bakar <argv>``. ``env_vars`` are the local ``BAKAR_*`` /
    ``KAS_*`` vars forwarded so the remote resolves the same build as the local
    one would. When ``sccache_off`` is True ``BAKAR_SCCACHE_DIST=0`` replaces any
    forwarded value and is exported **last**; when False it is omitted and a
    forwarded ``--sccache-dist`` wins by CLI-over-env precedence.

    The unit is given variables by name (``--setenv=NAME``): systemd-run takes the
    values from the script's exported environment, so none is on a command line.

    The build runs under a transient ``systemd-run --user`` unit, NOT as a child
    of the ssh session. As an ssh child it died with the session: when the local
    dispatcher was killed, sshd SIGHUP'd the session and took a 50-minute build
    down with it ("Keyboard Interrupt, closing down" then bitbake exit -15). A
    transient unit is owned by the remote user manager, so a dropped link, a
    local Ctrl-C or a reaped dispatcher costs the log stream and nothing else.

    Both forms are emitted and the REMOTE picks between them, because whether
    ``systemd-run --user`` works is a property of the remote host that the local
    side cannot answer. The availability probe mirrors
    :func:`bakar.build_scope.systemd_run_available` (binary, ``XDG_RUNTIME_DIR``,
    then a throwaway service, since on WSL and in minimal containers the first two
    pass while ``--user`` cannot reach the manager bus) and gives it a variable by
    name. A service, unlike that function's scope, because an old systemd checks
    the form only there; when the probe fails the script falls through to the
    original ``exec`` form rather than failing the dispatch.
    """
    cwd = spec.cwd
    unit = unit or dispatch_unit_name()
    log = remote_log_expr(unit)
    build_cmd = _guarded_bakar_command(spec)
    exec_line = "exec " + build_cmd
    # The unit is `--collect`ed the moment it exits, so `systemctl show` cannot
    # be relied on to still carry ExecMainStatus - the wrapper writes the exit
    # code to a sentinel beside the log instead. The sentinel is also what tells
    # the local follower the build is over, so it must be written LAST, after
    # the log is complete.
    # A copy's lock is taken in here, because a unit inherits no descriptor from the
    # script that launches it. The subshell becomes bakar, so the lock ends with it,
    # and a copy that is gone still leaves its message in the log and a sentinel.
    lock_lines = spec.host_bakar.lock_lines()
    payload = f"( {'; '.join([*lock_lines, exec_line])} )" if lock_lines else build_cmd
    wrapped = f"{payload} >{log} 2>&1; rc=$?; printf '%s\\n' \"$rc\" >{log}.rc; exit $rc"
    # The allowlist is materialised on the REMOTE, into an array, because the
    # values live there: `${!v}` tests the session's value and the `[ -n ]` guard
    # keeps an unset var from becoming an empty-string OVERRIDE, which is not the
    # same as leaving it alone (an empty https_proxy disables a proxy the manager
    # environment might otherwise have supplied). The `export` covers a variable
    # a shell startup file set without exporting: systemd-run could not see it.
    env = _forwarded_env(spec)
    setenv_lines = [
        "  setenv=()",
        f"  for v in {' '.join(shlex.quote(name) for name in detach_records.SESSION_FORWARD_VARS)}; do",
        '    if [ -n "${!v:-}" ]; then export "$v"; setenv+=("--setenv=$v"); fi',
        "  done",
    ]
    detached = " ".join(
        [
            "exec systemd-run --user",
            f"--unit={shlex.quote(unit)}",
            # Makes the unit's front-end record its run ids in this unit's run
            # registry, so `bakar status <unit>` resolves them. Detached branch
            # only: the exec fallback has no unit to register under.
            shlex.quote(f"--setenv={detach_records.REGISTRATION_ENV}={unit}"),
            "--collect",
            "--same-dir",
            "--quiet",
            # Without Type=exec a unit that cannot exec (a vanished cwd) is
            # reported as started and then collected; with it systemd-run exits
            # non-zero, which `exec` hands back as the launch exit the dispatcher
            # already reports as "did not start".
            "--property=Type=exec",
            # For what runs in the unit itself: the whole build without a scope.
            f"--property=TimeoutStopSec={UNIT_STOP_SECONDS}",
            # A transient unit inherits the USER MANAGER's environment, not this
            # ssh session's, and bakar is a uv tool on ~/.local/bin - absent from
            # the manager's PATH on a normal box. Hand over the session PATH,
            # which preflight_remote has already proven carries bakar.
            "--setenv=PATH",
            # The wrapper writes the log and the rc sentinel under
            # $XDG_RUNTIME_DIR, and it runs as the unit's own bash. Forward the
            # value explicitly rather than betting on the user manager carrying
            # it: the follower resolves the same path from the marker below, and
            # the two must not be able to disagree.
            "--setenv=XDG_RUNTIME_DIR",
            '"${setenv[@]}"',
            *[f"--setenv={name}" for name in env],
            "--",
            "bash",
            "-c",
            # systemd expands `${VAR}` and collapses `$$` inside the payload even
            # within shell quotes; build_cmd carries user argv and paths.
            shlex.quote(escape_for_systemd_run(wrapped)),
        ]
    )
    # A detached dispatch never falls back to the coupled build: it would stream
    # for hours with no handle. The marker lets the dispatcher refuse up front.
    fallback = [f"echo {_NO_UNIT_MARKER}", f"exit {_NO_UNIT_EXIT}"] if spec.detach else [*lock_lines, exec_line]
    # BAKAR_DISPATCH_START fences run-id discovery: a discovered run dir older
    # than this remote-clock timestamp predates the dispatch and is discarded.
    #
    # UTC, deliberately - `date -u`. The marker is only ever string-compared
    # against a run DIRECTORY NAME, and those come from RunLog.run_id, which
    # formats `datetime.now(UTC)`. Both sides read UTC, so the comparison holds
    # in every timezone and across a DST fall-back, where a local-time fence
    # let a run created before the dispatch sort at or after it in the
    # repeated hour.
    #
    # `|| exit 1`: if the replicated cwd is missing on the remote, fail loudly
    # instead of silently running the build in $HOME (the wrong directory).
    #
    # The unit/log markers are echoed BEFORE the launch so the local side holds
    # them even when systemd-run itself then fails to start the unit.
    return "\n".join(
        [
            f"cd {shlex.quote(str(cwd))} || exit 1",
            f'echo "BAKAR_DISPATCH_START=$(date -u +{RUN_ID_TS_FORMAT})"',
            # Ahead of the probe, so the unit and the coupled fallback share them.
            *_export_lines(env),
            # Here and not in the payload: the unit is given this shell's PATH by name.
            *spec.host_bakar.path_lines(),
            'if command -v systemd-run >/dev/null 2>&1 && [ -n "${XDG_RUNTIME_DIR:-}" ] &&'
            # A service, like the launch: old systemd does not check the form in scope mode.
            " systemd-run --user --collect --quiet --setenv=PATH -- true >/dev/null 2>&1; then",
            # printf with a literal format, not `echo "...={unit}"`: inside double
            # quotes an interpolated unit carrying `$(...)` would be COMMAND
            # SUBSTITUTED on the remote. Only tests pass `unit` today, but it is
            # public API and every one of its siblings here is already quoted.
            f"  printf 'BAKAR_DISPATCH_UNIT=%s\\n' {shlex.quote(unit)}",
            # The log marker reports the EXPANDED path, so the follower and
            # `bakar stop --on` never have to re-derive $XDG_RUNTIME_DIR
            # themselves and cannot resolve a different file than the wrapper
            # writes.
            f"  printf 'BAKAR_DISPATCH_LOG=%s\\n' {log}",
            # Detaching only buys anything while the user manager lives. Without
            # `loginctl enable-linger` that manager is stopped when the user's
            # last session ends, taking its transient units - and the build -
            # with it, which is the failure this whole path exists to remove.
            # Report the condition rather than enabling linger unasked: that is a
            # persistent change to the remote host and nobody here can consent to
            # it. Reported, not fixed, so the caller can turn it into a hint.
            '  loginctl show-user "$USER" -p Linger --value 2>/dev/null | grep -qx yes ||'
            ' echo "BAKAR_DISPATCH_WARN=linger-disabled"',
            *setenv_lines,
            f"  {detached}",
            "fi",
            *fallback,
        ]
    )
