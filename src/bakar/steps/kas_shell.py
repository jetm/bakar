"""Run ``kas shell`` and the other kas subcommands, and gate a launch on the caches.

Split out of :mod:`bakar.steps.kas_build`, which imports this module, so nothing
here may import ``kas_build`` at run time. ``kas_build`` and
:mod:`bakar.steps.kas_graph_capture` read these names through the module object,
so a test patches them here.
"""

from __future__ import annotations

import errno
import os
import shutil
import subprocess
import tempfile
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rich.markup import escape

from bakar import build_stop, cache_mounts, hashserv
from bakar.fmt import neutralize
from bakar.kas_errors import KasConfigError
from bakar.release_workspace import ReleaseRoutingError
from bakar.steps import kas_env, repo_reuse
from bakar.steps import kas_yaml as step_yaml
from bakar.steps.kas_lock import _lock_refusal_message, clear_stale_bitbake_locks
from bakar.steps.lock_marker import LockHeldByPeerError, lock_owner_marker, peer_lock_reason

if TYPE_CHECKING:
    from collections.abc import Generator
    from typing import IO

    from bakar.config import BuildConfig
    from bakar.observability import RunLogger
    from bakar.steps.kas_build import KasBuildContext


def cache_mount_refusal(cfg: BuildConfig) -> str | None:
    """Return a refusal message when bitbake must not be launched, else ``None``.

    Called at the head of every launch function (:func:`run_build`,
    :func:`run_shell_live`, :func:`run_shell_capture`), before
    ``clear_stale_bitbake_locks`` and before environment assembly. Checks
    cache-mount readiness first (cache-mount-readiness spec, launch-gate
    requirement): a blocking directory - unresponsive, errored, or a
    fallback to local disk where fstab declares NFS - means bitbake would
    otherwise parse against a cache that is wedged or silently not shared.
    Every effective cache target blocks on the same problem, regardless of
    criticality (see :attr:`~bakar.cache_mounts.CacheMountStatus.blocking`) - the
    spec's "any effective cache directory" wording carries no carve-out for a
    non-critical (ccache) target. Only when no cache mount is blocking does
    it fall through to :func:`bakar.hashserv.daemon_state_refusal`
    (daemon-state-filesystem-guard spec, hard-stop requirement), which
    refuses a hashserv/prserv state directory sitting on a network
    filesystem.
    """
    detail = cache_mounts.cache_mount_blocking_detail(cache_mounts.assess_cache_mounts(cfg.effective_cache_targets))
    if detail is not None:
        return f"{detail}; {cache_mounts.CACHE_MOUNT_REMEDIATION_HINT}"
    return hashserv.daemon_state_refusal(cfg)


@dataclass(frozen=True, kw_only=True, slots=True)
class ShellCapture:
    """Where a captured kas shell command writes its output and how its process is run."""

    stdout_path: Path
    stderr_path: Path | None = None
    step: str = "kas_shell_capture"
    python_executable: Path | None = None
    env_overrides: dict[str, str] | None = None
    timeout: float | None = None
    isolate_process_group: bool = False
    #: False when the caller owns the step's events: the capture then logs none of
    #: its own step_start, step_ok or step_fail (a refusal becomes a warning), so
    #: a caller that logs one step for the whole check does not leave a second,
    #: differently named failed step beside it.
    emit_events: bool = True


@dataclass(frozen=True, kw_only=True, slots=True)
class KasSubcommand:
    """One kas subcommand invocation plus where its output goes and how long it may run."""

    subcommand: str
    extra_args: list[str]
    step: str = "kas_subcommand"
    capture_to: Path | None = None
    timeout: float | None = None


# Host prerequisite failures raised while a kas run is prepared or spawned.
# The same five are caught at the CLI for the printed error line; the steps
# record them so the run record names the cause instead of ``wrapper-crash``.
_HOST_PREREQUISITE_ERRORS = (
    kas_env.BuildtoolsMissingError,
    kas_env.BitbakeBinMissingError,
    kas_env.KasMissingError,
    hashserv.NetworkStateDirError,
    ReleaseRoutingError,
)
_HOST_PREREQUISITE_REASON = "host-prerequisite"


@contextmanager
def _preparing_step(log: RunLogger, step: str | None) -> Generator[None]:
    """Fail ``step`` when preparing or spawning its kas run raises, then re-raise.

    ``step`` is None when the caller records the failure itself.
    """
    try:
        with kas_env.naming_missing_kas():
            yield
    except KasConfigError as exc:
        if step is not None:
            log.step_fail(step, reason="kas-config", exit_code=1, error=exc.summary)
        raise
    except _HOST_PREREQUISITE_ERRORS as exc:
        if step is not None:
            log.step_fail(step, reason=_HOST_PREREQUISITE_REASON, exit_code=1, error=str(exc))
        raise


