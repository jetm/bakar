# bakar hashserv

Manage the workspace-scoped `bitbake-hashserv` daemon that backs OEEquivHash sstate equivalence across builds.

## Why this exists

`BB_HASHSERVE = "auto"` (the default in `overlays/bakar-tuning-hashequiv.yml`) makes bitbake start a fresh hash-equivalence server per build, populate it from scratch, and tear it down at build end. Cross-build equivalence - the whole point of OEEquivHash - never accumulates. `bakar hashserv` runs one persistent daemon per workspace so the cache survives.

## Synopsis

```text
bakar hashserv start  [KAS_YAML]
bakar hashserv stop   [KAS_YAML]
bakar hashserv status [KAS_YAML]
```

Each verb accepts an optional positional `KAS_YAML` for BYO/bbsetup workspaces:
when given, the daemon is resolved next to that YAML (the same dispatch as
`bakar build my.yml`); omit it for an nxp/ti workspace auto-detected from the cwd.

## Verbs

| Verb | Description |
|------|-------------|
| `start` | Spawn the daemon if it is not already running. Idempotent: a second `start` does nothing when the PID is alive and the daemon is bound to the requested address. Exits 1 when the workspace's `bitbake-hashserv` binary is missing, the derived port is busy, the running daemon is bound to another address, a live daemon without a PID file cannot be adopted, or the startup TCP probe fails. |
| `stop` | Signal SIGTERM, wait up to 5 s for a graceful flush, then SIGKILL if still alive. Removes the PID and port state files. Also stops a daemon that has no PID file (found by its command line; only the current user's processes running the tool against this state key's database are considered). The SQLite hash database is preserved so the next `start` resumes the cache. |
| `status` | Print `running, pid=<N>, url=ws://localhost:<port>` or `not running`. Exits 0 either way. It reads the PID file, so a daemon without one is reported as `not running` (as the doctor does); `start` adopts it and `stop` stops it. |

The answers of `start`, `stop` and `status` (`started: <url>`, `stopped`, `not running`, `running, ...`) go to standard output. Failure messages, such as a missing binary, a busy derived port or a failed startup probe, go to standard error.

## State files

Daemon state lives under `<state_key>/.bakar/`, where the **state key** is the effective `SSTATE_DIR` (a live `SSTATE_DIR` env var, else `[build] sstate_dir` in config), falling back to `<bsp_root>` when no sstate dir is set:

| File | Contents |
|------|----------|
| `hashserv.pid` | PID of the live daemon process (removed on `stop`) |
| `hashserv.port` | TCP port the daemon is bound to (removed on `stop`) |
| `hashserv.db` | SQLite hash equivalence store (preserved across `stop`/`start`) |
| `hashserv.stderr` | Daemon stderr captured when startup fails (rewritten on each failed `ensure_running`) |

The port is derived from `sha256(realpath(state_key))[:8] % 16383 + 49152` so two daemons on the same machine never collide on the loopback listener. Same state key → same port forever.

Keying state to `SSTATE_DIR` means every workspace that shares one sstate cache shares **one** daemon and **one** equivalence DB: the cache and its hash index stay paired instead of being rebuilt per workspace. Workspaces with no shared sstate keep the old per-workspace daemon at `<bsp_root>/.bakar/`. The `bitbake-hashserv` binary is always sourced from the workspace (`<bsp_root>/sources/poky/bitbake/bin/bitbake-hashserv`), independent of where the state lives.

## Lifecycle

### Auto-start with `bakar build`

When `[build] hashserv = true` is set in `~/.config/bakar/config.toml`, every `bakar build` calls `hashserv.ensure_running(state_key, binary_root=bsp_root)` before launching kas-container:

