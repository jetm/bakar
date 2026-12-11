# host-only-execution: bakar launches kas on the host for every command; no flag, environment variable or config key selects another execution path, stale config keys warn once, and the user config migrates cleanly

**Delivered by:** remove-kas-container
**Modules touched:** other, tests

## Delivery Note

Invocation: bakar --container build --help (expect a usage error, exit 2); bakar build my-project.yml --dry-run in a workspace whose .bakar.toml still holds [build] container = true; BAKAR_CONTAINER=1 bakar build my-project.yml --dry-run
Precondition: bakar from this change installed on the workstation (uv tool install --reinstall .); a BYO workspace with a kas YAML and a host kas on PATH
Success signal: the container flags exit 2 with a usage error; the dry runs exit 0 and print a host kas command, with one warning naming the unknown key for the stale .bakar.toml; bakar doctor and bakar setup --dry-run show no docker items; the search in Verification finds nothing outside the listed exception
Silent failure: a stale BAKAR_CONTAINER=1 in the environment is no longer read and prints no error (a leftover workspace config key warns, the env var does not), so a script that assumed a container build now runs on the host; an older bakar on a build host rejects the forwarded flags for --on dispatch with a version mismatch rather than a clear removal message