def _kas_arg_for_step(log: RunLogger, step: str | None, *args: Any) -> str:
    """``step_yaml._build_kas_arg(*args)``, failing ``step`` when it cannot prepare the configuration."""
    with _preparing_step(log, step):
        return step_yaml._build_kas_arg(*args)


def _ctx_kas_arg(ctx: KasBuildContext, step: str | None) -> str:
    """The kas argument ``ctx`` already carries, else one prepared for ``step``.

    Preparing takes the workspace lock and rewrites the generated YAML, so a run
    that follows a build on the same configuration must not do it again.
    """
    if ctx.kas_arg is not None:
        return ctx.kas_arg
    return _kas_arg_for_step(ctx.log, step, ctx.cfg, ctx.kas_yaml, ctx.overlay_source, ctx.extra_overlays)


def _finish_step(log: RunLogger, step: str, rc: int) -> None:
    """Log a step's terminal event, deriving pass/fail from its exit code.

    Sister helper for :func:`run_shell` and :func:`run_shell_capture`, which
    both wrap a subprocess whose only signal is a return code. Centralizes the
    ``reason`` string shape and ensures the structured ``exit_code`` field is
    always attached to ``step_fail`` events, not just embedded in the reason
    string.
    """
    if rc != 0:
        log.step_fail(step, reason=f"exit_code={rc}", exit_code=rc)
    else:
        log.step_ok(step, exit_code=rc)


def run_shell(
    ctx: KasBuildContext,
    args: list[str],
    command: str | None = None,
    *,
    take_lock_marker: bool = False,
) -> int:
    """Drop into a ``kas shell`` on the host, passing through extra args.

    When ``command`` is provided, kas runs it non-interactively
    via ``-c <command>`` instead of opening an interactive shell. The
    overlay is layered in via the same colon-joined arg as ``run_build``.

    The host must have the bitbake build prereqs installed (zstd, git, ...)
    and a bitbake-supported Python on PATH.

    ``take_lock_marker`` is an explicit opt-in from the caller: it runs the
    stale-lock gate before the launch and holds the lock-owner marker around
    the child. It is deliberately not derived from ``command``, because
    ``bakar bitbake --task devshell`` passes a command and an interactive
    session must not hold a marker for its unbounded lifetime.
    """
    cfg, log = ctx.cfg, ctx.log
    log.step_start("kas_shell", command=command)
    try:
        if take_lock_marker:
            cache_refusal = cache_mount_refusal(cfg)
            if cache_refusal is not None:
                log.step_fail("kas_shell", reason=cache_refusal, exit_code=1)
                return 1
            lock_outcome = clear_stale_bitbake_locks(cfg)
            for removed_path in lock_outcome.removed:
                log.warn(f"removed stale bitbake lock: {neutralize(removed_path)} (owning process was gone)")
            if lock_outcome.refusal is not None:
                log.step_fail("kas_shell", reason=_lock_refusal_message(lock_outcome.refusal), exit_code=1)
                return 1
        kas_arg = _ctx_kas_arg(ctx, "kas_shell")
        exe = "kas"
        cmd = [exe, "shell", kas_arg]
        if command is not None:
            cmd.extend(["-c", command])
        cmd.extend(args)
        with _preparing_step(log, "kas_shell"):
            env = kas_env._build_env(cfg, eventlog_path=str(log.eventlog_path))
        marker = lock_owner_marker(cfg, log) if take_lock_marker else nullcontext()
        with marker:
            with _preparing_step(log, "kas_shell"):
                proc = subprocess.Popen(cmd, cwd=cfg.bsp_root, env=env)
            # A reuse build holds the workspace's whole-run lock; keep it for the child's own life.
            repo_reuse.keep_in_use_until_exit(cfg.workspace, proc)
            rc = proc.wait()
    except LockHeldByPeerError as exc:
        log.step_fail("kas_shell", reason=peer_lock_reason(exc), exit_code=1)
        return 1
    except kas_env.KasMissingError:
        raise  # the step is already failed, with its cause
    except OSError as exc:
        log.step_fail("kas_shell", reason=f"unexpected {type(exc).__name__}: {neutralize(exc)}", exit_code=1)
        raise
    _finish_step(log, "kas_shell", rc)
    return rc


