# bakar drift

Compare each source layer's pinned revision against its actual checked-out HEAD.

## Synopsis

```text
bakar drift [KAS_YAML] [OPTIONS]
```

## Arguments

| Argument | Description |
|----------|-------------|
| `KAS_YAML` | Kas config file (BYO/bbsetup workspaces). Omit when using `--manifest`. |

## Options

| Flag | Short | Description |
|------|-------|-------------|
| `--manifest` | `-f` | Manifest filename (NXP/TI). Use instead of `KAS_YAML` for NXP/TI workspaces. |
| `--workspace` | `-w` | Workspace root override |
| `--all` | | Include sources with no drift (clean repos) |
| `--json` | | Emit output as a JSON array |
| `--format` | | Output format: `text` (default) or `md` |

## Examples

```bash
# BYO/bbsetup: compare pinned lockfile SHAs against checked-out HEADs
bakar drift meta-avocado/kas/machine/qemux86-64.yml -w ~/bsp

# NXP: compare manifest-pinned SHAs against checked-out HEADs
bakar drift -f imx-6.6.52-2.2.2.xml -w ~/bsp/nxp

# Show all sources, including those with no drift
bakar drift meta-avocado/kas/machine/qemux86-64.yml --all

# Emit machine-readable JSON (parseable by jq)
bakar drift meta-avocado/kas/machine/qemux86-64.yml --json | jq '.[].source'

# Markdown output (for embedding in reports or issues)
bakar drift -f imx-6.6.52-2.2.2.xml --format md
```

## Output

Default text output, one row per drifted source:

```text
Source                              Pinned      Actual  Distance  Status
---------------------------------------------------------------------------
meta-imx                          abc12345    def67890        +7  DRIFTED
poky                              11223344    55667788        +2  DRIFTED
```

Columns: source name, pinned SHA (8 chars), actual HEAD SHA (8 chars), commit distance ahead of the pin, and a status (`DRIFTED` or `clean`). The text and markdown output print names and SHAs literally: they are never read as markup, and a control character in them is shown as `?`.

With `--all`, clean sources are included with an empty distance and a `clean` status:

```text
Source                              Pinned      Actual  Distance  Status
---------------------------------------------------------------------------
meta-imx                          abc12345    def67890        +7  DRIFTED
meta-variscite                    11223344    11223344            clean
```

With `--json`, output is a JSON array. Each object contains:

```json
[
  {
    "source": "meta-imx",
    "pinned": "abc12345",
    "actual": "def67890",
    "distance": 7
  }
]
```

## Notes

**Pin reading by family:**

- **NXP**: pin SHAs are read from the manifest XML (`--manifest/-f`) via `parse_manifest_pins`. Each `<project>` element's `revision` attribute is the pinned commit.
- **TI**: the input is an oe-layertool `.txt` config, and `drift` does not read it yet. A TI workspace exits `2` with `drift does not read TI layer config files yet: <path>`, so no source is reported clean.
- **BYO/bbsetup**: pin SHAs are read from the kas lockfile (`kas.lock` or the output of `kas lock --format json`). The lockfile must contain a top-level `repos` key with per-repo `commit` fields. When no lockfile is present, bakar falls back to the git HEAD of each source directory, which means drift reports zero distance for every source - the output is accurate but uninformative without a lockfile.
- **meta-avocado kas files**: when the kas file sits inside a meta-avocado checkout, pins come from the commit fields of that kas file's merged kas configuration (the file plus everything it includes), not from a lockfile. Each pinned repository is compared with the clone in the workspace, which is the release-routed workspace unless `-w` names one. A pinned repository with no clone is reported as `missing` and counts as drift. A clone the build would refuse also counts as drift even when it sits at its pin: a dirty `bitbake`, or an entry with no usable commit pin (its `pinned` is null). A repository whose kas patches the reuse policy would leave unapplied is one too, reported with `drifted` true and distance 0; only a recipe or bbappend in the layer clears it, whatever `BAKAR_REPO_POLICY` says (see [build.md](build.md#repository-reuse-policy)). Drift pairs a diverged `openembedded-core` with a frozen `bitbake` only in host mode, as the build does, and resolves the mode the build's way, so the global `--host` and `--container` options (`bakar --container drift ...`) apply; in container mode a diverged `openembedded-core` counts as drift the build would refuse. A clone with commits the pin lacks shows `+N`; a clone that is an ancestor of its pin, the usual stale workspace, shows `-N` (behind). When the clone lacks the pinned commit, the distance is unknown (`?`), never zero. With `--json`, each object additionally carries `drifted` and `missing` booleans; other families keep the four keys above. A release that cannot be routed exits `2` with its message.

**Drift computation:** for each source, bakar runs `git rev-parse HEAD` in the checked-out directory and `git rev-list <pinned>..<actual> --count` to measure how many commits the workspace has advanced past the pin. Only sources that have moved forward are reported by default.

**Exit codes:**

- `0`: no drift - every source is at its pinned revision
- `1`: drift detected - at least one source has advanced past its pin
- `2`: the family could not be resolved, the pin input (manifest/lockfile) is missing or unreadable for the resolved family, or the workspace is a TI one

## Running on a build host

```bash
bakar drift meta-avocado/kas/machine/qemux86-64.yml --on build-host
```

`--on HOST` reports the drift of the release workspace on `HOST` instead of the local one. Only a meta-avocado kas file is accepted: the pins come from that file here, and the workspace is the one the release maps to on the host.

It is a probe and nothing else. bakar runs read-only git queries in the host's clones over ssh, so bakar does not need to be installed there, and nothing is delivered, written or fetched on the host. The report matches the local one, including the commit distance per row (`+N`, `-N` or `?`). A drifted clone that does not hold its pin commit cannot be measured: the Distance column shows `absent` and the `--json` row has `"distance": null` and `"pin_in_clone": false`. The field appears only in that case; `?` means the distance could not be computed for another reason. The table goes to stderr and `--json` goes to stdout.

| Exit | Meaning |
|------|---------|
| `0` | Every source is on its pin |
| `1` | At least one source is not on its pin |
| `2` | A refusal, an unreachable host, or a host workspace that is missing or not a git checkout |

The refusals, each printed before anything is sent: no kas file, `--manifest` together with a kas file, `-w` (the release maps to the workspace on the host, so a named one would be ignored), and a host name that starts with `-`. See [remote-queries.md](remote-queries.md) for the commands that take `--on`.

## See also

- [remote-queries.md](remote-queries.md) - which commands take `--on HOST`
- [diff.md](diff.md) - compare two manifest or kas config versions directly
- [lock.md](lock.md) - pin current SHAs to a lockfile
- [layers.md](layers.md) - inspect current layer SHAs without comparing to a pin
- [changelog.md](changelog.md) - generate release notes between two pinned states
