# `remote-inspection-queries`: the kas argument of the delivered inspection commands may be a colon-joined stack or a `-f FILE.yml` value, and a refusal names the command the user typed

**Delivered by:** bakar-on-queries-stacks
**Modules touched:** other, tests

## Delivery Note

Invocation: bakar show kas/machine/qemuarm64.yml:kas/scratch-overlay.yml --json --on pc2
Precondition: the same bakar base version on both machines (installed with `fleet repos update`), ssh key access to the host, `[workspaces]` routing configured locally as for `bakar build --on`, a meta-avocado machine kas file whose overlays exist locally (an overlay may be untracked), and for `diffsigs` sigdata left by an earlier build of the same checkout on the host
Success signal: exit 0 with the host's JSON document on stdout (its `overlays` list names the overlay) and its diagnostics on stderr, the host's delivered worktree still clean, no run directory created in the build directory, and one stderr line naming any untracked kas file the snapshot held back
Silent failure: an untracked kas file that the stack does not include is held back and the answer is computed without it (one stderr line names it), and the text reports of inspect, diffsigs, layers and show arrive on stderr, so a redirect of stdout alone captures nothing unless `--json` was given
