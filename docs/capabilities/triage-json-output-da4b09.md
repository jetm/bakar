# `triage-json-output`: each line of `recipe_log_tail` stays within 200 characters but keeps the start and the end of a longer line, only lines whose shortened forms are equal collapse, and up to 10 earlier error-looking lines are kept ahead of the last lines

**Delivered by:** triage-tail-and-wait-bound
**Modules touched:** other, tests

## Delivery Note

Invocation: bakar triage 20261210-163116-2076095 --on pc2 --json
Precondition: the same bakar version (content hash) on this machine and on the host, ssh key access to the host, and the run's task log still on the host
Success signal: exit 0 and a JSON document whose `recipe_log_tail` has at most 60 entries of at most 200 characters, with a shortened entry written as its first 97 characters, " ... ", then its last 98, and with the linker's `Relocations in generic ELF (EM: 62)` and `error adding symbols: file in wrong format` entries present
Silent failure: a build host on an older bakar returns entries cut to their first 200 characters with no error text and no warning, and the text form of triage still prints full lines because only the JSON entries are shortened
