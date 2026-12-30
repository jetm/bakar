# `settings-command`: the refusal requirement states that the one-time config migration is separate from the refused write

**Delivered by:** fix-stop-keys-and-reset-gaps
**Modules touched:** other, tests

## Delivery Note

Invocation: bakar build --on HOST
Precondition: a workspace that the mirror or layer snapshot dispatch serves, and ssh access to HOST
Success signal: a staged or changed key makes it exit non-zero naming the file; an unlocked git-crypt repository makes it exit 2 naming it; otherwise the build runs
Silent failure: a key that was unstaged, stashed or kept only in reflog history is still in the mirrored git objects and nothing is printed; a host that received a git-crypt key before this change keeps it, so delete it there and rotate it if the host is not trusted
