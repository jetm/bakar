# `clean-cache-full-reset`: an unknown node list, a second local check, the node question and the program rule

**Delivered by:** clean-preflight-and-credential-followups
**Modules touched:** other, tests

## Delivery Note

Invocation: bakar build my.yml --clean
Precondition: a workspace whose DL_DIR lies inside its build directory
Success signal: exit status 2 and the build directory unchanged
Silent failure: a password form the masking rule does not know is still written
