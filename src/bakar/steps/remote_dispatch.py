"""Orchestration for ``bakar build --on <host>`` remote dispatch.

Constructs the additive rsync invocation, strips the ``--on`` dispatch option
from the forwarded argv, guards the mirror destination, and runs the host
preflight, the remote workspace check, the printed dispatch plan and the
transfer. No dispatch deletes anything on the remote.

The ssh transport is in :mod:`bakar.steps.dispatch_ssh` (its docstring says why
every script goes over ``bash -s`` stdin), the generated remote script in
:mod:`bakar.steps.dispatch_script`, streaming and run-id surfacing in
:mod:`bakar.steps.dispatch_follow`, and the stop ladder in
:mod:`bakar.steps.dispatch_stop`. All of it is exercised with a mocked
``subprocess`` and no live remote.
"""

from __future__ import annotations

import glob
import os
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from rich.markup import escape

from bakar import detach_records, version_string
from bakar.buildtools import parse_layerseries_corenames
from bakar.config import WORKSPACE_FEED_DIRNAME, WORKSPACE_FEED_STAGE_DIRNAME
from bakar.ssh_host import require_ssh_host
from bakar.steps import dispatch_follow, dispatch_script, dispatch_ssh, host_copy
from bakar.steps.layer_delivery import DeliveryError, files_not_as_committed, looks_like_key, staged_paths

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

# Build artifacts and caches, never source. ``.git`` is deliberately absent:
# kas/bitbake read git state for SRCREV/AUTOREV. The NFS caches (sstate,
# downloads, ccache) live outside the workspace. Workspace-root outputs are
# anchored with a leading ``/`` so an unanchored basename cannot also drop a
# real source dir (e.g. oe-core's ``meta/recipes-devtools/ccache/``). The
# ``**/`` patterns intentionally match at any depth.
RSYNC_EXCLUDES: tuple[str, ...] = (
    "/build/",
    "/build-*/",
    "/qcom/build-*/",
    "/*/build/",
    "/ccache/",
    "**/tmp/",
    "**/sstate-cache/",
    "**/downloads/",
    "**/.venv/",
    "**/__pycache__/",
    "**/*.pyc",
    # The package feed and its staging sibling. Unlike everything above these
    # are not caches: a feed accumulates across syncs, holds every retained
    # snapshot plus the content pool they reference, and cannot be rebuilt from
    # the local tree - so a mirror overwriting it costs the snapshots
    # themselves, not just the time to regenerate them. A remote feed is
    # reachable whenever someone runs `bakar feed sync` on a node that is also
    # an `--on` target, which is the ordinary way a second builder gets one.
    #
    # Anchored at the workspace root, matching the outputs above rather than the
    # `**/` patterns, because only the workspace-relative default lands inside
    # the mirror: a configured `feed_dir`, and the `feed_shared` XDG location,
    # both sit outside it and rsync never sees them. Anchoring also keeps a
    # source directory that merely shares the name deeper in a layer mirroring
    # normally.
    #
    # NO TRAILING SLASH, unlike every cache pattern above. A trailing slash makes
    # rsync match directories only, and a feed is routinely a SYMLINK onto a
    # storage volume rather than a real directory - which is how it is set up on
    # the two-node cluster. Measured (under the former deleting mirror): with
    # `/_feed/` the symlink was removed and with `/_feed` it survived. A local
    # feed directory would still replace a remote symlink of the same name in an
    # additive mirror, so the unslashed form stays.
    f"/{WORKSPACE_FEED_DIRNAME}",
    f"/{WORKSPACE_FEED_STAGE_DIRNAME}",
)

# Variables whose value is a path on the dispatching machine only: kas on the
# host would fail on the missing directory. KAS_WORK_DIR is not one here, since
# the mirror puts the workspace at the same path on the host.
HOST_LOCAL_ENV: frozenset[str] = frozenset({"KAS_REPO_REF_DIR"})

# rsync's own I/O stall bound, so a transfer over a dead link exits nonzero.
RSYNC_IO_TIMEOUT_SECONDS = 60

# The worktree ensure/delivery script can check out a large tree, so it gets
# ten minutes (git checkout of a big layer on a loaded host) instead of the probe bound.
DELIVERY_SCRIPT_TIMEOUT_SECONDS = 600


