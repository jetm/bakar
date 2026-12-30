"""The names a package feed uses on disk, each spelled once.

Clients and earlier feeds rely on these values, so changing one is a feed format
change. This module imports nothing from bakar, so every feed module can read it.

A channel is ``<feed root>/<release>/<channel>`` and holds::

    targets.json
    _pkgs/<aa>/<sha>.rpm
    sdk/all/repodata/repomd.xml
    sdk/<machine>/repodata/repomd.xml
    target/<machine>/repodata/repomd.xml
    target/<machine>/snapshots-latest.json
    target/<machine>-ext/repodata/repomd.xml
    snapshots/<id>/<the sdk and target repositories again>
    snapshots/<id>/sbom/
"""

from __future__ import annotations

# The content pool every repository of a channel shares.
POOL_DIR = "_pkgs"

# Immutable snapshots live under this prefix inside the channel root. The
# renderer needs no knowledge of it: a snapshot subpath is simply deeper, and
# the pool reference it derives from subpath depth still lands on the channel
# root's single `_pkgs`.
SNAPSHOTS_DIR = "snapshots"

# The image inventories inside a snapshot.
SBOM_DIR = "sbom"

# Where per-machine repositories live inside a channel, and therefore where the
# per-machine snapshot pointer goes. Matches avocado-cli's `machine_short`
# convention: the leading `avocado-` is already stripped by the repo map, so
# `target/qemux86-64` rather than `target/avocado-qemux86-64`.
TARGET_DIR = "target"

# Extension repositories belong TO a machine and are not machines themselves.
# Reading `target/<machine>-ext` as a target would advertise it and then emit
# `target/<machine>-ext-ext` in its canonical list.
EXT_SUFFIX = "-ext"

SDK_DIR = "sdk"
# The release-global toolchain repository, shared by every machine.
SDK_ALL_REPO = f"{SDK_DIR}/all"

# The machines a channel publishes and the repositories of each.
TARGETS_INDEX = "targets.json"

# What avocado-cli reads to auto-pin a runtime. Its schema is two fields, `id`
# and an optional `created`; matched against the live production body rather
# than invented here.
LATEST_POINTER = "snapshots-latest.json"

# A repository's metadata directory and the files that name everything in it.
REPODATA_DIR = "repodata"
REPOMD = "repomd.xml"
REPOMD_SIGNATURE = f"{REPOMD}.asc"
REPOMD_KEY = f"{REPOMD}.key"

# Ownership markers beside ``repodata/``: `feed mirror`, `feed import` and
# `feed compose` each recognise the repositories they wrote by their own.
MIRROR_MARKER = ".bakar-mirror.json"
IMPORT_MARKER = ".bakar-import.json"
COMPOSE_MARKER = ".bakar-compose.json"

# Prefix of the first path segment a repository is rendered under before a sync
# publishes it.
SIDE_PREFIX = ".next-"

# Siblings of a channel directory during a refresh: the served tree set aside for
# the new one, a tree on its way out, and the empty file that marks a previous
# tree a failed swap could not put back.
ASIDE_PREFIX = ".bakar-aside-"
DISCARD_PREFIX = ".bakar-discard-"
KEEP_PREFIX = ".bakar-keep-"

# The delta feed is a sibling of the feed root, named after it.
DELTA_SUFFIX = "-delta"
DELTA_RECORD = "delta.json"
RECIPE_MAP = "recipe-map.json"

# Writers of one feed root exclude each other on a file inside it; refreshes of
# one feed root on a sibling, because a refresh never writes into that root.
FEED_LOCK = ".bakar-feed.lock"
DELTA_LOCK_SUFFIX = f"{DELTA_SUFFIX}.lock"

# What `feed serve` records under the root it serves.
STATE_DIR = ".bakar"
SERVE_STATE = "serve.json"
