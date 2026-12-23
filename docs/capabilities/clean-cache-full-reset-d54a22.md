# `clean-cache-full-reset`: requirements are added that unsafe directories are refused before any step and that the prompt lists every step

**Delivered by:** improve-iteration-5
**Modules touched:** other, tests

## Delivery Note

Invocation: bakar clean-cache --full / bakar build --detach / bakar report / bakar stop / bakar hashserv start / bakar doctor
Precondition: run `bakar hashserv stop` once on each host that shares its hash server, so the next start applies the new rights
Success signal: unsafe directories are refused with exit 2; a detached build uses the same cache directories as a foreground one; report and stop act on the right run; anonymous clients cannot remove hash entries
Silent failure: a hash server started before the upgrade, or a BitBake older than 2.8, still gives every client full rights; a fork clone in the wrong directory makes the fetch use the network with no error
