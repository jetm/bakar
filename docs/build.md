# bakar build

Run the full BSP build pipeline: doctor checks, source sync, kas YAML generation, and the kas build.

The build runs `kas` directly on the host by default. Pass the global
`--container` flag (or set `BAKAR_CONTAINER=1`, or a `[build] container`
toggle) to route it through `kas-container` instead.

## Synopsis

```text
bakar build [KAS_YAML] [OPTIONS]
```

## Forms

### BYO (bring your own YAML)

Pass a kas YAML directly. Sync, setup-env, and gen-kas are skipped; bakar applies the static tuning overlay and runs kas.

```bash
bakar build my-board.yml
bakar build kas/main.yml:kas/overlay.yml    # colon-separated overlay stack
```

### Manifest-driven (NXP / TI)

Supply a manifest filename. bakar runs `repo init+sync` (NXP) or `oe-layertool populate` (TI), then generates the kas YAML, applies the overlay, and builds.

```bash
bakar build -f imx-6.12.49-2.2.0.xml -m imx8mp-var-dart
bakar build -f processor-sdk-10.1.0.8-config_var1.txt -m am62x-var-som
```

### bitbake-setup workspace

When no YAML or manifest is given and the CWD (or `--workspace`) is a bitbake-setup workspace, bakar auto-detects it and translates `config/config-upstream.json` into a kas YAML before building.

```bash
cd ~/bsp/my-bbsetup-ws && bakar build
bakar build -m imx8mp-var-dart    # machine override in bbsetup workspace
```

## Options

