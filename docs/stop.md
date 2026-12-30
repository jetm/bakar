# bakar stop

Gracefully halt a running `bakar build` without corrupting in-flight recipe workdirs.

## Synopsis

```text
bakar stop [OPTIONS] [KAS_YAML]
```

## Arguments

| Argument | Description |
|----------|-------------|
| `KAS_YAML` | Optional kas YAML the build was started with. Only the build directory it resolves to is looked at. For a BYO/generic build runs live next to it under `<yaml-parent>/build/runs/`, and the workspace lookup is skipped (mirrors `bakar build` / `bakar log`) |

## Options

| Flag | Description |
|------|-------------|
| `--run` | Stop the run whose run directory name exactly matches this id, resolved against every family root in the workspace, or in the build directory of the `KAS_YAML` when one is given. When no workspace can be found from cwd (and neither `--workspace` nor a kas file was given), this pairing composes with the [host-wide fallback](#host-wide-fallback) below instead of failing - `--run` is then resolved against every host-mode build on the host. Find run ids with [`bakar ps`](ps.md) |
| `--on` | Stop a detached build dispatched to this host with `bakar build --on <host>`; resolves nothing locally, so it works from any directory. A kas YAML, `-f` or `-w` with it exits 2. With `--on`, `--run` takes a run id or a unit name |
| `--all` | Only with `--on`: stop every detached build on the host. Exits 2 without `--on`, or together with `--run` |
| `--force` | Skip the SIGINT grace period and escalate straight to the scoped SIGTERM -> SIGKILL reaper. On the [host-wide fallback](#host-wide-fallback), this also skips the confirmation prompt, but only when paired with an explicit `--run <id>` - every other host-wide path still confirms regardless of `--force` |
| `--timeout` | Auto-escalate after this many seconds of graceful waiting instead of waiting for a Ctrl-C. Defaults to `[build] stop_grace_seconds` (30s); `0` waits unbounded |
| `--manifest`, `-f` | Manifest filename used to resolve the BSP family (NXP/TI); mutually exclusive with a positional `KAS_YAML`. Exits 2 with `--on` |
| `--workspace`, `-w` | Workspace root; changes directory into the resolved workspace before resolving paths, so a relative `KAS_YAML` resolves from outside the workspace. An invalid path exits 2, and so does `--on` |

## Examples

```bash
# Stop the running build for the workspace detected from cwd (NXP/TI)
bakar stop

# Stop a BYO/generic build by pointing at its kas YAML
bakar stop examples/kas-qemux86-64-wrynose.yml

# Stop a build in a workspace outside the current directory
bakar stop --workspace ~/bsp/my-workspace --manifest imx-6.12.49-2.2.0.xml

# Hard stop: skip the graceful SIGINT wait
bakar stop --force

# Bound the graceful wait explicitly (auto-escalate after 10s)
bakar stop --timeout 10

# Stop one build dispatched with `bakar build --on pc2`
bakar stop --on pc2 --run bakar-dispatch-20261224-140203-a1b2c3

# Two or more builds live in this workspace: stop one by run id
bakar ps
bakar stop --run 20260701-090000-48213
```

## Multiple live builds in one workspace

With a positional `KAS_YAML`, `bakar stop` acts only on the build directory that
the file resolves to. A build that runs elsewhere is left alone, even when it is
the only one. The rest of this section is about a stop without a kas file.

A workspace can have more than one build running at once, for example two family
roots (NXP and a BYO kas YAML) both dispatched. `bakar stop` with no `--run` has
to decide which one you mean:

- **Exactly one** live build: stopped directly, no listing, no prompt - the
  same behavior as before this feature existed.
- **Zero** live builds: falls through to the existing single-root
  `stop_build` path unchanged, including its stale-lock cleanup and
  messaging.
- **Two or more** live builds: resolved by `--run <id>`, or by the
  refuse-and-list / interactive pick below.

### `--run <id>`

Pass `--run` with a run directory name (as reported by `bakar ps` or by the
listing below) to stop that specific run, regardless of how many others are
live. It is resolved against every family root in the workspace, not just
the one root `--manifest` would resolve to. With a positional `KAS_YAML` it is
resolved in the build directory of that file only. Exits 1 with `no run
matching '<id>' found in this workspace` when nothing matches, or with `run
<id> is not currently live` when the id matches a finished/stale run rather
than a live one.

### What an earlier stop left running

A stop can end incomplete: the build process is gone, but a bitbake server of
that build still runs. `bakar stop` counts such a run as a live build when a
server in its launch record still has the recorded boot id, process id and start
time. It is found in every build directory above, whatever its kas file or
distro, and listed after the builds whose build process lives. `--run <id>`
accepts it too.

It is left out when another build runs in the same build directory, or when
another bakar command such as a query holds that directory, because either can
use the same server. In the second case `bakar stop` names the pid of that
command and signals nothing in that directory.

### Refuse-and-list (non-interactive)

When two or more builds are live and stdin is not a TTY (a script, CI, a
redirected pipe) and `--run` was not given, `bakar stop` refuses to guess.
It lists every live run - run id, family, machine, elapsed time - and exits
1 with a pointer at `bakar stop --run <id>`:

```text
2 live builds are running in this workspace:
  20260701-090000-48213  family=nxp  machine=imx8mp-var-dart  elapsed=12m30s
  20260701-110000-51877  family=ti   machine=am62x-sk          elapsed=3m10s
refusing to stop more than one - pick one:  bakar stop --run <id>
```

The machine in these listings is the one recorded with the run, as `bakar ps`
shows it.

### Interactive pick

When two or more builds are live and stdin **is** a TTY and `--run` was not
given, `bakar stop` prints the same listing with a number per row and
prompts for a choice instead of refusing:

```text
2 live builds are running in this workspace:
  [1] 20260701-090000-48213  family=nxp  machine=imx8mp-var-dart  elapsed=12m30s
  [2] 20260701-110000-51877  family=ti   machine=am62x-sk          elapsed=3m10s
Stop which build [1-2]:
```

An out-of-range choice exits 1 without stopping anything. The choice is
translated to a run id and dispatched through the exact same stop path
`--run` uses - there is no separate interactive stopping logic.

## Stopping a multi-release build

`bakar build --preset` with several releases builds them one after another in one
process. A stop ends that process, not only the release being built: after
Ctrl-C, `bakar stop --run <id>` or `bakar stop --on <host>`, no further release
starts. The summary reads `stopped` for the release that was building and
`not started` for the ones after it, and the build exits 1. A release whose build
had already finished stays `passed`.

`bakar stop` finds a build by its running bitbake. While the next release is
still in doctor or sync there is none, so use Ctrl-C there, or
`systemctl --user stop <unit>` for a detached build.

A release builds under `<workspace>/build/<release>/`, which `bakar stop` run at
the workspace root does not search. For an NXP, TI or meta-avocado release give
it that directory: `bakar stop -w <workspace>/build/<release> --run <id>`. For a
preset of your own kas files, pass the release's file: `bakar stop <kas.yml>`.
Ctrl-C and `bakar stop --on` are not affected.

## Host-wide fallback

`bakar stop` normally resolves a workspace from cwd (or from `--workspace`,
or from a positional `KAS_YAML`) before it looks for anything to stop.
When none of those apply - no `--workspace` was passed, no kas file was
named, and the cwd walk finds no workspace - it falls back to scanning every
**host-mode** build on the host instead of failing outright. This is the
same fallback the `--run` row above points at.

The fallback reads each run's recorded launch mode and skips any record that is
not `host`, such as one an older bakar left for a container build. It also finds
[what an earlier stop left running](#what-an-earlier-stop-left-running), and asks
in the same way.

Confirmation is required on every signal this fallback sends, with exactly
one exception: an explicit `--run <id>` combined with `--force` skips the
prompt outright, because naming the run id and asking for the hard stop in
the same invocation is already the operator's explicit commitment. Every
other combination confirms first - print the candidate's run id, family,
machine, and elapsed time, then ask - including the case where exactly one
host-mode build is found with no selector at all. That single-candidate
case reads the same as the workspace-scoped path above at a glance, but it
is not: a build found host-wide is not guaranteed to belong to the invoking
operator, so it still confirms even though the equivalent workspace-scoped
case does not.

A non-interactive invocation (no TTY on stdin) has no way to answer that
confirmation, so it refuses rather than guessing:

- With no `--run` and two or more live host-mode builds, it refuses and
  lists them, the same shape as [Refuse-and-list](#refuse-and-list-non-interactive)
  above but scoped to the whole host.
- With no `--run` and exactly one live host-mode build, or with an explicit
  `--run <id>` given without `--force`, the confirmation itself is what
  refuses: it prints the candidate row, then `not stopping <id>` and exits 1.

A root the NFS lock-ownership gate could not confirm ownership of is not
silently dropped from the scan - it is diagnosed by name. When another host
holds the root, `bakar stop` names it (`<bsp_root> is owned by <host>; run
'bakar stop' there to check for a live build`); when ownership can't be
confirmed at all, it says so and names the reason instead of pretending the
root was never there.

When `bakar stop` refuses because a peer node holds the lock or the owner cannot
be determined, the refusal names the lock marker file. If no build runs on any
node, delete that marker and the `bitbake.lock` beside it by hand.

## Stopping a remote build (`--on <host>`)

A build dispatched with `bakar build --on <host>` runs on the remote under a
transient `bakar-dispatch-*` systemd user unit and deliberately outlives the
terminal that started it, so Ctrl-C there no longer reaches it.
`bakar stop --on <host>` is its kill path.

It needs no workspace and no kas YAML: it lists the host's active
`bakar-dispatch-*.service` units and the runs each registered over ssh, and
walks the same ladder the local stop does - `SIGINT` first, so bitbake drains
its running tasks and writes its run log, then a hard stop once `--timeout`
seconds (default 30) are spent. `--timeout 0` waits unbounded, as it does
locally. The grace period lasts while the unit runs. For NXP, TI and kas YAML
builds, a stop that interrupts a build a second time makes bakar leave before bitbake has drained, and the build
is then hard-stopped without waiting the rest of it out. Without a scope
(`build.scope = false` or `--no-scope`) the tasks run in the unit itself, so the
`SIGINT` reaches them too and they end instead of draining.
`--force` skips straight to the hard stop and costs you the run log.

The hard stop ends the unit and the build it started. bitbake runs in a scope of
its own that is part of the unit (see
[Transient systemd scope](build.md#transient-systemd-scope)), and whatever still
runs 5 seconds later is killed. The command returns when nothing of the build is
left, so the next dispatch does not meet its lock; when something survives, the
command names it and exits 1. A second `bakar stop --on` may not find what
survived, because the unit is gone; look on the host with
`systemctl --user status <name>`. One thing is not part of the build: a bitbake
server that an earlier command left in another scope, which happens only with
`BB_SERVER_TIMEOUT` set (see
[Transient systemd scope](build.md#transient-systemd-scope)). A task killed in the middle can leave the work
directory of its recipe inconsistent, as after a local `--force` (see
[Why graceful matters](#why-graceful-matters)).

A build dispatched by a bakar that did not tie the two together loses only its
front end in a hard stop, and bitbake can run on for a while.

Exits 1 when no detached build is running on that host, matching a local
`bakar stop` with no build to stop.

It stops one build unless `--all` is given. A host that takes `--on` dispatches
is a shared builder by definition, so a `bakar-dispatch-*` unit you did not
name is somebody else's work.

Name the build with `--run`. It takes the unit name, with or without
`.service`, or the id of a run that unit registered. A dispatch with `--detach`
prints both, and `bakar ps --on <host>` lists what runs there. A value that
matches no running build stops nothing and exits 1, and so does an empty one.
A run that has ended does not stop its unit, because the unit is then building
another run. A run whose log cannot be read cannot be selected by its id; name
its unit instead. A run id is looked up when the command
starts, and what is stopped is its unit, even if that run ends before the signal
arrives. A unit stops as a whole, releases it has not started included, and the
output says so first.

Without `--run` or `--all`, several running builds are listed with one stop
command each and none is signalled. A lone build is printed with its command
too, then confirmed on a terminal and refused elsewhere: on a shared host it
may be somebody else's. `--force` does not skip that question.

```bash
# Stop the named build and no other
bakar stop --on pc2 --run bakar-dispatch-20261224-140203-a1b2c3

# Asks about a lone build on a terminal, lists them when there are several
bakar stop --on pc2

# Stop all of them
bakar stop --on pc2 --all
```

The stop request is written on the host, from the unit's run registry, by the
stop script that runs there. That makes it work against a remote of any bakar
version. A unit that has not registered its run yet is stopped without a
request.

## What it does

`bakar build` writes a launch record into the run directory when it starts the
build process: `build.pid` holds the build's process-group id, and
`build.meta.json` holds these fields:

| Field | Content |
|-------|---------|
| `pgid` | The process-group id |
| `mode` | The launch mode (`host`) |
| `leader` | Which program leads the group, `kas` or `bitbake` |
| `host` | The host that launched the build |
| `boot_id` | The kernel's id of the boot the build runs in |
| `leader_start` | When the group leader started, in clock ticks since boot |
| `procs` | The build's bitbake servers, each with its `pid` and its `start` in clock ticks |
| `frontend_pid` | The process id of the `bakar` that launched the build |
| `frontend_start` | When that `bakar` started, in clock ticks since boot |

The boot id, a process id and a start time together name one process, so a number
that the kernel gave to another process later is not taken for the build. The
servers are added while the group leader lives, and once more by `bakar stop` before
its first signal.

`bakar stop` reads the record of the run it targets and signals
that group. NXP, TI and kas YAML builds keep their run directories under
`<bsp_root>/build/runs/<run_id>/`. `bakar stop` also covers Qualcomm builds,
which keep them under `qcom/build-<distro>/runs/<run_id>/` and hold the record
only while the build is running. A record with any other launch mode, left by an
older bakar, cannot be targeted: `bakar stop` says so and you stop that build by
hand.

If you press Ctrl-C a second time while an NXP, TI or kas YAML build is shutting
down, the record stays as long as the build process runs, so `bakar stop` can
still find it.

Before it signals a live build, `bakar stop` records a stop request in the run
directory. The record is best effort and never prevents or delays the stop: if
it cannot be written, the stop goes ahead anyway. Nothing is recorded when no
live build is found, or when only a cooker is left and the run's front-end has
already exited: that run recorded how it ended, and clearing the cooker does
not turn it into a stop. The request is how `bakar status` and `bakar triage` tell
a run stopped on purpose from one that failed: the run reads `failed` with
failure step `stopped`.

bitbake is a descendant of the recorded group, so `bakar stop` signals that group
directly:

1. Sends `SIGINT` to the build process group and to bitbake-server's own detached
   PID (read from `bitbake.lock`); bitbake runs its graceful shutdown.
2. Waits, task-aware, until every part of the build is gone (see
   [Graceful wait](#graceful-wait)).
3. On Ctrl-C or after `--timeout` seconds, runs the scoped SIGTERM -> SIGKILL
   reaper (see [Forced cleanup and verification](#forced-cleanup-and-verification)).

   Before signalling, it verifies that the recorded PGID still belongs to the kind of
   process the record names, kas or bitbake (`/proc/<pgid>/cmdline`), and that this
   process has the recorded boot id and start time. When the
   leader is dead *and* neither a detached cooker nor its process group survives, `bakar stop` clears any stale
   `bitbake.lock` / `bitbake.sock` and exits 0 (an idempotent clean-tree no-op).
   When the leader is gone but a detached cooker still holds the build, `bakar
   stop` signals only the servers recorded in `procs` whose boot id, process id and
   start time still match, and their descendants. Any other cooker or server in the
   build directory can belong to a later session, such as a `bakar shell`: `bakar
   stop` names its pids, does not signal it and exits 1. A record without these
   fields, from an older bakar, is judged by command line, and a cooker that started
   after the run's stop request counts as a later session's.

   A process group whose leader has exited is never signalled, because its number
   may have been reused. When a cooker or bitbake server is stopped and the group
   still has members afterwards, `bakar stop` names the group under
   `stop incomplete`, keeps the record and exits 1. When there is no cooker or
   server but the group has members, it keeps the record, leaves the lock files,
   exits 1 and prints
   `processes of process group <pgid> may still be running; bakar does not signal
   a group whose leader has exited - list them with: pgrep -a -g <pgid>`.

`--force` skips the SIGINT step and escalates straight to the scoped
SIGTERM -> SIGKILL reaper.

## Graceful wait

The SIGINT grace wait is task-aware and, by default, bounded by
`[build] stop_grace_seconds` (30s, overridable per-invocation with `--timeout`;
set to `0` to wait unbounded). After the SIGINT, `bakar stop` waits until the build
process is no longer running, so a long
`do_compile` is allowed to finish and write consistent sstate rather than being cut
off at a fixed 60-second cap. The bound exists so a *wedged* cooker - one whose
client fds are dead but never reaped, leaving the server waiting on them forever -
cannot deadlock `bakar stop` when no operator is present to press Ctrl-C.

While it waits, it renders live progress from the build's event log
(`bitbake_eventlog.json`): `Waiting for N running tasks to finish (elapsed …)` with
one `recipe:task elapsed` row per running task. When task progress is unavailable -
no event log, a malformed or truncated log, or the log stops updating during the
drain - it falls back to a spinner and elapsed timer with a periodic
`still waiting; press Ctrl-C to force` hint plus the alive PID.

Pressing Ctrl-C during the wait, or the `--timeout` elapsing, escalates immediately
to the scoped SIGTERM -> SIGKILL reaper. `--force` skips the graceful wait entirely.
A further Ctrl-C does not cancel the kill, which takes about five seconds.

## Forced cleanup and verification

Escalation is scoped to **this build only** - it never touches
another workspace's cooker on the same host. `bakar stop` identifies the target
process set by the build directory: bitbake-server is spawned with this build's
`bitbake.lock`, `bitbake.sock`, and `bitbake-cookerdaemon.log` paths in its argv,
so a scan of `/proc/<pid>/cmdline` for a `bitbake-server` program naming those exact
paths finds the wedged cooker
even when its `bitbake.lock` first line is unreadable and the PGID can no longer
reach it. From that seed set - plus the recorded wrapper process group - it walks
`/proc` parent links to gather the whole tree: the cooker, its `bitbake-worker`
processes, task subprocesses, and any children reparented to init. The `bakar stop`
process and its own group are always excluded, so it can never signal itself.

When the group's leader is gone, the scan only names processes. What is signalled is
the recorded servers that still live and their descendants, each through a file
descriptor bound to that one process after its start time was compared again.

Every gathered process gets SIGTERM, a short grace window, then SIGKILL for
whatever survives. Each signalled PID is logged (`SIGTERM pid … (cmdline)`) so the
action is auditable. Once the tree is gone, the stale `bitbake.lock` / `bitbake.sock`
are removed - but only after confirming no live process still holds them, so a lock
is never yanked out from under a running cooker.

After the last signal `bakar stop` gives the processes up to two seconds to go away.
It reports success only after **verifying** the cleanup: zero remaining
cooker/worker processes, a dead process group and bitbake-server PID, and both
`bitbake.lock` and `bitbake.sock` gone. If anything
survives (for example a process it lacks permission to kill), it prints
`stop incomplete` with the specific remainders and exits 1.

The run keeps its launch record while a bitbake process runs in its build directory
or its process group has a member, after an incomplete or an interrupted stop, so
`bakar stop` can be run again. The same holds for a record that `bakar stop` cannot
target. When a process that a second stop may signal is still alive, `stop incomplete`
ends with the exact command: `to try again: bakar stop --run <id> -w <workspace>`.

## Why graceful matters

Killing a build with `SIGKILL` / `pkill -9` mid-compile leaves the in-flight
recipe's workdir inconsistent, and the corruption does not self-heal on a later
`bakar build` resume - only `bitbake -c cleansstate <recipe>` recovers it. Routing
through bitbake's own SIGINT shutdown avoids that corruption and keeps the build
resumable: a subsequent `bakar build` continues from sstate without any manual
cleansstate.

## Unclean-stop detection

If a build was killed without `bakar stop` (a raw `kill -9`, a power loss, an OOM
kill), the `build.pid` is left behind with a dead PGID. A later `bakar build`
detects this at startup and prints a warning naming the interrupted step and
pointing you at `kas.log` in that run directory for the recipe that was building.
A run whose process group number is now led by another program is reported too.
Each interrupted run is reported once: bakar marks its run directory with an
`unclean-stop-reported` file and later builds skip it. If the directory cannot be
written, the warning repeats. The check reads `runs/` in `build` and in every
`build-*` directory under the BSP root, which covers Qualcomm's
`build-<distro>`. The warning is advisory - it never
blocks or auto-repairs the build. If the named recipe fails to rebuild with
non-self-healing errors, run `bitbake -c cleansstate <recipe>` (via `bakar shell`
or `bakar rebuild <recipe>`).

Some runs with a `build.pid` are neither reported nor marked:

- A run that was stopped on purpose and has no living process of its own, even when
  its `build.pid` stayed and a later session's bitbake runs in the same directory.
  It is marked, so later builds skip it.
- A run whose launch record names another host, whatever file system the build
  directory is on. It is not reported as already running either. A host that was
  renamed loses the warning for the runs it recorded under its old name. A
  container that gets a new hostname on each start loses it the same way; give it
  a fixed hostname (`--hostname`) to keep it.
- A run in a build directory whose ownership marker names another host.
- A run in a build directory on shared storage (or on a file system that cannot
  be determined) whose marker is missing or unreadable, so the owner is unknown.
  A run whose launch record names this host is reported all the same.
- A build that is still finishing: the build process has ended, but the `bakar`
  process that started it is still alive, or it removed `build.pid` during the
  check.

## Scope and safety

- `bakar stop` targets only the recorded run for the workspace, by the recorded
  process group and by the argv-scoped `/proc` scan for this build's
  `bitbake.lock` / `bitbake.sock` / `bitbake-cookerdaemon.log` paths. Because a
  second build on the same host has a different build directory, its cooker's argv
  references different paths and can never match - a concurrent build is left
  untouched. A process that only names one of these files, such as `tail -f` on
  the cooker log, is neither counted as a cooker nor signalled by this scan.
- It leaves the persistent `bitbake-hashserv` daemon untouched - that daemon is
  shared and long-lived. Use [`bakar hashserv stop`](hashserv.md) to stop it
  deliberately.
- With a kas file, only the build directory it resolves to is looked at.
- When a workspace is resolved (from cwd, `--workspace`, or a BYO `KAS_YAML`),
  a build in another workspace is never affected: each workspace has its own
  `build/runs/` and its own `build.pid`. That guarantee is scoped to the
  resolved-workspace path only - the [host-wide fallback](#host-wide-fallback)
  exists precisely because no workspace could be resolved, and it deliberately
  reaches across every host-mode build on the host rather than staying inside
  one workspace's `build/runs/`.

## See also

- [ps.md](ps.md) - list the builds whose bitbake has started and the detached or dispatched units not yet at bitbake (run id, mode, family, machine) to find the id for `--run`; a foreground local build still in doctor or sync is not listed
- [build.md](build.md) - the build pipeline whose run writes `build.pid`
- [hashserv.md](hashserv.md) - the persistent daemon `bakar stop` deliberately leaves running
- [triage.md](triage.md) - post-mortem a build that failed or was interrupted
- [bitbake.md](bitbake.md) - `rebuild` / `clean-recipe` for recovering a corrupted recipe