1. If a live daemon already exists for this state key and its own `--bind` names the requested address (`[build] cluster_bind_host`, or `localhost` when unset), it is reused. A wildcard bind (`0.0.0.0`, `::`) names every address, and `localhost`, `127.0.0.1` and `::1` are treated as one; a daemon bound to anything but the literal requested address must also answer a TCP probe there. A daemon whose command line cannot be read is reused too. A daemon bound to another address is not used: it keeps running with its state files, a line naming its PID, both addresses and `bakar hashserv stop` is appended to `hashserv.stderr`, and the build proceeds without it. Run `bakar hashserv stop` and start again.
2. Otherwise, a bind test of the derived port runs on every address the daemon will bind. A held port ends the start with no daemon spawned (see "When the daemon will not start"). When the port is free, `<bsp_root>/sources/poky/bitbake/bin/bitbake-hashserv` is spawned with `--bind ws://<cluster_bind_host or localhost>:<port>` and `--database <state_key>/.bakar/hashserv.db`, detached from the bakar process group via `start_new_session=True`.
3. A 2 s TCP probe gates the return: until `socket.create_connection` succeeds, the daemon is not considered ready. If the probe times out the spawned process is SIGTERMed, its stderr is captured to `hashserv.stderr`, and the build falls through to `BB_HASHSERVE=auto` (the legacy transient behaviour).

The daemon persists across `bakar` exits. A subsequent build, doctor invocation, or `hashserv status` finds it alive and reuses it. Implicit shutdown does **not** happen on bakar exit - that is the whole point: the cache must survive between runs.

### Explicit stop

`bakar hashserv stop` always stops the daemon for the current state key. `bakar clean --all` stops it *before* removing workspace directories **only when the daemon is workspace-local** (the no-shared-sstate fallback). When the daemon is keyed to a shared `SSTATE_DIR`, `clean --all` leaves it running: its DB lives outside the build dir and sibling workspaces depend on it, so wiping one workspace must not stop the shared daemon.

## Anonymous client rights

A daemon bound to `localhost` keeps BitBake's default rights for anonymous
clients, which include database administration. A daemon that bakar spawns on
any other address (`[build] cluster_bind_host`) lets anonymous clients read and
report only: bakar starts it with `HASHSERVER_ANON_PERMS=@read,@report`.

Export `HASHSERVER_ANON_PERMS` to choose other rights; your value wins. The
rights are fixed when the daemon starts, so run `bakar hashserv stop` to apply a
change to a running one.

BitBake older than 2.8 has no such rights. It ignores the variable, so every
client that can reach the daemon keeps full access.

`--detach` forwards an exported `HASHSERVER_ANON_PERMS` to the detached build.
`--on` does not send your local value. It forwards the one set in the remote
host's ssh session into the unit there, so a `~/.bashrc` that returns early for
non-interactive shells hides it. You can instead start the daemon on that host
with the variable set: `bakar hashserv stop`, then `bakar hashserv start` in the
synced workspace.

## Container build wiring

In container mode (the default - no `--host` flag), the in-container bitbake cannot reach `ws://localhost:<port>` on the host because Docker's bridge network isolates the container's loopback. Two pieces of plumbing make it work:

1. **Env rewrite.** `_build_env` rewrites the URL from `ws://localhost:<port>` to `ws://host.docker.internal:<port>` before it lands in the container env.
2. **`--add-host`.** The kas-container invocation gets `--runtime-args "-v <ccache>:/work/ccache:rw --add-host=host.docker.internal:host-gateway"` so Docker plants a `host.docker.internal` entry in the container's `/etc/hosts` that resolves to the host bridge gateway.

`--add-host=...:host-gateway` requires Docker 20.10 or newer. `bakar doctor` warns when the daemon is older.

In host mode (`bakar --host build`), the rewrite is skipped - `BB_HASHSERVE` stays at `ws://localhost:<port>` because bitbake runs directly on the host and reaches the daemon on the loopback interface without translation.

## Overlay loading - automatic when `[build] hashserv = true`

When `cfg.use_hashequiv` is True, `bakar build` auto-appends the `bakar-tuning-hashequiv.yml` overlay to the build's overlay list, so a single config flip is enough to wire the full chain:

1. `[build] hashserv = true` in `~/.config/bakar/config.toml`.
2. (Nothing else.) `bakar build` now both starts the persistent daemon AND loads the overlay that switches `BB_SIGNATURE_HANDLER` to `OEEquivHash`.

Mechanically: `commands/build.py` calls `_hashequiv_extra_overlays(cfg)` (defined in `commands/_helpers.py`) at both dispatch sites (manifest-driven and bbsetup paths). The helper returns the hashequiv overlay path when the config is true and the file exists, else `[]`. The result is appended to whatever `extra_overlays` the user passed via the colon-joined kas YAML argument.

