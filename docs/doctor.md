# bakar doctor

Run every diagnostic check and report PASS/WARN/BLOCK status. Exits non-zero when any BLOCK-severity check fails.

`--on` is refused: doctor checks and repairs the machine it runs on, and its exit status 2 already means a blocking check. It prints `doctor stays local: ...` and exits 2. See [remote-queries.md](remote-queries.md).

## Synopsis

```text
bakar doctor [KAS_YAML] [OPTIONS]
```

## Options

| Flag | Short | Description |
|------|-------|-------------|
| `--manifest` | `-f` | Manifest filename for BSP family dispatch |
| `--workspace` | `-w` | Workspace root override |
| `--json` | `-j` | Output results as JSON instead of the formatted table |
| `--post-build` | | Also run checks that inspect a finished build's native tree (off by default) |

## Examples

```bash
# Run all checks (auto-detect workspace from cwd)
bakar doctor

# Run checks for a specific BSP
bakar doctor -f imx-6.12.49-2.2.0.xml
bakar doctor my-project.yml

# After a build: also scan the native work tree for glibc leaks
bakar doctor --post-build
```

Check messages and fix hints are plain text, so `bakar doctor --json` and `diagnosis.txt` carry literal text such as `[build]`; markup is escaped only when the table is printed.

Checks cover:

