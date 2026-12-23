"""Dispatch a meta-avocado build to a release workspace on another host.

The general ``--on`` path mirrors a whole workspace with rsync. A meta-avocado
build does not: the remote host already holds a workspace for the build's
release, so only the meta-avocado checkout's state travels - as a commit pushed
to ``refs/bakar/<name>/<commit12>`` of the remote clone and checked out as a
linked worktree at ``<worktree_root>/<name>/meta-avocado``. The remote build then runs from
that worktree with ``BAKAR_REPO_POLICY=reuse``, so the shared side checkouts in
the workspace are classified and reused rather than moved.

Every check that can refuse runs before the first remote write, and nothing
here deletes anything on the remote. That first write is the copy of the running
bakar the host lacks; when it cannot be installed, the host's own bakar is checked
before anything else is written.
"""

from __future__ import annotations

import os
import shlex
import socket
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from rich.markup import escape

from bakar.detach_records import REMOVED_ENV
from bakar.gitutil import run_git
from bakar.release_workspace import (
    DEFAULT_BUILD_DIR_TEMPLATE,
    REPO_POLICY_ENV,
    REPO_POLICY_REUSE,
    ReleaseRoutingError,
    is_valid_delivered_name,
    parse_repo_policy,
    worktree_build_dir_name,
)
from bakar.steps import (
    dispatch_follow,
    dispatch_script,
    dispatch_ssh,
    host_copy,
    kas_pins,
    layer_delivery,
    layer_delivery_remote,
    pin_probe,
    repo_reuse,
)
from bakar.steps import remote_dispatch as rd
from bakar.steps.host_copy_script import COPY_USE_LOCK_WAIT_SECONDS

if TYPE_CHECKING:
    from collections.abc import Callable

    from bakar.bsp_detect import LayerRepo
    from bakar.steps.host_copy_script import HostBakar
    from bakar.worktree import LinkedWorktree

console = dispatch_ssh.console

# Answered only by a bakar that carries release-workspace dispatch: an older one
# exits non-zero on the unknown key, and it would also ignore BAKAR_REPO_POLICY.
_CAPABILITY_KEY = "dispatch.snapshot_untracked_cap_mb"
# Answered only by a bakar that carries layer-repository dispatch, for the same reason.
_LAYER_CAPABILITY_KEY = "dispatch.layer_repo_dir"
_META_AVOCADO_LABEL = "meta-avocado"
_LAYER_LABEL = "layer repository"
_PIN_CHECK_ON_HOST_NOTE = "the shared-clone pin check runs on the host when the build starts"
# How many untracked paths the plan names before summarising the rest.
_PLAN_UNTRACKED_SHOWN = 20
# Bounds the delivery push so a dead link ends it through the keepalive instead of hanging.
_PUSH_SSH_COMMAND = shlex.join(["ssh", *dispatch_ssh.SSH_BOUND_OPTS, "-o", "BatchMode=yes"])


def _sync_repair(kas_yaml: Path, host: str) -> str:
    """The ``bakar sync`` line a refusal tells the user to run, quoted for a shell."""
    return shlex.join(["bakar", "sync", str(kas_yaml), "--on", host])


_GIT_CONFIG_TIMEOUT_SECONDS = 10


def _user_ssh_configured(checkout: Path, env: dict[str, str]) -> bool:
    """True when the user already chose a git ssh command, or when we cannot tell.

    ``GIT_SSH_COMMAND`` / ``GIT_SSH`` in ``env`` and a non-empty
    ``core.sshCommand`` both count. A timeout, a missing git or any exit other
    than "key absent" (status 1, no output) is UNKNOWN and also counts: replacing
    a command we could not read would override the user's choice.
    """
    if env.get("GIT_SSH_COMMAND") or env.get("GIT_SSH"):
        return True
    result = run_git(
        ["git", "-C", str(checkout), "config", "--get", "core.sshCommand"], timeout=_GIT_CONFIG_TIMEOUT_SECONDS
    )
    if result is None:
        return True
    if result.returncode == 0:
        return bool(result.stdout.strip())
    return result.returncode != 1 or bool(result.stdout.strip())


class KasArgError(Exception):
    """A kas argument segment cannot be named relative to the delivered checkout."""


def _relative_to_checkout(segment: str, checkout: Path, cwd: Path, label: str = _META_AVOCADO_LABEL) -> str:
    """Return ``segment`` as a path relative to ``checkout``, resolving it from ``cwd``.

    The lexical form is tried first because ``checkout`` arrives as the logical
    (unresolved) path; the resolved form catches a segment that reaches the same
    file through a different symlink route.
    """
    raw = Path(segment)
    candidate = raw if raw.is_absolute() else cwd / raw
    lexical = Path(os.path.normpath(candidate))
    try:
        return lexical.relative_to(Path(os.path.normpath(checkout))).as_posix()
    except ValueError:
        pass
    try:
        return Path(os.path.realpath(candidate)).relative_to(Path(os.path.realpath(checkout))).as_posix()
    except ValueError:
        raise KasArgError(
            f"kas file {segment!r} is outside the {label} checkout {checkout}, "
            "so it would not exist in the delivered worktree"
        ) from None


def rewrite_kas_arg(kas_arg: str, checkout: Path, cwd: Path, label: str = _META_AVOCADO_LABEL) -> str:
    """Rewrite a colon-joined kas argument to paths relative to ``checkout``."""
    return ":".join(_relative_to_checkout(segment, checkout, cwd, label) for segment in kas_arg.split(":"))


