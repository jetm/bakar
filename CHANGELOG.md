# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- `bakar stop --on HOST --run <unit or run id>` stops exactly the dispatched build it names. When several builds run there and none is named, `bakar stop --on HOST` prints one ready-to-paste stop command for each
- `bakar doctor` warns about a shallow meta-avocado clone, in which local package versions sort by commit hash
- `bakar triage` explains a build that failed because a package version went backwards, and names the way out
- **BREAKING** `bakar drift` compares TI workspaces with their oe-layertool config. A pinned source with no clone is `missing`, and a ref that the clone cannot resolve is `unknown`; both count as drift and exit 1. 0.47.0 had no TI pins to compare
- A meta-avocado or layer repository dispatch with `--on` names each populated submodule or nested repository, in the dry-run plan and in a real dispatch. Its files are not delivered; the dispatch goes on

### Changed

- **BREAKING** `bakar stop --on HOST` no longer stops a lone build that nobody named: on a terminal it asks first, and elsewhere it refuses and prints the command that names the build
- **BREAKING** `bakar stop --on HOST` now exits 2 when it is also given a kas YAML, `-f` or `-w`, which it ignored before. So do `--run` together with `--all`, and `--all` without `--on`
- **BREAKING** A stop now ends a multi-release build: after Ctrl-C, `bakar stop` or `bakar stop --on`, the remaining releases are not started, the summary says so and the command exits 1. One Ctrl-C used to skip to the next release
- **BREAKING** Stopping the unit of a `--detach` or `--on` build now ends the build too, also when the unit is stopped by hand. When the grace period of `bakar stop --on` runs out, tasks that still run are killed, as in a local stop; `--timeout 0` waits for them, unless a second stop or Ctrl-C interrupts the build again
- A `--detach` or `--on` build now stops an idle bitbake server that an earlier build left in the scope it is about to use, instead of using it. A server that `bakar bitbake` or a foreground build left under another scope name is not covered, and a stop does not reach it. Such a server exists only with `BB_SERVER_TIMEOUT` set
- `bakar stop --on` now says before it stops a unit that the whole unit stops, releases it has not started included
- **BREAKING (Python API).** `resolve()` moved from `bakar.config` to `bakar.config_resolve`; `from bakar.config import resolve` now fails
- **BREAKING** The `branch_by_manifest_prefix` key of a vendor definition is removed. Nothing read it; a definition that still has it gets a warning
- **BREAKING** `bakar drift` on a Qualcomm workspace compares each source with the pins of the manifest with its includes resolved, so drift that it reported as clean now exits 1. It exits 2 when no project is pinned to a commit
- **BREAKING** A repo manifest that cannot be read, or that was deleted from a synced tree while the branch and repo URL still match, is now an error. `bakar doctor` blocks `sync` and `build` on it with the file's name and how to restore it, and `bakar drift`, `diff` and `changelog` exit 2 instead of reporting no pins. The block does not apply when the sync will switch the repo URL or branch and the manifest file is unchanged in the checkout, to a build from your own kas YAML, or to a Qualcomm `--skip-sync` build; a manifest check that crashes or times out only warns for the last two
- **BREAKING** A commit in a kas lockfile that begins with `-` is refused
- **BREAKING** `bakar feed mirror` refuses a repository path with a character outside letters, digits and `_+~.-`, with `/` between segments, and a download with no declared size larger than 1 GiB
- `bakar init` takes the database passwords for setting up the central tier from `CENTRAL_HASHSERV_PG_PASSWORD` and `CENTRAL_PRSERV_PG_PASSWORD`; unset, it uses the role name as before and says so when the database is not on loopback. The running services still read theirs from their own environment files
- **BREAKING** `bakar build --on` for an NXP, TI, Qualcomm, bbsetup or other kas workspace, which is mirrored with `rsync`, exits 2 before it contacts the host when the mirror would send a file named like a key that is not committed with the content on disk, ignored files included. `KAS_REPO_REF_DIR` is no longer forwarded to the host. Earlier versions copied such files to the host, and upgrading does not remove them: rotate those keys and delete the copies
- **BREAKING** A meta-avocado or layer repository dispatch refuses a tracked key file that differs from HEAD, also when `skip-worktree` or `assume-unchanged` hides the edit. A query with `--on` then exits 1 and gives the reason: uncommitted key material or new files over the size cap. Only added files count toward the cap
- **BREAKING** `bakar clean-cache --full` exits 2 when the sstate cache lies inside a tree that it removes or empties, such as a build directory or ccache
- **BREAKING** `bakar clean-cache --full` empties the target of a linked build directory that holds a BitBake configuration and keeps the link. Any other non-empty target is kept and the command exits 1, on secondary nodes too
- **BREAKING** A running capture (`getvar`, `inspect`, `graph` and similar), `bakar prefetch` or `bakar shell -c` now blocks `bakar clean` and `bakar build --clean` of its build directory, also before BitBake's lock exists
- **BREAKING** `bakar build --clean --skip-sync` on a TI workspace exits 2 and removes nothing
- **BREAKING** `bakar stop <kas.yml>` acts only on the build directory of that file, also when another build is the only live one
- **BREAKING** Some preset builds move to new output directories: releases of one preset that would get the same name each get a suffix, and a manifest, machine or distro given on the command line or in the environment replaces the preset's in the name. The old trees stay on disk
- **BREAKING** `BAKAR_MANIFEST`, `BAKAR_MACHINE` and `BAKAR_DISTRO` now change what a preset builds, not only its name. A preset used to ignore them
- **BREAKING** A multi-release preset exits 2 when given a manifest or kas file on the command line, or `--on`. A Qualcomm manifest with an NXP or TI preset is refused
- **BREAKING** A `vendors.toml` entry that matches the manifest now supplies the machine, distro, image and branch in place of the built-in defaults, and `default_manifest` when none is given, so a bare manifest build can select another manifest and other values than before. `default_branch` also replaces the branch read from the manifest's file name. Any user setting still wins
- **BREAKING** `bakar settings set` and the config loader refuse an unknown `mold_mode`, a non-finite number, a non-string server address, a directory separator in `worktree_build_dir` and a relative cache directory. The `settings` commands still run on such a file, with a warning, so it can be repaired
- **BREAKING** `bakar changelog <ref>` reads only the configured manifest, or the first lockfile when there is none, and exits 2 naming it when it cannot be read. It no longer takes pins from another file, and refuses a TI layer config at a ref
- **BREAKING** `bakar lock` on a meta-avocado kas file writes `<stem>.lock<suffix>` beside that file instead of in the build directory
- `build.outcome` in the `bakar monitor` JSON has a new value, `interrupted`, for a build that was stopped before it finished with no recorded failure
- A new `config.toml` is readable by its owner only, and concurrent writes keep each other's keys
- **BREAKING (Python API).** The `bakar.feed_*` modules moved into the `bakar.feed` package (`bakar.feed_refresh` is now `bakar.feed.refresh`, and `feed_import` is `bakar.feed.importer`)

### Fixed

