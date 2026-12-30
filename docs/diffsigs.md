# bakar diffsigs

Show why a task missed sstate and rebuilt by comparing the current and prior task signatures.

## Synopsis

```text
bakar diffsigs RECIPE TASK [KAS_YAML[:OVERLAY...]] [OPTIONS]
```

A colon-joined stack (`FILE.yml:OVERLAY.yml`) applies each overlay after the first
file and before bakar's tuning overlays, as `bakar dump` and `bakar getvar` do. A
segment that does not exist exits 2 and names it. `-f FILE.yml[:OVERLAY...]` is the
same as the positional; typing both exits 2.

The text report (structured summary or `--raw`) goes to stderr as a diagnostic.

## How it works

`diffsigs` runs two sequential steps inside kas-container:

1. **printdiff** - `bitbake -S printdiff <recipe>` generates fresh sigdata for the recipe using bitbake's `printdiff` signature handler. This writes per-task `.sigdata` stamp files under `build/tmp/stamps/`.
2. **diffsigs** - `bitbake-diffsigs -t <recipe> <task>` compares the newly generated sigdata against the prior build's sigdata and renders the per-variable old-vs-new differences.

By default `diffsigs` parses the `bitbake-diffsigs` output and renders a structured summary: the **root cause(s)** (the variables or dep-list change that moved the hash), the **rebuild chain** (how the requested task traces back to the root-cause task, possibly across recipes), and the **dependency list diff** (tasks added/removed from the signature). Pass `--raw` to print the full unprocessed `bitbake-diffsigs` text instead. When no structure can be extracted, the raw kas-stripped text is printed as a fallback.

When no prior sigdata exists (no prior build has run for this recipe), the second step fails and `diffsigs` exits non-zero with a message explaining that a prior build is required. It does not print an empty diff as success.

## Prior-build requirement

`diffsigs` needs at least one completed prior build for the recipe and task combination. The prior build writes the reference `.sigdata` files that `bitbake-diffsigs` compares against. If those files are absent:

```text
Required sigdata for busybox:do_compile does not exist.
Run a build first so bitbake writes the reference sigdata stamps,
then re-run: bakar diffsigs
```

Run `bakar build` for the workspace first, then re-run `diffsigs` after a subsequent change triggers a rebuild.

## Options

| Flag | Short | Description |
|------|-------|-------------|
| `--manifest` | `-f` | Manifest filename for BSP family dispatch (NXP `.xml` or TI `.txt`) |
| `--machine` | `-m` | Override the target machine |
| `--raw` | | Print the full unprocessed `bitbake-diffsigs` output (including kas startup lines) instead of the structured summary |
| `--workspace` | `-w` | Workspace root override |
| `--on` | | Run the diff on this host over ssh against a delivered snapshot of your kas files. Needs `KAS_YAML`. See [Running on a build host](#running-on-a-build-host) |

## Examples

```bash
# Find out why busybox do_compile rebuilt
bakar diffsigs busybox do_compile -f imx-6.12.49-2.2.0.xml

# Investigate a kernel task rebuild (machine override)
bakar diffsigs linux-imx do_compile -f imx-6.12.49-2.2.0.xml -m imx8mp-var-dart

# BYO kas YAML workspace - run from the workspace directory
bakar diffsigs busybox do_fetch

# Explicit workspace root from an unrelated directory
bakar diffsigs busybox do_compile -f imx-6.12.49-2.2.0.xml -w /path/to/workspace
```

## Output

Default (structured) output:

```text
diffsigs: busybox do_compile

Root cause:
  WORKDIR changed
  (basehash changed independently - task function or referenced code changed)

Rebuild chain  (2 levels deep):
  busybox:do_compile  ← requested
    ↳ busybox:do_fetch  ← root cause

Dependency list diff  (1 added, 1 removed):
  + virtual/libc:do_populate_sysroot
  - virtual/libc-initial:do_populate_sysroot
```

With `--raw`, the full unprocessed `bitbake-diffsigs` output is printed instead
(`basehash changed from ... to ...`, `Variable X changed:` with old/new values),
including the kas startup lines.

## Running on a build host

`--on HOST` (an ssh alias or `user@ip`) runs the diff on a build host instead of
locally. The host is reached with a delivered snapshot: bakar pushes your kas
files and untracked overlays to the host, then runs `diffsigs` synchronously in
the delivered worktree under the host's shared build lock. The host's stdout
arrives on your stdout and its stderr on your stderr. The kas file is required:

```bash
bakar diffsigs busybox do_compile meta-avocado/kas/machine/qemux86-64.yml --on pc2
```

- **Needs sigdata on the host.** The comparison reads the sigdata of an earlier
  build of the same checkout on the host. Without one, the host run fails with
  the "Required sigdata ... does not exist" message and a non-zero status; run a
  build there first.
- **Bounds.** The capture is bounded at 900 s; a diff that runs longer, or an
  ssh failure, ends the command. When the bound is hit only the local ssh client
  is stopped: the host command may keep running and keep holding the shared build
  lock until it ends.
- **Exit codes.** A transport failure (ssh error or timeout) exits 2 and names
  the host. A refusal while delivering the snapshot (for example uncommitted key
  material or new files over the size cap, a failed workspace
  check, blocked pins) exits 1 and names
  its reason. Otherwise the exit status is the host command's own, passed through
  unchanged. The host answers with a copy of your own bakar, installed on first
  use (see [dispatch.md](dispatch.md)). When no copy can be used, the host's own
  bakar answers: a different version, or none, exits 2, and a different content
  hash prints a warning and continues.
- **Typing the stack.** The stack is typed as for `bakar getvar --on`. An untracked
  overlay named in it is delivered. The kas file may be typed positionally or as
  `-f FILE.yml`. `--manifest=FILE.yml` and `-fFILE.yml` are refused (exit 2) with one
  line naming the accepted forms.
- **Refusals (exit 2).** `-w` with `--on`, no `KAS_YAML` (the message shows
  `bakar diffsigs RECIPE TASK KAS --on HOST`), a kas file that does not exist,
  and a kas file that is not a meta-avocado machine file are refused.
- **Side effects on the host.** Each snapshot leaves a ref
  `refs/bakar/<name>/<commit12>` and a worktree on the host, the same as a build
  dispatch. The first use of a copy of bakar also leaves that copy (see
  [dispatch.md](dispatch.md)). A refusal that happens after the push still leaves
  the pushed ref.
- **Limit.** The new signatures come from the snapshot you deliver, so they
  reflect your local kas files; the reference signatures come from the host's
  earlier build.

## Notes

- Both steps run inside kas-container - a synced workspace and a working container image are required.
- The `printdiff` step may take several minutes for complex recipes because bitbake parses the full recipe environment before computing signatures.
- A local run writes its two step logs (`diffsigs-printdiff.log`, `diffsigs-render.log`) to a temporary directory that is removed on exit, so `diffsigs` creates no `runs/<timestamp>` directory for `report` or `triage` to surface.
- `diffsigs` is read-only with respect to deploy artifacts and sstate. The `.sigdata` stamps written by the `printdiff` step are normal bitbake build state, not mutations of existing build outputs.

## See also

- [build.md](build.md) - run the build that generates the reference sigdata
- [triage.md](triage.md) - surface the failing step and recipe log after a build failure
- [shell.md](shell.md) - drop into the container to run `bitbake-diffsigs` manually
- [log.md](log.md) - tail the diffsigs run logs directly
- [insights.md](insights.md) - `bakar insights --natives` explains all the native/cross recipes of a finished run, where `bakar diffsigs` explains one task