#: Grace window for reaping a capture the escalation ladder has just killed.
#: The ladder already spent its own SIGTERM->SIGKILL wait before returning, so
#: anything still unreaped here is stuck in uninterruptible state and waiting
#: longer would only re-block the teardown the timeout exists to unblock.
_CAPTURE_REAP_TIMEOUT_S = 5.0


def run_shell_capture(ctx: KasBuildContext, command: str, capture: ShellCapture) -> int:
    """Run ``kas shell -c <command>`` with output captured to file.

    Sister to :func:`run_shell`. Same env+cwd plumbing via
    :func:`_build_env`; the only difference is that stdout and stderr
    are merged and redirected to ``stdout_path`` instead of inheriting
    the parent terminal. Returns the kas exit code.

    Pass ``stderr_path`` to split the two streams instead: stdout stays
    clean in ``stdout_path`` and kas's own diagnostics (INFO progress
    chatter, error text) land in ``stderr_path``. Callers that treat the
    whole capture as a payload - ``bakar getvar`` reading
    ``bitbake-getvar --value`` - need the split; callers that scan the
    merged log for failure signatures (triage, stress-parse) must not
    pass it.

    Used by :mod:`bakar.steps.stress_parse` to capture each
    ``bitbake -p`` iteration's output to its own log file for offline
    fork-race signature scanning.

    ``python_executable`` is forwarded to :func:`_build_env` so the
    kas shell's PATH and BB_PYTHON3 point at a caller-chosen interpreter
    (obmalloc-patch validation).

    ``timeout`` bounds the wait in seconds and raises
    :exc:`subprocess.TimeoutExpired` when it fires; a Ctrl-C during the wait
    raises :exc:`KeyboardInterrupt` instead. Both escalate the child the same
    way before re-raising, via :func:`bakar.build_stop.escalate_process_tree`.
    A Ctrl-C during that escalation does not cancel it; after the reap,
    :exc:`KeyboardInterrupt` is raised even when a timeout started it.
    It defaults to None - unbounded - because a deadline
    chosen for one caller is wrong for the other seven, several of which wrap
    a full build or a stress-parse loop. Raising rather than returning a
    sentinel keeps a timeout distinguishable from a command that merely
    exited non-zero.

    ``isolate_process_group`` puts the child in its own session, which is a
    precondition for the host-mode escalation above rather than a
    convenience: without it the child shares bakar's process group and the
    ladder refuses to signal it. It defaults to False so the callers that
    never time out keep the signal-propagation behaviour they have today - a
    Ctrl-C at the terminal reaches a shared-group child and would not reach
    an isolated one.
    """
    cfg, log = ctx.cfg, ctx.log
    stdout_path, stderr_path, step = capture.stdout_path, capture.stderr_path, capture.step
    timeout, isolate_process_group = capture.timeout, capture.isolate_process_group
    emit = capture.emit_events

    def step_fail(reason: str, **fields: Any) -> None:
        if emit:
            log.step_fail(step, reason=reason, **fields)
        else:
            log.warn(f"{step}: {escape(reason)}")

    def refused(reason: str) -> int:
        step_fail(reason, exit_code=1)
        # A caller that owns the step's events logs the one failed step itself, so it needs the cause, not a bare 1.
        if not emit:
            raise RuntimeError(reason)
        return 1

    if emit:
        log.step_start(step, command=command, stdout_path=str(stdout_path))

    refusal = cache_mount_refusal(cfg)
    if refusal is not None:
        return refused(refusal)

    try:
        lock_outcome = clear_stale_bitbake_locks(cfg)
    except LockHeldByPeerError as exc:
        return refused(peer_lock_reason(exc))
    for removed_path in lock_outcome.removed:
        log.warn(f"removed stale bitbake lock: {neutralize(removed_path)} (owning process was gone)")
    if lock_outcome.refusal is not None:
        return refused(_lock_refusal_message(lock_outcome.refusal))

    owned_step = step if emit else None
    kas_arg = _ctx_kas_arg(ctx, owned_step)
    exe = "kas"
    cmd = [exe, "shell", kas_arg, "-c", command]
    try:
        stdout_path.parent.mkdir(parents=True, exist_ok=True)
        if stderr_path is not None:
            stderr_path.parent.mkdir(parents=True, exist_ok=True)
        with ExitStack() as stack:
            stack.enter_context(lock_owner_marker(cfg, log))
            fh = stack.enter_context(stdout_path.open("wb"))
            stderr_target: int | IO[bytes] = subprocess.STDOUT
            if stderr_path is not None:
                stderr_target = stack.enter_context(stderr_path.open("wb"))
            with _preparing_step(log, owned_step):
                env = kas_env._build_env(
                    cfg,
                    python_executable=capture.python_executable,
                    eventlog_path=str(log.eventlog_path),
                )
            # Applied here rather than inside _build_env so an override reaches
            # only the caller that asked for it. SHELL is the motivating case:
            # kas hands a -c payload to $SHELL, so a bash-only payload needs it
            # pinned - but `bakar shell` spawns $SHELL as the user's interactive
            # shell, and pinning it there would silently replace their shell.
            if capture.env_overrides:
                env.update(capture.env_overrides)
            with _preparing_step(log, owned_step):
                proc = subprocess.Popen(
                    cmd,
                    cwd=cfg.bsp_root,
                    env=env,
                    stdout=fh,
                    stderr=stderr_target,
                    start_new_session=isolate_process_group,
                )
            repo_reuse.keep_in_use_until_exit(cfg.workspace, proc)
            try:
                rc = proc.wait(timeout=timeout)
            except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
                interrupted = isinstance(exc, KeyboardInterrupt)
                if not isolate_process_group:
                    # Not isolated: this child shares bakar's own process group,
                    # so escalate_process_tree's pgid check would refuse it
                    # outright for a caller that never asked for any of this -
                    # the seven callers that never pass timeout= still raise
                    # KeyboardInterrupt here on an ordinary Ctrl-C.
                    # Propagate exactly as it did before this timeout/escalation
                    # path existed: no warn, no step_fail, no escalation attempt.
                    raise
                reason = "interrupted" if interrupted else f"no exit after {timeout:.0f}s"
                log.warn(f"{step}: {reason}; escalating the capture's process tree")
                with build_stop.sigint_ignored() as ignored:
                    build_stop.escalate_process_tree(proc.pid, log.run_dir)
                    # Reap so the killed child does not linger as a zombie holding
                    # the redirected file descriptors open.
                    with suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=_CAPTURE_REAP_TIMEOUT_S)
                step_fail(reason, exit_code=proc.returncode)
                if ignored.seen:
                    # A Ctrl-C meanwhile asked to end the command, and a caller may go on after a timeout.
                    raise KeyboardInterrupt from exc
                raise
    except LockHeldByPeerError as exc:
        return refused(peer_lock_reason(exc))
    except kas_env.KasMissingError:
        raise
    except OSError as exc:
        step_fail(f"unexpected {type(exc).__name__}: {neutralize(exc)}", exit_code=1)
        raise
    if emit:
        _finish_step(log, step, rc)
    return rc