Users who pass the overlay explicitly (e.g. `bakar build my.yml:bakar-tuning-hashequiv.yml`) are deduplicated via `Path.resolve()` comparison - the overlay is loaded exactly once even when both sources name it.

Without `hashserv = true`, no auto-append happens and `BB_SIGNATURE_HANDLER` stays at the default `OEBasicHash`. The daemon would not be started either, so this is a consistent off-by-default behavior.

## doctor integration

`bakar doctor` runs `check_hashserv(cfg)`:

| Condition | Result |
|-----------|--------|
| `[build] hashserv = false` (or unset) | SKIP (INFO) |
| Daemon configured, PID alive, TCP probe succeeds | PASS (WARN) |
| Daemon configured, PID dead or PID file absent, `bitbake-hashserv` present | PASS (INFO) with the note "daemon not running; bakar build will auto-start it" |
| Daemon configured, PID dead or PID file absent, `bitbake-hashserv` not synced | FAIL (WARN) → sync the workspace, then `bakar hashserv start` |
| Daemon configured, PID alive, TCP probe fails | FAIL (WARN) → `bakar hashserv stop && bakar hashserv start` |

The TCP probe (1 s timeout, against the derived port) catches a wedged daemon that the PID-check alone would falsely pass. The check tolerates concurrent state-file deletion: if `hashserv stop` removes the PID/port files between the PID check and the file read, the check degrades to FAIL rather than propagating `FileNotFoundError`.

The check is in `SHARED_CHECKS` and excluded from `_DOCKER_CHECKS` - the daemon runs on the host in both container and host build mode, so the check runs in both.

## Cluster hash server and the store

The cluster's central hash server accepts reports from every builder; it is not
read-only. It must stay in step with the store that holds the objects: an
equivalence reported by one host can name an object that only that host holds
until its push reaches the store. The cost is a sstate miss and a rebuild, not a
failure. See
[shared-cache-hub-push](capabilities/shared-cache-hub-push.md) for how finished
downloads reach the store.

## Configuration

```toml
[build]
hashserv = true   # default: false
```

Set via `bakar settings set build.hashserv true` or by hand-editing `~/.config/bakar/config.toml`. See [settings.md](settings.md) and [configuration.md](configuration.md).

## Examples

```bash
# Opt in once
bakar settings set build.hashserv true

# First build - daemon spawns and the hashequiv overlay auto-loads
bakar build -f imx-6.12.49-2.2.0.xml

# Inspect the running daemon
bakar hashserv status
# -> running, pid=482917, url=ws://localhost:51847

# Subsequent builds reuse the same daemon - cache content accumulates
bakar build -f imx-6.12.49-2.2.0.xml

# Stop the daemon explicitly (e.g. before swapping the workspace's bitbake version)
bakar hashserv stop

# Stop and wipe everything including the cache
bakar clean --all
```

## Protocol compatibility

The daemon launched at `<bsp_root>/sources/poky/bitbake/bin/bitbake-hashserv` is the same bitbake the build will use, so client and server speak the same protocol version always. No PATH fallback to a system `bitbake-hashserv` exists - a system binary may speak a different protocol and would silently mismatch.

This implies one workspace pins one bitbake version. If you point the same `<bsp_root>` at a different upstream (e.g. kirkstone → scarthgap), stop the daemon first; the next build will spawn the new bitbake's hashserv against the same SQLite database, which the daemon migrates automatically.

When the daemon is keyed to a shared `SSTATE_DIR`, the first workspace to build starts it and later workspaces reuse it. This assumes the workspaces sharing one sstate cache run compatible bitbake versions - which they must already, since sstate hash equivalence is only valid across matching signatures. If you deliberately share `SSTATE_DIR` across incompatible bitbake versions (not recommended), `bakar hashserv stop` against any of those workspaces before the first build of the divergent one, so the next build respawns the daemon on the new bitbake.

## Network state directories: refuse, no fallback

`ensure_running` checks the daemon's state directory (`<state_key>/.bakar`,
the effective `SSTATE_DIR`, or `<bsp_root>` when no sstate dir is configured)
*before* creating anything - PID file, port file, SQLite DB, or process. When
that state directory resolves to NFS, or to a filesystem bakar cannot
determine (an unresolvable mount, or a path bakar cannot stat), `ensure_running`
raises `NetworkStateDirError` instead of returning `None`.

