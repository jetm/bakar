# bakar show

Print the resolved build picture from local data only - no kas-container needed.

## Synopsis

```text
bakar show [KAS_YAML] [OPTIONS]
```

## Description

`bakar show` reads the resolved `BuildConfig`, the tuning overlay stack, the
layer git state (`bblayers.conf`), and the cloned source repos from the local
workspace. It never starts kas-container or invokes bitbake. Five sections are
printed:

| Section | Content |
|---------|---------|
| **Config** | machine, distro, image, BSP family, container image, DL_DIR, SSTATE_DIR |
| **Overlays** | ordered list of `.yml` tuning overlays bakar would apply (base overlay first, then extras) |
| **Layers** | per-layer git short hash, branch, and version from `bblayers.conf` |
| **Sources** | cloned source repos discovered in the workspace |
| **Command** | exact `kas-container build` invocation a `bakar build` run would execute |

When `KAS_YAML` is a colon-joined stack of kas files, the Overlays section, the
JSON `overlays` list and the printed command include the overlays of the stack.
The text report is a diagnostic on stderr; `--json` goes to stdout.

Layers and Sources appear empty when the workspace has not been synced yet.
Run `bakar sync` (or `bakar build`) first to populate them.

## Options

| Flag | Short | Description |
|------|-------|-------------|
| `--manifest` | `-f` | Manifest filename for BSP family dispatch (NXP `.xml` or TI `.txt`) |
| `--workspace` | `-w` | Workspace root override |
| `--json` | | Emit a JSON document instead of formatted text |
| `--format` | | Output format: `text` (default) or `md` (Markdown headings) |
| `--on` | | Show the picture on this host over ssh against a delivered snapshot of your kas files. Needs `KAS_YAML`. See [Running on a build host](#running-on-a-build-host) |

## Local-only guarantee

`bakar show` reads only local state: resolved Python config objects, overlay
filenames on disk, `bblayers.conf`, and source repo directories. It does not
pull any images, start any daemons, or write to the build directory or sstate.
It works on a freshly cloned workspace that has never been built, and a local
run creates no run directory.

## JSON output

`--json` emits a single JSON document with exactly these top-level keys:

```text
config    object  machine, distro, image, bsp_family, container_image, dl_dir, sstate_dir
overlays  array   overlay filenames in application order
layers    array   {repo, short_hash, branch, version} per layer
sources   array   {name, path} per cloned source repo
command   string  the full kas-container invocation string
```

## Exit codes

| Code | Meaning |
|------|---------|
| 0 | Report printed (workspace may be un-built; Layers/Sources will be empty) |
| 2 | No workspace found from the current directory and no `--workspace` given |

## Running on a build host

`--on HOST` (an ssh alias or `user@ip`) runs `show` on a build host instead of
locally. The host is reached with a delivered snapshot: bakar pushes your kas
files and untracked overlays to the host, then runs the command synchronously in
the delivered worktree under the host's shared build lock. The host's stdout
arrives on your stdout and its stderr on your stderr, so `--json` output pipes
as usual. The kas file is required:

```bash
bakar show meta-avocado/kas/machine/qemux86-64.yml --on pc2 --json
```

The Layers and Sources sections describe the release workspace on the host, so
they show what is synced there.

- **Bounds.** The capture is bounded at 900 s; a command that runs longer, or an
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
- **Refusals (exit 2).** `-w` with `--on`, no `KAS_YAML` (the message shows
  `bakar show KAS --on HOST`), a kas file that does not exist, and a kas file
  that is not a meta-avocado machine file are refused.
- **Side effects on the host.** Each snapshot leaves a ref
  `refs/bakar/<name>/<commit12>` and a worktree on the host, the same as a build
  dispatch, and nothing else besides the bakar copy. A refusal that happens after the push still leaves
  the pushed ref.
- **Limit.** The picture resolves against the snapshot you deliver, so the
  Config and Overlays sections reflect your local kas files, not whatever the
  host last built.
- **Kas stack.** `KAS_YAML` may be a colon-joined stack of kas files (the
  machine file first, then overlays). The kas file may be typed positionally or
  as `-f FILE.yml`; typing both exits 2. `--manifest=FILE.yml` and `-fFILE.yml`
  are refused with one line naming the accepted forms.

## Examples

```bash
# Default text output, manifest-driven NXP workspace
bakar show -f imx-6.12.49-2.2.0.xml

# Workspace not yet synced - Config, Overlays, and Command sections are populated;
# Layers show "(none - run `bakar build` or `bakar sync` first)", Sources "(none - run `bakar sync` first)"
bakar show -f imx-6.12.49-2.2.0.xml

# Markdown output (one ## heading per section)
bakar show -f imx-6.12.49-2.2.0.xml --format md

# JSON document for scripting
bakar show -f imx-6.12.49-2.2.0.xml --json | jq .config

# Workspace root from a different directory
bakar show -f imx-6.12.49-2.2.0.xml --workspace /srv/bsp/nxp
```

## See also

- [build.md](build.md) - full build pipeline
- [sync.md](sync.md) - sync sources to populate Layers and Sources sections
- [layers.md](layers.md) - per-layer detail and project status via bitbake
- [configuration.md](configuration.md) - config.toml defaults that feed the Config section