def _run_kas_child(cmd: list[str], cfg: BuildConfig, timeout: float | None, **popen_kwargs: Any) -> int:
    """``subprocess.run(cmd).returncode``, with a reuse build's whole-run lock kept for the child's life.

    ``subprocess.run`` never exposes the child's pid, so while this process
    holds the workspace's in-use lock the child is spawned and waited on by hand,
    with the same kill-on-timeout and kill-on-interrupt ``subprocess.run`` does.
    """
    if not repo_reuse.holds_in_use(cfg.workspace):
        return subprocess.run(  # pragma: no cover
            cmd, cwd=cfg.bsp_root, check=False, timeout=timeout, **popen_kwargs
        ).returncode
    with subprocess.Popen(cmd, cwd=cfg.bsp_root, **popen_kwargs) as proc:
        repo_reuse.keep_in_use_until_exit(cfg.workspace, proc)
        try:
            return proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise
        except BaseException:
            proc.kill()
            raise


def _run_kas_into(target: Path, cmd: list[str], cfg: BuildConfig, timeout: float | None, env: dict[str, str]) -> int:
    """Run kas with its stdout in ``target``, which is replaced only when kas exits 0.

    A target that is no regular file (a pipe, a device), or that may not be
    written, is opened directly: the first cannot be replaced, and replacing the
    second would get around its permissions. Where the directory takes no
    sibling, or the target is a mount point, the captured content is copied into
    the target instead of renamed over it.
    """
    partial = None
    if not target.exists() or (target.is_file() and os.access(target, os.W_OK)):
        real = target.resolve()  # a linked target stays a link
        sibling = True
        try:
            fd, name = tempfile.mkstemp(dir=real.parent, prefix=".bakar-capture.", suffix=".tmp")
        except OSError as exc:
            # A missing target could not be created afterwards either, so fail before kas runs.
            if exc.errno not in (errno.EACCES, errno.EPERM, errno.EROFS) or not real.exists():
                raise
            sibling = False
            fd, name = tempfile.mkstemp(prefix=".bakar-capture.", suffix=".tmp")
        partial = Path(name)
    if partial is None:
        with target.open("wb") as fh:
            return _run_kas_child(cmd, cfg, timeout, stdout=fh, env=env)
    try:
        with os.fdopen(fd, "wb") as fh:
            rc = _run_kas_child(cmd, cfg, timeout, stdout=fh, env=env)
        if rc == 0 and not sibling:
            shutil.copyfile(partial, real)
        elif rc == 0:
            if real.exists():
                shutil.copymode(real, partial)
            else:
                umask = os.umask(0)
                os.umask(umask)
                partial.chmod(0o666 & ~umask)
            try:
                partial.replace(real)
            except OSError as exc:
                if exc.errno != errno.EBUSY:
                    raise
                shutil.copyfile(partial, real)
        return rc
    finally:
        partial.unlink(missing_ok=True)


