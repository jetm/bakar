# `remote-stop-selection`: which dispatched build `bakar stop --on HOST` stops, what it refuses, and what it prints when it cannot choose

**Delivered by:** stop-on-selects-one-build
**Modules touched:** other, tests

## Delivery Note

Invocation: bakar stop --on pc2 --run bakar-dispatch-20261224-140013-d99fbf
Precondition: ssh key access to the host and at least one build dispatched there with `bakar build --on <host>`
Success signal: exit 0, one line naming that unit as the build being stopped, and every other bakar-dispatch unit still active
Silent failure: a kas file outside a meta-avocado git checkout gets a skipped `layer-history` row, so a shallow clone reached another way is not reported
