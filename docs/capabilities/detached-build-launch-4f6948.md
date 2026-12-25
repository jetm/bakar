# `detached-build-launch`: stopping the unit of a detached or dispatched build ends the build, and a unit that ends by itself does not

**Delivered by:** stop-ends-the-whole-build
**Modules touched:** other, tests

## Delivery Note

Invocation: bakar stop --on pc3 --run bakar-dispatch-20261224-140203-a1b2c3 --force
Precondition: the build was dispatched by a bakar with this change, on a host with a systemd user manager
Success signal: exit 0, no bakar-build scope left for that build on the host, and bitbake.lock not held
Silent failure: a build dispatched by an older bakar has no link to its unit, so stop exits 0 while it keeps running
