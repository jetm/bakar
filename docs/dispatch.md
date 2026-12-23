# Which bakar a host runs

A command that needs bakar on another host runs a copy of the bakar you started here. bakar packs its own running files, installs them on the host the first time and uses that copy from then on. It works the same for a PyPI install and for a checkout. You do not need to install or update bakar on the host first.

## Which commands use a copy

| Commands | What runs on the host |
|----------|-----------------------|
| `build --on` | The build, from the copy |
| `getvar`, `dump`, `inspect`, `graph`, `diffsigs`, `show`, `layers inspect`, `layers status` and `bitbake --task listtasks`, all with `--on` | The query, from the copy |
| `status`, `wait`, `log`, `ps`, `triage`, `report` and `insights`, all with `--on` | The query about a run, from the copy |
| `feed refresh --from HOST --run RUN_ID` | The step that describes the finished build, from the copy |
| `bakar init`, remote-dispatch feature | Nothing is installed; it checks whether a copy is there and starts, or can be installed |
| `sync`, `drift` and `stop`, all with `--on` | No bakar at all, so they install nothing and need none of the tools below |

## What the host needs

ssh must reach the host without a password prompt. To install a copy, the host also needs:

- `uv`, `flock` and `base64` on the PATH of a non-login shell. `ssh HOST "bash -c 'command -v uv flock base64'"` prints what such a shell finds.
- The Python minor version your local bakar runs on, already installed there where `uv` finds it. The install never downloads a Python. `uv python install <minor>` on the host adds it, for example `uv python install 3.14`.
- Access to PyPI, or a `uv` cache that already holds the dependencies, when a copy is first installed.

A build or a query that parses recipes also needs the host's own `kas`. bakar does not install it.

