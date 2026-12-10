# `repo-reuse-policy`: a repository that carries kas patches and would be run with `url: null` is a blocker, with its refusal text and its fix line

**Delivered by:** repo-reuse-refuse-patched-repos
**Modules touched:** other, tests

## Delivery Note

Invocation: bakar build kas/machine/qemux86-64.yml:kas/feature/cloud-aws.yml -t aws-greengrass-component-sdk --on pc2 --detach, where a kas file of the stack gives a repository with a url and a commit pin a non-empty `patches:` entry
Precondition: the reuse policy is in force (it is for a routed meta-avocado build and always for `--on`), the same bakar runs on both machines, ssh access to the host, and the host's shared clone of the patched repository is clean at its pin or an existing side checkout of its pin is reused
Success signal: exit 1 before kas runs, one refusal starting `1 repository blocks this build:` whose blocker line for the repository says `carries kas patches that the reuse policy would leave unapplied`, a fix line naming a recipe or bbappend in the layer, `BAKAR_REPO_POLICY=kas` for a local build and that a dispatched build always runs under the reuse policy, no `bakar sync` repair line for it, and the host's shared clone unchanged
Silent failure: a `patches:` entry on a repository without a url is still skipped by kas without a message, a patch on a repository whose clone is missing or that takes a new side checkout is applied once and a later build then refuses the patched checkout as not at its pin, and a patch that only an overlay adds passes the pre-dispatch check, which reads the entry file only, and is refused by the host's own build after the delivery
