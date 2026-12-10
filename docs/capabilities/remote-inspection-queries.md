# `remote-inspection-queries`: which inspection commands accept `--on HOST`, how each reaches the host (registry lookup, read-only probe, or delivered snapshot), what each refuses, how transport and version failures exit, and that a query leaves no run directory, dirty worktree or deletion behind

**Delivered by:** bakar-on-inspection-commands
**Modules touched:** other, tests

## Delivery Note

Invocation: `bakar show kas/machine/qemuarm64.yml:kas/scratch-overlay.yml --json --on pc2` (the same stack form for `dump`, `inspect busybox`, `graph`, `diffsigs`, `layers inspect` and `layers status`; `bakar getvar AVOCADO_DISTRO_FEED_TASKS --recipe avocado-distro kas/machine/jetson-agx-thor.yml:kas/local-overlay.yml --on pc2` for a query that names an untracked overlay; a single kas file or `-f FILE.yml` also works)
Precondition: the same bakar base version on both machines (installed with `fleet repos update`), ssh key access to the host, a release workspace for the kas file's release on the host, `[workspaces]` routing configured locally as for `bakar build --on`, a kas file that sits in a meta-avocado checkout, and for `report` and `insights` a run started under a detach or dispatch unit
Success signal: exit 0 with the host's answer on stdout and its diagnostics on stderr, the host's delivered worktree still clean, and no run directory created in the host's build directory
Silent failure: a run started in the foreground on the host is invisible to `report` and `insights` through the registry and reads as not found; an untracked kas overlay that is not named in the stack is held back from the snapshot, so a query that needs it answers without it (one stderr line names the file), while an overlay named in the stack is delivered; a text report answers on stderr and only `--json` or `--format dot` reaches stdout; a host with the same base version but a different content hash only warns

## Purpose

A user inspecting a build host should not need to ssh in and copy files by hand. `--on HOST` runs an inspection command on the host and mirrors its stdout and exit status. The command reaches the host by one of three paths, depending on what it needs.

- **Registry lookup.** `report` and `insights` ask the host's detach registry for a run it knows. Nothing is delivered and nothing is written on the host. A foreground run on the host registers nothing and reads as not found.
- **Read-only probe.** `drift` compares the pins with the host's shared clones and renders the same table and exit status. Nothing is delivered. `bitbake --task listtasks` is the one `bitbake` task accepted; every other task and `devshell` is refused.
- **Delivered snapshot.** `getvar`, `dump`, `inspect`, `graph`, `diffsigs`, `layers inspect`, `layers status` and `show` deliver the user's own kas files and checkout to the host the way `bakar build --on` does, then run the command there. This is how an answer reflects an untracked overlay that exists only locally.

## Bounds

A registry lookup is bounded at 30 s. A delivered snapshot query runs in one synchronous ssh capture bounded at 900 s. A cold bitbake parse on the host (about 2 minutes on pc2) fits inside that bound; a query that exceeds it is cut off and exits 2 with a timeout message naming the host.

## Exit status

- Exit 2 when an argument is refused, the host is unreachable, the transport fails or times out, or the host's bakar is missing or of a different base version. The line names the host or the refusal reason, and nothing starts locally.
- Exit 1 when the snapshot cannot be delivered, for example untracked key material, the untracked-size cap, a failed workspace check or blocked pins. The line names the reason.
- Otherwise the exit status is the host command's own, passed through, so a clean `drift` is 0 and a drifted one is 1 exactly as locally.
- A same-version host with a different content hash prints a warning and continues.

## The seven delivered commands

`dump`, `inspect`, `graph`, `diffsigs`, `layers inspect`, `layers status` and `show` arrive by snapshot. A kas path typed with a leading `./` is matched. Without a kas file, or with a kas file that sits in no meta-avocado checkout, the command exits 2 with one line and sends nothing. `dump -o FILE` is refused with `--on` and names `--output`, because the file would be written on the host and not where the user asked. `layers` with no subcommand reads this machine's layers and stays local.

## What a query leaves behind

A query creates no `runs/<timestamp>` entry in the host's build directory, so `bakar report` and `bakar triage` never surface it and `bakar feed refresh --from HOST --run <build>` still accepts the build as the newest run. The host's delivered worktree stays clean. A delivered query adds one ref and one detached worktree per distinct snapshot, exactly as a build does. No query deletes anything on the host; the one exception is the stale bitbake lock cleanup the kas-shell commands already run, which can unlink a dead holder's lock files.

## Held-back untracked kas files

The snapshot carries the untracked files an included kas file references. An untracked kas file in the checkout that nothing in the stack references is held back, and one stderr line names it; the answer is otherwise unchanged. With nothing held back, stderr carries only what the host printed. A later `bakar build --on HOST --dry-run` is not refused for it.

## Refusals

A command that does not take `--on` exits 2 with one line `<command> stays local: <reason>`, and nothing is sent. `tests/test_on_refusals.py` fails when a top-level command has neither an `--on` option nor a refusal entry.

| Command | Reason |
|---------|--------|
| `prefetch` | it downloads into the host's shared download directory and can run longer than a query's bound |
| `doctor` | it checks and repairs the machine it runs on, and its exit status 2 already means a blocking check |
| `layers` (bare) | it reads this machine's layers; use `layers inspect KAS --on HOST` or `layers status KAS --on HOST` |
| `shell`, `run` | it is interactive |
| `monitor` | it is a live view |
| `clean`, `clean-cache`, `clean-recipe`, `rebuild`, `lock`, `stress-parse`, `sstate-seed`, `for-all`, `bitbake-override` | it deletes data or runs arbitrary commands, which remote dispatch refuses by design |
| `gen-kas`, `init`, `setup`, `changelog`, `diff`, `mirror`, `cache`, `cluster-info`, `presets`, `settings`, `sched-triage`, `hashserv`, `prserv` | it acts on local files or on the machine it runs on |
| `feed` | same as the local-files group; `feed refresh` has its own `--from HOST` form |

`prefetch` and `doctor` do not take `--on`.

See [remote-queries.md](../remote-queries.md) for the full command table.
