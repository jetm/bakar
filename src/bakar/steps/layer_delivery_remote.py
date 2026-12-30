"""Remote half of layer delivery: the worktree script and its ownership marker.

The local half (``layer_delivery``) pushes the delivered commit to the remote
workspace's ``meta-avocado`` repository. This module renders the bash script
that runs on the remote host to place that commit in a detached worktree under
the worktree root, and the marker that records which dispatching host and
local checkout own the worktree.

The script only ever adds: it creates directories and lock files, adds a
worktree or checks out a new commit in one it already owns. It never deletes,
never prunes worktrees and never passes a force option. A refusal leaves the
worktree untouched; the pushed ref and objects, the worktree root and the lock
file are already there by then, because the push precedes the script.
"""

from __future__ import annotations

import json
import shlex
from dataclasses import dataclass
from datetime import UTC, datetime

from bakar.release_workspace import ReleaseRoutingError, is_valid_delivered_name

MARKER_FILENAME = "bakar-delivered.json"

EXIT_LOCKED = 3
EXIT_NO_MARKER = 4
EXIT_FOREIGN_MARKER = 5
EXIT_DIRTY = 6
EXIT_BUILD_RUNNING = 7
# The build guard's own statuses, distinct from the delivery script's.
EXIT_MOVED = 8
EXIT_NO_BUILD_LOCK = 9
# Raised by the bare-repository creation script only, never by the worktree script.
EXIT_NOT_BARE = 10

_EXIT_DESCRIPTIONS = {
    EXIT_LOCKED: "another dispatch of the same name holds the delivery lock",
    EXIT_NO_MARKER: "the delivery path exists but carries no readable bakar marker",
    EXIT_FOREIGN_MARKER: "the delivered worktree belongs to another host or checkout",
    EXIT_DIRTY: "the delivered worktree has uncommitted changes",
    EXIT_BUILD_RUNNING: "a build is running in the delivered worktree's build directory",
    EXIT_MOVED: "another dispatch moved the delivered worktree after delivery",
    EXIT_NO_BUILD_LOCK: "the build lock could not be opened or taken, so the build did not start",
    EXIT_NOT_BARE: "the layer repository path exists but is not a bare repository",
}

# Compares the marker's owner against the expected host and the JSON list of
# accepted spellings of the owning checkout path, and, when a fourth argument is
# given, the commit it names. Exit 4 when the marker cannot be read or parsed or
# names another commit, 5 when it names another owner.
_MARKER_CHECK_PY = """\
import json, sys
path, host, srcs_json = sys.argv[1:4]
srcs = json.loads(srcs_json)
want_commit = sys.argv[4] if len(sys.argv) > 4 else None
try:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    got_host, got_src = data["source_host"], data["source_path"]
    got_commit = data["commit"] if want_commit is not None else None
except (OSError, ValueError, KeyError, TypeError) as exc:
    print(f"bakar: cannot read marker {path}: {exc}", file=sys.stderr)
    sys.exit(4)
if got_host != host or got_src not in srcs:
    print(
        f"bakar: delivered worktree is owned by {got_host}:{got_src}, "
        f"not {host}:{srcs[0]}",
        file=sys.stderr,
    )
    sys.exit(5)
if want_commit is not None and got_commit != want_commit:
    print(f"bakar: {path} names commit {got_commit}, not {want_commit}", file=sys.stderr)
    sys.exit(4)
"""


# Replaces the marker at argv[1] with the text on standard input as a whole, so a
# full disk or a dropped connection leaves the previous marker or none. The
# caller must redirect standard input: the script itself can arrive on it.
_MARKER_WRITE_PY = """\
import json, os, sys
path = sys.argv[1]
text = sys.stdin.buffer.read()
json.loads(text)  # input cut off upstream must not replace a good marker
with open(path + ".tmp", "wb") as fh:
    fh.write(text)
os.replace(path + ".tmp", path)
"""


