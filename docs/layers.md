# bakar layers

Print each synced layer's repo name, git short-hash, and branch. Extend with
two sub-verbs - `inspect` and `status` - for deeper per-layer and project-level
information via bitbake.

## Synopsis

```text
bakar layers [OPTIONS]
bakar layers inspect [KAS_YAML] [OPTIONS]
bakar layers status [KAS_YAML] [OPTIONS]
```

## Bare listing

`bakar layers` (no sub-verb) reads layer git state from the local workspace.
No kas-container is started.

### Options

| Flag | Short | Description |
|------|-------|-------------|
| `--manifest` | `-f` | Manifest filename for BSP family dispatch |
| `--workspace` | `-w` | Workspace root override |

### Examples

```bash
# List layers for the current workspace (auto-detected from cwd)
bakar layers

# List layers for a specific BSP manifest
bakar layers -f imx-6.12.49-2.2.0.xml

# List layers for an explicit workspace root
bakar layers -w /srv/bsp/nxp

# The bare form takes no KAS_YAML and no --on; for a BYO kas YAML use
# `bakar layers inspect my-project.yml` or `bakar layers status my-project.yml`
```

### Output

```text
meta-imx         abc12345  main
meta-variscite   def67890  dunfell-var01
poky             11223344  dunfell
meta-openembedded 99aabbcc main
```

Each row is: layer repo name, git short-hash, and branch.

### Notes

- Layers are discovered by reading the kas YAML repos and checking git state of
  each cloned repo under `sources/`.
- When no layers are found (sources not synced yet), the command prints a hint
  and exits 0.
- `--show-layers` on `bakar build` and `bakar sync` calls the same logic
  automatically.
- Enable `layers.show_hashes = true` in `~/.config/bakar/config.toml` to always
  print hashes after every build and sync.

## bakar layers inspect

Per-layer report: name, path, priority, LAYERSERIES_COMPAT, LAYERVERSION, and
what the layer provides.

Priority is read from the local `layer.conf` first, then overridden with the
authoritative value from `bitbake-layers show-layers` when the container run
succeeds. When the container capture fails, the command prints why on stderr,
still prints the report built from the layer configuration files, and exits with
the capture's status instead of 0.

**Container-backed:** requires a synced workspace and a working kas-container
image. Run `bakar sync` (or `bakar build`) before using this sub-verb.

### Options