def with_workspace_option(argv: list[str], workspace: Path) -> list[str]:
    """Return ``argv`` with ``--workspace <workspace>`` added, before a ``--`` terminator when there is one."""
    option = ["--workspace", str(workspace)]
    if "--" in argv:
        at = argv.index("--")
        return [*argv[:at], *option, *argv[at:]]
    return [*argv, *option]


def strip_workspace_option(args: list[str]) -> list[str]:
    """Drop ``-w``/``--workspace`` and its value: the remote cwd decides the workspace.

    Short tokens go through :func:`remote_dispatch.strip_short_option`, so the
    ``w`` of a cluster such as ``-kw /ws`` is removed with its value while a
    ``w`` inside another option's value (``-tweston``) is not an option at all.
    """
    result: list[str] = []
    skip_next = False
    for arg in args:
        if skip_next:
            skip_next = False
            continue
        if arg == "--workspace":
            skip_next = True
            continue
        if arg.startswith("--workspace="):
            continue
        kept, skip_next = rd.strip_short_option(arg, "w")
        if kept is not None:
            result.append(kept)
    return result


def build_remote_argv(local_args: list[str], kas_arg: str, rewritten_kas: str) -> list[str]:
    """Return the forwarded argv with dispatch options and ``-w`` removed and the kas token rewritten."""
    argv = strip_workspace_option(rd.strip_dispatch_options(local_args))
    try:
        index = argv.index(kas_arg)
    except ValueError:
        raise KasArgError(f"kas argument {kas_arg!r} not found in the forwarded command line") from None
    argv[index] = rewritten_kas
    return argv


def remote_env(build_dir_template: str | None, worktree_value: str, *, kas_arg: str, workspace: str) -> dict[str, str]:
    """Forwarded ``BAKAR_*``/``KAS_*`` variables for the remote build.

    ``KAS_WORK_DIR`` names a local directory, and the remote workspace is chosen
    by where the delivered worktree sits, so it is dropped.

    ``BAKAR_DISPATCH_KAS`` (the kas argument as rewritten for the host) and
    ``BAKAR_DISPATCH_WORKSPACE`` come from the dispatch itself, never from the
    caller's environment, so the host run records where its kas file and
    workspace are.
    """
    env = {
        k: v
        for k, v in os.environ.items()
        if k.startswith(("BAKAR_", "KAS_")) and k != "KAS_WORK_DIR" and k not in REMOVED_ENV
    }
    env[REPO_POLICY_ENV] = REPO_POLICY_REUSE
    # Always sent: the remote's own config must not pick another directory than
    # the one the plan names and the remote run is scoped to.
    # ``{worktree}`` is filled in here: the host derives it from the checkout
    # directory, which is meta-avocado for every meta-avocado delivery and the
    # layer name for every delivery of one layer, and would key all of them to one
    # build directory. The value holds only [A-Za-z0-9._-], so no brace.
    env["BAKAR_WORKTREE_BUILD_DIR"] = (build_dir_template or DEFAULT_BUILD_DIR_TEMPLATE).replace(
        "{worktree}", worktree_value
    )
    env["BAKAR_DISPATCH_KAS"] = kas_arg
    env["BAKAR_DISPATCH_WORKSPACE"] = workspace
    return env


def _check_remote_capability(host: str, capability_key: str) -> bool:
    """Refuse a host whose own bakar predates release-workspace dispatch, whatever ``--yes`` says.

    The version check is overridable, and an older remote bakar runs plain kas:
    it ignores ``BAKAR_REPO_POLICY=reuse`` and moves the workspace's shared
    clones to their pins. Asking for a setting only this change added is a
    read-only probe that such a bakar fails.
    """
    result = dispatch_ssh._ssh_bash_capture(host, f"bakar settings get {shlex.quote(capability_key)}\n")
    if result.returncode == 0:
        return True
    if result.returncode == 255:
        console.print(f"[red]could not probe the bakar on {escape(host)}[/] (ssh exit 255).")
        if result.stderr.strip():
            console.print(result.stderr.strip(), markup=False)
        return False
    # Any other exit is ambiguous: an older bakar rejects the unknown key, but a
    # current one with a broken config fails the same probe, so the remote's own
    # words are shown instead of asserting which it was.
    stderr = "\n".join(result.stderr.strip().splitlines()[:5])
    shown = escape(stderr) if stderr else "(no stderr)"
    if capability_key == _LAYER_CAPABILITY_KEY:
        console.print(
            f"[red]could not confirm that the bakar on {escape(host)} supports layer-repository dispatch[/] "
            f"(exit {result.returncode}): {shown}; it does not know {escape(capability_key)}. "
            "An older bakar would build a "
            "layer entry with the kas policy and move the workspace's shared clones off their pins; update bakar on "
            "the host, or install uv on the host, so that a copy of this bakar can run there. "
            "--yes does not override this."
        )
        return False
    console.print(
        f"[red]could not confirm that the bakar on {escape(host)} supports release-workspace dispatch[/] "
        f"(exit {result.returncode}): {shown}; if that bakar predates this "
        "feature, update it, or install uv on the host, so that a copy of this bakar can run there. "
        f"Without the feature {REPO_POLICY_ENV} would be ignored "
        "and the workspace's shared clones moved off their pins; --yes does not override this."
    )
    return False


