# bakar feed

Manage the local package feed: stage a finished build's RPMs, render the
per-machine repositories, build chosen recipes and publish only their packages
as a delta, derive the index a client reads, serve the tree over HTTP, mirror a
published feed for offline use, import externally built RPMs, compose several
channels into one overlay repository, check what an avocado project asks for
against a channel, and prune what accumulates. Twelve verbs
over one feed root, in the same shape as `bakar prserv` - the
workspace is resolved per verb via `--workspace`/`-w` or by walking up from
the current directory.

## Synopsis

```text
bakar feed doctor [KAS_YAML] [OPTIONS]
bakar feed sync    KAS_YAML  [OPTIONS]
bakar feed refresh KAS_YAML --recipe RECIPE... --project DIR [OPTIONS]
bakar feed mirror  SOURCE_URL [--target MACHINE]... [--repo PATH]... [--metadata-only] [OPTIONS]
bakar feed import SOURCE_DIR [KAS_YAML] --release REL --channel CHAN --repo target/MACHINE-ext [--scripts DIR] [--label TEXT] [--layout pooled|self-contained] [OPTIONS]
bakar feed compose --name NAME --source CHANNEL_DIR... [--target MACHINE]... [--against URL --release REL --channel CHAN [--strict]] [OPTIONS]
bakar feed check --project DIR [--target MACHINE] [--release REL] [--channel CHAN] [OPTIONS]
bakar feed index  [KAS_YAML] [OPTIONS]
bakar feed serve  [KAS_YAML] [--release REL --channel CHAN] [OPTIONS]
bakar feed stop   [KAS_YAML] [OPTIONS]
bakar feed status [KAS_YAML] [OPTIONS]
bakar feed gc     [KAS_YAML] [OPTIONS]
```

`bakar feed sync` and `bakar feed refresh` require the kas YAML: the deploy tree
they stage belongs to one build and the YAML is what names it. Every other verb addresses the feed
itself, which the configuration already locates, so the YAML is optional there.
Pass it anyway when it is to hand - without it the workspace comes from a CWD
walk, which can land on a different root than the one a sync used. Every verb
prints the feed root it resolved, so a wrong root is visible before anything
destructive happens.

## Subcommands

| Command | What it does |
|---------|--------------|
| `bakar feed doctor` | Check everything a sync needs, without touching the feed |
| `bakar feed sync` | Add a finished build to what a channel publishes, mint a snapshot and write the index |
| `bakar feed refresh` | Build the named recipes and publish only their packages as a delta feed |
| `bakar feed mirror` | Copy repositories of a published feed into the local feed, or only their metadata |
| `bakar feed import` | Import a directory of externally built RPMs into one `target/<machine>-ext` repository |
| `bakar feed compose` | Compose several source channels into one flat overlay repository by package-name priority |
| `bakar feed check` | Report the packages an avocado project asks for that a channel cannot provide |
| `bakar feed index` | Write `targets.json` from what the channel has actually rendered |
| `bakar feed serve` | Serve the feed root, or one channel of it, over HTTP in the background |
| `bakar feed stop` | Stop the feed's static servers, those of single channels included |
| `bakar feed status` | Report what the feed holds, without starting anything |
| `bakar feed gc` | Prune old snapshots, stale metadata and orphaned pool entries |

## Common options

