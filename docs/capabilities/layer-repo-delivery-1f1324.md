# `layer-repo-delivery`: edited tracked keys, the submodule warning, the size cap and the key advice

**Delivered by:** fix-follow-ups-and-restructure
**Modules touched:** other, tests

## Delivery Note

Invocation: `bakar build <kas> --on HOST`, `bakar stop`, `bakar clean-cache --full --dry-run`, `bakar drift` and `bakar feed --help`
Precondition: `improve-delivery-and-command-failures` and `split-modules-and-complexity` are merged; the devtool worktree holds the architecture document
Success signal: a changed or untracked key file is refused before any remote write; a repeated stop signals only identity-matched survivors; a cold reset never removes a tree it says it keeps; every feed command behaves as before; no function above complexity 20
Silent failure: a key file whose name matches no pattern is still delivered; a test patch left on an old module name fakes nothing; a refactor moves a delete ahead of its refusal gate
