# `feed-import`: importing a directory of externally built RPMs into a private channel of the local feed, covering source validation, pooled rendering, ownership, provenance, locking and reporting

**Delivered by:** bakar-feed-import-private
**Modules touched:** other, tests

## Delivery Note

Invocation: `bakar feed import <rpm directory> --release 2026 --channel private --repo target/jetson-agx-thor-ext --scripts <meta-avocado>/scripts -w <workspace>`
Precondition: createrepo_c on PATH, a meta-avocado scripts directory given by kas YAML or --scripts, a feed root that is not mirrored or reachable outside the user's local network
Success signal: exit 0; the command prints imported, newly pooled and stale counts; `<feed>/2026/private/target/jetson-agx-thor-ext/` holds repodata and `.bakar-import.json`, and the RPMs sit in `<feed>/2026/private/_pkgs/<aa>/<sha>.rpm`
Silent failure: a feed root served beyond the local network exposes the imported RPMs with no warning from bakar; stale repodata files and orphan pool RPMs from a smaller re-import stay on disk until bakar feed gc runs

## Layouts

`bakar feed import` takes `--layout pooled|self-contained`. Any other value is refused naming both, before the feed root is created.

| Layout | Where the RPMs live | Package locations in the metadata | Use |
|--------|---------------------|-----------------------------------|-----|
| `pooled` (default) | `<channel>/_pkgs/<aa>/<sha>.rpm`, shared with the rest of the channel | `../../_pkgs/...` | Serving the channel over HTTP |
| `self-contained` | Inside the repository directory, next to `repodata` | A bare file name | A repository an avocado config can name as a `path:` repository, and a source for `bakar feed compose` |

A self-contained import links each RPM from the validated staging copy, and copies it when linking fails. It never creates, changes or removes anything under the channel's `_pkgs` pool. Source validation, the ownership guard, the marker and the rule that only listed RPMs are staged apply to both layouts.

The repository is built in a sibling directory and swapped in after `createrepo_c` succeeds, so a failed render leaves the previous package set and its RPMs in place. A repeated import replaces the package set: RPM files the new import does not list are removed after the new metadata is in place.

### The marker's `layout` key

`.bakar-import.json` records `layout` (`pooled` or `self-contained`) beside the kind, label, import time and each RPM's file name and sha256. A marker with no `layout` key, written before this option existed, reads as pooled.

- A pooled import into a self-contained repository is refused. The message names the repository and says to import with `--layout self-contained` or remove the repository directory first. Nothing is written.
- A self-contained import into a pooled repository converts it forward. The pool entries the repository used stay in `_pkgs`, and the result counts them as orphaned for `bakar feed gc`.

`bakar feed gc` treats a self-contained repository's RPM files as part of that repository, not as pool entries. A preview plans no pool removal for such a channel, `--confirm` keeps every RPM, and the reference audit reports no dangling location.