def _check_copy_loads(host: str, host_bakar: HostBakar, *, query: bool = False) -> int:
    """Refuse, before the first write of the delivery, a host whose configuration the copy cannot load.

    bakar reads the host's configuration before any command, so a file the copy
    rejects would otherwise stop the build only after the ref and the worktree
    are in place. Returns 0, or the status the dispatch exits with. A failed
    connection and a copy that went away say so, because neither is a fault of
    the host's configuration; ``query`` picks the statuses a query documents.
    """
    script = host_bakar.script(f"bakar settings get {_CAPABILITY_KEY}")
    # Longer than the script's own lock wait, so a held lock is reported by the host and not cut off here.
    timeout = COPY_USE_LOCK_WAIT_SECONDS + dispatch_ssh.PROBE_TIMEOUT_SECONDS
    result = dispatch_ssh._ssh_bash_capture(host, script, timeout=timeout)
    if result.returncode == 0:
        return 0
    gone = host_copy.stopped_before_start(result, host_bakar)
    if gone is not None:
        console.print(gone, markup=False, soft_wrap=True)
        return 2 if query else result.returncode
    # A timed-out capture ends its stderr with "could not reach", which a host that is only slow does not deserve.
    timed_out = isinstance(result, dispatch_ssh.CaptureTimedOut)
    stderr = result.child_stderr if isinstance(result, dispatch_ssh.CaptureTimedOut) else result.stderr
    lines = "\n".join(stderr.strip().splitlines()[-5:]) or "(no stderr)"
    if result.returncode == _SSH_FAILURE_EXIT:
        cause = f"no answer within {timeout}s" if timed_out else "ssh exit 255"
        console.print(
            f"could not check the copy of bakar on {host} ({cause}); nothing was delivered:\n{lines}",
            markup=False,
            soft_wrap=True,
        )
        if query and timed_out:
            # Already reported; as a transport failure the caller would add "ssh failed".
            raise _QueryPreflightFailedError
        return _SSH_FAILURE_EXIT if query else 1
    console.print(
        f"the copy of bakar cannot start on {host} (exit {result.returncode}); nothing was delivered:\n{lines}",
        markup=False,
        soft_wrap=True,
    )
    return 1


@dataclass(frozen=True, kw_only=True, slots=True)
class AvocadoDispatchRequest:
    """One meta-avocado checkout's build, its release workspace, and the delivery settings for the host."""

    workspace: Path
    checkout: Path
    worktree: LinkedWorktree | None
    kas_yaml: Path
    kas_arg: str
    local_args: list[str]
    release: str
    worktree_root: Path | None
    build_dir_template: str | None
    cap_mb: int
    invoking_cwd: Path | None = None
    # ``None`` means "read them from the kas file"; ``{}`` is a real value (no pinned repositories).
    pinned_repos: dict | None = None
    workspace_source: str | None = None
    # Names the checkout in a refusal about a kas segment lying outside it.
    checkout_label: str = _META_AVOCADO_LABEL


@dataclass(frozen=True, kw_only=True, slots=True)
class DispatchTarget:
    """Where a dispatch's commit lands on the host and what the plan says about it.

    Everything that differs between delivering the meta-avocado checkout and
    delivering another repository is here; the core in :func:`_dispatch` holds the
    refusals, the plan, the push, the lock/marker script and the build guard once.
    """

    # Repository the commit is pushed to and the worktree is added to. ``None`` is
    # the workspace's ``meta-avocado`` clone, the same convention as
    # ``layer_delivery_remote.DeliveryTarget.repo_git``.
    repo_git: str | None
    # Directory holding the delivered worktree and its ``.<name>.*`` bookkeeping files.
    worktree_root: Path
    delivered_name: str
    # Build directory name inside the workspace.
    build_dir: str
    # What ``{worktree}`` in the build-directory template is filled with before it
    # is sent to the host, so the host's own derivation from the checkout directory
    # never decides the directory.
    worktree_value: str
    # The worktree's directory below ``<worktree_root>/<delivered_name>``.
    checkout_dirname: str = layer_delivery_remote.CHECKOUT_DIRNAME
    # The ``workspace:`` line of the plan.
    workspace_line: str
    # Setting the host's bakar must answer, or ``None`` to skip the capability probe.
    capability_key: str | None
    # Script that makes ``repo_git`` exist on the host, or ``None`` when it already does.
    # It runs after the host checks and before the push.
    ensure_repo_script: str | None
    # A layer's repository is bare and the remote build gets its workspace as an option,
    # because the delivered worktree has no main checkout beside the workspace.
    forward_workspace: bool = False
    # Plan line saying the host checks the shared clones itself at build start; when set,
    # the dispatch does not probe them from here.
    pin_check_note: str | None = None
    # The plan is printed ahead of a workspace refusal in a dry run.
    plan_before_refusal: bool = False


def _remote_repo(target: DispatchTarget, workspace: Path) -> str:
    """The host path of the repository the commit is pushed to."""
    return target.repo_git if target.repo_git is not None else f"{workspace}/meta-avocado"


def _admin_dir(target: DispatchTarget, remote_repo: str) -> str:
    """The git directory of ``remote_repo``: the repository itself when bare, else its ``.git``."""
    return remote_repo if target.repo_git is not None else f"{remote_repo}/.git"