def build_rsync_argv(ws_root: Path, host: str) -> list[str]:
    """Construct the additive ``rsync`` argv mirroring ``ws_root`` to ``host``.

    Returns ``rsync -a`` followed by one ``--exclude=<pat>`` per
    :data:`RSYNC_EXCLUDES` entry, and finally the source ``<ws_root>/`` and
    destination ``<host>:<ws_root>/`` (same absolute path, trailing slashes so
    directory contents map 1:1).

    The mirror adds and updates, and never deletes: dispatch must leave every
    remote file that has no local counterpart in place, so no delete or
    remove-source option is ever emitted. A file removed locally lingers on the
    remote until someone removes it by hand.
    """
    require_ssh_host(host, what="host")
    argv = ["rsync", "-a", f"--timeout={RSYNC_IO_TIMEOUT_SECONDS}"]
    # A user's RSYNC_RSH is honoured: passing -e would override it.
    if not os.environ.get("RSYNC_RSH"):
        argv += ["-e", shlex.join(["ssh", *dispatch_ssh.SSH_BOUND_OPTS])]
    argv += [f"--exclude={pat}" for pat in RSYNC_EXCLUDES]
    argv += ["--", f"{ws_root}/", f"{host}:{ws_root}/"]
    return argv


# RSYNC_EXCLUDES as (regex over the workspace-relative path, directories only).
# Every pattern is anchored with `/` or starts with `**/`, which glob reads the
# way rsync does; a test compares the walk below with rsync itself.
_EXCLUDE_RES = tuple(
    (re.compile(glob.translate(pat.strip("/"), recursive=True, include_hidden=True)), pat.endswith("/"))
    for pat in RSYNC_EXCLUDES
)


def _is_mirrored(rel_path: str, *, is_dir: bool) -> bool:
    return not any(regex.match(rel_path) for regex, dirs_only in _EXCLUDE_RES if is_dir or not dirs_only)


@dataclass(frozen=True)
class MirrorScan:
    """What the mirror of a workspace would send that can hold a key."""

    key_files: list[Path]
    indexed_git_dirs: list[Path]
    unlocked_git_dirs: list[Path]


def scan_mirror(ws_root: Path) -> MirrorScan:
    """Return the key-named regular files under ``ws_root`` that the mirror sends, and the git directories to check.

    A symlink is not a key file: ``rsync -a`` sends the link and not what it points at.
    In a git directory the refs, their logs and the objects are skipped, because
    a branch named ``fix/server.pem`` is a file of that name and holds no key.

    A git directory with an ``index`` is listed also when a part of it is missing, so
    that git gets to refuse it. The linked worktrees of a repository are listed even
    when the mirror leaves their git directory out, because it sends their objects.

    A git directory is unlocked when it holds a git-crypt key, which ``git-crypt lock``
    removes. A source directory named ``git-crypt/keys`` is not in a git directory.
    """
    found: list[Path] = []
    git_dirs: set[Path] = set()
    unlocked: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(ws_root):
        here = Path(dirpath)
        prefix = "" if here == ws_root else f"{here.relative_to(ws_root)}/"
        has_store = {"objects", "refs"} <= set(dirnames)
        is_git_dir = "HEAD" in filenames and (has_store or "commondir" in filenames)
        looks_like_git_dir = here.name == ".git" or has_store or "HEAD" in filenames or "commondir" in filenames
        if "index" in filenames and looks_like_git_dir:
            git_dirs.add(here)
        if looks_like_git_dir and any(key.is_file() for key in here.glob("git-crypt/keys/*")):
            unlocked.append(here)
        if has_store:
            git_dirs.update(index.parent for index in here.glob("worktrees/*/index"))
        dirnames[:] = [
            name
            for name in dirnames
            if _is_mirrored(prefix + name, is_dir=True) and not (is_git_dir and name in {"objects", "refs", "logs"})
        ]
        found.extend(
            here / name
            for name in filenames
            if looks_like_key(name)
            and _is_mirrored(prefix + name, is_dir=False)
            and not (here / name).is_symlink()
            and (here / name).is_file()
        )
    return MirrorScan(key_files=found, indexed_git_dirs=sorted(git_dirs), unlocked_git_dirs=sorted(unlocked))


