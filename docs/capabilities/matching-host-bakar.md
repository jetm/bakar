# `matching-host-bakar`: which bakar a host runs for an `--on` command, how the copy is identified, installed, verified and held, and what each kind of command does when no copy is possible

**Delivered by:** dispatch-matching-bakar
**Modules touched:** other, tests

## Delivery Note

Invocation: bakar build kas/machine/raspberrypi5.yml --target python3-lgpio --on pc2
Precondition: ssh key access to the host; `uv`, `flock`, `base64` and `kas` on its non-login PATH; PyPI access or a warm uv cache there on first use; and a release workspace configured in `[workspaces]` on this machine
Success signal: the dispatch plan has a `bakar:` line naming the copy, the build runs with no mismatch refusal, the run-id comes with `bakar triage <run-id> --on pc2`, and `ssh pc2 bakar --version` prints what it printed before
Silent failure: the host's `kas` can differ from this machine's and nothing reports it; a dependency installed here from a fork or a local path comes from the index on the host under the same version number
