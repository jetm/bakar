# `feed-project-check`: comparing what an avocado project asks for with what a feed channel provides, what the comparison leaves out, and its exit status

**Delivered by:** feed-gaps
**Modules touched:** other, tests

## Delivery Note

Invocation: bakar feed sync meta-avocado/kas/machine/jetson-agx-thor.yml --release 2026 --channel rtlocal
Precondition: a finished build with avocado-repo.map, createrepo_c, a meta-avocado checkout, and the new bakar on every host that writes the feed
Success signal: the sync exits 0, the channel and its snapshot hold the -ext repository, targets.json lists the machine, and the stage holds nothing for the channel
Silent failure: a host on an older bakar syncing with an empty stage publishes sdk/all with only its own build's packages and reports success
