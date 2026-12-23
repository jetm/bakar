# Local feed gaps

Gaps in `bakar feed` and remote dispatch, seen on 2026-12-23 while publishing a
`jetson-agx-thor` multiconfig build from a build host to a new channel and
installing an avocado project from it. Each entry says what happened, what
worked around it, and what bakar could do.

## The `-ext` repository is listed but never created

`bakar feed sync` of a fresh channel writes `target/<machine>-ext` into
`targets.json` but creates no repository there. `avocado install` asks for it.

- `bakar feed import` cannot fill the hole: it refuses a channel that `sync`
  wrote.
- Workaround: create an empty repository by hand with `createrepo_c`.

Possible change: `sync` writes an empty `-ext` repository when it lists one and
none exists.

## A snapshot has no `-ext` metadata

The hand-made repository exists at the channel head only. A project lock pins a
snapshot, and `snapshots/<id>/target/<machine>-ext/repodata/repomd.xml` returns
404. dnf prints the error for each transaction and carries on. The published
`edge` snapshots behave the same way.

Possible change: the snapshot includes every repository that `targets.json`
lists, empty ones too.

## `feed doctor` fails while the stage mount is asleep

The stage root is its own automount. `bakar feed doctor` reported "stage root is
not writable" until the directory was listed once, and passed afterwards with no
setting changed.

Possible change: list the feed root and the stage root before the writable
check.

## The stage directory is never pruned

`bakar feed gc` prunes the feed and not the stage directory, which held 21.5 GiB
after one sync.

Possible change: `gc` prunes the stage, or `feed status` reports its size.

## `feed serve` serves every channel

The server exposes the whole feed root, private channels included. A tunnel that
must show one channel needs its own web server over a directory that links only
that channel.

Possible change: `feed serve --release <r> --channel <c>` serves one channel.

## Nothing checks a project against a channel

A build from the machine file alone is minimal, so five packages that a project
asks for were not in the channel. `avocado install` stopped at the first failing
transaction, after a three hour build. This is not a bakar fault, but bakar holds
both sides of the comparison.

Possible change: a command that reads an avocado project and reports every
package it asks for that the channel cannot provide.

## Remote dispatch stops on a bakar version mismatch

`bakar build --on <host>` refused twice in one day because the local and remote
bakar content hashes differed. The message asks for a manual `git pull` and
reinstall on the host, and unpushed local commits cannot reach the host that
way.

Possible change: a command that sends the local bakar revision to the host and
reinstalls it there.