This is deliberate and is **not** the same as the silent-fallback cases in the
next section. Every other failure in "When the daemon will not start" lets the
build proceed with `BB_HASHSERVE=auto` - bitbake's own transient server. This
one does not: there is **no fallback to bitbake's auto server** here, because
that auto server would write its SQLite hash-equivalence database into the
same network-backed `SSTATE_DIR` this check exists to keep off of. Before this
refusal existed, that silent fallback is exactly what happened - a 2026-09-25
incident where a build with hashserv enabled and no central endpoint
configured fell through to `BB_HASHSERVE=auto`, and the auto server's database
landed on NFS anyway, with nothing surfacing the misconfiguration.

`bakar hashserv start` catches `NetworkStateDirError`, prints the refusal
message in red, and exits 1. No PID file, port file, or daemon process is left
behind. The message names the resolved state directory, the filesystem it
landed on (`nfs`, or "an undetermined filesystem"), and the fix:

- Point `[build] bb_hashserve` at a central hash-equivalence server
  (`bakar settings set build.bb_hashserve <host:port>`) - the per-workspace
  daemon is never started when a central endpoint is configured, so its state
  directory is never touched.
- Or set `[build] sstate_dir` to a path on local disk.

`bakar build` hits the same check through `daemon_state_refusal(cfg)` before
launching kas-container, and fails the build with the same message rather than
silently falling through to `auto`.

## When the daemon will not start

`ensure_running` returns `None` (no error) and the build falls through to `BB_HASHSERVE=auto` in the cases below. When the workspace's `bitbake-hashserv` binary is present and you have not exported `BB_HASHSERVE`, `bakar build` says so with a warning: `persistent hashserv is not serving this build, which uses BitBake's own per-build server; see <state_key>/.bakar/hashserv.stderr`.

- The workspace bitbake-hashserv binary is missing (sources not yet synced).
- The SQLite database under `<state_key>/.bakar/hashserv.db` cannot be written (read-only filesystem, exhausted quota).
- The derived port is held by one of three things: a listener, an established client connection, or a client connection closed within the last 60 seconds. The start is refused before the daemon is spawned and the reason is written to `hashserv.stderr`. The derived range 49152-65534 overlaps the kernel's default ephemeral range 32768-60999 for about 72% of derived ports, so an outgoing connection of another process can hold the port.
- A live daemon of this state key whose PID file is gone. `start` looks for it before the binary lookup, so this works even when the workspace binary is absent:
  - It is adopted when it answers on the port its command line names; its PID and port are recorded again and `start` succeeds.
  - It is waited for while it is still starting, up to the 2 s probe deadline.
  - It is refused when it never answers, its database file was deleted, or it listens on another address than the one requested. The process id and the stop hint are written to `hashserv.stderr`: `bitbake-hashserv pid <pid> already serves <db> but cannot be adopted (<reason>); run 'bakar hashserv stop'`. Run `bakar hashserv stop` and start again.
  - Only processes of the current user that run the tool against the state key's database are considered. On a host that hides the user's own process command lines, the start degrades to the previous refusal: the daemon holds the derived port and the start is refused as a busy port.
- The 2 s startup TCP probe times out (the daemon spawned but never opened its socket).
- The recorded daemon is alive but bound to another address than the one requested (see "Auto-start with `bakar build`").

Except for a missing binary, the reason or the daemon's own stderr is in `<state_key>/.bakar/hashserv.stderr`.

## Exit codes

| Code | Meaning |
|------|---------|
| 0 | `start` succeeded, `stop` ran, or `status` reported (regardless of running state) |
| 1 | `start` failed (binary missing, derived port busy, a running daemon bound to another address, a live daemon that cannot be adopted, or startup probe failed) |

## See also

- [build.md](build.md) - daemon auto-start happens here when configured
- [clean.md](clean.md) - `--all` stops the daemon before the wipe
- [doctor.md](doctor.md) - `check_hashserv` PID + TCP probe details
- [configuration.md](configuration.md) - `[build] hashserv` config key and resolution order
- [settings.md](settings.md) - `bakar settings set build.hashserv true` CRUD path