- `bakar stop --on` returned while bitbake was still running on the host and held the build lock. It now returns when the build is gone, and exits 1 when part of it survives
- The stop commands printed for an interrupted, lost or refused dispatch now name the build's own unit
- **BREAKING** A meta-avocado or layer repository dispatch with `--on` pushed a private key or another file that looks like key material to the build host when it had been staged but never committed. It is now refused like an untracked one, and the size cap counts staged files too. Upgrading does not remove what was already delivered: rotate such a key, then delete the delivered ref, worktree and objects on the host by hand ([Manual cleanup](docs/build.md#manual-cleanup)). A key that was ever committed travels with the history and has to be rotated
- A second Ctrl-C while `bakar stop` ends a build no longer leaves the build running, and an incomplete stop can be repeated: `bakar stop` now finds a build whose launcher ended while its recorded bitbake server still runs, and `stop incomplete` prints the exact command when a second stop has something to signal
- `bakar stop` signals a survivor only when its recorded boot id, process id and start time still match, never signals a process group whose leader has exited, and no longer counts a process that only names a build's log or lock file, such as `tail -f`, as a bitbake server
- `bakar settings set` refuses values that made every later command fail
- `bakar mirror` works with a relative output directory and never leaves a partial tarball under the final name
- **BREAKING** `bakar diff` reads relative kas file names from the directory you run it in (from the workspace with `-w`) and exits 2 for a missing file. It now resolves a linked kas file to its target, as `bakar build` does, and runs kas in a temporary work directory, so the workspace's clones stay on their commits and a `KAS_WORK_DIR` you set is ignored
- A workspace or toolchain path with a space or a shell character no longer breaks the NXP and Qualcomm environment steps, and no part of it runs as a command
- A kas configuration that cannot be prepared, a workspace lock that is not released in time and a failing toolchain script now end in one error that names the cause, and for a build `bakar status` and `bakar triage` show it
- `bakar sync --revert` says when it ran out of time
- `bakar sched-triage` names a source it could not read, or could read only in part
- `bakar monitor` shows the port of an adopted hash server
- The `sccache-dist` check at build start no longer blames the access token when it could not read the statistics, and the build continues
- `bakar gen-kas` accepts a manifest whose default remote is not declared
- **BREAKING**: a manifest that declares an XML entity is now refused with an error that names the file; replace the entity with its value
- An interrupted dispatch no longer leaves an unreadable marker on the host, which made later dispatches refuse the delivered worktree
- `bakar feed mirror` retries a garbled or cut-short response instead of stopping on it
- `bakar feed refresh` replaces the delta in one step where the filesystem allows it, so a reader never finds it missing, and writes `delta.json` and the recipe map with normal file permissions
- `bakar monitor` says how many lines of the event log it could not read
- Bitbake output, recipe names and commit values that contain square brackets are printed as they are in `diffsigs`, `graph`, `inspect` and `changelog`
- Following a dispatched build no longer loses its exit status when the log does not end in a newline
- Errors quoted from kas, in the pin read of `sync`, `drift`, `feed refresh`, dispatch and `doctor`, mask the passwords in URLs
- `bakar mirror` names a tarball as BitBake looks it up, keeps the URL's user and password out of its name and content, refuses a symlinked destination, and prints the path as it is. Tarballs written by earlier versions can hold the password in both: replace them and rotate it
- Ctrl-C stops a running removal in `clean` and `clean-cache` instead of letting it finish
- A TI workspace whose build configuration was removed is set up again by `sync` and `build`, unless a layer holds commits that no remote has
- `bakar build --preset NAME --on HOST` works for a preset that names a kas file
- The branch of a manifest given with a directory part, and of a preset with a one-element manifest list, is now right
- A stopped or killed build is no longer recorded as successful or shown as running, a finished build counts all its tasks, and the same task in two multiconfigs counts twice
- A reused process id no longer keeps a dead run running, and two releases of one build get different run ids
- A missing `kas` and a broken `.bakar.toml` end in an error message instead of a traceback, and a failed `bakar dump --output` keeps the existing file
- A finished build is no longer failed by an error in its CVE report or in PSI auto-calibration
- `bakar monitor` lists a local hash server or PR service when only the other one is central
- A failed or interrupted `bakar feed refresh` keeps the previous delta
- Values that contain square brackets or `:name:` codes are also printed as they are by `diff`, `drift`, `show` and `triage`, in the report headers of `graph` and `diffsigs`, and for `--format` values

## [0.47.0] - 2026-12-24

### Added

- `bakar doctor` warns when a sysctl restricts the unprivileged user namespaces BitBake uses to cut tasks off the network
- An `--on` command that needs bakar on the host now runs a copy of your local bakar, installed there on first use in a directory of its own, with the same code, dependency versions and Python minor version; `feed refresh --from` does the same and `bakar init` accepts a host that can be given a copy. The host's own bakar is not changed, and it is checked as before when no copy is possible. A copy that cannot start there stops `build --on` before any file is mirrored or delivered. See `docs/dispatch.md`
- `bakar dispatch prune HOST` lists the copies of bakar on a host and, with `--yes`, removes the unused ones
- `bakar feed check --project DIR` reports the packages an avocado project asks for that a feed channel cannot provide
- `bakar feed serve --release R --channel C` serves one channel instead of the whole feed

### Changed

- **BREAKING** After a dispatched build that ran from a copy under a unit, the printed follow-up command is now `bakar triage <run-id> --on <host>` instead of an ssh command that ran the host's own bakar. Otherwise it is still an ssh command, which names the bakar that ran the build
- **BREAKING** `bakar feed sync` and `bakar build --feed` now keep a channel's packages by the channel's own lists and empty its stage afterwards, so deleting the stage no longer resets a repository. Every host that writes the feed needs this version: an older bakar syncing with an empty stage drops the other machines' packages
- `bakar feed sync` now refuses to publish when the published state of a channel shows damage (a truncated or checksum-mismatched package, a repository emptied of packages that a snapshot lists, lost metadata, or a dead channel link). A deleted repository directory still counts as a deliberate reset
- The age prune warning of `bakar clean-cache` on `relatime` and `noatime` mounts no longer claims that reused sstate is deleted by its mtime. The mtime tracks last use from OE-core 5.0 on and is the creation date on older releases such as kirkstone
- The `ty` commit hook now fails on warnings, as CI does
- Raised the PyYAML floor to 6.0.5 and moved the `uv_build` requirement to 0.14
- Added tests that run the linker timing wrapper against a stub linker

### Removed

- Removed the unwired functions that consolidated several build trees into one feed, other unused helpers, unread `WorkspaceState` and `BspModel` fields, and comments that still named the container's `/work` paths

### Fixed

- The stderr log of the sccache daemon bakar starts is now readable by its owner only, and a log left by an earlier version is replaced at the next start. sccache writes config errors into it, and those quote passwords and tokens
- **BREAKING** `bakar sync` and `bakar build` now apply a repo URL you set (`BAKAR_REPO_URL`, a vendor entry whose `manifest_regex` matches the manifest, or for NXP `defaults.nxp.repo_url`; `BAKAR_REPO_URL` does not re-point a Qualcomm checkout) to an existing NXP or Qualcomm checkout whose manifest origin differs: `repo init` runs again, which syncs and removes `build/conf`. A value that repeats the built-in default counts as set, so it re-points a fork checkout. With no URL set, a checkout off the default keeps its origin and prints a warning. The doctor `manifest` check, now run for Qualcomm too, reports the difference. A `repo init` that fails, or whose sync fails, is synced again next time. A `--dry-run-script` script keeps the same `.bakar-sync-incomplete` marker, and its NXP `repo init -u` line still carries the configured URL, the default one when none is set
- Task-timing baselines are now stored and read under the machine that was built, so where that differs from the configured machine the baselines start over and the old file is no longer read. The error report, the journal records and the artifacts line name the built machine too, `bakar insights` and `bakar stop` use the machine recorded with the run, and the command a failed `--cve` report prints repeats your whole kas stack, with `KAS_MACHINE=` when needed
- **BREAKING** A kas file build's machine is now resolved the same way by every command: `--machine`, else an exported `KAS_MACHINE`, else the last file of the `a.yml:b.yml` stack that names one, else the configured value. `--machine` is passed to kas as `KAS_MACHINE` by `bitbake`, `clean-recipe`, `rebuild`, `getvar`, `inspect`, `graph`, `diffsigs`, `stress-parse` and `prefetch` as well; `dump`, `layers` and `show` have no such option and follow an exported `KAS_MACHINE`. A preset release reports the machine its kas files name over the preset's. Manifest builds are unchanged
- `bakar clean-cache` refuses a relative or `${...}` `ccache_dir` setting, which it would resolve against the current directory: the full reset deleted that directory. A typed `--ccache-dir` still works with the age prune
- `bakar build --dry-run` no longer changes anything: a manifest or preset build runs no sync and no setup and prints what a real build would run, no run record is left in the build directory (so no run id is printed), and the pre-flight checks run read-only. `shared-mounts` does not test write access or clock skew, `bitbake-locks` removes no stale lock, the uninative checks delete and publish nothing, and `kas-yaml-syntax` fetches and checks out no repository, leaving includes from other repositories unread; a kas file checked through the meta-avocado wrapper is skipped. The `--dry-run` help text no longer says it regenerates YAML
- `bakar sync --dry-run` follows the workspace state for TI as well, prefixes each command with its directory, and prints `(already synced)` when no sync would run
- A TI `bakar sync` or `build` now syncs and runs setup when the requested config differs from the recorded one, without `-r`. The upstream layertool script ignores a failed fetch, merge or checkout, so check the layers after a switch; commits made on a detached HEAD stay only in the reflog
- A first TI sync now runs setup, and a TI script or setup step that failed is run again by the next `sync` or `build`
- An NXP checkout missing a `.git` for a manifest project that `.repo/project.list` selects (any pinned project without that file) is now synced instead of passing as synced
- An NXP layer that follows a tag or a branch, is listed in `.repo/project.list` and has an absent or empty directory now forces a sync instead of passing as synced. A plain copy, a symlink or an unreadable directory in its place does not. The forced sync covers the whole tree, so one missing layer can make it overwrite a plain copy of another layer
- A Qualcomm sync now warns, naming each layer whose `HEAD` or local branches hold commits that no remote ref, tag or manifest revision contains; the sync still runs. Its repository count is no longer zero
- For Qualcomm, `disk-free` measures `qcom/` once it exists, and the thread override check, the sstate hash-leak check, `bakar report` and `bakar graph` read the build directory (`build-<distro>`) instead of `build/`
- A cluster-wide uninative ceiling mismatch now blocks even when this node cannot publish its record, and an unlistable record directory is reported. The record directory is now mode 1775 (3775 when it already has the setgid bit) instead of 0755, so the nodes need a shared group. A stale record owned by another user is removed by that user or by the directory's owner
- The age prune of `bakar clean-cache` exits 2 without deleting anything when the sstate setting from the environment or the configuration is relative or holds a `${...}` variable; a relative `--sstate-dir` is still accepted. `--full` also refuses a download directory inside the sccache-dist toolchain or build directories
- An empty `SSTATE_DIR` or `DL_DIR` no longer reaches a build or the TI setup step; the configured value applies instead
- The password of a scheme-less `user:secret@host` endpoint (`BB_HASHSERVE`, `BB_HASHSERVE_UPSTREAM`, `PRSERV_HOST`, the scheduler URL) is now masked in the dry-run preview and script, a run's `env.txt`, `bakar monitor`, `bakar cluster-info`, the `sccache-dist` check and the cluster warning. A scheduler URL that cannot be parsed, or a host name that cannot be encoded, is reported as a failed check or a down endpoint without a traceback
- The errors and warnings of the `sccache-dist` check at build start no longer show the password of the scheduler URL, whether it comes from the bakar configuration or from the sccache config file, with or without a scheme. When sccache cannot load its config file, its error quotes that file, so the check now shows only the line and column, as do the cluster warning before a build, the build screen, `bakar monitor` and `bakar cluster-info`
- **BREAKING** The `sccache-dist` check of `bakar doctor`, which also runs before a build and in `bakar init`, now blocks when `sccache --dist-status` cannot load its config file or start its server, and warns on any other non-zero exit. It passed before, although nothing would be distributed
- When sccache cannot start its server, for example because it rejects the cache endpoint, its error can quote that endpoint with its password. The `sccache-dist` check at build start, the cluster warning before a build, the build screen, `bakar monitor` and `bakar cluster-info` now name the command that shows the error instead of printing it
- `bakar init` no longer shows the password of a hash server, PR service or scheduler endpoint typed without a scheme, and a stored password is shown masked at its prompt, where Enter keeps it. It refuses a value whose credential is the `***` of masked output, such as `ws://***@host:8686` from a replayed command line, and a `central-node.bind_host` that contains `@`
- **BREAKING** A credential in `prserv_host`, or in a `bb_hashserve` that does not start with `ws://` or `wss://`, is now refused by `bakar init` and fails the central endpoint checks of `bakar doctor` without a probe, blocking in cluster mode, because BitBake cannot parse it
- `bakar doctor`, `bakar init` and `bakar monitor` now probe a hash server or PR service endpoint that holds a credential by its host and port only, so the password no longer reaches the name resolver. In cluster mode a `ws://` or `wss://` hash server URL with a credential and a loopback address now gets the loopback warning
- An NXP or Qualcomm `repo sync` that fails or is interrupted without a `repo init` before it is now run again by the next `sync` or `build`, instead of passing as synced
- **BREAKING** `bakar clean-cache --full` now exits 2 before removing anything, in a dry run too, when the download directory is or lies inside the sstate directory, the ccache directory or an sccache client cache directory, also through a symlink, and when the sstate setting (`--sstate-dir` included) is relative or holds a `${...}` variable. A relative or `${...}` download directory now always refuses `--full`
- **BREAKING** `bakar build <kas file> --machine X` now builds X, passing it to kas as `KAS_MACHINE`. The flag was ignored by kas before, so a command that passes another machine than its files name now builds that machine
- A Qualcomm sync that changes the manifest or branch now runs setup again afterwards
- **BREAKING** The `disk-free` check now measures the cache directories the build uses: a non-empty `SSTATE_DIR` or `DL_DIR` wins over `sstate_dir` or `dl_dir` in the configuration, which used to win
- `bakar build` and `bakar sync` now read a Qualcomm workspace's state from `qcom/`, so a changed manifest or branch runs `repo init`
- `bakar sync --dry-run` now lists `repo init` for an NXP workspace that has no `.repo/`
- The pre-flight checks that run before a `--clean` removal no longer publish this node's uninative ceiling record. They still refuse on a mismatch with a peer
- Before a `--clean` removal, `disk-free` also skips a mount on the same btrfs pool as the removed directory, so a full pool no longer blocks the removal that would free room on it
- With an exported `KAS_MACHINE`, and in a bitbake-setup workspace, a build now records and reports the machine it really built, so `bakar ps`, `bakar triage`, the artifacts path and the CVE report agree with BitBake. Qualcomm keeps the configured machine
- `bakar feed refresh` names its target after the built machine and takes the release and channel from that machine's testdata, and the description a `refresh --from` reads uses the machine recorded with the run
- The `bakar feed sync` command printed after a failed `build --feed` publish now starts with `KAS_MACHINE=<machine>` when the kas file it names does not name the built machine
- The central hash server and PR service checks of `bakar doctor` mask an endpoint's credential, also when the endpoint has no scheme
- `bakar sched-triage` now reads IPv6 server addresses, so an IPv6 cluster is no longer undercounted
- The version check of an `--on` command compared the `bakar` found first on `PATH` instead of the one that is running, so a bakar started by its full path could hide a real mismatch with the host
- **BREAKING** A `--on` query that delivers your checkout first (`getvar`, `dump`, `inspect`, `graph`, `diffsigs`, `show`, `layers` and `bitbake --task listtasks`) now exits 2 when ssh fails or times out before the command runs, and 1 for any other refusal during the delivery. It passed on git's 128 for a failed push and 3 to 7 from the host's worktree script, and exited 1 for a connection lost at the workspace or pin check. A host that answers a delivery check too late is no longer reported as an ssh exit status
- A read-only `--on` query no longer says ssh failed when the host only answered too late
- The `wait` and `status` hints of a detached `--on` build that the host's own bakar runs are now `ssh <host> bakar ...` commands. They named `--on`, which refuses a host bakar of another version, the case `--yes` accepts
- **BREAKING** `bakar clean-cache --full` now exits 2 before doing anything, in a dry run too, when a directory it would empty or remove is the filesystem root, the home directory or an ancestor of it, a workspace root or an ancestor of the current workspace, when a directory flag is empty or `.`, or when `BUILD_DIR` names a non-empty directory that is not recognisably a build directory, such as a poky checkout or a BSP root (name such a directory with `--build-dir` to remove it anyway). A symlinked ccache directory is still checked at its own step. The confirmation prompt lists every step of the reset, and a relative build directory is made absolute, so a secondary node acts on the same path
- **BREAKING** The age prune of `bakar clean-cache` now refuses an unsafe `SSTATE_DIR` (the filesystem root, the home directory or an ancestor of it, a workspace root or an ancestor of the current workspace) with exit 2, in a dry run too. It counts only files that are really gone from disk, names where leftovers remain, prints why a ccache eviction failed, and exits 1 when something could not be deleted or evicted. An sstate failure no longer stops the ccache eviction
- **BREAKING** `bakar report` now takes the run's recorded exit code as its status, so it agrees with `bakar status`: a successful run without a build step reads success, and a run that failed after its build step reads failure. A run with no recorded exit code still reads success only when it has a successful build step
- **BREAKING** `bakar clean-cache --sstate-dir ""`, usually an unset shell variable, now exits 2 without removing anything, where the age prune treated it as the current directory
- **BREAKING** `bakar clean-cache --ccache-dir ""` now exits 2 without removing anything, with `--no-ccache` too, where the age prune treated it as the current directory
- **BREAKING** `bakar clean-cache --full` now asks every secondary node for a running BitBake build and refuses with exit 1, before anything is removed, while one builds. It also refuses when a node gives no clear answer within 300 s, or when the nodes cannot be listed (`sccache --dist-status` gives no server list; a slow first query is retried). The checks run again after you confirm, and each node looks once more before it deletes. This host is also scanned right before each local step: a build found before the first one refuses the reset, and one found later skips every step left, the secondary nodes included, and exits 1. A build directory a node cannot remove now counts as a failed reset. `--force` skips the checks for a running build; it leaves out a node name that is not a valid ssh destination, or every node when they cannot be listed, and then exits 1. `SECONDARY_NODES=none` says that there is no secondary node, and a blank value counts as unset. A `/proc` mounted with `hidepid` counts as no answer about a running build. On this host the check now refuses when it cannot read any process, no longer counts an editor or another program that only has a BitBake file as an argument, and no longer takes the value of a Python option such as `-W` or `-X` for the script
- **BREAKING** Variables whose names only begin with `PATH`, `HOME`, `USER`, `SSL_CERT_FILE` or `BAKAR_DL_MIRROR_URL`, such as `USER_TOKEN` or `HOMEBREW_GITHUB_API_TOKEN`, no longer reach a build or a generated script; these five names are now matched whole
- **BREAKING** A `--dry-run-script` script of `build` or `sync` no longer holds credentials (the user name and password of a URL, a `;pswd=` URL parameter, the text after `Authorization:`, or the value of `BB_GIT_SHALLOW_FETCH_EXTRA_OPTIONS` or of a variable whose name contains `PASSWORD`, `PASSWD`, `PASSPHRASE`, `TOKEN`, `SECRET` or `CREDENTIAL`). It takes each from the variable of the same name, or `BAKAR_REPO_URL` for the NXP repo URL, and stops when one is not set. An SSH login without a password stays, also in `ssh+git://`, `sftp://` and `git://` or `gitsm://` URLs with `;protocol=ssh`
- **BREAKING** `bakar clean`, `build --clean` and `sync --clean` now exit 2, removing nothing, when `SSTATE_DIR` or `DL_DIR` (from the environment or the bakar configuration) is the directory to remove or lies inside it, or its path cannot be resolved, is relative or holds a `${...}` variable. `bakar clean-cache --full` does the same for a download directory in a build directory. A value set only in a kas file or in `local.conf` is not seen
- **BREAKING** `bakar build --sbom` now exits 2 for a manifest build, a bitbake-setup workspace and a multi-release preset, which never filtered the SBOM
- **BREAKING** `--dry-run-script` now refuses Qualcomm with exit 2, because a Qualcomm build does not run through kas. `bakar sync --dry-run` now previews the `repo` commands a Qualcomm sync runs
- **BREAKING** `bakar build --detach` and `--on` no longer put forwarded variable values on a command line, where other users of the host could read them. A `systemd-run` that cannot take a variable by name from its environment now refuses a detached build; an attached `--on` build there uses the older coupled launch. A forwarded name that bash cannot export stops the remote script
- Passwords and tokens no longer appear in a run's `env.txt`, in `bakar doctor` check messages, in `bakar cluster-info` output or in the report of a failed `repo` command
- The script of a kas file build, or of a `--skip-sync` build, written by `--dry-run-script` no longer has a sync step
- The `--dry-run` preview of `build` shows those credentials as `***`, and the `sync` preview masks the user name and password of the repo URL
- `--clean` on `build` and `sync` now runs the blocking pre-flight checks that can be judged in advance, and refuses with exit 2 before anything is removed; `bakar build` refuses a `--feed` or `--sbom` request that cannot run the same way. The checks judge the layout that the removal leaves: a link that goes with the removed tree is not followed, low disk space is forgiven only on the device the removal frees, and a broken uninative cache entry that cannot be deleted refuses the clean. In a bitbake-setup workspace a lock with no reliable owner on shared storage also refuses before the removal, and in a preset of several releases a failed clean fails only its release
- With `--clean`, releases of a preset that share a build directory now clean it once per command, so a later release no longer deletes the output of an earlier one
- `bakar clean` and `--clean` now remove a dangling `build/` or TMPDIR link too, and for any link say that only the link was removed, naming the untouched target
- `bakar build --feed` now works for a first build and for a `--clean` build, and publishes under the release and channel that the finished build declares where you typed none. When a typed one disagrees with the finished build, nothing is published, the build still succeeds and the `feed sync` command to run is printed. That command is quoted for the shell and names the built workspace, the refusal before a build names `--feed-release` and `--feed-channel`, and after a failed `--sbom` publish it says that the inventory needs another `build --feed --sbom` run
- The feed's default release and channel, and the check of typed ones, come from the built machine's testdata. An exported `KAS_MACHINE` and the last file of an `a.yml:b.yml` stack that names a machine decide which machine that is. The newest testdata file, not the first by name, is read only when that machine is unknown or has no readable testdata
- The age prune of `bakar clean-cache` keeps the native sstate seed in `SSTATE_DIR/.native-seed/`; `--full` still removes it
- A failed step of `bakar setup`, or of the setup that `bakar init` runs, now ends with one line naming the step and exit status 1 instead of a traceback; the steps before it stay applied. When the privileged script exits nonzero, the line also says that part of it may already be applied. A `sudo` that cannot be started counts as passwordless sudo being unavailable
- A build that is still finishing, or one in a build directory on shared storage with no known owner, is no longer reported as interrupted. A dead build whose process group number now belongs to another process is now reported, and the warning prints paths and step names that hold brackets as written. A run recorded by another host is no longer checked against this host's processes, so a renamed host gets no warnings for runs recorded under its old name, and a dead run no longer counts as live because the calling `bakar` has its pid
- The GitHub rate-limit hint of `bakar triage` no longer tells you to set a token in `BB_GIT_SHALLOW_FETCH_EXTRA_OPTIONS`, which has no such setting
- **BREAKING** `bakar graph` now exits 1 on a `task-depends.dot` that is empty or cannot be parsed in `text` and `json` output, instead of reporting no dependencies and no cycles; an unparsable buildhistory graph drops its section with a warning
- A hash server that bakar starts on a cluster address gives anonymous clients read and report rights only, so they can no longer delete the database; an exported `HASHSERVER_ANON_PERMS` wins (`--detach` forwards it, and `--on` forwards the remote session's own value), and a BitBake older than 2.8 ignores the restriction. A running daemon keeps its old rights: run `bakar hashserv stop` once on each host that shares its server
- A recorded hash server daemon is reused only when it answers on the address the build asks for (a wildcard bind covers every address); one bound elsewhere is left running and named in `hashserv.stderr`. A build that runs without its persistent hash server or PR service now says so and names the log
- The hash server and launch record files are written through a temp file and a rename, so an interrupted write cannot leave them truncated
- NXP and TI builds fetch kernel and U-Boot from the workspace forks that `bakar doctor` checks instead of a `/work` path that existed only in the removed container, and both overlays pass `SSL_CERT_FILE` into BitBake tasks
- Qualcomm builds now keep their event log, write a launch record, and can be found and stopped by `bakar stop`; Ctrl-C is forwarded to BitBake, which keeps its two-stage shutdown, and a third one ends the build, its BitBake server included
- `bakar stop` no longer signals a process group whose number now belongs to another process, and a group that already exited no longer aborts a graceful stop
- `bakar build --detach` now forwards the `BB_*`, `SSTATE_*`, `DL_*`, `NPROC` and `SDKMACHINE` variables a foreground build reads, along with `BAKAR_*` and `KAS_*`
- The traceback of an unexpected exception is now written to the run's console log
- An unconfirmed detached `--on` dispatch now says why, and a failed cluster probe is reported when a build falls back to local parallelism
- A build that was interrupted is now reported at the next build start only, not at every one
- `bakar feed refresh` now excludes a refresh running on another host over NFS, puts back a delta that an interrupted swap set aside, and refuses to render into a leftover tree it cannot remove
- `bakar init` writes its setup prompts and messages to stderr, keeping stdout for payloads
- The age prune of `bakar clean-cache` no longer deletes the hash equivalence and PR databases, or the pid and port files, under `SSTATE_DIR/.bakar/`. The native signature ledger and provenance records there still expire with the sstate they explain
- `bakar build --clean` with `--dry-run` or `--dry-run-script` no longer deletes the build directory
- A second Ctrl-C while a build shuts down no longer removes the launch record while the build still runs, so `bakar stop` can find it
- The linker timing wrapper no longer prints a shell error when its log cannot be written
- An `--on` host that prints bytes that are not UTF-8 no longer ends the command with `UnicodeDecodeError`; they show as replacement characters
- The interrupted-build warning now covers every `build` and `build-*` directory, and Qualcomm builds print it at start
- `bakar feed sync` now creates a machine's missing `target/<machine>-ext` repository and writes `targets.json`
- A snapshot now includes the machine's `-ext` repository with its packages, and keeps a declared repository that the channel has and the build did not produce
- `bakar feed sync` no longer refuses a channel whose only mirrored repositories are complete `-ext` mirrors
- The feed's write check now wakes a sleeping automount instead of reporting it as not writable
- The refusal for a reused clone that is blocked only by kas patches no longer also lists it under "fix them by hand", since no hand edit clears that blocker; it now gives only the advice to move the patches into a recipe or bbappend
- Workspace-wide run discovery now finds Qualcomm builds under `qcom/build-<distro>/runs` and resolves their configuration from the distro in the directory name
- A failed process-group lookup while stopping a remote pull child no longer replaces the timeout or Ctrl-C being handled with a `ProcessLookupError`
- The sweep of stale trash directories now removes ones named with a PID no process can have, such as 0 or an oversized number, instead of leaving them behind
- `bakar feed sync` and `bakar build --feed` now print the warnings a sync returns, and refusals such as a mirrored channel, unreadable published metadata or a full disk are reported as messages instead of tracebacks. A manual `feed sync` also updates the targets index, as the post-build publish does
- `bakar feed status` reports the stage only when it holds files, and says that the next sync of a channel clears its part, since `gc` leaves it alone
- `bakar feed sync` accepts a linked package pool and a repository on another disk, and a broken extension repository of another machine now gives a warning instead of stopping an unrelated sync
- The `--feed-recipe` refusal and the build docs now say that a narrowed build's packages belong in a delta published with `feed refresh`, instead of claiming that they would replace the feed head
- Text from an `--on` host that holds a sequence like `:name:` is no longer replaced with an emoji in the dispatch output

## [0.46.0] - 2026-12-14

### Removed

- **BREAKING** Removed kas-container support; bakar runs kas on the host only. This drops the `--container` and `--host` global options, the `BAKAR_CONTAINER` and `BAKAR_HOST_MODE` environment variables, the config keys `build.container`, `build.host_mode`, `build.kas_container_image` and `host.nofile_soft`, the preset keys `container_image` and `tuning_overlay`, and the docker doctor checks and setup steps. `bakar stop` and `bakar ps` lose their container rows: a launch record naming `container`, or a legacy pidfile, now reads as an unknown launch mode, and `bakar stop` asks you to stop it by hand. Stop any running kas-container build before upgrading: bakar can no longer see or stop one, so a second build in the same tree can take over its lock
- **BREAKING** Moved the user config to version 4. The removed keys are dropped once on first load, workspace `.bakar.toml` leftovers warn as unknown keys, and leftover `container_image` or `tuning_overlay` keys in presets and `container_image` or `kas_container_image` keys in vendor entries are ignored with a warning (vendor `tuning_overlay` is unchanged)
- Removed the `host_mode` key from `step_start` journal events, and stopped passing `BAKAR_SCCACHE_CONF` and `BAKAR_SCCACHE_DIR` into builds
- Removed the container name from the build daemon report in `bakar cluster-info` and its cache JSON, and the `kas_container_image` row from `bakar show`

### Fixed

- **BREAKING** `bakar clean --all` no longer deletes a kas YAML passed on the command line; it removes the build directory, prints that it kept the file, and still removes the generated `kas-<family>.yml`
- `bakar drift` and `bakar changelog` now read the lockfile `kas lock` writes (`<name>.lock.yml` next to the kas YAML, YAML or JSON; a legacy `kas.lock` still works)
- Corrected the `--help` text of `bakar drift` (exit status and lockfile), `bakar bitbake-override` (default action), `bakar feed` (`compose`) and `feed refresh` (`--project`), and `bakar lock` (lockfile name)
- **BREAKING** A failed `bakar shell -c`, `bakar run`, `bakar prefetch` or `bakar stress-parse` is now recorded as failed: `run_end` carries the real exit code, `bakar status` reports the run as failed and `bakar wait` exits 1, where they recorded exit code 0 before. A qemu step that exits non-zero or cannot start under `bakar run`, and a failing `bakar bitbake-override --apply`, now record the failing step too. Scripts that treated these runs as succeeded will see the failure
- **BREAKING** `bakar clean-cache --full` now exits 1 when a reset command fails, on the local node or on a secondary node reached over ssh, and counts a failed reset with the refused nodes. The ssh connection to a secondary node uses `ConnectTimeout=15`
- An `--on` host that holds whitespace or control characters or starts with a dash is refused with a one-line message instead of reaching ssh or rsync, and the ssh and rsync calls end their options with `--`. `bakar clean-cache --full` secondary nodes, `bakar cache push` targets and the `bakar status --on` host go through the same check, and a `cache push` target in `rsync://` form is refused (use `[user@]host:/path`)
- A remote run id, unit name and log marker read back from an `--on` host are validated before bakar prints them in a hint or builds a command from them; a malformed value is refused
- Error text now prints as written: a path or message holding square brackets, such as `[/tmp/x]`, no longer crashes the error printer
- An unparseable kas YAML now exits 2 with a one-line error instead of a traceback
- A pid that is not a positive integer (`-1`, `0` or a boolean) in a feed serve state file, a hashserv pid check or a kas lock no longer counts as a live process or receives a signal. `bakar feed stop` no longer signals every process you own when the serve state holds `-1`
- The feed `latest` pointer, the feed targets index and the feed serve state are written through a temp file and a rename, so an interrupted write cannot leave a truncated file
- Bracketed words such as `[build]` or `[/tmp/x]` in banners, messages, log lines, spinner hints and exception text are now shown as written instead of being swallowed by Rich or crashing with a markup error, across the command and step output
- `bakar diffsigs --raw` no longer crashes when the bitbake output holds bracketed text
- `bakar feed stop` and `bakar feed status` now find the server that `bakar feed refresh --serve` started, by also looking at the delta root
- `bakar run --help` now says the software TPM option applies to `qemux86-64`
- `bakar status` now catches `typer.Exit`, and the settings documentation states that a settings write drops the comments in the config file

### Changed

- Positional argument descriptions on `--help` screens no longer name internal helpers, help text drops reStructuredText double backticks and bold markers, and help text uses dotted config key names
- Added tests that guard help screens against swallowed brackets and RST markup, scan the code for unescaped console output, cover option forwarding for `--on`, `gen-kas`, `setup`, `init`, `doctor --post-build`, `sstate-seed --source` and the feed verbs, and remove timing flakes from the lock, mount, probe and cache push tests
- Declared `click>=8.2.1,<8.5`, because click 8.5 with the pinned typer 0.25 drops every argument description from `--help`
- Raised the PyYAML floor to 6.0.4: a deeply nested merge-key document that takes about 1.1 s to load on 6.0.3 loads in about 1 ms on 6.0.4
- A missing `kas` binary now reports that plain kas must be installed and on `PATH`, and the top-level help lists the supported workspace types
- `bakar init` now always offers the buildtools hint and the post-sync buildtools install, whatever the workspace

## [0.45.0] - 2026-12-11

### Added

- Added a kas stack (`KAS:OVL`) for `bakar inspect`, `bakar graph`, `bakar diffsigs`, `bakar layers inspect`, `bakar layers status` and `bakar show`, locally and with `--on`, and `-f FILE.yml` accepted by `bakar dump`, `bakar getvar`, `bakar bitbake`, `bakar inspect`, `bakar graph`, `bakar diffsigs`, `bakar layers inspect`, `bakar layers status` and `bakar show` with `--on`
- Added a next-step hint on stderr after a failed `bakar wait` or `bakar status` read under `CLAUDECODE=1`: the `bakar triage <run_id> --json` line (with `--on <host>` for a remote run, and for `bakar status --on` only with `--json`), a stopped-on-purpose line for a stopped run, or a clear-the-check line for a run the pre-flight refused. Stdout and exit statuses are unchanged
- Added `bakar feed import SOURCE_DIR`, which publishes a directory of externally built RPMs and their rpm-md metadata into one `target/<machine>-ext` repository of the local feed, from a kas YAML or `--scripts` (a meta-avocado scripts directory), with required `--release`, `--channel` and `--repo` and an optional `--label`. It refuses an unlisted RPM, a symlink, a location that is not a bare file name, a non-sha256 checksum, a digest mismatch, and a channel holding a repository it did not create, so it needs a channel of its own. It writes the head repository only, with the RPMs pooled and a `.bakar-import.json` marker recording the kind, label, UTC import time and each RPM's file name and sha256; it mints no snapshot, leaves `targets.json` alone, and leaves stale files for `bakar feed gc`. bakar applies no access control, so share such a feed only inside a trusted local network
- Added `bakar build --feed-recipe RECIPE` (repeatable; `mc:<multiconfig>:<recipe>` for an alternate multiconfig), which builds avocado-distro narrowed to exactly the named recipes, so a build writes `avocado-repo.map` without building the whole distro. The narrowing is checked before kas starts, and a layer that ignores it fails the run at step `feed_ready` naming each missing and unexpected dependency. It exits 2 before resolving a workspace when combined with `--feed`, `--cve`, `--sbom`, `--target`, `--image`, `--dry-run-script`, a multi-release preset, a `KAS_TASK` other than `build`, or a build that is not a meta-avocado one. `--on HOST` applies the same refusals locally and forwards the option unchanged
- Added `bakar feed import --layout pooled|self-contained`. A self-contained import keeps its RPMs inside the repository directory with bare-file-name locations, leaves the channel's `_pkgs` pool alone, and is safe under `bakar feed gc`, so the repository can be named as a `path:` repository. The import marker records `layout`; a marker without it reads as pooled, a pooled import into a self-contained repository is refused, and a self-contained import into a pooled one converts it forward. The default stays `pooled`
- Added `bakar feed compose --name NAME --source DIR...`, which merges source channel directories into one flat overlay repository at `<feed root>-overlay/NAME`, taking each package name from the earliest source that provides it, and prints an avocado snippet that lists the overlay ahead of `avocado` in `distro.feeds`. Sources are only read. The overlay is marked with `.bakar-compose.json`, replaced whole, and lists only files it holds. `--against URL` with `--release`, `--channel` and one `--target` reports local packages that hide a newer public one, the packages only the overlay holds, and the counts, and `--strict` turns a hidden package or a skipped report into exit 1. A channel in which every public repository answers 404 is a skipped report, not a clean one
- Added `--on HOST` to five read-only queries, which run on the host over ssh without building: `bakar getvar --on HOST`, `bakar report`, `bakar insights`, `bakar drift` and `bakar bitbake --task listtasks`. Each reads the host's workspace or registered run instead of a local one
- Added `--on HOST` to seven more read-only queries: `bakar dump`, `bakar inspect`, `bakar graph`, `bakar diffsigs`, `bakar layers inspect`, `bakar layers status` and `bakar show`. Each runs on the host over ssh without building and reads the host's workspace or registered run
- Completed the refusal table for `--on`: the bare `bakar layers`, `bakar prefetch` and `bakar doctor` exit 2 with a one-line reason, for example "prefetch stays local: ..." and "doctor stays local: ..."
- Added a hold-back to the delivered snapshot of a `--on` dispatch: untracked kas files that the kas stack does not include are held back instead of being delivered to the host
- Added a refusal table for `--on`: every command that stays local or is deferred now exits 2 with a one-line reason instead of "No such option", for example `bakar shell kas --on pc2` prints "shell stays local: it is interactive". A test requires every top-level command to either accept `--on` or have a table entry
- Added an `absent` Distance value and a `"pin_in_clone": false` JSON field to `bakar drift --on HOST` rows for a drifted clone that does not hold its pin commit

### Changed

- **BREAKING** Changed the repository reuse policy to refuse a build when a repository it would freeze, or whose existing side checkout it would reuse, carries a kas `patches:` entry, instead of skipping the patch without a message. The refusal names a recipe or bbappend in the layer and, for a local build, `BAKAR_REPO_POLICY=kas`; `bakar drift` reports such a repository as drifted at its pin and `bakar sync <kas>` ends incomplete naming it.
- Changed `bakar graph --format dot` to print only the graph on stdout, with the kas startup lines on stderr
- Changed `bakar bitbake --task listtasks` to print its task names on stdout, with the heading on stderr
- Changed the `--on` refusals to name the command typed
- Changed the snapshot hold-back to skip the parse of files that cannot be kas files
- **BREAKING** Changed `bakar layers inspect` and `bakar layers status` to exit with a failed capture's status instead of 0
- Changed the wait bound named by the detached-launch and foreground hints and by the agent documentation to 18000 seconds (5 hours) for a background wait (`bakar wait <handle> --timeout 18000`, run in the background); 540 stays as the foreground bound
- **BREAKING** Changed the local `bakar feed refresh` to require both `--release` and `--channel` when the build declares no usable release and channel pair. One typed option plus leftover image test data used to be enough
- Changed the local `bakar feed refresh` to decide the release and channel pair when the probe reports the codename, before bitbake runs, so a refusal costs no build
- Changed a refused or failed feed-ready build to record one failed `feed_ready` step instead of a separate probe step, and the run now ends failed with a non-zero `run_end`
- Changed `bakar inspect`, `bakar graph`, `bakar diffsigs`, `bakar layers inspect` and `bakar layers status` to stop creating a run directory locally
- Changed a local `bakar feed refresh --recipe` to build avocado-distro narrowed to those recipes with the `--feed-recipe` check, instead of building the bare recipes, so a fresh build directory yields `avocado-repo.map`. A failed check ends the refresh before any build task and leaves the previous delta untouched
- Changed `bakar feed refresh --from HOST --run RUN` to refuse a `--recipe` that a feed-ready run did not build, naming the recipes it was built for; a run with no feed-ready record accepts any recipe as before
- Changed the release and channel rule of `bakar feed refresh`, local and `--from`: both come from a feed-ready run's DISTRO_CODENAME, else from the build's image test data (a narrowed build never rebuilds images, so its test data can be left from an older full build). A typed `--release` that differs from the declared one is refused naming both. A typed `--channel` that differs is accepted with a warning that consumers must name the delta's path, so two targets can keep separate deltas. `delta.json` records the published channel directory as `delta_path`
- **BREAKING** Changed the meta-avocado check of `bakar feed refresh --from`. It now judges the host's commit by ancestry against the local checkout's HEAD: the same commit is silent, a dispatch snapshot of HEAD gets one note, a commit behind HEAD gets a warning naming how many commits, and anything else, including a commit the local checkout never had, is refused unless `--allow-pin-mismatch` is given. Such a host commit used to publish with only a warning
- Changed the refusal for a missing `avocado-repo.map`, in `refresh --from`, a local refresh and `bakar feed sync`, to name the meta-targets that write it (avocado-distro, avocado-sdk, avocado-complete, avocado-feed-index) and the `--feed-recipe` build that produces it; the `bakar feed sync` refusal adds that such a build is published with `bakar feed refresh`, because a sync would stage its partial package set as the whole feed head
- Changed the task-log tail of `bakar triage --json` to keep the start and end of a line longer than 200 characters joined by " ... ", to collapse only consecutive lines that shorten to the same text, and to keep up to 10 earlier error-looking lines ahead of the last lines, so a linker error printed after a long path keeps its message
- Changed `bakar getvar`, local and `--on HOST`, to run its query in an ephemeral run directory that is removed afterwards, so it no longer leaves a `runs/<timestamp>` directory behind
- Changed `bakar report` for a run id that is not registered, outside a workspace, to exit 1 instead of 2
- Changed `bakar insights` and `bakar report` to resolve registered runs outside a workspace
- Changed `bakar drift --on HOST` rows to carry the commit distance of the host's HEAD from its pin
- Changed `bakar --on` dispatch (`run_on_host`) to forward the global flags to the host, and to report a capture timeout as the command's transport exit
- Changed the hint for a missing `avocado-repo.map` in the feed filter to name the recipes involved
- Changed the codename provenance message of `bakar feed refresh` from a warning to a note, and a remote refresh plan now carries that note
- Changed `bakar feed refresh` to ignore stale image test data when the build declares no codename, and to refuse an unusable codename
- Changed `bakar feed compose` to list at most 20 local-only packages in its shadow report
- Changed `bakar feed compose` to refuse a symlinked RPM source instead of following it when building an overlay
- Changed `bakar drift --on HOST` to exit 2 for any host workspace failure, such as a missing or non-git workspace, so that exit 1 keeps meaning that a clone is off its pin

### Fixed

- Fixed `bakar triage` reporting no failing step and no reason for a run that ended on an uncaught exception, such as the reuse policy's refusal before kas runs: it now returns the exception type as `failing_step` and the message as `fail_reason`, the pair `bakar status` shows, and the default run selection counts such a run as failed; the run logger also writes the message to the console log under a `run_error` header, so `bakar log --which console` shows it
- Fixed `bakar feed import` and `bakar feed mirror` accepting a `repomd.xml` that carries XML entities; both now refuse it as a metadata error
- Fixed a multiconfig name that starts with a digit being accepted by the feed-ready check; it is now refused
- Fixed an interrupted `bakar feed` repository write leaving a partial repository behind; the indexer now cleans up on interrupt
- Fixed a targeted `bakar feed compose --target` aborting on a symlinked or unlistable directory in a machine subtree it never reads; the walk is now pruned to the requested machines

## [0.44.0] - 2026-12-09

### Added

- Added `mc:<name>:<recipe>` support to `bakar feed refresh` (local and `--from`) for recipes built in an alternate BitBake multiconfig. The refresh reads that recipe's package names and stamps from `tmp-<name>` beside the primary TMPDIR, and still takes the RPMs from the primary deploy tree. A missing multiconfig tree or recipe file is refused with an error naming the multiconfig and the directory. `recipe-map.json` uses the bare recipe name, and `delta.json` keeps the `mc:` form so the record shows which multiconfig was published. A plain recipe name still reads the primary multiconfig
- Made `mc:` refreshes pick each package's RPM by the recipe's own version-release instead of the newest file with that name, so a kernel from an alternate multiconfig no longer publishes another kernel's files from the shared deploy tree. When a package has files but none at the expected version-release, the refresh is refused naming the package, the expected version-release and what it found. Two recipes in one refresh that would publish different files under the same package name are also refused. Plain recipes still publish the newest file

### Fixed

- Fixed `bakar feed refresh --recipe NAME` (local and `--from`) refusing a recipe that was built only as `nativesdk-NAME`, which a `BBCLASSEXTEND = "native nativesdk"` recipe such as `stone` is when its target form was never built. When no pkgdata exists under `NAME`, the refresh now reads `nativesdk-NAME` and publishes its `nativesdk-NAME*` packages from their own architecture directory; `recipe-map.json` and `delta.json` keep the recipe name `NAME` and list the `nativesdk-` package names. A recipe with its own pkgdata is unchanged
- Fixed `bakar feed gc` suppressing pool reclamation for every channel when any repository under the feed root had zstd metadata, which `createrepo_c` and `avocado feed index` write by default. gc now reads a primary as gzip or zstd by its magic bytes. A zstd primary with a corrupt payload is reported as unreadable and still suppresses reclamation, as a corrupt gzip one does

## [0.43.0] - 2026-11-19

### Added

- Added `bakar feed refresh --from HOST --run RUN_ID`, which builds nothing and publishes the delta feed from the packages of a build that `bakar build --on HOST` already finished. It copies only the named recipes' package files, the repository map and the image test-data by exact path, with size caps and checksums, and describes the host again after the copy so a live or changed build refuses the pull. It compares the commit each host build layer holds with the pins the local kas file declares (`--allow-pin-mismatch` overrides; `meta-avocado` only warns), checks the release and channel, and takes `--yes` to override a bakar version mismatch. Both machines need this version, and a run dispatched by an older bakar must be dispatched again
- Added the hidden `bakar feed describe` verb, which `bakar feed refresh --from` runs on the host to describe a finished run as one JSON document without changing anything
- Added a `source` record (`host`, `run_id`, `pulled_at`, `observed_layers`, `pin_override`) to `delta.json` for a delta published from a remote build
- Changed `bakar build --on` to record the delivered kas path and workspace in the host run's environment as `BAKAR_DISPATCH_KAS` and `BAKAR_DISPATCH_WORKSPACE`, for meta-avocado and layer-repository dispatches
- Changed `bakar cache link-mirror` to print an `empty:` line for each ready mirror directory that lists no regular files, which is usually a share that is not mounted, and changed the `dl-mirror-links` doctor row to report a warning instead of passing with `nothing to link` when every mirror directory it listed is empty; a partly empty mirror names the empty directories beside the row's normal result, and the verb's exit code is unchanged
- Documented the limits of the mirror link restore: svn, cvs and bzr tarballs can still be linked, a run has no cap on links, and dangling links are never removed
- Added the `[build] dl_mirror_paths` setting, a whitespace-separated list of absolute directories (no `..` components) holding a read-only download store. Host-mode builds list each directory that answers a bounded readiness probe as a `file://` premirror ahead of the http hub mirror, so a hit becomes a symbolic link in the downloads directory instead of a second copy. A directory that is not ready is dropped with a warning, container builds ignore the setting, and git sources are never taken from it. A `BAKAR_DL_MIRROR_PATHS` value in the caller's environment is ignored
- Added `bakar cache prune-downloads`, which reports the local downloads that the hub store already holds and removes nothing unless `--apply` is given. A plain file is removed only when the hub answers 2xx on the file and its stamp with a matching length, a git mirror tarball only beside a valid clone, and a clone only with `--clone-older-than`. Three consecutive unanswered probes withdraw the hub class, and each removal takes BitBake's own lock for that source and skips the item when it is held
- Added `bakar cache link-mirror`, which restores symbolic links to hub files that the local downloads directory lacks, so a build directory with a current fetch stamp no longer fails at unpack. It is a dry run unless `--apply` is given, never replaces an existing entry, creates no stamp, and refuses under a container configuration. After a prune that removed hub files, the report names this verb
- Added the `dl-mirror-paths-ready` doctor row, which names each configured mirror directory that is not ready and never blocks a build
- Added the `dl-dir-size` doctor row, which warns when the local downloads directory holds more than 60 GB and points at `prune-downloads`
- Added the `dl-mirror-links` doctor row, which creates the missing mirror links during pre-flight, reports what it linked, and warns only when a link could not be created, with the reason
- Added adoption of an orphaned `bitbake-hashserv` daemon: when its PID file is lost, `bakar hashserv start` now finds the live daemon serving the workspace database, reuses its port and rewrites the PID file instead of spawning a second daemon on the same database. `bakar hashserv stop` now finds and stops such a daemon by its command line
- Added the same lookup by database path to `bakar prserv stop`, so a `bitbake-prserv` daemon whose pidfile was removed is stopped with SIGTERM and never SIGKILL, which protects the accumulated PR history

### Changed

- Changed `bakar hashserv start` to test the derived port before spawning the daemon. A port held by a client connection, a connection closed within the last 60 s, or a foreign listener is now refused with the reason written to `hashserv.stderr`. A live daemon that cannot be adopted is refused with its process id and a `bakar hashserv stop` hint. The start failure text names both causes
- Changed `bakar prserv start` to refuse a derived port the daemon cannot bind, recording the reason in `prserv.stderr` and returning at once instead of waiting out the startup probe. A daemon that is still starting keeps its pidfile after a probe timeout. The failure text names a busy or foreign-held port
- Changed `bakar build --dry-run` to leave the `dl-mirror-links` doctor row out, so a dry run no longer creates links in the downloads directory
- Changed the bounded mount probes behind `bakar doctor` to poll with a 1 to 50 ms backoff instead of a fixed 50 ms, so quick probes return sooner

### Fixed

- Fixed `bakar hashserv start` returning a URL for a dead daemon when a foreign process listened on the derived port, and failing with no explanation when a client connection held it
- Fixed `bakar prserv start` and `bakar prserv status` accepting any listener on the derived port as the PR server, which could point builds at a server with the wrong database
- Fixed `bakar cache link-mirror` printing a traceback when the downloads directory could not be read; it now prints a message and exits 1

### Removed

- **BREAKING** Removed the `[build] local_tmpdir_base` setting, which redirected the build `TMPDIR` to a node-local directory so a source workspace could live on NFS. `bakar doctor` blocks a workspace on NFS whatever the `TMPDIR` is, so the redirect had no remaining use. The build `TMPDIR` is now always the tmp directory inside the build directory. A config that still sets the key gets the unknown-key warning and the key is ignored; delete the key and any leftover base directory. `bakar clean` removes only the build directory, and `bakar triage` reads task logs only from under the workspace.

## [0.42.0] - 2026-11-12

### Added

- Added the feature step to `bakar init`: a checklist of the features in the catalog, pre-filled from the current config, with disabled features shown with their reasons, value prompts, one plan that includes the host remediations `bakar setup` applies, one confirmation and a replay line
- Added the `--feature`, `--disable`, `--set KEY=VALUE` and `--yes` options to `bakar init` for non-interactive feature selection
- Added `bakar init --explain` to report one feature's requirements, the fix for each unmet one and its guide page without changing anything
- Added four `bakar doctor` checks: `sstate-mirror-reachable`, `dl-mirror-reachable`, `scheduler` and `central-endpoints`
- Added the feature guide pages under `docs/features/`, each with a "What your host needs" section, indexed by `docs/features/index.md`
- Documented the `cluster`, `bb_hashserve` and `prserv_host` build settings and the `[dispatch]` table in `docs/configuration.md`
- Added `bakar feed refresh`, which builds the named recipes with kas, publishes only their packages as a head-only delta feed beside the feed root (`<feed>-delta`, staged in `<feed>-delta-stage`), writes `delta.json` and `recipe-map.json`, and prints the `repos:` stanza and the avocado commands that consume it. `--serve`, `--bind`, `--port` and `--advertise` serve the delta and print a URL stanza, `--snapshot` mints a snapshot, and `--run-avocado` runs the printed commands. It refuses while a build is running, over a mirrored repository, beside another refresh, with a stage root that aliases the synced feed, and with a stale `avocado-repo.map`
- Added `bakar feed mirror --metadata-only`, which mirrors repository metadata and downloads no packages. The `.bakar-mirror.json` marker records `source`, `revision`, `mirrored`, `repomd_sha256` and `mode`; `feed sync` refuses to publish into a channel directory holding a mirrored repository, and `feed gc` skips the reference audit for metadata-only repositories
- Corrected the `bakar feed refresh` failure message for a head-only refresh, and made a repository map that is not valid UTF-8 fail with a clear refresh error instead of a traceback
- Changed `bakar feed refresh` to record the layer bitbake names as the recipe provider when several layers provide it, by asking bitbake once per refresh (`bitbake-getvar -r <recipe> FILE`), instead of always the first layer with a null commit. When the query fails it falls back to the first layer and warns
- Added an offer to install buildtools after the interactive `bakar init` sync in host mode, defaulting to no, and a hint pointing at `bakar setup` when sync is skipped and no buildtools are detected
- Added an exclusive lock on the feed root for `bakar feed sync`, `mirror`, `index` and `gc --confirm`. A second writer waits and tells the user once, then exits non-zero without writing after `BAKAR_FEED_LOCK_TIMEOUT` seconds (default 900). Every host writing to a shared feed must run this build for the lock to exclude it

### Changed

- Interactive `bakar init` on an initialized workspace now continues to the feature step instead of stopping. This is breaking for interactive use. `--family` alone keeps the error
- `bakar feed sync`, `bakar feed index` (when given a kas YAML), `bakar feed refresh` and `bakar build --feed` now take an omitted `--release` or `--channel` (or `--feed-release` / `--feed-channel`) from the build's `DISTRO_CODENAME` instead of the fixed `2024/edge`. An explicit flag is kept, and a pair that disagrees with the build is still refused. A codename that is not a plain `release/channel` pair falls back to the fixed defaults
- `bakar setup` for the central tier now also enables cluster mode, writing the cluster flag and both endpoints in one atomic update and repairing existing installs on the next run. The database URLs follow the chosen PostgreSQL host and port, and missing systemd units or an unreachable PostgreSQL are reported before services are enabled
- `bakar feed mirror` now refuses to mirror into a feed root that `feed sync` has already populated

### Fixed

- Fixed `bakar run` failing with "Run script not found" for every machine. It now launches meta-avocado's single `run-qemu` script and passes `--tpm` only for `qemux86-64`
- Fixed a non-numeric, `nan` or `inf` `BAKAR_FEED_LOCK_TIMEOUT` causing a traceback or an endless wait. It now fails with a clean error
- Fixed `bakar feed index` and `bakar feed gc` creating the feed root on a mistyped or unmounted `feed_dir` before refusing

## [0.41.0] - 2026-11-05

### Added

- Added support for building a layer repository's kas entry (a kas file with a url-less repository that pins meta-avocado), for example a BSP layer such as meta-peridio
- Added release routing for layer-repository kas files, so the release is taken from the branch of the pinned meta-avocado dependency and the build uses the matching `[workspaces]` entry. Entries pinned only by commit, or by a branch that cannot serve as a directory name, are refused with an explanation of how to fix them
- Added the reuse-by-default policy for layer entries built in a release workspace. The workspace's shared meta-avocado clones are never moved or modified. A missing pin, an include from a third repository or an ambiguous entry is refused before kas runs, and a missing pin is reported with the fetch command to run
- Layer-repository entries now get their own build directory, named after the layer (plus the checkout directory in a linked worktree), instead of building into the source checkout. `bakar triage` inspects the same directory
- Added `bakar build --on` dispatch for layer-repository kas files. The layer is delivered as a git commit into a dedicated bare repository on the host, separate from the workspace's meta-avocado clone, and built from a worktree of it. Dry runs are allowed for layer entries. A `-w` naming a different workspace is refused, and all refusals happen before any remote command runs
- Added the `dispatch.layer_repo_dir` setting to place layer repositories on the host outside the default `.bakar/layers` directory. Hosts running an older bakar are refused, even with `--yes`
- Made `bakar doctor` validate layer-repository kas entries without moving the shared workspace's clones
- Added hub download mirror support. Two new `[build]` settings name the hub's downloads store URL and the ssh destination used to push finished downloads. A new tuning overlay puts the hub mirror in front of upstream for all fetch schemes, and falls back to upstream with a single warning when the hub is unreachable
- Added the `bakar cache` command group:
  - `push --watch` streams finished downloads to the hub using a persistent queue, so nothing is lost across crashes, restarts or hub outages. It backs off on failures and pauses when the hub is full.
  - `status` reports queue length, oldest entry age, pause state and last reconcile time.
  - `capture` gathers read-only diagnostics when BitBake hangs on NFS or lock contention, and classifies the cause as delegation recall, held lock, spin or unclassified.
- Cache pushes upload only fully fetched, regular top-level files. Transfers never overwrite or delete anything. Push failures are logged with rsync's own error text
- Cache pushes authenticate with the push key alone, ignoring the user's agent and login keys, so the hub's write-only restriction applies
- Added three `bakar doctor` checks for shared-cache hubs: push service and queue backlog (advisory), stale git2 tarball temp files on the store host (advisory), and an http(s) `SSTATE_MIRRORS` entry combined with an NFS sstate directory (blocking, since it can stall or corrupt concurrent builds)

### Changed

- Dispatched meta-avocado builds are now delivered to `<root>/<name>/meta-avocado` instead of `<root>/<name>`. Each dispatch's worktree is named after its delivered name. A worktree left at the old location by an earlier bakar is refused and left for the user to retire.
- Dispatch now sends the host a build directory with the delivered name filled in, so different branches of a machine no longer share a TOPDIR and TMPDIR

### Fixed

- Fixed dispatched i.MX and rzv2n builds failing at parse because the checkout directory name did not match the layers' `BBMASK` entries
- Fixed host prerequisite failures (missing buildtools, bundled bitbake bin directory, hash equivalence state directory or release routing) being recorded as a generic wrapper crash. The run record now names the actual cause, and the CLI error line and exit status are unchanged
- Fixed the shared-cache overlay reading the sstate mirror URL from the process environment. It is now read from the datastore, so sstate fetches in setscene tasks use the configured mirror

### Removed

- Removed the ineffective `BB_FETCH_TIMEOUT` setting from the generic, NXP and TI tuning overlays. BitBake does not read it, so build behavior is unchanged and it no longer appears in generated local.conf files

## [0.40.0] - 2026-10-26

### Added

- `bakar build --detach` (also with `--on HOST`) starts the build in a user systemd unit and returns a handle, so a build survives the calling shell or tool call.
- `bakar status [HANDLE] [--json] [--on HOST]` reports one lifecycle state (`starting`, `running`, `succeeded`, `failed`, `unknown`) with task progress and the first failed recipe. Outcomes come only from a recorded exit status.
- `bakar wait [HANDLE] [--timeout S] [--interval S] [--json] [--on HOST]` polls a run until it ends and exits 0 (succeeded), 1 (failed), 3 (unknown), 124 (timeout) or 2 (handle does not resolve).
- Next-step hints on stderr: wait, status and stop commands after a detached launch (always), and, with `CLAUDECODE=1`, a `--detach` nudge for foreground builds and triage or report after a finished run.
- New terminal exit status 124 from `bakar wait` when `--timeout` elapses while the run is still starting or running.
- `docs/agents.md` describes the lifecycle for agents and scripts.
- `bakar build --on HOST --detach` exits 3 when the remote start cannot be confirmed within the 60 second poll (a remote build can also return 3 itself, so check `bakar status <unit> --on HOST` before dispatching again), and exits 2 with "cannot create a user unit" when the host cannot detach, instead of running the build in the foreground there.
- Runs recorded before this release have no `exit_code` on their terminal events, so `bakar status` reports them as `unknown` and `bakar wait` exits 3 until a new run exists.
- `bakar status --detail` (with `--json` it adds a `detail` key, also with `--on HOST`) reports running and failed tasks, the last log line, free disk for the build and sstate paths, available memory and pressure in one call. Host values are measured at query time on the host running `bakar status`. A remote of a different bakar version is refused.
- A `build_paths` run event records the build TMPDIR and sstate path, so `--detail` can measure the right filesystems. Runs from before this version have no sstate path and report it as null.
- `bakar stop` records a stop request before it signals a live build, so a stopped run reads `failed` with failure step `stopped` instead of looking like an ordinary failure.
- The failing step event records the first error line the build printed, so `bakar status` and `bakar triage` can report why a run failed when no task is named.
- The doctor step records the blocking checks, as `<check>: <message>` joined by a semicolon and a space, on its failing step event, so `bakar status` and `bakar triage` name the check that refused a build instead of `blocking failure`.
- `bakar ps --on HOST` lists the builds on a host, and `bakar ps` lists a detached or dispatched build that has not started bitbake yet as a `unit` row.
- `bakar log --on HOST` follows a run's log on a build host, and `bakar log --run ID` outside a workspace finds a run a detached or dispatched unit registered.
- `bakar log --lines N` and `--no-follow` print the last N lines of a log and exit, also with `--on HOST`. The read window grows up to 8 MiB and a stderr note says when that limit cut the output short. A host on an older bakar rejects both flags.
- `bakar bitbake --detach` and `bakar rebuild --detach` start the command in a transient systemd unit and return a JSON handle. `--detach` is refused for the interactive `devshell` task.
- `bakar triage` resolves a registered run from any directory, including a detached or dispatched run outside a BSP workspace, and `bakar triage --on HOST` triages a run on a build host.
- `bakar sync KAS_FILE` for a meta-avocado kas file moves the clean, off-pin shared clones of the release workspace onto their pinned commits, and `--on HOST` does the same on a remote host without needing bakar installed there. Dirty clones are left alone, missing clones are left for kas to create, `--dry-run` reports without changing anything, and a running build refuses the whole run. The previous HEAD of each moved clone is written to a revert record.
- `bakar sync --revert FILE` (also with `--on HOST`) puts each clone back on its recorded HEAD and branch. It only accepts records under `<workspace>/.bakar/sync-revert/`.
- `bakar build --on HOST --dry-run` for meta-avocado kas builds previews the dispatch without writing anything on the host or in the local checkout. It prints the plan and a pin state table, exits 1 with the refusal when a clone blocks the dispatch, and exits 0 otherwise.
- `bakar drift` now works for meta-avocado kas files, comparing the pins in the merged kas configuration with the clones in the release workspace. A missing clone counts as drift, an unreachable pin reports an unknown distance, and the JSON output adds `drifted` and `missing` flags for this form. An unroutable release exits 2 with its message.
- The remote dispatch plan names the workspace on the host and where its path came from.
- Remote dispatch of a meta-avocado build probes the host's shared clones before writing anything and refuses the dispatch when a clone is stale, dirty or cannot be probed, pointing at `bakar sync`. `--yes` does not skip this check.
- Reuse builds hold a shared lock for the whole run, so `bakar sync` can no longer move a clone under a live build. A build that meets a running sync waits and says which lock it waits on.

### Changed

- The detached-launch wait hint says to run `bakar wait` in the background and to re-run it on exit 124.
- `bakar triage` reports the same failure reason as `bakar status`, including `stopped by bakar stop` for a stopped run.
- The error for a failed release or pins dump names the overlays merged and the checkout's HEAD revision.
- Foreground `bakar build` (including `--on HOST` without `--detach`) under an agent now warns that a long build can outlive the tool call and points at `--detach`.
- Warnings raised by bakar itself print as a single `bakar: warning:` line without the source file and line.
- The build and bitbake failure and success lines name the run ID.
- A build the reuse policy cannot serve now reports every blocking repository in one refusal, with each repository's HEAD, pin, clean state and pin availability and one repair command. Previously it stopped at the first blocker.
- The reuse policy refuses a commit pin that is not a hexadecimal id, and refuses a bitbake or openembedded-core side checkout it cannot pair. In host mode a diverged openembedded-core gets a side checkout with a bitbake link beside it when bitbake is frozen at its pin, and a build stops rather than replace a conflicting entry at the link location. In container mode a diverged openembedded-core is still refused.
- Reused side checkouts are now listed in the build output, not only newly created ones.

### Fixed

- `bakar log` stops following within about 3 s once its reader is gone, locally or on the host, instead of lingering until its next output.
- The local side of a forwarded `--on` stream ends its ssh child on every exit, including a closed local stdout.
- A finished run reports a fixed `elapsed_seconds`, ending at its terminal record, instead of one that keeps growing.
- A run that is not live and has no timestamped record reports a null `elapsed_seconds` instead of one that keeps growing.
- `bakar ps` names the machine the build recorded and never `generic`.
- Container path translation works for meta-avocado builds and for nxp and ti runs found through a workspace, in the build UI and in `bakar triage`.
- Workspace detection applies the origin rule: a `meta-avocado` directory whose origin names another repository is no longer taken for the meta-avocado workspace.
- `bakar triage --on HOST` now forwards `--preset` and `--release`, and refuses `--kas-yaml` (a local path) with exit 2.
- `bakar status`, `wait` and `triage` with `--on HOST` send the handle after `--`, so a handle beginning with `-` cannot become a flag on the remote.
- `bakar wait --on HOST` no longer reports a crashed or non-JSON remote (a traceback exits 1) as a failed build. Without a parseable status record it exits 3 (unknown) with the reason on stderr.
- `bakar status`, `wait` and `triage` with `--on HOST` continue with a warning when the remote is the same bakar version with a different content hash, and no longer suggest a `--yes` flag they do not have. A different version still refuses.
- `bakar triage` accepts a detached unit name and resolves it to the unit's latest registered run, naming the pick on stderr.
- Builds launched inside a `systemd-run --scope` no longer have `${VAR}` and `$$` in their command rewritten by systemd.
- `bakar triage` prints a recorded failure reason with its square-bracketed text, and no longer aborts on a reason that holds a closing tag with no opening tag.
- A build whose checkout is not the workspace's own `meta-avocado` clone keeps that checkout when an overlay declares `meta-avocado` itself, as `kas/feature/tpm.yml` and `kas/feature/cve-check.yml` do. A routed or dispatched build used to fail with a missing machine file under a temporary directory, and a pinned worktree build could build the workspace's clone instead.
- `bakar triage --json` for a failed bitbake task now returns the last lines of the task log as `recipe_log_tail`, the host path of that log as `recipe_log`, and the suggestions matched against it, so an agent no longer reads `log.do_*` on the build host. `fail_reason` stays null for a task failure, as `error` does in `bakar status`.
- `bakar status` and `bakar wait` without a handle read the newest detached unit when run outside a workspace, so `--on HOST` without a handle no longer prints nothing.
- A repository under a directory named `meta-avocado` whose `origin` is another repository, such as `meta-avocado-nonpublic`, is no longer taken for meta-avocado, and a worktree of a bare `meta-avocado.git` is now recognised.
- `bakar status` no longer reports an earlier release of a multi-release detached unit as finished while the unit is still building the next one.
- `bakar status --on` and `bakar wait --on` distinguish an unreachable host (exit 2 for status, 3 for wait) from a refused host or a missing or mismatched bakar (exit 2 for both). `bakar wait` refuses non-finite `--interval` and `--timeout` values, and `status`, `wait` and `triage` refuse `--workspace` together with `--on`.

## [0.39.0] - 2026-10-19

### Added

- `bakar clean`, `bakar clean --all`, `bakar build --clean` (including the bbsetup flow) and `bakar sync --clean` now refuse to delete anything while a build is live on a peer node or on this host. An unattributable or unreadable lock only warns, because clean is the recovery path from that state.
- `bakar clean --all` now checks for a live build before stopping the hashserv daemon, so a refused clean no longer takes down the running build's hash equivalence server.
- `bakar stress-parse` now refuses to start while a live build holds the TOPDIR. It rechecks before every iteration so a build that starts mid-run does not have its parse caches wiped.
- `bakar prefetch` and `bakar shell -c CMD` now take the bitbake lock marker and refuse to run when another node or a local build holds the build directory. Interactive shells and the devshell task are deliberately not gated.
- The qcom build step now checks bitbake lock ownership before starting. It clears locks whose owner is gone, refuses when a live peer holds the directory, and records an ownership marker while bitbake runs.
- Lock refusals in `bakar stop`, `bakar doctor`, builds, shell and prefetch now name the ownership marker file and tell the user how to clear it by hand when no build is running on any node.
- Lock checks now treat a live launch record in any run directory as a build holder, including container builds whose lock pid is not visible on the host. When the container runtime does not answer, the refusal names the runtime.
- `bakar clean` now moves the build directory aside before deleting it. If the delete leaves residue or is interrupted, the trees are restored so a rerun sees the same state. Trash left by dead processes is swept at the start of each clean.
- `bakar clean-cache --full` plans and confirmations now show the resolved target of symlinked ccache and sccache roots.
- `bakar doctor` now reports a warning instead of a pass when a path's filesystem cannot be determined, for example under an autofs trap or after a mount lookup timeout.

### Changed

- Run ID timestamps are now in UTC on every host, and the remote dispatch start fence uses the UTC clock. Existing run directories keep their local-time names and still resolve by ID.
- Remote dispatch now picks the earliest run directory created at or after the dispatch start, so a later build in the same workspace is no longer reported as the dispatched one.
- `bakar doctor` now blocks any workspace or build directory on NFS, regardless of where TMPDIR points. Shared sstate, downloads and ccache directories on NFS remain supported. The fix hint now tells users to move the workspace to a node-local filesystem rather than suggesting `local_tmpdir_base`.
- `bakar clean-cache --full` now runs every reset step even when one fails, reports each leftover, and exits with code 1 if anything remains. A clean run still exits 0.
- `layers inspect --json`, `layers status --json` and `drift --json` now write the JSON document verbatim to stdout, with no line wrapping or markup, and keep stderr clean.
- `bakar hashserv start/stop/status` and `bakar prserv start/stop/status` now print their answers on stdout. `bakar settings get/list` now prints its values on stdout. Errors and diagnostics stay on stderr.
- Lock refusal messages no longer suggest deleting the marker by hand when the marker is not the cause (shared-inaction case).
- Lock refusal lines in `bakar stop` are no longer hard-wrapped, so long marker paths can be copied intact.

### Fixed

- Fixed bracketed text (such as `[bold]` or `[/x]`) in user input being dropped or raising `MarkupError`. This affected `bakar getvar` variable names, vendors, presets and user config error messages, `bakar settings` values and invalid keys, `bakar stop` hosts and paths, and lock diagnostics. The text is now shown verbatim and the intended exit codes are preserved.
- Fixed the `[build]` section name disappearing from `bakar doctor` messages and hints. `doctor --json` and `diagnosis.txt` no longer contain a stray backslash.
- Fixed crashes in the lock gate when the lock marker or `bitbake.lock` contains non-UTF-8 bytes, or when a pid is larger than the kernel supports. The lock is now reported as unattributable instead of raising a traceback.
- Fixed a network filesystem reply lost while publishing the lock marker being reported as missing hard link support. The tool now checks whether the link landed, and otherwise names the marker and explains manual cleanup. Failures while removing the marker or temp file on exit no longer mask the build result.
- Fixed lock marker write, replace or remove failures and stale lock removal failures, such as permission errors, producing raw tracebacks. They are now reported as refusals naming the file and the errno, and the step is recorded as failed with exit code 1.
- Fixed `bakar shell` lock refusals being recorded in the run log without an exit code.
- Fixed the local build check missing running builds, such as a bitbake server that is still initialising, a client outside the server's process tree, or a container build. It now fails closed unless the cooker is provably idle.
- Fixed the stale-lock cleanup deleting locks, sockets and the marker out from under a live container build, or one still in the kas checkout phase.
- Fixed `bakar clean` and `bakar stress-parse` warning twice about an unattributable lock, and `stress-parse` refusal messages wrongly referring to removing the build directory.
- Fixed `bakar clean-cache --full` following symlinks swapped in by peer nodes while emptying shared caches. It also no longer reports entries already removed by a peer as leftovers, no longer aborts the remaining reset steps when one root cannot be listed, and no longer prints terminal escape sequences from cache entry names.
- Fixed `bakar clean-cache --full` leaving a symlinked ccache or sccache cache populated. It now empties the link's target and refuses targets such as `/`, the home directory, or an ancestor of the workspace or build directory.
- Fixed malformed, truncated or tampered launch records crashing the lock scan or causing an arbitrary recorded runtime path to be executed. Only `docker` and `podman` are accepted, and unusable records produce a warning.
- Fixed `bakar prefetch` and `bakar shell -c` starting bitbake on a wedged cache mount instead of refusing like other launchers.

## [0.38.0] - 2026-10-16

### Added

- Added warnings for unrecognized keys in `config.toml` and in workspace `.bakar.toml`, including unknown top-level sections and unknown families under `[defaults]`. The warning lists the recognized names.
- Added step records for the post-build CVE report, SBOM filter and feed sync in the run's `events.jsonl`, including skip and failure reasons. These steps still never change the build's exit status.
- Added a message naming the marker path and the manual clear steps when a bitbake lock marker is unreadable and its owner cannot be identified.
- Added the underlying runtime error text to the incomplete-stop report when a container survives a stop attempt.
- Added a warning for post-build artifact, signature-ledger and native-revision capture failures. It appears on the console and as a `warn` record in `events.jsonl`.

### Changed

- Changed `bakar clean`, `bakar build --clean` and the full `clean-cache` reset to exit with status 1 and report the offending path and error when the build directory or TMPDIR cannot be fully removed. They print "removed" only when the tree is actually gone.
- Changed remote dispatch to bound its ssh, rsync and git push calls with connect timeouts and keepalives, so a dead link to the build host fails instead of hanging. Long build-log streaming has no overall timeout.
- Changed remote dispatch to leave your own ssh configuration in control. The bounded defaults apply only when `GIT_SSH_COMMAND`, `GIT_SSH`, `core.sshCommand` or `RSYNC_RSH` are not set.
- Changed the remote delivery script to have a much longer timeout than probes. A delivery timeout is now reported as "the host answered and the script may still be running", not as an unreachable host.
- Changed the Ctrl-C message during remote dispatch. It no longer claims the remote build is still running or that nothing is left running. It tells you to verify with the status and stop commands on the host.
- Changed the remote run-id lookup to pick this dispatch's run. It now finds builds in distro-suffixed build directories such as the qcom layout, matches full run directory names, and reports ssh failures separately from "no run found".
- Changed `bakar report`, `bakar insights` and `bakar triage` to search the same run directories, including qcom and preset fan-out layouts.
- Changed `bakar report` and `bakar insights` to resolve their configuration from the selected run's own location, so preset fan-out runs use the correct layer, buildhistory and timing data.
- Changed `bakar monitor` and the stop wait loop to read event logs incrementally, so refresh cost no longer grows with build length. `kas.log` is read through a bounded tail window.
- Changed the `--host` and `--mold-global` help text to match their actual behavior.
- Changed the `uv_build` build requirement to `>=0.13.1,<0.14`.

### Fixed

- Fixed `--manifest` with a vendor entry of family `generic` or `bbsetup` showing a raw traceback. It now exits with code 2 and a clear message.
- Fixed global `--host`, `--container`, sccache, scope and mold flags being ignored by `lock`, `shell`, `stress-parse`, `graph`, `inspect`, `prefetch`, `dump`, `getvar`, `diffsigs`, `layers`, `show`, `sync`, `clean`, `diff`, `doctor` and `monitor`. They are also now applied to each release in multi-release builds.
- Fixed the bitbake lock marker being written non-atomically. Peers on NFS could see it empty or unreadable and overwrite it, so two nodes could start bitbake in the same TOPDIR.
- Fixed bakar overwriting an unreadable lock marker on network filesystems. It now refuses to launch instead.
- Fixed a node deleting a peer's live marker on exit. Only a marker that still names this host is removed.
- Fixed bakar creating lock markers on filesystems without hard-link support, such as CIFS without unix extensions and some FUSE mounts. It now refuses with a clear message instead.
- Fixed `bakar stop` signalling invalid PIDs and unverified bitbake server PIDs.
- Fixed `bakar stop` removing `bitbake.lock` after an incomplete or unconfirmed container stop.
- Fixed `bakar stop` printing "stopped" before the outcome was verified.
- Fixed a failed `repo init` or `repo sync` showing a raw traceback. It now prints a single error line, exits non-zero, and records the failure in the run log.
- Fixed skipped qcom syncs being labeled `ti_layertool` instead of `repo_sync`.
- Fixed `bakar report` reporting successful qcom builds as failures, and runs ending in `run_error` having no duration.
- Fixed `bakar report` counting dry-run steps as successes.
- Fixed `bakar triage` treating failed post-build steps as build failures.
- Fixed a failing CVE report being recorded as a build failure, which made triage pick a successful build as the failed one.
- Fixed `bakar triage` mixing log tails into stdout, so `--json` now emits a single parseable document.
- Fixed `bakar sched-triage --json` crashing with a `TypeError` when any counter was populated.
- Fixed corruption of the task timing baselines when a write was interrupted or the disk filled. Updates are now atomic and safe under concurrent writers.
- Fixed `bakar doctor` and `bakar hashserv status` assuming the daemon listens on localhost. They now use the configured bind host. The recorded port is also validated.
- Fixed `BAKAR_BITBAKE_OVERRIDE` only being disabled by `0`. `false`, `no` and `off` now disable it, case-insensitively and ignoring surrounding whitespace.
- Fixed an empty `BAKAR_REPO_URL` overriding lower-precedence repo URL settings. It is now treated as unset.
- Fixed clean frozen shared repositories being misclassified as modified when `git status` was slow.
- Fixed a markup-like or control-character file name in clean residue reports breaking or spoofing terminal output.
- Fixed `bakar build --clean` for bbsetup raising on undeletable residue.
- Fixed a full disk on `console.log` changing a build's exit status.
- Fixed `bakar monitor` missing errors on very long `kas.log` lines.
- Fixed run-id timestamp parsing during the repeated daylight-saving hour.
- Fixed `python -m bakar` not running the CLI.

## [0.37.1] - 2026-10-16

### Fixed
- `bakar build --help` described `--on` as mirroring the working tree with rsync. It now says a meta-avocado kas build is delivered to the host's release workspace, other builds are mirrored additively, and nothing is deleted on the host.

## [0.37.0] - 2026-10-16

### Added
- Release workspace routing for meta-avocado kas builds. bakar reads the Yocto release a kas file builds from the `branch:` of its `openembedded-core` pin (`wrynose-avocado` builds `wrynose`), through a `kas dump` that skips every repository step and uses a throwaway `KAS_WORK_DIR`, and maps it to a workspace with the new `[workspaces] template` (placeholder `{release}`) and `[workspaces.releases]` keys in `~/.config/bakar/config.toml`. When a mapping resolves, local builds and `--on` dispatch both use that workspace, wherever the kas file's checkout lives; a routed path that does not exist stops the build with exit 2. With no mapping, local builds resolve their workspace as before. A mapped workspace that is missing, or a release that cannot be probed, stops every command that runs kas with exit 2; only `log`, `stop`, `show`, `monitor` and `triage` fall back to the unrouted workspace with a note. An explicit `-w` that names a mapped workspace still defaults to the `reuse` repository policy.
- A repository reuse policy for builds in a shared release workspace, on by default whenever routing resolves a workspace (`BAKAR_REPO_POLICY=reuse`). A pinned repository at its pin and clean is frozen with `url: null`, so kas never moves it; a missing one is cloned by kas; one on another commit or with local changes gets a side checkout at `<workspace>/.bakar/pins/<repo>/<commit12>`, so the shared clone is never moved. The overlay is written to `<build dir>/avocado-reuse.yml`. Classification covers the whole stack the build merges, including colon-joined overlays such as `machine.yml:kas/feature/clang.yml`, and runs under one workspace lock together with the dump so two builds cannot both see a repository as missing; a diverged `bitbake` or `openembedded-core` stops the build because a side checkout of either is not the one the build runs. `BAKAR_REPO_POLICY=kas` restores kas's own behaviour; any other value is refused.
- A build from a linked meta-avocado worktree gets its own build directory, `build-{stem}-{worktree}` by default (for example `build-raspberrypi5-rpi5-lgpio-feed`), set with `[build] worktree_build_dir` or `BAKAR_WORKTREE_BUILD_DIR`. `build-{stem}` restores the shared per-machine directory. Builds of the same machine from two worktrees no longer serialize on one bitbake lock or overwrite each other's `avocado-bakar.yml`.
- `[dispatch] worktree_root` (default `<workspace>/.bakar/worktrees`) and `[dispatch] snapshot_untracked_cap_mb` (default 50) configure where meta-avocado dispatch places delivered worktrees and how much untracked content a snapshot may carry.
- The doctor's `disk-free` failure message now states its threshold, for example `workspace@/path free=45.0G < 50G threshold`, so a failing check shows how much space it wanted.

### Changed
- **BREAKING.** `bakar build --on <host>` never deletes anything on the remote. A meta-avocado kas build no longer mirrors the workspace at all: it checks that the remote release workspace exists, holds a `meta-avocado` git clone and declares the release being built, then pushes the checkout's HEAD (or a snapshot commit of uncommitted work, built through a temporary index so your branch and index stay untouched) to a new `refs/bakar/<name>/<commit12>` ref without force and with automatic gc disabled, checks it out as a detached worktree at `<worktree_root>/<name>` carrying a `bakar-delivered.json` ownership marker, and builds there. Without a `[workspaces]` mapping for the release, `--on` for a meta-avocado build now refuses with exit 2 where it used to mirror. NXP, TI, bitbake-setup, qcom and other kas builds keep the same-path mirror, now as an additive `rsync -a`: a file removed locally lingers on the remote until removed by hand. The `rsync --delete` preview and its confirmation prompt are gone; dispatch prints a plan of additions and does not prompt. `--yes` now only overrides a local/remote bakar version mismatch. Delivered worktrees, `refs/bakar/*` refs, side checkouts and per-worktree build directories accumulate on the remote and are cleaned up by hand; `docs/build.md` lists the commands. `--on` also refuses what would delete on the remote: `--clean`, a `KAS_TASK` other than `build`, a target whose task is a clean task such as `do_cleanall`, and the workspace mirror of a release workspace (a generated kas file, a kas file outside a meta-avocado checkout, `--preset` or no kas file), which would overwrite the host's shared clones. The remote build holds a shared lock on the delivered worktree for its whole run, so a later dispatch cannot move the worktree under it; an untracked file named like key material (private keys, keystores, `.netrc`, `.git-credentials`, `.pgpass`, `.env`) blocks a snapshot; the build guard refuses to build (exit 9) when it cannot take the lock; and a host whose bakar predates this dispatch is refused even with `--yes`. The bakar version-mismatch check now works: it read stdout while `bakar --version` prints to stderr, so it never fired.
- `--on` for a meta-avocado build now refuses a detached HEAD in a main checkout, and an explicit `-w` that differs from the routed workspace, instead of delivering under a shared name or ignoring the option.
- A dispatch from a shallow meta-avocado checkout is now rejected when the host cannot accept the shallow push, before anything is placed on the remote. bakar prints the fetch to run on the host so the retry is one command.
- `bakar triage` now finds build directories through the same workspace routing and per-worktree build directory naming that builds use.

### Fixed
- Fixed a build started from a linked meta-avocado worktree resolving its workspace to the directory that holds all the worktrees. The doctor then failed because the sibling layers and `.bakar.toml` were not there, and `--on` mirrored every worktree in that directory. The workspace now resolves to the main checkout's parent, and the generated kas wrapper declares `meta-avocado` at the worktree's path so kas reads the worktree's configuration.
- Fixed `bakar run` failing with a traceback, or looking for the run script in the wrong directory, when the kas file is in a linked meta-avocado worktree.
- Fixed the doctor's kas syntax check reporting files that exist only in a linked worktree as missing, or passing on the main checkout's content. It now validates through the same wrapper the build uses, and the check no longer moves clean clones in a shared release workspace.
- Fixed the local feed using scripts from the main checkout instead of the linked worktree being built. A worktree without scripts now fails with an error naming its path.

## [0.36.3] - 2026-10-07

### Added
- aarch64 image builds that link with mold now report the BTI/PAC hardening mold drops. mold does not carry over the `.note.gnu.property` that GNU ld writes (rui314/mold#1725), so a program built with `-mbranch-protection` and linked by mold runs unprotected, with no build error. `mold.bbclass` scans the finished rootfs and warns with the number of affected binaries, a few example paths and a full list in `${WORKDIR}/mold-aarch64-marking.txt`. A per-recipe QA check would stay silent for every recipe restored from sstate, so the scan runs once per image. mold also drops `.ARM.attributes`, so the check recognises a lost marking by a `bti c` or `paciasp` instruction in code that has no matching property bit. It cannot tell which linker made a file, because packaging strips `.comment`. Set `MOLD_MARKING_CHECK = "error"` to fail the image build, or `"off"` to skip the scan. x86-64 and other architectures are unaffected. The first aarch64 build after upgrading reruns `do_rootfs` for images.

## [0.36.2] - 2026-10-07

### Changed
- The bundled `mold-native` recipe now builds the released mold 3.0.0, pinned to the commit the `v3.0.0` tag points at (`8de38c35a2df16a25f7ff87ac3ad07156a925beb`), in a new `mold_3.0.0.bb`. It is selected by default on both scarthgap and wrynose. The previous `mold_git.bb`, which tracked an unreleased upstream commit, stays beside it as a reference for building an unreleased commit and is never selected by default (`DEFAULT_PREFERENCE = "-1"`); its crate list moved to `mold-git-crates.inc`, so `bitbake -c update_crates` now maintains the 3.0.0 list in `mold-crates.inc` only. mold 3.0.0 requires rustc 1.95, which neither release's toolchain provides (scarthgap has 1.92.0, wrynose 1.94.1), so below 1.95.0 the recipe passes `--ignore-rust-version` and opts in to the not-yet-stable cold_path feature, plus debug_closure_helpers below 1.94.0, through RUSTC_BOOTSTRAP for this one native tool.
- The `mold-native` recipe now installs what mold's own `install-mold.sh` installs: `mold-wrapper.so` (so `mold -run` works), the man pages and the `libexec/mold/ld` link. It also depends on `zstd` and inherits `pkgconfig`, which newer OE-Core needs because its cargo class makes `zstd-sys` link the system library. The recipe now follows the one proposed to meta-openembedded, differing only for scarthgap and wrynose.

### Fixed
- Fixed `systemd` failing `do_configure` on aarch64 under global mold with `Linker does not support -static-pie`. oe-core's systemd recipe adds `-Wl,-z,gcs-report-dynamic=none` there when `openssl` is enabled, mold has no `-z gcs*` options and only warns, and meson's link probes add `-Wl,--fatal-warnings`, which turns that warning into an error for every probe. `mold.bbclass` now removes the flags listed in the new `MOLD_UNSUPPORTED_LDFLAGS` (default `-Wl,-z,gcs-report-dynamic=none`) from `LDFLAGS` in the mold arm, so `systemd` no longer needs a `mold_extra_excluded_pn` entry.

## [0.36.1] - 2026-10-01

### Fixed
- Fixed the bundled `mold-native` recipe failing `do_populate_lic` on scarthgap with `LIC_FILES_CHKSUM points to an invalid file: .../mold-2.42.1+git/LICENSE`. Scarthgap's git fetcher unpacks to `git/` by default while the recipe's `S` is `${WORKDIR}/${BP}`, so `LICENSE` was never at the checksummed path; wrynose's `BB_GIT_DEFAULT_DESTSUFFIX = "${BP}"` hid it. The mold checkout now sets `subdir=${BP}` and lands in `S` on both releases. The failure only showed on a cold workspace, because a mold-native already in sstate never reruns the task. With that fixed, `do_compile` then failed on scarthgap's rustc 1.92.0 with `E0658 ... debug_closure_helpers` (`fmt::from_fn` is stable only from 1.94.0), so the recipe's RUSTC_BOOTSTRAP feature list now adds debug_closure_helpers below 1.94.0 and leaves the 1.94.1 and 1.95+ command lines unchanged.

## [0.36.0] - 2026-09-30

### Added
- Added a `native-rebuild-forecast` doctor check that compares the workspace's bitbake, oe-core and poky revisions and its layer revisions with the revision sets recorded by earlier builds. It warns before a build when a core repository moved or a checkout is dirty, and only informs when ordinary layers moved. It never blocks a build and does not forecast configuration changes.
- After every `bakar build` and `bakar bitbake` run, bakar now records the workspace's revision set and copies the signature files of the native and cross tasks that executed under `<sstate_dir>/.bakar/`, so a rebuild stays explainable after the build directory is gone. Both records expire with `bakar clean-cache`'s age sweep and never change a build's exit code.
- Added `bakar insights --natives`, an opt-in report that groups the causes of native and cross rebuilds for a finished run using bitbake's own signature comparison and says plainly what it could not explain. `bakar build` ends with a one-line pointer to it when native or cross tasks executed.

### Fixed
- Fixed `bakar diffsigs` and the new `--natives` report dropping every cause from a `Task dependencies changed` list whose items contain `]` (for example `AR[export]`); the old parser silently returned nothing for such lists.

## [0.35.3] - 2026-09-30

### Changed
- The bundled `mold` recipe now builds only the Rust rewrite, pinned to upstream commit `a9c709b8a437c1e1627b065b771e32ce331ba363`. The C++ 2.42.1 recipe is gone. That commit needs rustc 1.95.0 or newer (checked: stock 1.95.0 compiles it, stock 1.94.1 fails on two unstable std APIs). Below 1.95.0 the recipe still opts in to them with RUSTC_BOOTSTRAP for this one native tool; from 1.95.0 on it builds with the stock compiler, decided from the tree's `RUSTVERSION`.

### Removed
- Removed the `mold-compiler` doctor check. It probed the build compiler for C++20, which only the C++ mold build needed.

## [0.35.2] - 2026-09-30

### Changed
- Added a `mold` recipe that builds the Rust rewrite of mold from upstream `main` (pinned commit), which wins over the C++ 2.42.1 recipe by version. The Rust build uses mimalloc only as Rust's global allocator and leaves libc's `malloc` alone, so it no longer crashes under bitbake's pseudo; the C++ recipe stays in the layer for reference. The tree's rustc 1.94.1 still gates two std APIs the Rust mold uses, so the recipe opts in with RUSTC_BOOTSTRAP for this one native tool.

### Fixed
- Fixed `bakar build` raising a `UnicodeDecodeError` traceback when the kas YAML argument names a file that is not valid UTF-8; it now takes the same "cannot classify this YAML" exit as any other unparseable file.
- Fixed a meta-avocado build leaving `avocado-bakar.yml` with only the base overlay after it finished: the post-build dependency-graph capture and the `shell`, `layers`, `lock`, `prefetch`, `graph`, `inspect` and `diffsigs` commands re-dumped the kas config without the build's tuning overlays (mold, hashequiv, uninative, arch probes), overwriting the generated file. Since 0.35.1 stopped the previous dump from carrying those sections forward, the file now really lost them, and so did any kas step run against it afterwards. The graph capture now flattens the overlays the build ran with, and each of those commands flattens the same tuning set as `bakar dump`. The build itself was never affected; it uses the dump made just before it starts.

## [0.35.1] - 2026-09-29

### Fixed
- Fixed a meta-avocado build started from a previously generated `avocado-bakar.yml` keeping accelerators on after they were switched off in config: the generated file was included as the entry verbatim, so its `zz-bakar-*` local-conf blocks, `meta-bakar-*` layers and `BAKAR_*` env entries from an earlier run (mold, sccache, ...) survived into every later dump. Those bakar-owned sections are now filtered out of the entry before `kas dump`, so `mold = false` really builds without mold. Sections from meta-avocado or from user overlays (for example `zz-local-*`) still carry over from the previous dump.

## [0.35.0] - 2026-09-28

### Added
- Added `[build] mold_mode` and `[build] mold_extra_excluded_pn` config.toml keys. `mold_mode` persists the policy (`list`/`global`/`baseline`/`baseline-global`) that previously required a `--mold`/`--mold-baseline`/`--mold-global` flag on every invocation; a CLI flag still overrides it when passed. `mold_extra_excluded_pn` is a space-separated PN list appended to `MOLD_EXCLUDED_PN` (deny-list/global scope only), letting a recipe discovered to break under global mold be recorded once rather than rediscovered on every later global-mold build. Both are readable/writable via `bakar settings get/set/list`.
- `bakar feed mirror` copies repositories of a published package feed into the local feed - selected by target through the source's `targets.json` or by path - verifying every file's checksum, confining writes to the repository and the channel pool, refusing to overwrite repositories it did not create, and resuming by re-running. Intended for offline build labs.

### Changed
- Upgraded the bundled `mold` recipe from 2.41.0 to 2.42.1, configuring it to use the system allocator instead of mimalloc to prevent startup crashes when running alongside bitbake's pseudo emulation.

### Fixed
- Fixed `mold.bbclass`'s native/nativesdk/cross/crosssdk/cross-canadian/allarch exclusion gate returning before clearing MOLD_LDFLAGS, which left those classes carrying the unconditional `TARGET_LDFLAGS:append`'s default `-fuse-ld=mold -B<wrapper>` with no wrapper ever staged for them - `collect2: cannot find 'ld'` on the first such recipe to actually link (observed on `zstd-native`). Never exercised before a real `--mold`/`--mold-baseline` build ran to completion.
- Removed the deprecated `S = "${WORKDIR}/git"` assignment from the bundled `mold-native` recipe; this oe-core release now fails `do_unpack` fatally on it since bitbake.conf's own default already resolves `S` to this path for a `gitsm` fetcher with no subdir override. Only reachable via the mold arm's `DEPENDS` (the baseline arm never builds `mold-native`), so never exercised before now either.
- Fixed builds failing during bitbake recipe parsing when invoked from a workspace repository beside `meta-avocado` by declaring empty layers for the entry repository in the generated wrapper configuration.
- Fixed `mold.bbclass` failing to invalidate do_prepare_recipe_sysroot cached signatures when the wrapper script was edited by tracking the script in the task's `file-checksums`.

## [0.34.0] - 2026-09-26

### Added
- Added a `cache-mounts` doctor check that runs in every mode (never filtered by cluster or container mode) and probes every effective cache directory (sstate, downloads, ccache) with a 20-second bounded probe before any other check touches them - triggering an idle automount in the process. It blocks and names each unresponsive share, its server, and the reason, including a cache directory that `/etc/fstab` declares as NFS but currently resolves to a local filesystem. When it is blocking, every other check that reads a cache directory (`cache-dirs`, `disk-free`, `ccache-health`, `hashserv`, `daemon-state`, `shared-mounts`, and the uninative downloads/mirror-hit/cluster-consistency checks) is reported as skipped naming the unusable directory instead of being run.
- Added a `daemon-state` doctor check that blocks when the per-workspace hashserv or prserv daemon would have to write its SQLite state to a network filesystem, naming `bb_hashserve`/`prserv_host` as the fix; it is skipped when neither per-workspace daemon is in use.
- Every pre-flight doctor check now runs on its own thread with a 180-second deadline; a check that exceeds it is reported as a failure under its own registered name and severity, naming the deadline, instead of hanging the whole doctor run. Post-build checks are exempt from this deadline.
- `bakar build`'s doctor step now writes a `check_start`/`check_end` event pair per check to the run's `events.jsonl`, in run order.
- `bakar build`, `bakar bitbake`, and `bakar getvar` now check cache mount and daemon state readiness before launching bitbake, refusing execution if any cache mount is unresponsive or inconsistent with `/etc/fstab`, or if per-workspace daemon state resides on a network filesystem.
- The build UI now forwards indented continuation lines following `ERROR:` and `FATAL:` log lines (up to a 20-line cap) so multi-line error details are immediately visible on the console without opening the log file.

### Changed
- The cluster `shared-mounts` doctor check now treats a `softerr` NFS mount option the same as `hard` (no warning), and warns only on plain `soft`, recommending `softerr` or `hard` instead of only `hard`.
- `bakar stop` now falls back to a host-wide search when it is invoked with no `--workspace`, no workspace resolvable from the current directory, and no BYO kas YAML: it scans every live, host-mode build on the host instead of exiting with "Not inside a BSP workspace". This fallback is host-mode only - container-mode builds remain invisible to it, and the scan is filtered to the topdirs `_discover_host_cookers` finds a live cooker under, not every topdir the host has ever built in. Every host-wide stop, whether reached via an explicit `--run <id>` or the bare no-selector path, prints the candidate's identifying row and requires interactive confirmation before signalling it - a non-interactive caller with no TTY is refused outright since it cannot answer the prompt. `--force` bypasses that confirmation only when paired with an explicit `--run <id>`; the bare no-selector host-wide path always confirms regardless of `--force`, because there is no id the operator has already committed to.

### Fixed
- Fixed unhandled tracebacks in `bakar hashserv start` and `bakar prserv start` when the daemon state directory resides on an NFS or unclassifiable filesystem, printing a readable error instead.
- Fixed filesystem classification for systemd autofs mounts so stacked NFS shares are recognized instead of being misidentified as local filesystems.

## [0.33.0] - 2026-09-15

### Added
- Added `bakar ps` command to discover and list all active host and container builds across the host from any working directory.
- Added `--json` option to `bakar ps` to output machine-readable build metadata including run ID, execution mode, family, target machine, and elapsed time.
- Added `--run <id>` option to `bakar stop` to target and stop a specific build by its run directory name across any workspace root.
- Added interactive selection prompt to `bakar stop` on TTY terminals when multiple live builds are detected in the workspace.

### Changed
- `bakar stop` now inspects all family and build roots across the workspace rather than only the single root resolved by CLI arguments.
- `bakar stop` now refuses to terminate builds and lists active candidates when invoked non-interactively in a workspace with multiple live builds and no `--run` flag specified.
- `bakar stop` now identifies and reports peer-held or unconfirmed NFS-locked workspace roots along with the owning host instead of treating them as having no running builds.

### Fixed
- Fixed `bakar stop` falsely reporting success and removing build tracking records when container runtime queries fail or disconnect during stop or cleanup verification.

## [0.32.0] - 2026-09-13

### Added

- Added `--no-capture-graph` command-line flag to `bakar build` and a `capture_graph` configuration option under `[build]` to skip post-build dependency graph generation and cooker wait times.
- Added a graph-join validation gate to `bakar insights --timing` that requires executed tasks to resolve against the dependency graph above a minimum threshold before calculating and displaying the critical path.

### Changed

- Switched critical path calculation, dependency chain analysis, and cycle detection from recipe-level to task-level graphs (`<recipe>.<task>`), avoiding artificial cycles and isolating individual task runtimes.
- Updated critical path reporting in `bakar insights` to rank and bound the heaviest tasks on the chain by execution duration and explicitly attribute sstate cache restore tasks.
- Post-build dependency graph capture now waits for the BitBake cooker to become idle before capturing and resolves multi-target configurations via `kas dump`.

### Fixed

- Fixed CLI commands exiting with an `AttributeError` on clean exits or `--help` under Typer 0.26+.
- Fixed successful builds being reported as failed in triage and status commands when post-build dependency graph capture fails or times out.
- Fixed diagnostic messages and dry-run preview output in `build`, `gen-kas`, and `sync` writing to `stdout` instead of `stderr`, ensuring redirected standard output contains only clean payloads.
- Fixed dependency graph capture hanging and indefinitely holding `bitbake.lock` on stuck cooker processes by introducing execution timeouts and process-group termination.
- Fixed stale dependency graph files from prior runs being stamped and attributed to a new build when the capture command exits without updating them.
- Fixed missing setscene cache restore task attributions in timing insights by resolving `_setscene` task variants to their base dependency graph nodes.
- Fixed error diagnostics when loading dependency graphs to distinguish between empty graph files and malformed or unparseable graph syntax.

## [0.31.1] - 2026-09-10

### Added

- A successful build now captures its dependency graph (`task-depends.dot`, `pn-buildlist`) into the run directory, with a `dependency-graph.json` sidecar recording the target and capture time. This is what `bakar insights` needs to compute a critical path offline, and with it the concurrency floor `max(CPU floor, critical path)` - which until now could not render from the CLI because the path required a live `bitbake -g <recipe>` and the recipe is not knowable from a persisted run directory. Both objections are properties of report time; at build time the target is known and a container is already running. Measured cost: ~11s against ~540s builds, 2%.
- `bakar insights --timing` now supplies an offline dependency source from the graph the run captured, so the critical path renders from a persisted run directory and the concurrency floor `max(CPU floor, critical path)` becomes reachable from the CLI for the first time. The graph is correlated to the run before use rather than trusted for sitting in its directory: consecutive builds of one target produce near-identical graphs, so a mis-correlated one does not look wrong, it looks like an answer. A graph captured outside the run's window is refused with the window named, and every refusal carries its own reason rather than a blank line.
- The capture payload is sequenced `bitbake -g <target>; rc=$?; bitbake -m; exit $rc` - with `;` rather than `&&` deliberately. `bitbake -g` leaves a cooker server holding `build/bitbake.lock`, and the failure case is precisely the one that most needs the unlock: an `&&` would short-circuit and strand the lock, which does not fail the build that stranded it but the next one. It runs with `SHELL` pinned to bash, because kas hands a `-c` payload to `$SHELL` and the login shell on this fleet is fish, which rejects `rc=$?` at exit 127 before bitbake starts.

## [0.31.0] - 2026-09-10

### Added

- `bakar insights --timing` now reports four buildstats-derived sections beside the existing timings: the buildstats join, the CPU floor, the concurrency floor, and per-task-type churn columns. The report previously computed a duration-weighted critical path but could not say whether that path was the build's actual constraint, because the bound that answers it - `max(CPU floor, critical path)` - needs per-task CPU seconds that bakar collected nowhere. On the reference build the CPU-only figure read 11.9% headroom while the real figure was 1.1%, so a campaign acting on the first would have spent effort on scheduling against a build that was already dependency-bound.
- Every CPU-derived figure is gated on a join rate between executed tasks and buildstats records, and no duration appears anywhere in the output when that rate falls below 95%. A floor computed over a partial task set is arithmetically fine, factually a floor for a smaller build, and indistinguishable from a correct one in its formatting - so the rate is the gate rather than a footnote.
- The concurrency floor names which of the two bounds binds, CPU capacity or the critical path. A bare maximum cannot distinguish a dependency-bound build from a throughput-bound one, which is the confusion that made the 11.9% figure above read as actionable.
- The CPU floor divides by the core count recorded on the build host at capture time rather than by the analysing host's. bakar writes the run artifact on the build host, so it can record the real divisor; deriving it at analysis time means the same capture yields a different floor on every machine that reads it, with nothing printed to say which was used.
- Churn columns aggregate `minflt`, `majflt`, `syscalls` and bytes written per task type, read by field name rather than column position. The minor-to-major fault ratio ranks 21 task types across 3.68 orders of magnitude on a real capture, which is what separates process-churn-bound work from I/O-bound work - the two were indistinguishable on wall-clock alone.

### Changed

- `bakar.insights_timing.timing_report` gained a keyword-only `buildstats_source` parameter. It is optional and degrades to explicit unavailable notes when omitted, so existing callers are unaffected and the `top_slowest` and `critical_path` sections are byte-identical for any input that produced them before.
- The event-log artifact gained a `host` block recording the build host's core count and parallelism settings, and `SCHEMA_VERSION` moved from 4 to 5. The addition is additive and no consumer of the persisted artifact gates on the version.

### Fixed

- Non-finite task durations (`NaN` and `Infinity`) in event logs are now rejected when computing task rollups and updating baseline timing stores, preventing malformed durations from corrupting persisted baselines.

## [0.30.0] - 2026-09-09

### Added

- Added a `bakar sstate-seed` subcommand that populates and inspects the native/cross sstate seed, and reports the `SSTATE_MIRRORS` line that consumes it. Seeding the native toolchain measured 26.4 min to 9.0 min on a `core-image-minimal` build (65% of wall-clock), the largest single build-time effect recorded on this fleet, but it previously required an out-of-tree script and a hand-written `sstate_mirrors` string. Seeds are keyed by oe-core release codename via the same resolver that keeps buildtools toolchains apart, because the objects are target-independent (`sstate.bbclass` prefixes every native/cross/crosssdk object with `${NATIVELSBSTRING}`) but release-dependent (native hashes move with oe-core), so one seed serves every MACHINE and image on a release and none serves two releases. `--status` reports a seed built for a different release as stale: it is inert rather than wrong, which otherwise looks identical to a working seed until someone compares build times.
- Added `bakar.buildstats`, a reader for bitbake's per-task buildstats tree. bakar previously read this nowhere, so wall-clock was the only dimension available and the CPU floor - the bound that says whether a build is dependency-bound or throughput-bound at all - could not be computed. CPU time is read from the `rusage ru_utime`/`ru_stime` lines rather than the bare `utime`/`stime` ones: a task file carries both, the first in seconds and the second in clock ticks, and reading the wrong pair inflates CPU by roughly two orders of magnitude. Discovery reports `absent`, `empty` and `parsed` as distinct outcomes, because a tree that was never found and a build that recorded nothing both yield zero tasks and mean opposite things.
- `bakar insights` now reports the sstate regime, printed above the timings it qualifies. Two builds of one target in different regimes differ by 65% on this fleet (26.4 min cold against 8.9 min seeded), so every duration in the report is comparable only against another run in the same regime - and a report that omitted it invited exactly the comparison that cannot be made. The data was already captured in `bitbake-events.json` and simply never surfaced. A run whose setscene counters are all zero AND which recorded no tasks reports as *unmeasured* rather than cold, because `eventlog` returns a zero-seeded block verbatim when bitbake's raw log is missing, and reading those zeros as a cold build would record an unmeasured run as a measured one on the success path.
- `bakar sstate-seed` gained `--workspace`, naming the tree the oe-core release is read from. The checkout that owns a seed is not always a bakar workspace - the benchmark tree carries oe-core and none of the workspace markers, and it owns the seed that actually pays off - so without this the one seed worth having could not be named.
- Fixed `bakar sstate-seed` copying the destination into itself when it sits inside the source. Migrating a flat `.native-seed` into its release-keyed `.native-seed/<release>` is the ordinary upgrade path, and a release codename is never two hex characters, so the destination was taken for a `${NATIVELSBSTRING}` prefix directory and recursed.
- A build now consumes a populated seed for its release automatically when `sstate_mirrors` is not configured, and says so on the build's first lines. An explicitly configured `sstate_mirrors` always wins and is never appended to. The announcement is deliberate rather than incidental: at 65% of wall-clock, a run that quietly picked up a seed is not comparable with the run before it, and this project already lost a benchmark baseline that way when a seed appeared mid-campaign and no run recorded which side of it that run was on. Only a seed carrying bakar's own marker is wired in, so a half-copied or hand-made directory is never adopted as though bakar had vouched for it.

### Changed

- **BREAKING (Python API).** `bakar.config.resolve()` now takes a single
  `ResolveRequest` instead of nine keyword-only arguments. A caller written as
  `resolve(workspace=ws, bsp_family="nxp")` raises
  `TypeError: resolve() got an unexpected keyword argument 'workspace'` and
  becomes `resolve(ResolveRequest(workspace=ws, bsp_family="nxp"))`. The field
  names are unchanged, so the migration is mechanical. `resolve()` is
  documented in `ARCHITECTURE.md` as a public surface, which is why this is
  called out here rather than treated as internal.
- **BREAKING (Python API).** `bakar.steps.stress_parse.run()` takes a single
  `StressParseContext` instead of ten arguments, on the same terms.
- No CLI surface moved. Every command keeps its flags, its short flags, its
  help text and its parameter count; `--help` output is byte-identical to the
  previous release for all eight commands.

## [0.29.3] - 2026-09-03

### Fixed

- Fixed false build failure reports during remote dispatch when the remote host uses a non-Bash login shell (such as Fish).

## [0.29.2] - 2026-09-03

### Added

- Added `bakar stop --on <host>` to stop a build dispatched with `bakar build --on <host>`. A detached build outlives the terminal that started it, so Ctrl-C there no longer reaches it; the new flag walks the same SIGINT-then-stop ladder the local stop does, and needs no workspace or run-id. It stops one build: a host that takes `--on` dispatches is a shared builder, so when several are running they are listed and nothing is signalled until you pass `--all`.

### Fixed

- Fixed `bakar build --on <host>` losing the remote build when the local dispatcher died. The build ran as a child of the ssh session, so sshd's SIGHUP killed it - observed taking down a 50-minute build. It now runs under a transient `systemd-run --user` unit on the remote and the local side only tails its log, so a Ctrl-C, a dropped link or a killed dispatcher costs the log stream and nothing else. Remotes without a usable `systemd-run --user` fall back to the previous behaviour.
- The detached build's log and exit-code sentinel live under the remote's `$XDG_RUNTIME_DIR` (0700, per-user) rather than `/tmp`. The log path is disclosed in the transient unit's argv and the `.rc` sentinel does not exist until the build ends, so on a world-writable `/tmp` any other local user could write it and make a failed build report success.
- The transient unit carries the ssh session's `SSH_AUTH_SOCK`, proxy and TLS trust-store variables. A transient unit inherits the user manager's environment, not the session's, so a `protocol=ssh` fetch with an agent-forwarded key, or a fetch through a corporate proxy, failed on the detached path only.
- Losing the remote log stream exits 75 rather than 255, and no longer prints run-id triage narration about a build that is healthy and still running. 255 is a code a remote build can genuinely produce, so the two were indistinguishable.
- The log follower no longer declares a healthy build lost seconds after dispatch: `systemd-run` returns when the job is enqueued, and the liveness backstop read `activating` as gone. It now treats `activating` as live, requires several consecutive failed probes, and carries the launch script's own manager-bus guards.

## [0.29.1] - 2026-08-27

### Fixed

- Fixed `bakar build` rejecting an entry kas YAML that lives in a repository beside `meta-avocado` rather than inside it. kas refuses to concatenate config files across repositories, so a config in another repo has to include the `meta-avocado` one and become the entry point; that shape previously failed with "kas YAML ... is not inside a meta-avocado repository".
- Fixed the build directory for such an entry YAML landing inside its own repository instead of a sibling `build-<stem>` directory.
- Fixed `MACHINE` going unresolved for a config reached through a `{repo, file}` include, which sent artifacts and the CVE report to `deploy/images/generic`.

## [0.29.0] - 2026-08-27

### Added

- Added `--cve` flag to `bakar build` to generate a CVE report correlating runtime packages with unpatched vulnerabilities upon build completion.
- Added `--sbom` flag to `bakar build` to filter per-image SPDX documents into publishable inventories under `deploy/avocado-sbom`.
- Added automatic publication of filtered SBOM inventories into package feed snapshots when combining `--sbom` with `--feed`.

## [0.28.0] - 2026-08-26

### Added
- Added `--feed`, `--feed-release`, and `--feed-channel` options to `bakar build` to automatically stage RPM artifacts into the package feed and update the repository index upon successful builds.

### Fixed
- Fixed remote dispatch (`bakar build --on`) deleting remote package feed directories and symlinks during workspace synchronization.

## [0.27.1] - 2026-08-23

### Fixed
- `bakar feed doctor` now answers with no workspace at all. It resolved a `BuildConfig` first, so the first command after `pip install bakar` reported "Not inside a BSP workspace" instead of checking the host tools - and "can this machine build a feed" is exactly the question that has an answer before any workspace exists. The host tier (interpreter, platform, `createrepo_c`, bash, tar) now runs regardless and keeps its exit code; the feed-path and build-output tiers are skipped and say so.

## [0.27.0] - 2026-08-23

### Added
- Added the `bakar feed` command surface: `sync`, `index`, `serve`, `stop`, `status`, `gc` and `doctor`. `sync` stages a finished build and renders every repository its `avocado-repo.map` declares, at both the head path and under `snapshots/<id>/`, writing the snapshot pointer last so an interrupted sync leaves the previous pointer rather than announcing a snapshot whose repositories are missing. `serve` binds loopback: `python -m http.server` binds every interface when given no `--bind`, which was measured publishing the whole feed root - packages, snapshots and the state directory - to anything that could reach the host, while the CLI printed `http://localhost`. It also records the port it

## [0.26.0] - 2026-08-21

### Added
- Added seven `bakar doctor` checks that verify the host uninative tarball's wiring, all gated on `[build] uninative = true` in host mode on an Arch-family host. `uninative-fragment` (BLOCK) asserts the `yocto-uninative-tarball` fragment is actually installed - the overlay gate keys on that file existing, so a missing package previously dropped the whole wiring without a word and the `require`'s loud parse failure never got a chance to fire. `uninative-glibc` (BLOCK) asserts the fragment's `UNINATIVE_MAXGLIBCVERSION` is at least the buildtools sysroot's glibc, which is the number bounding the version nodes native

## [0.25.0] - 2026-08-05

### Added
- Added a `bakar doctor` pre-flight check for NFS delegations on the build device. When this host exports the build tree over NFS and a peer holds read delegations on it, every conflicting local open must recall one first, blocking in the kernel's `__break_lease` for up to `/proc/sys/fs/lease-break-time` seconds (45 by default) per file. A parse touching thousands of files then makes the build indistinguishable from a hang - a ~0% CPU cooker with no parser children while keepalive pings keep answering "Still alive!" - with the cause visible only in `/proc/locks`. The check counts delegations on the build directory's device and warns above 500. `Severity.WARN`, never a block: the stall depends on which files actually conflict, and it clears once the peer returns the delegations.
- Added `bakar getvar --flag FLAG` and the inline `VAR[FLAG]` spelling to query BitBake variable flags (e.g. `do_compile[noexec]`, `UNINATIVE_CHECKSUM[x86_64]`). Both forms normalise to the same `bitbake-getvar -f FLAG VAR` call. Supplying both at once exits 2; combining `--flag` with `--history` exits 2. Note: `-f` remains `--manifest`; `--flag` is long-only.
- `bakar getvar` now writes the resolved value to stdout and all diagnostics (kas progress banners, error text, phase labels) to stderr, so `v=$(bakar getvar MACHINE -f ...)` works correctly in scripts without capturing diagnostic noise. `--history` source locations also go to stdout; the heading goes to stderr.
- Added a `uninative` user-config toggle (`bakar settings set build.uninative true`, env `BAKAR_UNINATIVE`). When enabled on an Arch-family host in host mode with the `yocto-uninative-tarball` package installed, bakar appends a new overlay that points uninative at a tarball built from the host's own glibc commit, preventing oe-core's `UNINATIVE_MAXGLIBCVERSION` cap from silently disabling uninative and invalidating shared sstate caches mid-stream. Default off: enabling it changes `NATIVELSBSTRING` to `"universal"` and must be an explicit per-workspace decision. Container-mode builds are excluded because the fragment embeds absolute host paths absent inside the kas-container image.

### Fixed
- Fixed `bakar bitbake <recipe>` failing on the second run of the same target with `Failed to start transient scope unit: Unit bakar-bitbake-<hash>.scope was already loaded or has a fragment file`. bitbake's memory-resident cooker (`bitbake-server`) deliberately outlives its client, and as the only process left in the scope's cgroup it kept the unit `active running` after the build had finished, so the existing `reset-failed` cleanup correctly declined to touch it and the deliberate same-config collision guard fired against a scope with no build in it. bakar now inspects the scope's cgroup before launching and stops the unit only when nothing but that idle cooker remains. A scope holding a live `kas`/`bitbake` client or a `bitbake-worker` is never touched - so a genuinely concurrent same-config build still collides as intended - and an unreadable cgroup is treated as busy.
- Interrupting a build with Ctrl-C and immediately re-running it no longer fails with `Unit bakar-<suffix>-<hash>.scope was already loaded or has a fragment file`. The interrupted build's `kas` client and its parser processes are still exiting at that moment, so the scope reads as busy and the idle-scope reclaim above declined to touch it. bakar now waits up to 15 seconds for a loaded scope to drain before treating it as a concurrent build. The wait is gated on a unit of that name actually being loaded, so an ordinary build never pays for it, and a genuinely concurrent build never drains and so still collides as designed.
- A build that fails before bitbake produces any output (a scope collision, a missing `kas`/`kas-container`, a kas config error) now prints the tail of `kas.log` instead of only `exit_code=1` with a misleading `0 warnings, 0 errors` and a `bitbake event feed inactive` warning. The real error previously appeared only in `kas.log`, which users had no reason to open. The dump is suppressed when the live UI already reported a genuine bitbake failure.
- `bakar getvar` failure output previously truncated and corrupted error messages at 80 columns (Rich's non-TTY wrap width) and interpreted bracketed text such as `[sha]` as markup, causing kas `RepoRefError` messages to lose the repository name, branch, and commit hash and leaving only an orphan fragment like `as commit`. Failure text is now written verbatim through `typer.echo` to stderr, with a phase label (`checkout`, `parse`, `build`, or `undetermined`) prepended. `--json` mode extends the error document with `phase` and `error` fields carrying the same information in machine-readable form.
- `bakar getvar` now passes `--value --ignore-undefined` to `bitbake-getvar`, so an unset variable returns an empty value and exits 0 rather than exiting non-zero. Exit 0 now exclusively means "the query ran"; a non-zero exit always means the query could not be dispatched or bitbake itself failed - never that a variable was absent.

## [0.24.0] - 2026-07-27

### Added
- Added `local_tmpdir_base` configuration option to redirect BitBake's `TMPDIR` to a node-local filesystem (e.g., for NFS-backed workspaces where bitbake rejects NFS-resident `TMPDIR` paths). When set in `[build]` of the user config or `.bakar.toml`, the build tmp is placed at `<local_tmpdir_base>/<bsp_root>-<machine>` and the `--clean` paths follow the redirect automatically.
- Added `stress-parse` support for bring-your-own kas YAML: passing a positional kas YAML (with optional colon-separated overlay chaining) now works without a `--manifest`, enabling stress-parse on meta-avocado and generic kas-only projects.
- Added `bakar doctor` pre-flight checks for the systemd build scope: warns when no reachable user manager is available (build runs unscoped, losing session-survival and OOM-victim protection) and when resource-control weights (`scope_cpu_weight`/`scope_io_weight`) are re-enabled in config.
- Added NFS-safe lock-ownership markers (`.bakar-lock-host`) so that on a shared NFS `TOPDIR` a fleet node never deletes, signals, or overwrites a lock file belonging to a live build on a peer node.
- Added `bakar doctor` workspace-filesystem check for NFS negative-lookup caching: warns when an NFS mount lacks a bounding `lookupcache` option or a sufficiently low attribute-cache timeout, which can cause one fleet node to mis-observe a peer's live lock as absent.
- Added `bakar doctor` cgroup v2 pre-flight check: warns when resource-control properties are configured but the host runs a cgroup v1 or hybrid hierarchy where those properties are silently ineffective.

### Changed
- The buildtools-extended cache is now keyed on the Yocto release codename (e.g., `scarthgap`) read from `meta/conf/layer.conf` instead of the oe-core HEAD commit hash, so a provisioned toolchain stays valid across all commits on the same release branch.
- `scope_memory_high` and `scope_memory_max` now default to `0.0` (disabled). Memory ceilings are opt-in; a default build runs under no cgroup memory limits, avoiding soft-lockup panics and zram-spill stalls on workstation-class hosts. `MemorySwapMax=0` is now emitted only when `scope_memory_max` is explicitly set.
- `scope_cpu_weight` and `scope_io_weight` now default to `0` (disabled). CPU/IO cgroup controller weights are opt-in; enabling them on a default install was causing I/O priority-inversion stalls that hung the interactive session during heavy builds such as Chromium.
- `MemoryHigh` is now emitted only when `scope_memory_max` is also set; a `scope_memory_high`-only configuration is warned about and ignored rather than emitting a partial cap that can cause reclaim-and-swap thrash.
- `bakar stop` now respects lock-ownership markers: it refuses to scan run directories, read PIDs, send signals, or remove launch records when the owning host cannot be confirmed, printing the holding host name instead.
- The `bakar doctor` bitbake-lock check now delegates all ownership determination and removal to `clear_stale_bitbake_locks`, producing accurate, actionable diagnostics for peer-held, unattributable, and locally-held lock states instead of performing a separate local PID probe.
- The `bakar doctor` workspace-filesystem check now distinguishes two independent failure axes: a resolved `TMPDIR` on NFS is a `BLOCK`-level failure (matching bitbake's own sanity abort), while a workspace on a non-network blocking filesystem (vfat, exfat, ntfs) remains a `WARN`. A workspace on NFS with a confirmed local `TMPDIR` override now passes.
- The `--dry-run-script` checkout step now uses `kas build` (host mode) or `kas-container checkout` (container mode) to match the actual invocation, rather than always emitting `kas-container checkout`.
- Host mode is now the documented and structural default; documentation corrected to reflect that `kas_container_image` no longer auto-selects the container path and that container mode requires an explicit opt-in (`--container`, `BAKAR_CONTAINER`, or `[build] container`).
- Workspace root resolution for generated build YAMLs (e.g., `build-qemux86-64/avocado-bakar.yml`) now correctly walks up to the first ancestor holding `.bakar.toml` or a `meta-avocado/` subdirectory, so `--on` dispatch and `KAS_WORK_DIR` target the real workspace root.
- `bakar build --on <host> --delete` now preserves remote-only directory checkouts that are absent on the local side, excluding them from the rsync `--delete` sweep instead of silently wiping them.
- The `kas dump` doctor check now runs with `KAS_WORK_DIR` pinned to the workspace root, preventing spurious validation failures when invoked from a per-machine build subdirectory.
- The chromium family (`chromium-ozone-wayland`, `chromium-x11`, `qtwebengine`) is removed from the sccache distributed-build allow-list; these recipes build locally with the unwrapped compiler to avoid `rustc -Clinker` failures caused by a space-separated sccache wrapper.
- The NFS `lookupcache=positive` diagnostic now also recognises the kernel-abbreviated form `lookupcache=pos` as a correctly bounded configuration, eliminating false warnings on properly configured mounts.

### Fixed
- Fixed a hard system freeze: a stale transient build scope left by a SIGKILL, OOM, or reaper no longer blocks the next same-config build with a cryptic exit 1; `reset-failed` is run before scope creation to flush the dead unit.
- Fixed `is_meta_avocado` mis-classifying generated build YAMLs as non-meta-avocado builds, which caused `KAS_WORK_DIR` to point at the build subdirectory and prevented kas from resolving root-level layer checkouts.
- Fixed the _remote_only_dirs helper crashing with `FileNotFoundError` when the local workspace path does not exist on the current host (e.g., in CI), falling back to no extra excludes instead of aborting the dispatch.
- Fixed `stress-parse` lock and socket removal using the hardcoded path `build/` instead of the configured `build_dir_name`, which caused it to miss the correct directory for BSP families such as `qcom-wayland`.
- Fixed a duplicate terminal event emitted when a lock-ownership refusal (`LockHeldByPeerError`) occurred during build launch; the outcome is now reported exactly once with the correct reason instead of also emitting a spurious `wrapper-crash` event.
- Fixed `bakar stop` hardcoding the run-directory path to `"build"`, causing it to scan the wrong directory for BSP families that produce a `build-<distro>` directory.
- Fixed `is_path_on_nfs` not resolving symlinks before comparing against `/proc/mounts` mount points, which could cause a symlinked NFS path to be reported as local and bypass the lock-ownership safety check.

## [0.23.0] - 2026-07-20

### Added
- Added `--mold` and `--mold-baseline` CLI flags to opt into the [mold](https://github.com/rui314/mold) linker for target builds. `--mold` routes an allow-listed set of recipes through mold; `--mold-baseline` injects `ld.bfd` over the same set for symmetric A/B link-time comparison. The two flags are mutually exclusive. A `--mold-global` flag enables mold across all recipes (deny-list gating chromium and self-pinning recipes such as glibc). Combining `--mold-global` with `--mold-baseline` measures the full-image bfd baseline, a valid counterpart to a `--mold-global` run. The mold arm records per-link timing covariates (wall time, nproc, load average, thread count) to a JSON-lines log; `bakar` exposes an aggregation and comparison interface over that log.
- Added a `bakar doctor` pre-flight check that verifies the build-host compiler is C++20-capable before starting a mold build (mold's native recipe requires C++20). In container mode the check is skipped with an informational message since the compiler lives inside the image.
- Added `bakar build --on <host>` for remote single-host build dispatch. The dispatch preflights SSH reachability and verifies that the remote `bakar` installation is content-identical to the local one (based on a hash of installed sources and overlays, surfaced in `bakar --version`); a mismatch aborts unless `--yes` is supplied. It rsyncs the working tree (uncommitted edits included) to the same path on the remote with `--delete`, gated behind a dry-run preview showing only deletions and an interactive confirmation (`--yes` bypasses the prompt). A failed dry-run preview aborts rather than prompting. `BAKAR_*`/`KAS_*` environment overrides are forwarded to the remote; `BAKAR_SCCACHE_DIST` is forced off by default (`--sccache-dist` opts back in). The remote output streams live; the remote run-id and a copy-pasteable `bakar triage <run-id>` command are surfaced on completion, and the remote build's exit code propagates.
- `bakar --version` now includes a short content-identity hash covering installed sources and overlays, making it possible to detect overlay drift between the local and remote `bakar` installations.
- Added `bakar stop --timeout <seconds>` (default 30 s) to bound the graceful SIGINT wait before escalating to a force-kill. Previously the wait was unbounded, causing `bakar stop` to hang indefinitely when a BitBake cooker wedged on dead client file descriptors. Escalation now scans `/proc` for processes carrying the build's lock/socket paths, walks the process tree to reap the cooker, its workers, and any reparented orphans, and removes stale `bitbake.lock`/`bitbake.sock` only after confirming no live process still holds them. Container builds additionally `docker rm -f` the build container. Passing `--timeout 0` restores the previous unbounded wait.
- Builds now run inside a transient `systemd --user --scope` by default, placing them in a dedicated cgroup that survives session teardown (SSH disconnects and terminal closes no longer kill the build). The scope enforces a `MemoryMax` hard ceiling, a `MemoryHigh` soft throttle, a positive `OOMScoreAdjust` (so the build is the OOM victim under global pressure), and reduced `CPUWeight`/`IOWeight` for host responsiveness. All limits are configurable under `[build] scope*` in the config file, and `--no-scope` opts out globally. When `systemd-run` is unavailable (WSL, minimal containers) the build falls back to an unwrapped launch with a warning.
- Added support for Qualcomm QLI manifest builds (`bakar build -f <qcom-manifest.xml>`). Family detection, `repo init`/sync, `setup-environment` sourcing (with `MACHINE`/`DISTRO`/`QCOM_SELECTED_BSP`/`EXTRALAYERS`), buildtools-extended pinning, and direct `bitbake` execution are all handled. The build runs inside a transient systemd scope for the same session-survival and memory-ceiling guarantees as other build families. `bakar monitor`, `bakar log`, and `bakar triage` work for qcom runs: `BB_DEFAULT_EVENTLOG` is set so the event log is written to the run directory, and workspace-content-based family detection resolves the correct run directory when the working directory gives no signal.

### Changed
- `bakar stop` now reports the specific resources that could not be cleaned up and exits 1 when any remain, rather than always reporting success.
- The `hashserv`/`prserv` central-tier daemons are now enabled via `systemctl enable --now` of the packaged `avocado-buildservices` systemd units (which carry correct `--nohist` monotonic PR defaults) rather than being spawned ad-hoc, preventing PR regression across rebuilds.
- The git-identity doctor check now descends into `layers/` (qcom) and `sources/` (nxp/ti) subdirectories to find a real sub-repository when no immediate workspace child is one, so `includeIf`-based per-tree identities resolve correctly for the qcom QLI tree layout.

## [0.22.0] - 2026-07-15

### Added
- Buildtools-extended toolchain installs are now scoped to the openembedded-core release commit, preventing a toolchain built for one Yocto release (e.g. scarthgap) from silently satisfying a build against a different release. The `BAKAR_BUILDTOOLS_DIR` environment variable remains an unconditional override.
- `bakar prefetch` now accepts an `--image` / `-i` flag to specify an arbitrary fetch target without modifying configuration files. Workspaces backed by a raw bbsetup environment are now supported, defaulting to `core-image-minimal` when no image is given for generic or bbsetup BSP families.
- `bakar monitor` now shows ccache hit/miss statistics for plain ccache builds (previously only sccache-dist cluster information was shown, even when ccache was the active cache). The display mirrors the build-time UI: sccache-dist active shows cluster and daemon stats, otherwise ccache active shows hit/miss rate.
- The normalized bitbake-events artifact (schema v3) now captures PSI (Pressure Stall Information) samples and disk pressure events, including `MonitorDiskEvent`, `DiskUsageSample`, and `DiskFull` records. Schema version bumped to 4 with the addition of a `cache_backend` field on task rows.
- PSI pressure samples collected during a build are now persisted to `psi-samples.json` in the run directory after the build completes, enabling post-hoc analysis of CPU, IO, and memory pressure trends.
- Disk usage is sampled every 5 seconds during a build and persisted to `disk-samples.json` in the run directory, providing visibility into storage consumption over the build lifetime.
- Added `bakar insights` command to analyze a completed build run's performance from its persisted artifacts. Reports four independently-selectable sections: sstate cache hit/miss breakdown per recipe, per-task wall-clock timing ranked by duration with historical baseline annotations, PSI CPU/IO/memory pressure time-share with a dominant-resource verdict, and disk-usage growth with an optional threshold warning. Defaults to the latest run under the workspace's search roots when no explicit run ID is given.
- `bakar stop` now correctly tracks and signals the detached `bitbake-server` process (which leads its own session via `bb.daemonize`'s double-fork). Previously, `bakar stop` reported "stopped" while the real bitbake-server continued dispatching tasks.
- `bakar stop` now accepts a `--timeout` option to bound the graceful-wait escalation period. The corresponding `[build] stop_grace_seconds` config key (default `0`, preserving the previous unbounded wait) allows a default grace period to be set for non-interactive callers such as scripts.
- The sccache distribution overlay now correctly handles recipes that select the clang native toolchain via `TOOLCHAIN_NATIVE` (e.g. `libcxx-native`, `compiler-rt-native`) or via `TCOVERRIDE` (e.g. `chromium-ozone-wayland`), rather than silently overwriting their compiler selection back to gcc. `clang-native` is also added to the sccache distribution allow-list.
- Every build now includes a cache-classify overlay that attaches a per-task cache backend annotation (sccache, ccache, or none) to the normalized event log and the live build UI. The cache backend is visible as a badge column in the running-task table and as a `cache=` token in the plain-text status line.
- The live build UI and `bakar monitor` now display a per-task cache backend badge indicating which compile cache backend (sccache, ccache, or none) is handling each running task.
- Added a `show_baseline_drift` boolean configuration option (`[build] show_baseline_drift`, env `BAKAR_SHOW_BASELINE_DRIFT`, default `false`) that gates loading of historical task-duration baselines. When disabled, the live UI skips baseline I/O entirely.

### Changed
- The buildtools-extended download size estimate shown during `bakar setup` is corrected from ~63 MB to ~500 MB, and the description now notes that `install-buildtools` fetches silently via `wget -q`, explaining why the step produces no output for several minutes.
- The GLIBC locale generation cap (`en_US.UTF-8` only) has been removed from the generic tuning overlay. Full locale generation now runs by default, satisfying locale `RDEPENDS` (e.g. from `m4-ptest`) without requiring per-recipe bbappends, at the cost of a slower cold `glibc-locale` build.

### Fixed
- `bakar prefetch` no longer passes the literal string `"generic"` to bitbake as a fetch target for generic/BYO kas YAML workspaces. It now correctly defaults to `core-image-minimal`.
- `bakar prefetch`'s bbsetup path now respects image overrides from environment variables, workspace config, and presets; previously these were silently discarded. A `ValueError` from an unresolvable machine now produces a clean error message instead of a raw traceback.
- `bakar insights --timing` now correctly annotates tasks with historical baseline data using the BSP/machine/mode-scoped timings file that real builds write to, rather than a default path that is never populated.
- `bakar insights` no longer crashes with a `MarkupError` when a `DiskFull` event message contains bracketed paths (e.g. `[/mnt/data]`) in Rich markup output.
- The critical-path computation in `bakar insights --timing` now correctly weights graph nodes by recipe duration rather than edges, and strips version suffixes from recipe names before looking up durations, so the longest blocking chain is computed correctly on real build data.
- `bakar insights --pressure` no longer misreports a dimension with no usable readings as a measured `0.0%`; it now correctly signals data unavailability in that case.
- `bakar insights --disk` no longer reports `0 bytes` of growth when the disk sampler fired exactly once during a short build; it now correctly signals unavailability when fewer than two samples are available.
- The cache-classify layer is now materialized on disk before every build and `bakar bitbake` invocation. Previously the overlay referenced a layer path that was never created, which would have caused a kas parse failure on every real build.

## [0.21.0] - 2026-07-08

### Added
- Added `--full` mode to `clean-cache` that performs a complete cold-reset of the sccache-dist cluster: stops hashserv/prserv daemons, empties the shared sstate directory in-place (preserving NFS export inodes), wipes build directories, clears the local sccache client cache, wipes the local ccache directory, and resets the sccache-dist server on all nodes over SSH. Includes `--dry-run` support, a live-build guard (refuses to run while bitbake is active unless `--force` is given), and post-reset verification that distributed compilation recovered.
- Added a `cluster` boolean setting (default `false`) to user and build configuration, controllable via `BAKAR_CLUSTER`, that gates cluster-mode preflight checks so a single-node build is never blocked by cluster-only diagnostics.
- Added cluster-mode doctor preflight checks for the central hashserv and prserv endpoints (`check_central_hashserv`, `check_central_prserv`): an unreachable endpoint is a blocking failure, an unset or loopback endpoint is a warning. These checks only run when cluster mode is enabled.
- Added a cluster-mode doctor preflight check (`check_shared_cache_mounts`) that verifies the shared sstate, downloads, and ccache directories are on NFS mounts and are writable. A non-NFS or unwritable sstate/downloads directory is a blocking failure; a local ccache directory is a warning.
- Added `--plain` / `--ci` and `--rich` global flags to force plain or Rich output mode. Plain mode produces ANSI-free, glyph-free, line-oriented output suitable for CI logs; Rich mode forces the interactive display even when output is piped. Passing both flags exits with an error.
- Build output now automatically switches to plain (ANSI-free) mode when stdout is not a TTY or a CI environment variable is set, so piped and CI logs are readable without manual flags.
- `bakar monitor` now produces plain, ANSI-free output in non-TTY and CI environments (or when `--plain` is passed), including the `--once` path. `--json` output is unaffected.
- The build UI now shows a live cache badge displaying the cumulative compiler cache hit rate and, for sccache-dist builds, a distributed-compilation verdict alongside existing build progress.
- A per-build cache summary line is now printed after the build completes, showing the delta hit/miss counts for the build rather than lifetime daemon totals. The line is prefixed with `bakar[cache]` for reliable CI log parsing.
- Added ccache statistics persistence to the build run directory (`ccache-stats.json`), providing a structured artifact for post-build cache analysis comparable to the existing sccache stats artifact.
- `bakar report` now reads and displays ccache hit/miss counters from `ccache-stats.json` when present, shown as a distinct section in both human-readable and JSON output. The label correctly reflects whether the counters represent this build or lifetime totals.
- For BYO builds (`bakar build some.yml`), the post-build artifacts path and hints now correctly reflect the `machine:` value declared in the kas YAML rather than the generic placeholder.
- `bakar layers --status` now issues a single `bitbake -e` call to retrieve all layer status variables instead of one subprocess per variable, significantly reducing startup overhead.
- `bakar inspect --recursive` now reads the `pn-buildlist` file instead of parsing `bitbake -g` stdout, eliminating build-log noise lines (progress messages) from the dependency list.
- Elapsed build time is now printed on the build-succeeded line, so the total duration is visible after the live UI has closed.
- Daemon stderr from central hashserv/prserv and sccache server processes is now redirected to a persistent log file under the user state directory instead of being discarded, making silent startup failures diagnosable.
- The normalized bitbake events artifact now includes the `run_id` of the build that produced it, making it unambiguously linkable to its originating run.
- `bakar doctor` now continues running all remaining checks even when an individual check crashes, recording the failure as a structured result rather than aborting the entire diagnostic run.

### Changed
- The glibc binary locale generation in the generic tuning overlay is now limited to `en_US.UTF-8` by default, reducing cold build time for glibc-locale. Workspaces or distros that require additional locales can override this setting.
- The `bakar doctor` host-tools check no longer prefixes its message with "GENERIC" for BYO/generic-family builds, where the vendor prefix carries no meaningful information.
- The eventlog artifact schema version is bumped to v2; the `preset`, `release`, and `per_recipe` fields are removed from the normalized output. Downstream consumers such as build-insights and triage can detect the format change via the `schema_version` field.
- `bakar show` now exits with code 2 for unrecognized `--format` values, consistent with `changelog` and `drift`.
- `bakar stop`, `for-all`, `prefetch`, `dump`, `lock`, and `log` now correctly accept `-f <yaml>` to specify a kas YAML, matching the behavior of other subcommands.
- `bakar init` now creates the workspace directory before writing the marker file, preventing a `FileNotFoundError` for bbsetup and generic families.
- `bsp-detect` no longer classifies all `am*` machines as TI; only Sitara-generation boards (`am3xx`/`am4xx`/`am5xx`/`am6xx`) are matched.
- `hashserv stop()` now verifies process identity before sending any signal, preventing accidental signaling of an unrelated process that has recycled the recorded PID. A `PermissionError` during signaling is handled gracefully rather than propagating.
- A corrupted or invalid vendor configuration file now produces a descriptive `ValueError` instead of a raw library exception; BSP family detection falls back to built-in patterns rather than failing.
- Passing a `bsp_family` that conflicts with an active preset's declared family now raises an error immediately rather than silently using the caller-supplied value.
- A docker/podman container runtime mismatch in `bakar cluster-info` is fixed: the active runtime is now detected rather than hardcoded to `docker`, so podman hosts are handled correctly.
- `changelog` and `drift` now validate the `--format` argument before performing any git work, failing fast on an invalid value.
- The build-dir removal progress display no longer shows a time-remaining column, which previously showed unreliable estimates due to uneven subtree sizes.
- Passing an invalid or missing `machine` in a bbsetup config now raises an error with a clear message at translation time rather than emitting `machine: null` into the kas YAML and failing later with an opaque schema error.
- `kas shell` failures (non-zero exit code) are now correctly reported as `step_fail` in the event log instead of `step_ok`.
- Shell command failures in `run_shell` and `run_shell_capture` are now reported as `step_fail` with the exit code, instead of always reporting `step_ok`.
- `stress-parse` now correctly distinguishes a run where no fork-race signature matched but the exit code was nonzero (recorded as `errored`) from a genuinely race-free pass, preventing inflation of the fix-confidence rate.
- `bakar settings set build.cluster false` now correctly stores and reads back a boolean `false` instead of the truthy string `"false"`, which previously silently enabled cluster mode.
- The `hashserv` daemon now reuses its known port on restart instead of respawning on a fixed port after unlinking a stale port file, preventing collisions with a live daemon.
- `lock` now runs `repo manifest` under the configured `bsp_root` instead of a hardcoded path, fixing manifest locking for non-default vendor repo layouts.
- `bakar doctor` crash isolation now preserves the crashing check's registered severity, so a crash in a blocking check remains blocking rather than being silently downgraded to a warning.
- Git subprocess calls in `layers`, `manifest_diff`, and `pin_state` now share a centralized helper with a five-second timeout, preventing indefinite hangs on wedged or NFS-stalled repositories.
- Artifact persistence errors (event log copy, event JSON write, task timing write) after a completed build are now demoted to console warnings and never cause the build to exit with a failure code.
- A corrupted entry in the build timings baseline no longer aborts the build; the malformed entry is silently skipped, consistent with how `load_baselines` handles the same condition.

### Fixed
- Fixed `clean-cache --full --dry-run` no longer triggers a live `sccache --dist-status` subprocess call (which could auto-start the client daemon) when only printing the plan.
- Fixed `clean-cache --full` now exits with code 2 when no sstate directory can be resolved, instead of silently wiping a guessed path.
- Fixed `clean-cache --full` now stops hashserv/prserv daemons before emptying sstate, preventing live daemons from running against unlinked files.
- Fixed `clean-cache --full` prserv stop now correctly resolves the binary from the workspace root and respects the configured `cluster_bind_host`.
- Fixed a file descriptor leak in central daemon and sccache server spawn paths where a failure inside `Popen()` could leave the stderr log file open.
- Fixed duplicate terminal step events being emitted when an exception occurred during post-build artifact persistence.
- Fixed the interrupted-step detector incorrectly flagging normally-completed steps as interrupted; it now recognizes all three terminal event types (`step_ok`, `step_fail`, `step_skip`).
- Fixed I/O errors during event emission (full disk, closed file descriptor) no longer propagate out of the error-reporting path, preserving the "never raises" contract.
- Fixed the `triage` command disagreement between JSON and text mode on a parsed-but-clean artifact with a kas-level failure.
- Fixed the hashserv port and PID readers now handle corrupt state files (`ValueError`) and permission errors in addition to missing files, preventing unexpected exceptions on the not-running path.
- Fixed `lock` running `repo manifest` under a hardcoded path instead of the configured workspace root.
- Fixed a typo in the fork-race hint that read "not a recipe Manual workaround" instead of "not a recipe bug. Manual workaround".
- Fixed IPv6 addresses (both bare `::1` and bracketed `[::1]`) being incorrectly parsed in `split_host_port`, causing healthy IPv6 cluster endpoints to be reported as unreachable by doctor.
- Fixed `bakar report` ccache window label always showing "this build" regardless of whether the persisted artifact contained a lifetime or per-build window marker.
- Fixed the `run_shell_capture` step always reporting success regardless of exit code; non-zero exits now produce `step_fail` events with structured exit code information.

### Removed
- Removed `scripts/clean-all-cache.sh`; its functionality is now available as `bakar clean-cache --full`.
- Removed the `preset`, `release`, and `per_recipe` fields from the normalized eventlog artifact (schema v2).

## [0.20.0] - 2026-07-03

### Added

- `bakar setup` can now provision a central Rust/PostgreSQL-backed hashserv+prserv tier for build clusters that share an `SSTATE_DIR`. Unlike bitbake's single-writer SQLite daemons, the central services are concurrent-writer-safe and keep the PR database off the volatile `TMPDIR`, so hash-equivalence and PRs stay consistent and monotonic when multiple nodes report to one shared sstate. Their endpoints are persisted as the `build.bb_hashserve` and `build.prserv_host` config keys; a build that finds them set points `BB_HASHSERVE`/`PRSERV_HOST` at the shared tier and skips the per-workspace daemons entirely.
- Added a `bakar prserv start/stop/status` subcommand (mirroring `bakar hashserv`) that manages a bakar-owned PR service keyed to the shared sstate, bound to a cluster-reachable address, so PRs persist with the cache lineage across builds and `TMPDIR` wipes and are reachable from other cluster nodes.
- Added a `cluster_bind_host` config key that makes the managed `hashserv`/`prserv` daemons bind and advertise a reachable address instead of `localhost`, so a single shared daemon can serve every node of a build cluster. The default is unchanged (`localhost`), keeping single-node builds untouched.
- Added `bakar sched-triage`, a read-only command that aggregates the sccache-dist scheduler journal and client log into a single report: scheduler misroute rate (bucketed by load), cluster saturation against the admission ceiling, per-compile timers, preprocess-concurrency gauge, and local fallbacks plus remote rustc errors. `--json` emits the structured report and `--events <bitbake-events.json>` joins the poll series to live `do_compile` supply for per-phase cluster utilisation.
- `bakar setup` now auto-provisions the pinned `buildtools-extended` toolchain required by host-mode builds: it runs the workspace's own `install-buildtools` script into a `$HOME` directory and persists the location as the `build.buildtools_dir` config key so `detect_buildtools` resolves it in a fresh shell without a manual `BAKAR_BUILDTOOLS_DIR` export. A new host-mode `bakar doctor` preflight check blocks the build when the toolchain is missing or its native gcc cannot execute against the host kernel ABI. See [docs/setup.md](docs/setup.md).
- `bakar report` now surfaces build-performance metrics: a per-language sccache hit/miss/hit-rate map, a per-node distribution count map, a per-task-family wall-time rollup (`do_compile`/`do_configure`/`do_install`/`do_fetch`/other) and a Go compile subtotal, sourced from build-end stats persisted to the run directory. Both the JSON payload and the human output carry the data, and the human output omits each section when its underlying data is absent.
- `bakar cluster-info` now shows the per-language cache hit/miss breakdown and labels per-language cache (`cache[<lang>]`) separately from the aggregate per-node distribution (`dist[<node>]`), so a per-language miss count is no longer misread as that language having distributed to a node.
- The end-of-build sccache summary now breaks cache hits and misses down per language (C/C++, Rust, Assembler), each with its own hit-rate percentage, instead of reporting only aggregate totals.
- The `bakar build` live UI now surfaces cluster and cache status during the build: sccache-dist builds show a cluster-load line plus the in-daemon cache/distribution line, and ccache builds show a ccache hit/miss line, so distribution health is visible without running `bakar monitor` in a second window.
- `bakar monitor` now shows runqueue progress (`<done>/<total> tasks (<n> left) <pct>%`) and a real elapsed clock derived from the run directory, counts setscene re-runs separately from real task failures (a noisy-but-healthy build no longer reads as collapsing), and reports the managed `hashserv`/`prserv` addresses - or the central-tier endpoints when configured - each with a liveness probe.

### Changed

- The `-w`/`--workspace` flag now changes directory into the resolved workspace before any path resolution, across every command that exposes it, so a relative kas YAML positional argument resolves from outside the workspace (e.g. `bakar stop -w <ws> machine.yml`). An invalid `-w` path (missing or a regular file) exits 2 naming `--workspace`. `bakar init`'s `--workspace` is unchanged.
- `bakar stop` replaces its fixed 60-second grace poll with an unbounded, task-aware graceful wait: it waits until the build process/container is no longer running, rendering live `Waiting for N running tasks to finish` progress from the build event log, with a spinner + elapsed fallback when task progress is unavailable or the log freezes. If the container runtime becomes unreachable across repeated liveness queries it gives up and exits 1; Ctrl-C during the wait escalates to SIGTERM then SIGKILL, and `--force` skips the graceful wait entirely.
- Host execution is now the structural default and the `kas-container` path is an explicit opt-in. A configured container image no longer selects the container on its own; reach the container path with the new global `--container` flag, the `BAKAR_CONTAINER` env var, or a `[build] container` toggle in the workspace/user config. The old `--host` flag, `BAKAR_HOST_MODE`, and `[build] host_mode` are retained as no-op back-compat aliases so existing configs keep parsing unchanged.
- Host-mode builds now enforce the pinned `buildtools-extended` toolchain and refuse to start (`BuildtoolsMissingError`, raised before bitbake is invoked) when it cannot be located via a sourced sysroot, `BAKAR_BUILDTOOLS_DIR`, or the persisted `build.buildtools_dir`, instead of silently falling back to the rolling system gcc and producing non-reproducible builds.
- sccache-dist now distributes compiles on an allow-list (`SCCACHE_INCLUDED_PN`) rather than a deny-list. Only a curated set of heavy-object recipes (the toolchain/LLVM C++ set and large C++ feed packages) route through the shared sccache daemon and the cluster, where the per-object compile cost dwarfs the network round-trip; every other recipe now compiles locally. The non-distributed tail is cached with ccache (the two launchers are now complementary rather than mutually exclusive, so ccache and sccache-dist can be enabled together), giving heavy recipes distribution and the long tail local object caching.
- `PARALLEL_MAKE` and `BB_NUMBER_THREADS` are now derived automatically whenever unset: `PARALLEL_MAKE` tracks the live sccache-dist scheduler CPU total (auto-scaling as servers join) or the local core count otherwise, and `BB_NUMBER_THREADS` is bounded by host RAM and capped at 4× local cores, with a relaxed per-recipe RAM divisor under an actually-reachable sccache-dist cluster to keep more `do_compile` phases in flight. An explicit config value still wins per field.
- Rust compiles (`rust-native` and cargo recipes) are now cached and distributed through sccache via a `RUSTC_WRAPPER` shim that routes rustc through the cluster without tripping cc-rs into wrapping the C compiler; previously they ran plain `rustc` on one node with no caching and no distribution.

### Fixed

- Host-mode sccache-dist builds now actually distribute recipe compiles across the cluster. Previously autotools `do_configure` baked `CC=gcc` into the generated Makefile so `do_compile` never invoked sccache, and `do_compile`'s private network namespace hid the pre-started daemon; sccache now sets `CCACHE` globally and pre-starts a unix-domain-socket daemon that crosses the netns boundary, so every task reaches the shared daemon and native/cross recipes compile on the cluster.
- `bakar stop` now scans run directories newest-first for the first still-targetable run instead of inspecting only the lexically latest one, so a live build is stopped even when a later clean-recipe or second build left a newer but dead run directory.
- `bakar stop` now removes the stale `bitbake.lock` and `bitbake.sock` files from the build TOPDIR after the build process is confirmed no longer running, so the next build is not blocked by a leftover lock; the `bitbake-cookerdaemon.log` is preserved for post-mortem analysis.
- Host-mode `bakar monitor`, `bakar report`, and the build-end stats now read the host client's sccache daemon over its unix socket, so the common (containerless) build path surfaces per-language and per-node distribution data instead of reporting the daemon absent.
- `bakar getvar`, `bakar dump`, and `bakar shell` now print a clean `Error:` line naming the missing host toolchain (and the fix) instead of a raw traceback when `buildtools-extended` is absent.
- Fixed BSP (NXP/TI) family detection being lost when `-w`/`--workspace` chdir'd to the workspace root from inside a BSP subdirectory; the invoking directory is now captured before the chdir so bsp_from_cwd still resolves `ti`/`nxp`.
- `BAKAR_SCCACHE_DIST=0` now correctly disables the sccache-dist overlay even when `config.toml` has it enabled, restoring the documented `BAKAR_*` env-override contract and a clean no-sccache baseline.
- `bakar setup`'s git-identity remediation now writes the identity where the check reads it (via `git -C <probe_dir> config`, not `git config --global`), so it no longer aborts the setup plan when launched outside a git repo and no longer targets a location the check never inspects.
- Clean/from-scratch builds no longer abort at parse in OE's connectivity sanity check; bakar's generic tuning overlay now sets `CONNECTIVITY_CHECK_URIS = ""` (surviving `bakar clean`), since all sources come from the shared `DL_DIR` and the reachability probe is redundant here.

## [0.19.0] - 2026-06-26

### Added

- Added `--sccache-dist` and `--sccache-scheduler` global options (placed before the subcommand, e.g. `bakar --sccache-dist build my.yml`) enabling distributed compilation via sccache-dist across all commands that resolve a build config, including `build`, `getvar`, `dump`, `shell`, `clean-recipe`, and `bitbake`
passthrough.
- Added `sccache_dist` and `sccache_scheduler_url` keys to the `` section of `config.toml` for persistent distributed-compile configuration.
- Added a `bakar-tuning-sccache` kas overlay and a companion `meta-bakar-sccache` BitBake layer (`sccache.bbclass`) that replace ccache with sccache as OE's compiler launcher, grant network access to compiler-bearing tasks, handle cmake recipes, ptest tasks, and kernel-specific tasks, and emit a per-node distribution summary at build end.
- Added a preflight check (`doctor`) for sccache-dist that verifies the `sccache` binary is on PATH, the scheduler is TCP-reachable, the client is not in Disabled state, the `` token is configured, and an end-to-end compile actually reaches the cluster; reports scheduler capacity (server count, CPU count, in-progress jobs) in the preflight message.
- Added `bakar cluster-info` command to query sccache-dist scheduler capacity (servers, CPUs, in-progress jobs, per-node breakdown) and, when a build container is running, report the in-container daemon's cache hit/miss, distributed vs. local compile counts, and a DISTRIBUTING / LOCAL-ONLY verdict.
- Added `bakar monitor` command providing a single refreshing view of a running distributed build: cluster load, bitbake task progress and failures, and build liveness. `--json` emits a single snapshot; `--json --watch` streams NDJSON for CI consumption.
- Added `--sccache-dist` and `--sccache-scheduler` options to `bakar getvar` and `bakar dump` so a distributed build's resolved variables and flattened YAML can be inspected without modifying `config.toml`.
- Added a `bakar-tuning-ccache` overlay that is selected only when ccache is the effective launcher; ccache and sccache-dist are now mutually exclusive by overlay selection rather than add-then-remove.
- Added `ccache` (default `true`) and `rm_work` (default `false`) as `` keys in `config.toml` and `.bakar.toml`, resolved with env (`BAKAR_CCACHE` / `BAKAR_RM_WORK`) > workspace > user-config > default precedence.
- Added `nproc`, `parallel_make`, and `bb_number_threads` as independent `` keys in `config.toml`, allowing compile `-j` and recipe concurrency to be tuned separately (useful for sccache-dist clusters where compile parallelism should span the whole cluster).
- Added `kas_container_image` to the workspace `.bakar.toml` `` table, allowing a per-workspace container image pin that overrides the global `config.toml` setting.
- Added `bakar clean my.yml` (BYO kas-YAML positional) to clean the `workspace/build-<stem>` directory for meta-avocado and other generic BSP builds.
- Added a `scarthgap` (Yocto 5.0 LTS) qemuarm64 example kas config (`examples/kas-qemuarm64-scarthgap.yml`) alongside the existing wrynose example.
- Added a qemuarm64 example kas config (`examples/kas-qemuarm64-wrynose.yml`) for cross-compile validation.

### Changed

- `bakar --host` (and `--sccache-dist` / `--sccache-scheduler`) are now global options placed before the subcommand; placing them after the subcommand is rejected by the parser.
- `bakar clean-cache` now falls back to mtime on `relatime` mounts (Linux default) in addition to `noatime`; only `strictatime` retains the atime-based eviction policy.
- `bakar clean-cache` large prune operations now run in parallel with a progress bar and ETA instead of deleting files serially with no output.
- `bakar clean --all` no longer stops the hashserv daemon when it is shared across workspaces via a common `SSTATE_DIR`; only a workspace-local daemon is stopped.
- The `container_image` config key has been renamed to `kas_container_image` in `config.toml`, `.bakar.toml`, and all related fields; existing config files are migrated automatically on first load.
- Setting `build.kas_container_image` in `config.toml` now correctly propagates `KAS_CONTAINER_IMAGE` to the container subprocess (previously it was honored by `doctor` but silently ignored by the actual build).
- The hash-equivalence database (`BB_HASHSERVE_DB_DIR`) is now co-located with `SSTATE_DIR` so the equivalence index is shared across workspaces that share an sstate cache.
- Workspaces that share an `SSTATE_DIR` now share a single hashserv daemon and DB keyed to that directory, so equivalence mappings computed by one build are visible to sibling builds.
- The hashserv preflight check now reports PASS (at INFO) when the daemon is not yet running but `bitbake-hashserv` is available (the build will start it), and only warns when the binary itself is absent.
- The `bakar doctor` preflight report is now grouped into labelled sections (Compute & parallelism, Tools & container runtime, Caches & storage, Host tuning, Workspace & build config) for easier reading.
- The container-OS Python-version check has been removed; builds using Python 3.14 containers (including `jetm/kas-build-env:5.3-f44`) are no longer blocked.
- The git-identity preflight check now probes a workspace sub-repo (where `includeIf "gitdir:..."` conditionals fire) rather than the workspace root,
eliminating false BLOCK results for developers whose identity comes from per-project `includeIf` rules.
- Memory floor calculation now excludes zram-backed swap (which is physically backed by RAM) and includes only disk-backed swap, preventing false PASS results on zram-heavy machines; the diagnostic message surfaces the excluded zram amount.
- Tuning overlay keys are renamed to a `zz-bakar-NN-*` sort-last scheme so bakar's `local.conf` assignments reliably win over workspace overlay sections.
- `build-dir` removal (`bakar clean`) is now parallelized using the same thread-pool primitive as `clean-cache`, significantly reducing wall time on large OE `tmp/` trees.
- The `bakar doctor` sccache-dist preflight check is now scoped to host-mode builds; in container mode it warns when the configured scheduler URL points to localhost (unreachable from inside the container) instead of probing host-side.

### Fixed

- `bakar getvar` and `bakar dump` now apply tuning overlays (sccache, hashequiv, shared-cache) consistently with `bakar build`, so `getvar CC --recipe <target>` correctly shows the sccache launcher prefix when `--sccache-dist` is active.
- Container-mode sccache-dist builds now actually distribute compiles; previously, `kas`'s `clean_environment` scrubbed `SCCACHE_CONF`, `SCCACHE_DIR`, and `SCCACHE_DIST_SCHEDULER_URL` before bitbake ran, causing the in-container daemon to start config-less and compile everything locally.
- Container-mode sccache-dist builds now fail fast at `BuildStarted` when the scheduler is unreachable or the client is not distributing, instead of silently compiling everything locally for the entire build.
- `bakar build --sccache-dist` with a broken auth token no longer silently falls back to local-only compilation; the preflight guard parses `SCCACHE_CONF` for a `` token and runs an end-to-end compile probe that exercises the token-gated allocation path.
- `bakar --sccache-dist build` now bakes the resolved `-j N` parallelism value directly into the materialized tuning overlay, preventing `kas`'s environment scrubbing from silently reverting the compile parallelism to the default of 16.
- Meta-avocado builds with `--sccache-dist` no longer fail at parse with "layer directories do not exist"; the `meta-bakar-sccache` layer is now materialized under the workspace directory that `KAS_WORK_DIR` points to.
- The `bakar doctor` preflight sccache check no longer reports a false BLOCK for container builds where the host-side TCP probe cannot speak for the
in-container client path. - `bakar doctor` no longer falsely blocks host-mode meta-avocado builds that require `gfortran` or `git-lfs`; those tools are now checked in the preflight and
reported with actionable fix hints before the build starts.
- Workspace `.bakar.toml` sections written as scalars instead of tables (e.g. `build = "x"`) now raise a clear error naming the offending section instead of being silently ignored.

### Changed

- `bakar clean-cache` now falls back to mtime (creation date) for sstate eviction on `relatime` mounts, not just `noatime`. `relatime` updates atime at most once per 24h and any full-tree read (a backup, `du`, or a file indexer) resets every file's atime at once, so atime is not a dependable last-read signal there. Only `strictatime` mounts still use atime. This fixes "Nothing to remove" on relatime filesystems whose atimes were clobbered by a cache-wide scan. See [docs/clean-cache.md](docs/clean-cache.md).
- `bakar clean-cache` sstate deletion now runs across a thread pool and shows a progress bar with an ETA. The previous serial unlink of a large prune (hundreds of thousands of files, hundreds of GiB) ran silently and looked hung; `os.rename`/`os.unlink` release the GIL, so the pool parallelizes the actual disk work.

### Removed

- Removed the `container-os` doctor check that BLOCKed builds on container Python 3.13/3.14. The parser failures it guarded against (the 3.13 fork-in-multi-thread deadlock and the 3.14 forkserver `_pickle.PicklingError`) are handled by the `PYTHONMALLOC=malloc` mitigation in the bakar tuning overlays and by bitbake 5.3+ forcing the `fork` multiprocessing context, so the version gate was a false positive against working images such as `jetm/kas-build-env:5.3-f44`.

## [0.18.0] - 2026-06-18

### Added

- Added `bakar stop`, a command that gracefully halts a running `bakar build` without corrupting in-flight recipe workdirs. It dispatches on execution mode: container builds are resolved by a `bakar.run_id` label injected at launch and signalled inside the container so bitbake runs its own graceful shutdown, while host builds receive a process-group SIGINT, then a 60-second grace period, then SIGTERM and SIGKILL. `--force` skips the SIGINT grace wait; a positional kas YAML targets BYO/generic workspaces (mirroring `bakar build`/`bakar log`), and `--manifest`/`--workspace` resolve NXP/TI workspaces. The persistent `bitbake-hashserv` daemon and other workspaces are never touched. See [docs/stop.md](docs/stop.md).
- Added unclean-stop detection: when a prior build was killed without `bakar stop` (a raw `kill -9`, power loss, or OOM kill), the next `bakar build` detects the stale launch record at startup and prints an advisory warning naming the interrupted step and the run's `kas.log`. The warning never blocks or auto-repairs the build.
- Added a `check_override_syntax` pre-flight check to `bakar doctor` that flags deprecated Yocto override syntax (`VAR_append`, VAR_prepend, VAR_remove, including function-definition and `${PN}` forms) in active layers. Recipe files (`.bb`, `.bbappend`, `.inc`) produce a BLOCK finding and `.conf` files a WARN. The check gates on the local bitbake version (the underscore form was dropped in bitbake 2.8 / scarthgap) and skips gracefully when bitbake is absent or older.
- Added cross-validation checks to `bakar layers inspect` that surface `LAYERSERIES_COMPAT` mismatches against the distro codename, duplicate `BBFILE_PRIORITY` values, and orphaned `.bbappend` files whose base recipe is not provided by any active layer.
- Added a `--json` flag to `bakar doctor` and `bakar triage` for machine-readable output.
- Added support for colon-separated kas overlay syntax (`machine.yml:overlay.yml`) in `bakar getvar`, matching the overlay handling already in `bakar build`, `bakar bitbake`, and `bakar dump`.
- `bakar build` now prints a log hint after the build UI exits, showing the exact `bakar log` command (with the run ID) to follow that run's full build log.

### Changed

- Doctor pre-flight checks now always run. The `--skip-doctor` flag and the `[build] doctor` config key (both of which skipped the checks entirely) are replaced by the global `--hide-doctor-report` flag and the `[build] show_doctor_report` config key (default `true`). These hide the report but never skip the checks: only build-blocking issues print when hidden, and a BLOCK-severity finding still aborts the build. Existing configs are migrated automatically - `[build] doctor = false` becomes `[build] show_doctor_report = false` (config schema version 1 → 2). See [docs/build.md](docs/build.md), [docs/config-reference.md](docs/config-reference.md).
- `bakar layers inspect --json` now returns an object with `layers` and `cross_validation_warnings` keys instead of a bare list of layer records; consumers of the JSON output must read the `layers` key.

## [0.17.0] - 2026-06-16

### Added

- Added `bakar setup`, a once-per-machine host preparation command that profiles the host, maps failing `bakar doctor` host-environment checks to remediation actions, and applies them: unprivileged actions (kas install via `uv tool install`, docker image pull, git identity, cache directory creation) run inline; privileged actions (sysctl drop-in, docker `daemon.json` merge, `systemctl enable --now docker`, `usermod -aG docker`) are assembled into a single auditable `set -euo pipefail` script piped to one confirmed `sudo bash -s` via stdin - never written to disk. `--dry-run` prints the host profile and the full generated script without touching anything. `--yes` skips the confirm gate and requires passwordless sudo, exiting non-zero with a clear message if unavailable rather than hanging on a prompt. See [docs/setup.md](docs/setup.md).
- Added a `[host]` configuration section (in both `~/.config/bakar/config.toml` and workspace `.bakar.toml`) that controls the thresholds `bakar doctor` host-environment checks compare against: `host.inotify_instances`, `host.inotify_watches`, `host.swappiness_max`, `host.nofile_soft`, and `host.mem_min_gb`. Defaults equal the values doctor previously hardcoded, so verdicts are unchanged until a value is written. Precedence is workspace `.bakar.toml` `[host]` > user `config.toml` `[host]` > built-in floor. All five keys are accessible via `bakar settings set/get/unset`. See [docs/settings.md](docs/settings.md), [docs/config-reference.md](docs/config-reference.md).
- `bakar setup` writes the applied sysctl and docker ulimit values to the global `[host]` config so a follow-up `bakar doctor` verifies the machine against what `setup` applied.
- `bakar setup` remediates the sysctl check by writing a removable `/etc/sysctl.d/99-bakar.conf` drop-in (never `/etc/sysctl.conf`) covering `fs.inotify.max_user_instances`, `fs.inotify.max_user_watches`, `fs.inotify.max_queued_events`, `vm.swappiness`, and `fs.file-max`, then reloading with `sysctl --system`.
- `bakar setup` merges `default-ulimits.nofile` and `storage-driver: overlay2` into `/etc/docker/daemon.json` via a `python3` JSON round-trip that preserves all pre-existing keys and backs up the original to `daemon.json.bakar.bak` before the first write.

### Changed

- `bakar doctor` host-environment checks (`check_sysctl`, `check_docker_ulimits`, `check_memory`) now read thresholds from the resolved `[host]` configuration rather than hardcoded literals; failure messages include the configured threshold value. Behavior is identical until a `[host]` value is written.

## [0.16.0] - 2026-06-12

### Added

- Added `bakar rebuild <recipe>` command that chains `bitbake -c cleansstate <recipe> && bitbake <recipe>` in a single kas-container invocation with full run logging and exit-code fidelity; `--keep-going`/`-k` applies to the build half only.
- Added `--target`/`-t` option to `bakar build` that passes `--target <TARGET>` to kas (e.g. `bakar build machine.yml --target avocado-complete`); unset preserves existing behavior of building the YAML's own target.
- Added support for kas colon-overlay syntax (`machine.yml:overlay.yml`) in `bakar bitbake`, `bakar build`, and `bakar dump`; extra overlays are validated at invocation time and merged after the bakar tuning overlay so user settings win over bakar defaults.
- Added a stall watchdog (`build.stall_abort_secs`, default `2700`) that SIGINTs the build when every running task's log has been silent past the threshold, then records a `stall-timeout` step_fail naming the wedged task instead of spinning indefinitely. Set to `0` to disable. Configurable via `bakar settings set build.stall_abort_secs <N>`.
- Added `SDKMACHINE` passthrough to the kas-container environment so SDK-target builds (`SDKMACHINE=x86_64 bakar build ... --target avocado-complete`) pick the correct SDK architecture.
- Added overlay stack listing to the build-start log line, naming every overlay in the merge chain (including user-supplied colon overlays) so operators can confirm their extra overlay was applied.

### Changed

- Container pre-flight probes (check_container_os, `check_container_bitbake`) now retry once on a cold-start timeout so a single slow docker daemon startup no longer silently disarms the BLOCK gate for broken Python 3.13/3.14 containers.
- `bakar report` no longer reports `peak build/tmp` size; the background `du -sb` sampler that collected it has been removed. The `du.tsv` artifact is no longer written to run directories.
- The live build UI now correctly resets its progress bar and phase between chained bitbake invocations (e.g. `bakar rebuild`'s `cleansstate && build`), so the second run displays its own parse → setscene → tasks cycle rather than showing a stale "full" bar during parse.
- Installation instructions updated: `bakar` can now be installed from PyPI with `uv tool install bakar` or `pip install bakar`.

### Removed

- Removed peak_tmp_bytes field from `bakar report` output and `--json` output; the `du.tsv` artifact is no longer produced in run directories.
- Removed the `time.log` artifact (`/usr/bin/time -v` wrapper) from run directories; nothing in bakar read it.

## [0.15.1] - 2026-06-05

### Added

- Added `BB_DEFAULT_EVENTLOG` passthrough to all BSP tuning overlays, ensuring the live build UI's event tailer reliably follows the per-run event log; previously the variable was scrubbed by bitbake's `clean_environment` and every event-driven UI feature (sstate ratio, parse cache note, failure alerts, log preview) silently fell back to the knotty regex parser.
- Added support for include-only kas YAML configs (files with `header.includes` but no `machine:` or `repos:`) to BSP family detection; wrapper YAMLs now inherit the base file's NXP or TI family overlay, and any non-empty include list that does not resolve to a known family is accepted as `generic` rather than rejected with an error.
- Added a failure-injection example config (`examples/kas-qemux86-64-wrynose-fail.yml`) for exercising the live UI's failure-surfacing features; it forces `m4-native` to miss sstate and fail `do_configure` deterministically, including with `--keep-going`.

### Changed

- The live build UI now commits the pipeline header, sstate ratio, and failure count into the scrollback **above** each task failure's output: when bitbake's first error line for a task is detected on the PTY feed, the Live region is stopped before that line prints, streams the failure block as plain output, then restarts - so the log reads top-to-bottom without the status frame landing below the error text.
- Failure alert blocks now print below the frozen frame as a self-contained group (✗ FAILED line, host log path, last 15 log lines) rather than as a line above the live region; the count is deduplicated so a failure detected via the PTY head line and later confirmed by a `TaskFailed` event does not increment the counter twice.
- The sstate reuse line in the live build UI was moved from between the build bar and the task table to directly after the pipeline breadcrumb, so the display reads top-to-bottom: pipeline state → cache reuse → progress bar → task table.
- The error message shown when a kas YAML cannot be classified now mentions `header.includes` as a valid alternative to `machine:` and `repos:`.

## [0.15.0] - 2026-06-05

### Added

- Added a live streaming event reader that follows the growing build event log during a build, so the display receives authoritative bitbake events in real time rather than waiting for the build to finish.
- Added per-task duration baselines stored in `~/.local/state/bakar/task-timings/` (scoped per workspace, machine, and build mode) that accumulate Welford online statistics across builds, giving the stuck-task detector a historical reference independent of the current run's median.
- Added a parse-setscene-tasks breadcrumb header that shows which lifecycle phase the build is currently in, with completed phases marked by a check, the active phase highlighted, and future phases dimmed.
- Added a log tail preview under each task failure: when a task fails, the last 15 lines of its build log are rendered dimmed below the failure summary.
- Added a parse cache efficiency note to the parse-complete announcement, reporting the percentage of recipes loaded from cache and how many were re-parsed (e.g. "92% cached, 38 re-parsed") or explicit all-from-cache / cache-empty messages at the extremes.
- Added real-time failure alerts that print above the live display during `--keep-going` builds as soon as each task failure is detected, including the recipe name, task name, and translated log path.

### Changed

- The live build display is now driven by decoded bitbake events (task counts, setscene reuse, parse progress) instead of regex-scraping the knotty terminal text, providing authoritative progress numbers across bitbake releases. The regex feed remains active as a fallback when no event log is available.
- Layer hashes are now displayed as a table at the start of the build, as soon as `bblayers.conf` materialises, rather than after the build finishes. All build paths (manifest, BYO, bbsetup) and all layer-related commands (`sync`, `report`, `layers`) use the same table format.
- The layer table now resolves a containing remote branch name for layers pinned at detached-HEAD commits, so rows show a meaningful branch rather than a blank field.
- The setscene reuse line now renders as a percentage with a will-build count ("92% sstate (412 cached, 38 will build)") instead of a raw ratio, making remaining work visible at a glance.
- Stuck-task highlighting now uses per-recipe historical baseline means (yellow past 2×, red past 4×) when available, and shows a drift timer on tasks that exceed 4× their reference. Without a baseline file the previous median-based path is unchanged.
- Task-timing baselines are now keyed by `<recipe>:<task>` (version/revision suffix stripped) so different recipes never share a baseline, and a version bump retains its history. Files from the previous schema are discarded and re-accumulated in one build.
- PSI pressure thresholds in `config.toml` are stored as percentages (0-100) and converted to bitbake's microseconds-per-second unit (0-1,000,000) at the environment boundary, correcting a mismatch where a calibrated value of 20 (percent) was passed to bitbake as 20 µs/s instead of 200,000 µs/s.
- PSI autocalibration is now ratchet-up-only: thresholds are raised when an unthrottled build observes higher peaks, but never lowered. A light or heavily cached build no longer drops thresholds that were trained on a heavier workload. To recalibrate from scratch, delete the `pressure_max_*` keys.
- The `nproc` doctor check now reports the derived `BB_NUMBER_THREADS`, `PARALLEL_MAKE`, and `BB_NUMBER_PARSE_THREADS` values alongside the raw `NPROC`, and notes any user overrides found in `local.conf`.
- The global build timer is now rendered inline directly after the build pipeline segment (bold foreground) rather than right-aligned at the far terminal edge in a dim style.
- Task table columns now grow to the widest cell seen during the run and never shrink, preventing columns from jumping left and right as recipes start and finish.
- The "tasks" pipeline segment now appears only when real (non-setscene) tasks actually execute; fully sstate-cached builds end at "✓ parse ── ✓ setscene" without an unused queued segment.
- The setup (parse) progress bar's elapsed clock is now backdated to the bakar start time, matching the build bar, so the parse-phase duration is no longer under-reported.
- The layer list is now rendered as a headed table (Layer / Commit / Branch / Version columns) matching the style of the doctor pre-flight diagnosis table.

### Removed

- Removed the `--psi-calibrate` flag from the `doctor` command. The `[build] psi_autocalibrate` setting covers the same calibration automatically during every build and writes the converged values back to `config.toml`, making the interactive flag redundant.

## [0.14.0] - 2026-06-04

### Added

- Bakar now captures and persists a normalized bitbake event log (`bitbake-events.json`) in each run directory, recording which tasks ran, which failed, and the associated log file paths. This artifact is produced for both full builds and recipe-level (`bakar bitbake`, `bakar clean-recipe`) invocations, regardless of build outcome.
- The `bakar triage` command now reads structured failure information directly from `bitbake-events.json`, showing the failing recipe, task, and a translated log file excerpt without relying on regex scraping of `kas.log`. Falls back to `kas.log` analysis when the structured artifact is absent.
- `bakar triage` gained `--run`, `--preset`, and `--release` selectors for builds that produce multiple run directories (e.g. preset fan-out). When no selector is given, triage defaults to the most-recent run directory that contains a failure.
- The run directory now contains two new files documented in the configuration reference: `bitbake_eventlog.json` (raw bitbake event log) and `bitbake-events.json` (normalized schema with `schema_version`, `build`, `tasks`, `setscene`, and `failures` fields).

### Fixed

- Bitbake's `BB_DEFAULT_EVENTLOG` environment variable was previously dropped by `kas-container`'s allowlist before reaching Docker, so the event log was never written to the run directory. The variable is now injected via `--runtime-args -e` so it survives the container boundary.
- When `BB_DEFAULT_EVENTLOG` injection failed, the event log written to OE-core's default location (`build/tmp/log/eventlog/`) was not discovered. Bakar now searches that directory for the newest file whose modification time is at or after the build-start timestamp and copies it into the run directory before normalizing.
- `bakar dump` and `bakar lock` no longer raise an error when deriving the container-side event log path, which previously failed because their temporary run directories lie outside the bind-mount tree.
- Preset fan-out triage now correctly discovers run directories for NXP/TI targets, which are one subdirectory level deeper than `bbsetup`/`generic` targets and were previously missed by the glob pattern.

## [0.13.0] - 2026-06-04

### Added
- Added named preset support: define reusable BSP build configurations (for nxp, ti, bbsetup, and generic families) in `~/.config/bakar/config.toml` under `[[presets]]` tables, or ship presets via `vendors.toml`.
- Added `bakar presets list` command that displays all configured presets in a table showing name and family.
- Added `bakar presets show <name>` command that prints full preset details including family, machine/distro/image settings, and per-release build targets.
- Added `bakar presets add` interactive wizard that guides through family-appropriate fields and writes a new `[[presets]]` entry to `config.toml`.
- Added `bakar presets remove <name>` command that removes a user-defined preset from `config.toml` (vendor presets cannot be removed).
- Added `--preset <name>` flag to `bakar build` that selects a named preset, with tab-completion support for preset names.
- Added multi-release preset fan-out: when a preset defines multiple releases, `bakar build --preset <name>` runs all releases sequentially and prints a summary table (Release, Status, Duration), exiting 1 if any release fails.
- Named preset fields (machine, distro, image, manifest, kas_yaml) sit between workspace `.bakar.toml` overrides and user `config.toml` defaults in the precedence stack; explicit CLI flags always win.
- Each preset build writes into a dedicated subdirectory under `build/` named after the preset metadata (e.g. `<distro>-<machine>-<version>` for nxp/ti, `<image>-<machine>` for bbsetup/generic), preventing collisions between releases.
- Added fish shell completion support via `scripts/gen-fish-completion.py`, which generates a native fish completion file including dynamic `--preset` name completion (Typer's built-in completion does not support fish).
- Added documentation for the named preset system (`docs/presets.md`) and shell completion setup (`docs/completion.md`).

### Fixed
- A malformed `[[presets]]` block in `config.toml` now causes any `bakar` subcommand to exit with a clear error message at startup (exit code 2) rather than failing silently or crashing later.
- Unknown preset names passed to `--preset` now exit with a clear error message (exit code 1) instead of producing a confusing traceback.

## [0.12.0] - 2026-06-04

### Added

- Added `bakar drift` command, which compares each workspace source's pinned revision against its checked-out HEAD and reports per-source pinned SHA, actual SHA, and commit distance for all drifted repositories. Supports `--all` to include clean sources, `--json` for machine-readable output, and `--format md` for markdown output. Exits 0 when no drift is detected.
- Added `bakar changelog <from> <to>` command, which generates release notes summarising what changed between two workspace states (manifest XML files, kas lockfiles, or git refs). Produces Added, Removed, and Modified sections; Modified layers include a commit count and git log excerpt. Supports `--format md` for headed markdown output.
- Added `--dry-run-script PATH` option to `bakar build` and `bakar sync`. Writes a self-contained, executable bash script reproducing the full build or sync invocation to the given path, or to stdout when `-` is passed. The existing `--dry-run` preview behaviour is unchanged.
- Added `check_sstate_hash_leak` doctor check. Scans `build/conf/local.conf` and sibling `.conf`/`.inc` includes for host-specific variables (`DATETIME`, `BUILD_REPRODUCIBLE_BINARIES`, `PWD`, `USER`, `HOME`, `HOSTNAME`) assigned without a `[vardepsexclude]` annotation, which corrupt sstate task signatures and cause unnecessary cache misses. Reports a warning with the exact remediation. Skipped before workspace sync when `local.conf` does not yet exist.
- Added forward migration for `config.toml`. Older config files without a `config_version` field are automatically migrated to the current schema and saved. A `config_version` higher than the current version raises an error naming the unsupported version.
- Added `generic` and `bbsetup` as valid vendor families in `vendors.toml`. Previously only `nxp` and `ti` were accepted, preventing declaration of bbsetup or generic vendor boards without patching the source.
- Added a full configuration reference page (`docs/config-reference.md`) documenting every option across `config.toml`, `.bakar.toml`, and `vendors.toml`, all `BAKAR_*` environment variables, types, defaults, and annotated examples.
- Added a coverage badge to the README reflecting live Codecov results.

### Changed

- Loading `.bakar.toml` now emits a warning for any unrecognised key, naming both the unknown key and the valid keys for that section. Config loading still succeeds; the warning is never a hard failure.
- Fixed two errors in `docs/configuration.md`: the `vendors.toml` example used `[[vendor]]` instead of the correct `[[vendors]]`, and manifest_pattern instead of the correct `manifest_regex`.

## [0.11.0] - 2026-06-03

### Added

- Added `bakar bitbake <recipe> [-c <task>] [-k]` command to build individual recipes with task targeting, run logging, and live knotty progress display (the same progress bar as `bakar build`). The `devshell` task opens an interactive terminal session and `listtasks` pretty-prints the available task names.
- Added `bakar clean-recipe <recipe>` alias for running `bitbake -c cleansstate` on a single recipe.
- Added `bakar graph <recipe>` command to analyze a recipe's BitBake dependency graph. Reports package count, direct dependencies, transitive dependency (blast radius), longest build chain, cycle detection, and most depended-on recipes. Supports `--format {text,dot,json}`, `--depth N`, and an optional buildhistory runtime fan-in section when buildhistory data is present.
- Added `bakar mirror <git-url>` command to seed an offline `PREMIRROR` from a git URL. Clones bare-and-mirrored, then produces a `git2_<netloc><path>.tar.gz` tarball with `--owner oe:0 --group oe:0` and an mtime fixed to the committer date, making the output byte-stable across re-runs of the same revision. Output goes to `--output-dir`, the configured `DL_DIR` when inside a workspace, or the current directory.

### Fixed

- Fixed `bakar graph` always reporting zero packages, no longest chain, and no critical recipes. Container startup log lines emitted by kas were prepended to the captured `task-depends.dot` content, causing the DOT parser to fail silently and return an empty graph; the log preamble is now stripped before parsing.
- Fixed `bakar graph` exiting with success and printing empty graph data when artifact retrieval (`cat ${TOPDIR}/task-depends.dot`) failed due to a wrong TOPDIR, missing artifact, or permission error. The command now checks retrieval exit codes and rejects an empty or malformed TOPDIR, exiting non-zero with the captured error message.
- Fixed `bakar graph --format dot` running the full analysis pipeline (including buildhistory reads and pn-buildlist retrieval) before discarding all results to echo only the raw dot text; the dot path now returns immediately after the dot content is captured.

## [0.10.0] - 2026-06-03

### Added

- Added `bakar show` command that prints the fully-resolved build picture (Config, Overlays, Layers, Sources, and the exact `kas-container` command that would run) without invoking a container. Works on un-built workspaces; supports `--json` and `--format md` for Markdown output.
- Added `bakar getvar` command that resolves BitBake variable values inside `kas-container`. Supports global lookup, recipe-scoped lookup (`--recipe`/`-r`), unexpanded values (`--unexpanded`/`-u`), and assignment history showing the full include-chain of file:line assignments (`--history`).
- Added `bakar inspect` command that produces a per-recipe report combining Identity, Paths, Sources, Inherits, Packages, and Dependencies sections from two container calls (`bitbake-layers show-recipes` and `bitbake -e`).
- Added `bakar diffsigs` command that diagnoses why a recipe task missed sstate cache by running `bitbake -S printdiff` followed by `bitbake-diffsigs`, then rendering structured output: root cause first, an indented rebuild chain with depth count and cross-recipe boundary annotation, and a compact added/removed dependency diff instead of full lists. Use `--raw` to bypass parsed output and receive the full unprocessed capture.
- Added `bakar layers inspect` sub-command that reports per-layer priority, series compatibility, version, and provides information by combining local `layer.conf` parsing with container-backed `bitbake-layers show-layers`. Accepts `--json`.
- Added `bakar layers status` sub-command that fetches the effective `MACHINE`, `DISTRO`, `DISTRO_CODENAME`, thread counts, mirror URLs, and hashserv URL for the current project in a single container call. Accepts `--json`.

### Changed

- `bakar layers` is now a sub-app; running it bare continues to print the existing git short-hash and branch listing unchanged.
- All container-dispatching commands (`show`, `getvar`, `inspect`, `diffsigs`, and existing commands such as `doctor`, `shell`, `diff`) now accept a kas YAML path via the `-f`/`--manifest` flag in addition to a positional argument, routing it correctly through the kas dispatch path instead of treating it as an XML manifest.
- `bakar inspect` now extracts `WORKDIR`, `S`, `B`, `D`, and `T` paths from the `bitbake -e` environment dump instead of a separate `bitbake-getvar` call, reducing the number of container invocations from three to two per run.
- `bakar diffsigs` structured output now includes chain depth ("N levels deep"), a cross-recipe boundary note when the root cause originates in a different recipe, a cause count when multiple dependency changes are found, and a count summary on the dependency diff ("N added, N removed").

## [0.9.0] - 2026-06-03

### Added

- `bakar report` now displays an sstate cache summary (hit/miss counts and percentages) when `--show-sstate` is passed or `layers.show_sstate_summary` is set to `true` via `bakar settings set`
- `bakar report` now displays a buildhistory section (image size, top packages by size, package count, dirty layers) when a `buildhistory` directory is present in the workspace - no flag required, the data's presence is the gate
- `bakar build` now prints the sstate cache summary after a successful build when `layers.show_sstate_summary` is enabled, mirroring the existing `show_hashes` / `--show-layers` behavior
- Added `layers.show_sstate_summary` setting, persistable via `bakar settings set layers.show_sstate_summary true`
- `bakar report` now finds test runs under `build-*/build/runs` (e.g. meta-avocado and custom build-dir BYO workspaces), preventing silent fallback to a stale generic run

### Fixed

- `bakar build --show-layers` (and `show_hashes` config) now correctly prints the layer hash table for bitbake-setup (bbsetup) workspaces; it previously printed nothing
- `bakar build --show-layers` on a fresh BYO build now shows the correct layer table instead of printing nothing (or showing a stale previous build's state), because the table is now printed after `kas` writes `bblayers.conf`
- `bakar build --show-layers --dry-run` on bbsetup workspaces now prints the layer table instead of silently skipping it due to an early exit
- Layer hash table entries containing git short hashes that match scientific-notation patterns (e.g. `25850e97`) are no longer incorrectly highlighted in cyan by Rich
- Enabling the `hashequiv` overlay no longer arms a connection to the public Yocto hash-equivalence server by default; builds in environments without access to that server no longer hang at startup. Set `BB_HASHSERVE_UPSTREAM` in the environment to opt in
- Layer hashes are now correctly resolved for bitbake-setup workspaces (the `layers/<repo>` layout); previously the hash table came back empty for bbsetup builds
- Malformed or unreadable `config-upstream.json` no longer causes the bbsetup workspace detector to propagate an error; it now correctly returns "not a bbsetup workspace"
- A malformed or incomplete `error-report.json` (missing keys or wrong-typed fields) now correctly falls through to the live-parse path in `bakar triage` instead of propagating an exception

## [0.8.0] - 2026-06-03

### Added

- Added `--sstate-mirror` flag to `bakar build` that configures an HTTP sstate/downloads mirror URL and automatically enables the shared-cache overlay (`SSTATE_MIRRORS`, `BB_HASHSERVE_UPSTREAM`) without requiring manual kas YAML edits.
- Added `sstate_mirror_url` field to the `[build]` section of `config.toml`, equivalent to passing `--sstate-mirror` on every build invocation.
- Added a `build_revision` field to report output: a short stable identity hash derived from the current layer checkout SHAs, visible in both human-readable and `--json` report output.
- Added warning and error tallies printed at the end of every build (e.g. "3 warnings, 1 error"), so build noisiness is visible without grepping `kas.log`.
- Added extended triage suggestions for compiler OOM kills (`cc1plus` killed by OOM killer), GitHub API rate limits (HTTP 429), DNS/network failures (with PREMIRROR recommendation), and mirror connection refusals.
- `bakar triage` now discovers run directories across all BSP families and BYO/generic workspaces, not only `nxp/` and `ti/` subdirectories.

### Changed

- `bakar triage` now reads a pre-computed `error-report.json` artifact written at build-failure time instead of re-parsing the full `kas.log` on every invocation, making triage significantly faster for completed failed runs. Run directories produced before this change continue to work via the existing log-parse fallback.
- `bakar clean-cache` sstate pruning now uses a two-phase move-then-delete strategy: stale files are staged inside a `.bakar-gc-<pid>` directory within the sstate root before deletion. This prevents half-deleted state under concurrent builds and leaves a recoverable staging directory if the process is interrupted.
- Timestamped phase headers (step start, success, and failure) are now written to `console.log`, making it possible to identify build step boundaries without cross-referencing `events.jsonl`.

## [0.7.0] - 2026-06-02

### Added

- Added `[build] ccache_shared` and `[build] ccache_dir` settings to share one ccache across all workspaces (cross-BSP hits, less disk) instead of the per-workspace default.
- `clean-cache` now also prunes the ccache via `ccache --evict-older-than`, with `--ccache-dir` and `--sstate`/`--ccache` scoping flags.

### Changed

- Renamed the `clean-sstate` command to `clean-cache`; it now prunes both the sstate cache and the ccache by age. Update any scripts that call `bakar clean-sstate`.

## [0.6.0] - 2026-06-01

### Added

- Added `bakar init` command for interactive workspace creation, guiding new users through BSP family selection and workspace configuration with family-specific prompts for NXP, TI, bbsetup, and generic targets.
- Added non-interactive flags (`--family`, `--workspace`, `--manifest`, `--machine`, `--distro`, `--image`, `--kas-yaml`, `--no-sync`) to `bakar init` for scripted or CI-driven workspace creation without a TTY.
- Added workspace-scoped defaults via `.bakar.toml`: settings written by `bakar init` (machine, distro, image, manifest) are now persisted per-workspace and applied automatically without requiring flags at every invocation.
- Added a new configuration resolution tier so the full precedence chain is: CLI flag > `BAKAR_*` env var > workspace `.bakar.toml` > `~/.config/bakar/config.toml` > built-in default.
- Added documentation for `bakar init`, workspace `.bakar.toml` defaults schema, and the updated five-tier precedence table in the configuration reference.

### Fixed

- Fixed `bakar init` cancelling a prompt (Ctrl-C or Escape) causing an uncaught `TypeError` and leaving a partial workspace directory on disk; prompts now abort cleanly.
- Fixed machine values written by `bakar init` into `[defaults.generic]` being silently ignored when resolving configuration for generic workspaces.
- Fixed a Python exception-handling bug where catching multiple exception types without parentheses silently caught only `ValueError` instead of both `ValueError` and `OSError`.
- Fixed `bakar init` not appearing in the CLI help output (`--help`) or quick-navigation table because its module was never imported at startup.

## [0.5.0] - 2026-05-29

### Breaking

- Renamed the tool from `bspctl` to `bakar`. The console script is now
  `bakar` (the old `bspctl` command is removed with no alias) and the
  importable package is now `bakar`.
- Renamed all `BSPCTL_*` environment variables to `BAKAR_*`. The old
  names are no longer read - there is no fallback.
- Renamed the workspace marker `.bspctl.toml` to `.bakar.toml` and the
  state directory `.bspctl/` to `.bakar/`. Existing workspaces must
  rename these manually before running `bakar`.

### Added
- Added `bakar layers` command to inspect which git revisions back each synced layer without running a full build.
- Added `bakar for-all <cmd>` command to run a shell command across every cloned source repository, exporting `BAKAR_REPO_NAME`, `BAKAR_REPO_PATH`, and `BAKAR_REPO_COMMIT` per invocation; exits non-zero if any repo fails while still visiting all repos.
- Added `bakar settings` subcommand (`list`, `get`, `set`, `unset`) for managing `~/.config/bakar/config.toml` without hand-editing; unknown keys and type mismatches are rejected with a non-zero exit.
- Added `bakar diff <old> <new>` to compare layer SHAs between two NXP/TI manifest XMLs or delegate to `kas diff` for BYO/bbsetup configs.
- Added `bakar prefetch` to run `bitbake --runall=fetch` through the existing kas environment, enabling offline source population without a full build.
- Added `bakar dump` to print or stream the fully resolved kas YAML (after include expansion and overlay merging) to stdout or a file.
- Added `bakar lock` to pin floating layer SHAs: wraps `repo manifest -r` for NXP workspaces and `kas lock` for BYO/bbsetup/TI.
- Added `bakar report [run-id]` to display a post-build summary (image size, duration, layer state) in human-readable or `--json` form, resolving the latest run when no ID is given.
- Added `bakar clean-sstate` for age-based sstate-cache pruning (default 30 days, dry-run by default; `--yes` deletes). Automatically detects `noatime` mounts and falls back to mtime-based pruning with a warning.
- Added `bakar hashserv` subcommand (`start`, `stop`, `status`) for explicit lifecycle control of a persistent per-workspace `bitbake-hashserv` daemon; `bakar build` auto-starts the daemon when `build.hashserv = true` is set in config.
- Added seven new `[build]` config keys accessible via `bakar settings`: `dl_dir`, `sstate_dir`, `sstate_mirrors`, `scheduler`, `pressure_max_cpu`, `pressure_max_io`, and `pressure_max_memory`. Integer keys are stored as integers (not strings) in config.toml.
- Added `--psi-calibrate` flag to `bakar doctor` to sample CPU/IO/memory pressure at 0.5 s intervals and recommend `pressure_max_*` thresholds at peak + 20% headroom.
- Added new `bakar doctor` pre-flight checks: PSI kernel support, git global identity (honoring `includeIf` conditionals), kas YAML syntax, workspace filesystem hardlink safety, Docker version (≥ 20.10) and storage driver (`overlay2`), ccache fill level, and persistent hashserv reachability.
- Added a `bakar-tuning-hashequiv.yml` opt-in overlay enabling OEEquivHash with a local `BB_HASHSERVE`; when `build.hashserv = true` is configured, bakar automatically appends this overlay (deduplicating if the user also passes it explicitly).
- Added per-command documentation under `docs/` and a navigation index at `docs/index.md`; README condensed to a quickstart with a commands table.

### Changed
- Raised minimum Python version to 3.14; Python 3.12 and 3.13 are no longer supported.
- Log output from the Rich console now goes to stderr, keeping stdout clean for commands like `gen-kas` that emit machine-readable text.
- `bakar doctor` git identity check now runs from the workspace directory so `includeIf "gitdir:..."` conditionals are honoured; a false BLOCK no longer fires for developers using per-project git identities.
- `BB_DISKMON_DIRS` in all tuning overlays updated from deprecated `ABORT` keyword to `HALT` (required for Yocto scarthgap and later).
- All tuning overlays now set `BB_HASHSERVE_UPSTREAM = ""` to prevent silent build hangs when the container cannot reach the public Yocto hash equivalence server.
- `bakar clean --all` now gracefully stops the persistent hashserv daemon before wiping the workspace, preventing SQLite WAL corruption.
- Settings config file is now written atomically (temp file + replace) to prevent truncation on crash.
- `for-all` now catches `OSError` from subprocess invocation so a removed or inaccessible repo directory counts as a failure and the loop continues to remaining repos.

### Fixed
- Fixed `bakar report` crashing with UnboundLocalError on NXP/TI workspaces due to the `family` variable being read before assignment.
- Fixed `bakar diff` silently treating BYO kas configs as empty NXP manifests; dispatch now keys on file type (`.xml` → structural diff, everything else → `kas diff`).
- Fixed `bakar doctor` kas-yaml-syntax check incorrectly returning FAIL for a valid YAML when the remote branch was rebased; the check now returns SKIP so the subsequent sync step can repair git state.
- Fixed `bakar doctor` kas-yaml-syntax error message showing an irrelevant INFO log line instead of the actual ERROR message.
- Fixed exception handling in the disk-usage sampler that was silently swallowing programmer errors; narrowed to `(SubprocessError, OSError, ValueError)` and logs only the first failure instead of flooding the run log.
- Fixed `triage` not finding run directories for meta-avocado workspaces (builds land in `build-<stem>/build/runs/`).

## [0.4.0] - 2026-05-26

### Added

- Added support for **bitbake-setup workspaces** as a new BSP family (`bbsetup`). `bakar` now auto-detects a bitbake-setup workspace from the current
directory, translates its `config-upstream.json` and `sources-fixed-revisions.json` into a `kas-bbsetup.yml`, and routes `gen-kas`, `build`, `doctor`, and
`triage` subcommands accordingly.
- `bakar gen-kas` regenerates `kas-bbsetup.yml` from a bitbake-setup workspace's resolved configuration, pinning each layer repository to its fixed-revision
SHA.
- `bakar build` now runs the kas pipeline on bitbake-setup workspaces using the generic tuning overlay without requiring a manifest file or YAML argument.
- `bakar doctor` now runs dedicated pre-flight checks for bitbake-setup workspaces, verifying that the workspace is initialized and that sources are present.
- `bakar sync` on a bitbake-setup workspace now fails fast with guidance to use `bitbake-setup init` instead of silently attempting an unsupported sync.
- Generated and committed kas YAML files now declare configuration format version 21 (up from 3), compatible with kas 4.x and newer.

### Fixed

- Fixed a build failure that could occur when kas attempted to verify a pinned commit's reachability against a branch that had moved forward; commit-pinned
repos in the `bbsetup` kas translation now emit only the SHA, omitting the branch anchor.

## [0.3.0] - 2026-05-25

### Added

- Persistent user configuration via `~/.config/bakar/config.toml` - set default machine, distro, image, manifest, repo URL, and container image without exporting environment variables on every shell session. An absent file falls back to built-in defaults and is never auto-created.
- `examples/config.toml` reference file with every available key commented out and annotated; copying it to `~/.config/bakar/config.toml` is inert until a key is uncommented.
- `--show-layers` flag and `show_hashes` config key to print each layer's git short hash and branch after a build, mirroring what bitbake logs. The layers table now also includes the bitbake version.
- Layer hash collection now supports generic kas YAML builds that use `${TOPDIR}`-relative layer paths (e.g. `${TOPDIR}/../layers/<repo>`), in addition to the existing NXP/TI `/sources/`-based layout.
- `doctor` config key to suppress the pre-flight doctor check without passing `--skip-doctor` on every invocation.

### Changed

- Configuration resolution now follows a four-tier precedence chain: CLI flag → environment variable → `config.toml` → built-in default. Setting `container_image` in `config.toml` activates container mode (same behaviour as `KAS_CONTAINER_IMAGE`) and prints a notice so the switch is not silent.
- The container-bitbake doctor check now bind-mounts the workspace bitbake directory into the container when available, producing a real version string instead of an opaque "inspection failed" / SKIP result. When `which bitbake` returns a not-found message the check now reports "not in container PATH (workspace-sourced)" rather than a generic failure.
- A config file parse error now exits with code 2 and prints the file path, making misconfigured `config.toml` files immediately identifiable.

## [0.2.1] - 2026-05-23

### Fixed
- `BB_NUMBER_THREADS` and `PARALLEL_MAKE` defaulted to 16 regardless of the host's CPU count. `_build_env()` now sets `NPROC` to `os.cpu_count()` before invoking kas, so the tuning overlay picks up the actual core count. Set `NPROC` explicitly to override.
- `bakar doctor` now reports the effective `NPROC` value at pre-flight time via the new `nproc` INFO check.

## [0.2.0]

### Fixed
- Overlay YAMLs were missing from the published wheel: `overlays/` at repo root is not picked up by `uv_build`. Moved to `src/bakar/overlays/` so the files are included as package data. Every prior release was broken - `bakar build` raised `FileNotFoundError` on the first run.
- `_overlay_dir()` walked `__file__` three levels up to the repo root, producing a non-existent path under `site-packages/`. Replaced with `importlib.resources.files("bakar") / "overlays"`.

## [0.1.0] - 2026-05-22

### Added
- `bakar build --host` and `bakar shell --host` flags bypass `kas-container` and run plain `kas`/`kas shell` directly on the host - no Docker required.
- Auto-detection: when `KAS_CONTAINER_IMAGE` is absent from the environment, host mode activates automatically. Set the variable to opt into container builds.
- Example kas YAML (`examples/kas-qemux86-64-wrynose.yml`) for a local, network-free wrynose (Yocto master) minimal build on qemux86-64 using repos from `~/repos/personal/yocto/`.

### Changed
- Releases are now driven by `scripts/release.sh`, which enforces an atomic bump+push (preconditions and validation gates run first, then `bump-my-version` and `git push --follow-tags` execute back-to-back with no opportunity to interleave commits).

## [0.0.3] - 2026-05-22

### Added
- First release published to PyPI. Install with `uv tool install bakar` or `pip install bakar`.
- Python 3.14 added to the supported version matrix (3.11-3.14).
- GitHub Actions CI workflow: test matrix across Python 3.11-3.14, ruff lint, ty type-check.
- Automated PyPI publishing via OIDC Trusted Publisher on version-tag push, with a GitHub release
  created from the matching CHANGELOG section.
- `RELEASING.md`: step-by-step release guide covering PyPI Trusted Publisher setup and the
  `bump-my-version` workflow.

### Changed
- Documentation leads with kas wrapper identity (four general capabilities); NXP/TI vendor
  manifest support is now presented as a secondary layer built on top.

## [0.0.2] - 2026-05-21

## [0.0.1] - 2026-05-21

### Added
- Initial public release.
- NXP i.MX BSP support via Google `repo` + `var-setup-release.sh` + `kas-container`.
- TI Sitara BSP support via `varigit/oe-layersetup` + `kas-container`.
- Generic BYO kas YAML support for any non-NXP/TI build.
- Pre-flight `bakar doctor` checks with BLOCK/WARN/INFO severity.
- Structured per-run observability under `<bsp_root>/build/runs/<ts>/` (events.jsonl, console.log, kas.log, env.txt, time.log, du.tsv).
- `bakar triage` post-mortem with keyed failure-pattern suggestions.
- Vendor config layer at `~/.config/bakar/vendors.toml` for custom board families.

[Unreleased]: https://github.com/jetm/bakar/compare/v0.47.0...HEAD
[0.47.0]: https://github.com/jetm/bakar/compare/v0.46.0...v0.47.0
[0.46.0]: https://github.com/jetm/bakar/compare/v0.45.0...v0.46.0
[0.45.0]: https://github.com/jetm/bakar/compare/v0.44.0...v0.45.0
[0.44.0]: https://github.com/jetm/bakar/compare/v0.43.0...v0.44.0
[0.43.0]: https://github.com/jetm/bakar/compare/v0.42.0...v0.43.0
[0.42.0]: https://github.com/jetm/bakar/compare/v0.41.0...v0.42.0
[0.41.0]: https://github.com/jetm/bakar/compare/v0.40.0...v0.41.0
[0.40.0]: https://github.com/jetm/bakar/compare/v0.39.0...v0.40.0
[0.39.0]: https://github.com/jetm/bakar/compare/v0.38.0...v0.39.0
[0.38.0]: https://github.com/jetm/bakar/compare/v0.37.1...v0.38.0
[0.37.1]: https://github.com/jetm/bakar/compare/v0.37.0...v0.37.1
[0.37.0]: https://github.com/jetm/bakar/compare/v0.36.3...v0.37.0
[0.36.3]: https://github.com/jetm/bakar/compare/v0.36.2...v0.36.3
[0.36.2]: https://github.com/jetm/bakar/compare/v0.36.1...v0.36.2
[0.36.1]: https://github.com/jetm/bakar/compare/v0.36.0...v0.36.1
[0.36.0]: https://github.com/jetm/bakar/compare/v0.35.3...v0.36.0
[0.35.3]: https://github.com/jetm/bakar/compare/v0.35.2...v0.35.3
[0.35.2]: https://github.com/jetm/bakar/compare/v0.35.1...v0.35.2
[0.35.1]: https://github.com/jetm/bakar/compare/v0.35.0...v0.35.1
[0.35.0]: https://github.com/jetm/bakar/compare/v0.34.0...v0.35.0
[0.34.0]: https://github.com/jetm/bakar/compare/v0.33.0...v0.34.0
[0.33.0]: https://github.com/jetm/bakar/compare/v0.32.0...v0.33.0
[0.32.0]: https://github.com/jetm/bakar/compare/v0.31.1...v0.32.0
[0.31.1]: https://github.com/jetm/bakar/compare/v0.31.0...v0.31.1
[0.31.0]: https://github.com/jetm/bakar/compare/v0.30.0...v0.31.0
[0.30.0]: https://github.com/jetm/bakar/compare/v0.29.3...v0.30.0
[0.29.3]: https://github.com/jetm/bakar/compare/v0.29.2...v0.29.3
[0.29.2]: https://github.com/jetm/bakar/compare/v0.29.0...v0.29.2
[0.29.0]: https://github.com/jetm/bakar/compare/v0.28.0...v0.29.0
[0.28.0]: https://github.com/jetm/bakar/compare/v0.27.1...v0.28.0
[0.27.1]: https://github.com/jetm/bakar/compare/v0.27.0...v0.27.1
[0.27.0]: https://github.com/jetm/bakar/compare/v0.26.0...v0.27.0
[0.26.0]: https://github.com/jetm/bakar/compare/v0.25.0...v0.26.0
[0.25.0]: https://github.com/jetm/bakar/compare/v0.24.0...v0.25.0
[0.24.0]: https://github.com/jetm/bakar/compare/v0.23.0...v0.24.0
[0.23.0]: https://github.com/jetm/bakar/compare/v0.22.0...v0.23.0
[0.22.0]: https://github.com/jetm/bakar/compare/v0.21.0...v0.22.0
[0.21.0]: https://github.com/jetm/bakar/compare/v0.20.0...v0.21.0
[0.20.0]: https://github.com/jetm/bakar/compare/v0.19.0...v0.20.0
[0.19.0]: https://github.com/jetm/bakar/compare/v0.18.0...v0.19.0
[0.18.0]: https://github.com/jetm/bakar/compare/v0.17.0...v0.18.0
[0.17.0]: https://github.com/jetm/bakar/compare/v0.16.0...v0.17.0
[0.16.0]: https://github.com/jetm/bakar/compare/v0.15.1...v0.16.0
[0.15.1]: https://github.com/jetm/bakar/compare/v0.15.0...v0.15.1
[0.15.0]: https://github.com/jetm/bakar/compare/v0.14.0...v0.15.0
[0.14.0]: https://github.com/jetm/bakar/compare/v0.13.0...v0.14.0
[0.13.0]: https://github.com/jetm/bakar/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/jetm/bakar/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/jetm/bakar/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/jetm/bakar/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/jetm/bakar/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/jetm/bakar/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/jetm/bakar/compare/v0.4.0...v0.7.0
[0.4.0]: https://github.com/jetm/bakar/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/jetm/bakar/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/jetm/bakar/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/jetm/bakar/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/jetm/bakar/compare/v0.0.3...v0.1.0
[0.0.3]: https://github.com/jetm/bakar/compare/v0.0.2...v0.0.3
[0.0.2]: https://github.com/jetm/bakar/compare/v0.0.1...v0.0.2
[0.0.1]: https://github.com/jetm/bakar/releases/tag/v0.0.1