def _layer_target(request: AvocadoDispatchRequest, layer: LayerRepo, layer_repo_dir: Path | None) -> DispatchTarget:
    """The target that delivers a layer repository into its own bare repository on the host."""
    # The name becomes a directory and a repository file name on the host.
    if not is_valid_delivered_name(layer.name):
        raise ReleaseRoutingError(f"layer repository name {layer.name!r} must match [A-Za-z0-9._-]+")
    # The host recognises a meta-avocado checkout by a directory of that name, so a
    # layer worktree named after the layer must not take it.
    if layer.name == layer_delivery_remote.CHECKOUT_DIRNAME:
        raise ReleaseRoutingError(
            f"layer repository name {layer.name!r} is the meta-avocado checkout directory name; "
            "the host would take the layer for meta-avocado"
        )
    name = layer_delivery.layer_delivery_name(layer)
    # The host's own derivation sees only the checkout directory (the layer name for
    # every delivery of this layer), so the template is sent with this value already
    # in place: two deliveries of one layer, two layers under one name and a layer
    # beside a meta-avocado file of the same stem each keep their own directory.
    worktree_value = f"{layer.name}-{name}"
    base = request.worktree_root if request.worktree_root is not None else request.workspace / ".bakar" / "worktrees"
    repos_dir = layer_repo_dir if layer_repo_dir is not None else request.workspace / ".bakar" / "layers"
    bare = f"{repos_dir}/{layer.name}.git"
    return DispatchTarget(
        repo_git=bare,
        worktree_root=base / layer.name,
        delivered_name=name,
        build_dir=worktree_build_dir_name(request.kas_yaml.stem, worktree_value, request.build_dir_template),
        worktree_value=worktree_value,
        checkout_dirname=layer.name,
        workspace_line=f"{request.workspace} ({request.workspace_source or 'release routing'})",
        capability_key=_LAYER_CAPABILITY_KEY,
        ensure_repo_script=layer_delivery_remote.ensure_bare_repo_script(bare),
        forward_workspace=True,
        pin_check_note=_PIN_CHECK_ON_HOST_NOTE,
        plan_before_refusal=True,
    )


def _meta_avocado_target(request: AvocadoDispatchRequest) -> DispatchTarget:
    """The target that delivers the meta-avocado checkout into the release workspace's own clone."""
    name = layer_delivery.delivered_name(request.checkout, request.worktree)
    root = request.worktree_root if request.worktree_root is not None else request.workspace / ".bakar" / "worktrees"
    return DispatchTarget(
        repo_git=None,
        worktree_root=root,
        delivered_name=name,
        build_dir=worktree_build_dir_name(request.kas_yaml.stem, name, request.build_dir_template),
        worktree_value=name,
        workspace_line=f"{request.workspace} ({request.workspace_source or 'release routing'})",
        capability_key=_CAPABILITY_KEY,
        ensure_repo_script=None,
    )


def dispatch_avocado_build(host: str, request: AvocadoDispatchRequest, flags: rd.DispatchFlags) -> int:
    """Deliver ``request.checkout`` to the ``request.release`` workspace on ``host`` and build there.

    ``checkout`` must already be the logical (unresolved) path: it is recorded
    in the remote marker as the delivery's source. ``invoking_cwd`` is where
    relative kas segments are resolved from (default: the current directory).
    Returns the remote build's exit code, 130 on Ctrl-C, or ``_DISPATCH_LOST_EXIT``
    when the log stream is lost while the build keeps running.
    """
    return _dispatch(host, request, flags, _meta_avocado_target)


def dispatch_layer_build(
    host: str,
    request: AvocadoDispatchRequest,
    layer: LayerRepo,
    layer_repo_dir: Path | None,
    flags: rd.DispatchFlags,
) -> int:
    """Deliver the layer repository ``layer`` to the ``request.release`` workspace on ``host`` and build there.

    ``request`` is the same description :func:`dispatch_avocado_build` takes, with
    ``workspace`` the routed workspace and ``checkout`` the layer's logical checkout;
    ``worktree`` and ``pinned_repos`` are not used. ``layer_repo_dir`` is the
    ``[dispatch] layer_repo_dir`` setting: the host directory holding the bare
    repositories, or ``None`` for ``<workspace>/.bakar/layers``. The commit goes to
    ``<layer_repo_dir>/<layer name>.git``, never to the workspace's meta-avocado
    clone, and the host's shared clones are checked by the host's own build.
    Returns what :func:`dispatch_avocado_build` returns.
    """
    layer_request = replace(request, checkout_label=_LAYER_LABEL, pinned_repos={})
    return _dispatch(host, layer_request, flags, lambda req: _layer_target(req, layer, layer_repo_dir))


@dataclass(frozen=True, kw_only=True, slots=True)
class _Delivered:
    """What a completed delivery leaves for the command that runs in the delivered worktree."""

    target: DispatchTarget
    remote_argv: list[str]
    remote_kas: str
    target_dir: Path
    root: Path
    name: str
    commit: str
    # Untracked kas files the stack does not include, left out of the snapshot (meta-avocado only).
    held_back: list[str]
    # The bakar the command runs: a copy of the local one, or the host's own.
    host_bakar: HostBakar


def _held_back_kas(request: AvocadoDispatchRequest, remote_kas: str) -> tuple[list[str], list[str]]:
    """Return ``(held_back, untracked)`` for a meta-avocado delivery; both empty for a layer delivery.

    The stack is the colon-joined segments of ``remote_kas`` (already relative to
    the checkout) and what they include. An untracked kas file outside it is held
    back, so a stray file in the working tree does not reach the host.
    """
    if request.checkout_label == _LAYER_LABEL:
        return [], []
    checkout = request.checkout
    untracked = layer_delivery.snapshot_untracked_paths(checkout)
    stack = [checkout / segment for segment in remote_kas.split(":")]
    included = kas_pins.included_kas_files(stack, checkout)
    return layer_delivery.held_back_kas_files(checkout, untracked, included), untracked


