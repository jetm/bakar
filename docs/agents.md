# Driving bakar from an agent or a script

A bakar build outlives a single tool call, so launch it detached and follow it by handle. Do not wrap it in shell job control and do not scrape processes.

## Lifecycle

1. Launch: `bakar build <kas.yml> -t <target> --detach`. Add `--on HOST` to build on another node. Keep the handle the command prints.
   - With `--on HOST`, exit 3 means the dispatcher could not confirm within 60 seconds that the remote build started. The handle is still printed. A remote build can also return 3 itself, so run `bakar status <unit> --on HOST` before dispatching again.
   - With `--on HOST`, exit 2 with "cannot create a user unit" means that host cannot detach and nothing was built; run without `--detach` or enable the user manager there.
2. Wait: `bakar wait <handle> [--on HOST] --timeout 18000` for a wait started in the background. A detached launch returns at once, so an agent that ends its turn with the build still running starts this wait in the background (Bash `run_in_background: true`) and re-runs it on exit 124; nothing else notifies the session when the build ends. 18000 seconds (5 hours) covers the longest build seen, about 2.8 hours, in one wait. A foreground call keeps `--timeout 540` because a shell call is capped at ten minutes; repeat it while it exits 124. Run the wait bare: a trailing `; echo "exit=$?"` makes the harness's completion notice report the echo's exit status, so read `state` from `bakar status <handle> --json` before reporting success.
3. Progress: `bakar status <handle> --detail --json`. One call answers state, task counts, running and failed tasks, the last log line, disk, memory and pressure. `tasks_total` gives the task total once bitbake has reported it. With `--on HOST` the host values are measured on the remote host.
4. Conclude: read `failure.step` first; `stopped` means the build was cancelled on purpose (see [Reading a failure](#reading-a-failure)). Otherwise `bakar triage <run_id> --json` for a failure, `bakar report <run_id> --json` for a finished run. For an `--on` build the form is `bakar triage <run_id> --on <host> --json`. A registered run id resolves from any directory, so no workspace is needed.
5. Stop: `bakar stop <kas.yml> --run <run_id>`. For a dispatched build use `bakar stop --on HOST --run <handle>`, which takes no kas YAML. Without `--run` it asks about a lone build on a terminal and refuses elsewhere. For a local build the kas YAML is optional inside the workspace: without it `bakar stop` also finds a meta-avocado build in the workspace's `build-*` directories, and what [an earlier stop left running](stop.md#what-an-earlier-stop-left-running); with it, `bakar stop` acts only on the build directory of that file. A stopped run reads `failed` with `failure.step` `stopped`; a `kill` or `systemctl stop` records nothing and looks like an ordinary failure.

The handle is either the detached unit name or the run id. The run id is registered a moment after launch, so a status read right after `--detach` may report `starting` with `run_id` null.

## Exit statuses of `bakar wait`

| Exit | Meaning | Next step |
|------|---------|-----------|
| 0 | build succeeded | `bakar report <run_id> --json` |
| 1 | build failed, or was stopped with `bakar stop` (read `failure.step`) | `bakar triage <run_id> --json` unless `failure.step` is `stopped` or `doctor` |
| 3 | unknown: no recorded outcome and nothing alive (also an ssh transport failure under `--on`) | `bakar status <handle> --json` |
| 124 | still starting or running when `--timeout` elapsed | call `bakar wait` again |
| 2 | handle does not resolve, or usage error | fix the handle or arguments |

Progress lines go to stderr, one per poll (`--interval`, default 30 seconds, minimum 1). With `--json` the final status object is the only stdout. A foreground call keeps `--timeout 540` because a shell call is capped at ten minutes. A wait started in the background uses `--timeout 18000`, which covers the longest build seen (about 2.8 hours) in one wait.

## JSON shapes

`bakar status <handle> --json` prints one object. `bakar wait --json` prints the same object for the last poll.

```json
{
  "run_id": "20261019-150000-4242",
  "unit": "bakar-detach-20261019-150000-a1b2c3",
  "host": null,
  "state": "running",
  "exit_code": null,
  "run_dir": "/path/to/build/runs/20261019-150000-4242",
  "log": "/path/to/runtime/dir/bakar-detach-20261019-150000-a1b2c3.log",
  "tasks_done": 812,
  "tasks_total": 4310,
  "tasks_running": 6,
  "elapsed_seconds": 931.4,
  "failure": null
}
```

- `state` is one of `starting`, `running`, `succeeded`, `failed`, `unknown`.
- `succeeded` and `failed` come only from a recorded exit status, which is `exit_code`. Liveness only separates `running` from `unknown`.
- `unit` is null for a run that was not detached. `run_id`, `run_dir` and the task counts are null until they exist.
- `failure` is null unless `state` is `failed`; then it is `{"recipe": ..., "task": ..., "step": ..., "error": ...}`. A task failure sets `recipe` and `task`. Otherwise `step` is the failing step and `error` is the first error line the build printed (or `exit_code=N` when it printed none), with `recipe` and `task` null. When `bakar stop` ended the run, `step` is `stopped`; when the pre-flight checks refused the build, `step` is `doctor` and `error` names each blocking check as `<check>: <message>` instead. It is null when the run recorded none of these.
- `host` is the ssh target for a run queried with `--on`; a local query leaves it null.
- `bakar status --on HOST` without a handle reports the newest detached unit on that host, because the remote command runs outside any workspace. A foreground `--on` build is registered as a unit too, so it is covered.
- `bakar status` exits 0 whenever it reports a state and 2 when the handle does not resolve. It never reflects the build outcome in its exit status; read `state`.

A failed run whose build printed an error line:

```json
"failure": {"recipe": null, "task": null, "step": "kas_build", "error": "ERROR: Nothing PROVIDES 'no-such-recipe'"}
```

A run ended by `bakar stop`:

```json
"failure": {"recipe": null, "task": null, "step": "stopped", "error": "stopped by bakar stop"}
```

`bakar status <handle> --detail --json` prints the same object plus a `detail` key. Host values (`disk_free_gb`, `mem_available_mb`, `pressure`) are measured when you ask, on the host running `bakar status`, which is the remote under `--on HOST`. `last_line` is informational; read `state` for the outcome. See [status.md](status.md#detail-snapshot) for each key and when it is null.

```json
{
  "detail": {
    "running_tasks": [{"recipe": "zlib-1.3-r0", "task": "do_compile", "seconds": 212}],
    "failed_tasks": {"count": 0, "names": []},
    "last_line": "NOTE: Running task 812 of 4310 (zlib-1.3-r0:do_compile)",
    "disk_free_gb": {"build": 412.3, "sstate": 1830.7},
    "mem_available_mb": 48210,
    "pressure": {"cpu": 12.4, "io": 0.8, "memory": 0.0}
  }
}
```

Without `--json` the same record prints as one line: `<id> <state> [exit=N] tasks=<done>/<total> running=<n> [failed=<recipe>:<task> or failed=<step>]`, with `?` for unknown values.

## Reading a failure

When `failure.step` is `stopped`, the build was cancelled on purpose. Report it; do not diagnose, fix or relaunch unless asked.

When `failure.step` is `doctor`, the pre-flight checks refused the build before it started, and `failure.error` names the blocking check and its message. Report that and clear the named condition before launching the build again; for a lock held by another build, find the build with `bakar ps --json` (for a build dispatched to another host, `bakar ps --on HOST --json`) and ask the user before stopping it. Never relaunch it unchanged.

For a task failure (`failure.recipe` and `failure.task` are set and `failure.error` is null), `bakar triage <run_id> --json` returns the last lines of the task log in `recipe_log_tail` and the hints matched against them in `suggestions`. Read those, not the `log.do_*` files on the build host. An empty `recipe_log_tail` comes with a `recipe_log_note` that says why.

For any other failure, `failure.error` carries the cause, and the `fail_reason` of the same triage document equals it.

When the `reason` of the failed step in `events.jsonl` is `kas-config`, the kas configuration could not be prepared (a reuse-policy blocker or a failed `kas dump`, for example). `failure.step` is the step of the command that launched kas, `kas_build` for a build, `failure.error` is a summary of the cause, and `bakar log --run <run_id> --which console --no-follow` shows the full message under a `run_error` header. Clear the named cause before launching again.

When `failure.step` is an exception name such as `RuntimeError` and `failure.recipe` and `failure.task` are null, the run ended on an uncaught exception before or outside a build step. `failure.error` is the message, `bakar triage <run_id> --json` returns the same text as `fail_reason`, and `bakar log --run <run_id> --which console --no-follow` shows it under a `run_error` header. Clear the named cause before launching again.

A refused build recorded before this version, or dispatched to a build host that ran an older bakar, reads `blocking failure` with no check named. A query answered by a host's own older bakar also returns no `recipe_log_tail`. A run ended by `kill` or `systemctl stop` cannot be told from an ordinary failure: its `failure.error` is `exit_code=N` and `failure.step` is never `stopped`.

## Where to build

Local versus `--on HOST` is the user's call. Do not pick a node unprompted.

A dispatch brings its own bakar: a copy of the local one is installed on the host on first use, so do not install or update bakar there first. When no copy can be used, a different bakar on the host refuses a build. Passing `--yes` to run it anyway is the user's decision, so report the reason and ask. See [dispatch.md](dispatch.md).

Inspection commands also take `--on HOST` (full table in [remote-queries.md](remote-queries.md)):

- `bakar getvar <var> --on HOST` reads a variable from the delivered snapshot; it has a 900 second bound.
- `bakar report <run_id> --on HOST` and `bakar insights <run_id> --on HOST` read the host's detach registry with a 30 second bound.
- These bounds, and a `--timeout`, do not cover a first-use install of the [copy](dispatch.md), which can add up to 600 seconds.
- `bakar drift --on HOST` is a read-only probe and delivers nothing.
- `bakar bitbake --on HOST --task listtasks` is the only bitbake task `--on` accepts.

`report --on` and `insights --on` reach only runs registered by a build started with `--detach`; a foreground run is not in the registry and cannot be queried.

Run from the meta-avocado checkout or worktree and pass the kas YAML as a path relative to it. `-t/--target` names the recipe or image to build.

## Instead of

| Instead of | Use |
|------------|-----|
| `nohup`, `setsid`, a trailing `&` or `timeout` around a build | `--detach` |
| `pgrep` or `ps \| grep` for a build | `bakar ps --json` (`bakar ps --on HOST --json` for a build dispatched to another host), `bakar status <handle> --json` |
| `kill` or `pkill` on bitbake or kas | `bakar stop <kas.yml> --run <run_id>` |
| reading `log.do_*` files | `bakar triage <run_id> --json` |
| `tail` or `grep` on a build log | `bakar status <handle> --detail [--on HOST]` for progress; `bakar log --on HOST --run <id> --lines N --no-follow` to read the end of another host's log |
| `grep -c FAILED` over a build log | `bakar status <handle> --detail [--on HOST]` |
| `df` or `free` on the build host | `bakar status <handle> --detail [--on HOST]` |
| `ssh HOST` probes for build progress | `bakar status <handle> --detail --on HOST` |
| `ssh HOST 'bakar build ...'` | `bakar build <kas.yml> --on HOST --detach` |
| `kas build` or `kas-container build` | `bakar build <kas.yml>` |
| `tee` on build output | `bakar log` or `bakar monitor`; `bakar log --on HOST --run <id> --lines N --no-follow` to read the end of another host's log |

## Hints under Claude Code

Bakar writes next-step hints to stderr, and stdout stays machine-readable. `CLAUDECODE=1` is the only variable it reads for them, and it gates three of the four kinds:

Each hint line starts with `hint:` and wraps its command in backticks.

- Needs `CLAUDECODE=1`: a foreground `bakar build` (with or without `--on HOST`), `bakar bitbake` or `bakar rebuild` is nudged to use `--detach` and then run `bakar wait <run_id> --timeout 18000` in the background to avoid tool timeouts.
- Printed whether or not `CLAUDECODE` is set: a detached launch prints the wait, status and stop commands for the handle. Under `--on HOST` each carries `--on HOST` and the stop line is `bakar stop --on HOST --run <handle>`, except when the host's own bakar runs the build: the wait and status lines are then `ssh HOST bakar wait|status <handle>`, because `--on` refuses a bakar of another version. Before the run id is registered, a line saying that `bakar status <handle> --json` names the run id replaces the stop line.
- Needs `CLAUDECODE=1`: a finished run prints `hint: next:` followed by `bakar triage <run_id> --json` on failure or `bakar report <run_id> --json` on success.
- Needs `CLAUDECODE=1`: a failed run read with `bakar wait` (exit 1) or `bakar status` prints `hint: next:` followed by `bakar triage <run_id> --json`, or `bakar triage <run_id> --on <host> --json` when read with `--on <host>`. A remote `bakar status` prints it only when `--json` is given. A run stopped with `bakar stop` prints ``hint: stopped on purpose by `bakar stop`: report it; do not triage or relaunch unless asked``. A run the pre-flight checks refused (`failure.step` `doctor`) prints a line saying to read `failure.error` with `bakar status <handle> --json`, clear that check and launch again, and that when it names a held lock `bakar ps --json` (`bakar ps --on <host> --json` for a remote read) finds the build holding it, and the agent asks the user before stopping it. Neither of those two names triage. A failed record with no run id prints no triage line, and a run id that is not a plain token (letters, digits, dot, underscore and hyphen) prints as `<run_id>`, because a remote record is untrusted text and the line is a command the agent copies.
