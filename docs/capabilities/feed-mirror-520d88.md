# `feed-mirror`: bounded downloads without a declared size, retried garbled responses, restricted repository names

**Delivered by:** improve-reliability-tests-and-structure
**Modules touched:** other, tests

## Delivery Note

Invocation: `bakar drift --workspace <workspace with a truncated manifest>`
Precondition: none
Success signal: non-zero exit and a message naming the manifest file and the parser error
Silent failure: a caller that catches the manifest error and returns an empty result reproduces the clean report