def _repository_of(git_dir: Path) -> Path:
    return git_dir.parent if git_dir.name == ".git" else git_dir


def _staged_keys(git_dirs: Iterable[Path]) -> tuple[list[tuple[Path, str]], list[str]]:
    """Return ``(repository, path)`` of each staged key, and git's message for each index it cannot list."""
    staged: list[tuple[Path, str]] = []
    errors: list[str] = []
    for git_dir in git_dirs:
        repo = _repository_of(git_dir)
        try:
            staged.extend((repo, path) for path in staged_paths(git_dir) if looks_like_key(path))
        except DeliveryError as exc:
            errors.append(str(exc))
    return staged, errors


def _refuse_mirrored_keys(ws_root: Path) -> bool:
    """Say which keys the mirror would send, naming them; False when there is none.

    A key counts when it is not committed as it is on disk, is staged, or is the
    key of an unlocked git-crypt repository.
    """
    scan = scan_mirror(ws_root)
    keys, git_errors = files_not_as_committed(scan.key_files)
    staged, index_errors = _staged_keys(scan.indexed_git_dirs)
    if not keys and not staged and not index_errors and not scan.unlocked_git_dirs:
        return False
    lines: list[str] = []
    if scan.unlocked_git_dirs:
        lines += [
            f"git-crypt repositories in {ws_root} are unlocked, so their git-crypt key would be copied to the host:",
            *(f"  {_repository_of(git_dir).relative_to(ws_root)}" for git_dir in scan.unlocked_git_dirs),
            "Run `git-crypt lock` in the checkout of each (`git-crypt lock --all` when it has named keys), "
            "or move the repository out of the workspace.",
        ]
    if staged:
        lines += [
            f"files staged in git repositories in {ws_root} look like key material and are not committed:",
            *(f"  {path} in {repo.relative_to(ws_root)}" for repo, path in staged),
            "They need not be on disk: the mirror sends git's object store, and a staged key's content stays there "
            "until git prunes it. Unstage them and run `git gc --prune=now` in that repository, "
            "which drops every unreachable object there, packed ones too, also work you could still recover, "
            "or, when they hold no secret, commit them after review.",
        ]
    if index_errors:
        lines += [
            f"git cannot list what is staged in a repository in {ws_root}, so a key may be:",
            *index_errors,
            "Repair that repository or move it out of the workspace.",
        ]
    if keys:
        lines += [
            f"files in {ws_root} look like key material and are not committed as they are on disk, "
            "so they would be copied to the host:",
            *(f"  {path.relative_to(ws_root)}" for path in keys),
            *git_errors,
            "Move them out of the workspace, restore them, or, when they hold no secret, commit them after review. "
            "Ignoring them in git does not help: the mirror sends ignored files too.",
        ]
    lines[-1] += " Nothing was sent."
    # A file name that is not valid UTF-8 carries surrogates the console cannot print.
    text = "\n".join(lines).encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")
    dispatch_ssh.console.print(text, markup=False, soft_wrap=True)
    return True


# Flags that exist only to drive `--on` dispatch and must never reach the remote
# build: `--yes`/`-y` (the version-mismatch override; an older remote bakar
# rejects it and it is a no-op there) and `--detach` (the dispatcher detaches the
# remote build itself, so the remote front-end must run in the foreground of its
# unit).
_DISPATCH_ONLY_FLAGS = frozenset({"--yes", "-y", "--detach"})

# `bakar build`'s single-dash options, split by whether they take a value. Click
# reads a short-option token letter by letter: a flag lets the next letter be
# another option, while a value-taking letter swallows the rest of the token as
# its value. A test holds both sets to the real command, so a new short option
# cannot slip past the strippers unclassified.
BOOL_SHORT = frozenset("nky")
VALUE_SHORT = frozenset("mditfbw")


