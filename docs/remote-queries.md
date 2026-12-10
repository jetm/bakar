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

## See also

- [build.md](build.md) - building on a host with `--on`
- [drift.md](drift.md) - the drift probe on a host
- [bitbake.md](bitbake.md) - listing a recipe's tasks on a host