- **NFS cache-mount readiness** (`cache-mounts`, runs in every mode - see [NFS cache-mount readiness](#nfs-cache-mount-readiness) below)
- Container runtime (Docker daemon version >= 20.10, storage driver, kas-container image present)
- Host tools (`repo`, `kas-container`, `git`, global git identity)
- Disk space (free space on the workspace, sstate and downloads filesystems, where a non-empty `SSTATE_DIR` or `DL_DIR` wins over the configuration, as in the build; for Qualcomm, `qcom/` is measured in place of the workspace once it exists; ccache fill ratio)
- CPU threads (resolved `NPROC` and the bitbake settings it drives: task threads, parse threads, `make -j`; flags `local.conf` assignments that override the NPROC-derived values)
- Workspace filesystem (a workspace on an NFS mount, nfs or nfs4, is a blocking failure whatever the `TMPDIR` is: building through NFS is not supported, and the fix is to move the workspace to a node-local ext4, btrfs or xfs path. Shared sstate, downloads and ccache directories on NFS remain supported. A resolved `TMPDIR` on NFS also blocks; vfat/exfat/ntfs/9p workspaces warn, since sstate hardlinks need a local fs; when the filesystem of the workspace, build directory or TMPDIR cannot be determined - no mount entry covers it, only an autofs entry does, or the lookup times out - the check reports a `WARN` saying so, never a pass)
- NFS delegations on the build device (warns when this host exports the build tree and a peer holds delegations on it: every conflicting local open must recall one, blocking in the kernel's `__break_lease` for up to `/proc/sys/fs/lease-break-time` seconds each, which makes a local build look hung - ~0% CPU cooker, no parser children, no progress)
- Kernel sysctls (`fs.inotify.max_user_instances`, `fs.inotify.max_user_watches`)
- Unprivileged user namespaces (`userns`, `WARN`, never blocks): BitBake cuts a task off the network inside one. It warns on `kernel.apparmor_restrict_unprivileged_userns=1` (tasks can fail unless an AppArmor profile allows user namespaces), and on `kernel.unprivileged_userns_clone=0` or `user.max_user_namespaces=0` (a task can keep network access, and BitBake does not say so). A sysctl the kernel does not have counts as unrestricted
- Kas YAML syntax (`kas dump` parse check)
- Layer history (`layer-history`): `WARN`, never a block, when the meta-avocado checkout holding the kas file, or the clone behind a linked worktree of it, is shallow. The layer then numbers every local build 0, so a newer package can sort below an older one. Fix it with `git -C <checkout> fetch --unshallow`, while no build runs from that clone. Skipped for any other tree and when git gives no answer.
- BSP-specific checks, among them `manifest` for NXP and Qualcomm: the requested manifest, branch and [repo URL](sync.md#repo-url-changes) and the on-disk checkouts against `.repo/` (for Qualcomm, included manifests are not read). A difference is reported and does not block. A manifest that is present in a synced tree but cannot be read is a `BLOCK`, which stops `sync` and `build` before they change anything: the `fix` line gives the way out for its state. An edited or deleted file is restored with `git -C <root>/.repo/manifests checkout HEAD -- <manifest>`; an untracked one has to be fixed or moved elsewhere; when the committed manifest itself is broken, `repo init -b <branch> -m <manifest>` in `<root>` (the `nxp/` or `qcom/` directory) fetches a fixed one. It does not block when the sync will switch the repo URL or branch and the manifest file is unchanged in the checkout, or for a build from your own kas YAML, which does not read the manifest. Under `build --skip-sync` an NXP manifest build also blocks on a missing manifest, and on an unreadable one even when the branch or URL differs, since no sync will fetch another one: run `bakar sync` or drop `--skip-sync`. A Qualcomm `--skip-sync` build does not read the manifest and is not blocked. The block comes before `--clean` removes anything. The check also blocks when it crashes or times out
- PSI pressure support (kernel feature check, threshold calibration)
- Persistent hashserv daemon (when `[build] hashserv = true` - PID + TCP probe; see [hashserv.md](hashserv.md))
- Distributed compile (`sccache-dist`, when `[build] sccache_dist = true`): `BLOCK` unless the `sccache` binary is on `PATH`, the scheduler accepts a connection and the client does not report `Disabled`. `BLOCK` too when `sccache --dist-status` cannot load its config file or start its server; the message then leaves the error out, since it can quote a password or token, and names the command that shows it. Any other non-zero exit is a `WARN`, because this asks the server on sccache's default port and the build uses its own socket
- Per-workspace daemon state (`daemon-state` - see [Per-workspace daemon state](#per-workspace-daemon-state) below)
- sstate hash leak (host-specific variables that corrupt sstate task signatures)
- Native rebuild forecast (`native-rebuild-forecast` - see [Native rebuild forecast](#native-rebuild-forecast) below)
- Uninative wiring (when `[build] uninative = true` - the host tarball's fragment, its glibc ceiling, its payload integrity, its `DL_DIR` cache state, and its consistency across a cluster)
- Cluster shared-mount options (`shared-mounts`, cluster mode only - see [Cluster shared-mount options](#cluster-shared-mount-options) below)

## Stale bitbake locks

`bitbake-locks` removes stale `bitbake.lock` and socket files, but only after
checking who owns them. It blocks when a local build holds the lock, when a
peer node holds it, or when ownership on a shared filesystem cannot be
confirmed. A peer-held result ends its message with `(marker <path>)`, and a peer-held or
unattributable result names the lock marker file in its fix hint. When no build runs on any node, delete that marker and the
`bitbake.lock` beside it by hand, then re-run `bakar doctor`.

## Dry run

`bakar build --dry-run` runs the pre-flight checks without changing anything. It leaves `dl-mirror-links` out, whose only work is to create links; `bakar doctor` and every real build run it. The other checks still block a dry run, with these differences:

- `shared-mounts` writes no probe file, so write access and clock skew are not tested (the message says so); existence and the mount type are.
- `bitbake-locks` removes no stale lock or socket. It still blocks on a lock a build holds.
- `uninative-dldir-links` deletes no cache entry and `uninative-cluster-ceiling` publishes no record.
- `kas-yaml-syntax` skips the kas steps that clone and check out repositories, so includes from other repositories are not read. A kas file that is checked through the meta-avocado wrapper is not validated at all in a dry run and shows as SKIP.

## When a check blocks a build

A build the doctor step refuses records the failed blocking checks, as `<check>: <message>` joined by a semicolon and a space, in `failure.error` of `bakar status --json` and `fail_reason` of `bakar triage --json`, within 200 characters. Several failing checks share that bound, and a shortened entry ends with `...`. The event's reason stays `blocking failure`; the cause is in its `error`, which is what `failure.error` and `fail_reason` show. The complete report is `diagnosis.txt` in the run directory, and `bakar doctor` prints every check in full.

## NFS cache-mount readiness

`cache-mounts` is the first check in every doctor run, in every mode - it is
never filtered by cluster mode or host/container mode, because a wedged NFS
cache breaks a single-node build exactly as it breaks a cluster one. It probes
every effective cache directory (`sstate_dir`, `dl_dir`, and the ccache
directory when ccache is enabled) with a bounded `stat`-style probe, capped at
20 seconds per directory. The probe deliberately touches each directory rather
than trusting `/proc/mounts` alone, because that is what triggers an idle
autofs automount before any other check tries to read the same share.

Each probed directory is classified against `/proc/mounts` and `/etc/fstab`:

- **PASS** - the probe succeeded and the directory resolves to whatever
  filesystem it is expected to be.
- **BLOCK** - the directory did not answer within the 20-second deadline
  (unresponsive share), the probe errored, or `/etc/fstab` declares the
  directory as an NFS mount but it currently resolves to a local filesystem.

A blocking result names each unusable directory, the NFS server it is
declared against (read from `/etc/fstab` first, falling back to the live
`/proc/mounts` source), and the reason, with a fix hint to check the NFS
server and this node's link.

When `cache-mounts` is blocking, every other check that reads a cache
directory - `cache-dirs`, `disk-free`, `ccache-health`, `hashserv`,
`daemon-state`, `shared-mounts`, `native-rebuild-forecast`,
`uninative-dldir-links`, `uninative-mirror-hit`, and
`uninative-cluster-ceiling` - is skipped rather
than run, and reports which unusable directory caused the skip. This keeps a
dead NFS share from also hanging every check that would otherwise try to read
it.

## Per-workspace daemon state

`daemon-state` blocks when the per-workspace hashserv or prserv daemon would
have to write its SQLite state to a network filesystem - that is, hashserv or
prserv is running locally to this workspace rather than pointed at a central
endpoint. The fix is to set `[build] bb_hashserve` / `prserv_host` to a
central tier, or to point the cache directory holding that state at local
disk. The check is skipped when neither per-workspace daemon is actually in
use (a central endpoint is configured for both, or both are off).

## Per-check deadline

Every pre-flight check in a `bakar doctor` run gets its own thread and a
180-second deadline. A check that reads a wedged filesystem and does not
finish in time is reported as a FAIL under its own registered name and
severity, naming the deadline, instead of hanging the whole doctor run. This
deadline does not apply to post-build checks (`--post-build`), which read a
finished build's native tree and can legitimately take longer.

`bakar build`'s doctor step (not the standalone `bakar doctor` command) also
writes a `check_start`/`check_end` event pair per check to the run's
`events.jsonl`, in run order, so a hung or slow check is visible in the event
log even when the doctor report itself is hidden.

## Cluster shared-mount options

The cluster-mode `shared-mounts` check (`check_shared_cache_mounts`) verifies
that the shared sstate, downloads, and (when enabled) ccache directories are
NFS mounts, and checks the mount options each is using. `softerr` and `hard`
are both treated as healthy, but for different reasons. `hard` retries
indefinitely. `softerr` does not - it gives up after the same bounded
`retrans` retransmission count as plain `soft` - but it returns `ETIMEDOUT`
to the application instead of plain `soft`'s `EIO`, so a `softerr` timeout is
distinguishable from a failing disk while a plain `soft` one is not. The
check warns only on plain `soft`, because its `EIO` on timeout is
indistinguishable from a failing disk, and recommends switching to
`softerr` or `hard` - either is an acceptable end state, since both give the
caller a diagnosable failure signal instead of `soft`'s ambiguous one.

## sstate hash-leak check

The `sstate-hash-leak` check scans `<build dir>/conf/local.conf` (`build/`, or
`build-<distro>/` for Qualcomm; plus sibling
conf-includes and active overlays) for assignments of host-specific variables
that leak into bitbake task signatures and break sstate reuse across builds and
hosts.

Variables scanned:

| Variable | Why it leaks |
|----------|--------------|
| `DATETIME` | changes on every build |
| `BUILD_REPRODUCIBLE_BINARIES` | host-dependent reproducibility flag |
| `PWD` | absolute build path varies per checkout |
| `USER` | varies per developer |
| `HOME` | varies per developer |
| `HOSTNAME` | varies per machine |

Severity is **WARN**, never BLOCK. It scans config text, not real signatures,
so it advises rather than stopping a build. The check reads host-side files, so
it runs in host mode too. It is skipped (no finding) when
that `local.conf` does not exist yet (pre-sync).

For each variable assigned without a matching `[vardepsexclude]` annotation, the
finding's fix hint contains the exact remediation line:

```text
DATETIME[vardepsexclude] += "DATETIME"
```

Add that annotation in `local.conf` (or an overlay) so the variable does not
corrupt sstate hashes.

## Native rebuild forecast

`native-rebuild-forecast` tells you before a build whether the native and cross
recipes are likely to rebuild, by comparing the layer revisions in the
workspace with the revision sets earlier builds recorded.

| Check | Severity | Asserts | Fix hint |
|-------|----------|---------|----------|
| `native-rebuild-forecast` | WARN | A build recorded for this release used this exact revision set | Run `bakar insights --natives` after the build to see which natives rebuilt and why |

The severity is **WARN**, never BLOCK, and it drops to INFO when only ordinary
layer repositories differ and nothing is dirty. Outcomes:

| Outcome | Status / severity |
|---------|-------------------|
| The current revision set matches a recorded one exactly | PASS / INFO |
| A core repository (`bitbake`, `openembedded-core`, `poky`) differs, or any current repository has uncommitted changes | FAIL / WARN |
| Only ordinary layer repositories differ | FAIL / INFO |
| No sstate directory is configured, or no build has been recorded for this release yet | SKIP / INFO |

A failing message names the nearest recorded build and how far each differing
repository is from it:

```text
no recorded build matches this revision set; nearest is run 20260901-101500-3187 on node-a (2026-09-01); differing: bitbake (3 ahead / 0 behind); expect a wide native rebuild
```

A core-repository difference adds `expect a wide native rebuild`, because a
change in bitbake or oe-core moves the signature of most native recipes. A
dirty repository is listed as `dirty, not forecastable` since its working tree
has no revision to compare. A repository that cannot be read, and a record file
that cannot be parsed, are named in the message rather than ignored.

The records are written by `bakar build` and `bakar bitbake` after each run
that reached bitbake, one file per distinct revision set under
`<sstate_dir>/.bakar/native-provenance/<release>/` (see
[build.md](build.md#native-signature-capture)). The check runs no bitbake, kas
or `git fetch`, only bounded local git probes, and never blocks a build.

The forecast covers repository revisions and nothing else. Changes to overlays,
`local.conf` or other configuration also move native signatures and are not
forecast, which is why even the PASS message ends with `configuration changes
are not forecast`.

## Cache-sharing checks

Six checks cover the live push of finished downloads from builders to the
store host and the mounted downloads directories (see
[the capability note](capabilities/shared-cache-hub-push.md)).

| Check | Severity | Asserts | Fix hint |
|-------|----------|---------|----------|
| `cache-push-service` | WARN | On a host with `cache_push_target` set, the user unit `bakar-cache-push.service` is active and its oldest queued entry is under 60 minutes old | `systemctl --user enable --now bakar-cache-push.service` |
| `sstate-mirror-shared-mount` | BLOCK | The effective `SSTATE_MIRRORS` names no http(s) mirror while the sstate directory is on NFS | Use a `file://` mirror, or move the sstate directory off NFS |
| `store-stale-tarballs` | WARN | On a host with `cache_push_target` unset, no `git2_*.tar.gz.tmp` file in the top level of the downloads directory is older than one hour | Remove the named temp files |
| `dl-mirror-paths-ready` | WARN | On a host-mode build with `dl_mirror_paths` set, every listed directory exists and answers a bounded `stat -f` (it does not prove a share is mounted on it) | See [the dl-mirror feature](features/dl-mirror.md) |
| `dl-dir-size` | WARN | On a host with `cache_push_target` set, the regular files in the downloads directory total 60 GB or less | `bakar cache prune-downloads` |
| `dl-mirror-links` | WARN | On a host-mode build with `dl_mirror_paths` set, every file in a ready mirror directory that is not yet in the downloads directory is linked there. This check creates symbolic links in the downloads directory, never replaces an existing entry and creates no stamp, and runs in `bakar doctor` and every build pre-flight. It is the only part of `bakar doctor`, besides the uninative cache repair, that writes into a cache directory. Git and gitsm mirror tarballs, and files with no `.done` stamp beside them in the mirror, are never linked. The row warns when every mirror directory it listed lists no files, and names an empty directory in the message of any other outcome. That warning clears when the directory gains files or is removed from `dl_mirror_paths`. | Mount the share or remove the directory from `dl_mirror_paths`; `bakar cache link-mirror` shows the report |

Outcomes:

| Check | Outcome | Status / severity |
|-------|---------|-------------------|
| `cache-push-service` | `cache_push_target` unset (store host) | SKIP / INFO |
| `cache-push-service` | Unit not active | FAIL / WARN |
| `cache-push-service` | Oldest queued entry older than 60 minutes | FAIL / WARN |
| `cache-push-service` | Oldest queued entry older than 15 minutes | FAIL / INFO |
| `cache-push-service` | Unit active, queue empty or younger than 15 minutes | PASS / INFO |
| `sstate-mirror-shared-mount` | http(s) mirror and sstate directory on NFS | FAIL / BLOCK |
| `sstate-mirror-shared-mount` | http(s) mirror and the sstate directory's filesystem undetermined | FAIL / WARN |
| `sstate-mirror-shared-mount` | No http(s) mirror, or a local sstate directory | PASS / INFO |
| `store-stale-tarballs` | One or more stale temp tarballs (count and up to 10 names) | FAIL / WARN |
| `store-stale-tarballs` | None, or `cache_push_target` set (pusher host) | PASS or SKIP / INFO |
| `dl-mirror-paths-ready` | Every directory in `dl_mirror_paths` is ready | PASS / INFO |
| `dl-mirror-paths-ready` | One or more directories not ready (each named with its state) | FAIL / WARN |
| `dl-mirror-paths-ready` | `dl_mirror_paths` unset, or a container build | SKIP / INFO |
| `dl-dir-size` | Downloads directory over 60 GB | FAIL / WARN |
| `dl-dir-size` | Downloads directory at or under 60 GB | PASS / INFO |
| `dl-dir-size` | Not measured (walk exceeded 5 s, or directory unreadable), or `cache_push_target` unset (store host) | SKIP / INFO |
| `dl-mirror-links` | Linked one or more files from the mirror (count and up to 10 names) | PASS / INFO |
| `dl-mirror-links` | Nothing to link, and a mirror directory holds files | PASS / INFO |
| `dl-mirror-links` | Every mirror directory it listed lists no regular files (the message names each directory; a share that is not mounted lists this way) | FAIL / WARN |
| `dl-mirror-links` | One or more links could not be created | FAIL / WARN |
| `dl-mirror-links` | `dl_mirror_paths` unset, downloads directory unset, or a container build | SKIP / INFO |
| `dl-mirror-links` | No mirror directory is ready (names `dl-mirror-paths-ready`), no ready directory could be listed, or the downloads directory cannot be read | SKIP / INFO |
| `dl-mirror-links` | A mirror directory's listing took longer than 10 seconds: the directory is named in the message, nothing is linked from it, and the others are still linked | PASS / INFO, or FAIL / WARN instead when every directory that was listed is empty |

Only the http-over-NFS `sstate-mirror-shared-mount` outcome can stop a build: a
mirror fetch into a shared sstate directory takes a lock inside it. An inactive
or lagging pusher is advisory because builds keep passing; the cost is that
other hosts fetch from upstream instead of the store.

## Mirror reachability checks

Two checks probe the mirrors a host is configured to fetch from. Each sends one
HTTP request with a 3 second timeout, and neither can stop a build.

| Check | Severity | Asserts | Fix hint |
|-------|----------|---------|----------|
| `sstate-mirror-reachable` | WARN | The URL in `sstate_mirror_url` answers an HTTP request | [What your host needs](features/sstate-mirror.md#what-your-host-needs) |
| `dl-mirror-reachable` | WARN | The URL in `dl_mirror_url` answers an HTTP request | [What your host needs](features/dl-mirror.md#what-your-host-needs) |

Outcomes, identical for both checks:

| Outcome | Status / severity |
|---------|-------------------|
| The URL setting is empty (no network call is made) | SKIP / INFO |
| The URL answers | PASS / INFO |
| The URL does not answer | FAIL / WARN |

An unreachable sstate mirror means builds rebuild what the mirror would have
supplied. An unreachable download mirror means builds fall back to upstream
fetches.

## Scheduler and central-endpoint checks

Two checks validate build settings before bitbake starts. Neither can stop a
build.

| Check | Severity | Asserts | Fix hint |
|-------|----------|---------|----------|
| `scheduler` | WARN | `scheduler` names one of bitbake's built-in schedulers: `basic`, `speed` or `completion` | None; the message notes that a custom scheduler needs `BB_SCHEDULERS` |
| `central-endpoints` | WARN | With cluster mode off, every configured `bb_hashserve` and `prserv_host` endpoint accepts a TCP connection | `bakar settings set build.cluster true` |

Outcomes:

| Check | Outcome | Status / severity |
|-------|---------|-------------------|
| `scheduler` | `scheduler` unset or empty | SKIP / INFO |
| `scheduler` | `basic`, `speed` or `completion` | PASS / WARN |
| `scheduler` | Any other value | FAIL / WARN |
| `central-endpoints` | Cluster mode on (`central-hashserv` and `central-prserv` cover it) | SKIP / INFO |
| `central-endpoints` | Neither `bb_hashserve` nor `prserv_host` set (no network call is made) | SKIP / INFO |
| `central-endpoints` | Every configured endpoint answers | PASS / WARN |
| `central-endpoints` | One or more endpoints do not answer (each is named) | FAIL / WARN |

`central-endpoints` uses the same TCP probes as the cluster-mode
`central-hashserv` and `central-prserv` checks, but runs only when cluster mode
is off, where an unreachable endpoint is advisory rather than blocking.

All three checks treat everything before the last `@` of an endpoint as a
credential, with or without a scheme, and print it as `***`. BitBake cannot
parse a credential in either endpoint, except in a hashserv `ws://` or `wss://`
URL, so any other endpoint holding one fails without a probe: BLOCK in cluster
mode, WARN in `central-endpoints`.

## Uninative wiring checks

Uninative is oe-core's prebuilt glibc plus dynamic loader that every `-native`
binary is relocated against, so native artifacts stay reusable across hosts with
different system glibcs. The `yocto-uninative-tarball` Arch package replaces the
upstream tarball with one built from the host's own glibc and installs a bitbake
fragment at `/usr/share/yocto-uninative/uninative.inc` that raises
`UNINATIVE_MAXGLIBCVERSION` to match. `[build] uninative = true` makes bakar
append an overlay that pulls that fragment in. These seven checks verify the
wiring took effect and that the raised ceiling is safe.

| Check | Severity | Asserts | Fix hint |
|-------|----------|---------|----------|
| `uninative-fragment` | BLOCK | The fragment is installed and parses, when `[build] uninative` is on | Install `yocto-uninative-tarball`, or set `[build] uninative = false` |
| `uninative-glibc` | BLOCK | The fragment's `UNINATIVE_MAXGLIBCVERSION` is at least the buildtools sysroot's glibc | Rebuild the tarball against a glibc at least as new as the sysroot's, or pin older buildtools |
| `uninative-checksum` | BLOCK | The fragment's declared `UNINATIVE_CHECKSUM[x86_64]` equals the SHA-256 of the payload in its own mirror | Reinstall or rebuild `yocto-uninative-tarball` so fragment and payload agree |
| `uninative-dldir-links` | BLOCK | No cache entry under `<DL_DIR>/uninative` holds a dangling payload link | Repairs itself by removing the entry, which clears its `.done` stamp; re-run the build to refetch |
| `uninative-mirror-hit` | WARN | The cached payload is a symlink into the fragment's own mirror rather than a network fetch | Confirm the mirror holds the payload and that `PREMIRRORS` is not overriding it |
| `uninative-cluster-ceiling` | BLOCK | Every node on the shared mount resolved the same ceiling | Install the same `yocto-uninative-tarball` build on every node, then re-run doctor on each |
| `uninative-leak` | BLOCK | No native artifact in the finished build's work tree requires a glibc version node above the ceiling, directly or through a `DT_NEEDED` dependency that resolves inside the permitted roots (see the confinement note below) | `bitbake -c cleansstate` the named recipes, then find why the compile escaped the buildtools toolchain |

### Why `uninative-fragment` blocks

The overlay that wires uninative in is selected only when the fragment file
exists. A host without the package therefore drops the whole wiring without a
word: no parse error, no warning, just a build that quietly falls back to
oe-core's own `UNINATIVE_MAXGLIBCVERSION` cap. Asking for the feature and
silently not getting it is the failure mode this check exists to make loud, so
it blocks rather than warns.

### Why `uninative-glibc` compares against the buildtools sysroot

The number that matters is the buildtools sysroot's glibc, not the host's.
Every native binary is linked by the pinned buildtools toolchain, so the highest
`GLIBC_x.y` version node those binaries can emit is bounded by the sysroot's
glibc - the host's own glibc never enters the link. If the tarball's ceiling
sits below that, native binaries reference version nodes the uninative loader
cannot resolve, and the artifacts fail to load. An exact match passes but leaves
no headroom: the next buildtools bump breaks the invariant unless the tarball is
rebuilt in the same step.

### `uninative-leak` and `--post-build`

`bakar doctor --post-build` adds the post-build checks to the ordinary pre-flight
run - it does not replace them. Results flow through the same `--json` shape and
the same exit-2 rule for BLOCK failures. The flag is off by default because the
scan walks the whole native work tree, and a pre-flight run has nothing built for
it to read.

`uninative-leak` is the only check that tests the override against real output
rather than asserting it. It walks the native work tree and compares the glibc
version nodes an artifact *requires* against the fragment's
`UNINATIVE_MAXGLIBCVERSION`. Requirements are read from `DT_VERNEED`, rendered
by `objdump -p` under the `Version References:` heading, which is the ELF
structure that holds requirements and nothing else. Nodes an artifact or one of
its dependencies *defines* are not counted: a definition is a version the file
supplies, not one the loader has to satisfy on its behalf, and counting
definitions is what made an earlier revision of this check report nearly every
recipe as leaking on a host whose libc defines nodes above the ceiling.
Requiring covers two paths: the artifact's own version nodes, and the nodes
required one `DT_NEEDED` edge away through a host library that
`ASSUME_PROVIDED`/`HOSTTOOLS` let a configure script pick up. The second path is
the one that bites, because such an artifact's own version references read clean
while the library it pulls in was built against the host glibc.

There is a trap here worth naming, because it has already produced one wrong
implementation of this check. `objdump -T` prints some version nodes in
parentheses, and that parenthesis looks like it means "required". It does not:
`objdump` parenthesises whenever the symbol's version binding is non-default
(`VERSYM_HIDDEN`), which binutils sets for compat *definitions* as well as for
undefined symbols. Measured on one Arch host's `libc.so.6`, 537 parenthesised
symbols sit at real `.text` addresses, and the parenthesised maximum runs
several releases above what `DT_VERNEED` says libc actually needs. Anything
derived from the parenthesis is an upper bound on requirements rather than a
measure of them, so it lowers the phantom ceiling instead of removing it.
Section membership is no better a discriminator: a copy-relocated libc data
object lives in the executable's own `.bss` rather than `*UND*` and is still a
requirement. `DT_VERNEED` is the only signal that means requirement, which is
why `-p` alone now supplies the version nodes, the `DT_NEEDED` entries and the
`DT_RUNPATH` search path, and `-T` is not run at all.

That `DT_NEEDED` walk is a live path rather than dead code. A host library
carries its own requirements: `libacl.so.1` and `libaa.so.1` both require
`GLIBC_2.38` on a current Arch host, while an artifact linking them need not
reference anything nearly that high itself. Reading only each artifact's own
nodes would pass a tree that genuinely fails, so do not delete the walk on the
grounds that it never fires.

Two trees are sanctioned, and a dependency resolving inside either is skipped:
the pinned buildtools sysroot every native compile is supposed to go through,
and the uninative sysroot whose loader will load the result.
`recipe-sysroot-native` is deliberately not one of them - a native artifact
staged there that requires a node above the ceiling is a real leak rather than a
false one, so sanctioning that tree would suppress genuine findings. The cost is
duplicate attribution when something is wrong, with one underlying artifact
reported under its producing recipe and again under each consumer's sysroot,
which is the attribution the per-recipe `cleansstate` remediation needs anyway.

A declared dependency is resolved only inside a fixed allowlist of roots: the
host library directories, the two sanctioned trees above, and the native work
tree itself. A candidate landing anywhere else is refused, and the dependency is
reported as out of scope rather than read. The roots are fixed before the walk
and never derived from anything the tree contains. The reason is that *both*
operands of the resolution join come from the artifact's own dynamic string
table - the declared name from `DT_NEEDED`, and the search directories from
`DT_RUNPATH`/`DT_RPATH` - so an unconfined join lets a file in the work tree
steer the scan onto any readable path and get that path echoed back into the
operator's report. Confining only the declared name would not close it: a bare
`NEEDED shadow` under `RUNPATH=/etc` reaches an arbitrary path with no
separator in the declared name at all.

The guard is an allowlist on where the join landed, not a refusal of
path-qualified dependency names. A path-qualified `DT_NEEDED` is legal ELF -
GNU ld emits one for any library linked by absolute path with no `DT_SONAME` -
and such an entry must still resolve when its path lies inside a permitted
root; refusing it outright would demote a genuine leak to a warning. Refusal is
per candidate directory rather than per dependency: a refused candidate is
skipped and the loop continues, so a later candidate can still resolve the same
dependency, and it is reported out of scope only when at least one candidate
directory was refused and none of them resolved. Containment is tested
lexically before the filesystem is touched, so a refused candidate is never
stat'd and cannot be told apart from a name that was looked for and not found.

That refusal is not free. A refused candidate could have been a genuine leak: a
dependency that only a run path outside the permitted roots would ever have
found is no longer read at all, so if that dependency is what carries a node
above the ceiling, the check now reports the edge out of scope - a WARN - where
it used to block. The exposure is host-dependent. Where the same library is also
installed under a permitted root, nothing is lost; where it lives only under a
devtoolset, Nix or Homebrew-on-Linux prefix, the run path was the only route to
it and that edge is given up. Read the table row above with this bound in mind:
what the check asserts is that no artifact requires a node above the ceiling
through an edge it was allowed to follow.

That per-candidate rule is what decides the cost. A native recipe can bake an
absolute `DT_RUNPATH` naming whichever work tree first produced its sstate
package, and a shared `sstate_dir` republishes that binary into other build
directories where the run path is foreign. `shadow-native` is the real-world
instance of that shape: `libsubid.so.5` carries such a path. Whether it costs
coverage depends on what the host has installed - here the foreign candidate is
skipped and `libattr.so.1` and `libbsd.so.0` resolve under `/usr/lib` on the
next candidate, so no `shadow-native` dependency reports out of scope. Measured
on a 236-recipe `build-qemuarm64` tree the confinement produced two out-of-scope
entries in total, both cmake-native's big-endian
`Tests/RunCMake/file-RPATH/ELF/elf32msb.bin` and `elf64msb.bin`, whose
`DT_RUNPATH` is the literal `/sample/rpath` - upstream test fixtures rather than
build output. Expect that count to move with the host.

Four lesser outcomes are not a clean bill of health. When `objdump` is absent
the check skips and says so - unscanned, not clean. When the walk completes
having read no dynamically linked native artifact it also skips, because a
BLOCK-severity all-clear over zero evidence is worth less than an admission
that nothing was read; the skip is derived from what the walk observed rather
than from any config flag, so it holds whatever stripped the tree. Only
dynamically linked artifacts count towards that floor: a relocatable object or
a static binary states no requirement at all, so a stripped tree that happens
to retain one leftover `build/foo.o` must not read as evidence. The usual cause
is `rm_work`, which deletes each recipe's work directory as soon as that recipe
finishes, and the skip message says so and points at
`bakar settings unset build.rm_work` - noting that the class can equally be
inherited from the distro or from `local.conf`, where bakar's own setting reads
false. When some dependency cannot be resolved it reports WARN naming it,
because an unchecked dependency is not evidence of a clean tree; and a
dependency is reported out of scope when at least one of the locations it named
lay outside the permitted roots and none of the others resolved it, which is a
different fact from a library that was looked for and not found. When nothing
was scanned *and* something was unreadable, the
unreadable paths travel with the skip rather than being dropped for a cause that
does not explain them.

That WARN trigger is narrower than "did not resolve". Three classes no longer
raise it, each justified by a counted class from a sweep of a real 236-recipe
`build-qemuarm64` tree (118,549 `DT_NEEDED` entries, 188 of them unresolved): a
soname the build itself provides elsewhere under the work tree, where the run
path only names a staging location the file is not at and the walk reads that
provider on its own (118); an artifact that is not a host-platform ELF and so
cannot load under the uninative loader on any host, whatever it declares (51);
and an artifact that states no glibc version requirement of its own, so it is
not the product of a native compile through the buildtools toolchain - every
such compile emits at least one glibc node - and an edge it fails to resolve is
not evidence about the output this ceiling governs (14). Read that third one as
a judgement about which artifacts the gate is about, not as a deduction about
their dependencies: an artifact's own empty node set says nothing about what its
dependency requires, which is the same non-implication that keeps the
`DT_NEEDED` walk alive above. The rest of the 188 are three still raising WARN,
as they should, and two reported out of scope by the confinement. Nothing is
hidden by the narrowing: every excluded dependency is still counted and named by
class in the verdict message, on PASS, FAIL and WARN alike, and no class of it
is ever applied to a dependency the confinement refused.

The reader runs under a pinned `LC_ALL`/`LANGUAGE`. Every string the scan
matches in `objdump`'s output - the `Version References:` and
`Dynamic Section:` headers, and the `not a dynamic object` stderr - is a
gettext message that binutils ships translations for, so on a French or
Spanish desktop an unpinned reader finds none of them, reports zero required
nodes for every artifact, and hands back an all-clear it never earned.

Traversal is sorted at each directory level, so a given tree always produces the
same findings in the same order and the truncated report always names the same
artifacts. That is determinism, not lexicographic full-path order: `os.walk` is
top-down, so a directory's own files are named before anything in its
subdirectories. The leak scan has not yet been validated against a real image
build.

### When these checks do not run

All seven need `[build] uninative = true` (default off), host mode, and an
Arch-family host; otherwise every one of them reports INFO with the reason.
`uninative-cluster-ceiling` additionally needs `[build] cluster = true`, and
`uninative-leak` runs only under `--post-build` against a completed build.

In the pre-flight pass before a `--clean` removal, `uninative-cluster-ceiling`
compares the peers against the ceiling this node would publish and writes no
record. The full run after the removal publishes it.

### The ceiling record directory

bakar creates the directory that holds the per-node records with mode 1775, or
3775 when it already has the setgid bit, and widens one the current user owns.
It is group-writable so the nodes can each publish, which needs a group they
share, and sticky so they cannot replace each other's records. It is not
world-writable, because a forged record would block every node. A stale record
left by another user is removed by that user or by the owner of the directory.

A failed publish does not hide a disagreement: the peers are compared first, and
a mismatch blocks. Without one, the failure is a `WARN`, unless this node's
record already states the same ceiling. A directory that cannot be listed is
reported too.

## PSI calibration

Set `psi_autocalibrate = true` under `[build]` in
`~/.config/bakar/config.toml`. `bakar build` then samples `/proc/pressure`
during every build and writes the recommended `pressure_max_*` back to the
config afterwards, reporting what changed. The first build bootstraps the
values; later builds only raise a threshold (from an unthrottled
measurement), never lower it, so a light sstate-cached build cannot
over-throttle the next cold one. Delete the `pressure_max_*` keys to
recalibrate from scratch. See [configuration.md](configuration.md).

## Exit codes

| Code | Meaning |
|------|---------|
| 0 | All checks passed (or only WARN/INFO findings) |
| 2 | At least one BLOCK-severity check failed |

## See also

- [build.md](build.md) - doctor runs automatically before every build
- [configuration.md](configuration.md) - `build.show_doctor_report` flag and the global `--hide-doctor-report` option to hide the report
- [hashserv.md](hashserv.md) - what `check_hashserv` actually probes and how to fix its findings