def strip_short_option(token: str, letter: str) -> tuple[str | None, bool]:
    """Remove short option ``letter`` from the single-dash ``token``.

    Returns ``(kept, skip_next)``: ``kept`` is the token to forward, or None when
    nothing of it remains, and ``skip_next`` is True when ``letter`` takes a
    value and that value is the next token. Only the letters before a
    value-taking one are options, so ``-tmyimage`` (target ``myimage``) is kept
    untouched while ``-ky`` loses its ``y``. A token that is not a single-dash
    option is returned unchanged.
    """
    if not token.startswith("-") or token.startswith("--") or len(token) < 2:
        return token, False
    kept: list[str] = []
    body = token[1:]
    for index, char in enumerate(body):
        if char == letter:
            if letter in VALUE_SHORT:
                # The rest of the token is this option's value, or the next
                # token is when nothing follows the letter.
                return (f"-{''.join(kept)}" if kept else None), not body[index + 1 :]
            continue
        if char in BOOL_SHORT:
            kept.append(char)
            continue
        # Another option's value starts here; nothing after it is an option.
        kept.append(body[index:])
        break
    return (f"-{''.join(kept)}" if kept else None), False


def strip_dispatch_options(local_args: list[str]) -> list[str]:
    """Return ``local_args`` with the dispatch-only options removed.

    Strips ``--on <host>`` / ``--on=<host>`` (else the remote re-enters dispatch),
    the version-mismatch override ``--yes`` / ``-y`` and ``--detach`` (the
    dispatcher detaches the remote build itself); every other token is left
    intact so the remote build sees the same flag surface as the local one.

    Short-option clusters are handled too: ``-nky`` becomes ``-nk`` so the
    override never rides to the remote inside a cluster, while ``-tmyimage``
    keeps its ``y`` because it is part of the target. The stripper is otherwise
    position-blind: a literal ``--yes``/``-y`` passed as the separate value of
    another option is out of scope (no build option takes such a value today).
    """
    result: list[str] = []
    skip_next = False
    for arg in local_args:
        if skip_next:
            skip_next = False
            continue
        if arg == "--on":
            skip_next = True
            continue
        if arg.startswith("--on=") or arg in _DISPATCH_ONLY_FLAGS:
            continue
        kept, _ = strip_short_option(arg, "y")
        if kept is not None:
            result.append(kept)
    return result


# A `recipe:task` target whose task is a clean variant (do_clean, cleanall,
# cleansstate): bitbake deletes the recipe's output, downloads or sstate.
_CLEAN_TASK_RE = re.compile(r"(do_)?clean.*")
_BUILD_TASKS = frozenset({"", "build", "do_build"})


def deleting_requests(target: str | None, env: Mapping[str, str], *, image: str | None = None) -> list[str]:
    """Return each part of a build request that would delete on the remote, as shown to the user.

    kas runs ``KAS_TASK`` as ``bitbake -c $KAS_TASK``, and bakar passes no
    ``--task`` so kas reads it from the forwarded environment: anything but a
    plain build runs a task such as ``cleanall`` against the remote's shared
    download and sstate caches. A ``recipe:task`` target does the same through
    the target list, and every value that becomes a kas target is checked:
    ``--target``, ``--image`` (the manifest flow's generated kas file targets the
    image), the forwarded ``BAKAR_IMAGE`` and the space-separated ``KAS_TARGET``.

    A ``task:`` or ``target:`` written inside a kas file is not inspected: the
    file is user-authored and its clean task is as deliberate as running it by
    hand on the host.
    """
    found: list[str] = []
    task = env.get("KAS_TASK", "").strip()
    if task not in _BUILD_TASKS:
        found.append(f"KAS_TASK={task}")
    sources = (
        ("--target", target or ""),
        ("--image", image or ""),
        ("BAKAR_IMAGE", env.get("BAKAR_IMAGE", "")),
        ("KAS_TARGET", env.get("KAS_TARGET", "")),
    )
    # rsplit: a multiconfig target `mc:<name>:<recipe>:<task>` carries the task last.
    found.extend(
        f"{label} {item}"
        for label, raw in sources
        for item in raw.split()
        if ":" in item and _CLEAN_TASK_RE.fullmatch(item.rsplit(":", 1)[1])
    )
    return found


