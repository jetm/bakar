# bakar presets

Named presets let you capture a full build configuration in `~/.config/bakar/config.toml` and invoke it with `bakar build --preset <name>`. Instead of retyping `--machine`, `--distro`, `--image`, `--manifest`, and `--branch` on every invocation, you write the values once and reference them by name. Multi-release presets extend this further: a single `--preset` invocation runs N sequential builds across Yocto releases and prints a summary table.

## Defining presets

Presets live in `~/.config/bakar/config.toml` as a TOML array-of-tables (`[[presets]]`). Each entry requires `name` and `family`. The supported families are `nxp`, `ti`, `generic`, and `bbsetup`.

### NXP single-release

```toml
[[presets]]
name = "imx8mp-scarthgap"
family = "nxp"
manifest = "imx-6.6.52-2.2.2.xml"
branch = "lf-6.6.y"
machine = "imx8mp-var-dart"
distro = "fsl-imx-xwayland"
image = "imx-image-full"
```

### NXP multi-release

Provide parallel lists of `manifests` and `branches` (same length):

```toml
[[presets]]
name = "imx8mp-all-releases"
family = "nxp"
manifests = ["imx-6.6.52-2.2.2.xml", "imx-6.12.49-2.2.0.xml"]
branches  = ["lf-6.6.y",             "lf-6.12.y"]
machine = "imx8mp-var-dart"
distro  = "fsl-imx-xwayland"
image   = "imx-image-full"
```

### bbsetup single-release

```toml
[[presets]]
name = "avocado-qemux86-64"
family = "bbsetup"
kas_yaml = "kas/avocado-qemux86-64.yml"
machine  = "qemux86-64"
image    = "avocado-os"
```

### bbsetup multi-release

Provide a list of kas YAML paths, one per release:

```toml
[[presets]]
name = "avocado-all-releases"
family = "bbsetup"
kas_yamls = ["kas/avocado-scarthgap.yml", "kas/avocado-styhead.yml"]
machine   = "qemux86-64"
image     = "avocado-os"
```

### generic (BYO kas YAML)

The `generic` family works identically to `bbsetup` but targets arbitrary kas YAML configurations not associated with a specific BSP toolchain:

```toml
[[presets]]
name = "my-bsp-dev"
family = "generic"
kas_yaml = "kas/my-custom-board.yml"
machine  = "my-board"
image    = "core-image-minimal"
```

### Field reference

| Field | Required for | Type | Notes |
|-------|-------------|------|-------|
| `name` | all | string | Unique identifier; used with `--preset` |
| `family` | all | string | One of `nxp`, `ti`, `generic`, `bbsetup` |
| `machine` | recommended | string | Target machine identifier |
| `distro` | nxp/ti | string | Distro (e.g. `fsl-imx-xwayland`) |
| `image` | recommended | string | Bitbake image target |
| `manifest` | nxp/ti single | string | Manifest filename (`.xml` or `.txt`) |
| `branch` | nxp/ti single | string | Source branch for the manifest |
| `manifests` | nxp/ti multi | list | One manifest per release |
| `branches` | nxp/ti multi | list | One branch per release; must match `manifests` length |
| `kas_yaml` | bbsetup/generic single | string | Path to kas YAML |
| `kas_yamls` | bbsetup/generic multi | list | One kas YAML path per release |

Use either single-release fields (`manifest`/`kas_yaml`) or multi-release fields (`manifests`/`kas_yamls`) - not both.

## Precedence

Presets slot into the same resolution stack as every other config source. From highest to lowest priority:

```text
CLI flag
  BAKAR_* environment variable
    workspace .bakar.toml
      preset (--preset <name>)
        user ~/.config/bakar/config.toml
          matching ~/.config/bakar/vendors.toml entry
            built-in family default
```

Explicit flags always win. Passing `--image avocado-os-dev` alongside `--preset avocado-qemux86-64` uses `avocado-os-dev` for the image and the preset values for everything else:

```bash
bakar build --preset avocado-qemux86-64 --image avocado-os-dev
```

## Building with a preset

```bash
# Use a preset by name
bakar build --preset imx8mp-scarthgap

# Override one field; the preset supplies the rest
bakar build --preset imx8mp-scarthgap --image imx-image-minimal

# Dry-run: preview what would build without invoking kas-container
bakar build --preset imx8mp-scarthgap --dry-run

# bbsetup preset
bakar build --preset avocado-qemux86-64

# Multi-release fan-out (builds each release sequentially)
bakar build --preset imx8mp-all-releases
```

A missing preset name exits non-zero immediately with a clear error:

