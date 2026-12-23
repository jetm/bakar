# `doctor-environment-checks`: Qualcomm directories, ceiling check across users

**Delivered by:** doctor-sync-and-machine-followups
**Modules touched:** other, tests

## Delivery Note

Invocation: bakar build my.yml --dry-run
Precondition: a hashserv setting that holds a password
Success signal: the preview shows *** and the workspace is unchanged
Silent failure: a password form the masking rule does not know is still shown
