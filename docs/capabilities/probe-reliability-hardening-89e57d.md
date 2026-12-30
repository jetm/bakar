# `probe-reliability-hardening`: a requirement is added that the cluster check at build start blames only what it measured

**Delivered by:** improve-delivery-and-command-failures
**Modules touched:** other, tests

## Delivery Note

Invocation: `bakar build <kas> --on buildhost`
Precondition: a meta-avocado checkout with a staged, uncommitted file that matches the key-material patterns
Success signal: exit 1, a message that names the file, and no new ref on the build host
Silent failure: a key file whose name matches none of the patterns is still delivered
