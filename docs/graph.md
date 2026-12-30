# bakar graph

Analyze a recipe's BitBake dependency graph and report structured insights.

## Synopsis

```text
bakar graph <recipe> [KAS_YAML[:OVERLAY...]] [OPTIONS]
```

## Description

`bakar graph` runs `bitbake -g <recipe>` inside kas-container, retrieves the
emitted `task-depends.dot` and `pn-buildlist` artifacts, and analyzes them with
the pure `bakar.graph_analyze` module. The result is a structured view of the
recipe's build graph without requiring the user to read raw `.dot` files.

The reported insights are:

| Insight | Meaning |
|---------|---------|
| **package count** | Number of recipes in `pn-buildlist` (the full build list for the target) |
| **direct deps** | The target's immediate (first-level) dependencies (`direct deps:` in the text report; `direct_deps` in JSON) |
| **transitive deps** | Count of transitive descendants of the target in the PN-collapsed graph - how many recipes a change to it can affect (`transitive deps:` in the text report; `blast_radius` in JSON) |
| **longest build chain** | The longest dependency path through the TASK-level graph (`networkx.dag_longest_path`), distinct from the PN-collapsed graph used for direct deps/transitive deps/critical recipes - entries are task nodes (`<recipe>.<task>`) |
| **cycles** | The task nodes (`<recipe>.<task>`) forming a dependency cycle in the TASK-level graph, or "no cycles" for an acyclic graph |
| **critical recipes** | The most depended-on recipes (highest in-degree) |

When a buildhistory `depends.dot` exists under `<bsp-root>/build/buildhistory/`
(`build-<distro>/buildhistory/` for Qualcomm),
an additional top-runtime-packages-by-fan-in section is appended; it is omitted
without error when absent. When that file cannot be parsed, the command warns on
stderr, naming the file, leaves the section out and still prints the rest of the
report.

For an unknown recipe or a failing `bitbake -g`, the command exits non-zero and
surfaces the bitbake error rather than printing empty graph data as success.

A `task-depends.dot` that is empty or cannot be parsed makes `--format text` and
`--format json` name the file and exit 1. `--format dot` does not parse the graph
and prints the file as it is.

## kas-container requirement

All graph data comes from bitbake running inside kas-container. A synced
workspace with a working container image is required. Run `bakar sync` first if
the workspace has not been initialized.

The bitbake calls issued are:

1. `bitbake-getvar -r <recipe> TOPDIR` - resolve `${TOPDIR}` for this recipe
2. `bitbake -g <recipe>` - generate the dependency graph artifacts
3. `cat ${TOPDIR}/task-depends.dot` - retrieve the task-level dependency graph
4. `cat ${TOPDIR}/pn-buildlist` - retrieve the full build list

The step logs (`graph-topdir.log`, `graph-bitbake-g.log`, `graph-task-depends.dot`,
`graph-pn-buildlist.log`) go to an ephemeral run directory that is discarded when
the command ends. `graph` creates no `build/runs/<timestamp>` directory, so
`bakar log`, `bakar report` and `bakar triage` do not see it.

## ${TOPDIR} retrieval note

`bitbake -g` writes `task-depends.dot` and `pn-buildlist` into `${TOPDIR}`
inside the container. The command resolves `${TOPDIR}` via
`bitbake-getvar -r <recipe> TOPDIR` and then `cat`s the two files from that
directory, rather than reading a fixed host subpath. This keeps retrieval
family-agnostic: the bbsetup family's `bsp_root` is the workspace root, so no
fixed in-container build dir maps back to the host across NXP, TI, and bbsetup.

## Options

