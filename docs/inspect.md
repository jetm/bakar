# bakar inspect

Print a deep per-recipe inspection report by combining two bitbake calls inside kas-container.

## Synopsis

```text
bakar inspect <recipe> [KAS_YAML[:OVERLAY...]] [OPTIONS]
```

The optional `KAS_YAML` positional selects a BYO/bbsetup workspace (the workspace is resolved next to it); omit it for an nxp/ti workspace dispatched via `--manifest`.

A colon-joined stack (`FILE.yml:OVERLAY.yml`) applies each overlay after the first
file and before bakar's tuning overlays, as `bakar dump` and `bakar getvar` do. A
segment that does not exist exits 2 and names it. `-f FILE.yml[:OVERLAY...]` is the
same as the positional; typing both exits 2.

`inspect` writes the text report to stderr as a diagnostic. `--json` writes the
JSON document to stdout.

## Description

`bakar inspect` aggregates the output of two (or three with `--recursive`) bitbake calls
into one structured report covering everything bakar knows about a recipe before it builds.

| Section | Source | Content |
|---------|--------|---------|
| **Identity** | `bitbake-layers show-recipes`, `bitbake -e` | PN, PV, PR, providing layer, recipe file path (from `FILE`); the `bbappends` field is currently always empty |
| **Sources** | `bitbake -e` | SRC_URI, LICENSE, LIC_FILES_CHKSUM |
| **Paths** | `bitbake -e` | Resolved WORKDIR, S (source dir), B (build dir), D (staging dir), T (temp dir) - parsed from the env dump, not a separate getvar call |
| **Inherits** | `bitbake -e` | bbclasses inherited by the recipe (from INHERITED) |
| **Packages** | `bitbake -e` | PACKAGES list with per-package RDEPENDS |
| **Dependencies** | `bitbake -e` | Build deps (DEPENDS) and runtime deps (RDEPENDS) |

With `--recursive/-r` the Dependencies section gains a transitive forward-deps subsection
(the build graph from `bitbake -g`). A reverse-deps subsection is emitted but is not
populated in the current implementation (see the `--recursive` note below).

For an unknown recipe, `inspect` exits non-zero and surfaces the bitbake error rather than
printing an empty report as success.

## kas-container requirement

All data comes from bitbake running inside kas-container. A synced workspace with a working
container image is required. Run `bakar sync` first if the workspace has not been initialized.

The bitbake calls issued are:

1. `bitbake-layers show-recipes <recipe>` - providing layer and version (no `-f`)
2. `bitbake -e <recipe>` - full environment dump (Identity `FILE`, Sources, Paths, Inherits, Packages, Dependencies). `bitbake -e` is a superset of `bitbake-getvar`, so WORKDIR/S/B/D/T are read from this dump rather than a separate getvar call
3. `bitbake -g <recipe>` - transitive dep graph (`--recursive` only)

The step logs (`inspect-show-recipes.log`, `inspect-env.log`, and with `--recursive`
`inspect-recursive.log`) go to an ephemeral run directory that is discarded when
the command ends. `inspect` creates no `build/runs/<timestamp>` directory, so
`bakar log`, `bakar report` and `bakar triage` do not see it.

## Options