A host that lacks one of the first two points is not an error by itself: see [When no copy is possible](#when-no-copy-is-possible).

## The copy

Each copy has a directory of its own, `${XDG_DATA_HOME:-~/.local/share}/bakar/dispatch/<key>` on the host. The host's own bakar stays as it is, so `ssh HOST bakar --version` prints the same before and after. A copy also does not migrate the host's `config.toml`: it reads an older layout without rewriting the file. A command that saves a setting, such as PSI autocalibration during a build, still writes it.

The key covers three things:

- the content of your bakar's package files, so a local edit gives a new copy even when the version number stays the same;
- the Python minor version;
- the version of every runtime dependency installed here.

When one of them changes, the next command installs another copy beside the old one. A complete copy is reused and never changed. Before a copy counts as complete, its own Python checks the content hash, the Python minor version and the version of every dependency. A copy whose Python or `bin/bakar` can no longer be started is installed again by the next command.

Nothing asks for confirmation, and no setting turns this on or off. The command prints one line while it installs:

```text
installing bakar 0.46.0 (b3d38556d59f) on buildhost
```

An install has 600 seconds. A second install of the same copy waits up to 540 seconds for the first.

A dispatch never deletes a copy. Use [`bakar dispatch prune`](#bakar-dispatch-prune) for that.

## The `bakar:` line of the plan

`bakar build --on HOST` prints a plan before it writes to the host. Its `bakar:` line says what will run there:

| Line | Meaning |
|------|---------|
| `bakar: bakar 0.46.0 (b3d38556d59f) in <dir>` | The copy is there |
| `bakar: bakar 0.46.0 (b3d38556d59f), to be installed in <dir>; the host's own bakar stays unchanged` | The copy will be installed after the plan |
| `bakar: the host's own bakar, because <reason>` | No copy is possible, and the host's own bakar was accepted |

With `--dry-run`, which works for meta-avocado kas files and layer entries, the plan is the end: nothing is installed.

The other commands print no plan. `feed refresh --from` prints a `bakar:` line when the host's own bakar runs. When an install fails and the host's own bakar takes over, every command prints a `bakar:` line that says so and why.

## When no copy is possible

The usual reasons are a host that lacks `uv`, `flock`, `base64` or the Python minor version, and an install that failed. bakar then checks the host's own bakar, the one a non-login shell finds. The result depends on the command:

| Host's own bakar | `build --on`, `feed refresh --from` | Read-only query with `--on` | `bakar init` |
|------------------|-------------------------------------|-----------------------------|--------------|
| Same version and content hash | runs it | runs it | accepts the host |
| Same version, other content hash | refuses; `--yes` runs it | warns and runs it | refuses the host |
| Other version | refuses; `--yes` runs it | refuses | refuses the host |
| Missing | refuses | refuses | refuses the host |

A refusal gives the reason no copy could be used, for example `buildhost has no uv`. `bakar init` changes nothing on the host, so it accepts one that can be given a copy even if a later install fails there. A copy that is already there is asked for a setting, and one that cannot start leaves the requirement unmet.

**`--yes` runs a different bakar.** It does not force the copy. It accepts the host's own bakar with its other code, so the result may not match a local build. Adding what the host lacks is the better fix. A script or an agent should leave `--yes` to the user.

`--yes` does not cover everything. For a meta-avocado kas file or a layer entry, the host's own bakar must also know release-workspace or layer dispatch. An older one would move the shared clones of the workspace off their pins, so it is refused even with `--yes`.

A host that does not answer over ssh is always refused. The host's own bakar is not tried.

## Limits

- **A dependency from a fork or a local path.** The host installs every dependency from its package index by name and version. If you run a patched dependency here, the host gets the published package of that version, and the check does not see the difference. If that version is not published, the install fails.
- **The host's `kas`.** It can be another version than yours, and bakar does not report it.
- **The host's own bakar.** When it runs, only bakar's version and content hash were compared. Its dependencies can have other versions without a warning.
- **A host with `uv` but no network.** Without the dependencies in its `uv` cache, each command tries the install again, fails and falls back. Set `UV_OFFLINE=1` in the environment of the host's non-login shell to make `uv` give up at once.

## bakar dispatch prune

```text
bakar dispatch prune HOST [--yes]
```

Lists the copies on `HOST`. With `--yes`, it also removes the unused ones. Without `--yes` it changes nothing.

| Flag | Short | Description |
|------|-------|-------------|
| `--yes` | `-y` | Remove the unused copies; without it they are only listed |

```bash
# See what is there
bakar dispatch prune buildhost

# Remove the unused copies
bakar dispatch prune buildhost --yes
```

Each row gives the key, the bakar it holds, when it was installed, its size and a verdict. A copy whose install did not finish shows `incomplete` instead of the bakar and the date.

| Verdict | Meaning |
|---------|---------|
| `kept, current` | The copy the bakar you run now would use |
| `kept, in use` | A command runs from it, or an install or another prune holds it |
| `would be removed` | Unused; `--yes` removes it |
| `removed` | Removed by this run |
| `could not be removed` | The removal failed |
| `left alone, not a copy` | Something bakar did not create; it is never touched |

A build, detached or not, and every query hold their copy while they run, so a prune cannot take it away from them. "Current" refers to your bakar only. If a colleague dispatches to the same host account from another machine, their idle copy counts as unused, and their next command installs it again.

A command that starts just as its copy is removed stops before bakar starts and tells you to run it again.

### Exit status

| Status | Meaning |
|--------|---------|
| 0 | The copies were listed, or every unused copy was removed |
| 1 | At least one copy could not be removed |
| 2 | `HOST` was refused or not reached, or its answer is incomplete |

With `--yes`, status 2 can come after some copies were already removed; the message says so.

## See also

- [build.md](build.md) - building on a host with `--on`
- [remote-queries.md](remote-queries.md) - which commands take `--on`
- [feed.md](feed.md) - publishing the packages of a remote build
- [features/remote-dispatch.md](features/remote-dispatch.md) - setting up remote dispatch with `bakar init`
