# bakar lock

Pin every floating layer revision to an exact commit for reproducible builds.

## Synopsis

```text
bakar lock [KAS_YAML] [OPTIONS]
```

## Options

| Flag | Short | Description |
|------|-------|-------------|
| `--manifest` | `-f` | Manifest filename for BSP family dispatch |
| `--output` | `-o` | Write the pinned manifest here (NXP only; default: `<bsp_root>/pinned-manifest.xml`) |
| `--workspace` | `-w` | Workspace root override |

## Examples

```bash
# Lock NXP manifest to current HEAD SHAs
bakar lock -f imx-6.12.49-2.2.0.xml

# Lock to a custom output path
bakar lock -f imx-6.12.49-2.2.0.xml -o ~/manifests/pinned-20260601.xml

# Lock a BYO project (produces my-project.lock.yml beside it)
bakar lock my-project.yml
bakar lock -f processor-sdk-10.1.0.8-config_var1.txt

# Lock a meta-avocado kas file (produces kas/machine/qemux86-64.lock.yml beside it)
bakar lock meta-avocado/kas/machine/qemux86-64.yml
```

## Output

**NXP** (repo manifest): writes a pinned `manifest.xml` using `repo manifest -r`. Default output is `<bsp_root>/pinned-manifest.xml`.

**BYO / TI / bbsetup**: runs `kas lock` and writes `<stem>.lock<suffix>` beside the kas file (`my-project.yml` gives `my-project.lock.yml`). kas applies that file by itself whenever the kas file is used.

**meta-avocado kas files**: kas locks the configuration bakar generates in the build directory. When kas succeeds, bakar moves the pins to `<stem>.lock<suffix>` beside the kas file you named and prints its path:

- A lockfile already there keeps its pins and gains only the repositories it did not cover. To pin everything anew, delete it first.
- Only repositories that the merged configuration leaves without a commit are pinned. Other pins, such as those of a lockfile an older bakar left in the build directory, are left out and named.
- If the lockfile cannot be written there, `lock` exits 1 and names the build directory file that still holds the pins.
- The new file is untracked in the meta-avocado checkout. Commit it to share the pins.

## Notes

- `lock` uses an ephemeral run directory so it does not pollute `build/runs/` with a bogus entry that `triage` and `report` would surface.
- After locking, pass the pinned manifest (or lockfile) to `bakar build` to reproduce the exact source state:

```bash
bakar lock -f imx-6.12.49-2.2.0.xml -o pinned.xml
bakar build -f pinned.xml -m imx8mp-var-dart
```

## See also

- [diff.md](diff.md) - compare two manifest versions to see what changed
- [layers.md](layers.md) - inspect current layer SHAs before locking
