# bakar dump

Flatten the kas YAML plus tuning overlay into a single resolved YAML.

Runs `kas dump` on the build-YAML-plus-overlay argument. Useful for inspecting exactly what kas will receive before running a build, or for passing the resolved config to external tools.

## Synopsis

```text
bakar dump [KAS_YAML[:OVERLAY...]] [OPTIONS]
```

## Options

| Flag | Short | Description |
|------|-------|-------------|
| `--manifest` | `-f` | Manifest filename for BSP family dispatch |
| `--output` | `-o` | Write the resolved YAML to this path (default: stdout) |
| `--workspace` | `-w` | Workspace root override |
| `--on` | | Run the dump on this host over ssh against a delivered snapshot of your kas files. See [Running on a build host](#running-on-a-build-host) |

## Examples

```bash
# Dump the resolved config to stdout
bakar dump -f imx-6.12.49-2.2.0.xml

# Dump for a BYO build
bakar dump my-project.yml

# Save to a file for inspection
bakar dump my-project.yml -o /tmp/resolved.yml
cat /tmp/resolved.yml

# Pipe to yq for targeted queries
bakar dump my-project.yml | yq '.repos | keys'
```

## Notes

- `dump` leaves no run directory: it uses an ephemeral one, so `build/runs/` is not polluted.
- The output reflects the merged kas YAML plus the bakar tuning overlay. This is the exact config that `bakar build` would pass to kas-container.
- Without `--output`, the resolved YAML is printed to stdout. All other bakar output (progress lines) goes to stderr, so piping works cleanly.
- A failed dump keeps the `--output` target: an existing file is replaced only when kas exits 0. A target that is not a regular file (a pipe, a device), or that you may not write, is opened directly instead.

## Running on a build host

`--on HOST` (an ssh alias or `user@ip`) runs `bakar dump` on a build host instead of
locally. The host is reached with a delivered snapshot: bakar pushes your kas
files and untracked overlays to the host, then runs the command synchronously in
the delivered worktree under the host's shared build lock. The host's stdout
arrives on your stdout and its stderr on your stderr. The kas file must be a
meta-avocado machine file, and the release workspace it maps to must be
configured in `[workspaces]`, as for `bakar getvar --on`.

```bash
bakar dump my-project.yml --on pc2 > resolved.yml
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
- **Refusals (exit 2).** `-w` with `--on`, a missing kas file, and a kas file that
  is not a meta-avocado machine file, and `-o`/`--output` is refused.
- **The kas file.** Type it positionally or as `-f FILE.yml`. Typing both exits 2,
  and `--manifest=FILE.yml` and `-fFILE.yml` are refused with one line (type the
  file as `-f FILE.yml` or positionally), because the host re-parses the typed line.
- **Side effects on the host.** Each snapshot leaves a ref
  `refs/bakar/<name>/<commit12>` and a worktree on the host, the same as a build
  dispatch, and nothing else besides the bakar copy. A refusal that happens after the push still leaves
  the pushed ref.
- **Untracked kas files.** The snapshot holds back untracked kas files the named
  stack does not include; see
  [Running on a build host](getvar.md#running-on-a-build-host) for what counts as
  included and how to deliver a file that is held back.
- **No run directory.** `bakar dump` creates no `runs/<timestamp>` directory, locally
  or on the host, so `bakar report` and `bakar triage` never surface it.
  Because `-o` would write the file on the host, redirect stdout instead:
  `bakar dump KAS --on HOST > file`.

## See also

- [gen-kas.md](gen-kas.md) - generate the topology-only kas YAML (input to dump)
- [build.md](build.md) - the full pipeline that uses this config