def _deliver(
    host: str,
    request: AvocadoDispatchRequest,
    flags: rd.DispatchFlags,
    make_target: Callable[[AvocadoDispatchRequest], DispatchTarget],
    *,
    query: bool = False,
) -> _Delivered | int:
    """Run every check and the delivery of ``request.checkout``; return what was delivered or an exit status.

    ``make_target`` runs where the delivered name is resolved, so an unusable name
    is refused before the host is contacted. ``query`` is a delivery for a
    read-only command: the version rule for the host's own bakar is
    :func:`_query_preflight`'s and the dispatch plan is not printed. The status is
    the dispatch's own, its reason already printed; a dry run returns 0. A query
    that cannot use the host raises :class:`_QueryPreflightFailedError` instead.
    """
    workspace, checkout = request.workspace, request.checkout
    kas_yaml, kas_arg, local_args = request.kas_yaml, request.kas_arg, request.local_args
    release, invoking_cwd = request.release, request.invoking_cwd
    worktree_root, cap_mb = request.worktree_root, request.cap_mb
    assume_yes = flags.assume_yes
    # Everything up to the look for a copy is local, so a request that cannot be
    # dispatched is refused before the host is contacted at all.
    try:
        # The remote is always sent `reuse`, but a typo here would build with
        # `kas` locally, so it is refused rather than overridden silently.
        parse_repo_policy(os.environ.get(REPO_POLICY_ENV))
    except ReleaseRoutingError as exc:
        console.print(f"[red]cannot dispatch:[/] {escape(str(exc))}")
        return 2
    if worktree_root is not None and not worktree_root.is_absolute():
        console.print(
            f"[red]cannot dispatch:[/] '\\[dispatch] worktree_root' must be an absolute path on the host, "
            f"got {escape(repr(str(worktree_root)))}"
        )
        return 2

    cwd = invoking_cwd if invoking_cwd is not None else Path.cwd()
    try:
        remote_kas = rewrite_kas_arg(kas_arg, checkout, cwd, request.checkout_label)
        remote_argv = build_remote_argv(local_args, kas_arg, remote_kas)
    except KasArgError as exc:
        console.print(f"[red]cannot dispatch:[/] {escape(str(exc))}")
        return 2

    try:
        target = make_target(request)
        name, build_dir, root = target.delivered_name, target.build_dir, target.worktree_root
        remote_repo = _remote_repo(target, workspace)
        if target.forward_workspace:
            remote_argv = with_workspace_option(remote_argv, workspace)
        held_back, listing = _held_back_kas(request, remote_kas)
        hold = {"held_back": held_back} if request.checkout_label != _LAYER_LABEL else {}
        if flags.dry_run:
            # Same refusal checks as snapshot_commit, but no git object is written.
            preview = layer_delivery.snapshot_preview(checkout, cap_mb=cap_mb, **hold)
            commit, snapshot, untracked = preview.head, preview.dirty, preview.untracked
            ref_name = (
                f"refs/bakar/{name}/<snapshot of HEAD {commit[:12]}, computed at dispatch>"
                if snapshot
                else f"refs/bakar/{name}/{commit[:12]}"
            )
        else:
            commit, snapshot = layer_delivery.snapshot_commit(checkout, cap_mb=cap_mb, **hold)
            if not snapshot:
                untracked = []
            elif hold:
                held = set(held_back)
                untracked = [path for path in listing if path not in held]
            else:
                untracked = layer_delivery.snapshot_untracked_paths(checkout)
            ref_name = f"refs/bakar/{name}/{commit[:12]}"
    except ReleaseRoutingError as exc:
        console.print(f"[red]cannot dispatch:[/] {escape(str(exc))}")
        return 2
    except layer_delivery.DeliveryError as exc:
        console.print(f"[red]cannot deliver {escape(str(checkout))}:[/] {escape(str(exc))}")
        return 1

    target_dir = root / name / target.checkout_dirname
    writes = [
        f"worktree {target_dir} (created, or moved to the delivered commit), with its git admin directory "
        f"an entry under {_admin_dir(target, remote_repo)}/worktrees holding the delivery marker "
        f"{layer_delivery_remote.MARKER_FILENAME}",
        f"bookkeeping files in {root} (created if missing): .{name}.lock, .{name}.pending, .{name}.build.lock",
        f"ref {ref_name} in {remote_repo}",
        f"build directory {workspace}/{build_dir}",
    ]
    if target.ensure_repo_script is not None:
        writes.insert(0, f"bare repository {remote_repo} (created if absent)")

    def own_ok(reason: str) -> bool:
        if query:
            if not _query_preflight(host, reason=reason):
                raise _QueryPreflightFailedError
        elif not rd.own_bakar_ok(host, reason, assume_yes=assume_yes):
            return False
        if target.capability_key is None or _check_remote_capability(host, target.capability_key):
            return True
        console.print(f"bakar could not use a copy of itself on {host}: {reason}", markup=False, soft_wrap=True)
        return False

    found = host_copy.probe(host)
    if found.state == "unreachable":
        if query:
            _report_query_unreachable(host, found.reason)
            raise _QueryPreflightFailedError
        rd.report_unreachable(host, found.reason)
        return 1
    if found.state == "installable":
        writes.insert(0, f"copy of the local bakar in {found.copy_dir}, with its lock file beside it")
    plan = rd.DispatchPlan(workspace=target.workspace_line, writes=writes, bakar=host_copy.plan_line(found))

    def show_plan(side_repos: list[repo_reuse.RepoState]) -> None:
        rd.print_dispatch_plan(host, plan)
        if target.pin_check_note is not None:
            console.print(f"  {target.pin_check_note}", markup=False)
        if side_repos:
            console.print("  side checkouts the host build will use:")
            for st in side_repos:
                console.print(
                    f"    {repo_reuse.printable(st.name)}: {repo_reuse.printable(st.side_path)}",
                    markup=False,
                    soft_wrap=True,
                )
        console.print(f"  snapshot of uncommitted changes: {'yes' if snapshot else 'no'}")
        if untracked:
            console.print("  untracked paths the snapshot carries:")
            for path in untracked[:_PLAN_UNTRACKED_SHOWN]:
                console.print(f"    {path}", markup=False)
            if len(untracked) > _PLAN_UNTRACKED_SHOWN:
                console.print(f"    and {len(untracked) - _PLAN_UNTRACKED_SHOWN} more")
        if held_back:
            console.print("  untracked kas files the stack does not include, not delivered:")
            for path in held_back[:_PLAN_UNTRACKED_SHOWN]:
                console.print(f"    {path}", markup=False)
            if len(held_back) > _PLAN_UNTRACKED_SHOWN:
                console.print(f"    and {len(held_back) - _PLAN_UNTRACKED_SHOWN} more")

    # A copy that is there or can be installed needs no check of the host's own bakar.
    host_bakar = host_copy.settle(found, own_ok) if found.state == "unavailable" else None
    if found.state == "unavailable" and host_bakar is None:
        return 1
    try:
        rd.check_remote_workspace(host, str(workspace), release)
    except rd.DispatchError as exc:
        if flags.dry_run and target.plan_before_refusal:
            show_plan([])
        console.print(f"[red]remote workspace check failed:[/] {escape(str(exc))}")
        return 1

    # Classified on the host by the build's own rules, before anything is written
    # there; --yes does not reach this check. A target with a pin-check note leaves
    # the classification to the host's own build.
    entries: list = []
    if target.pin_check_note is None:
        repos = request.pinned_repos
        if repos is None:
            try:
                repos = kas_pins.read_merged_config(kas_yaml, checkout=checkout).get("repos") or {}
            except ReleaseRoutingError as exc:
                console.print(f"[red]cannot dispatch:[/] {escape(str(exc))}")
                return 2
        entries = repo_reuse.pinned_entries(repos, workspace)
    states: list[repo_reuse.RepoState] = []
    blocked = False
    if entries:
        try:
            facts = pin_probe.probe_host(host, entries)
        except pin_probe.PinProbeIncomplete as exc:
            console.print(
                f"[red]the shared-clone pin check on {escape(host)} did not complete:[/] "
                f"{escape(repo_reuse.printable(exc))}"
            )
            return 1
        states = repo_reuse.classify_facts(entries, facts, pair_core_with_bitbake=True)
        blocked = bool(repo_reuse.blocking(states))
        # A dry run still prints the table before it refuses, so the refusal waits for it.
        if blocked and not flags.dry_run:
            console.print(
                repo_reuse.render_refusal(states, repair=_sync_repair(kas_yaml, host)), markup=False, soft_wrap=True
            )
            return 1
    if not query:
        show_plan([st for st in states if st.state == "side" and st.blocking is None])
    elif held_back:
        shown = ", ".join(held_back[:_PLAN_UNTRACKED_SHOWN])
        more = len(held_back) - _PLAN_UNTRACKED_SHOWN
        tail = f" and {more} more" if more > 0 else ""
        console.print(
            f"untracked kas files the stack does not include, not delivered: {shown}{tail}",
            markup=False,
            soft_wrap=True,
        )

    if flags.dry_run:
        if states:
            console.print("  shared-clone pin states on the host:")
            for line in repo_reuse.render_pin_table(states):
                console.print(f"    {line}", markup=False)
        # Every read-only check has run; nothing below this point is reachable in a preview.
        if blocked:
            console.print(
                repo_reuse.render_refusal(states, repair=_sync_repair(kas_yaml, host)), markup=False, soft_wrap=True
            )
            return 1
        # A copy already on the host can be asked without a write; settling a ready one installs nothing.
        if found.state == "ready":
            ready = host_copy.settle(found, own_ok)
            if ready is None:
                return 1
            # A preview documents 1 for every refusal, so the status of the check is not passed on.
            if _check_copy_loads(host, ready):
                return 1
        console.print(f"dry run: nothing was pushed or created on {escape(host)}")
        return 0

    # The first write on the host. Every check above passed, so a refusal leaves no copy behind.
    if host_bakar is None:
        host_bakar = host_copy.settle(found, own_ok)
        if host_bakar is None:
            return 1
    if host_bakar.copy_dir is not None and (status := _check_copy_loads(host, host_bakar, query=query)):
        return status
    if target.ensure_repo_script is not None:
        created = dispatch_ssh._ssh_bash_capture(host, target.ensure_repo_script)
        if created.returncode != 0:
            console.print(
                f"[red]could not prepare the repository {escape(remote_repo)} on {escape(host)}:[/] "
                f"{escape(layer_delivery_remote.describe_exit(created.returncode))}"
            )
            for text in (created.stdout.strip(), created.stderr.strip()):
                if text:
                    console.print(text, markup=False)
            return created.returncode

    try:
        push = layer_delivery.push_argv(checkout, host, remote_repo, commit, name)
    except layer_delivery.DeliveryError as exc:
        console.print(f"[red]cannot deliver {escape(str(checkout))}:[/] {escape(str(exc))}")
        return 1
    push_env = os.environ.copy()
    if not _user_ssh_configured(checkout, push_env):
        push_env["GIT_SSH_COMMAND"] = _PUSH_SSH_COMMAND
    # ``push`` is an argv list run without a shell, and the look for a copy or
    # the check of the host's own bakar above already refused a host that begins
    # with ``-``, so the host cannot parse as an ssh or git option.
    # The directive must stay on the line directly above the call.
    # nosemgrep: python.django.security.injection.command.subprocess-injection.subprocess-injection
    push_rc = subprocess.run(push, check=False, env=push_env).returncode
    if push_rc != 0:
        console.print(f"[red]git push failed (exit {push_rc})[/]; remote build not started.")
        if layer_delivery.is_shallow(checkout):
            console.print(
                f"{checkout} is a shallow checkout, which the host rejects when it lacks the boundary commit. "
                f"Run `ssh {host} git -C {remote_repo} fetch` and retry.",
                markup=False,
            )
        return push_rc

    script = layer_delivery_remote.ensure_worktree_script(
        layer_delivery_remote.DeliveryTarget(
            workspace=str(workspace),
            worktree_root=str(root),
            repo_git=target.repo_git,
            checkout_dirname=target.checkout_dirname,
        ),
        layer_delivery_remote.MarkerFields(
            source_host=socket.gethostname(),
            source_path=os.path.realpath(checkout),
            name=name,
            commit=commit,
            snapshot=snapshot,
        ),
        # Markers written before the canonical spelling carry the logical path,
        # which differs from it when the checkout is reached through a symlink.
        source_path_aliases=(str(checkout),),
    )
    ensured = dispatch_ssh._ssh_bash_capture(host, script, timeout=rd.DELIVERY_SCRIPT_TIMEOUT_SECONDS)
    if isinstance(ensured, dispatch_ssh.CaptureTimedOut):
        # Only the local ssh was killed. The host answered the preflight, so
        # "could not reach" would be false, and the script may still be running.
        console.print(
            f"[red]the delivery script did not finish within {ensured.timeout:g}s on {escape(host)}:[/] "
            f"{escape(host)} was reachable, but the script may still be running there, so retrying right away "
            f"can hit the delivery lock. Wait a few minutes, or inspect {escape(host)} (the worktree under "
            f"{escape(str(root))}), before retrying."
        )
        return ensured.returncode
    if ensured.returncode != 0:
        console.print(
            f"[red]could not place the worktree {escape(str(target_dir))} on {escape(host)}:[/] "
            f"{escape(layer_delivery_remote.describe_exit(ensured.returncode))}"
        )
        for text in (ensured.stdout.strip(), ensured.stderr.strip()):
            if text:
                console.print(text, markup=False)
        return ensured.returncode
    return _Delivered(
        target=target,
        remote_argv=remote_argv,
        remote_kas=remote_kas,
        target_dir=target_dir,
        root=root,
        name=name,
        commit=commit,
        held_back=held_back,
        host_bakar=host_bakar,
    )


