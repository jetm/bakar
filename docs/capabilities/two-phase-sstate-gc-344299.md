# `two-phase-sstate-gc`: requirements are added for the native sstate seed and for an empty ccache option, and the daemon state requirement gets the scenarios it lacks

**Delivered by:** clean-and-stop-safety-followups
**Modules touched:** other, tests

## Delivery Note

Invocation: bakar build my.yml --clean --sbom
Precondition: a kas file whose layer checkout has no SBOM publication filter, and an existing build directory
Success signal: exit status 2, a message naming the missing filter, and every file of the build directory still there
Silent failure: when the secondary nodes cannot be listed, clean-cache --full still empties the shared sstate under a build on one of them, and only the exit status 1 says a node was not asked
