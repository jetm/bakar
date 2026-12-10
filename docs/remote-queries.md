# Remote queries with --on

`--on HOST` runs a command against a build host over ssh instead of the local machine. This page lists every top-level command with its `--on` status. A command that does not take `--on` prints one line saying why, and exits 2.

## Commands that take --on

| Command | What `--on HOST` does |
|---------|-----------------------|
| [`build`](build.md) | Builds on `HOST`, delivering the kas files as a snapshot |
| [`wait`](wait.md) | Waits for a run on `HOST` |
| [`status`](status.md) | Reports the state of a run on `HOST` |
| [`log`](log.md) | Reads the run log on `HOST` |
| [`ps`](ps.md) | Lists the runs on `HOST` |
| [`triage`](triage.md) | Post-mortems a failed run on `HOST` |
| [`stop`](stop.md) | Stops a run on `HOST` |
| [`sync`](sync.md) | Syncs the sources on `HOST` |
| [`getvar`](getvar.md) | Reads a bitbake variable on `HOST` |
| [`report`](report.md) | Reports on the build on `HOST` |
| [`insights`](insights.md) | Shows the insights for the build on `HOST` |
| [`drift`](drift.md#running-on-a-build-host) | Compares the pins with the clones on `HOST`; a read-only probe, nothing is delivered |
| [`bitbake`](bitbake.md#running-on-a-build-host) | `--task listtasks` only; every other task is refused |
| [`dump`](dump.md) | Prints the resolved kas configuration as `HOST` resolves it |
| [`inspect`](inspect.md) | Inspects a recipe on `HOST` |
| [`graph`](graph.md) | Builds the dependency graph on `HOST` |
| [`diffsigs`](diffsigs.md) | Compares task signatures on `HOST` |
| [`layers inspect`](layers.md) / [`layers status`](layers.md) | Reads the layers of a kas file on `HOST`; the bare `layers` stays local |
| [`show`](show.md) | Shows the resolved build picture (config, overlays, layers, command) on `HOST` |

`bitbake --on` takes only `--task listtasks` because every other task builds, cleans or is interactive, and a build on a host is `bakar build --on HOST`.

A stack such as `KAS:OVL` and a `-f FILE.yml` kas file are accepted by `dump`, `getvar`, `bitbake`, `inspect`, `graph`, `diffsigs`, `layers inspect`, `layers status` and `show`, with `--on` and without it. `build`, `sync` and `drift` are not among them.

## Where each answer arrives

| Command | stdout | stderr |
|---------|--------|--------|
| `dump` | the resolved YAML | progress lines |
| `getvar` | the value (the JSON document with `--json`) | diagnostics and the failure phase label |
| `bitbake --task listtasks` | the task names, one per line | the `Tasks for <target>:` heading |
| `inspect`, `diffsigs`, `layers inspect`, `layers status`, `show` | the JSON document with `--json` | the text report |
| `graph` | only the graph, with `--format dot` or `--format json` | the text report and the kas startup lines |
| `report`, `insights`, `drift` | `--json` where the command has it ([report](report.md), [insights](insights.md), [drift](drift.md)) | the human-readable output |

## Local only

These commands stay local, each for a stated reason. The individual command pages do not repeat it.

| Command | Reason |
|---------|--------|
| `shell` | it is interactive |
| `run` | it is interactive |
| `monitor` | it is a live view |
| `clean` | it deletes data or runs arbitrary commands, which remote dispatch refuses by design |
| `clean-cache` | same as `clean` |
| `clean-recipe` | same as `clean` |
| `rebuild` | same as `clean` |
| `lock` | same as `clean` |
| `stress-parse` | same as `clean` |
| `sstate-seed` | same as `clean` |
| `for-all` | same as `clean` |
| `bitbake-override` | same as `clean` |
| `gen-kas` | it acts on local files or on the machine it runs on |
| `init` | same as `gen-kas` |
| `setup` | same as `gen-kas` |
| `changelog` | same as `gen-kas` |
| `diff` | same as `gen-kas` |
| `mirror` | same as `gen-kas` |
| `cache` | same as `gen-kas` |
| `cluster-info` | same as `gen-kas` |
| `prefetch` | it downloads into the host's shared download directory and can run longer than a query's bound |
| `doctor` | it checks and repairs the machine it runs on, and its exit status 2 already means a blocking check |
| `layers` (bare) | it reads this machine's layers; use `layers inspect KAS --on HOST` or `layers status KAS --on HOST` |
| `feed` | same as `gen-kas`; `feed refresh` has its own `--from HOST` form (see [feed.md](feed.md)) |
| `presets` | same as `gen-kas` |
| `settings` | same as `gen-kas` |
| `sched-triage` | same as `gen-kas` |
| `hashserv` | same as `gen-kas` |
| `prserv` | same as `gen-kas` |

## Validated on pc2

Run against bakar 0.44.0 on pc2 (qemuarm64, wrynose), all inside the 900 s bound:

- **Snapshot hold-back.** `getvar` with an untracked overlay answered (9 s), named the three untracked kas files the stack does not include on stderr, and left the host's delivered worktree clean and `runs/` unchanged. The delivered worktree held the overlay and the new recipe file and not the unreferenced kas files. `build ... --on pc2 --dry-run` right after was not refused and its plan listed the held-back files.
- **Wall times.** `dump` 8 s, `inspect busybox` 49 s (`--json` 47 s), `graph` 50 s, `diffsigs busybox do_compile` 181 s, `layers inspect` 9 s, `layers status` 10 s, `show` 8 s, `show --json` 7 s.
- **Refusals.** `dump -o`, `prefetch`, `doctor`, bare `layers` and `shell` each exit 2 with their stated reason and send nothing.
- **Left on the host.** One ref per distinct snapshot under `refs/bakar/<release>/`; nothing was deleted.

Not run: the untracked-file control (deleting the unreferenced kas file and re-querying), the `feed refresh` probe refusals, the hardware cases for `feed compose` and `feed import`. They need a project path and a leaf recipe that were not available, so the claims they cover rest on the unit tests only.

Observed limits on pc2:

- The stderr and stdout split in the table above is not yet re-validated on pc2 against this code. The earlier pc2 run used the previous code, and its `graph --format dot` output differed.

## See also

- [build.md](build.md) - building on a host with `--on`
- [drift.md](drift.md) - the drift probe on a host
- [bitbake.md](bitbake.md) - listing a recipe's tasks on a host