| Flag | Applies to | Description |
|------|------------|-------------|
| `--workspace`, `-w` | all twelve | Workspace root; auto-detected if omitted |
| `--release` | `sync`, `refresh`, `mirror`, `import`, `check`, `index`, `serve`, `status`, `gc` | Feed release directory. For `sync`, `refresh`, and `index` given a kas YAML, the default is the release the finished build declares in its distribution codename; `2024` applies when it declares none, and for `mirror`, `status`, `gc` and `index` without a kas YAML. `import` has no default and requires it. `compose` takes it only with `--against`, where it names the public feed's release. `check` defaults to the project's release. `serve` has no default and takes it only together with `--channel` |
| `--channel` | `sync`, `refresh`, `mirror`, `import`, `check`, `index`, `serve`, `status`, `gc` | Feed channel directory. For `sync`, `refresh`, and `index` given a kas YAML, the default is the channel the finished build declares in its distribution codename; `edge` applies when it declares none, and for `mirror`, `status`, `gc` and `index` without a kas YAML. `import` has no default and requires it. `compose` takes it only with `--against`, where it names the public feed's channel. `check` defaults to the project's channel. `serve` has no default and takes it only together with `--release` |
| `--base-release`, `--base-channel` | `refresh` only | Release and channel of the published feed the delta is built against; each defaults to the resolved `--release` / `--channel` |
| `--base-snapshot` | `refresh` only | Snapshot id of the published feed the delta is built against, recorded in `delta.json`; `null` when omitted. It is never read from the local synced feed |
| `--recipe` | `refresh` only | Recipe to build and publish into the delta (repeatable, at least one required); `mc:<multiconfig>:<recipe>` names a recipe built in an alternate BitBake multiconfig ([below](#recipes-in-an-alternate-multiconfig)) |
| `--project` | `refresh`, `check` | `refresh`: the avocado project directory the printed repository stanzas are relative to (required). `check`: the project directory that holds `avocado.yaml` (required); a relative path is read from the directory you type the command in, also with `-w` |
| `--serve` | `refresh` only | Serve the delta over HTTP after publishing |
| `--advertise` | `refresh` only | Host printed in the served stanza; defaults to the bound address |
| `--snapshot` | `refresh` only | Mint a snapshot in the delta, as `sync` does |
| `--run-avocado` | `refresh` only | Run the printed `avocado unlock`, `install` and `build` commands in `--project` |
| `--from HOST` | `refresh` only | Pull a build that `bakar build --on HOST` finished instead of building locally; needs `--run` |
| `--run RUN_ID` | `refresh` only (with `--from`) | The run id dispatch printed as `remote run-id` |
| `--allow-pin-mismatch` | `refresh` only (with `--from`) | Publish a remote build whose layer commits differ from the kas pins, or whose meta-avocado commit is judged unknown ([below](#pulling-a-remote-build---from)); recorded as `pin_override: true` |
| `--yes`, `-y` | `refresh` only (with `--from`) | When no [copy of the local bakar](dispatch.md) can be used on the host, accept a host bakar that differs from this one |
| `--metadata-only` | `mirror` only | Mirror repository metadata and no package files |
| `--target` | `mirror`, `compose`, `check` | `mirror`: machine name to resolve through the source's `targets.json` (repeatable). `compose`: machine whose repositories are read from each source (repeatable); with `--against`, exactly one. `check`: the one machine to check; default: the project's `default_target` |
| `--repo` | `mirror`, `import` | Repository path to mirror directly, e.g. `sdk/all` (repeatable). For `import` it is required, takes one value and must be `target/<machine>-ext` |
| `--scripts` | `import` only | A meta-avocado scripts directory, the alternative to a kas YAML; pass exactly one of the two |
| `--label` | `import` only | Label recorded in the repository's import marker |
| `--layout` | `import` only | `pooled` (default) or `self-contained`; see [Layouts](#layouts) |
| `--name` | `compose` only | Overlay name, required; the repository lands at `<feed root>-overlay/<name>` |
| `--source` | `compose` only | Source channel directory, required and repeatable, highest priority first; only read |
| `--against` | `compose` only | Root URL of the public feed to check the overlay against; needs `--release`, `--channel` and exactly one `--target` |
| `--strict` | `compose` only | Needs `--against` (exit `2` without it); exit `1` when a package is hidden or the report was skipped |
| `--port` | `serve`, `status`, `refresh` (with `--serve`) | Port the static server binds (default: `8080`) |
| `--bind` | `serve`, `refresh` (with `--serve`) | Interface to bind (default: `127.0.0.1`, which keeps the feed off the network) |
| `--keep` | `gc` | Snapshots to retain by age, minimum `1` (default: `3`) |
| `--confirm` | `gc` | Actually remove; without it `gc` only previews |

Two releases are live in practice and their repository metadata must stay
separate, which is why `--release`/`--channel` exist at all - one release's
target resolving another release's packages is the failure being avoided.

## bakar feed doctor

Runs with or without a kas YAML, and without a workspace at all. The host-tool
tier (interpreter, `createrepo_c`, the shell tools, platform) has an answer
before any workspace exists, so the first command run on a fresh machine reports
the real problem rather than a workspace-detection failure. Adding a workspace
extends the checks to the feed paths; adding a kas YAML extends them again to
the layer checkout and the build output. Exits `1` when any check blocks.

The feed root and the stage root have to be writable, and either can be a network
mount that is asleep. The check therefore queries the file system of both roots
first, which wakes an automount, and only then asks whether it can write there.
The two queries run at the same time and share a limit of 20 seconds. A root that
gives no answer by then fails with `the file system did not answer within 20s`
instead of hanging the command. Every feed command that checks these roots does
it this way.

`bakar feed sync` runs the same prerequisite set up front and reports only the
failures, so a first run on a fresh machine surfaces every missing prerequisite
at once instead of one round trip per exception.

## bakar feed sync

Adds a finished build to what the channel publishes. For every repository the
machine's repo map declares, the new list is what the repository lists now plus
the packages of the build. The sync also mints an immutable snapshot, writes the
`snapshots-latest.json` pointer clients auto-pin against, and writes
`targets.json`, so a new channel can be installed from without another command.

It prints the feed root, the snapshot id, the channel root, the rendered
repositories, the pinned machines, the index file, and any repository that was
declared but not built and that the channel does not have either. The last is
reported, not treated as a failure, because a repo map lists what a machine
*could* publish. A line that starts with `warning:` names something to look at in
a sync that did publish.

**What is replaced and what stays.** A package of the build replaces a published
one only when name, version, release and architecture are all the same. Every
other published package stays listed: the packages of other machines in
`sdk/all`, and also the older versions of a package you just rebuilt. A channel
therefore grows with each new version; see
[Reset a repository](#reset-a-repository) for the way to shorten it.

**Order.** The steps are arranged so that a client never sees a shortened list:

1. Read the published list of every declared repository and of the machine's
   extension repository. A list that cannot be read refuses the sync here,
   before anything is written.
2. Empty the channel's stage, copy the build into it, and link the packages that
   are already published beside it. Nothing published is copied again.
3. Render the snapshot's repositories, read each one back and compare it with
   what it has to list.
4. Render each repository of the build beside its place, check it the same way,
   and move it into place. A client reads the old list or the new one.
5. Create the [extension repositories](#snapshots-and-extension-repositories)
   that are missing, write the snapshot pointer, empty the stage, and write
   `targets.json`.

**The stage is temporary.** `<feed root>-stage/<release>/<channel>` is emptied at
the start and at the end of each sync, and nothing in it decides what is
published. Deleting it loses nothing and resets nothing. The first sync of a
channel also clears what an older bakar left there.

**When a sync fails** it exits `1` and names the reason, or the script of the
layer checkout that failed. Each repository then still has its previous list, or
already the new and complete one, and the pointer still names the previous
snapshot. Fix the cause and repeat the sync. The stage can keep files until then.

**Every host that writes the feed needs this version of bakar.** An older one
publishes only what its own stage holds. With an empty stage it drops the
packages of the other machines from `sdk/all` and still reports success.

### Snapshots and extension repositories

The extension repository `target/<machine>-ext` holds packages that no build
stages, such as those from the extension packaging flow. A sync treats it like
this:

- It creates an empty one for each machine in the index that has none, because
  the index lists that repository for every machine.
- It never changes one that holds something. A directory with files but no index
  is left alone with a warning that says to run `createrepo_c` on it.
- It puts a copy into the snapshot, packages included, for the machine it syncs.

An announced snapshot does not change. A package you add to an extension
repository is in the current repository at once, and a client pinned to a
snapshot gets it with the next snapshot, which the next sync of that machine
mints.

A snapshot also carries each declared repository that the channel has and this
build did not produce, so a pinned client finds every repository it asks for.

### Reset a repository

To make a repository list only the latest build, delete its directory, for
example `<feed root>/<release>/<channel>/sdk/all`, and sync that build. This
drops the packages of all other builds from the repository: after a reset of
`sdk/all`, sync the other machines again as well. Snapshots that exist already
keep their packages.

For an extension repository, also delete `.<name>.old` beside it when it is
there, for example `target/.qemux86-64-ext.old`. It is what an interrupted write
set aside. With the repository gone and only `.old` left, a sync cannot tell a
reset from a half-finished write. A sync of that machine then refuses and says to
rename `.old` back or delete it; a sync of another machine prints the same as a
warning. When `.<name>.new` is there too, the write was killed half way, and the
sync puts the previous repository back by itself and says so.

A deleted extension repository comes back empty. Put its packages back
afterwards.

### Repair a repository

A sync refuses when it cannot read what a repository publishes, because it would
otherwise publish a list without those packages:

```text
feed sync failed: cannot read what repository 'sdk/all' publishes at <repository>: <reason>. Nothing was staged; the newest announced snapshot that holds it is <snapshot>/sdk/all
```

Look at the reason first. A mount that is down or a missing permission needs no
repair, only the mount or the permission.

**No announced snapshot has it.** When the repository has neither an index nor a
package file of its own, the message ends with `no announced snapshot holds it,
so deleting <repository> loses nothing that was announced`. Delete the directory
and repeat the sync. Otherwise it says that the directory may be the only copy of
its packages: fix the cause the message names and do not delete it.

**The directory is there and its metadata is not.** When a snapshot lists packages
of the repository, a sync refuses rather than start the list over, because an
unmounted disk looks like this. Mount the disk, or delete the directory to publish
only new builds.

**A published package file is damaged.** A sync also refuses when a package the
channel lists no longer has the size or the checksum the list declares, because
rendering it again would give the damaged file a checksum that verifies. The
message names the file or the package. Restore it, or build that package again
and sync.

**A snapshot has it.** Render the repository again from the packages the snapshot
lists. Use the snapshot the message names: the newest one that a
`target/<machine>/snapshots-latest.json` announces and that holds the repository.
Do not take the newest directory under `snapshots/` instead, because a sync that
failed its check can leave a short one there. If the message says that bakar
cannot tell which one it is, read the `id` and `created` values of those pointer
files yourself.

Copying the snapshot's `repodata` does not work. Its package locations are
relative and a snapshot lies deeper, so they would point outside the channel.

Save this as a script, set the four values at the top, and run it with `bash`
while nothing else writes the feed:

```bash
set -euo pipefail
scripts=$HOME/meta-avocado/scripts
channel=$HOME/feed/2026/edge
repo=sdk/all
snapshot=$channel/snapshots/20261223T101500Z

staged=$(mktemp -d)
cd "$snapshot/$repo"
zcat repodata/*-primary.xml.gz | grep -o 'href="[^"]*\.rpm"' | cut -d '"' -f 2 | sort -u |
  xargs -d '\n' realpath -e | xargs -d '\n' ln -s -t "$staged"
"$scripts/render-pool-local.py" --staged "$staged" --channel-root "$channel" --subpath "$repo"
```

It links the files the snapshot names into an empty directory and renders that
directory in the repository's place. `realpath -e` stops the script when a file is
gone from the pool; without it the renderer would skip the package and report
success. The last lines it prints name the number of packages. Then repeat the
sync that was refused.

The repaired repository lists what the snapshot listed. For an extension
repository, add the packages again that came after that snapshot. If its RPM files
lie in the repository's own directory, running `createrepo_c` on that directory
is enough and loses none of them. When the snapshot's copy lists no packages, the
script stops with `missing operand`; delete the repository's directory instead.

### Publishing from a build

`bakar build --feed` publishes the build in the same way once it has succeeded,
index included, with `--feed-release`/`--feed-channel` mirroring the flags here.
A failed build never syncs, and neither does `--dry-run`. Before the build it
checks the host tools, the layer scripts and the two writable roots, and exits
`2` when one is missing; package output of an earlier build is not required. A typed release or
channel that contradicts the codename declared by existing output is refused at
the same point, except with `--clean`, where that output does not count.
Whatever was not typed comes from the codename the finished build declares, or
from `2024`/`edge` when it declares none, which is printed. When a typed value
disagrees with the finished build, nothing is published: the command says that
the build succeeded but the feed was not updated, prints the `bakar feed sync`
command with the pair the build declares, and keeps the exit status of the
successful build. When the kas file in a printed command does not name the built
machine (an exported `KAS_MACHINE`, a stacked overlay), the command starts with
`KAS_MACHINE=<machine>` so that running it publishes what was built.

## bakar feed refresh

Builds the named recipes with kas, feed-ready, and publishes only their packages as a delta
feed, then prints what an avocado project needs to consume it. It is the
quick loop for a recipe under development: the full `sync` renders every
repository a machine declares from a finished image build, while `refresh`
renders just the packages of the recipes you named.

**A local refresh builds feed-ready.** The build target is `avocado-distro`,
narrowed to the named recipes by a kas overlay, the same build that
`bakar build --feed-recipe` runs (see [build.md](build.md)). Because
`avocado-distro` is one of the meta-targets that write `avocado-repo.map`, a
build of only the leaf recipes still writes the map, and the multi-kernel merge
it runs puts the packages of every `mc:` recipe in the primary deploy tree.
Before building, a probe reads which entries `avocado-distro` waits on and the
release codename. If the probe fails or the layer no longer honors the
narrowing, the refresh refuses (the message ends with `nothing was built`),
never falls back to an unchecked build, and leaves the previous delta in
place. A multiconfig name in `--feed-recipe mc:<name>:<recipe>` cannot start
with a digit and is refused. `--feed-recipe` and `--feed` cannot be combined:
a narrowed build holds only the named recipes, and those belong in a delta, not
in the shared channel.

```bash
bakar feed refresh meta-avocado/kas/machine/qemux86-64.yml \
  --recipe htop --recipe my-app \
  --project ~/avocado-project --release 2026 --channel edge
```

At least one `--recipe` and a `--project` directory that exists are required;
without them the command exits `2` before resolving anything. The workspace
comes from `--workspace`/`-w` or the usual walk up from the current directory.

**Where the delta lands.** Both locations are siblings of the feed root, never
inside it, because the feed root is what `serve` exposes and a refresh wipes
them:

| Path | Holds |
|------|-------|
| `<feed_root>-delta` | The delta feed root; the published repositories are under `<release>/<channel>` |
| `<feed_root>-delta-stage` | The delta's stage root, which holds the packages the delta was rendered from |

The `<release>/<channel>` directory of each is replaced on every
refresh, so the delta always equals the last request. Unlike a sync, a refresh
does not add to what is published, and it neither empties its stage at the end
nor creates extension repositories. The ordinary feed and its stage root are not
touched.

**How the delta is replaced.** The new tree is rendered beside the served one,
then the two are exchanged in one step, so the served path is never missing. On
a filesystem that cannot exchange two directories, the served tree is renamed to
`.bakar-aside-<channel>` in the same `<release>` directory and the new one is
renamed into place, which leaves a short gap. The delta and its stage are
replaced one after the other, and if the second fails the first is put back.
A previous tree can be left behind in three ways:

- A refresh killed between the two renames leaves `<channel>` missing. The next
  refresh puts the `.bakar-aside-<channel>` tree back by itself.
- An exchange that could not be undone after the second replacement failed
  leaves the new tree at `<channel>` and the previous one at
  `.bakar-aside-<channel>`. The error names that path. Nothing puts it back
  automatically: to return to it, remove `<channel>` and rename the tree to
  `<channel>`. The next refresh that succeeds removes it.
- When that rename fails too, the previous tree stays where the new one was
  rendered, `<feed_root>-delta.new/<release>/<channel>` (or
  `<feed_root>-delta-stage.new/...` for the stage). The error names it, and
  every later refresh refuses until you move that directory away or remove it.
  If the error says the tree could not be marked, move it away at once: the
  next refresh deletes it.

A tree on its way out is renamed to `.bakar-discard-<channel>` first, so a
refresh killed while it deletes one never puts half of it back. You can delete
a `.bakar-discard-<channel>` left by such a kill when no refresh is running.

Ctrl-C before both trees are in place puts the previous delta back. Ctrl-C
after that, while the old trees are deleted, finishes the cleanup and prints
`interrupted, but the delta was already published at <path>`. The command then
stops without printing the stanza, and `--serve` and `--run-avocado` do not run.

**Pipeline.** The feed-ready build runs first; a build that fails leaves the previous
delta untouched. Then bakar builds a filtered view of the deploy directory that
holds only the packages of the named recipes (the repo map is kept, because the
staging script exits when it is missing), and publishes that view head-only: the
repositories are rendered at the live head, and no snapshot, no SBOM and no
`snapshots-latest.json` pointer is written, so a client cannot pin against the
delta. Pass `--snapshot` to mint a snapshot as `sync` does. The delta
directory also receives two files:

| File | Content |
|------|---------|
| `recipe-map.json` | One entry per recipe: its RPM package names, layer (the layer repository's directory name, e.g. `meta-openembedded`), layer commit, `epoch`, `pv`, `pr`, `srcrev`, machine, release and `task_hash` |
| `delta.json` | The base release, channel and snapshot id the delta was built against (`base.snapshot_id` is `null` unless `--base-snapshot` was given), the recipes built, the build's run id and the delta path; a refresh that pulled a remote build adds a `source` record ([below](#pulling-a-remote-build---from)) |

`delta_path` in `delta.json` is informational: it records where the delta was
written, and nothing in bakar reads it back.

A recipe that was built only as `nativesdk-<recipe>` (a `BBCLASSEXTEND`
recipe whose target form was never built) is published under its own name: with
no pkgdata for `<recipe>`, the refresh reads the pkgdata of `nativesdk-<recipe>`,
so `recipe-map.json` lists `<recipe>` with the `nativesdk-` package names. A
recipe that has its own pkgdata never reads the variant.

### Recipes in an alternate multiconfig

A recipe that an alternate BitBake multiconfig builds, such as the L4T kernel of
a build that also carries a mainline one, is named `mc:<multiconfig>:<recipe>`,
for example `--recipe mc:jetson-l4t:linux-noble-nvidia-tegra`. The local refresh
hands that name to the feed-ready build as a multi-kernel recipe. The refresh,
local or `--from`, reads the recipe's pkgdata from `tmp-<multiconfig>`, the
directory beside the primary `tmp` that the multiconfig files set as `TMPDIR`;
the packages themselves come from the primary deploy tree, where the
multi-kernel merge of the feed-ready `avocado-distro` build copies them, not
the multiconfig build. `recipe-map.json` records the bare recipe name, and
`delta.json` lists the name as you typed it, prefix included.

Every kernel multiconfig publishes the unversioned package names `kernel`,
`kernel-dev`, `kernel-dbg` and `kernel-vmlinux` into the one merged deploy
tree, one file per kernel, so the newest file of such a name can belong to
another kernel. A `mc:` recipe therefore takes, for each of its packages, the
file whose version and release equal the `PKGV` and `PKGR` in its own pkgdata,
not the newest file of that name. A package of the recipe that has no RPM at
all is left out, as for any recipe. A plain recipe keeps the newest file: only
the `mc:` form reads the pkgdata versions, so a refresh that works today
publishes the same files.

A plain recipe name always reads the primary multiconfig's pkgdata. When the
primary and an alternate multiconfig both build a recipe of that name (each
kernel's `nvidia-kernel-oot`, for example), the plain name publishes the
primary one's packages without any warning; name the other with the `mc:` form.

In `recipe-map.json`, `pr` is the RPM release as it appears in the package file
name (the `PKGR` value in the runtime package data, for example `r0.1` with the
PR-server suffix), not the recipe's own `PR`. `task_hash` is the bitbake
taskhash read from the build's stamps and is written as `null` when it cannot be
read unambiguously; the comparison between two builds of a recipe then falls
back to `epoch`, `pv`, `pr`, `srcrev` and the layer commit. `layer_commit` is written as `null`
when the layer repository's commit cannot be determined, never as an empty
string. When more than one layer provides a recipe, pkgdata cannot say which
one built it (it carries no recipe path), so the refresh asks bitbake: it runs
`bitbake-getvar --value --ignore-undefined -r <recipe> FILE` for each such
recipe in one kas shell, and records the layer whose repository holds that file
together with that layer's commit. The query runs once per refresh, in one kas shell
(about 22 seconds to start on a measured workspace), but every
`bitbake-getvar -r` in it is a full recipe parse, so the cost grows with the
number of recipes asked about. All the answers share one 900 second budget; a
timeout or a failing shell keeps the answers already given and leaves the rest
unresolved. The query is skipped when no named recipe is provided by layers of
more than one repository. A recipe that one layer provides, or whose layers all
live in one repository, is never queried. If the query fails or gives no usable
answer, the recipe is recorded under the first layer, with a `null`
`layer_commit` only when the layers span several repositories (layers of one
repository share a commit). The refresh prints a warning for each such recipe
naming every layer and what it recorded, and a failed query only adds a warning;
it never fails the refresh. The query runs in a local kas shell against the local
workspace and does not follow a remote build (`bakar build --on`). A refresh
that pulls a remote build ([below](#pulling-a-remote-build---from)) does not run
it: the host computes the entries itself and the local refresh reads them from
the host's description.

**Release and channel.** The pair the delta is published under comes from the
build: the release codename the feed-ready build reports (its
`DISTRO_CODENAME`), else the testdata of the built machine. An exported
`KAS_MACHINE` decides that machine, and the delta's target is named after it
too. A release you typed with
`--release` that differs from the declared one is refused, because repository
metadata stays separate per release. A channel you typed that differs from the
declared one is kept, with a warning that consumers must name this delta's path.
A pair you left out is taken from the build. The local refresh decides the pair
as soon as the probe reports the codename, before bitbake starts, so a refused
pair costs no build. A build that declares no usable pair (no codename, or one
that names no release or channel) is not published under a local default: you
must type both `--release` and `--channel`, and one typed option is not enough.
The `--from` refresh applies the same rule to the pair its host build declares
([below](#pulling-a-remote-build---from)).

**Guards.** Each of these refuses with exit `1` before anything is written, or
(for the build-dependent ones) before the delta is wiped, and names the way out:

- A second refresh holds the refresh lock, `<feed root>-delta.lock`, a file beside
  the feed root (never inside it). Refreshes are not
  queued, because the second would wipe the delta the first is still building.
- A build is running in the workspace. A running build rewrites the deploy tree
  the refresh stages from; wait for it or run `bakar stop`.
- A repository under the delta channel directory carries `.bakar-mirror.json`,
  so `bakar feed mirror` created it. A refresh would replace another publisher's
  metadata; choose another feed root or remove the mirrored repository.
- The probe reports a codename that cannot give a publish pair: a `--release` you
  typed that differs from the declared one, or a build that declares no usable
  release or channel while you typed less than both options. The refusal names
  each missing option (`request one with --release and --channel` when neither
  was typed) and comes before bitbake starts, so it costs no build.
- The pair decided from the codename differs from the one the refresh was set up
  with, and a repository under the delta or work channel directory of the new
  pair carries `.bakar-mirror.json`, or a stage root of the new pair resolves to
  the synced feed root. The same mirror and stage-root guards above are
  re-checked for the changed pair before bitbake starts.
- The delta stage root resolves (symlinks followed) to the synced feed root or
  to the stage root `feed sync` uses. A refresh would wipe the published
  packages, or the stage of a running sync.
- A named recipe is in none of the configured layers, or the build produced no
  packages for it. A plain name is looked up in the primary multiconfig only; a
  recipe built in an alternate multiconfig must be named
  `mc:<multiconfig>:<recipe>`.
- A recipe named `mc:<multiconfig>:<recipe>` has no pkgdata in
  `tmp-<multiconfig>`; the refusal names the multiconfig and the directory it
  read. A name of that shape with an empty part is refused before the build.
- A package of a `mc:` recipe has RPMs in the deploy tree, but none at the
  version-release its pkgdata records; the refusal names the package, the
  expected version-release and the files it found. Pkgdata whose runtime file
  carries no `PKGV` and `PKGR` is refused the same way.
- Two named recipes would publish different files under one package name, such
  as a plain kernel recipe and a `mc:` one in the same refresh; refresh them
  separately.
- `avocado-repo.map` in the deploy directory is older than packages already
  there that this refresh did not build, so a sync from it could omit them.
  Rebuild an image or the `avocado-complete` target to rewrite the map, then
  retry.
- `avocado-repo.map` is missing from the deploy directory. The refusal says
  that only the `avocado-distro`, `avocado-sdk`, `avocado-complete` and
  `avocado-feed-index` meta-targets write it, and points at
  `bakar build <kas> --feed-recipe <recipe> --on <host>`, the feed-ready build
  that writes it for just the named recipes. A local refresh runs that build
  itself, so it meets this refusal only when the map is removed afterwards.

The map check is shaped by one measured behavior: a build of a plain leaf recipe
does not rewrite `avocado-repo.map` (it is written by meta-target recipes such
as `avocado-complete`, not by the recipe). The refresh therefore compares the
map only against packages that were in the deploy tree before the build;
comparing against the packages it just built would refuse every refresh.

The preflight that `bakar feed doctor` reports runs before the build, so a
missing prerequisite costs seconds. With `--serve` the port is also checked
before the build, and a port already in use exits `1` without building.

**Output.** The sentences meant for a person go to stderr; the stanza and the
commands go to stdout, so you can paste or pipe them. The stanza is a `repos:`
map keyed by feed name, one entry per delta repository that holds packages. A
directory entry carries the repository `path`, relative to `--project`, and its
`stages`:

```yaml
repos:
  bakar-delta-target-qemux86-64:
    path: ../avocado-feed-delta/2026/edge/target/qemux86-64
    stages: [rootfs, runtime]
  bakar-delta-sdk-all:
    path: ../avocado-feed-delta/2026/edge/sdk/all
    stages: [sdk]
```

Feed names are `bakar-delta-` plus the repository path with `/` replaced by
`-`. Repositories under `sdk/` list the `sdk` stage; all others list `rootfs`
and `runtime`. The three avocado commands follow the stanza:

```text
avocado unlock
avocado install
avocado build
```

The paths and repository names above are illustrative; the command prints the
real ones for your feed root.

With `--serve`, bakar also starts the static server over the delta root on
`--bind`/`--port` (defaults `127.0.0.1` and `8080`) and prints a second `repos:`
map of `url:` entries under a `# served alternative to the directory repos above`
comment. The URL host is the bound address unless `--advertise HOST` names
another, because an address the server is not listening on is never advertised
on its own. If nothing comes up on the address, the command exits `1`, prints
the directory stanza without a URL stanza and skips the avocado run.

With `--run-avocado`, bakar runs `avocado unlock`, `avocado install` and
`avocado build` in `--project`, one after another, stopping at the first
failure (exit `1`). Each command has a one-hour limit. Without the flag, no
avocado process starts, and no file in the project is modified: the stanza is
printed for you to paste.

### Pulling a remote build (`--from`)

`bakar feed refresh --from HOST --run RUN_ID` builds nothing. It copies the
packages of a build that `bakar build --on HOST` already finished on another
machine, and publishes them as the same delta feed, so the inner avocado loop
gets a hit for work the remote machine built.

**Prerequisites.**

- A bakar on the host that can run `bakar feed describe`, because refresh runs
  it there. Refresh uses a [copy of the local bakar](dispatch.md) on the host
  and installs the copy first when it is missing, so the host's own bakar does
  not have to match. When no copy can be used, the host's own bakar runs
  instead: refresh refuses one whose version or content hash differs from the
  local one, and `--yes` overrides that. A host bakar that lacks the
  `feed describe` verb is refused, and `--yes` does not override it.
- A finished build started with `bakar build --on HOST`. The build must have
  succeeded and no build may be running on the host.
- Its run id, which dispatch prints as `remote run-id`. A build dispatched by an
  older bakar did not record where its kas file and workspace were, so it is
  refused with a message saying the build must be dispatched again.
- A build directory on the host that holds an `avocado-repo.map`. The map is
  written by the meta-target recipes that inherit `avocado-repo-map` -
  `avocado-distro`, `avocado-sdk`, `avocado-complete` and `avocado-feed-index` -
  so a build of only the recipe you want (`--target htop`) in a fresh build
  directory has none and is refused. The refusal points at the feed-ready
  build, `bakar build <kas> --feed-recipe <recipe> ... --on <host>`, which
  writes the map for just the named recipes. A local refresh runs that same
  build itself.
- When the run was built feed-ready (`--feed-recipe`), it records the recipes it
  was built for, and a refresh with `--from` refuses a recipe outside that
  record. The refusal names the recipes the run was built for and the
  `--feed-recipe` flags to dispatch for the missing ones. A run that was not
  built feed-ready has no such record and is not restricted this way.

```bash
bakar feed refresh meta-avocado/kas/machine/qemux86-64.yml \
  --recipe htop --recipe my-app \
  --from build-node --run <run-id> \
  --project ~/avocado-project
```

`build-node` is the ssh host you gave `--on`, and `<run-id>` is the one that
dispatch printed. The kas file is the local one: it supplies the pins that the
host's build is checked against and the layer scripts that publish the delta.
`--recipe` and `--project` are required as for a local refresh. `--run`,
`--allow-pin-mismatch` and `--yes` are refused without `--from`. Do not confuse
`--run` with `--run-avocado`: `--run` names a run on the host, while
`--run-avocado` runs the printed avocado commands in `--project`.

**Order.** The refresh lock comes first, so a second refresh is refused before
the host is contacted. Then the bakar that runs on the host is chosen (the copy,
or else the host's own after its version check), the host
describes the run, the pins and the release and channel are judged, the files
are pulled and verified, and the delta is swapped in last. A refusal or failure
at any step leaves the previous delta in place and removes the staging
directory.

**What is pulled, and nothing else.** The host's description lists the files by
exact relative path, with size and sha256: the RPM files of the named recipes'
packages, `avocado-repo.map`, and the image test-data files
(`images/<machine>/<name>.testdata.json`). rsync copies that list with
`--files-from`, so no pattern or wildcard is ever expanded, into a private
staging directory beside the delta's stage root. The limits that apply:

- Only three path shapes are accepted: `rpm/<arch>/<name>.rpm`,
  `rpm/avocado-repo.map` and `images/<machine>/<name>.testdata.json`. A path
  with `..`, a leading `/`, a backslash or any other shape refuses the pull
  before a byte moves.
- A file over 2 GiB, or a total over 8 GiB, is refused. The staging
  filesystem must also hold the total plus ten percent.
- Symbolic links, hard links, devices and other special files are never copied,
  and one found in staging refuses the pull. File modes and owners are not
  carried over.
- After the copy, staging must hold exactly the described files, each with the
  described size and sha256. Then the host describes the run a second time. A
  build that is live by then, or any file whose size or checksum differs from
  the first description, refuses the pull.

**Pin check and `--allow-pin-mismatch`.** The description carries the commit
each build layer directory on the host holds. The refresh compares those with
the pins the local kas file declares. A layer that differs from its pin, or
whose commit the host could not read, refuses the refresh and names the layer.
`--allow-pin-mismatch` publishes anyway; the `source` record then carries
`pin_override: true`.

`meta-avocado` is the layer the feed delivers, so it is not held to a pin.
Instead the refresh judges the commit the host built against the HEAD of the
local meta-avocado checkout, and reports one of four verdicts:

| Verdict | When | Effect |
|---------|------|--------|
| same | The host built the checkout's HEAD | Nothing printed |
| snapshot | The host built a commit whose subject starts `bakar dispatch snapshot of` and whose first parent is the checkout's HEAD | A note naming both commits; publishes |
| behind | The host built a commit (or a snapshot's first parent) that is a proper ancestor of the checkout's HEAD | A warning with the commit count the host is behind; publishes |
| unknown | The host's commit or the checkout's HEAD cannot be read, the checkout does not have the host's commit, or it has it but it is neither HEAD, a snapshot of it nor an ancestor of it (the host is ahead of the checkout, or history diverged) | Refused naming both commits; publishes only with `--allow-pin-mismatch`, with a warning and `pin_override: true` |

**Release and channel.** The pair comes from the build: the codename of a
feed-ready build, else the testdata in its deploy tree for the machine recorded
with the run, which also names the delta's target (the configured machine when
the run recorded none). A `--release` you typed
that disagrees with it is refused naming both, because repository metadata
stays separate per release. A `--channel` you typed that disagrees is kept, with
a warning that consumers must name this delta's path. A release or channel you
left out is taken from the build, and the local defaults are not held against
the build. When the run records no usable codename (null or empty) and you typed
less than both `--release` and `--channel`, the refresh is refused naming each
missing option; one typed option is not enough, so type both to publish. A pair
taken from the codename has its provenance printed as a note, not a warning. The printed stanzas and the `--serve` URL use the pair
the delta was published under, and the `base` in `delta.json` is the
`--base-release`/`--base-channel` you typed, else that same pair.

**`--yes`.** It overrides only a difference between the host's own bakar and the
local one, which matters only when no [copy of the local bakar](dispatch.md) can
be used on the host. It does not override a failed pin check (use
`--allow-pin-mismatch`), a live build or a refused file.

**The `source` record.** A remote refresh adds a `source` object to
`delta.json`; a local refresh never writes one:

| Key | Content |
|-----|---------|
| `host` | The ssh host the files came from |
| `run_id` | The run id on that host |
| `pulled_at` | When the pull finished, an ISO 8601 UTC timestamp |
| `observed_layers` | The commit each build layer directory held on the host, keyed by layer repository (`null` when unreadable) |
| `pin_override` | `true` when `--allow-pin-mismatch` let a pin mismatch through |

**Limits.**

- Runs of the vendor families `nxp` and `ti` are refused. Only builds
  dispatched from a release workspace (a `meta-avocado` checkout) or from a
  layer repository carry the two dispatch variables that the host needs to
  describe them.
- The files are checksummed against the host's own description, which guards
  against a corrupt or changing copy. They are not signed and not
  authenticated: a delta published this way is as trustworthy as the host and
  the ssh path to it.
- `bakar build --feed` combined with `--on` stays refused; run the sync on the
  host, or build with `--on` and then refresh with `--from`.
- Only meta-avocado kas files are supported. A kas file in a separate layer
  repository is refused with `no meta-avocado checkout holds ...`, because the
  pins are read from that checkout.
- The host finds runs through its run registry under `$XDG_RUNTIME_DIR`. A
  reboot, or a logout without linger enabled, clears it, so a run from before
  either is reported as not registered and must be dispatched again.
- A run that is not the newest build in its build directory is refused, since
  later builds have replaced its deploy tree. Refresh from the newest run.
- The host does not run bitbake, so a recipe provided by layers of more than
  one repository is recorded with the first such layer, and a warning says so.
- The map staleness check compares package mtimes with the run's start time. A
  leaf build whose dependencies were restored from shared sstate with older
  mtimes can therefore be refused; rebuild the map target first.
- A refresh killed outright (a closed terminal, `SIGKILL`) cannot clean up, and
  can leave a `pull-*` directory beside the delta's stage root. Remove it by
  hand.

## Mirroring a published feed

`bakar feed mirror SOURCE_URL` copies repositories of a remote, already-published
feed into the local feed, so a lab or bench host with no board-support checkout
can still build offline against a real package set. It requires at least one
`--target` or `--repo`; called with neither it refuses before making any request.

**What is copied.** Only a repository's current head: `repomd.xml`, the metadata
files it names, and every package those list. A source's `snapshots-latest.json`
pointer and its `snapshots/` tree are never requested or written - the mirror has
no notion of the source's snapshot history, only of what its head currently
publishes.

**Selection.** `--target MACHINE` resolves through the *source's own*
`targets.json` to the repository paths that machine locks, the same way a
client resolves a machine today. `--repo PATH` names a repository directly (for
example `sdk/all`), bypassing target resolution. Both are repeatable and can be
combined. A repository the index declares but the source does not currently
publish is skipped and reported as `declared but not published: ...`, the same
shape `sync` uses for a repo a repo map lists but a build did not stage.

**Integrity.** Every metadata file and every package is verified against the
checksum its own `repomd.xml`/primary listing declares before it is written;
a mismatch retries and then fails the run naming the file. `repomd.xml` itself
is written last and atomically, after every package it names has verified -
so a client can never resolve a `repomd.xml` pointing at packages that are only
partially there. A source-published detached signature (`repomd.xml.asc`) is
copied immediately before `repomd.xml`, never after.

**Limits and retries.** A download is cut off at the size the source declares
for it. A metadata file with no declared size is limited to 1 GiB; a longer one
fails the run without a retry, naming the URL, and leaves no partial file. A
connection error, a timeout, an HTTP 5xx, or a garbled or cut-short response is
retried, up to 3 attempts in total.

**Repository names.** A repository name may hold only letters, digits and
`_ + ~ . -`, with `/` between its segments.

**Confinement.** The mirror writes only inside the target repository directory
or the channel's shared `_pkgs` pool - never outside the channel root, however a
source's metadata names a file. A location outside those two places is refused
before any request is made for that repository. A source `repomd.xml` that
declares an XML entity or a document type is refused the same way: the run
aborts with an error naming the repository and nothing is written.

**Ownership.** A repository this run did not create is never overwritten: if
the local repository already carries a `repomd.xml` or a snapshot pointer with
no matching `.bakar-mirror.json` marker (or a marker naming a different
source), the run is refused for that repository before its first request, and
the message says to choose another feed root (`-w` or `[build] feed_dir`) or
remove the local repository directory. `.bakar-mirror.json` is the provenance
marker mirror writes into each repository it publishes, recording the source
channel that repository came from - this is what the ownership check reads
back on a later run.

**Resume.** Re-running the same command is safe and cheap: a package whose
existing bytes already hash to the declared checksum is reused rather than
re-fetched, so an interrupted mirror picks up where it left off.

**Disk space** is checked with a preflight against every unique package this
run needs, before any package is requested - a run that would not fit fails up
front rather than partway through.

`bakar feed gc` needs no mirror-specific handling: it prunes stale metadata and
orphaned pool files exactly as it does after a `sync`, so re-running `mirror`
against an updated source and then `gc` reclaims what the previous mirror left
behind.

### Metadata-only mirrors

`bakar feed mirror ... --metadata-only` fetches and verifies each repository's
`repomd.xml`, its signature and the metadata files it names, and downloads no
package. The repository then resolves and lists what the source publishes, and
a client that needs the files fetches them elsewhere. Because nothing is
downloaded, the disk-space preflight is skipped and the summary reports
`downloaded: 0 packages`.

The marker `.bakar-mirror.json` of every mirrored repository, full or not,
holds the keys `source`, `revision`, `mirrored`, `repomd_sha256` and `mode`.
`mode` is `metadata-only` or `full`. A metadata-only mirror writes no snapshot
pointer, like any mirror.

Because its metadata names packages the mirror never fetched, a metadata-only
repository would read as full of dangling references to `bakar feed gc`. `gc`
therefore skips its reference audit for a repository whose marker says
`metadata-only`. Any doubt (no marker, no `mode` key, an unreadable marker)
keeps the repository audited, so a real dangling reference is still reported.

### Do not mix sync and mirror

Do not mix `sync` and `mirror` for the same repository. `sync` renders it from
a local build's deploy tree and `mirror` copies it from a remote source's head.
The mirror side is guarded by the ownership check above, which refuses to
overwrite a repository it did not create. The sync side is guarded too: a sync
(and so `bakar build --feed`) refuses to publish into a channel directory in
which a repository carries `.bakar-mirror.json`, whether or not the build
declares that repository, and says to choose another feed root (`-w` or
`[build] feed_dir`) or to remove the mirrored repository. A metadata-only mirror
holds no packages, so rendering a local build over it would leave two publishers
under one head and a repository that resolves packages it does not hold. Give
each publisher its own feed root.

**The exception is a complete extension mirror.** A sync accepts a channel when
every mirrored repository in it is a `target/<machine>-ext` that was mirrored
with its packages (`mode` is `full`) and whose mirror run finished. A sync only
reads such a repository and copies it into the snapshot, so two publishers do not
mix. A metadata-only extension mirror still refuses the sync, and so does a
symbolic link in the channel that leads into a mirrored repository. `bakar feed
refresh` has no such exception: any mirrored repository in the delta's channel
refuses it.

It works in that order only: mirror the extension repository first, then sync.
`bakar feed mirror` still refuses a channel that a sync has written to, so an
extension mirror in it cannot be refreshed there. Mirror the new state into a new
channel and sync the builds into that one.

### Offline-lab walkthrough

A bench host with no board-support layer checkout at all - only `bakar` and
Python - can still stand up a local feed from a published one:

```bash
bakar feed mirror https://repo.avocadolinux.org --target rzv2n-sr-som -w ~/avocado-lab
bakar feed index -w ~/avocado-lab
bakar feed serve --bind 0.0.0.0 -w ~/avocado-lab
```

`mirror` and `serve` need only Python - neither touches a layer checkout or a
build tool. `bakar feed doctor`'s `createrepo_c` check applies to `sync`, which
this workflow never runs.

## Importing externally built RPMs

`bakar feed import SOURCE_DIR` publishes RPMs that something other than a bakar
build produced into one repository of the local feed. It needs a directory that
holds rpm-md metadata (`repodata/`) and the RPMs that metadata lists. It needs
no finished build, so it takes either a kas YAML or `--scripts` (a meta-avocado
scripts directory), exactly one of the two. `--release`, `--channel` and `--repo`
are required and have no defaults.

**Validation.** Before it writes anything the command refuses a source directory
that holds an RPM the metadata does not list, a symlink, a file whose location
is not a bare file name, a checksum that is not `sha256`, or a file whose digest
differs from the metadata. It also refuses a channel that holds any repository
it did not create, such as one that `sync` or `mirror` wrote.

**Repository form.** `--repo` must be `target/<machine>-ext`, for example
`target/qemux86-64-ext`. The command writes the head repository only: it mints no
snapshot, writes no `snapshots-latest.json` pointer, and does not change
`targets.json`. A channel that holds only `-ext` repositories therefore yields an
empty `targets.json` from `bakar feed index`, which is expected.

**Use a dedicated channel.** Import into a channel of its own, for example
`private`. The import cannot share a channel with `sync` or `mirror`
repositories: it refuses a channel with a repository it did not create, so a channel that
`sync` or `mirror` already wrote to cannot take an import.

**Re-imports and stale files.** The command prints the imported count, the newly
pooled count and the stale metadata and pool RPM counts. It never deletes the
stale files; `bakar feed gc` does. A self-contained re-import rebuilds the whole
repository, so the RPMs the new import does not list are gone with the old
repository directory; only the pool entries a converted pooled repository used
stay behind ([below](#layouts)).

### Layouts

`--layout` takes `pooled` (the default) or `self-contained`; any other value is
refused before the feed root is created.

| Layout | Where the RPMs live | Package locations in `repodata` |
|--------|---------------------|---------------------------------|
| `pooled` | The channel's `_pkgs` pool, shared with the rest of the channel; the repository points at them, as a `sync` repository does | `../../_pkgs/...` |
| `self-contained` | Inside the repository directory, beside `repodata/` | A bare file name |

The marker `.bakar-import.json` sits beside `repodata/` in both layouts and
records the kind, the label, the layout, the import time (UTC) and each RPM's
file name and sha256. It never records a host path. A marker without a `layout`
key, written before the option existed, reads as pooled.

- Only a self-contained repository works as an avocado `path:` repository,
  because its RPMs sit flat beside `repodata/`. A pooled repository holds
  locations that leave its directory, so a client reads it only through
  `bakar feed serve` and a `url:` repository. Observed on 2026-12-10 with
  `avocado install` and an extension package: a self-contained import installs
  (exit 0, the package resolved from the repository), and the same RPMs
  imported pooled fail with `Error opening .../../_pkgs/<aa>/<sha>.rpm: No such
  file or directory` followed by `has incorrect checksum` (exit 1).
- The import source must already be a repository (`repodata/repomd.xml`). A
  directory of bare RPMs is refused with `cannot read repodata/repomd.xml`; run
  `createrepo_c` on it first.
- A `repomd.xml` that declares an XML entity or a document type is refused,
  naming the repository, and the command exits 1 with nothing written. Import
  places packages without following symlinks and refuses an entry that is not a
  regular file.
- A pooled import into a repository recorded as self-contained is refused,
  naming the repository and saying to import with `--layout self-contained` or
  to remove the repository directory first. Nothing is written.
- A self-contained import into a pooled repository converts it. The repository
  is built in a sibling directory and swapped in after `createrepo_c` succeeds,
  so a failure keeps the previous package set. The pool entries the pooled
  repository used stay in `_pkgs` and count as orphaned until
  `bakar feed gc --confirm` removes them.
- A self-contained import never creates, changes or removes anything under the
  channel's `_pkgs` pool, and its result line reports `newly pooled: 0`.

**Reaching the repository.** avocado disables an `-ext` repository in sdk,
runtime and ext installs. A client therefore names the repository with an
explicit base URL, for example `http://HOST:8080/<release>/<channel>/target/<machine>-ext/`,
not the built-in extension route, and it does so even when its other
repositories are pinned to a snapshot. Its base repositories still come from
its distro feed.

**Access control.** bakar applies none. Anyone who can reach the feed's URL can
fetch these RPMs, so share the feed only inside a trusted local network. The
command ends its output with a note saying so.

```bash
bakar feed import ./external-rpms kas/qemux86-64.yml \
  --release 2024 --channel private --repo target/qemux86-64-ext --label vendor-drop
```

## bakar feed compose

`bakar feed compose --name NAME --source DIR [--source DIR]...` merges several
source channels into one flat overlay repository that an avocado project can
name as a `path:` repository. A feed-ready delta, an import channel and a synced
or mirrored channel each live in their own channel directory, and avocado reads
repositories, not channels. It takes no kas YAML and builds nothing; the feed
root comes from `--workspace`/`-w` or the usual walk up from the current
directory. It needs `createrepo_c` on `PATH`.

```bash
bakar feed compose --name thor \
  --source ~/feed-delta/2026/edge \
  --source ~/feed/2026/private \
  --target jetson-agx-thor
```

**Sources and priority.** A source is a `<root>/<release>/<channel>` directory
holding rpm-md repositories. `--source` is repeatable and its order is the
priority, highest first. Priority works by package name, not by version: a name
that an earlier source provides is taken from that source only, with every
version it holds and from every repository of it, and a later source adds only
names no earlier source provides. A name taken from one source while a later one
also provides it is reported as `shadowed`, naming both. `--target MACHINE`
(repeatable) limits what is read from each source to `sdk/all`, `sdk/<machine>`,
`target/<machine>` and `target/<machine>-ext`; without it every repository of
every source is read, so a channel that mixes machines fails on a same-version
checksum clash instead of blending. A source given twice, a source inside the
overlay root or the overlay root inside a source is refused. Sources are only
read: compose modifies, locks and removes nothing in them, never reads their
`snapshots/` tree, and refuses a symlink instead of following it. A targeted
run (`--target`) checks only the directories it reads for symlinks (`sdk/all`,
`sdk/<machine>`, `target/<machine>` and `target/<machine>-ext`), so a symlink
elsewhere in the channel does not stop it. A `repomd.xml` that declares an XML
entity or a document type is refused as the command's ordinary refusal, naming
the repository.

**The overlay.** The overlay is `<feed root>-overlay/<name>`, a sibling of the
feed root, so it never sits inside a channel. The packages are placed flat
beside `repodata/` by hard link, or copied when linking fails, and the metadata
lists exactly the files present. The directory is built whole and swapped in
after `createrepo_c` succeeds, so a failed run keeps the previous overlay.
`.bakar-compose.json` in it records the name, the time, the sources in order and
the source of each file; a directory at that path without the marker, or a
symlink, is refused and left alone. Two selected files with the same file name
and different content, and a package whose file is missing, unreadable or
reached through a symlink, are refused before anything is written. Packages are
placed without following symlinks, and an entry that is not a regular file is
refused. An interrupted `createrepo_c` is killed with its process group and
leaves no `.new` directory behind.

**The snippet.** The report lines for a person (packages taken per source, each
shadowed name, the overlay path) go to stderr. stdout carries only the avocado
snippet, which lists the overlay before `avocado` under `distro.feeds`. Compose
holds the lock of the overlay root (`<feed root>-overlay/.bakar-feed.lock`)
while it writes, not the feed root's lock.

```yaml
distro:
  feeds: [bakar-overlay-thor, avocado]
repos:
  bakar-overlay-thor:
    path: /home/me/avocado-feed-overlay/thor
```

The overlay works as a `path:` repository: the RPMs sit flat beside `repodata/`
and every location is a bare file name. Observed on 2026-12-10 with
`avocado install` on dnf4 4.24 (`sdk:2026`), pasting the snippet as printed:
the install exits 0; the rootfs and initramfs took the kernel 6.8.12 family
from the overlay although the public feed had a newer 6.8.12 build, so the
overlay wins over a newer public version; the extension package came from the
overlay; packages the overlay lacks came from the public feed in every stage.
The overlay's `avocado_jetson_agx_thor` and `aarch64` packages were accepted
next to the public ones, inferred from the transaction (the sysroot's arch
variable was not read). In the SDK stage the overlay was enabled and its
metadata fetched but no package came from it, so that stage neither confirms
nor refutes overlay use. An overlay `noarch` package and dnf5 were not tried.

**Shadow report (`--against`).** With `--against URL`, `--release`, `--channel`
and exactly one `--target`, compose fetches only the public feed's repository
metadata (`repomd.xml` and the primary listing, never a package) for `sdk/all`,
`sdk/<machine>`, `target/<machine>` and `target/<machine>-ext`, over https only.
A repository the public feed answers 404 for is skipped, but a channel in which
every repository answers 404 (a mistyped release, channel or machine) makes the
report skipped rather than clean. It prints a `hidden:` line for each name whose
newest overlay version is older than the public feed's newest. The line says a
plain-name install takes the overlay's older version, so the newer public
package is hidden, for plain-name installs only: a dependency or an explicit
version still reaches the public package, as measured with dnf4 and dnf5. It
then prints a `local only:` line for each name the public feed does not have, at
most 20 of them; further names are summarized by one `local only: and N more not
listed` line, and the `shadow report:` line, which carries the overlay, public,
hidden and local-only counts, keeps the exact total. The report changes neither
the overlay nor the exit
status, with one exception: with `--strict`, a hidden package, or a report that
was skipped because the public feed could not be fetched or read, exits `1`
after the overlay is written. Without `--strict` a skipped report only prints
`shadow report skipped:` and the reason.

`--against` reaches only the public host. A channel that exists only locally,
such as `2026/private`, answers 404 there, so it is a source for compose and
never a shadow target.

**What it does not do.** Compose does not mint a snapshot, write `targets.json`
or serve anything, and `bakar feed gc` and `bakar feed status` do not examine the
overlay, which lives beside the feed root and outside what `serve` exposes. It
does not edit the avocado project: you paste the snippet. It does not choose a
newer version across sources, and it does not make a hidden package reachable;
the shadow report only tells you which names are affected.

## bakar feed check

`bakar feed check --project DIR` compares the packages an avocado project asks
for with the packages a channel of the local feed lists now, and names the ones
the channel cannot provide. It finds in a moment what an install would stop at
one package at a time. It only reads: it builds, installs and changes nothing.

```bash
bakar feed check --project ~/avocado-project
bakar feed check --project . --target qemux86-64 --release 2026 --channel edge
```

**Load the project's environment first.** The command runs `avocado config show`
in the project directory, so `avocado` has to be on `PATH`, and the variables that
`avocado.yaml` uses have to be set as they are for an install. The query has a
limit of 60 seconds. The feed root comes from `--workspace`/`-w` or the usual walk
up from the current directory.

**Machine, release and channel** are the ones an install would use, unless
`--target`, `--release` or `--channel` says otherwise. The machine is
`AVOCADO_TARGET`, else `default_target`. For release and channel the first of
these counts:

1. `AVOCADO_RELEASEVER`, `AVOCADO_SDK_REPO_RELEASE` or `distro.repo.releasever`,
   written `<release>/<channel>`, with or without `/snapshots/<id>`
2. the feed that `distro.repo` names, or `repos.avocado`
3. `sdk.repo_release`
4. `AVOCADO_DISTRO_RELEASE` and `AVOCADO_DISTRO_CHANNEL`, else
   `distro.target-<machine>` over `distro`

The command stops and asks for both options when the project uses an
organization's channel, or when the distro feed and `distro` name different
channels.

**What it compares.** The package lists of runtimes, extensions and the SDK come
from avocado, which composes them. The packages of the root file systems, the SDK
compile sections, an extension's own SDK part and a runtime's kernel are not in
avocado's report, so the check reads them from `avocado.yaml`. It asks for what an
install would ask for:

- runtimes scoped to another machine are left out, and so are extensions that no
  runtime for this machine uses or depends on
- the `<machine>` and `target-<machine>` blocks of a runtime count, including its
  extension list and its kernel
- of several `rootfs` or `initramfs` images, the one named `default` or the only one
- a compile section only when a package, a runtime or its kernel names it

A package that the project builds itself is left out. A request counts as provided
when a package name, a provided name or a listed file matches it in one of these
repositories:

| Asked for by | Looked up in |
|--------------|--------------|
| A runtime, an extension, an SDK compile section | `target/<machine>` |
| The SDK, an extension's SDK part | `target/<machine>`, `sdk/<machine>`, `sdk/all` |
| `rootfs`, `initramfs` | `target/<machine>`, `target/<machine>-ext` |

avocado disables `target/<machine>-ext` in all installs except those of the root
file systems. A package that only this repository has is therefore missing for a
runtime, an extension or the SDK, and the line says so.

**Output.** Each missing package is one line on stdout, with the part of the
project that asks for it:

```text
missing: ethtool - extension networking
missing: jq - runtime dev (only target/qemux86-64-ext has it, and avocado disables that repository here)
```

The channel, the machine, the `not checked:` lines and the counts go to stderr.

**What it does not check.** A `not checked:` line names a request or a part of the
project the command could not judge:

- a name with a template that avocado left in place, or with a wildcard
- a file path the channel's list does not show; such a list names only some files
- a block in `avocado.yaml` that holds for the machine or for one kernel and asks
  for packages
- what differs for the machine, when `--target` is not the project's default
  machine, because avocado composed the lists for the default one
- a package the channel lacks that an extension kept elsewhere asks for, because
  that extension's own file may build it
- a `rootfs` or `initramfs` taken from another directory, and an extension from a
  git or package source for which avocado listed no package
- a runtime's kernel that the project file does not define

Some things are never checked, and every run says so: package versions, packages
avocado itself adds to the root file systems, extensions fetched as packages,
feeds the project adds, and the SDK packages, compile sections and blocks of
extensions kept outside `avocado.yaml`. The check also compares with the current
lists, not with the snapshot the project is pinned to.

**Exit status.**

| Status | Meaning |
|--------|---------|
| `0` | Everything the command covers was checked and is there |
| `1` | At least one package is missing, whether or not something was not checked |
| `2` | Nothing is missing, but something was not checked; or the check could not run (no `avocado`, no such channel, a list that cannot be read) |

## bakar feed index

A sync writes the index itself. Run this command after `bakar feed mirror`, or
when the index was lost.

Derives `targets.json` from the repositories that have actually rendered in the
channel, rather than from what a map declares. Refuses with exit `1` when the
channel directory does not exist, because writing the index would otherwise
`mkdir` a channel created by a typo in `--release`/`--channel` and then report
`(none rendered yet)` as though it were merely unbuilt.

## bakar feed serve and bakar feed stop

`bakar feed serve` starts a static server over the feed root in the background
and records its pid and port in a state file under the feed root. If a server is
already up for that root it says so and returns without starting a second one.
When nothing comes up on the requested address it exits `1` and points at
`--port`, the port already being in use being the usual cause.

**One channel only.** `bakar feed serve --release REL --channel CHAN` serves that
channel and nothing else of the feed. The two options go together; one alone
exits `2`, and a channel that does not exist exits `1`. The address path is the
same as when the whole feed is served, `http://HOST:PORT/<release>/<channel>/...`,
so a project needs no other setting; every other channel answers 404. Such a
server runs beside the one of the whole feed and beside those of other channels,
each on a port of its own, so give the second one another `--port`.

It serves a view: a directory that holds only a link to the channel. The view lies
in your state directory, at
`~/.local/state/bakar/feed-serve/<feed name>-<hash>/<release>/<channel>`, and not
beside the feed, where you may not be allowed to write. The state file of the
server is in the view, so `stop` and `status` find the channel servers that the
same user started on this host.

`bakar feed stop` stops every server of the feed, those of single channels
included, and prints `stopped` or `not running`.

The server that `bakar feed refresh --serve` starts runs over the delta root,
not the feed root. `bakar feed stop` and `bakar feed status` look at the delta
root too, so they find that server without extra options.
`stop` and `status` therefore cover a served `refresh --serve` as well as `serve`.
When a plain `serve` and a served `refresh --serve` run together, `stop` ends both,
while `status` reports only the plain `serve` server.

The `127.0.0.1` default is deliberate: the feed is not exposed to the network
unless you pass `--bind` explicitly.

## bakar feed status

Reports the feed root, the channel root, the rendered targets, the pool entry
count, the snapshots present, and whether a server is running (with its URL).
Each running server of a single channel gets a `serving:` line of its own with
the channel and the URL.

When the stage root holds files, a `stage:` line gives its path and size. That is
the case while a sync runs and after one that failed. `bakar feed gc` does not
touch the stage; the next sync of a channel clears that channel's part. Without
the line, "gc freed nothing" would read as "nothing is using disk".

## bakar feed gc

Previews by default; `--confirm` is required before anything is removed. The
asymmetry is deliberate: a retained snapshot costs disk, a wrongly removed pool
entry costs a rebuild.

`gc` refuses with exit `1` when the channel directory does not exist, and says
that nothing was examined - planning an absent channel would report a clean
no-op for a tree you never synced.

`gc` works on the channel, not on the stage beside the feed root. A sync empties
the stage itself, and what a failed one left there goes with the next sync of the
channel.

It also refuses to do partial damage when it cannot see the whole picture:

- Pointers that exist but name no snapshot mean the set of snapshots clients are
  pinning is unknown, so no snapshot is removed.
- Package lists that cannot be read mean the set of referenced pool entries is
  unknown, so pool reclamation is suppressed.
- Entries under `snapshots/` that are not snapshot ids (or are symlinks) are
  left alone and not counted against `--keep`.
- Repositories whose `repomd.xml` cannot be read are skipped with their metadata
  untouched.

After a confirmed run it audits the result. A dangling reference (an index still
naming a package that is gone) or an unreadable package list makes the command
exit `1` - a dangling reference fails at download rather than at resolve, which
is worse than a missing repository.

> Gap: `--keep` is the only retention control on the CLI, and it bounds
> snapshots by age only. The rules deciding which pool entries count as orphaned
> and which metadata counts as stale are not surfaced in `--help`; see
> `src/bakar/feed_retention.py` for the plan/apply model behind them.

## Concurrent writers

Every command that writes the feed holds an exclusive lock on
`<feed root>/.bakar-feed.lock` for its whole write sequence: `sync` (stage,
render and index, including the sync that `bakar build --feed` runs), `mirror`,
`index` and `gc --confirm`. A second writer waits, printing `waiting for the feed lock
<path>` once, and proceeds when the first finishes. `status`, `serve` and `check`
only read the feed and never take the lock, and neither does the default `gc` preview, which writes nothing.
`refresh` writes only the `-delta` and `-delta-stage` siblings of the feed root,
never the feed root itself, so it does not take the feed root's `.bakar-feed.lock`.
It holds `<feed root>-delta.lock` (a sibling file) from the start of the refresh until the delta is
swapped in and the refresh returns, which refuses a second refresh. This is a POSIX lock (`lockf`)
too, so it also refuses a refresh on another host that shares the feed over NFS; every host that
refreshes the feed must run a build with it. With `--run-avocado`, the
avocado commands run after that, with the lock already released, so a second refresh can replace
the delta while they run. From the last mirror-marker check through the swap it also holds the
`.bakar-feed.lock` of the delta root and of the delta stage root, so a
`bakar feed mirror` aimed at either waits instead of being wiped.

Where the filesystem cannot exchange two directories, a refresh killed in the middle of that swap
can leave a previous delta or stage tree set aside as `.bakar-aside-<channel>` with its own place
empty. The next refresh puts it back before it builds or
publishes anything. It touches no other name, so a copy you made yourself stays where it is.

An older bakar set the tree aside as `<channel>.old`. When such a delta is there and `<channel>` is
missing, the refresh prints the `mv` command that restores it and leaves both names alone.

`mirror --metadata-only` writes the feed root and takes the lock like `mirror`.
`import` takes the feed root's lock too. `compose` writes only the overlay
root, `<feed root>-overlay`, and takes that root's `.bakar-feed.lock` instead.

- `BAKAR_FEED_LOCK_TIMEOUT` is the number of seconds to wait; the default is 900.
- On timeout the command exits 1 naming the feed and the lock file, and writes
  nothing. Under `bakar build --feed` the timeout is reported as "the feed was
  not updated" and the build's own exit code is left alone, as for any other feed
  failure; re-run `bakar feed sync` afterwards.
- The lock is an advisory POSIX lock (`lockf`), so a writer that is killed
  (including SIGKILL) releases it by itself. Do not delete `.bakar-feed.lock`.
- It is a POSIX lock, not `flock`, so a writer on the main node's local disk and
  a writer on an NFS client exclude each other: NFS clients send both kinds to
  the server as POSIX locks, and on the server `flock` and POSIX locks do not
  conflict. Every host that writes the feed must run a build with this lock; a
  host still on the `flock` build is not excluded from the others. The lock is not
  the only reason for one version everywhere: a bakar from before the merging sync
  takes the lock and then publishes only what its own stage holds, see
  [bakar feed sync](#bakar-feed-sync).
- The feed root is created if it does not exist. If it or the lock file cannot be
  written the command fails with the reason rather than running unlocked.
- The lock covers the feed root only; the stage root beside it is not separately
  locked. A sync empties and fills the stage while it holds the feed root's lock,
  so two syncs of one feed do not meet there. The exception is `refresh`, which locks its delta root and its delta
  stage root for the swap, waits up to the same timeout, and on a timeout leaves
  the previous delta in place.

## Feed layout and configuration

The feed root is per-workspace by default (`<workspace>/_feed`), so two
workspaces do not render into one another's feed. Two settings change that:

| Setting | Effect |
|---------|--------|
| `[build] feed_dir` | Explicit feed path, honored verbatim |
| `[build] feed_shared` | Single shared feed under the XDG data home (`~/.local/share/bakar/feed`) |

Inside the root, a channel is `<feed_root>/<release>/<channel>`; the content pool
lands at `<release>/<channel>/_pkgs`, per-machine repositories under `target/`,
immutable snapshots under `snapshots/`, and the client pointer at
`target/<machine>/snapshots-latest.json`, one per machine. Staging happens in a
*sibling* of the feed root named `<feed_root>-stage`, never inside it, because the
feed root is what gets served. The stage holds files only while a sync runs or
after one that failed: each sync empties `<feed_root>-stage/<release>/<channel>`
before and after. What a channel publishes is recorded in its own repositories,
not in the stage. A `.next-*` directory in a channel is a repository that a sync
is about to move into place; one that a killed sync left is removed by the next.
A repository `bakar feed mirror` publishes also carries a `.bakar-mirror.json`
marker alongside its `repomd.xml`, recording the source channel it was copied
from; the ownership guard in "Mirroring a published feed" above reads this file
back on every later mirror run.

`bakar feed refresh` uses two further siblings of the feed root:
`<feed_root>-delta` and `<feed_root>-delta-stage`, described under
"bakar feed refresh".

`bakar feed compose` writes its overlay to a third sibling,
`<feed_root>-overlay/<name>`, described under "bakar feed compose".

## Examples

```bash
# Check prerequisites on a fresh machine, before any workspace exists
bakar feed doctor

# Full check for one build's feed sync
bakar feed doctor meta-avocado/kas/machine/qemux86-64.yml

# Add a finished build to the channel, with a snapshot and the index
bakar feed sync meta-avocado/kas/machine/qemux86-64.yml

# Same, into a non-default release/channel
bakar feed sync meta-avocado/kas/machine/qemux86-64.yml --release 2026 --channel stable

# Stage a wrynose build with no flags: release and channel come from the
# distribution codename the build declares. An explicit pair that disagrees with the build is still refused by the preflight.
bakar feed sync meta-avocado/kas/machine/qemux86-64.yml

# Build two recipes and publish only their packages as a delta,
# serving it to an avocado project
bakar feed refresh meta-avocado/kas/machine/qemux86-64.yml \
  --recipe htop --recipe my-app --project ~/avocado-project \
  --release 2026 --channel edge --serve --advertise 192.0.2.10

# Import externally built RPMs as a repository avocado can name as a path:
bakar feed import ./external-rpms kas/qemux86-64.yml \
  --release 2026 --channel private --repo target/qemux86-64-ext --layout self-contained

# Compose a delta and an import channel into one overlay, checked against the public feed
bakar feed compose --name dev --source <delta channel dir> --source <import channel dir> \
  --target qemux86-64 --against https://repo.avocadolinux.org --release 2026 --channel edge --strict

# Mirror only the metadata of a published feed
bakar feed mirror https://repo.avocadolinux.org --target qemux86-64 --metadata-only

# Which packages of a project can the channel not provide?
bakar feed check --project ~/avocado-project

# Rewrite the client index from what has rendered
bakar feed index

# Serve it locally and check what is there
bakar feed serve --port 8080
bakar feed status
bakar feed stop

# Serve one channel and nothing else of the feed
bakar feed serve --release 2026 --channel edge --port 8099

# Preview a prune, then apply it
bakar feed gc --keep 5
bakar feed gc --keep 5 --confirm
```

## Notes

- The feed depends on `createrepo_c` plus shell tools that `pip` cannot install.
  `bakar feed doctor` is the fastest way to find out which are missing.
- A layer repository that is a shallow clone breaks the ancestor test that
  decides whether the loop's cache verdict treats a recipe's cached package as current: the test asks
  whether the commit a delta recorded for the recipe's layer is an ancestor of
  the layer's current commit, and a shallow clone may not hold that history.
  Fetch the full history of a shallow layer clone (`git fetch --unshallow`).
  The workspace the loop was measured in had no shallow layer: all 45 layer
  repositories reported not shallow, and the smallest held 7 commits.
- Extension repositories (the `-ext` suffix) are listed by the index but
  never staged from a build; their content comes from the extension packaging
  flow. A sync creates the missing ones empty and copies the synced machine's into
  its snapshot ([above](#snapshots-and-extension-repositories)).

## See also

- [capabilities/local-package-feed.md](capabilities/local-package-feed.md) -
  staging, pooled rendering, index derivation, snapshot minting and static serving
- [capabilities/feed-retention.md](capabilities/feed-retention.md) -
  bounding pool and snapshot growth for a feed written on every build
- [capabilities/feed-mirror.md](capabilities/feed-mirror.md) -
  populating the local feed from a published feed
- [capabilities/feed-import.md](capabilities/feed-import.md) -
  importing externally built RPMs, in the pooled or self-contained layout
- [capabilities/feed-compose.md](capabilities/feed-compose.md) -
  composing source channels into one overlay repository
- [build.md](build.md) - `--feed`, `--feed-release`, `--feed-channel`, `--feed-recipe`
- [configuration.md](configuration.md) - `feed_dir` and `feed_shared`
- [doctor.md](doctor.md) - the workspace-wide pre-flight checks
