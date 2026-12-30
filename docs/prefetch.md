# bakar prefetch

Pre-fetch all recipe sources into `DL_DIR` without running the build.

Runs `bitbake --runall=fetch <image>` inside the kas environment, populating the download cache ahead of an offline build.

`--on` is refused: prefetch downloads into the host's shared download directory and can run longer than a query's bound. It prints `prefetch stays local: ...` and exits 2. See [remote-queries.md](remote-queries.md).

## Synopsis

```text
bakar prefetch [KAS_YAML] [OPTIONS]
```

## Options

| Flag | Short | Description |
|------|-------|-------------|
| `--manifest` | `-f` | Manifest filename for BSP family dispatch |
| `--machine` | `-m` | Target machine |
| `--image` | `-i` | Fetch target (e.g. `core-image-minimal`, `var-thin-image`). Explicit `--image` always wins; when omitted, the fetch target defaults to `core-image-minimal` for bitbake-setup and BYO/generic workspaces |
| `--workspace` | `-w` | Workspace root override |

## Examples

```bash
# Pre-fetch all sources for the current NXP workspace
bakar prefetch -f imx-6.12.49-2.2.0.xml

# Pre-fetch with a specific machine
bakar prefetch -f imx-6.12.49-2.2.0.xml -m imx8mp-var-dart

# Pre-fetch for a BYO build
bakar prefetch my-project.yml

# Pre-fetch TI sources
bakar prefetch -f processor-sdk-10.1.0.8-config_var1.txt -m am62x-var-som
```

## Notes

- Positional YAML and `--manifest` are mutually exclusive.
- The download cache path is controlled by `build.dl_dir` in `~/.config/bakar/config.toml` or the `DL_DIR` variable in your kas YAML.
- Prefetch is gated on the build directory's bitbake lock. It refuses to start (exit code 1) while a peer node's ownership marker or a live local build holds that lock. A peer-held or unattributable lock names the marker file and tells you how to clear it by hand when no build runs on any node; a live local build names its pid (or the container label in parentheses for a container build). A marker file that cannot be read or written is refused with the marker path and the errno.
- For the run, prefetch writes the ownership marker so a peer sees the build directory as in use. It removes the marker when the run ends, but only when the bitbake lock is absent and no other `bakar` command on this host still holds the build directory.
- A running prefetch blocks removals of the build directory on this host, such as `bakar clean` and `bakar build --clean`, even before BitBake's lock exists: they exit 1, delete nothing and name the prefetch pid. Wait for the prefetch to finish, or interrupt it. See [clean.md](clean.md).
- Useful before a conference, lab session, or air-gapped build where network access will be unavailable.

## Typical offline workflow

```bash
# 1. Pre-fetch while connected
bakar prefetch -f imx-6.12.49-2.2.0.xml -m imx8mp-var-dart

# 2. Transfer DL_DIR to the air-gapped machine

# 3. Point builds at the transferred cache
bakar settings set build.dl_dir /path/to/transferred/downloads

# 4. Build offline
bakar build -f imx-6.12.49-2.2.0.xml -m imx8mp-var-dart
```

## See also

- [build.md](build.md) - full build pipeline
- [settings.md](settings.md) - configure `build.dl_dir` and `build.sstate_dir`
