# bakar clean-cache

Prune stale sstate-cache and ccache entries by age to reclaim disk space.

## Synopsis

```text
bakar clean-cache [OPTIONS]
```

## Options

| Flag | Default | Description |
|------|---------|-------------|
| `--older-than` | `30` | Remove entries older than N days (applies to both caches) |
| `--sstate-dir` | - | Override the SSTATE_DIR path |
| `--ccache-dir` | - | Override the ccache directory |
| `--sstate` / `--no-sstate` | on | Prune (or skip) the sstate cache |
| `--ccache` / `--no-ccache` | on | Evict (or skip) the ccache |
| `--full` | - | Total cold-reset of the cluster and caches (ignores the age-based options) |
| `--build-dir` | - | Override the per-node build dir wiped by `--full` |
| `--force` | - | With `--full`, reset without checking for a running bitbake build |
| `--yes`, `-y` | - | Skip the confirmation prompt (for scripting) |
| `--dry-run`, `-n` | - | Scan and report without prompting or deleting |

## Behavior

By default the command prunes both caches. It reports what each would remove,
then prompts once before acting:

```text
SSTATE_DIR : /home/user/yocto-cache/sstate
Time basis : atime (last read)
Threshold  : 30 days
sstate     : 1,247 files older than 30 days, totalling 14.3 GiB
ccache     : /home/user/repos/bsp/ccache (9.0 GiB)

Proceed to delete 1,247 sstate files (14.3 GiB) and evict ccache entries older than 30 days? [y/N]:
```

Restrict to one cache with `--no-ccache` (sstate only) or `--no-sstate`
(ccache only).

### Protected state

The age prune never removes the hash equivalence and PR databases, or the pid
and port files, that bakar keeps in `.bakar/` at the top of the sstate
directory. The `native-sigdata/` and `native-provenance/` records below it still
expire by age, like the sstate objects they explain. It also leaves alone the
native sstate seed in `.native-seed/` at the top of the sstate directory (see
[sstate-seed.md](sstate-seed.md)). `--full` empties the whole sstate directory,
`.bakar/` and `.native-seed/` included.

### Refused directories and empty values

An empty `--sstate-dir` or `--ccache-dir` value, usually an unset shell
variable, is refused with exit 2 before anything is scanned or removed,
`--dry-run` included. `--ccache-dir` is refused with `--no-ccache` too. Pass `.`
to name the current directory.

The prune refuses a resolved sstate directory, from any source, that is one of
these:

- `/`, the home directory, or an ancestor of the home directory,
- a workspace root (a directory holding `.bakar.toml`, `nxp/`, `ti/` or
  `qcom/`, or a bitbake-setup workspace),
- equal to or an ancestor of the workspace you run the command from.

It prints `refusing to prune: SSTATE_DIR <path> is <reason>; nothing was
removed` and exits 2 before scanning anything, `--dry-run` included. ccache is
not evicted either. A directory nested inside the workspace is allowed.

The prune also refuses, in the same way, an sstate setting from `SSTATE_DIR` or
`sstate_dir` that is relative or holds a `${...}` variable: BitBake resolves it
from the build directory, so the prune cannot tell which directory the build
uses. A relative path typed with `--sstate-dir` is accepted and is relative to
the shell.

### Failures

The command exits 1, after handling both caches, when either of these happens:

- A stale sstate file could not be deleted. It prints
  `sstate: could not delete N file(s), left in <dir>`. A file that another
  process removed or rewrote in the meantime does not count.
- The ccache eviction failed. It prints `ccache: eviction failed: <reason>`,
  where the reason is `ccache not found`, a 120 s timeout, or ccache's exit code
  with the last line of its stderr.

## Full cold-reset (`--full`)

`--full` ignores the age-based options and instead runs a total cold-reset of
the sccache-dist cluster and every local cache, for when you need a pristine
starting point. It:

- empties the shared `SSTATE_DIR` in place (the export root is preserved so NFS
  clients do not see an ESTALE),
- wipes each per-node build dir (`--build-dir`, the `BUILD_DIR` env var, or every
  `build-*` under the workspace). The directory is deleted in place, not renamed
  first as `bakar clean` does, so an interrupted delete leaves a partial tree,
- wipes the sccache client disk cache under `~/.cache`,
- wipes the local ccache dir **whole** (the same directory `--ccache-dir` /
  `ccache_shared` / `<workspace>/ccache` resolves to) - not an age-based evict,