def _remote_script_spec(
    request: AvocadoDispatchRequest, delivered: _Delivered, *, sccache_off: bool, detach: bool
) -> dispatch_script.RemoteScriptSpec:
    """The command the host runs in the delivered worktree: argv, environment and the build guard."""
    target = delivered.target
    return dispatch_script.RemoteScriptSpec(
        remote_argv=delivered.remote_argv,
        cwd=delivered.target_dir,
        # Recorded absolute: a later `feed describe` runs from the login directory, not target_dir.
        env_vars=remote_env(
            request.build_dir_template,
            target.worktree_value,
            kas_arg=":".join(str(delivered.target_dir / segment) for segment in delivered.remote_kas.split(":")),
            workspace=str(request.workspace),
        ),
        sccache_off=sccache_off,
        guard=layer_delivery_remote.build_guard(
            worktree_root=str(delivered.root),
            name=delivered.name,
            commit=delivered.commit,
            checkout_dirname=target.checkout_dirname,
        ),
        detach=detach,
        host_bakar=delivered.host_bakar,
    )


def _dispatch(
    host: str,
    request: AvocadoDispatchRequest,
    flags: rd.DispatchFlags,
    make_target: Callable[[AvocadoDispatchRequest], DispatchTarget],
) -> int:
    """Deliver ``request.checkout`` to the host as ``make_target`` describes and build there.

    ``make_target`` runs where the delivered name is resolved, so an unusable name
    is refused before the host is contacted.
    """
    delivered = _deliver(host, request, flags, make_target)
    if isinstance(delivered, int):
        return delivered
    remote_script = dispatch_script.build_remote_script(
        _remote_script_spec(request, delivered, sccache_off=not flags.sccache_dist, detach=flags.detach)
    )
    # Run ids are looked up under this dispatch's build directory: the release
    # workspace holds the runs of every worktree, and a concurrent one would
    # otherwise be named.
    return dispatch_follow.run_remote_build(
        host,
        remote_script,
        request.workspace / delivered.target.build_dir,
        options=dispatch_follow.FollowOptions(
            detach=flags.detach, hint_lines=flags.hint_lines, host_bakar=delivered.host_bakar
        ),
    )