| Flag | Short | Description |
|------|-------|-------------|
| `--manifest` | `-f` | Manifest filename for BSP family dispatch (NXP `.xml` or TI `.txt`) |
| `--machine` | `-m` | Override the target machine |
| `--workspace` | `-w` | Workspace root override |
| `--format` | | Output format: `text` (default), `dot`, or `json` |
| `--depth` | | Bound transitive dependency expansion to N levels |
| `--on` | | Run the analysis on this host over ssh against a delivered snapshot of your kas files. See [Running on a build host](#running-on-a-build-host) |

The positional `KAS_YAML` selects the workspace for BYO/bbsetup families; NXP
and TI workspaces dispatch via the `-f` manifest instead.

A colon-joined stack (`FILE.yml:OVERLAY.yml`) applies each overlay after the first
file and before bakar's tuning overlays, as `bakar dump` and `bakar getvar` do. A
segment that does not exist exits 2 and names it. `-f FILE.yml[:OVERLAY...]` is the
same as the positional; typing both exits 2.

The text report goes to stderr as a diagnostic. `--format dot` and `--format json`
write to stdout, and the dot output carries only the graph: kas startup lines stay
on stderr.

## --format

| Value | Output |
|-------|--------|
| `text` | Default. Human-readable report: package count, direct deps, transitive deps, longest chain, cycle report, critical recipes |
| `dot` | The raw `task-depends.dot` text, unmodified |
| `json` | A machine-readable document carrying every insight (see below) |

## --depth

`--depth N` bounds the transitive dependency expansion to N levels. Without it,
the transitive-descendant count includes all descendants. The text report labels
the bounded count as `transitive deps (depth N)` (the `blast_radius` value in
JSON).

## JSON output

`--format json` emits a single JSON document. Top-level keys:

Collapsing to recipe (PN) granularity routinely introduces a cycle the
underlying task graph does not have, so `longest_chain` and `cycle` are
computed on the task graph directly and carry task names rather than bare
recipe names.

```text
target                string   the analyzed recipe name
depth                 int|null the --depth bound, or null when unbounded
package_count         int      number of recipes in pn-buildlist
direct_deps           array    the target's immediate (first-level) dependencies
blast_radius          int      transitive descendant count of the target
longest_chain         array    task names (<recipe>.<task>) forming the longest build chain
cycle                 array    task names (<recipe>.<task>) forming a cycle, empty when acyclic
critical              array    [name, in-degree] pairs, most depended-on first
top_runtime_packages  array    [name, fan-in] pairs; present only when a
                              buildhistory depends.dot was found, parsed and
                              named at least one package
```

## Exit codes

| Code | Meaning |
|------|---------|
| 0 | Report printed successfully |
| 1 | `task-depends.dot` was empty or could not be parsed (`text` and `json`), or `TOPDIR` could not be resolved |
| 2 | No workspace found from the current directory and no `--workspace` given |
| other | bitbake exited non-zero (unknown recipe, `bitbake -g` failure, or container failure) |

## Examples

```bash
# Analyze busybox in an NXP workspace
bakar graph busybox -f imx-6.12.49-2.2.0.xml

# Machine-readable JSON for scripting
bakar graph busybox -f imx-6.12.49-2.2.0.xml --format json | jq .blast_radius

# Print the raw task-depends.dot
bakar graph busybox -f imx-6.12.49-2.2.0.xml --format dot

# Bound the blast-radius expansion to two levels
bakar graph core-image-minimal -f imx-6.12.49-2.2.0.xml --depth 2

# BYO kas YAML workspace - run from the workspace directory
bakar graph busybox

# Explicit workspace root from an unrelated directory
bakar graph busybox -f imx-6.12.49-2.2.0.xml -w /path/to/workspace
```

## Running on a build host

`--on HOST` (an ssh alias or `user@ip`) runs `bakar graph` on a build host instead of
locally. The host is reached with a delivered snapshot: bakar pushes your kas
files and untracked overlays to the host, then runs the command synchronously in
the delivered worktree under the host's shared build lock. The host's stdout
arrives on your stdout and its stderr on your stderr. The kas file must be a
meta-avocado machine file, and the release workspace it maps to must be
configured in `[workspaces]`, as for `bakar getvar --on`.

```bash
bakar graph busybox my-project.yml --on pc2 --format json | jq .blast_radius
```

- **Bounds.** The capture is bounded at 900 s; a command that runs longer, or an
  ssh failure, ends the command. When the bound is hit only the local ssh client
  is stopped: the host command may keep running and keep holding the shared build
  lock until it ends.
- **Exit codes.** An argument refusal, a failed preflight, or an unreachable
  host (ssh error or timeout, which names the host) exits 2. A refusal while
  delivering the snapshot (for example uncommitted key material or
    new files over the size cap, a failed workspace check, blocked pins) exits 1 and
  names its reason. Otherwise
  the exit status is the host command's own, passed through unchanged. The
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
- **No run directory.** `bakar graph` creates no `runs/<timestamp>` directory, locally
  or on the host, so `bakar report` and `bakar triage` never surface it.

## See also

- [inspect.md](inspect.md) - deep per-recipe inspection report
- [bitbake.md](bitbake.md) - recipe-level build and task passthrough
- [getvar.md](getvar.md) - resolve a single variable with full assignment history
- [shell.md](shell.md) - drop into the container to run bitbake tooling directly
- [sync.md](sync.md) - sync sources before running container-backed commands
