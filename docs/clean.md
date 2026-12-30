# bakar clean

Remove the BSP-specific `build/` directory to force a from-scratch build.

## Synopsis

```text
bakar clean [KAS_YAML] [OPTIONS]
```

## Arguments

| Argument | Description |
|----------|-------------|
| `KAS_YAML` | Optional BYO/meta-avocado kas YAML. When given, cleans that build dir (`workspace/build-<yaml-stem>/build`), mirroring `bakar build my.yml`, instead of an nxp/ti BSP dir. Mutually exclusive with `--bsp`/`--manifest`. |

## Options

| Flag | Description |
|------|-------------|
| `--all` | Also remove the generated kas YAML (kas-nxp.yml / kas-ti.yml) |
| `--bsp` | BSP family to clean: `nxp` or `ti`. Auto-detected from cwd when omitted |
| `--manifest`, `-f` | Manifest filename (back-compat alias for `--bsp`) |
| `--workspace`, `-w` | Workspace root override |

## Examples

```bash
# Clean NXP build directory (auto-detected from cwd)
bakar clean

# Clean explicitly specifying BSP family
bakar clean --bsp nxp
bakar clean --bsp ti

# Clean build/ and the generated kas YAML
bakar clean --bsp nxp --all

# Clean from outside the workspace
bakar clean --bsp nxp --workspace ~/bsp/my-workspace

# BYO/meta-avocado: clean workspace/build-<stem>/build for a kas YAML
bakar clean meta-avocado/kas/machine/qemuarm64.yml
```

## Notes

- `clean` removes `<bsp_root>/build/` which contains `tmp/`, `sstate-cache/`, `conf/`, and `runs/`. It does not remove `sources/` (synced layers).
- `clean` refuses with exit 2 and removes nothing when `SSTATE_DIR` or `DL_DIR` is the directory to remove or lies inside it, by its written or its resolved path, or when the path cannot be resolved, is relative or holds a `${...}` variable. A non-empty environment variable wins over the bakar configuration. A value set only in a kas file or in `local.conf` is not seen, and the BitBake defaults used when nothing is set are removed with `build/`. Move the cache directory out and point the setting at its new place.
- When `build/` is a symbolic link, `clean` removes only the link, also when it dangles. The target and its files stay, and the message names it: `removed the link <path>; its target <target> was not touched`.
- When something under `build/` cannot be deleted, `clean` prints `could not fully remove <target>: <path>: <error>` (plus `(+N more undeletable entries)` when several are left), exits 1, and does not go on to remove the generated kas YAML. It prints `removed <target>` and exits 0 only when nothing was left behind, so a rerun after fixing the cause (permissions, a busy mount) exits 0 once the tree is restored or swept. A failed delete renames the tree back to its original name, so the rerun retries it and exits 1 again until the cause is fixed. `bakar build --clean` stops on the same failure instead of building on a half-deleted tree.
- Before removing anything, `clean` checks who holds the build lock. It refuses with exit 1 when a peer node owns the build marker (the message names the host, the marker and the manual clear: delete the marker and the `bitbake.lock` beside it by hand once no build runs on any node) or when a live build on this node can be attributed (the message names its pid; run `bakar stop` first). A live launch record under any `runs/<run-id>/` directory counts as a holder even when the lock file is absent; every run directory is scanned, newest first, with no fixed window. A container build counts too, and when the container runtime query fails the record still counts as live, so the refusal names the runtime and says to start it or run `bakar stop`. An empty lock names a holder only when its marker names this host, the newest run other than the current one is under 300 seconds old and its pid is alive. When the lock cannot be attributed to a host, `clean` re-reads the marker once, then prints `cannot attribute the build lock (marker ...)` and proceeds, because `clean` is the recovery path from an unreadable lock; non-UTF-8 or out-of-range lock content counts as unreadable. The build directory, with its TMPDIR inside it, is renamed to a sibling `.bakar-trash-<pid>-<name>` directory before it is deleted, so a build that starts during the delete is unaffected. If the delete leaves residue or is interrupted with Ctrl-C, the tree is renamed back; if the original name has been taken meanwhile, the trash stays and its path is printed. A `.bakar-trash-*` sibling whose pid is dead is swept at the start of `clean`, `build --clean`, `sync --clean` and `clean-cache --full`. There is no force flag: the refusal stands until the peer build finishes or you clear the marker yourself.
- A running capture (the kas command behind `getvar`, `inspect`, `graph` and similar queries), `bakar prefetch` or `bakar shell -c` also counts as a holder, even before BitBake's lock exists. These write no launch record, so each keeps a locked file under `<build_dir>/.bakar-holders/` while it runs. `clean` then exits 1 as for a live build and names the pid of the `bakar` process. Wait for that command to finish, or interrupt it, and run `clean` again; deleting the marker does not lift the refusal. A file left by a dead process is not locked and blocks nothing. An interactive `bakar shell` holds nothing.
- With `--all`, the generated `kas-<bsp>.yml` is also removed. The next `bakar build` will regenerate it from the manifest.
- BSP family is auto-detected from cwd by looking for `nxp/` or `ti/` subdirectories.
- `--all` stops the persistent hashserv daemon before the wipe **only when the daemon is keyed to this workspace** (`hashserv_state_key == bsp_root`, the no-shared-sstate fallback), so it gets the SIGTERM grace it needs to flush SQLite cleanly and its `<bsp_root>/.bakar/hashserv.db` is wiped with the rest of the workspace. When the daemon is keyed to a shared `SSTATE_DIR`, its database lives outside this build dir and sibling workspaces depend on it, so `--all` leaves it running and the wipe does not touch it. Use `bakar hashserv stop` to stop the daemon without dropping its database.

## Difference from `build --clean`

`bakar clean` removes the build directory and stops there. `bakar build --clean` removes it and then builds from scratch.

Both use the same removal, so the lock refusal (exit 1), the `SSTATE_DIR` and `DL_DIR` refusal (exit 2) and the link handling above apply to both. They differ in the rest:

- `build --clean` also runs pre-flight checks before the removal, and a blocking one stops it with exit 2 and nothing removed. `clean` runs no pre-flight checks.
- `--all` belongs to `clean` only. `build --clean` removes no kas YAML as part of the clean and does not stop hashserv.
- In a bitbake-setup workspace, `build --clean` removes only the TMPDIR.

See [build.md](build.md) for the full `--clean` behavior.

## See also

- [build.md](build.md) - `--clean` flag runs clean as part of the build pipeline
- [hashserv.md](hashserv.md) - what `--all` stops and the cache-wipe trade-off