- stops the sccache client daemon, then resets and restarts the sccache-dist
  server on the local node and every secondary reached over ssh.

Because that server restart aborts any in-flight compile, `--full` first checks
for a running bitbake build and **refuses** with exit 1 if one is found, before
anything is removed or stopped on any host:

- On this host it scans every process. Only a program or Python script that is
  `bitbake`, `bitbake-worker` or `bitbake-server` counts, not an editor that has
  such a file open. When the processes cannot be read, it refuses as well.
- A process on this host that holds a build directory's ownership marker counts
  as a running build too, also before bitbake has started. See
  [Marker holders](#marker-holders) for the directories looked at.
- It then asks every secondary node the same question over ssh, before the
  confirmation. The refusal names each node that is building, with the command
  line of the build.

Stop the build with `bakar stop` on the host it runs on, or pass `--force`, which
skips the checks for a running build: no node is asked and all of them are reset.

When you answer yes to the confirmation, both checks run again before the first
step, with the same outcomes.

With or without the confirmation, this host is scanned again right before each
local step. A build found before the first step refuses the reset with nothing
removed. One found later skips every step left, the secondary nodes included;
each skipped step counts as a leftover, so the command exits 1. A scan that fails
counts as a running build. A step already under way is not interrupted, and
`--force` skips these scans and the marker checks.

### Marker holders

A bakar command that launches bitbake holds the ownership marker of its build
directory for the whole launch. `--full` looks for such a holder right before the
first removal and again before each step, so the refusal comes after the nodes
were asked and the question answered. The message names the process and the
directory. It looks in:

- each build directory the reset removes,
- the workspace you run the command from: `nxp/build`, `ti/build`, `build`,
  `build-*/build` and `qcom/build-*`,
- the same places below each preset output directory (`<workspace>/build/*`) and
  below each removed build directory,
- the `build` directory inside any directory one to three levels below the
  workspace, where a kas file in a subdirectory builds,
- all of the above again for the nearest directory at or above the current one
  that holds only `qcom/`, when it sits inside that workspace.

A kas file build deeper than that is not found. A holder directory that you
cannot list counts as having no holder. Secondary nodes are not checked for
marker holders.

Without `--force`, `--full` also refuses with exit 1, before anything is removed
or stopped on any host, when it cannot ask every node:

- the secondary nodes cannot be listed,
- a node gives no clear answer (ssh fails, the node cannot read its own
  processes, or nothing comes back within 300 s),
- a node name is not a valid ssh destination.

The message names the node and `SECONDARY_NODES`. Make the node reachable, set
`SECONDARY_NODES` to the nodes to reset, or pass `--force`. With `--force`, a
name that is not a valid ssh destination is left out, as is every node when they
cannot be listed; this host and the other nodes are reset and the command exits
1.

The secondary nodes come from `SECONDARY_NODES` (space-separated) when it is set,
else from `sccache --dist-status`. A blank value counts as unset. The list is
unknown when sccache is installed and that status gives no server list (it times
out, is unreadable or says `NotConnected`). An upstream `sccache-dist` scheduler
reports counts and no server list, so on such a cluster set `SECONDARY_NODES`: to
the nodes, or to `none` when this host is the only server.
A `/proc` mounted with `hidepid` hides other users' builds, so a scan that cannot
read process 1 counts as no answer.

Emptying a large sstate directory takes a while, so each node looks again right
before it deletes. When a build has started there meanwhile, or the node cannot
tell, nothing is deleted on it, the output says that it was not reset, and the
command exits 1.

After the reset the command polls `sccache --dist-status` and confirms a server
is serving again before returning, warning if distribution did not come back.

Unless a build starts on this host (see above), every step runs even when an
earlier one leaves something behind. Each leftover
(cache, ccache and sstate wipes included) is printed as it happens, and the
command exits 1 after the last step when any leftover remains, or when a
secondary node was left out or not reset. It exits 0 only when nothing was left.

A ccache or sccache root that is a symlink is shown as `<link> -> <target>` in the plan. `--full` refuses it at its own step, after the earlier steps have run, naming the target and exiting 1, when the target is `/`, the home directory or an ancestor of it, a workspace root, or equal to or an ancestor of the current workspace or a build directory. A target nested inside the workspace, or elsewhere, is emptied in place and the link is kept.

Without `--yes`, the command prints the plan, every step with its path, and then
asks `Proceed with the cold reset?`. Use `--dry-run` to print the ordered plan
without touching anything (the running-build guard does not apply to a dry run).

### Linked build directories

A build directory that is a symbolic link is never removed. What happens to its
target depends on what the target holds:

- A build directory: the target is emptied in place and the link is kept. The
  target counts as one when it holds `conf/bblayers.conf`, or
  `build/conf/bblayers.conf` when the link or the target is named `build-*`, and
  no `.git`, `.repo` or `sources`, which a target named `build-*` may hold.
- Nothing: it is already clean, for example after an earlier reset.
- Anything else, a target that cannot be listed or reached included: nothing is
  removed, the output says that the link was kept, and the command exits 1.

A `build-*` link in the workspace whose target is missing, for example on a disk
that is not mounted, is kept and reported in the same way. The one exception is a
link to a missing `build-*` path directly in the same workspace, such as
`build-latest -> build-a` after this reset or an earlier one removed `build-a`: nothing is left there,
so the link is ignored. A link to a file is ignored too.

A target that is `/`, the home directory or an ancestor of it, a workspace root,
or an ancestor of the workspace or of another build directory is not emptied
either, and the command exits 1.

Each secondary node applies the same rule to its own directories: a path that is
a directory on this host can be a link there. The node prints what it kept, and
it counts as a node whose reset failed. Its sccache-dist server is still reset.
A node also keeps a target, and prints why, when the sstate or download directory
in effect on this host is that target or lies inside it, as written or as the
path resolves on the node. It does not know a `DL_DIR` that only the node sets.

### Refused directories

Before doing anything, `--full` checks the sstate directory, the ccache
directory (unless it is a symlink, see above) and each build directory. It
refuses one that is:

- `/`, the home directory, or an ancestor of the home directory,
- a workspace root (a directory holding `.bakar.toml`, `nxp/`, `ti/` or
  `qcom/`, or a bitbake-setup workspace),
- equal to or an ancestor of the workspace you run the command from,
- for the sstate and ccache directories, also equal to or an ancestor of a build
  directory.

A build directory taken from the `BUILD_DIR` env var is refused as well when it
exists, is not empty and is not recognisably a build directory: a `build-*`
directory with `conf/bblayers.conf` or `build/conf/bblayers.conf`, or another
directory with `conf/bblayers.conf` and no `.git`, `.repo` or `sources`. A poky
checkout or a BSP root is refused this way. To remove it anyway, name it with
`--build-dir`, which skips this one check.

The sstate setting is refused when it is relative or holds a `${...}` variable,
`--sstate-dir` included: BitBake expands it from the build directory, so the
reset cannot tell which directory the build uses.

The reset keeps the root of the sstate directory for its NFS clients, so it is
refused when another step would take that root along: when the sstate directory,
as written or with its links resolved, is or lies inside a build directory, the
target of a linked build directory, the ccache directory, an sccache client cache
directory or the sccache-dist `toolchains` and `build` directories under
`/var/cache/sccache-dist`. Move it out of that directory, or name another build
directory with `--build-dir`.

The reset is refused as well when it would take the download directory along:
`DL_DIR` from the environment, else `dl_dir` from the bakar configuration, when
it is or lies inside a build directory, the sstate directory, the ccache
directory, an sccache client cache directory or the sccache-dist `toolchains`
and `build` directories under `/var/cache/sccache-dist`. A directory the reset
empties is also followed through a symlink, so downloads in the link's target count. A
download directory whose path cannot be resolved, is relative or holds a
`${...}` variable always refuses `--full`. Move the downloads out of the cache
directory before a full reset. A `DL_DIR` set only in a kas file or in
`local.conf` is not seen.

An empty or `.` value for `--sstate-dir`, `--build-dir` or `--ccache-dir`, usually
an unset shell variable, is refused before anything else.

A refusal prints `refusing --full: <setting> <path> is <reason>; nothing was
removed` and exits 2, `--dry-run` included.

## sstate vs ccache pruning

The two caches are pruned differently because they have different on-disk
contracts:

- **sstate** is a flat directory of self-contained archives. `clean-cache` uses
  a two-phase approach: stale files are first renamed into a `.bakar-gc-<pid>/`
  staging directory created inside the sstate root (so the rename is atomic and
  stays on the same filesystem), then the staged files are unlinked. This means a
  concurrent build can never observe a half-deleted sstate entry. Both passes run
  across a small thread pool and show a progress bar with an ETA, so a multi-GiB
  prune of hundreds of thousands of files reports live progress instead of
  appearing hung. If interrupted, a `.bakar-gc-<pid>/` directory is left behind
  inside the sstate root; remove it manually to reclaim the space. Emptied parent
  directories are pruned after deletion.
- **ccache** keeps its own index, manifests, and statistics. Deleting files by
  hand would corrupt that bookkeeping, so `clean-cache` delegates to ccache:
  it runs `ccache --evict-older-than Nd` against the resolved cache directory.

## SSTATE_DIR resolution

1. `--sstate-dir` flag
2. `SSTATE_DIR` environment variable
3. `sstate_dir` key under `[build]` in `~/.config/bakar/config.toml`

If sstate is requested but none of these resolve, the sstate step is reported
as an error; the command exits non-zero only when neither cache can be acted on.

## ccache directory resolution

1. `--ccache-dir` flag
2. `[build] ccache_dir` (explicit shared path), then `[build] ccache_shared`
   (defaults to `~/.cache/bakar/ccache`) in `~/.config/bakar/config.toml`
3. the current workspace's per-workspace cache (`<workspace>/ccache`)

When none resolves (not inside a workspace and no shared cache configured), the
ccache step is skipped with a note. See
[configuration.md](configuration.md) for `ccache_shared` / `ccache_dir`.

## atime vs mtime (sstate)

`--older-than` compares each sstate file's age against the threshold. The time
basis depends on the mount option of the filesystem holding SSTATE_DIR, read
from `/proc/mounts`:

- **strictatime** mounts record a true last-read time on every access, so the
  threshold measures **last read**: a file created 60 days ago but reused in a
  build yesterday is kept.
- **relatime** (the default on most Linux systems) and **noatime** mounts do not
  give a dependable last-read time, so `clean-cache` falls back to **mtime**
  with a warning. `relatime` updates atime at most once per
  24h and any full-tree read - a backup, `du`, or a file indexer - resets every
  file's atime at once, which silently defeats last-read eviction; `noatime`
  never updates atime at all.

```text
Warning: this filesystem is mounted relatime or noatime, so access times are not
a reliable last-read signal (a backup or indexer pass resets them). Falling back
to mtime.
bitbake from OE-core 5.0 (scarthgap) on refreshes a file's mtime whenever it reuses it, so
there mtime is the last use. On older releases mtime is the creation date, and a file past
the threshold is removed even if reused recently.
```

What mtime means depends on the OE-core release that wrote the cache. Since
OE-core commit a27fc0bd57 ("sstate: Ensure sstate searches update file mtime",
2023-11-06), bitbake touches a reused archive and its `.sig` and `.siginfo`
files when it finds them in the local cache (`sstate.bbclass`, in scarthgap,
walnascar, whinlatter and wrynose; kirkstone lacks it). On those releases mtime
is a last-use signal that a backup or indexer pass does not reset, so the
fallback evicts what no build has used lately. On kirkstone-era caches mtime is
the creation date. To get true last-read semantics on any release, mount the
partition holding SSTATE_DIR with `strictatime`. (ccache eviction is mtime-based
and unaffected.)

## Examples

```bash
# Prune both caches, prompt first (default)
bakar clean-cache

# 60-day threshold for both, no prompt
bakar clean-cache --older-than 60 --yes

# sstate only, scan without deleting
bakar clean-cache --no-ccache --dry-run

# ccache only, evict entries older than 14 days
bakar clean-cache --no-sstate --older-than 14 --yes

# Target non-standard cache locations
bakar clean-cache --sstate-dir /mnt/shared/sstate --ccache-dir /mnt/shared/ccache --older-than 90
```

## Notes

- Empty sstate directories left behind after file removal are deleted
  automatically.
- sstate pruning is safe under concurrent builds: files are staged atomically
  before deletion, so a build reading an sstate entry never sees it disappear
  mid-read. See "sstate vs ccache pruning" above for the recovery path if the
  command is interrupted.
- sstate files that cannot be moved into the staging directory or deleted from
  it do not stop the prune; they are counted and the command exits 1. See
  "Failures" above.
- ccache pruning needs the `ccache` binary on PATH; it is skipped with a note
  otherwise.

## See also

- [clean.md](clean.md) - wipe the `build/` directory for a from-scratch build
- [configuration.md](configuration.md) - `SSTATE_DIR`, `ccache_shared`, `ccache_dir`, and other cache settings
