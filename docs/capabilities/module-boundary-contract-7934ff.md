# `module-boundary-contract`: the listed deferred-import cycles are gone and a move changes no code

**Delivered by:** split-modules-and-complexity
**Modules touched:** other, tests

## Delivery Note

Invocation: bakar --help
Precondition: none
Success signal: every command prints and exits as before the change
Silent failure: a test patch left on an old module lets a test run a real command while passing
