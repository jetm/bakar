# `run-status-and-wait`: a requirement is added that status, wait, report and triage agree on whether a run failed. The exit-code requirement itself is unchanged and is restored in the code

**Delivered by:** harden-run-outcomes
**Modules touched:** other, tests

## Delivery Note

Invocation: bakar shell -c 'exit 7' in a BYO workspace, then bakar status <run_id> --json and bakar wait <run_id>; bakar status '--bad[/x]'; bakar build --dry-run bad.yml where bad.yml holds date: 2026-02-30; bakar feed stop against a serve state recording pid -1
Precondition: bakar from this change installed on the workstation (uv tool install --reinstall .); a BYO workspace with a kas YAML and a host kas on PATH; HOME pointed at a scratch directory; for the feed case a scratch feed root; for the remote hint a build host on the same bakar version
Success signal: shell -c 'exit 7' exits 7, status reports failed with exit code 7 and wait exits 1; the markup and bad-date invocations exit 2 with a one-line error and no traceback; feed stop with a bad pid signals nothing; a hostile remote line cannot reach a printed command; no ssh argument list carries an unguarded host; bakar getvar --help shows its argument description
Silent failure: runs recorded before this change still read as succeeded because their run_end carries exit_code 0 and nothing rewrites old run directories; a build host on an older bakar keeps the old hint behaviour for --on runs until it is upgraded; the eleven inline ssh guards still print their own messages; the hashserv pid and port files are still written non-atomically; the other interpolating prints can still fail on text shaped like markup