# Takes the shared build lock on an fd the build inherits, then refuses to start
# when another dispatch moved the worktree between delivery and the build. The
# lock is taken with flock on an fd rather than with flock wrapping the build:
# the wrapper form leaves a flock process between the unit and the build that
# dies on the SIGINT of `bakar stop --on` while the build is still draining.
# A failed open or flock (read-only root, a lock owned by another user, ENOLCK
# on NFS) exits 9: running unlocked would let a move check out under the build.
# $0 is the lock file, $1 the worktree, $2 the commit.
_GUARD_SCRIPT = (
    'exec 9>>"$0" || { echo "bakar: cannot open the build lock $0" >&2; '
    f"exit {EXIT_NO_BUILD_LOCK}; }}; "
    'flock -s 9 || { echo "bakar: cannot take the build lock $0" >&2; '
    f"exit {EXIT_NO_BUILD_LOCK}; }}; "
    'test "$(git -C "$1" rev-parse HEAD)" = "$2" || '
    '{ echo "bakar: $1 was moved by another dispatch after delivery; dispatch again" >&2; '
    f"exit {EXIT_MOVED}; }}; "
    'shift 2; exec "$@"'
)


# The meta-avocado checkout directory is always this name: the layers' BBMASK
# entries match `meta-avocado/<layer>/...` by path, so a worktree directory named
# after the branch makes them miss and the build fails at parse on dangling
# bbappends. A layer repository's worktree takes its layer name instead, because
# the host recognises a meta-avocado checkout by a directory of this name.
CHECKOUT_DIRNAME = "meta-avocado"


def delivered_path(worktree_root: str, name: str, checkout_dirname: str = CHECKOUT_DIRNAME) -> str:
    """Return where the delivered checkout lives: ``<root>/<name>/<checkout_dirname>``."""
    return f"{worktree_root}/{name}/{checkout_dirname}"


def build_lock_path(worktree_root: str, name: str) -> str:
    """Return the lock a delivered build holds shared and a move takes exclusively."""
    return f"{worktree_root}/.{name}.build.lock"


def build_guard(*, worktree_root: str, name: str, commit: str, checkout_dirname: str = CHECKOUT_DIRNAME) -> str:
    """Return the shell-quoted command prefix a delivered build runs under.

    It holds :func:`build_lock_path` shared for the whole build, which the
    delivery script's exclusive lock sees, and verifies the worktree is still at
    the delivered ``commit`` once the lock is held.

    Exit statuses before the build starts: :data:`EXIT_NO_BUILD_LOCK` (9) when
    the lock cannot be opened or taken, :data:`EXIT_MOVED` (8) when the worktree
    is no longer at ``commit``. Otherwise the build's own status.
    """
    if not is_valid_delivered_name(name):
        raise ReleaseRoutingError(f"delivered name {name!r} must match [A-Za-z0-9._-]+")
    if not is_valid_delivered_name(checkout_dirname):
        raise ReleaseRoutingError(f"checkout directory {checkout_dirname!r} must match [A-Za-z0-9._-]+")
    dest = delivered_path(worktree_root, name, checkout_dirname)
    return shlex.join(["bash", "-c", _GUARD_SCRIPT, build_lock_path(worktree_root, name), dest, commit])


@dataclass(frozen=True, kw_only=True, slots=True)
class MarkerFields:
    """The owner and content of one delivery, as recorded in its marker."""

    source_host: str
    source_path: str
    name: str
    commit: str
    snapshot: bool


@dataclass(frozen=True, kw_only=True, slots=True)
class DeliveryTarget:
    """Where on the host a delivered worktree is placed.

    ``repo_git`` is the repository the worktree is added to. Unset, it is the
    workspace's ``meta-avocado`` clone; a layer repository sets it to its bakar-owned
    bare repository and passes ``<worktree_root>/<layer name>`` as ``worktree_root``,
    so each layer has its own worktrees and its own lock files.
    ``checkout_dirname`` is the worktree's directory below ``<worktree_root>/<name>``;
    a layer repository sets its layer name, so the host never sees a layer in a
    directory called ``meta-avocado``.
    """

    workspace: str
    worktree_root: str
    repo_git: str | None = None
    checkout_dirname: str = CHECKOUT_DIRNAME