| Flag | Short | Description |
|------|-------|-------------|
| `--machine` | `-m` | Target machine (e.g. `imx8mp-var-dart`, `am62x-var-som`). On a kas file build it is passed to kas as `KAS_MACHINE`, so it replaces the machine the files name, and bakar says so |
| `--distro` | `-d` | Distro (e.g. `fsl-imx-xwayland`, `arago`) |
| `--image` | `-i` | Image target (e.g. `core-image-minimal`, `var-thin-image`) |
| `--target` | `-t` | kas target override (`kas build --target <TARGET>`, e.g. `avocado-complete`); unset builds the YAML's own target. Pair with `SDKMACHINE=<arch>` for SDK targets. |
| `--manifest` | `-f` | Manifest filename (NXP `.xml` or TI `.txt`) |
| `--branch` | `-b` | Branch override (inferred from manifest when omitted) |
| `--skip-sync` | | Skip repo/layertool sync step. On a TI workspace it cannot be combined with `--clean` (exit 2, nothing removed): the clean removes the build configuration that only the sync writes back. An NXP manifest build with it is refused (exit 2) when the requested manifest is missing or cannot be read, because no sync will fetch another one: run `bakar sync` or drop the flag. See [doctor.md](doctor.md) |
| `--keep-going` | `-k` | Pass `-k` to bitbake: continue building other targets when one fails |
| `--dry-run` | `-n` | Preview the build and exit. A manifest or preset build runs no sync and no setup and prints what a real build would run. Nothing is written to the workspace or a shared cache, no run record is kept (so no run id is printed), and the pre-flight checks run read-only; see [doctor.md](doctor.md#dry-run). The `env.` lines of the preview show credentials as `***`: the user name and password of a URL, a `;pswd=` URL parameter, the text after `Authorization:`, and the whole value of `BB_GIT_SHALLOW_FETCH_EXTRA_OPTIONS` or of a variable whose name contains `PASSWORD`, `PASSWD`, `PASSPHRASE`, `TOKEN`, `SECRET` or `CREDENTIAL`. With `--on` it previews a meta-avocado dispatch and creates nothing; see [Remote dry run](#remote-dry-run) |
| `--dry-run-script` | | Write a runnable bash script to PATH instead of building; use `-` for stdout. Distinct from `--dry-run`: this produces an executable script, not a preview. The script of a manifest build has a sync step, whatever state the checkouts are in; the script of a kas file build, or of one with `--skip-sync`, has none. A bitbake-setup workspace keeps the step. A Qualcomm build script is refused (exit 2). A value with a credential (the ones `--dry-run` shows as `***`) is not written: the script takes it from the variable of the same name, a comment above the exports names the variables, and the script stops when one is not set. A repo URL with a credential in the NXP `repo init` line is taken from `BAKAR_REPO_URL`. That line carries the configured URL, also where `bakar build` would keep a checkout's other origin; see [Repo URL changes](sync.md#repo-url-changes). An SSH login without a password, as in `ssh://git@host`, `ssh+git://git@host`, `sftp://git@host` or a `git://` or `gitsm://` URL with `;protocol=ssh`, stays in the script. |
| `--clean` | | Remove `<bsp>/build/` before running (forces from-scratch build). A `--feed` or `--sbom` request that cannot run is refused before the removal (exit 2), so nothing is deleted. The removal itself refuses, deletes nothing and exits 1 while a peer node's marker or a live local build holds the lock; the message names the holder and the marker, and the marker can be deleted by hand if no build runs on any node. An unreadable lock only warns and proceeds. A blocking pre-flight check also stops the clean: its row is printed, nothing is removed and the exit status is 2. The checks `bitbake-locks`, `override-syntax` and `dl-mirror-links` are left for the full gate, which runs after the removal. Before the removal, `disk-free` skips only the device that holds the removed directory and any mount of the same btrfs pool (both btrfs with the same source device in `/proc/mounts`), `uninative-dldir-links` deletes no cache entry, and `uninative-cluster-ceiling` compares peers without publishing a ceiling record. The clean is also refused (exit 2, nothing removed) when the sstate or download directory set in `SSTATE_DIR`, `DL_DIR` or the bakar configuration is the removed directory or lies inside it, or when its path cannot be resolved, is relative or holds a `${...}` variable. A value set only in a kas file or in `local.conf` is not seen, so a cache directory placed inside `build/` that way is removed with it; so are the BitBake defaults when nothing is set. In a bitbake-setup workspace only the TMPDIR is removed, so `override-syntax` runs before the removal too, and a lock with no reliable owner on a shared or unverifiable filesystem refuses (exit 2) instead of warning. In a preset of several releases, a refusal or an incomplete removal fails that release only: the others are still built, the summary counts the failure and the exit status is 1. With `--dry-run` or `--dry-run-script` nothing is removed. |
| `--show-layers` | | Print layer git hashes before the build starts |
| `--sstate-mirror` | | HTTP sstate/downloads mirror URL; activates `bakar-tuning-shared-cache.yml` for this build |
| `--preset` | | Named preset from `config.toml`; additive with explicit flags (explicit flags win). With `--on`, a preset that names a kas file is sent as that file plus its distro and image, so the host needs no preset of that name. The preset's machine is not sent, so the host builds the machine a local run builds; a manifest preset is sent by name, and a multi-release preset is refused (exit 2) |
| `--workspace` | `-w` | Workspace root override |
| `--on` | | Dispatch the build to a remote host (ssh alias or `user@ip`) instead of building locally. See [Remote dispatch](#remote-dispatch---on-host). |
| `--detach` | | Run the whole pipeline in a `bakar-detach-*` systemd user unit and print a JSON handle on stdout. Refused with `--dry-run`/`--dry-run-script` and without a systemd user manager. With `--on` it detaches the remote build. See [Detached builds](#detached-builds---detach). |
| `--yes` | `-y` | For `--on` dispatch: run the host's own `bakar` although its version differs from the local one. It matters only when no copy of the local `bakar` can run on the host (see [dispatch.md](dispatch.md)). Dispatch has no other prompt or override: it prints its plan and never deletes anything on the remote |
| `--feed` | | On build success, stage the RPMs into the local package feed and rewrite its index. A failed build never syncs, and neither does `--dry-run`. Needs no package output of an earlier build. A missing feed prerequisite refuses the request before the build (exit 2), and a refused request deletes nothing, also with `--clean`. See [feed.md](feed.md) |
| `--feed-release` | | Feed release directory for `--feed` (default: the build's declared codename release, else `2024`; see `bakar feed sync`) |
| `--feed-channel` | | Feed channel directory for `--feed` (default: the build's declared codename channel, else `edge`; see `bakar feed sync`) |
| `--cve` | | On build success, run `avocado-cve-report` to correlate the runtime packages with unpatched CVEs. Needs `kas/feature/cve-check.yml` stacked onto the build; skips with a note when the build carries no cve-check results. Neither a failed build nor `--dry-run` produces a report |
| `--sbom` | | On build success, filter the per-image SPDX document into a publishable inventory under `deploy/avocado-sbom`. Needs `kas/feature/sbom.yml` stacked onto the build and a meta-avocado checkout carrying the publication filter; refuses up front when the filter is absent, because the unfiltered document carries vulnerability data. Needs a kas file: a manifest build, a bitbake-setup workspace and a multi-release preset do not filter the document and exit 2. A refused request deletes nothing, also with `--clean` |
| `--no-capture-graph` | | Skip the post-build `bitbake -g` dependency-graph capture, including the cooker-idle wait before it. Same effect as `[build] capture_graph = false` |
| `--feed-recipe` | | Build `avocado-distro` narrowed to the named recipes so a leaf build still writes the repo map and merges multiconfig RPMs; repeatable, `mc:<multiconfig>:<recipe>` names an alternate-multiconfig recipe. Runs a narrowing check first (one extra recipe parse). Refused with `--feed`, `--cve`, `--sbom`, `--target`, `--image` and `--dry-run-script`. See [Feed-ready builds](#feed-ready-builds---feed-recipe) |

`--container` (route the build through `kas-container` instead of the default
host `kas build`), `--host` (forces the host path, overriding a container toggle
from `BAKAR_CONTAINER` or config; only `--container` outranks it),
`--no-scope` (run the build directly instead of inside a transient systemd
scope; see [Transient systemd scope](#transient-systemd-scope)), and
`--sccache-dist` / `--sccache-scheduler URL` are **global** options handled by the
top-level callback, so they go *before* the subcommand: `bakar --container build ...`,
`bakar --no-scope build ...`, `bakar --sccache-dist build ...`. Placing them after
`build` is rejected with `No such option`.

The global `--plain` (alias `--ci`) flag forces plain, ANSI-free output for
`build` and `monitor`, which suits CI. `--rich` forces the Rich live display even
when output is not a TTY. They are mutually exclusive: passing both exits with
code 2. Like the other globals they go before the subcommand:
`bakar --plain build ...`.

**Global option:** `--hide-doctor-report`, placed before the subcommand
(`bakar --hide-doctor-report build ...`), runs the doctor checks but prints
output only for build-blocking issues. Set `[build] show_doctor_report = false`
for the same effect on every invocation. Doctor checks always run - a blocking
failure aborts the build whether or not the report is shown.
The run records which checks blocked it, so `bakar status --json` shows them in `failure.error`.

A workspace on an NFS mount is one such blocking failure, whatever the
`TMPDIR` is: building through NFS is not supported, so move the workspace to a
node-local ext4, btrfs or xfs path. Shared sstate, downloads and ccache
directories on NFS remain supported.

## Examples

```bash
# Minimal NXP build (machine required, distro/image from defaults or config.toml)
bakar build -f imx-6.12.49-2.2.0.xml -m imx8mp-var-dart

# NXP build with explicit image, skip sync (sources already present)
bakar build -f imx-6.12.49-2.2.0.xml -m imx8mp-var-dart -i var-thin-image --skip-sync

# NXP from-scratch build (wipe build/ first)
bakar build -f imx-6.12.49-2.2.0.xml -m imx8mp-var-dart --clean

# Dry-run: show what would run; no sync, no setup, no kas build, nothing written
bakar build -f imx-6.12.49-2.2.0.xml -m imx8mp-var-dart --dry-run

# TI Sitara build
bakar build -f processor-sdk-10.1.0.8-config_var1.txt -m am62x-var-som

# BYO: build a hand-crafted kas YAML without any sync
bakar build my-project.yml

# Override the kas target (e.g. build the avocado SDK feed instead of the
# YAML's default distro target); SDKMACHINE picks the SDK arch
SDKMACHINE=x86_64 bakar build meta-avocado/kas/machine/qemux86-64.yml --target avocado-complete

# BYO with colon-separated overlay
bakar build kas/main.yml:kas/sstate-mirror.yml

# Show layer hashes before building (confirm sources are what you expect)
bakar build -f imx-6.12.49-2.2.0.xml -m imx8mp-var-dart --show-layers

# Container mode (route through kas-container instead of the default host kas)
# --container is global: it goes before the subcommand
bakar --container build -f imx-6.12.49-2.2.0.xml -m imx8mp-var-dart

# Pull sstate and downloads from a team mirror (activates shared-cache overlay)
bakar build -f imx-6.12.49-2.2.0.xml -m imx8mp-var-dart --sstate-mirror https://cache.example.com

# Emit a runnable script to stdout (NXP: script contains repo init/sync sync step)
bakar build -f imx-6.12.49-2.2.0.xml -m imx8mp-var-dart --dry-run-script -

# Write the script to a file instead of stdout
bakar build -f imx-6.12.49-2.2.0.xml -m imx8mp-var-dart --dry-run-script build.sh

# BYO kas file: the script has no sync step, kas checks out the layers itself
bakar build my-board.yml --dry-run-script -
```

## What happens

1. **Doctor** - always runs pre-flight checks; `--hide-doctor-report` or `build.show_doctor_report = false` hides the report (only build-blocking issues print). A BLOCK-severity failure still aborts the build.
2. **Sync** (manifest-driven only) - `repo init+sync` for NXP and Qualcomm, `oe-layertool populate` for TI; skipped with `--skip-sync`, and for NXP and TI when already up to date (Qualcomm syncs on every build). [sync.md](sync.md#notes) says what counts as out of date and when a changed repo URL runs `repo init` again
3. **setup-env** (manifest-driven only) - runs `var-setup-release.sh` or local.conf fixup; skipped if `bblayers.conf` is already present, unless the manifest, branch, repo URL or TI config changed
4. **bitbake-override** - swaps the BSP-bundled bitbake for a local upstream checkout
5. **gen-kas** (manifest-driven only) - regenerates `kas-<bsp>.yml` from the manifest
6. **hashserv** - when `[build] hashserv = true`, ensures the workspace-scoped bitbake-hashserv daemon is running, injects `BB_HASHSERVE` into the container env, AND auto-appends `bakar-tuning-hashequiv.yml` to the overlay list so `BB_SIGNATURE_HANDLER = "OEEquivHash"` takes effect with no extra user wiring. See [hashserv.md](hashserv.md).
7. **shared-cache overlay** - when `--sstate-mirror <URL>` is passed (or `sstate_mirror_url` is set in config.toml), bakar exports `BAKAR_SSTATE_MIRROR_URL` into the container env and appends `bakar-tuning-shared-cache.yml` to the overlay list. That overlay wires `SSTATE_MIRRORS` (using the `/all/PATH;downloadfilename=PATH` layout required by the Yocto Project autobuilder convention) and `BB_HASHSERVE_UPSTREAM` to enable sstate reuse from the mirror. The official Yocto Project mirror is `http://sstate.yoctoproject.org`. No hand-edited YAML needed.
8. **kas build** - invokes `kas build <kas_yaml>:<overlay>` on the host (or `kas-container build` when the container path is opted into), wrapped in a transient systemd scope by default (see below)

Run telemetry is written to `<bsp_root>/build/runs/<YYYYMMDD-HHMMSS>-<pid>/`, where `<pid>` is the process id of the bakar run (for example `20260601-143022-4321`). The timestamp is UTC, whatever the host's time zone. Run directories created by earlier versions use local time; they keep their names and are never renamed.

The machine of a kas file build is resolved the same way by every command:
`--machine` (which bakar passes to kas as `KAS_MACHINE`, replacing an exported
one), else an exported `KAS_MACHINE`, else the last file of the `a.yml:b.yml`
stack that names a machine, else the configured value. Manifest builds keep
their configured machine.

Task-timing baselines are kept per workspace and built machine, so a build whose
machine differs from the configured one starts a new baseline. The run
records and reports the machine that was built, so `bakar ps`, `bakar triage`,
the artifacts path and the `--cve` report name it; a bitbake-setup workspace
takes it from the generated kas file. Qualcomm builds run BitBake with their own
`MACHINE`, so they keep the configured one.

## Native signature capture

After every `bakar build` and `bakar bitbake` run that reached bitbake, bakar
records what the run built so a later `bakar insights --natives` can explain
why native and cross recipes rebuilt, and so `bakar doctor` can forecast the
next one. Two things are written under the effective sstate directory
(`SSTATE_DIR` from the environment wins over `[build] sstate_dir`):

| Path | Content |
|------|---------|
| `<sstate_dir>/.bakar/native-provenance/<release>/<digest>.json` | The revision set of the workspace repositories for this build, one file per distinct revision set, with the last run and node that built it |
| `<sstate_dir>/.bakar/native-sigdata/<recipe>/<task>.<hash>.sigdata` | A copy of the signature file of each native or cross task the run executed |

The run directory also gets a `native-signatures.json` manifest naming the
recipe, task and hash of each executed native or cross task, which is what
`insights --natives` reads for the current run. The revision records feed the
`native-rebuild-forecast` check in [doctor.md](doctor.md#native-rebuild-forecast).

The capture is best-effort and never changes the exit code. When the ledger
cannot be written, one yellow warning line says so
(`native signature ledger could not be written` or
`native revision record could not be written`) and the build result stands.
With no effective sstate directory the record and the ledger are skipped
without any message, and no `native-signatures.json` is written either; the
summary line below does not depend on the sstate directory.

Both directories expire through the age sweep of `bakar clean-cache`, not on
their own. The sweep's time basis is access time on mounts that track it and
modification time otherwise, the same as for the rest of the sstate directory.

The revision records and the signature ledger live under `<sstate_dir>/.bakar/`,
the same directory that holds the hash-equivalence and PR-server daemon state.
With a node-local `.bakar` (a bind mount or a node-local sstate directory) the
records and the ledger stay on each node, so the pre-build forecast only knows
about builds made on that node. The ledger and records are written only into
real directories: a symlinked `.bakar`, `native-provenance` or release
directory is refused, and the record is skipped with a warning.

`bakar build` (not `bakar bitbake`) ends with one line when at least one
native or cross task executed:

```text
native/cross: 412 tasks executed, 96 restored from sstate - bakar insights --natives 20260601-143022-4321 explains why
```

A build where every native and cross task was restored prints nothing.

## Cache mount gate

Immediately before step 8 (`kas build`), and before any bitbake process starts,
bakar probes every effective cache directory (sstate, downloads, ccache) with a
20-second bounded readiness check. This runs on every build - it is not gated
by `[build] hashserv`, `--sstate-mirror`, or any other opt-in flag - and it
deliberately triggers an idle `systemd.automount` unit along the way, so a
cache share that auto-unmounted since the last build is live again before
bitbake ever parses.

If a cache directory is unresponsive, errored, or declared NFS in `/etc/fstab`
but resolved to local disk, the build refuses before `kas`/`bitbake` is ever
invoked, naming the unusable directory and its server. This is a separate,
unconditional check from the doctor `cache-mounts` check in step 1: doctor
reports WARN/BLOCK ahead of the pipeline, while this gate is the last word
right before the process launches. See [bitbake.md](bitbake.md#cache-mount-gate)
for the full detail and an example refusal message.

## Transient systemd scope

By default `bakar build` (and the live `bakar bitbake` path) launch the
kas/kas-container invocation inside a transient
`systemd-run --user --scope`. This does two things:

- **Survives session teardown.** The scope is a unit under
  `user@<uid>.service` / `app.slice` - a sibling of the interactive session's
  cgroup, not a child - so closing the terminal or an SSH disconnect no
  longer SIGHUPs kas and bitbake to death. The scope keeps kas and bitbake
  running; the bakar front-end, which writes `kas.log` and the run record, is
  still a child of your shell and survives a reaped background shell only under
  [`--detach`](#detached-builds---detach). A build started with `--detach` or
  `--on` runs in a unit of its own, and there the scope is part of that unit
  (`PartOf=`): stopping the unit, with `bakar stop` or by hand, stops the build,
  and whatever still runs 5 seconds later is killed. systemd does not stop the
  build of a unit that ends by itself. A kas build still ends about 30 seconds
  after its bakar dies, a closed terminal included, because bakar holds the
  build's terminal. The scope
  inherits the caller's TTY, environment, and CWD, so the live UI, `kas`,
  `docker`, `sccache`, and every `BAKAR_*`/`KAS_*` env var behave exactly as
  before.
- **Keeps the host responsive (by default).** The scope sets a positive
  `oom_score_adj` so the build is the OOM victim under *global* pressure
  (protecting PID 1 and the desktop). Build parallelism
  (`BB_NUMBER_THREADS`, `PARALLEL_MAKE`) is never touched.

  `CPUWeight`/`IOWeight` (`[build] scope_cpu_weight`/`scope_io_weight`) are
  **off by default (`0`)**. They are opt-in because setting them makes systemd
  realize the cpu/io cgroup controllers across the whole `app.slice` hierarchy,
  not just this scope; under a heavy-I/O recipe the io controller's
  proportional throttling can hang the whole session (a stall with no OOM and
  no panic - observed with chromium). Enable them only where measured
  contention justifies the risk.

**Memory ceilings are OFF by default.** `MemoryHigh`/`MemoryMax` are opt-in
(`[build] scope_memory_high`/`scope_memory_max`, both `0.0` = off by default).
On a host with a large zram/zswap swap they do more harm than good:
`MemoryMax` (`memory.max`) caps only RAM-resident memory, so crossing it
spills the build's pages into swap - and zram stores them *compressed in RAM*,
so the "ceiling" never bounds physical RAM. `MemoryHigh` then just forces
direct reclaim on the build's anon-heavy (unswappable) working set, spinning
CPUs; on a box booted with `softlockup_panic=1` that can panic the whole
machine, and on any workstation it swap-thrashes the desktop. Enable them only
on a *dedicated* build host where OOM-killing the build to protect the host is
the goal - when `scope_memory_max` is set the scope also emits
`MemorySwapMax=0` so the cap becomes a real RAM ceiling (a clean cgroup-OOM,
not a zram thrash). With the ceilings off (the default) the build's memory
behaves exactly as it did before the scope existed.

The unit name is stable per workspace+target and its lifecycle (start/stop,
resource accounting, OOM kills) is visible with `journalctl --user -u <unit>`
(the run log prints the exact command). Use the unit name verbatim: it ends in
`.scope`, and `systemctl`/`journalctl` resolve an unsuffixed name to `.service`
instead, which reports "-- No entries --" for a scope that is running.

That journal carries the unit's lifecycle, not the build's output - expect a
handful of lines per run, not a live task stream. Build output goes to the run
log (`kas.log`) as before; `bakar log` tails it.

### Journal milestone records

Alongside systemd's own lines, bakar emits a small set of structured records so
a run's shape is queryable next to the scope's resource accounting. Build output
is deliberately excluded: journald rate-limits to 10,000 messages per 30s by
default and drops the excess silently, and a scope unit cannot raise that limit
(`LogRateLimitIntervalSec` is an exec-context property a scope has no way to
set). Set `journal = false` to turn the records off - worth doing on a host whose
journal is already at its `SystemMaxUse` cap and evicting.

| Event | When |
|-------|------|
| `build_start` | Once, with machine, workspace, and host health |
| `progress` | Every `journal_interval` seconds (default 300) |
| `task_failed` | At the failure, not at build end - a `stop_on_error` build keeps draining for minutes afterwards |
| `build_end` | Once, including on an abort or crash |

Every record carries `BAKAR_RUN_ID`, `BAKAR_MACHINE`, `BAKAR_WORKSPACE`, and -
when the build is actually scoped - `BAKAR_SCOPE_UNIT`, which is the join key
back to systemd's `Consumed ... CPU time` and OOM lines for the same unit.

A `progress` record adds build state (`BAKAR_TASKS_DONE`, `BAKAR_TASKS_TOTAL`,
`BAKAR_PCT`, `BAKAR_SSTATE_PCT`, `BAKAR_RUNNING`, `BAKAR_WARNINGS`,
`BAKAR_ERRORS`), host health (`BAKAR_LOAD1`, `BAKAR_PSI_CPU`, `BAKAR_PSI_IO`,
`BAKAR_PSI_MEMORY`, `BAKAR_MEM_AVAIL_MB`, `BAKAR_SWAP_USED_MB`,
`BAKAR_DISK_FREE_GB`), and cache health (`BAKAR_SCCACHE_HIT_PCT`,
`BAKAR_SCCACHE_VERDICT`, `BAKAR_CCACHE_HIT_PCT`). The health fields answer the
question a log file cannot: whether a slow build is saturated or idle and stuck,
and whether its cache quietly stopped hitting.

Because they are real journal fields rather than text, they filter and extract
directly:

```bash
# Follow one run's milestones
journalctl --user BAKAR_RUN_ID=20260807-101500-4321 -f

# Every task failure across all builds this week
journalctl --user BAKAR_EVENT=task_failed --since "1 week ago"

# Progress against host pressure, one line per sample
journalctl --user BAKAR_EVENT=progress --since today \
  -o json --output-fields=BAKAR_PCT,BAKAR_PSI_IO,BAKAR_SCCACHE_HIT_PCT
```

The `progress` snapshot is level-sampled on a fixed tick rather than emitted on
change, so a build that stopped moving shows up as an unchanged record rather
than as silence - which is indistinguishable from a build that finished.

Host vs container mode: an opted-in memory ceiling only bites in host mode,
where kas runs bitbake directly under the scope. In container mode the heavy
work runs inside the `docker`/`podman` container, whose processes live in the
runtime's cgroup - the scope there delivers session-survival but a memory
ceiling only bounds the lightweight `kas-container`/`docker` client.

Tune the limits under `[build] scope*` in `config.toml` (see
[config-reference.md](config-reference.md)); disable per-invocation with the
global `--no-scope` (before the subcommand: `bakar --no-scope build ...`), or
permanently with `bakar settings set build.scope false`. When `systemd-run`
or the user manager is unavailable (e.g. a minimal CI container), bakar warns
once and runs the build unwrapped.

The scope unit name is derived from the workspace + machine, so a second build
of the same target in the same tree deliberately collides with the still-running
scope rather than racing it. One case looked like that collision but was not: a
*finished* `bakar bitbake` run leaves bitbake's memory-resident cooker
(`bitbake-server`) alive by design, and it alone kept the scope `active`, so the
next identical run failed with
`Unit bakar-bitbake-<hash>.scope was already loaded or has a fragment file`
before any bitbake output appeared. bakar now inspects the scope's cgroup before
launching, and when nothing but that idle cooker remains it takes one of two
routes depending on whether the cooker has to run inside this run's scope:

| This run | What happens | Cost |
|----------|--------------|------|
| In the foreground without resource controls (the default) | Launch under a run-scoped unit name, leaving the cooker alive | None - the parse cache carries over |
| With `scope_memory_max` set | Stop the unit, then reuse the stable name | The cooker dies and the next run re-parses |
| Started with `--detach` or `--on` | Stop the unit, then reuse the stable name; while a live build uses the server, launch under a run-scoped name | The cooker dies and the next run re-parses |

The split exists because a memory ceiling that does not contain the process
doing the allocating is not a ceiling: with controls configured the cooker has
to run inside *this* run's cgroup, and that is worth a re-parse. With no
controls configured the scope's remaining jobs are session-survival, which
applies to the client being launched, and `oom_score_adj`, which the surviving
cooker already inherited at fork and keeps - so stopping it would buy a unit
name and cost a full re-parse of every recipe. A detached or dispatched build
needs the cooker inside for another reason: one left in an earlier scope would
go on building after the unit is stopped. Only the scope this build is about to
use is checked. With `BB_SERVER_TIMEOUT` set, a cooker that `bakar bitbake` or a
foreground build left under another scope name stays outside the unit, and a
stop does not reach it.

A scope containing a live `kas`/`bitbake` client or any `bitbake-worker` takes
neither route: it keeps the stable name and is left to collide, so a genuinely
concurrent build still fails fast. If the cgroup cannot be read, bakar assumes
the scope is busy and leaves it alone.

Because the launched unit is not always the config-derived one, read the name
bakar logs (or `BAKAR_SCOPE_UNIT` in the journal records) rather than deriving
it yourself.

Interrupting a build with Ctrl-C and immediately re-running it lands in a
related window: the previous build's `kas` client and its parser processes are
still shutting down, so the scope reads as busy even though no build is running
in it. bakar waits up to 15 seconds for such a scope to drain before giving up
(logged as `still draining from a previous run`), which is long enough for the
interrupted processes to exit and short enough that a genuinely concurrent
build - which never drains - still collides as intended. The wait only happens
when a unit of that name is actually loaded, so an ordinary build never pays
for it.

This hardening addresses build **session-survival** (plus host responsiveness,
and opt-in memory containment). It does not prevent filesystem/kernel faults
(e.g. an XFS root-fs corruption panic), which are tracked separately - no cgroup control changes
that class of failure.

## Detached builds (`--detach`)

`bakar build --detach` runs the whole pipeline (doctor, sync, gen-kas, kas) in
a transient `bakar-detach-<timestamp>-<hex>` systemd user unit and returns once the
run is registered. The unit, not your shell, owns the bakar front-end, so the
live UI's log capture (`kas.log`) and the run record outlive a closed terminal,
an SSH disconnect and a reaped background shell. Without `--detach` the
transient scope keeps kas and bitbake running, but the front-end is still a
child of your shell (see [Transient systemd scope](#transient-systemd-scope)).

The parent resolves no workspace and no config: the unit re-runs the same
command line minus `--detach` and does that itself. `bakar bitbake` and
`bakar rebuild` take the same flag ([bitbake.md](bitbake.md)).

**Environment.** From your shell, a local unit receives only these variables:
every name that starts with `BAKAR_`, `KAS_`, `BB_`, `SSTATE_`, `DL_`, `NPROC`
or `SDKMACHINE`, plus `PATH`, `XDG_RUNTIME_DIR`, `DBUS_SESSION_BUS_ADDRESS`,
`SSH_AUTH_SOCK`, `http_proxy`, `https_proxy`, `no_proxy`, `HTTP_PROXY`,
`HTTPS_PROXY`, `NO_PROXY`, `SSL_CERT_FILE`, `SSL_CERT_DIR`, `LANG`, `LC_ALL` and
`HASHSERVER_ANON_PERMS`.
`BAKAR_CONTAINER` and `BAKAR_HOST_MODE` are never passed, and bakar sets
`BAKAR_DETACH_UNIT` itself to the unit's name. Any other variable set only in
your shell does not reach the unit.

**Handle.** stdout carries exactly one line of JSON with five keys, and
everything else (warnings, a log tail, lifecycle hints) goes to stderr:

```json
{"run_id": "20261019-101500-4242", "unit": "bakar-detach-20261019-101458-a1b2c3", "host": null, "log": "/run/user/1000/bakar-detach-20261019-101458-a1b2c3.log", "state": "running"}
```

Pass `run_id` or `unit` to `bakar status`, `bakar wait` and `bakar triage`;
`bakar stop <kas.yml> --run` takes the run id only. A run id ends in the pid of
the bakar run (`20261019-101500-4242`); a unit name is
`bakar-detach-YYYYMMDD-HHMMSS-<6 hex>`. `host` is null for a local run and the ssh
target for `--on`.

**Run-id bound.** The launcher waits up to 60 seconds for the front-end to
register its first run id. It returns `running` with the id when one appears,
`succeeded` or `failed` when the unit already finished, and `starting` with a
null `run_id` when the 60 seconds pass first. Hold on to `unit` in that case;
`bakar status <unit>` resolves it once the run registers. A `failed` handle
prints the last 20 log lines to stderr and exits with the build's status;
every other state exits 0.

**Records.** The log, the exit-status sentinel and the run registry live in the
user runtime directory (`$XDG_RUNTIME_DIR`). Each launch prunes records older
than 7 days, so a handle older than a week no longer resolves.

**Refusals.** There is no foreground fallback; when no unit can be created
nothing runs.

- `--detach` with `--dry-run` or `--dry-run-script` exits 2 ("`--detach` cannot
  be combined with `--dry-run`/`--dry-run-script`"): a preview has nothing to
  detach.
- With no usable systemd user manager (`systemd-run` missing, `XDG_RUNTIME_DIR`
  unset or unusable, or `systemd-run --user` failing) it prints
  `bakar: cannot detach: <reason>` to stderr and exits 2. The unit is started
  with `Type=exec`, so a unit that cannot start at all (a missing working
  directory, say) is refused the same way, with systemd-run's own message in
  `<reason>`, instead of returning a handle for a log that never appears.

**Stopping.** `bakar stop <kas.yml> --run <run id>` stops a detached build like
one in the foreground. `systemctl --user stop <unit>` ends it too, but without
letting running tasks finish and without a stop record, so `bakar status <unit>`
reads `unknown`.

**Lingering.** A user unit stops when the user's last session ends unless the
account lingers. When `loginctl` reports `Linger=no`, bakar prints a warning on
stderr and still launches. Run `loginctl enable-linger` once to keep detached
runs alive across logout; bakar does not change it for you. When linger cannot
be read, no warning is printed.

**Remote.** `bakar build --on <host> --detach` dispatches as usual but does not
follow the log; it prints the same handle with `host` set. See the end of
[Remote build, streaming and exit codes](#remote-build-streaming-and-exit-codes).

## Remote dispatch (`--on <host>`)

`--on <host>` runs the whole build on an idle remote node instead of the local
machine, streams the output back live, and prints the remote run-id so you can
triage failures over ssh. Every other build flag passes through unchanged. When
`--on` is unset the build is byte-identical to a local run: no ssh, git push or
rsync is spawned.

`<host>` is any ssh destination: an alias from `~/.ssh/config` or a `user@ip`.
The host needs no matching `bakar` of its own: the dispatch installs a copy of
the local one there, beside the host's own, on first use. See
[dispatch.md](dispatch.md) for what the host needs and what happens when no copy
can be used.

Dispatch itself never deletes anything on the remote. It adds what the build
needs and leaves every existing file, repository and ref in place. What the
remote build then does is what the same build does locally (an NXP or qcom
sync re-renders `build/conf` and force-syncs its repo projects), and the
requests that would delete there are refused with `--on`: `--clean`, a
`KAS_TASK` other than `build`, and a target whose task is a clean task such as
`busybox:do_cleanall`; run those on the host. How your sources get there
depends on the build:

- A **meta-avocado kas build** (a kas file inside a `meta-avocado` checkout or
  one of its linked worktrees) runs in a release workspace that already exists
  on the remote. Only the checkout holding the kas file travels, as a git commit
  pushed into the remote workspace's own `meta-avocado` clone and checked out
  there as a linked worktree. Nothing is rsynced. See
  [Meta-avocado dispatch](#meta-avocado-dispatch).
- A **layer-repository build** (a kas file in your own layer's checkout that
  declares `meta-avocado` with a `url`) is routed to the same kind of release
  workspace, and the layer travels as a git commit into a bare repository on the
  host. See [Layer-repository builds](#layer-repository-builds).
- **Every other form** (NXP and TI manifests, bitbake-setup workspaces, qcom,
  and kas files that are neither in a `meta-avocado` checkout nor layer entries)
  mirrors the workspace root to the same
  absolute path on the remote with an additive `rsync -a`. See
  [Additive mirror for other build forms](#additive-mirror-for-other-build-forms).

```bash
# Dispatch a meta-avocado worktree build to pc3; needs [workspaces] template
cd /home/tiamarin/repos/work/peridio
bakar build /home/tiamarin/repos/work/.worktrees/meta-avocado/rpi5-lgpio-feed/kas/machine/raspberrypi5.yml \
    --target python3-lgpio --on pc3

# When no copy can be used on pc2, run its own, different bakar (your decision)
bakar build meta-avocado/kas/machine/qemux86-64.yml --on pc2 --yes

# Force the remote build to join the sccache-dist cluster (off by default)
bakar --sccache-dist build meta-avocado/kas/machine/qemux86-64.yml --on pc2
```

### Release workspaces

A release workspace is a kas workspace for one Yocto release: a `meta-avocado`
clone plus every repository the release's kas files pin, side by side. The
layout is the same on every build host, for example
`/home/tiamarin/repos/work/peridio-wrynose` and
`/home/tiamarin/repos/work/peridio-scarthgap`, so one config maps a release to a
path that is valid locally and on the remote.

bakar reads the release a kas file builds from its pins. It runs
`kas dump --skip repos_checkout --skip finish_setup_repos --skip repos_apply_patches`
on a generated wrapper with a throwaway, empty `KAS_WORK_DIR`, so no existing
repository is touched, and takes the `branch:` of the `openembedded-core` pin
with its `-avocado` suffix removed: `wrynose-avocado` builds `wrynose`,
`scarthgap-avocado` builds `scarthgap`. When the merged config also sets
`env.AVOCADO_YOCTO_SERIES` to a different value, bakar refuses and names both.

When that dump fails, the error names the kas file, the overlays merged after it
and the first twelve characters of the checkout's HEAD commit, and a path under
bakar's empty work directory in kas's line means a kas file declares a
repository by a relative path.

The mapping lives in the user-global `~/.config/bakar/config.toml`. Keep it
identical on every host; a remote host needs no config of its own for dispatch:

```toml
[workspaces]
# {release} is the only placeholder
template = "/home/tiamarin/repos/work/peridio-{release}"

[workspaces.releases]
# A per-release entry wins over the template
wrynose = "/home/tiamarin/repos/work/peridio-wrynose"
```

Neither key has a default. A `[workspaces.releases]` entry wins over
`[workspaces] template`, and `~` is expanded in both. A template that uses any
placeholder other than `{release}` is rejected when the config loads, and so is
a `[workspaces.releases]` value that is not a string.

Routing applies to local builds too. Whenever a mapping resolves for the
release, a meta-avocado kas build without `-w` uses the routed workspace as its
workspace and `KAS_WORK_DIR`, wherever the kas file's checkout lives. The
generated wrapper declares `meta-avocado` at the checkout's absolute path, so
kas reads your checkout and not the workspace's own `meta-avocado`. An overlay
that names `meta-avocado` itself, as `kas/feature/tpm.yml` does to add a layer,
cannot move it: when the checkout is not the workspace's own clone, bakar
merges a small pin file, which declares only the checkout's path, after the last
overlay in the build's dump, and the layers the overlay adds still apply. The
reuse policy's classification dump merges the same pin whenever it merges
overlays; the dump that reads the release merges none and needs none. The build
on the host runs the copy of your `bakar`, so such an overlay benefits without an
update there; a host that falls back to its own `bakar` needs this version first.
A routed path that does not exist stops the build with exit 2
before any kas command
runs. With no mapping for the release, a local build resolves its workspace as
the parent of the `meta-avocado` main checkout. For a local build `-w` always
wins.

`-w` names a local workspace: bakar checks it on the machine you run it on and
changes into it, so a path that exists only on the build host fails there with
`workspace does not exist or is not a directory` (exit 2). With `--on`, `-w` is
the routed workspace that is passed on to the remote build, not a directory the
build runs in locally: a meta-avocado or layer-repository `--on` build ignores
the local workspace and always builds in the workspace its release maps to on
the host. A `-w` naming a different workspace than that one is refused with
exit 2 before any ssh command runs, and the refusal names the routed path; drop
`-w`, or point it at the routed path when that path also exists locally.

bakar does not create release workspaces. Create one once per host with the
commands the missing-workspace refusal prints (see
[Refusals and fixes](#refusals-and-fixes)).

### Repository reuse policy

A release workspace is shared by every checkout and worktree that builds that
release. kas moves every clean existing repository to its pin whenever it sets
up repositories, so two worktrees with different pins would keep moving the
shared clones under each other. The reuse policy stops that.

`BAKAR_REPO_POLICY=reuse` is the default whenever routing resolves a workspace,
for local and dispatched builds alike; dispatch always forwards it to the remote
build. Before the kas dump, the build host classifies each pinned repository
that has a `url:`:

| State | Condition | What the build does |
|-------|-----------|---------------------|
| frozen | the checkout exists, sits at its pin and is clean | the overlay sets `url: null`, so kas performs no version-control operation on it |
| missing | no checkout exists | left to kas, which clones it at its pin |
| side | the checkout is on another commit or has local changes | the overlay points the repository's `path:` at `<workspace>/.bakar/pins/<repo>/<commit12>`, which kas clones from the pinned URL; the shared clone is never moved |

The overlay is written to `<build dir>/avocado-reuse.yml` and merged after every
other overlay; for a checkout the workspace does not own,
`<build dir>/avocado-pin.yml` follows it. Every
side checkout the build uses prints one line,
`side checkout <repo> at <commit12>: <path>`, and one that already exists from
an earlier build carries a `(reused)` suffix, so the second and later builds
print `side checkout <repo> at <commit12>: <path> (reused)`. An existing side
checkout that is clean at its pin is reused as is; one with local changes or another
HEAD fails the build, naming the path. A repository with a `url:` but no
`commit:` pin also fails the build, because kas would move the shared clone to a
branch tip. Under `reuse` the "does not contain commit" retry with
`--skip repos_checkout` is not attempted, so the original kas error stands.

kas applies a `patches:` entry only where it may run version control, which the
policy denies it on a clone it freezes with `url: null`. A repository with a
`url`, a `commit:` pin and at least one non-empty patch entry therefore blocks
the build, before kas runs, when its clone is frozen or an existing side checkout
of it is reused; the refusal line says it "carries kas patches that the reuse
policy would leave unapplied". A null or empty entry does not count. A missing
clone and a new side checkout are left to kas, which clones and patches them on
the first run; after that the patched clone or side checkout stands past its pin,
so later builds take a side checkout or are refused by the existing not-at-its-pin
blocker. The ways out are to move the patches into a recipe or bbappend in the
layer or, for a local build, to set `BAKAR_REPO_POLICY=kas`; a build dispatched
with `--on` always runs under the reuse policy. The pre-dispatch check reads only
the entry kas file, so a patch that an overlay adds is refused by the host's own
build after the delivery. `bakar drift` and `bakar sync` treat it like any other
refused clone (see [drift.md](drift.md) and [sync.md](sync.md)).

`bitbake` and `openembedded-core` normally never take a side checkout, because
the build puts `<workspace>/bitbake/bin` first on `PATH` and oe-core finds
bitbake as a sibling. The exception is host mode, the default: when `bitbake`
is frozen (clean at its pin) and `openembedded-core` is the repository that
diverged, `openembedded-core` takes a side checkout and bakar creates a
`bitbake` symlink beside it, under `<workspace>/.bakar/pins/openembedded-core/`,
pointing at the frozen clone, so the side checkout's sibling bitbake is that same
clone. An existing entry at that link that resolves elsewhere is never replaced
and fails the build. A diverged `bitbake` always blocks, as does a diverged
`openembedded-core` when `bitbake` is not frozen or the build runs in container
mode.

Every bakar session that builds, shells or dumps under the `reuse` policy holds
`<workspace>/.bakar/repos-in-use.lock` shared for its whole run, from before
classification until the process exits, so those sessions never block each
other. `bakar sync` takes it exclusively without waiting, so a sync never moves
a clone under a live build or shell; a session that starts while a sync holds it
waits, and gives up after 20 minutes naming the lock. A killed session releases
the lock with its process. Only the PTY build path goes further: if the build
front end dies without `--detach` while kas keeps running in its scope, a small
detached `flock` process keeps the lock until the build's own process exits, so a
sync still cannot move a clone under it. This
is separate from the short exclusive
`repos.lock`, which serialises classification through the kas dump. A
repository that cannot be reused is refused once with every blocker listed and,
for the ones sync can move, the `bakar sync` line that repairs them; see
[Refusals and fixes](#refusals-and-fixes).

Set `BAKAR_REPO_POLICY=kas` to opt out and let kas manage the repositories as it
always has, retry included. Any other value is refused, so a typo never hands
the shared clones back to kas. Under `reuse`, a build whose kas file is not inside
a `meta-avocado` checkout prints
`repo policy reuse skipped for <kas file>: not inside a meta-avocado checkout, using the kas policy`
and uses the `kas` policy.

### Worktree build directories

bakar takes a kas file to belong to a meta-avocado checkout when it sits under
a directory named `meta-avocado`, or in a linked worktree whose main checkout
directory has that name. When the enclosing repository has an `origin` remote,
that remote's repository name must also be `meta-avocado`, so a different
repository such as meta-avocado-nonpublic under a directory with that name is
not taken for it. A repository with no `origin` is decided by its directory
name alone. A worktree of a bare repository named `meta-avocado.git` counts,
with the workspace root taken from the directory that holds the bare
repository. A clone of meta-avocado in a directory with another name is not
recognised, so build from a clone or worktree named `meta-avocado`.

A build whose kas file sits in a linked `meta-avocado` worktree gets its own
build directory, named by `[build] worktree_build_dir`. The default is
`build-{stem}-{worktree}`, where `{stem}` is the kas file stem (for example
`raspberrypi5`) and `{worktree}` is the worktree directory name, so
`rpi5-lgpio-feed` builds in `<workspace>/build-raspberrypi5-rpi5-lgpio-feed`.
`{stem}` and `{worktree}` are the only placeholders. Set the value to
`build-{stem}` to share one directory per machine again. A main-checkout build
keeps `build-{stem}`.

```toml
[build]
worktree_build_dir = "build-{stem}-{worktree}"
```

`BAKAR_WORKTREE_BUILD_DIR` in the environment overrides the config value.
Dispatch forwards the dispatching host's template this way, so the remote build
uses the same name. A value arriving through the environment skips the config
loader, so an unsupported placeholder in it is refused when the build directory
is computed.

Each build directory has its own TOPDIR and therefore its own `TMPDIR`. Builds
of the same machine from two worktrees no longer serialize on one bitbake lock
or overwrite each other's generated `avocado-bakar.yml`.

Worktree builds are tested in host mode only: `kas-container` mounts just the
workspace, so a checkout outside it is not visible inside a container build.

### Meta-avocado dispatch

Dispatch settings, all optional:

```toml
[dispatch]
# Where delivered worktrees go on the remote; default <workspace>/.bakar/worktrees
worktree_root = "/home/tiamarin/repos/work/peridio-wrynose/.bakar/worktrees"
# Refuse a snapshot whose uncommitted new files (not in HEAD) exceed this many MiB; default 50
snapshot_untracked_cap_mb = 50
```

The dispatcher resolves everything locally and stops at the first failure.
Every check runs before the first remote write:

1. **Release and workspace** - bakar probes the release from the kas pins and
   maps it through `[workspaces]`. With no mapping, `--on` refuses with exit 2
   before any ssh command. The routed path does not have to exist locally; only
   the remote copy matters.
2. **Kas argument** - every colon-separated segment of the kas argument is
   rewritten relative to the checkout, because the remote build runs from the
   delivered worktree. A segment outside the checkout is refused with exit 2.
   `-w`/`--workspace` is dropped from the forwarded command line.
3. **Look for a copy** - one read-only ssh script over the same non-login bash
   the build uses checks whether a copy of the local `bakar` is there or can be
   installed. An unreachable host or missing key auth fails fast. A missing copy
   is installed after every check below has passed. When no copy is possible,
   bakar checks the host's own `bakar` instead: it must be on the non-login
   PATH, a different `bakar --version` refuses the dispatch unless you pass
   `--yes`, and the capability probe must pass. See [dispatch.md](dispatch.md).
4. **Remote workspace check** - one read-only ssh script checks that the
   workspace exists and that `<workspace>/meta-avocado` is a git repository,
   and reads `<workspace>/openembedded-core/meta/conf/layer.conf`. bakar parses
   `LAYERSERIES_CORENAMES` from that text locally and refuses when it differs
   from the release being built, so a mapping that points at the wrong workspace
   cannot build there.
5. **Commit to deliver** - a clean checkout delivers its HEAD. A dirty one
   (tracked changes, or untracked files that are not ignored) delivers a
   snapshot commit whose parent is HEAD, built through a temporary index file.
   Untracked files that are not ignored ride in the snapshot, with one
   exception: an untracked kas file the named stack does not include is held
   back (see "Held-back kas files" below).
   A file that HEAD holds, that you removed from the index (`git rm --cached`)
   and that is still on disk rides too, with its current content, even when it
   is ignored, because the snapshot starts from HEAD. A submodule or nested
   repository travels as its commit id only: the files of a populated one are
   not delivered, and the dispatch warns and names it.
   Every file whose content the snapshot changes against HEAD is checked before
   the snapshot is made, whether untracked, staged, marked with `git add -N`,
   renamed, or tracked and edited, also when `skip-worktree` or
   `assume-unchanged` hides the edit from `git status`: a name that looks like
   key material refuses the dispatch. Added files that together exceed
   `snapshot_untracked_cap_mb` refuse it too; edits to tracked files do not
   count toward that cap. A committed key file you did not change is not
   refused, and a key that was ever committed travels with the history, so
   rotate it.
   Your branch, index, working tree and stash stack are untouched. The snapshot
   is authored with your git identity, its message is
   `bakar dispatch snapshot of <branch>@<head12>`, and its dates are pinned to
   HEAD's committer date, so dispatching the same dirty tree twice delivers the
   same commit.
6. **Plan** - bakar prints what it is about to add and does not prompt:

   ```text
   dispatch plan -> pc3
     bakar: <version>, to be installed in <copy>; the host's own bakar stays unchanged
     + copy of the local bakar in <copy>, with its lock file beside it
     + worktree <workspace>/.bakar/worktrees/<name>/meta-avocado (created, or moved to the delivered commit)
     + ref refs/bakar/<name>/<commit12> in <workspace>/meta-avocado
     + build directory <workspace>/build-<stem>-<name>
     nothing is deleted on the host
     snapshot of uncommitted changes: no
   ```

   `<name>` is the worktree directory name, or for a main checkout its current
   branch, with every character outside `[A-Za-z0-9._-]` replaced by `-`. The
   build directory follows `[build] worktree_build_dir`, because the remote
   builds from a linked worktree even when you dispatched from a main checkout.
   After the plan, a missing copy is installed, and the copy is then asked for a
   setting before anything else is written. A copy that cannot start, such as on
   a `config.toml` it rejects, stops the dispatch with exit 1 and `the copy of
   bakar cannot start on <host>`; a connection that fails here stops it with
   `could not check the copy of bakar on <host>`.
7. **Push** - `git push` sends the commit to `refs/bakar/<name>/<commit12>` of
   `<workspace>/meta-avocado` on the remote. Each commit gets its own ref; a ref
   is never overwritten and nothing is force-pushed, so every delivered commit
   stays reachable. The receiving side runs as
   `git -c receive.autogc=false receive-pack`: automatic gc is off because it
   would prune unreachable objects and stale worktree records. Shallow updates
   stay off, so a push from a shallow checkout whose boundary commit the host
   lacks is rejected, and bakar prints the `git -C <workspace>/meta-avocado
   fetch` to run on the host before retrying.
8. **Delivered worktree** - the checkout directory is always named `meta-avocado`,
   because the layers' `BBMASK` paths assume it. A remote script takes a per-name lock on
   `<worktree_root>/.<name>.lock`. When `<worktree_root>/<name>/meta-avocado` does not exist
   it first writes the marker text to `<worktree_root>/.<name>.pending`, runs
   `git worktree add --detach` for the commit and writes the marker
   `bakar-delivered.json` (source host, source path, name, commit, snapshot
   flag, delivery time) into the worktree's git admin directory, so the work
   tree stays clean. If the script dies between the add and the marker, the
   next dispatch from the same host and checkout finishes the marker from the
   pending record, but only when the worktree sits at the commit that record
   names. The record is emptied once the marker is written, so a leftover one
   never vouches for a worktree bakar did not place. When the worktree exists,
   bakar moves it to the new commit with `git checkout --detach` only if the
   marker names this host and this checkout path, the tree is clean (checked
   first, so a hand-edited tree at the same commit is refused too), no build
   holds the `bitbake.lock` of any
   build directory in the workspace, and no dispatched build holds
   `<worktree_root>/.<name>.build.lock`. A worktree already at the commit is
   left as is.
9. **Remote build** - the build runs from the delivered worktree with the kas
   path relative to it, under `flock -s <worktree_root>/.<name>.build.lock` for
   its whole run, so a later dispatch cannot move the worktree during the
   doctor or the kas checkout, before `bitbake.lock` exists. Once it holds the
   lock the build checks that the worktree is still at the delivered commit and
   exits 8 with a message in the run log if another dispatch moved it first.
   The remote bakar recognises the linked worktree, takes
   the parent of `<workspace>/meta-avocado` as its workspace and needs no
   config. The environment carries your `BAKAR_*` and `KAS_*` variables except
   `KAS_WORK_DIR`, plus `BAKAR_REPO_POLICY=reuse` and `BAKAR_WORKTREE_BUILD_DIR`
   (the configured template, else the default). The remote build prints the
   side checkouts it creates.
10. **Run-id** - the remote run-id is the earliest run directory in this
    dispatch's build directory created at or after the moment the dispatch
    started, on the remote host's UTC clock; see
    [Remote build, streaming and exit codes](#remote-build-streaming-and-exit-codes).

A query delivers the same way. `getvar --on` runs steps 5 to 8 for its snapshot,
so each distinct snapshot adds the same `refs/bakar/<name>/<commit12>` ref and
detached worktree that a build does, and neither is ever deleted. The only file
a query can remove is a stale lock file whose holder is dead (the kas-shell
family cleanup). See [remote-queries.md](remote-queries.md) for which commands
deliver and which only read.

### Layer-repository builds

A layer repository is a git checkout of your own layer, outside `meta-avocado`,
that carries a kas file building on `meta-avocado`. bakar treats a kas file as a
layer entry when its checkout's origin does not name `meta-avocado` and the file
declares exactly one repository without a `url` that lies in the checkout (the
layer repository: its `path` is absent, resolves to the checkout root, or is a
subdirectory of it such as `meta-board: {path: meta-board}`) plus `meta-avocado`
with a `url`. When the layer repository is a subdirectory, that subdirectory is
the layer kas adds to the build; the entry file is still read from the checkout
root. A repository without a `url` whose `path` points
elsewhere is a local layer: it is ignored, and never makes a file a layer entry
or an error. Main checkouts, linked worktrees and worktrees of a bare repository
all count.

A file in which two or more repositories resolve to the checkout root, or one
that cannot be read as YAML, is refused with the names or the parse error. The
refusal is exit 2 on `--on`, and on a local build when `[workspaces]` is
configured, where the file is routed to a release workspace. A local build with
no `[workspaces]` never routes the file, so it is built as an ordinary kas file
unless `BAKAR_REPO_POLICY=reuse` is set, which stops it with the same error.
`bakar triage` and the build-directory lookup treat such a file as an ordinary
kas file instead of refusing it, and a path that does not exist is never an
entry.

```yaml
# meta-board/kas/board.yml
repos:
  meta-board:
  meta-avocado:
    url: https://example.com/avocado-linux/meta-avocado.git
    branch: wrynose
    commit: 0123456789abcdef0123456789abcdef01234567
```

**Release.** The release is the `branch:` of the `meta-avocado` declaration,
used as written: `wrynose` builds `wrynose`, with no `-avocado` suffix to strip.
A commit-only pin names no release and is refused with exit 2; put a `branch:`
next to the commit. A branch with a slash in it, `.` or `..` is refused too,
because it becomes a workspace directory name. The release maps to a workspace
through `[workspaces]`, as described in [Release workspaces](#release-workspaces).

**Reuse policy.** In a configured release workspace the build runs under the
`reuse` policy, as a meta-avocado build does, and never falls back to the kas
policy. Under any other policy (the default, or an explicit `kas`) a layer entry
is built like any other kas file: in the directory holding it, with `bakar
doctor` parsing it with plain kas rather than the layer reader. Under `reuse`,
bakar classifies every pinned repository before kas runs, reading the `meta-avocado` kas files
at the pinned commit from the workspace clone with `git archive`, so the clone
is only read. Two refusals come from this step, both
before kas runs and before anything is written:

- The pinned `meta-avocado` commit is absent from the workspace's clone. bakar
  does not fetch into a shared clone; the refusal prints
  `git -C <clone> fetch origin <commit>` for you to run. When the workspace has
  no `meta-avocado` clone at all, the refusal says so and names the commit
  instead, because a fetch cannot run in a directory that does not exist.
- An include in the stack names a third repository, other than the layer
  repository and `meta-avocado`, so the release cannot be read without fetching
  it.

Repositories that cannot be reused are refused with the usual blocker list. The
`bakar sync` line does not apply to a layer entry, because `bakar sync` reads
meta-avocado kas files only: the refusal tells you to check out the pin in each
clean clone by hand.

**Dispatch.** `bakar build <layer kas file> --on <host>` routes the build to the
release workspace the dependency's branch maps to on the host, with the
workspace and `KAS_WORK_DIR` requirements of a meta-avocado
dispatch. The layer is delivered as a git commit, never rsynced, into its own
bare repository `<layer_repo_dir>/<layer name>.git` on the host, and checked out
as a linked worktree at `<worktree_root>/<layer name>/<delivered name>/<layer name>`.
The layer name is the repository's name in the kas file, and the checkout
directory carries it rather than `meta-avocado`, because the host recognises a
meta-avocado checkout by a directory of that name. A layer repository named
`meta-avocado` is refused for the same reason. The delivered name is chosen as
for a meta-avocado dispatch. The host builds in
`build-<stem>-<layer name>-<delivered name>`: the dispatch fills that value into
`[build] worktree_build_dir` before sending it, so the plan names the directory
the host uses, whatever its bakar version, and neither two layers delivered
under one name nor a layer and a meta-avocado file sharing a stem share a
directory. A worktree an older bakar left at `<worktree_root>/<layer name>/<delivered name>`
is refused and left for you to retire. The remote workspace's own `meta-avocado`
clone is not pushed to.

`layer_repo_dir` is a setting in the `[dispatch]` table of the user config
(`bakar settings set dispatch.layer_repo_dir <path>`): an absolute path on the
host, defaulting to `<routed workspace>/.bakar/layers`. `~` and relative paths
are refused. See [settings.md](settings.md) and
[config-reference.md](config-reference.md).

**Host requirement.** The copy of the local `bakar` that the dispatch installs
supports layer dispatch (see [dispatch.md](dispatch.md)). Only when no copy can
be used is the host's own `bakar` probed, before anything is written, with
`bakar settings get dispatch.layer_repo_dir`. A bakar that predates layer
dispatch rejects that key, and without the reuse policy it would move the
workspace's shared clones off their pins, so the dispatch is refused and `--yes`
does not override it. Install `uv` on the host so a copy can run there, or update
the host's `bakar`.

**`--dry-run` and `-w`.** `--dry-run` previews a layer entry like a meta-avocado
build; see [Remote dry run](#remote-dry-run). `-w` with `--on` names the routed
workspace that is passed on to the remote build, not a local directory the build
runs in. A `-w` that differs from the routed workspace is refused with exit 2
before any ssh command runs.

### Additive mirror for other build forms

NXP and TI manifest builds, bitbake-setup workspaces, qcom builds and kas files
that are neither in a `meta-avocado` checkout nor layer entries keep the
working-tree mirror. The remote must have the
workspace at the same absolute path as the local machine.

1. **Workspace guard** - an empty, relative, filesystem-root or home-directory
   workspace root is refused before anything runs.
2. **Host preflight** - the same look for a copy as above, with the same
   fallback to the host's own `bakar` and its version check. This form has no
   layer or release-workspace capability probe. A missing copy is installed
   after the plan below, and the copy is then asked for a setting: a copy that
   cannot start, such as on a `config.toml` it rejects, refuses the build
   before anything is mirrored.
3. **Plan** - bakar prints the plan, one additive transfer of the workspace
   root, with no prompt.
4. **Mirror** - `rsync -a` copies the workspace root to the same absolute path
   on the remote, uncommitted edits included. It adds and updates files and
   never removes a path that exists only on the host: a file you removed
   locally lingers on the remote until you remove it by hand, and a stale recipe
   there can still be parsed. A remote path whose type differs from the local
   one (file, directory, symlink) is replaced. A workspace root that is a
   release workspace (it holds `meta-avocado`, or `[workspaces]` names it) is
   never mirrored: a preset, a generated `avocado-bakar.yml`, a kas file at the
   root and a bare `--on` are refused, because the mirror would overwrite the
   host's shared clones; dispatch a kas file inside a `meta-avocado` checkout
   instead. `.git` is
   kept (kas and bitbake read git state for `SRCREV`/`AUTOREV`); build artifacts
   and caches are excluded. Workspace-root outputs are anchored with a leading
   `/` so an unanchored basename cannot also drop a real source directory (for
   example oe-core's `meta/recipes-devtools/ccache/`): `/build/`, `/build-*/`,
   `/*/build/`, `/ccache/`, the package feed `/_feed` and its staging sibling,
   plus the depth-matched `**/tmp/`, `**/sstate-cache/`, `**/downloads/`,
   `**/.venv/`, `**/__pycache__/` and `**/*.pyc`. NFS-mounted shared caches live
   outside the workspace, so they are never in scope. Before it contacts the
   host, bakar looks through what the mirror would send and exits 2, naming the
   files, when one is named like a key (`*.pem`, `*.key`, `id_rsa*`, `.env`,
   `.netrc` and the others a layer snapshot refuses) and is not committed in its
   git repository with the content on disk. An ignored file counts, because the
   mirror sends it too. A key staged in any mirrored repository, submodule or
   linked worktree is refused as well, also when the file is no longer on disk:
   the mirror sends git's object store, where the content stays until git prunes
   it. After unstaging the key, `git gc --prune=now` in that repository removes
   it, also from a pack (`git prune` alone does not), but drops every other
   unreachable object there too, also work you could still recover. bakar does not
   find a key that was unstaged without that, stashed, or committed once: it
   still travels with the objects, so rotate it.

   An unlocked git-crypt repository is refused too, because its key lies in the
   git directory (`git-crypt/keys/`) and would be copied to the host. Run
   `git-crypt lock` in it (`git-crypt lock --all` when it has named keys), or
   move it out of the workspace; a locked repository is mirrored with its files
   encrypted. A host that received a git-crypt key from an earlier mirror keeps
   it, because the mirror never deletes: remove `git-crypt/keys/` from that
   repository's git directory on the host, and rotate the key if you do not
   trust the host. `KAS_REPO_REF_DIR` is not forwarded: it names a
   directory of the dispatching machine.
5. **Remote build** - the build runs from the directory you invoked it from, as
   described below.

Both transfers bound the ssh they start with keepalive and connect timeouts so a dead link ends the call instead of hanging it. When you set `GIT_SSH_COMMAND`, `GIT_SSH` or git's `core.sshCommand`, `bakar build --on` uses that command for the layer push unchanged and the keepalive and connect bounds do not apply to it. When you set `RSYNC_RSH`, the working-tree mirror uses it unchanged for the same reason.

### Remote build, streaming and exit codes

1. **sccache-dist off by default** - the remote build runs with
   `BAKAR_SCCACHE_DIST=0`, so a node that is normally an sccache-dist server
   runs as an independent worker (local ccache plus shared sstate) rather than
   re-coupling to the cluster. Pass `--sccache-dist` to opt back in; the
   forwarded flag wins over the env default. The remote command is delivered as
   a script over stdin to `ssh <host> bash -s`, because the remote login shell
   is fish, which mangles a naive `ssh <host> '<cmd>'` or `bash -lc` invocation.
2. **Detach** - the remote build runs under a transient
   `systemd-run --user --unit=bakar-dispatch-<timestamp>` unit, not as a child of
   the ssh session. A child dies with the session: when the local dispatcher was
   killed, sshd sent SIGHUP and took a 50-minute build with it. Under a transient
   unit the build belongs to the remote user manager, so a local Ctrl-C, a
   dropped link or a dead dispatcher costs you the log stream and nothing more.
   The unit receives your session PATH with `--setenv=PATH`, because the user
   manager's PATH lacks `~/.local/bin` and `kas` would not be found. On a remote
   where `systemd-run --user` is unavailable (no systemd, no user runtime dir),
   the script falls back to the old coupled form rather than failing the
   dispatch; the build then still dies with the session.

   Detaching holds only while the remote user manager lives. Without lingering,
   systemd stops that manager when your last session on the host ends, taking
   its transient units with it, so bakar checks and prints a hint when the
   remote user has no linger. Enable it once per build host:
   `ssh <host> loginctl enable-linger`. bakar does not enable it for you: it is a
   persistent change to someone else's machine.
   The unit also carries your ssh session's `SSH_AUTH_SOCK`, proxy and TLS
   trust-store variables, which a transient unit would otherwise not inherit;
   without them a `SRC_URI = "git://...;protocol=ssh"` fetch or a fetch through
   a corporate proxy would fail on the detached path only.
3. **Live streaming and run-id** - the build writes to
   `$XDG_RUNTIME_DIR/<unit>.log` on the remote (0700 and per-user, so another
   local user cannot forge the exit-code sentinel that sits beside it) and your
   terminal tails it. Losing that tail does not touch the build; re-attach with
   `ssh <host> tail -F <the log path bakar printed>`. On completion bakar
   prints the remote run-id (the earliest run directory created at or after
   the dispatch started, so a later build in the same workspace is not
   reported) and a copy-pasteable command to inspect the run. After a build
   that ran from a copy under a unit it is
   `bakar triage <run-id> --on <host>`. Without a unit the run is not in the
   host's registry, so it is `ssh <host> <copy>/bin/bakar triage <run-id>`.
   When the host's own `bakar` ran, it is `ssh <host> bakar triage <run-id>`,
   because `--on` can refuse that host.
4. **Exit propagation** - a non-zero remote build exits the local command with
   the same code; the failure message points at the remote triage command. The
   code comes from a sentinel file the remote wrapper writes beside the log, not
   from the ssh session, which exits as soon as the unit starts. Losing the log
   stream exits **75** instead: that is a transport failure, not a build result,
   and the build is still running, so it has to be distinguishable from a build
   that genuinely exited 255.

**Run record for a later pull.** A meta-avocado or layer-repository dispatch
records the kas path it delivered and the remote workspace in the host run's
environment, as `BAKAR_DISPATCH_KAS` and `BAKAR_DISPATCH_WORKSPACE`. They come
from the dispatch, never from your own environment. The remote run-id printed on
completion is what `bakar feed refresh --from <host> --run <run-id>` takes to
copy the build's packages into the local delta feed, and a run dispatched by a
bakar that did not record the two variables is refused there. See
[Pulling a remote build](feed.md#pulling-a-remote-build---from).

Stop a detached build with `bakar stop --on <host> --run <unit or run id>` - see
[stop.md](stop.md).
Ctrl-C on the dispatching terminal does not reach it: the local command exits
130 and prints the stop and triage commands.

With `--on <host> --detach` the dispatcher does not follow the log. Once the
remote unit is launched it polls `bakar status <unit> --json` on the host every
2 seconds for up to 60 seconds, until a run id is registered or the state is
terminal, then prints one JSON handle line on stdout (with `host` set) and
exits 0, or with the remote front-end's non-zero status when it failed before
returning.

When the poll ends with no record, or with state `unknown`, the start is
unconfirmed: the handle is still printed (state `starting`) and the command
exits 3 with `could not confirm the remote build started` on stderr. Exit 3 is
also a code a remote build can return itself, so before re-dispatching, run
`bakar status <unit> --on <host>`: dispatching again would start a second build.

That command, and the `wait` and `status` hints printed for a detached build,
use `--on` when a copy of your bakar runs the build. When the host's own
`bakar` runs it, they are `ssh <host> bakar status <unit>` and
`ssh <host> bakar wait <unit>`, because `--on` refuses a host bakar of another
version.

If the host cannot create a user unit, nothing is built. The remote script does
not fall back to the foreground build for `--detach`; the dispatcher prints
`<host> cannot create a user unit; run without --detach or enable the user
manager there` and exits 2 before any build output. Ctrl-C during the status
poll exits 130 and prints the unit with the `bakar status` and `bakar stop`
commands, because the remote build keeps running. See
[Detached builds](#detached-builds---detach).

With a copy already on the host, a meta-avocado dispatch opens about nine ssh
connections (the look for a copy, the workspace check, the shared-clone pin
check, the copy check, the push, the worktree script, the launch, the log
follower and the run-id discovery); the additive mirror opens six (the look, the
copy check, rsync's own ssh, the launch, the follower and the discovery).
Installing the copy adds one, and so
does creating a layer repository. The fallback to the host's own `bakar` adds the
version check and, outside the mirror, the capability probe. On a high-latency
link, a `~/.ssh/config` entry with `ControlMaster auto` and a `ControlPersist`
window amortizes them onto one shared connection.

### Held-back kas files

A delivered snapshot holds back every untracked kas file that the named stack
does not include, so a stray experiment in the checkout cannot change what the
host builds. A kas configuration is a YAML file of at most 1 MiB whose root has a
`header` mapping with a `version`. The stack is the files you named (the
colon-joined overlay form `base.yml:overlay.yml`), every file they include
transitively, and the `<stem>.lock<suffix>` sibling of each. Everything else
untracked still rides: only kas configurations outside the stack are held back.

- **Deliver a held-back file** by naming it in the stack, for example
  `bakar build base.yml:my-overlay.yml --on pc3`.
- **Keep any other file out** with `.gitignore` or the checkout's exclude file
  (`.git/info/exclude`); an ignored file that HEAD does not hold is never
  delivered. Ignoring does not keep out a file HEAD holds, also after
  `git rm --cached` (see step 5 above).
- **The plan names what was held back.** The dispatch plan (and `--dry-run`)
  prints `untracked kas files the stack does not include, not delivered:`
  followed by up to 20 paths and `and N more` when there are more. A query
  (`getvar`, `show` and the other `--on` inspection commands) prints the same
  line on one row on stderr, so stdout stays clean.

### Remote dry run

`bakar build <kas> --on HOST --dry-run` previews a meta-avocado dispatch without
creating anything. It runs every read-only check a real dispatch runs: the
snapshot checks (the cap on uncommitted new files, key material, the delivered name), the
ssh look for a copy of your `bakar`, the release workspace check and the
shared-clone pin check. A missing copy is only named in the plan and nothing is
installed (see [dispatch.md](dispatch.md)). A copy already on the host is also
asked for a setting, so a configuration it rejects refuses the preview; a copy
that is not installed yet cannot be checked this way. The check of the host's own `bakar`
version (`--yes` overrides a mismatch as usual) and its capability probe run only
when no copy is possible.
It then prints the dispatch plan (the delivered worktree, its ref, the
bookkeeping files and the build directory), the side checkouts the host build
would use, whether a snapshot of uncommitted changes would ride along and the
untracked paths it carries, and one pin line per repository,
`<repo>: <frozen|missing|side|invalid>, HEAD <commit12>, pin <commit12>, <clean|dirty>, pin commit <present|absent>`.

```bash
# Preview the dispatch, pin states included, without touching pc3
bakar build meta-avocado/kas/machine/qemux86-64.yml --on pc3 --dry-run
```

The exit code is 0 when a real dispatch would pass its checks, after printing
`dry run: nothing was pushed or created on <host>`. It is 1 when a check refuses,
for example blocking repositories, which print after the pin table; every
refusal in the table below applies unchanged. No git object, ref, worktree, lock
file or build directory is written, locally or on the host. The ref line for a
dirty checkout reads `refs/bakar/<name>/<snapshot of HEAD <commit12>, computed at
dispatch>`, because the snapshot commit is not built.

A layer entry (see [Layer-repository builds](#layer-repository-builds)) gets the
same dry run: it runs the same checks, prints the plan with the bare repository
and delivered worktree it would use, and writes nothing locally or on the host.

Three combinations are refused with exit 2 before any ssh: `--on` with
`--dry-run-script` (run the dry run locally), `--dry-run` with `--detach`, and a
remote dry run of anything other than a meta-avocado kas build or a layer entry.

### Refusals and fixes

The routing, preflight, workspace, pin check and delivery refusals happen before
the first remote write. The worktree refusals come after the push, so the pushed
ref and its objects stay on the remote; the next dispatch of the same commit
reuses them. The last refusals come from the build itself, before kas touches the
workspace.

A repository that cannot be reused is refused once, however many there are. The
refusal names every blocking repository on its own line,
`<repo> (<path>): <reason>; HEAD <commit12>, pin <commit12>, clean or dirty, pin commit present or absent`.
When at least one blocker is a clean clone off a full 40-hex pin, it prints the
`bakar sync` line that moves the clean clones to their pins (see
[sync.md](sync.md)); the line is shell-quoted, so it can be pasted as is.
Blockers `bakar sync` leaves alone (a dirty clone, a dirty side checkout, an
entry with no usable pin, a pin that is abbreviated or a SHA-256 commit id,
which sync never moves to, and a repository whose kas patches the policy would
leave unapplied) are named on a
`bakar sync leaves these alone, so fix them by hand:` line, and when every
blocker is of that kind there is no `bakar sync` line at all. Repositories that
would take a side checkout are listed on a final `Using side checkouts:` line.

The same refusal comes from two places. The pre-dispatch pin check runs on your
machine and reads the host's shared clones over ssh with `rev-parse`, `status`
and `cat-file` only, using the rules the host build applies. It refuses before
anything is pushed or created on the host, and its `bakar sync` line is
`bakar sync <kas> --on <host>`. It pairs `openembedded-core` with `bitbake` by
the host's own precedence applied to what dispatch forwards: `--container` in
the forwarded arguments means no pairing, otherwise `--host` pairs, otherwise a
truthy forwarded `BAKAR_CONTAINER` (`1`, `true`, `yes` or `on`) means no
pairing, and with none of them it pairs as the host-mode default does. The build
on the host runs the same check again, because the shared clones can change
between the two, and because only the host's own workspace or user
configuration can still select container mode there, which the pre-dispatch
check cannot see. For a
dispatched build that fails only in the host build, for example on the pins of a
colon-joined extra kas file the pre-dispatch check did not cover, the in-build
refusal's `bakar sync` line is `bakar sync <kas> -w <workspace>`, naming the
host's delivered worktree path and the build's workspace, with no `--on`: run it
on the host, for example with `ssh <host> bakar sync ...`, or adapt it to the
release workspace's own kas file.

| Message (abridged) | Cause | Fix |
|--------------------|-------|-----|
| `--on for meta-avocado builds needs [workspaces] template in the bakar user config` | no `[workspaces]` table, or no template and no `[workspaces.releases]` entry for this release; a layer-repository dispatch gets the same message (exit 2) | add `[workspaces] template` or a `[workspaces.releases]` entry |
| `Cannot route <kas> to a release workspace: the merged kas config has no openembedded-core pin`, `...has no branch:`, `...does not end in '-avocado'` | the release cannot be read from the pins (exit 2) | pin `openembedded-core` with `branch: <release>-avocado` |
| `Cannot route <kas> ...: the openembedded-core pin names release 'x' but AVOCADO_YOCTO_SERIES is 'y'` | the kas tree contradicts itself (exit 2) | fix the pin or the variable |
| `Cannot route <kas> ...: <kas> includes files from repositories other than its own checkout (<repos>)` | a kas include names a repository other than `meta-avocado` (exit 2) | include only files from the checkout |
| `Release workspace <path> for release 'x' does not exist` | local build only: the routed path is missing (exit 2); other commands print a dim note and use the unrouted workspace | create the workspace, fix `[workspaces]`, or pass `-w` |
| `cannot dispatch: kas file '<segment>' is outside the meta-avocado checkout` | a kas segment would not exist in the delivered worktree (exit 2) | keep every kas file and overlay inside the checkout |
| `the meta-avocado dependency has no branch:, and a commit-only pin cannot name a release` | a layer entry pins `meta-avocado` by `commit:` alone (exit 2) | put a `branch:` naming the release next to the commit |
| `the meta-avocado dependency branch '<x>' cannot be used as a workspace directory name` | the branch contains a slash or is `.` or `..` (exit 2) | use a branch named after the release, such as `wrynose` |
| `<entry> declares N repositories without a url (<names>)` | the entry is ambiguous: two or more repositories without a `url` resolve to the checkout root (exit 2 on `--on` or with `[workspaces]` configured) | leave only the layer repository without a `url`, or give the others a `path` outside the checkout |
| `commit <sha> of meta-avocado is not in <clone>; bakar does not fetch into a shared clone` | the pinned `meta-avocado` commit is absent from the workspace's clone on the machine running the build | run the printed `git -C <clone> fetch origin <sha>` |
| `the workspace has no meta-avocado clone at <clone>, so the pin <sha> of meta-avocado cannot be read` | the routed workspace has no `meta-avocado` directory on the machine running the build | create the clone there at the release branch |
| `<entry> includes files from repositories other than <layer> and meta-avocado (<repos>)` | a layer entry's include stack names a third repository (exit 2) | include only files from the layer repository and `meta-avocado` |
| `could not probe the bakar on <host>` (`ssh exit 255`, or `no answer within 60s`) | no copy could be used, and the capability probe of the host's own bakar lost the connection or got no answer in time (a build exits 1, a query 2; `--yes` does not override it) | fix ssh to the host, or retry a slow one |
| `could not confirm that the bakar on <host> supports layer-repository dispatch (exit N): ...` | no copy could be used, and the probe of the host's own bakar failed: it does not know `dispatch.layer_repo_dir` (older than layer dispatch) or has a broken config; an older bakar would build the layer entry with the kas policy and move the shared clones (exit 1; `--yes` does not override it) | install `uv` on the host so a copy can run there, or update bakar on the host |
| `remote preflight failed for <host>` | host unreachable or no key auth; or no copy could be used and there is no `bakar` on the remote non-login PATH | fix ssh; for a missing `bakar`, fix the reason given for the copy (see [dispatch.md](dispatch.md)) or install bakar on the remote |
| `bakar mismatch: local '...' vs remote '...'` | no copy could be used, and the host's own bakar is a different build | fix the reason given for the copy, or pass `--yes` to run the host's own bakar, which is your decision |
| `bakar could not use a copy of itself on <host>: <reason>` | follows a refusal of the host's own bakar and says why no copy was possible: a missing `uv`, `flock`, `base64` or Python version, a failed install, and so on (see [dispatch.md](dispatch.md)) | fix the reason named |
| `bakar: the copy <dir> is gone; run the command again`, or `bakar: the copy <dir> cannot be locked, an install or a prune may hold it; run the command again` | the copy was removed, lost its Python or `bin/bakar`, or was held by an install or a prune when the remote command started (a build exits 11 or 12, a query exits 2) | run the command again; a missing copy is installed again |
| `the copy of bakar cannot start on <host> (exit N); nothing was delivered: <stderr>` (a mirrored build says `nothing was mirrored`) | the copy is there but cannot answer, usually because it rejects the host's `config.toml` (exit 1) | fix what the stderr lines name on the host |
| `could not check the copy of bakar on <host>` (`ssh exit 255`, or `no answer within 120s`); `nothing was delivered` or `nothing was mirrored` | the connection failed or the host did not answer at the check of the copy (a build exits 1, a query 2) | fix ssh to the host, or retry a slow one |
| `remote workspace check failed: the release workspace <ws> does not exist on <host>` | no workspace on the remote | run the printed one-time commands on the host: `mkdir -p <ws>`, `git clone --branch <release> <meta-avocado origin URL> <ws>/meta-avocado`, `env KAS_WORK_DIR=<ws> kas checkout <ws>/meta-avocado/kas/machine/<machine>.yml` |
| `remote workspace check failed: <ws>/meta-avocado on <host> is missing or is not a git repository` | the workspace has no `meta-avocado` clone | clone it there at the release branch |
| `remote workspace check failed: <ws>/openembedded-core/meta/conf/layer.conf on <host> is missing or unreadable`, or `...declares no LAYERSERIES_CORENAMES` | the workspace was never checked out | run `kas checkout` in that workspace |
| `remote workspace check failed: release mismatch: the build needs 'x' but <ws> on <host> declares 'y'` | the mapping points at another release's workspace | fix `[workspaces]` |
| `cannot deliver <checkout>: uncommitted new files in <checkout> total N MiB, above the <cap> MiB snapshot cap` | large files that HEAD does not hold, staged or not, would ride in the snapshot | commit, ignore or remove them, or raise `[dispatch] snapshot_untracked_cap_mb` |
| `cannot dispatch: the name '<raw>' has no usable characters after sanitising`, or `...contains '..'`, or `...ends in '.lock'` / `'.build'` | the worktree or branch name has no character in `[A-Za-z0-9._-]`, or git or a bakar lock file name would reject it (exit 2, before any ssh) | rename the worktree or branch |
| `cannot mirror <ws> to <host>: it is a configured release workspace, ...` or `...it holds a meta-avocado repository whose clone on the host the mirror would overwrite` | `--on` resolved the workspace root to a release workspace, or to a root holding a `meta-avocado` directory, through a preset, a generated `avocado-bakar.yml`, a kas file outside a `meta-avocado` checkout, or no kas file (exit 2) | run `bakar build <kas file inside the meta-avocado checkout> --on <host>` |
| `--clean cannot be combined with --on`, or `KAS_TASK=... cannot be combined with --on`, or `<target> cannot be combined with --on` | the request would delete on the remote: `--clean`, a `KAS_TASK` other than `build`, a clean task in `-t`/`-i`/`BAKAR_IMAGE`/`KAS_TARGET` (exit 2); a `task:` set inside a kas file is user-authored and not inspected | run it on the host with `ssh <host> bakar ...` |
| `-w <path> does not match the release workspace <path> that the 'x' build is routed to on <host>` | `--on` routes by release and `-w` names another workspace (exit 2) | drop `-w`, or point it at the routed workspace if that path exists locally |
| `workspace does not exist or is not a directory: <path>` with `--workspace/-w` named | `-w` is checked on the machine you run bakar on before the dispatch starts, so a path that exists only on the host fails here (exit 2) | drop `-w`; `--on` builds in the workspace the release maps to on the host |
| `N repositories block this build:` (or `1 repository blocks this build:`) followed by one `<repo> (<path>): <reason>; HEAD <commit12>, pin <commit12>, clean or dirty, pin commit present or absent` line per repository, then, when a blocker is a clean clone off a full 40-hex pin, `Move the clean clones to their pins with: bakar sync <kas> --on <host>`, and a `bakar sync leaves these alone, so fix them by hand: <names>` line for the rest | the pre-dispatch pin check classified the host's shared clones by the build's own rules and at least one cannot be served (exit 1, nothing written on the host; `--yes` does not override it) | run the printed `bakar sync` line, which moves clean clones onto their pins, then dispatch again; a repository it lists as dirty or with an absent pin commit is dealt with by hand |
| `the shared-clone pin check on <host> did not complete: <reason>` | the read-only probe over ssh could not observe every repository (a build exits 1; a query exits 2 for a lost host, else 1; nothing written on the host) | fix the host or the connection named in the reason and dispatch again |
| `could not confirm that the bakar on <host> supports release-workspace dispatch (exit N): <stderr>` | no copy could be used, and the probe of the host's own bakar for `dispatch.snapshot_untracked_cap_mb` failed: an older bakar rejects the key and would ignore the reuse policy, a current one with a broken config fails the same way; `--yes` does not override it | read the stderr shown, then install `uv` on the host so a copy can run there, or update or fix the host's bakar |
| `uncommitted files in <checkout> look like key material: ...` | a file that HEAD does not hold, staged or not, a tracked file that differs from HEAD (also when flagged `skip-worktree` or `assume-unchanged`), or one removed from the index and still on disk, is a key by its name; a key left decrypted because its `.gitattributes` filter rule was removed is refused too, and restoring the rule fixes it; a snapshot would put a private key, keystore, certificate bundle, credentials file (`.netrc`, `.git-credentials`, `.pgpass`, `credentials`) or `.env` file into a permanent ref on the host; public keys (`*.pub`) and `.env.example`, `.env.sample` and `.env.template` are exempt | move it out of the checkout, ignore it, or, when it holds no secret, commit it after review; ignoring does not keep out a file that HEAD holds, so restore it, commit its removal or move it out; a key ever committed travels with the history and has to be rotated |
| `bakar: cannot open the build lock <path>` or `bakar: cannot take the build lock <path>` | the remote build guard could not open or take the shared lock on the delivered worktree and refuses to build unguarded (exit 9) | check the lock directory is writable on the host and that its filesystem supports `flock`, then re-run |
| `'[dispatch] worktree_root' must be an absolute path on the host` | the root is relative or starts with `~` (exit 2; the loader refuses it too) | use an absolute remote path |
| `cannot deliver <checkout>: <checkout> has a detached HEAD` | a main checkout on no branch has no name to deliver under | check out a branch, or build from a linked worktree |
| `BAKAR_REPO_POLICY='x' is not a repository policy` | the variable holds a value other than `kas` or `reuse`; the build and the doctor refuse it rather than fall back to `kas` | unset it, or set `kas` or `reuse` |
| `git push failed (exit N); remote build not started.` | git's own message is printed above it | act on git's message |
| `could not place the worktree <path> on <host>: another dispatch of the same name holds the delivery lock` | a dispatch of the same name is still delivering (script exit 3) | wait for it |
| `...: the delivery path exists but carries no readable bakar marker` | bakar did not create `<worktree_root>/<name>/meta-avocado`, or a worktree from before the checkout directory was fixed sits at `<worktree_root>/<name>` (for a layer repository, `<worktree_root>/<layer name>` takes the place of `<worktree_root>` and `<layer name>` that of `meta-avocado`; script exit 4) | move that directory aside by hand, or dispatch from a worktree with another name |
| `...: the delivered worktree belongs to another host or checkout` | the marker names another dispatching host or checkout path (script exit 5) | dispatch under another name, or remove that worktree by hand |
| `...: the delivered worktree has uncommitted changes` | the delivered tree was edited on the remote; the changed paths are listed (script exit 6) | inspect and clean it by hand; bakar never discards changes |
| `--clean cannot be combined with --on` | `--clean` would delete a build directory on the remote (exit 2) | build with `--on`, or run `bakar build --clean` on that host |
| `...: a build is running in the delivered worktree's build directory` | a `bitbake.lock` in any build directory of the workspace is held (script exit 7) | wait for the build, or `bakar stop --on <host> --run <unit or run id>` |
| `N repositories block this build:` (or `1 repository blocks this build:`) with a per-repository `<repo> (<path>): <reason>; HEAD ..., pin ..., ..., pin commit ...` line, ending in `Move the clean clones to their pins with: bakar sync <kas> -w <workspace>` when sync can move at least one blocker (a clean clone off a full 40-hex pin), and `bakar sync leaves these alone, so fix them by hand: <names>` for the others | the build runs under `reuse` and a pinned repository cannot be served; the reasons are `no commit pin` (kas would move the shared clone to a branch tip), `commit pin is not a hexadecimal commit id`, `off its pin or has local changes` (for `bitbake`, or for `openembedded-core` when `bitbake` is not clean at its pin or the build runs in container mode), and `side checkout <path> has local changes or is not at its pin; inspect it by hand, bakar never modifies it` | pin the repository to a commit, move the clean clones with the `bakar sync` line, or inspect the named path by hand |
| `<repo> (<path>): carries kas patches that the reuse policy would leave unapplied; ...` | a repository with a kas patch entry would be frozen, or an existing side checkout of it reused, so kas would skip the patch | move the patches into a recipe or bbappend in the layer; a local build can set `BAKAR_REPO_POLICY=kas` instead |
| `<path> already exists and does not resolve to <path>; bakar never replaces it` | the `bitbake` link beside a paired `openembedded-core` side checkout points somewhere else | inspect it by hand |
| `gave up after waiting Ns for <workspace>/.bakar/repos-in-use.lock: a bakar sync still holds it` | a `bakar sync` held the whole-run lock exclusively for 20 minutes | wait for the sync, then re-run |

### Manual cleanup

Dispatch only adds. Delivered worktrees, `refs/bakar/*` refs and their objects,
side checkouts under `<workspace>/.bakar/pins` and per-worktree build
directories accumulate on each remote, and bakar never removes them. Clean up by
hand on the host. First make sure nothing is building there: no
`bakar-dispatch-*` unit is active and no `bitbake.lock` you are about to remove
is held. The installed copies of `bakar` are the exception: list and remove them
with `bakar dispatch prune HOST` (see [dispatch.md](dispatch.md)).

```bash
ws=/home/tiamarin/repos/work/peridio-wrynose
name=rpi5-lgpio-feed

# Is anything building?
systemctl --user list-units 'bakar-dispatch-*.service'
flock -n -s "$ws/build-raspberrypi5-$name/build/bitbake.lock" true && echo idle

# What dispatch has added
git -C "$ws/meta-avocado" worktree list
git -C "$ws/meta-avocado" for-each-ref refs/bakar/
ls "$ws/.bakar/worktrees" "$ws/.bakar/pins"

# A delivered worktree (git refuses if it has changes) and its bookkeeping files
git -C "$ws/meta-avocado" worktree remove "$ws/.bakar/worktrees/$name/meta-avocado" && rmdir "$ws/.bakar/worktrees/$name"
rm -f "$ws/.bakar/worktrees/.$name.lock" "$ws/.bakar/worktrees/.$name.pending" "$ws/.bakar/worktrees/.$name.build.lock"

# Its refs, one per delivered commit
git -C "$ws/meta-avocado" for-each-ref --format='%(refname)' "refs/bakar/$name/" |
    xargs -r -n1 git -C "$ws/meta-avocado" update-ref -d

# Its build directory
rm -rf "$ws/build-raspberrypi5-$name"

# A side checkout, once no build directory's avocado-reuse.yml names it
grep -l '.bakar/pins/meta-raspberrypi/6295d0b1d51d' "$ws"/build-*/avocado-reuse.yml
rm -rf "$ws/.bakar/pins/meta-raspberrypi/6295d0b1d51d"
```

Remove a worktree before its refs: the worktree's HEAD also keeps its commit
reachable. Objects of deleted refs stay until you collect them yourself,
because dispatch disables automatic gc on push. A plain `git gc` keeps an
unreachable object for two weeks, so a file that must not stay on the host, such
as a leaked key, needs `--prune=now`. Run it only while nothing is being
dispatched to that repository:

```bash
git -C "$ws/meta-avocado" gc --prune=now
```

A layer repository delivery (see
[Layer-repository builds](#layer-repository-builds)) has its own bare
repository and worktrees, so the commands above do not reach it. The paths below
are the defaults; `[dispatch] layer_repo_dir` and `worktree_root` move them.

```bash
ws=/home/tiamarin/repos/work/peridio-wrynose
layer=meta-example
name=my-branch
repo="$ws/.bakar/layers/$layer.git"
root="$ws/.bakar/worktrees/$layer"

# What dispatch has added
git -C "$repo" worktree list
git -C "$repo" for-each-ref refs/bakar/

# A delivered worktree and its bookkeeping files
git -C "$repo" worktree remove "$root/$name/$layer" && rmdir "$root/$name"
rm -f "$root/.$name.lock" "$root/.$name.pending" "$root/.$name.build.lock"

# Its refs, then their objects
git -C "$repo" for-each-ref --format='%(refname)' "refs/bakar/$name/" |
    xargs -r -n1 git -C "$repo" update-ref -d
git -C "$repo" gc --prune=now

# Its build directories, one per kas file stem
ls -d "$ws"/build-*-"$layer-$name"
```

Remove the listed build directories as above, after checking that no
`bitbake.lock` in them is held.

## Feed-ready builds (`--feed-recipe`)

`--feed-recipe <recipe>` builds just the named recipes and still produces what a
package feed needs. It is repeatable. A plain name belongs to the primary
multiconfig; `mc:<multiconfig>:<recipe>` names a recipe of an alternate
multiconfig.

Without it, a leaf build such as `bakar build <kas> --target <recipe>` leaves the
feed incomplete: the `avocado-repo.map` file is written only by the
`avocado-distro` meta-target, and the RPMs of an alternate multiconfig stay in
their own deploy tree. With it, bakar builds `avocado-distro` narrowed to the
named recipes. The meta-target then writes the map and merges the multiconfig
RPMs, including the kernels of a multi-kernel machine, into the primary deploy
tree, so `bakar feed refresh` can publish the result. See [feed.md](feed.md).

The narrowing is a kas overlay, `avocado-feed-ready-<hash>.yml`, written into the
build directory (`build-<stem>` for a meta-avocado kas file). bakar creates that
directory when the first build of a machine, or of a new linked worktree, has
none yet. `--dry-run` previews the overlay name but writes nothing. Naming
`avocado-distro` itself is refused, because the narrowed recipe would wait on
its own build.

```bash
# Build one recipe feed-ready on the remote host pc2
bakar build meta-avocado/kas/machine/qemux86-64.yml --feed-recipe python3-lgpio --on pc2

# A recipe of an alternate multiconfig, plus its companions named explicitly
bakar build <kas-file> \
    --feed-recipe mc:jetson-l4t:linux-noble-nvidia-tegra \
    --feed-recipe mc:jetson-l4t:nvidia-kernel-oot
```

Companion recipes are not inferred. The narrowed build waits on exactly the
recipes you name, so name every recipe that belongs in the feed, as in the
second example.

### Refused combinations

`--feed-recipe` exits 2 before anything runs when it is combined with:

| With | Reason |
|------|--------|
| `--feed` | a narrowed build holds only the named recipes; publish it as a delta with `bakar feed refresh`, not into the shared channel |
| `--cve` or `--sbom` | a feed report needs the full feed |
| `--target` or `--image` | the feed-ready build owns the target |
| `--dry-run-script` | the script would not carry the narrowing check |
| a multi-release preset | the narrowing applies to one release |
| `KAS_TASK` other than `build` | only a build task is narrowed |

It also needs a meta-avocado kas file or a layer entry, because the narrowing
variables exist only in avocado builds. A malformed `mc:` name is refused too.

### The narrowing check

A layer that ignores the narrowing variables would build the full feed while
looking like a narrowed build. So before building, bakar runs one probe query
(`bitbake-getvar` on `avocado-distro`) and compares what `avocado-distro` waits
on with the recipes you named. This adds one extra recipe parse: about 2 minutes
on pc2 before a narrowed build of 4 to 5 minutes (measured on pc2 on
2026-12-09; a measurement, not a promise; a second run took 137 s).
`--dry-run` skips the check.

When the check refuses or fails, nothing is built. The run records exactly one
failed `feed_ready` step whose error carries the whole cause, the build prints
`feed-ready:` followed by the reason, and the message names the probe's capture
files (`feed-ready-probe.log` and `feed-ready-probe.err` in the run directory).
The run ends with a failed outcome, so `bakar status`, `bakar triage` and
`bakar wait` report the same step, the same error text and a failed run (`wait`
exits 1). A local refresh that refuses its publish pair at the probe leaves the
same failed step. On success the run records one successful `feed_ready` step
and a `feed_ready` event with the recipes and the release codename.

### Which layers work

The layer must read the narrowing variables for `avocado-distro`. Wrynose and
scarthgap meta-avocado do so from commit 268e7396 on. A meta-avocado older than
268e7396 hard-codes its six dependencies, so the check refuses it with the
`avocado-distro waits on different entries than requested` reason and nothing is
built. Scarthgap at its current head has been read from the recipe but not yet
built.

The check ignores toolchain entries the layer adds as sysroot dependencies:
names ending in `-native`, `-crosssdk` or `-cross`, with an optional target
suffix (`binutils-cross-aarch64`). On pc2 a wrynose Jetson build with two named
recipes passed the check; the run executed only 4 tasks, all in
`avocado-distro`, and the rest came from sstate, so that run does not show a
cold build time.

## On failure

```bash
bakar triage                        # inspect the most recent failed run
bakar triage 20260601-143022-4321   # inspect a specific run
```

## See also

- [sync.md](sync.md) - sync sources without building
- [doctor.md](doctor.md) - run pre-flight checks standalone
- [triage.md](triage.md) - post-mortem a failed build
- [configuration.md](configuration.md) - env vars and config.toml defaults
- [hashserv.md](hashserv.md) - persistent hashserv daemon auto-started during step 6
- [bitbake.md](bitbake.md#cache-mount-gate) - cache mount gate detail and the live-console failure-detail forwarding