def _version_base(version: str) -> str:
    """``bakar 0.39.0`` from ``bakar 0.39.0 (8c25fbd4a655)``: the version without its content hash."""
    return version.split(" (", 1)[0].strip()


def _report_query_unreachable(host: str, detail: str | None, tail: str = "") -> None:
    """Print the one line a query gives for a host it could not use, with the first line of ``detail``."""
    first = detail.strip().splitlines()[0] if detail and detail.strip() else ""
    console.print(
        f"[red]remote preflight failed for {escape(host)}[/]: "
        + escape(first or "check connectivity and ssh key auth")
        + escape(tail),
        soft_wrap=True,
    )


def _query_preflight(host: str, *, reason: str = "") -> bool:
    """The check of the host's own bakar for a query, with a version rule that suits a read-only command.

    A different bakar version refuses (no ``--yes`` exists for a query). A different
    content hash of the same version only warns, as ``bakar status --on`` does.
    ``reason`` says why no copy of the local bakar can run; the one line printed names it.
    """
    tail = f" (no copy of this bakar could be used: {reason})" if reason else ""
    if host.startswith("-"):
        console.print(
            f"[red]invalid host {escape(repr(host))}[/]: "
            "must not begin with '-' (it would parse as an ssh/rsync option)."
        )
        return False
    ok, remote = rd.preflight_remote(host)
    if not ok:
        _report_query_unreachable(host, remote, tail)
        return False
    local = rd._local_bakar_version()
    if not local or not remote or remote == local:
        return True
    if _version_base(remote) == _version_base(local):
        console.print(
            f"[yellow]bakar:[/] {escape(host)} runs {escape(repr(remote))} but this bakar is {escape(repr(local))}: "
            f"same version, different build; continuing because this query only reads{escape(tail)}",
            soft_wrap=True,
        )
        return True
    console.print(
        f"[red]bakar mismatch[/]: local {escape(repr(local))} vs remote {escape(repr(remote))}. A query needs the "
        "same bakar version on both sides; install uv on the host, so that a copy of this bakar can run there, or "
        f"update the host's own bakar{escape(tail)}",
        soft_wrap=True,
    )
    return False