def marker_json(fields: MarkerFields, *, delivered_at: str | None = None) -> str:
    """Return the marker document recorded in a delivered worktree's git dir."""
    if delivered_at is None:
        delivered_at = datetime.now(UTC).isoformat(timespec="seconds")
    payload = {
        "source_host": fields.source_host,
        "source_path": fields.source_path,
        "name": fields.name,
        "commit": fields.commit,
        "snapshot": fields.snapshot,
        "delivered_at": delivered_at,
    }
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def describe_exit(code: int) -> str:
    """Return a human-readable reason for an exit status of the worktree script or the build guard."""
    if code == 0:
        return "delivered"
    return _EXIT_DESCRIPTIONS.get(code, f"the delivery script failed with exit status {code}")


def ensure_bare_repo_script(repo_git: str) -> str:
    """Return the bash script that creates the bare repository ``repo_git`` when absent.

    An existing bare repository is left as it is. A path that exists and is not a
    bare repository is refused with :data:`EXIT_NOT_BARE` and left untouched.
    """
    q = shlex.quote
    return f"""\
set -euo pipefail
repo={q(repo_git)}
if [ ! -e "$repo" ]; then
    mkdir -p -- "$(dirname -- "$repo")"
    git init -q --bare -- "$repo"
    echo "bakar: created bare repository $repo"
    exit 0
fi
if [ "$(git -C "$repo" rev-parse --is-bare-repository 2>/dev/null)" != true ]; then
    echo "bakar: $repo exists but is not a bare repository" >&2
    exit {EXIT_NOT_BARE}
fi
"""