def run_kas_subcommand(ctx: KasBuildContext, invocation: KasSubcommand) -> int:
    """Run a kas subcommand (e.g. ``dump``, ``lock``) with overlay assembly.

    Sister to :func:`run_shell`/:func:`run_shell_capture`. Runs ``kas`` and
    layers the overlay in via
    the same colon-joined arg as :func:`run_build`. Used by ``bakar dump``
    (subcommand ``dump``) and the BYO path of ``bakar lock`` (subcommand
    ``lock``).

    ``step`` names the event-log step this call reports under - defaulting to
    the generic ``kas_subcommand`` these two commands log unchanged. The
    post-build graph capture's kas-dump target resolution passes its own
    distinct name (``graph_capture_kas_dump``) so its failures never share an
    event-log step name with a genuine ``bakar dump``/``bakar lock`` failure -
    see :mod:`bakar.triage`'s ``_POST_BUILD_STEPS``, which used to exclude the
    shared name unconditionally and could have suppressed a real failure from
    either command had one ever run against the build's own persistent
    ``RunLogger`` instead of the ephemeral one both currently use.

    When ``capture_to`` is a path, the subprocess stdout is streamed to disk
    instead of buffering large ``kas dump`` output in memory, and the path is
    replaced only when kas exits 0; when None, stdout inherits the parent
    terminal. Returns the kas exit code.

    ``timeout`` bounds the wait in seconds; it defaults to None (unbounded) so
    the two existing callers - ``bakar dump`` and the BYO path of ``bakar
    lock`` - keep today's behaviour. A timeout returns 124 (the shell
    convention for a timed-out command) rather than raising: this command
    never holds the bitbake lock, so unlike :func:`run_shell_capture` a hang
    here costs only a wasted wait, not a stranded lock, and the existing
    non-zero-rc handling below already gives every caller a path to treat
    "could not run this" as a plain failure. ``subprocess.run``'s own
    ``timeout`` kills the direct child.
    """
    cfg, log = ctx.cfg, ctx.log
    subcommand, extra_args, step = invocation.subcommand, invocation.extra_args, invocation.step
    capture_to, timeout = invocation.capture_to, invocation.timeout
    log.step_start(step, subcommand=subcommand)
    kas_arg = _ctx_kas_arg(ctx, step)
    exe = "kas"
    cmd = [exe, subcommand, kas_arg, *extra_args]
    try:
        with _preparing_step(log, step):
            env = kas_env._build_env(cfg, ensure_hashserv=False, eventlog_path=str(log.eventlog_path))
            if capture_to is not None:
                capture_to.parent.mkdir(parents=True, exist_ok=True)
                rc = _run_kas_into(capture_to, cmd, cfg, timeout, env)
            else:
                rc = _run_kas_child(cmd, cfg, timeout, env=env)
    except kas_env.KasMissingError:
        raise
    except OSError as exc:
        log.step_fail(step, reason=f"unexpected {type(exc).__name__}: {neutralize(exc)}")
        raise
    except subprocess.TimeoutExpired:
        # subprocess.run's own timeout already killed and reaped the direct child.
        log.step_fail(step, reason=f"{subcommand} timed out after {timeout:.0f}s")
        return 124
    if rc != 0:
        log.step_fail(step, reason=f"{subcommand} exited {rc}")
    else:
        log.step_ok(step, exit_code=rc)
    return rc
