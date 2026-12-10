# `feed-compose`: composing several local source channels into one flat overlay repository by name priority, with a truthful package listing, a marker-owned directory, and an optional report of packages that hide newer public ones

**Delivered by:** bakar-feed-ready-leaf-build
**Modules touched:** other, tests

## Delivery Note

Invocation: `bakar feed compose --name thor --source <delta channel dir> --source <import channel dir> [--target <machine>] [--against <public feed URL> --release <rel> --channel <chan> --target <machine> [--strict]] -w <workspace>`
Precondition: `createrepo_c` on PATH, at least one `--source` that exists and holds an rpm-md repository, and a feed root that resolves from the workspace
Success signal: exit 0; report lines list how many packages each source supplied and the overlay path `<feed root>-overlay/<name>`; stdout holds the avocado snippet with `distro: feeds: [bakar-overlay-<name>, avocado]` and the overlay's absolute `path:`; the overlay directory holds the RPMs flat beside `repodata` and `.bakar-compose.json`
Silent failure: a package the overlay carries at an older version than the public feed offers is installed by a plain name only from the overlay, but a dependency or an explicit version still resolves to the newer public package; without `--against` nothing reports this

## Purpose

A feed-ready delta (the kernel and its modules), an import channel (externally built RPMs) and a synced or mirrored channel each live in their own channel directory. An avocado project reads repositories, not channels. `bakar feed compose` merges several channel directories into one flat repository an avocado config can name as a `path:` repository, without touching any of them.

## Sources and priority

A source is any `<root>/<release>/<channel>` directory holding rpm-md repositories: a synced channel, an import channel, a mirror, or a delta channel. `--source` is repeatable and the order is the priority, highest first.

Priority works by package name, not by version. A name an earlier source provides is taken only from that source, every version and from every repository of it. Later sources contribute only names no earlier source provides. A name that a later source also provides is reported on stderr as shadowed, naming the source it was taken from and the sources ignored.

`--target MACHINE` (repeatable) limits what is read from each source to `sdk/all`, `sdk/<machine>`, `target/<machine>` and `target/<machine>-ext`. Without it every repository of every source is read, so a channel that mixes machines fails on a same-version checksum clash instead of blending.

A source given twice, a source inside the overlay root or the overlay root inside a source is refused.

## The overlay and its marker

The overlay is `<feed root>-overlay/<name>`, a sibling of the feed root, so it can never sit inside a channel. RPMs are placed by hard link, or copied when linking fails, without following symlinks, and an entry that is not a regular file is refused. An interrupted `createrepo_c` is killed with its process group and leaves no `.new` directory. The directory is built whole and swapped in after `createrepo_c` succeeds, so a failed composition leaves the previous overlay and every file its metadata lists.

`.bakar-compose.json` in the overlay holds the kind, the name, the composition time, the sources in order and the source of each package file. A directory at the overlay path without that marker, or a symlink, is refused and left unchanged, so compose never overwrites something it does not own.

stdout carries only the avocado snippet: a `repos:` entry `bakar-overlay-<name>` with the overlay's absolute `path:`, and `distro: feeds: [bakar-overlay-<name>, avocado]`, which lists the overlay ahead of `avocado`. Everything meant for a person goes to stderr.

An overlay is usable as a `path:` repository of an avocado project: the RPMs sit flat beside `repodata` and every location is a bare file name. An `avocado install` with the printed snippet resolved from the overlay and took its kernel family from it over a newer public version (see [feed.md](../feed.md)).

## Truthful metadata

The overlay's `repodata` lists exactly the RPM files present in the overlay directory. Before anything is written, compose refuses, naming the package and its source repository:

- a package whose file is missing or unreadable;
- a package whose location leaves its repository directory or the channel's `_pkgs` pool;
- a symlinked directory anywhere under the source (not only a repository; a targeted run with `--target` checks only the directories it reads, `sdk/all`, `sdk/<machine>`, `target/<machine>` and `target/<machine>-ext`), metadata file, package directory or package, a directory that cannot be listed, a metadata file that is not a regular file, and metadata that declares an XML entity or a document type (refused as the command's ordinary refusal naming the repository): each is an error, because skipping it would silently drop every repository below it and let a lower-priority source or the public feed supply those names;
- two selected files with the same file name and different content.

## Shadow report

`--against URL` with `--release`, `--channel` and exactly one `--target` fetches the public feed's repository metadata for `sdk/all`, `sdk/<machine>`, `target/<machine>` and `target/<machine>-ext` (a missing repository is tolerated, but a channel in which every repository is missing makes the report skipped, so a mistyped release or channel is never read as a clean report) and compares package names with the overlay. On stderr it prints each name whose newest overlay version is older than the public feed's newest, with both versions (`hidden:`), each name only the overlay provides (`local only:`, at most 20 lines, then one `local only: and N more not listed` line), and one `shadow report:` line with the overlay, public, hidden and exact local-only counts. Only metadata is fetched, never a package file.

The report does not change the overlay and writes nothing into any feed root. It does not change the exit status either, unless `--strict` is given: then a hidden newer package, or a report that was skipped because the public feed could not be fetched, exits 1 after the overlay is written. Without `--strict` an unreachable public feed only prints that the report was skipped and why.

## Sources are only read

Compose reads its sources and never modifies, locks or removes anything in them: their RPMs, metadata, markers and pools are unchanged by a run, and a source symlink is an error rather than something followed. The only lock taken is on the overlay root.

## Not yet verified

Run on 2026-12-10: a composition of a real Jetson delta with a self-contained import channel, the shadow report against the live public feed, and an `avocado install` from the overlay. Not run:

- a `noarch` package supplied by an overlay;
- the sysroot's arch variable read directly (multi-arch acceptance is inferred from the transaction);
- dnf5;
- the SDK stage taking a package from the overlay (the overlay held no `nativesdk` package).

## Deferred

- Using a mirror as the lowest-priority source, so one overlay covers local work and an offline copy of the public feed.
- Snapshots of an overlay. An overlay is replaced whole and keeps no history.
- A front server that serves an overlay and the public feed under one URL, so a client needs no `path:` repository.