def ensure_worktree_script(
    target: DeliveryTarget,
    fields: MarkerFields,
    *,
    source_path_aliases: tuple[str, ...] = (),
) -> str:
    """Return the bash script that places ``fields.commit`` at ``<worktree_root>/<name>/<checkout_dirname>``.

    ``fields.source_path`` is written into new markers; a marker naming it or any
    of ``source_path_aliases`` (other spellings of the same checkout, such as one
    reached through a symlink) counts as this owner's.

    Exit statuses: 0 delivered or already current, 3 lock held, 4 no readable
    marker, 5 marker from another owner, 6 dirty tree, 7 build running.
    """
    workspace, worktree_root = target.workspace, target.worktree_root
    name, commit = fields.name, fields.commit
    source_host, source_path = fields.source_host, fields.source_path
    if not is_valid_delivered_name(name):
        raise ReleaseRoutingError(
            f"delivered name {name!r} must match [A-Za-z0-9._-]+",
        )
    if not is_valid_delivered_name(target.checkout_dirname):
        raise ReleaseRoutingError(f"checkout directory {target.checkout_dirname!r} must match [A-Za-z0-9._-]+")
    q = shlex.quote
    marker = marker_json(fields)
    accepted_paths = json.dumps([source_path, *(p for p in source_path_aliases if p != source_path)])
    if target.repo_git is None:
        repo_line, repo_ref = "", '"$workspace/meta-avocado"'
    else:
        repo_line, repo_ref = f"repo_git={q(target.repo_git)}\n", '"$repo_git"'
    return f"""\
set -euo pipefail
workspace={q(workspace)}
{repo_line}root={q(worktree_root)}
name={q(name)}
commit={q(commit)}
src_host={q(source_host)}
src_paths={q(accepted_paths)}
marker={q(marker)}
dest="$root/$name/{target.checkout_dirname}"
pending="$root/.$name.pending"
build_lock_file={q(build_lock_path(worktree_root, name))}

write_marker() {{
    local gitdir
    gitdir=$(git -C "$dest" rev-parse --absolute-git-dir 8>&- 9>&-)
    printf '%s' "$marker" | python3 -c {q(_MARKER_WRITE_PY)} "$gitdir/{MARKER_FILENAME}" 8>&- 9>&-
    # The pending record has done its job; emptying it stops a stale one from
    # vouching for some later worktree at this path.
    if [ -s "$pending" ]; then : > "$pending"; fi
}}

mkdir -p -- "$root"
# Every git, python and flock child started while fd 9 (and later fd 8) is
# open runs with them closed: git hooks inherit open descriptors, and a hook
# that backgrounds a child would otherwise keep the dispatch or build lock
# after this script exits, hanging the next build guard and refusing the next
# dispatch until that child dies.
exec 9>>"$root/.$name.lock"
if ! flock -n 9; then
    echo "bakar: another dispatch of $name holds $root/.$name.lock" >&2
    exit {EXIT_LOCKED}
fi

# A worktree delivered before the checkout directory was fixed sits at
# $root/$name itself; adding below it would nest one worktree in another.
if [ -e "$root/$name/.git" ]; then
    echo "bakar: $root/$name is a worktree from an older bakar layout; bakar never" \\
        "deletes one, so retire it yourself, then dispatch again" >&2
    exit {EXIT_NO_MARKER}
fi

if [ ! -e "$dest" ]; then
    # Written before the worktree exists: if this script dies between the add
    # and the marker, the next dispatch from the same owner finishes the marker.
    printf '%s' "$marker" > "$pending"
    # A record left behind by a failed add would vouch for a worktree someone
    # later adds by hand at this path and commit.
    git -C {repo_ref} worktree add -q --detach "$dest" "$commit" 9>&- || {{
        rc=$?
        : > "$pending"
        exit "$rc"
    }}
    write_marker
    echo "bakar: delivered $commit to $dest"
    exit 0
fi

if [ ! -e "$dest/.git" ]; then
    echo "bakar: $dest exists but is not a delivered worktree (no $dest/.git)" >&2
    exit {EXIT_NO_MARKER}
fi
gitdir=$(git -C "$dest" rev-parse --absolute-git-dir 8>&- 9>&-) || {{
    echo "bakar: $dest exists but its git directory cannot be read" >&2
    exit {EXIT_NO_MARKER}
}}
marker_path="$gitdir/{MARKER_FILENAME}"
if [ ! -r "$marker_path" ]; then
    # An interrupted delivery by this same owner leaves a non-empty pending
    # record naming the commit the worktree was added at. A consumed (empty) or
    # mismatching record vouches for nothing, so a worktree bakar did not place
    # at this path is still refused.
    # An unborn HEAD names no commit, so no pending record can match it.
    head_now=$(git -C "$dest" rev-parse --verify -q HEAD 8>&- 9>&-) || head_now=""
    if [ -s "$pending" ] && python3 -c {q(_MARKER_CHECK_PY)} \\
            "$pending" "$src_host" "$src_paths" "$head_now" 8>&- 9>&-; then
        python3 -c {q(_MARKER_WRITE_PY)} "$marker_path" < "$pending" 8>&- 9>&-
        : > "$pending"
    else
        echo "bakar: $dest has no readable marker at $marker_path" >&2
        exit {EXIT_NO_MARKER}
    fi
fi
python3 -c {q(_MARKER_CHECK_PY)} "$marker_path" "$src_host" "$src_paths" 8>&- 9>&-

status=$(git -C "$dest" status --porcelain 8>&- 9>&-)
if [ -n "$status" ]; then
    echo "bakar: $dest has uncommitted changes:" >&2
    printf '%s\\n' "$status" >&2
    exit {EXIT_DIRTY}
fi

head=$(git -C "$dest" rev-parse HEAD 8>&- 9>&-)
want=$(git -C "$dest" rev-parse --verify "$commit^{{commit}}" 8>&- 9>&-)
if [ "$head" = "$want" ]; then
    # An earlier move may have checked out and then failed to write the marker.
    write_marker
    echo "bakar: $dest already at $commit"
    exit 0
fi

# The worktree is shared by every machine built from it, so any build
# directory of the workspace holding its bitbake.lock blocks the move.
for build_lock in "$workspace"/*/build/bitbake.lock; do
    if [ -e "$build_lock" ] && ! flock -n -s "$build_lock" true 8>&- 9>&-; then
        echo "bakar: a build holds $build_lock" >&2
        exit {EXIT_BUILD_RUNNING}
    fi
done
# Builds dispatched from this worktree hold this lock shared for their whole
# run, including the doctor and the kas checkout that precede bitbake.lock.
# It stays held on fd 8 until the script exits: a probe that released it would
# let a build guard take it and pass its HEAD check before the checkout below.
exec 8>>"$build_lock_file"
if ! flock -n -x 8; then
    echo "bakar: a dispatched build holds $build_lock_file" >&2
    exit {EXIT_BUILD_RUNNING}
fi

git -C "$dest" checkout -q --detach "$commit" 8>&- 9>&-
write_marker
echo "bakar: moved $dest to $commit"
"""
