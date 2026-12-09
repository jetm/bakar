# `feed-import`: importing a directory of externally built RPMs into a private channel of the local feed, covering source validation, pooled rendering, ownership, provenance, locking and reporting

**Delivered by:** bakar-feed-import-private
**Modules touched:** other, tests

## Delivery Note

Invocation: `bakar feed import <rpm directory> --release 2026 --channel private --repo target/jetson-agx-thor-ext --scripts <meta-avocado>/scripts -w <workspace>`
Precondition: createrepo_c on PATH, a meta-avocado scripts directory given by kas YAML or --scripts, a feed root that is not mirrored or reachable outside the user's local network
Success signal: exit 0; the command prints imported, newly pooled and stale counts; `<feed>/2026/private/target/jetson-agx-thor-ext/` holds repodata and `.bakar-import.json`, and the RPMs sit in `<feed>/2026/private/_pkgs/<aa>/<sha>.rpm`
Silent failure: a feed root served beyond the local network exposes the imported RPMs with no warning from bakar; stale repodata files and orphan pool RPMs from a smaller re-import stay on disk until bakar feed gc runs
