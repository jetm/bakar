# `local-package-feed`: a channel keeps its packages from its own lists instead of from the stage, what a snapshot holds, what a sync creates and refuses, the write check on sleeping mounts, and serving one channel

**Delivered by:** feed-gaps
**Modules touched:** other, tests

## Delivery Note

Invocation: bakar feed sync meta-avocado/kas/machine/jetson-agx-thor.yml --release 2026 --channel rtlocal
Precondition: a finished build with avocado-repo.map, createrepo_c, a meta-avocado checkout, and the new bakar on every host that writes the feed
Success signal: the sync exits 0, the channel and its snapshot hold the -ext repository, targets.json lists the machine, and the stage holds nothing for the channel
Silent failure: a host on an older bakar syncing with an empty stage publishes sdk/all with only its own build's packages and reports success