class _QueryPreflightFailedError(Exception):
    """The query's host preflight refused (unreachable, no matching bakar, version mismatch); already printed."""


@dataclass(frozen=True, kw_only=True, slots=True)
class QueryOutcome:
    """What one query on the host came to.

    ``kind`` is ``ran`` when the host command finished (``rc`` is its status),
    ``refused`` when a check refused before it could run (``rc`` is the dispatch's
    exit status, the reason already printed) or the copy of bakar it was to run went
    away (``rc`` is 2), ``preflight`` when the host was unreachable, or no copy was
    possible and the host lacks bakar or has another version (the reason already
    printed, ``rc`` is 2), ``transport`` when ssh itself failed
    and ``timeout`` when the host command did not finish within the capture bound.
    """

    kind: Literal["ran", "refused", "preflight", "transport", "timeout"]
    rc: int
    stdout: str = ""
    stderr: str = ""


# Bounds the host command's capture; a getvar or listtasks parse is far shorter.
QUERY_CAPTURE_TIMEOUT_SECONDS = 900
_SSH_FAILURE_EXIT = 255


def dispatch_query(
    host: str,
    request: AvocadoDispatchRequest,
    *,
    layer: LayerRepo | None = None,
    layer_repo_dir: Path | None = None,
) -> QueryOutcome:
    """Deliver ``request.checkout`` as :func:`dispatch_avocado_build` does and run ``request.local_args`` there.

    ``local_args`` is the bakar argv the host runs, its kas argument rewritten for
    the delivered worktree. It runs synchronously, with no detached unit and no run
    directory, in the delivered worktree under the shared build guard, so a worktree
    that has uncommitted changes, or a build that blocks a move, refuses the delivery.
    Every refusal prints the dispatch's own message and returns it as ``refused``;
    nothing of the host command's output is printed here. ``layer`` delivers a layer
    repository as :func:`dispatch_layer_build` does.
    """
    flags = rd.DispatchFlags(sccache_dist=False, assume_yes=False)
    if layer is None:
        make_target = _meta_avocado_target
        query_request = request
    else:
        query_request = replace(request, checkout_label=_LAYER_LABEL, pinned_repos={})

        def make_target(req: AvocadoDispatchRequest) -> DispatchTarget:
            return _layer_target(req, layer, layer_repo_dir)

    try:
        delivered = _deliver(host, query_request, flags, make_target, query=True)
    except _QueryPreflightFailedError:
        return QueryOutcome(kind="preflight", rc=2)
    if isinstance(delivered, int):
        return QueryOutcome(kind="transport" if delivered == _SSH_FAILURE_EXIT else "refused", rc=delivered)
    script = dispatch_script.build_query_script(
        _remote_script_spec(query_request, delivered, sccache_off=True, detach=False)
    )
    result = dispatch_ssh._ssh_bash_capture(host, script, timeout=QUERY_CAPTURE_TIMEOUT_SECONDS)
    if isinstance(result, dispatch_ssh.CaptureTimedOut):
        return QueryOutcome(
            kind="timeout",
            rc=result.returncode,
            stdout=result.stdout or "",
            stderr=f"the query did not finish within {result.timeout:g}s on {host}",
        )
    stopped = host_copy.stopped_before_start(result, delivered.host_bakar)
    if stopped is not None:
        console.print(stopped, markup=False, soft_wrap=True)
        return QueryOutcome(kind="refused", rc=2)
    if result.returncode == _SSH_FAILURE_EXIT:
        return QueryOutcome(kind="transport", rc=result.returncode, stdout=result.stdout, stderr=result.stderr)
    return QueryOutcome(kind="ran", rc=result.returncode, stdout=result.stdout, stderr=result.stderr)
