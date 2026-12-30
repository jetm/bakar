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
| `--manifest` | `-f` | Manifest filename (NXP, Qualcomm) or oe-layertool config filename (TI). Use instead of `KAS_YAML` for those workspaces. |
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

# Qualcomm: compare against the manifest with its includes resolved
bakar drift -f qcom-6.6.119-QLI.1.8-Ver.1.1.xml -w ~/bsp

# TI: compare against the oe-layertool config
bakar drift -f processor-sdk-scarthgap-chromium-11.00.09.04-config_var01.txt -w ~/bsp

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

Columns: source name, pinned revision (a full SHA is cut to 8 chars; a TI tag or short SHA that no clone resolves is shown whole), actual HEAD SHA (8 chars, or `missing` for a pinned source with no clone), commit distance ahead of the pin, and a status (`DRIFTED`, `clean` or, for TI, `unknown`). The text and markdown output print names and SHAs literally: they are never read as markup, and a control character in them is shown as `?`.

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
- **Qualcomm**: the pins sit in included files, so they are read from what `repo manifest -o -` prints in `<workspace>/qcom`, with the includes resolved. `-m <manifest>` is added only when `-f` names a manifest other than the one the client includes, because it drops the client's local manifests. A project whose revision is not a full SHA has no pin. `drift` exits `2` when `<workspace>/qcom` is not a repo client, when `repo manifest` fails or prints something unreadable, or when no project is pinned to a commit.
- **TI**: refs are read from the oe-layertool config (`ti/oe-layertool/configs/variscite/<name>.txt`), one `name,uri,branch,commit[,layers=...]` line per source. A commit of `HEAD` is not a pin. A tag or short SHA is resolved in the source's clone. A pinned source with no clone is reported as `missing`. A ref the clone cannot resolve, or a clone with no readable HEAD, is reported with status `unknown`. Both count as drift. `drift` exits `2` when the config is missing, unreadable, names no source or holds a commit that begins with `-`. The config is a file of the `ti/oe-layertool` clone (`varigit/oe-layersetup` at `master_var01`), so for a missing one check the filename and that branch.
- **BYO/bbsetup**: pin SHAs are read from the lockfile `kas lock` writes next to the kas YAML (`<name>.lock.yml` for `<name>.yml`, pins under `overrides.repos`); a legacy `kas.lock` is still read. When no lockfile is present, bakar falls back to the git HEAD of each source directory, which means drift reports zero distance for every source - the output is accurate but uninformative without a lockfile.
- **meta-avocado kas files**: when the kas file sits inside a meta-avocado checkout, pins come from the commit fields of that kas file's merged kas configuration (the file plus everything it includes), not from a lockfile. Each pinned repository is compared with the clone in the workspace, which is the release-routed workspace unless `-w` names one. A pinned repository with no clone is reported as `missing` and counts as drift. A clone the build would refuse also counts as drift even when it sits at its pin: a dirty `bitbake`, or an entry with no usable commit pin (its `pinned` is null). A repository whose kas patches the reuse policy would leave unapplied is one too, reported with `drifted` true and distance 0; only a recipe or bbappend in the layer clears it, whatever `BAKAR_REPO_POLICY` says (see [build.md](build.md#repository-reuse-policy)). Drift pairs a diverged `openembedded-core` with a frozen `bitbake` only in host mode, as the build does, and resolves the mode the build's way, so the global `--host` and `--container` options (`bakar --container drift ...`) apply; in container mode a diverged `openembedded-core` counts as drift the build would refuse. A clone with commits the pin lacks shows `+N`; a clone that is an ancestor of its pin, the usual stale workspace, shows `-N` (behind). When the clone lacks the pinned commit, the distance is unknown (`?`), never zero. A release that cannot be routed exits `2` with its message.

With `--json`, TI and meta-avocado objects additionally carry `drifted` and `missing` booleans; other families keep the four keys above. A TI object also carries `"pin_unknown": true` when its pin could not be compared, and its `pinned` is then the resolved commit if there is one, else the ref as written.

**Drift computation:** outside meta-avocado, a source has drifted when its HEAD differs from its pin, ahead or behind. The distance is `git rev-list <pinned>..<actual> --count`, so a clone behind its pin shows `+0`; it is `?` when git cannot count it.

**Exit codes:**

- `0`: no drift - every source is at its pinned revision
- `1`: drift detected - at least one source is off its pin, missing or unknown
- `2`: the family could not be resolved, or the pin input (manifest, TI config or lockfile) is missing or cannot be used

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
