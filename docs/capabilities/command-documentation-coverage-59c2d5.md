# `command-documentation-coverage`: argument descriptions render and help carries no reStructuredText markup

**Delivered by:** harden-help-and-tests
**Modules touched:** other, tests

## Delivery Note

Invocation: bakar getvar --help; bakar build --help; bakar clean-cache --dry-run in a scratch BYO workspace; bakar build my-project.yml --dry-run
Precondition: bakar from this change installed on the workstation (uv tool install --reinstall .); harden-run-outcomes landed first (it declares click below 8.5 and fixes the top-level error handler); HOME pointed at a scratch directory
Success signal: the argument description of getvar shows in its help; no help screen shows double backticks or emphasis markers; messages and banners show their bracketed tokens; the help census test and the rendered-screen diff differ only where intended
Silent failure: a docstring outside the command and callback functions that still holds double backticks is not rendered and not rewritten; a new help string with a bracketed token added later is caught only when the guard test runs