```bash
bakar build --preset does-not-exist
# Error: preset 'does-not-exist' not found
```

## Output paths

Each preset build writes into a composed output directory under `<bsp_root>/build/`:

| Family | Single-release path | Multi-release path |
|--------|--------------------|--------------------|
| nxp/ti | `<distro>-<machine>-<version>` | same per release (version from manifest) |
| bbsetup/generic | `<image>-<machine>` | `<image>-<machine>-<kas-yaml-stem>` |

For NXP, the version is extracted from the manifest filename: `imx-6.6.52-2.2.2.xml` becomes `6.6.52-2.2.2`. For bbsetup multi-release, the kas YAML stem distinguishes releases: `kas/avocado-scarthgap.yml` becomes `avocado-scarthgap`.

A manifest, machine or distro given on the command line or in the environment replaces the preset's in the name, so `--machine other` does not build in the preset's own directory. For a kas file preset the environment variable is `KAS_MACHINE`; `BAKAR_MACHINE` counts only when the kas file names no machine.

A multi-release preset takes its files from its own list: `--manifest` or a kas file on the command line is refused (exit 2), and `BAKAR_MANIFEST` is ignored.

When two or more releases of a preset would get the same name, each of them gets a suffix, whatever their order in the list:

- nxp/ti: the manifest file name without its extension, for example `<distro>-<machine>-11.00.09.04-processor-sdk-scarthgap-chromium-11.00.09.04-config_var01`. If the names are still equal, the branch is added.
- bbsetup/generic: the directories above the kas file are added in front of its stem, as many as needed: `a/board.yml` and `b/board.yml` become `<image>-<machine>-a-board` and `<image>-<machine>-b-board`.

Releases that differ in nothing the name can show get their number in the list.

Non-preset builds use the existing `<bsp_root>/build/` layout unchanged.

## Multi-release builds

When a preset defines `manifests`/`branches` or `kas_yamls`, bakar builds each release sequentially, writes each into its own output directory, then prints a summary table:

```text
Release                Status  Duration
---------------------  ------  --------
imx-6.6.52-2.2.2.xml   passed  14m 02s
imx-6.12.49-2.2.0.xml  failed  9m 47s

1 of 2 release(s) failed.
```

The exit code is 0 only when all releases succeed. Partial outputs from failed releases remain in their directories for inspection.

A release that fails does not keep the next one from being built. A stop does: after Ctrl-C or `bakar stop` (which needs the release's directory or kas file, see the link below), the release that was building reads `stopped`, the ones after it read `not started`, and the command exits 1. See [stop.md](stop.md#stopping-a-multi-release-build).

Releases whose generic kas files (outside meta-avocado) sit in one directory build in the same `build/` there. With `--clean` that directory is cleaned once, before the first release, so a later release does not build from scratch and bakar says so. Keep the kas files in separate directories when each release needs its own build.

## Managing presets

### `bakar presets list`

Print all presets from `config.toml` and `vendors.toml`:

```bash
bakar presets list
```

Output shows name and family for each preset. Prints "No presets defined." and exits 0 when none are configured.

### `bakar presets show <name>`

Print the full details of one preset including all fields and, for multi-release presets, each release:

```bash
bakar presets show imx8mp-all-releases
```

Exits non-zero if the named preset does not exist.

### `bakar presets add`

Interactive wizard to add a new preset to `~/.config/bakar/config.toml`. Requires an interactive terminal (stdin must be a TTY):

```bash
bakar presets add
```

The wizard selects the family first, then prompts for the family-appropriate fields:

- nxp/ti: manifest, branch, machine, distro, image
- bbsetup/generic: kas YAML path, machine, image

The new entry is written atomically to `config.toml`. Exits non-zero when stdin is not a TTY or the name already exists.

### `bakar presets remove <name>`

Remove a preset from `~/.config/bakar/config.toml`:

```bash
bakar presets remove imx8mp-scarthgap
```

Vendor-shipped presets (from `vendors.toml`) cannot be removed this way. Exits non-zero if the name is not found in `config.toml`.

## Shell completion

`--preset` offers tab-completion from your defined presets:

```bash
bakar build --preset <TAB>
# imx8mp-scarthgap    imx8mp-all-releases    avocado-qemux86-64
```

See [completion.md](completion.md) for setup instructions for bash, zsh, and fish.

## See also

- [build.md](build.md) - full build pipeline options
- [configuration.md](configuration.md) - env vars and config.toml structure
- [config-reference.md](config-reference.md) - all config keys with types and defaults
- [settings.md](settings.md) - read and write config.toml defaults
