# `release-changelog`: the input-format requirement now names the YAML lockfile kas writes, the JSON forms, and the lockfile names read from a git ref

**Delivered by:** fix-clean-and-lockfile
**Modules touched:** other, tests

## Delivery Note

- **Invocation:** `bakar clean my-project.yml --all`, then `bakar lock my-project.yml` followed by `bakar drift my-project.yml` and `bakar changelog old.lock.yml my-project.lock.yml`, in a scratch BYO workspace.
- **Precondition:** bakar from this change installed (`uv tool install --reinstall .`), and a BYO workspace with a kas YAML, a host kas, and a local git clone under `layers/<name>`.
- **Success signal:** `clean --all` keeps `my-project.yml` and prints a "kept" line; drift and changelog read the `my-project.lock.yml` that kas wrote and exit 0 or 1 by pin distance, never 2 for a valid lockfile.
- **Silent failure:** a lockfile under any other name or location (a legacy `kas-project.lock.yml`, or a meta-avocado wrapper) is still not found, and drift still compares against each clone's HEAD without saying so.