def assert_safe_workspace(ws_root: Path) -> None:
    """Guard the rsync mirror destination.

    Raises :class:`ValueError` when ``ws_root`` is empty, not absolute, or
    equals the home directory or the filesystem root, so a mirror can never
    target ``~`` or ``/``. The mirror is additive, but copying a whole workspace
    over a home directory still overwrites same-named files there.
    """
    if not str(ws_root).strip():
        raise ValueError("workspace root is empty")
    if not ws_root.is_absolute():
        raise ValueError(f"workspace root is not absolute: {ws_root}")
    # Resolve before the equality checks so a symlinked home or root
    # (e.g. /var/home/user -> /home/user) cannot slip past the guard.
    resolved = ws_root.resolve()
    if resolved == Path(resolved.anchor):
        raise ValueError(f"workspace root is the filesystem root: {ws_root}")
    if resolved == Path.home().resolve():
        raise ValueError(f"workspace root is the home directory: {ws_root}")


def preflight_remote(host: str) -> tuple[bool, str | None]:
    """Probe ``host`` over the same non-login bash the build itself uses.

    Runs ``command -v bakar && bakar --version`` via
    ``ssh -o BatchMode=yes <host> bash -s``. ``BatchMode=yes`` disables any
    interactive password/passphrase prompt, so an unreachable host or a missing
    key fails fast instead of blocking on input. Delivering the probe over the
    non-login bash (not the login fish, which sources config.fish) catches the
    case where ``bakar`` is on the interactive PATH but not on sshd's compiled
    default PATH - the PATH the build's ``bash -s`` actually sees.

    Returns ``(True, remote_version)`` when bakar is found, else
    ``(False, detail)`` where ``detail`` is a not-found hint or the captured ssh
    stderr for the caller to surface.

    ``bakar --version`` prints to stderr (its console is the diagnostic
    stream), so the probe folds it into stdout on the remote and keeps ssh's
    own warnings on stderr; stderr is still read when stdout is empty.
    Reading stdout alone saw no version on either side, and the mismatch check
    then passed every time.
    """
    try:
        argv = dispatch_ssh._ssh_argv(host, "bash", "-s")
    except ValueError as exc:
        return False, str(exc)
    try:
        result = subprocess.run(
            argv,
            input="command -v bakar >/dev/null 2>&1 || exit 127\nbakar --version 2>&1\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=dispatch_ssh.PROBE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        return False, dispatch_ssh._unreachable(host, exc)
    if result.returncode == 127:
        return False, (
            "bakar not found on the remote non-login PATH (uv-tool ~/.local/bin may be absent from ssh's PATH)"
        )
    if result.returncode != 0:
        return False, (result.stderr.strip() or None)
    return True, (result.stdout.strip() or result.stderr.strip() or None)


def _local_bakar_version() -> str:
    """Return the line ``bakar --version`` prints for the running package.

    Read in-process: the first ``bakar`` on PATH can be another install, and
    comparing that one with the host let a real mismatch pass.
    """
    return version_string()


@dataclass
class DispatchPlan:
    """What a dispatch is about to change on the remote host, printed before it does.

    ``deletes`` exists so the plan states the rule outright: no dispatch path ever
    fills it, and a test holds every plan dispatch builds to an empty list.
    """

    writes: list[str]
    deletes: list[str] = field(default_factory=list)
    workspace: str | None = None
    bakar: str | None = None


def print_dispatch_plan(host: str, plan: DispatchPlan) -> None:
    """Print ``plan`` for ``host``. There is no prompt: nothing in it destroys data."""
    dispatch_ssh.console.print(f"[bold]dispatch plan[/] -> {escape(host)}")
    if plan.workspace is not None:
        dispatch_ssh.console.print(f"  workspace: {plan.workspace}", markup=False)
    if plan.bakar is not None:
        dispatch_ssh.console.print(f"  bakar: {plan.bakar}", markup=False, soft_wrap=True)
    for write in plan.writes:
        # markup=False: paths may contain '[' which Rich would parse as markup.
        dispatch_ssh.console.print(f"  + {write}", markup=False)
    for delete in plan.deletes:
        dispatch_ssh.console.print(f"  - {delete}", markup=False)
    if not plan.deletes:
        dispatch_ssh.console.print("  nothing is deleted on the host")


class DispatchError(Exception):
    """A dispatch pre-write check failed; the message is shown to the user as is."""


class DispatchTransportError(DispatchError):
    """A check failed because ssh did, or the host did not answer in time."""


_WS_EXISTS_RE = re.compile(r"^BAKAR_WS_EXISTS=([01])$")
_WS_GIT_RE = re.compile(r"^BAKAR_WS_GIT=([01])$")
_WS_LAYERCONF_RE = re.compile(r"^BAKAR_WS_LAYERCONF=([01])$")
_OE_LAYER_CONF = "openembedded-core/meta/conf/layer.conf"


def build_workspace_check_script(workspace: str) -> str:
    """Return the read-only bash script :func:`check_remote_workspace` runs on the host.

    It prints one ``BAKAR_WS_*`` marker per check and then, when oe-core's
    layer.conf is readable, the file itself, so the series is parsed locally by
    the same parser the local release probe uses. Nothing in it writes.
    """
    q_ws = shlex.quote(workspace)
    return "\n".join(
        [
            f"ws={q_ws}",
            "if [ ! -d \"$ws\" ]; then printf 'BAKAR_WS_EXISTS=0\\n'; exit 0; fi",
            "printf 'BAKAR_WS_EXISTS=1\\n'",
            # The `.git` test keeps a plain directory inside an enclosing repository
            # from passing as a repository of its own.
            'if [ -e "$ws/meta-avocado/.git" ] && git -C "$ws/meta-avocado" rev-parse --git-dir >/dev/null 2>&1; then',
            "  printf 'BAKAR_WS_GIT=1\\n'",
            "else",
            "  printf 'BAKAR_WS_GIT=0\\n'",
            "fi",
            f'conf="$ws/{_OE_LAYER_CONF}"',
            'if [ -r "$conf" ]; then printf \'BAKAR_WS_LAYERCONF=1\\n\'; cat "$conf"; '
            "else printf 'BAKAR_WS_LAYERCONF=0\\n'; fi",
            "",
        ]
    )


def _missing_workspace_message(host: str, workspace: str, release: str) -> str:
    q_ws = shlex.quote(workspace)
    q_avocado = shlex.quote(f"{workspace}/meta-avocado")
    # The placeholder stays outside the quoting so it reads as one to replace.
    q_kas = shlex.quote(f"{workspace}/meta-avocado/kas/machine") + "/<machine>.yml"
    return (
        f"the release workspace {workspace} does not exist on {host}. Create it once on {host}:\n"
        f"  mkdir -p {q_ws}\n"
        f"  git clone --branch {shlex.quote(release)} <meta-avocado origin URL> {q_avocado}\n"
        f"  env KAS_WORK_DIR={q_ws} kas checkout {q_kas}"
    )


def check_remote_workspace(host: str, workspace: str, release: str) -> None:
    """Verify on ``host`` that ``workspace`` is a usable ``release`` workspace.

    One read-only ssh script reports whether the workspace exists, whether its
    ``meta-avocado`` is a git repository, and the text of its oe-core layer.conf;
    the series is parsed locally with :func:`buildtools.parse_layerseries_corenames`.
    Raises :class:`DispatchError` on the first failed check, so a caller stops
    before any remote write. ``--yes`` has no bearing on any of this.
    """
    try:
        result = dispatch_ssh._ssh_bash_capture(host, build_workspace_check_script(workspace))
    except ValueError as exc:
        raise DispatchError(str(exc)) from exc
    if result.returncode != 0:
        if isinstance(result, dispatch_ssh.CaptureTimedOut):
            cause, detail = f"no answer within {result.timeout:g}s", result.child_stderr.strip()
        else:
            cause, detail = f"ssh exit {result.returncode}", result.stderr.strip()
        error = DispatchTransportError if result.returncode == 255 else DispatchError
        raise error(f"could not inspect {workspace} on {host} ({cause})" + (f": {detail}" if detail else ""))
    lines = result.stdout.splitlines()
    patterns = (_WS_EXISTS_RE, _WS_GIT_RE, _WS_LAYERCONF_RE)
    matches = [pattern.match(line) for pattern, line in zip(patterns, lines, strict=False)]
    if matches and matches[0] is not None and matches[0].group(1) == "0":
        raise DispatchError(_missing_workspace_message(host, workspace, release))
    if len(matches) < len(patterns) or any(m is None for m in matches):
        raise DispatchError(f"unexpected output inspecting {workspace} on {host}: {result.stdout.strip()[:200]!r}")
    _exists, is_git, has_conf = (m.group(1) for m in matches if m is not None)
    if is_git != "1":
        raise DispatchError(
            f"{workspace}/meta-avocado on {host} is missing or is not a git repository; "
            f"clone meta-avocado there at branch {release!r}"
        )
    if has_conf != "1":
        raise DispatchError(
            f"{workspace}/{_OE_LAYER_CONF} on {host} is missing or unreadable, so the workspace's release "
            f"cannot be checked; run `kas checkout` in that workspace first"
        )
    series = parse_layerseries_corenames("\n".join(lines[len(patterns) :]))
    if series is None:
        raise DispatchError(
            f"{workspace}/{_OE_LAYER_CONF} on {host} declares no LAYERSERIES_CORENAMES, "
            f"so it cannot be confirmed as a {release!r} workspace"
        )
    if series != release:
        raise DispatchError(
            f"release mismatch: the build needs {release!r} but {workspace} on {host} "
            f"declares {series!r} in {_OE_LAYER_CONF}"
        )


def check_versions(remote_version: str | None, *, assume_yes: bool) -> bool:
    """Refuse a remote whose bakar differs from the local one, unless ``assume_yes``."""
    local_ver = _local_bakar_version()
    if local_ver and remote_version and remote_version != local_ver:
        dispatch_ssh.console.print(
            f"[red]bakar mismatch[/]: local {escape(repr(local_ver))} vs remote {escape(repr(remote_version))}. "
            "The host's own bakar is different (the parenthesised id is a content hash), so the result may not "
            "match a local build. --yes runs it anyway, which is the user's decision."
        )
        if not assume_yes:
            return False
        dispatch_ssh.console.print("[yellow]--yes: proceeding despite the bakar mismatch.[/]")
    return True


def report_unreachable(host: str, detail: str | None) -> None:
    """Print that ``host`` could not be used, and ``detail`` when there is one."""
    dispatch_ssh.console.print(
        f"[red]remote preflight failed for {escape(host)}[/] - check connectivity and ssh key auth."
    )
    if detail:
        dispatch_ssh.console.print(detail, markup=False)


def preflight_or_report(host: str, *, assume_yes: bool) -> bool:
    """Run the host checks every dispatch shares, printing the reason when one refuses.

    The host check comes first and runs no subprocess: a host beginning with
    ``-`` would parse as an ssh or rsync option. Then :func:`preflight_remote`
    and :func:`check_versions`, the latter overridable by ``assume_yes``.
    """
    try:
        require_ssh_host(host, what="host")
    except ValueError as exc:
        dispatch_ssh.console.print(str(exc), markup=False)
        return False
    ok, detail = preflight_remote(host)
    if not ok:
        report_unreachable(host, detail)
        return False
    return check_versions(detail, assume_yes=assume_yes)


def own_bakar_ok(host: str, reason: str, *, assume_yes: bool) -> bool:
    """Say whether the host's own bakar may run, given ``reason`` why no copy of the local one can."""
    if preflight_or_report(host, assume_yes=assume_yes):
        return True
    dispatch_ssh.console.print(
        f"bakar could not use a copy of itself on {host}: {reason}", markup=False, soft_wrap=True
    )
    return False


@dataclass(frozen=True, kw_only=True, slots=True)
class MirrorRequest:
    """The local workspace, invoking cwd and argv a mirrored ``--on`` build replays remotely."""

    ws_root: Path
    cwd: Path
    local_args: list[str]


@dataclass(frozen=True, kw_only=True, slots=True)
class DispatchFlags:
    """The user's ``--sccache-dist``, ``--yes`` and ``--detach`` choices for one dispatch.

    ``hint_lines`` builds the next-step hints for a detached dispatch from
    ``(handle, run_id, host, over_ssh)``, ``over_ssh`` being True when the host's
    own bakar runs the build. It is injected because the hint builder lives in
    the commands layer, which this module may not import.
    """

    sccache_dist: bool
    assume_yes: bool
    detach: bool = False
    dry_run: bool = False
    hint_lines: Callable[[str, str | None, str, bool], Iterable[str]] | None = None


def dispatch_remote_build(host: str, request: MirrorRequest, flags: DispatchFlags) -> int:
    """Mirror the workspace to ``host`` additively and run the build there, in strict order.

    Each step gates the next: (1) guard the rsync destination and refuse, with
    exit 2, a workspace whose mirror would send a key; (2) look for a
    copy of the local bakar on the host (:func:`host_copy.probe`) and, when none
    is possible, check the host's own bakar (:func:`own_bakar_ok`, whose version
    check ``flags.assume_yes`` overrides); (3) print the dispatch plan, without a
    prompt; (4) install a missing copy, with the same check of the host's own
    bakar when that fails, and ask a copy for a setting, so that one that cannot
    start refuses before the mirror; (5) run the additive ``rsync -a`` for
    ``request.ws_root``, which adds and updates remote files and never removes a
    path that exists only on the host; (6) stream the remote build over
    ``ssh <host> bash -s`` stdin; (7) surface the run-id + triage command;
    (8) return the remote build's exit code.
    """
    ws_root, cwd, local_args = request.ws_root, request.cwd, request.local_args
    sccache_dist, assume_yes = flags.sccache_dist, flags.assume_yes
    try:
        assert_safe_workspace(ws_root)
    except ValueError as exc:
        dispatch_ssh.console.print(f"[red]unsafe workspace for remote sync:[/] {escape(str(exc))}")
        return 1
    if _refuse_mirrored_keys(ws_root):
        return 2

    def own_ok(reason: str) -> bool:
        return own_bakar_ok(host, reason, assume_yes=assume_yes)

    found = host_copy.probe(host)
    if found.state == "unreachable":
        report_unreachable(host, found.reason)
        return 1
    # Without a possible copy nothing is written, so a refusal comes before the plan.
    host_bakar = host_copy.settle(found, own_ok) if found.state == "unavailable" else None
    if found.state == "unavailable" and host_bakar is None:
        return 1

    writes = [
        f"{ws_root}/ -> {host}:{ws_root}/: adds and updates files; never removes a path that exists "
        "only on the host; a path whose type differs from the local one (file, directory, symlink) "
        "is replaced"
    ]
    if found.state == "installable":
        writes.insert(0, f"{host}:{found.copy_dir}/: a copy of the local bakar, with its lock file beside it")
    print_dispatch_plan(host, DispatchPlan(writes=writes, bakar=host_copy.plan_line(found)))

    if host_bakar is None:
        host_bakar = host_copy.settle(found, own_ok)
        if host_bakar is None:
            return 1

    failure = host_copy.load_failure(host, host_bakar) if host_bakar.copy_dir is not None else None
    if failure is not None:
        dispatch_ssh.console.print(failure.message("nothing was mirrored"), markup=False, soft_wrap=True)
        return failure.status if failure.gone else 1

    # An argv list run without a shell, and ``build_rsync_argv`` refuses a host
    # that begins with ``-``, so the host cannot parse as an rsync option. The
    # directive must stay on the line directly above the call.
    # nosemgrep: python.django.security.injection.command.subprocess-injection.subprocess-injection
    rsync_rc = subprocess.run(build_rsync_argv(ws_root, host), check=False).returncode
    if rsync_rc != 0:
        dispatch_ssh.console.print(f"[red]rsync failed (exit {rsync_rc})[/]; remote build not started.")
        return rsync_rc

    # BAKAR_DETACH_UNIT is the dispatch unit's own registration setting, set by
    # the script's detached branch; a local value forwarded here would register
    # the remote run under a unit that is not the one being dispatched, and would
    # leak into the coupled `exec` fallback where no unit exists.
    env_vars = {
        k: v
        for k, v in os.environ.items()
        if k.startswith(("BAKAR_", "KAS_"))
        and k != detach_records.REGISTRATION_ENV
        and k not in detach_records.REMOVED_ENV
        and k not in HOST_LOCAL_ENV
    }
    script = dispatch_script.build_remote_script(
        dispatch_script.RemoteScriptSpec(
            remote_argv=strip_dispatch_options(local_args),
            cwd=cwd,
            env_vars=env_vars,
            sccache_off=not sccache_dist,
            detach=flags.detach,
            host_bakar=host_bakar,
        )
    )
    options = dispatch_follow.FollowOptions(detach=flags.detach, hint_lines=flags.hint_lines, host_bakar=host_bakar)
    return dispatch_follow.run_remote_build(host, script, ws_root, options=options)
