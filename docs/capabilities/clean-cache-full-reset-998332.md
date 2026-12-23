# `clean-cache-full-reset`: refusals for a download cache inside an emptied directory and for an unplaceable sstate setting

**Delivered by:** cache-feed-and-preview-followups
**Modules touched:** other, tests

## Delivery Note

Invocation: bakar clean-cache --full --yes
Precondition: DL_DIR set to a directory inside SSTATE_DIR
Success signal: exit status 2 and every file still there
Silent failure: a download cache reached through a bind mount is not recognised as inside and is emptied
