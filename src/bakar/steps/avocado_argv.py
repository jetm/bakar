"""Build the argv and environment a dispatched build runs with on the remote host.

The kas argument is renamed relative to the delivered checkout, the options that
only make sense locally are dropped, and the environment names the build
directory and the dispatch's own kas file and workspace. Nothing here contacts
the host.
"""

from __future__ import annotations

import os
from pathlib import Path

from bakar.detach_records import REMOVED_ENV
from bakar.release_workspace import (
    DEFAULT_BUILD_DIR_TEMPLATE,
    REPO_POLICY_ENV,
    REPO_POLICY_REUSE,
)
from bakar.steps import remote_dispatch as rd

_META_AVOCADO_LABEL = "meta-avocado"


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
    by where the delivered worktree sits, so it is dropped. So are the
    :data:`remote_dispatch.HOST_LOCAL_ENV` paths, which exist only here.

    ``BAKAR_DISPATCH_KAS`` (the kas argument as rewritten for the host) and
    ``BAKAR_DISPATCH_WORKSPACE`` come from the dispatch itself, never from the
    caller's environment, so the host run records where its kas file and
    workspace are.
    """
    env = {
        k: v
        for k, v in os.environ.items()
        if k.startswith(("BAKAR_", "KAS_")) and k != "KAS_WORK_DIR" and k not in REMOVED_ENV | rd.HOST_LOCAL_ENV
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
