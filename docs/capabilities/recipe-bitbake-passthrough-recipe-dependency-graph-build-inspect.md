# `recipe-bitbake-passthrough`, `recipe-dependency-graph`, `build-inspection-surface`, `build-listing`, `module-boundary-contract`: one requirement heading in each is renamed to drop the word container. The requirement text already describes host execution, so no behavior changes

**Delivered by:** drop-container-config-fields
**Modules touched:** other, tests

## Delivery Note

Invocation: bakar build my-project.yml --dry-run, then bakar show --json, in a scratch BYO workspace
Precondition: bakar from this change installed (uv tool install --reinstall .) after remove-kas-container has landed; a BYO workspace with a kas YAML and a host kas on PATH
Success signal: the dry-run prints the same kas command line and show rows as before; the new run's events.jsonl step_start events have no host_mode key; kas_container_image is absent from the show output
Silent failure: a consumer that reads host_mode from events.jsonl, or a user who relied on BAKAR_SCCACHE_CONF or BAKAR_SCCACHE_DIR in the environment, silently gets nothing