| Flag | Short | Description |
|------|-------|-------------|
| `--manifest` | `-f` | Manifest filename for BSP family dispatch (NXP `.xml` or TI `.txt`) |
| `--workspace` | `-w` | Workspace root override |
| `--json` | | Emit a JSON object (`layers` array + `cross_validation_warnings`) instead of human-readable text |
| `--on` | | Run on this host over ssh against a delivered snapshot of your kas files. Needs `KAS_YAML`. See [Running on a build host](#running-on-a-build-host) |

### Examples

```bash
# Inspect layers for an NXP manifest-driven workspace
bakar layers inspect -f imx-6.12.49-2.2.0.xml

# JSON output for scripting
bakar layers inspect -f imx-6.12.49-2.2.0.xml --json | jq '.layers[] | select(.name == "meta-imx")'

# BYO kas YAML
bakar layers inspect my-project.yml

# Explicit workspace root
bakar layers inspect -f imx-6.12.49-2.2.0.xml -w /srv/bsp/nxp
```

### Output

```text
meta-imx
  path:     /work/sources/meta-imx/meta-imx
  priority: 6
  compat:   scarthgap whinsy
  version:  1

meta-variscite
  path:     /work/sources/meta-variscite
  priority: 8
  compat:   scarthgap
  version:  1

poky
  path:     /work/sources/poky/meta
  priority: 5
  compat:   scarthgap
```

### JSON output

`--json` emits a JSON object with a `layers` array and a `cross_validation_warnings`
array. The document goes to standard output, so it can be piped to `jq`. Each
element of `layers` has these fields:

```text
name      string  layer name
path      string  absolute path to the layer directory
priority  string  BBFILE_PRIORITY value (empty string if not set)
compat    string  LAYERSERIES_COMPAT value (space-separated release names)
version   string  LAYERVERSION value (empty string if not set)
provides  string  recipes or package groups the layer provides (when available)
```

`cross_validation_warnings` is a list of strings flagging layer-stack
inconsistencies (e.g. priority or compat mismatches); it is empty when none are
found.

## bakar layers status

Project-level build summary: effective MACHINE, DISTRO, DISTRO_CODENAME,
BB_NUMBER_THREADS, PARALLEL_MAKE, SOURCE_MIRROR_URL, SSTATE_MIRRORS, and the
hashserv URL. Values are resolved by running `bitbake-getvar` for each variable
inside kas-container.

When the container capture fails, `layers status` prints the failure on stderr
and exits with the capture's status. It prints no status block.

**Container-backed:** requires a synced workspace and a working kas-container
image. Run `bakar sync` (or `bakar build`) before using this sub-verb.

### Options

| Flag | Short | Description |
|------|-------|-------------|
| `--manifest` | `-f` | Manifest filename for BSP family dispatch (NXP `.xml` or TI `.txt`) |
| `--workspace` | `-w` | Workspace root override |
| `--json` | | Emit a JSON object instead of human-readable text |
| `--on` | | Run on this host over ssh against a delivered snapshot of your kas files. Needs `KAS_YAML`. See [Running on a build host](#running-on-a-build-host) |

### Examples

```bash
# Show project-level status for a manifest-driven workspace
bakar layers status -f imx-6.12.49-2.2.0.xml

# JSON output for scripting
bakar layers status -f imx-6.12.49-2.2.0.xml --json | jq .machine

# BYO kas YAML
bakar layers status my-project.yml

# Explicit workspace root
bakar layers status -f imx-6.12.49-2.2.0.xml -w /srv/bsp/nxp
```

### Output

```text
status:
  MACHINE:           imx8mp-lpddr4-evk
  DISTRO:            fsl-imx-xwayland
  DISTRO_CODENAME:   scarthgap
  BB_NUMBER_THREADS: 16
  PARALLEL_MAKE:     -j16
  SOURCE_MIRROR_URL: not set
  SSTATE_MIRRORS:    not configured
  hashserv:          not configured
```

### JSON output

`--json` emits a JSON object with these fields. The document goes to standard output, so it can be piped to `jq`:

```text
machine                  string       MACHINE value
distro                   string       DISTRO value
distro_codename          string       DISTRO_CODENAME value
bb_number_threads        string       BB_NUMBER_THREADS value
parallel_make            string       PARALLEL_MAKE value
source_mirror_url        string|null  SOURCE_MIRROR_URL value, null when not set
sstate_mirrors_configured bool        true when SSTATE_MIRRORS is non-empty
hashserv_url             string|null  BB_HASHSERV value, null when not configured
```

## Container requirement

`bakar layers inspect` and `bakar layers status` run
`bitbake-layers show-layers` and `bitbake-getvar` inside the kas-container image. Both
sub-verbs require:

- A synced workspace (`sources/` or `layers/` populated via `bakar sync` or
  `bakar build`).
- A working kas-container image pulled on the host (`kas-container` in PATH).

The bare `bakar layers` listing (git short-hash + branch) reads local git state
only and does not require kas-container or a synced workspace.

Local runs of `layers inspect` and `layers status` create no run directory.

## Running on a build host

`layers inspect` and `layers status` take `--on HOST` (an ssh alias or
`user@ip`) and run on a build host instead of locally. The bare `bakar layers`
does not take `--on`: it reads this machine's layers, and `--on` is refused with
a message pointing at the two sub-verbs.

The host is reached with a delivered snapshot: bakar pushes your kas files and
untracked overlays to the host, then runs the sub-verb synchronously in the
delivered worktree under the host's shared build lock. The host's stdout arrives
on your stdout and its stderr on your stderr, so `--json` output pipes as usual.
The kas file is required:

```bash
bakar layers inspect meta-avocado/kas/machine/qemux86-64.yml --on pc2 --json
bakar layers status meta-avocado/kas/machine/qemux86-64.yml --on pc2
```

- **Bounds.** The capture is bounded at 900 s; a command that runs longer, or an
  ssh failure, ends the command. When the bound is hit only the local ssh client
  is stopped: the host command may keep running and keep holding the shared build
  lock until it ends.
- **Exit codes.** A transport failure (ssh error or timeout) exits 2 and names
  the host. A refusal while delivering the snapshot (for example uncommitted key
  material or new files over the size cap, a failed workspace
  check, blocked pins) exits 1 and names
  its reason. Otherwise the exit status is the host command's own, passed through
  unchanged. This is a breaking change: a failed container capture on the host
  now ends the command with the capture's status instead of 0. The host answers
  with a copy of your own bakar, installed on first use (see
  [dispatch.md](dispatch.md)). When no copy can be used, the host's own bakar
  answers: a different version, or none, exits 2, and a different content hash
  prints a warning and continues.
- **Kas stack.** `KAS_YAML` may be a colon-joined stack of kas files (the
  machine file first, then overlays); the sub-verbs report on the whole stack.
  The kas file may be typed positionally or as `-f FILE.yml`; typing both exits
  2. `--manifest=FILE.yml` and `-fFILE.yml` are refused with one line naming the
  accepted forms.
- **Refusals (exit 2).** `-w` with `--on`, no `KAS_YAML` (the message shows
  `bakar layers inspect KAS --on HOST` or `bakar layers status KAS --on HOST`),
  a kas file that does not exist, and a kas file that is not a meta-avocado
  machine file are refused.
- **Side effects on the host.** Each snapshot leaves a ref
  `refs/bakar/<name>/<commit12>` and a worktree on the host, the same as a build
  dispatch, and nothing else besides the bakar copy. A refusal that happens after the push still leaves
  the pushed ref.
- **Limit.** The report resolves against the snapshot you deliver, so it reflects
  your local kas files, not whatever the host last built.

## See also

- [show.md](show.md) - local-only resolved build picture (no container needed)
- [build.md](build.md) - full build pipeline
- [sync.md](sync.md) - sync sources before running inspect or status
- [for-all.md](for-all.md) - run a command in every source repo
- [configuration.md](configuration.md) - `layers.show_hashes` setting
- [shell.md](shell.md) - drop into the container to run bitbake tooling manually