| Flag | Short | Description |
|------|-------|-------------|
| `--manifest` | `-f` | Manifest filename for BSP family dispatch (NXP `.xml` or TI `.txt`) |
| `--machine` | `-m` | Override the target machine |
| `--workspace` | `-w` | Workspace root override |
| `--json` | | Emit the report as a single JSON document |
| `--recursive` | `-r` | Add transitive forward and reverse dependencies to the Dependencies section |
| `--on` | | Run the inspection on this host over ssh against a delivered snapshot of your kas files. See [Running on a build host](#running-on-a-build-host) |

## --recursive note

`--recursive` triggers `bitbake -g <recipe>`, which writes `pn-buildlist` and
`task-depends.dot` to the build directory and emits the dependency graph to stdout.
The forward list comes from the captured stdout; reverse deps from `bitbake -g` are
sparse in the current implementation (the reverse list is empty unless bitbake emits
them directly, which it does not in most versions). Full reverse dep resolution
(`bitbake-layers show-recipes --filter-by-provides`) is not yet implemented.

## JSON output

`--json` emits a single JSON document. Top-level keys:

```text
identity      object   PN, PV, PR, layer, recipe_file, bbappends
sources       object   SRC_URI, LICENSE, LIC_FILES_CHKSUM
paths         object   WORKDIR, S, B, D, T
inherits      array    bbclass names
packages      array    {package, rdepends} per package
dependencies  object   DEPENDS (array), RDEPENDS (array);
                       with --recursive: transitive_forward (array), transitive_reverse (array)
```

## Exit codes

| Code | Meaning |
|------|---------|
| 0 | Report printed successfully |
| 2 | No workspace found from the current directory and no `--workspace` given |
| other | bitbake exited non-zero (unknown recipe, parse error, or container failure) |

## Examples

```bash
# Inspect busybox in an NXP workspace
bakar inspect busybox -f imx-6.12.49-2.2.0.xml

# Include transitive dependencies
bakar inspect core-image-minimal -f imx-6.12.49-2.2.0.xml --recursive

# JSON output for scripting
bakar inspect busybox -f imx-6.12.49-2.2.0.xml --json | jq .identity

# Machine override
bakar inspect linux-imx -f imx-6.12.49-2.2.0.xml -m imx8mp-var-dart

# BYO kas YAML workspace - run from the workspace directory
bakar inspect busybox

# Explicit workspace root from an unrelated directory
bakar inspect busybox -f imx-6.12.49-2.2.0.xml -w /path/to/workspace
```

## Running on a build host

`--on HOST` (an ssh alias or `user@ip`) runs `bakar inspect` on a build host instead of
locally. The host is reached with a delivered snapshot: bakar pushes your kas
files and untracked overlays to the host, then runs the command synchronously in
the delivered worktree under the host's shared build lock. The host's stdout
arrives on your stdout and its stderr on your stderr. The kas file must be a
meta-avocado machine file, and the release workspace it maps to must be
configured in `[workspaces]`, as for `bakar getvar --on`.

```bash
bakar inspect busybox my-project.yml --on pc2 --json | jq .identity
```

- **Bounds.** The capture is bounded at 900 s; a command that runs longer, or an
  ssh failure, ends the command. When the bound is hit only the local ssh client
  is stopped: the host command may keep running and keep holding the shared build
  lock until it ends.
- **Exit codes.** An argument refusal, a failed preflight, or an unreachable
  host (ssh error or timeout, which names the host) exits 2. A refusal while
  delivering the snapshot (for example uncommitted key material or new files over
  the size cap, a failed workspace check, blocked pins) exits 1
  and names its reason. Otherwise the exit status is the host command's own,
  passed through unchanged. The
  host answers with a copy of your own bakar, installed on first use (see
  [dispatch.md](dispatch.md)). When no copy can be used, the host's own bakar
  answers: a different version, or none, exits 2, and a different content hash
  prints a warning and continues.
- **Typing the stack.** The stack is typed as for `bakar getvar --on`. An untracked
  overlay named in it is delivered. The kas file may be typed positionally or as
  `-f FILE.yml`. `--manifest=FILE.yml` and `-fFILE.yml` are refused (exit 2) with one
  line naming the accepted forms.
- **Refusals (exit 2).** `-w` with `--on`, a missing kas file, and a kas file that
  is not a meta-avocado machine file.
- **Side effects on the host.** Each snapshot leaves a ref
  `refs/bakar/<name>/<commit12>` and a worktree on the host, the same as a build
  dispatch, and nothing else besides the bakar copy. A refusal that happens after the push still leaves
  the pushed ref.
- **Untracked kas files.** The snapshot holds back untracked kas files the named
  stack does not include; see
  [Running on a build host](getvar.md#running-on-a-build-host) for what counts as
  included and how to deliver a file that is held back.
- **No run directory.** `bakar inspect` creates no `runs/<timestamp>` directory, locally
  or on the host, so `bakar report` and `bakar triage` never surface it.

## See also

- [getvar.md](getvar.md) - resolve a single variable with full assignment history
- [layers.md](layers.md) - per-layer detail and project-level status via bitbake
- [shell.md](shell.md) - drop into the container to run bitbake tooling directly
- [sync.md](sync.md) - sync sources before running container-backed commands
