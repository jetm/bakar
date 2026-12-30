# bakar mirror

Seed a BitBake premirror tarball from an upstream git URL, entirely host-side.

Clones the repository bare-and-mirrored into a temporary directory, reads the last committer date, and packs a byte-stable `git2_*.tar.gz` tarball. No kas-container is involved and no manifest or kas YAML argument is needed.

## Synopsis

```text
bakar mirror GIT_URL [OPTIONS]
```

## Options

| Flag | Short | Description |
|------|-------|-------------|
| `--output-dir` | `-o` | Directory to write the tarball to |

## Examples

```bash
# Seed a tarball for meta-openembedded into the current dir or configured DL_DIR
bakar mirror https://github.com/openembedded/meta-openembedded.git

# Write the tarball to a specific directory
bakar mirror https://github.com/openembedded/meta-openembedded.git -o /tmp/dl
```

## Tarball naming

The output filename is the one BitBake looks up for the same repository: `git2_<host><path>.tar.gz`.

- The scheme (`https://`), the user and password, and anything from a `;` or `?` on are dropped.
- The host is in lower case, and the `:` before a port becomes `.`.
- In the path, percent-encoding is decoded, `/` and `*` become `.`, and a space or a parenthesis becomes `_`.
- One leading `.` is removed, so `file:///srv/repo.git` gives `git2_srv.repo.git.tar.gz`.

`git@host:path` gives the same name as `ssh://git@host/path`, because a recipe writes that repository as `git://host/path;protocol=ssh`.

For example, `https://github.com/openembedded/meta-openembedded.git` produces:

```text
git2_github.com.openembedded.meta-openembedded.git.tar.gz
```

## Output directory precedence

The destination directory is resolved highest to lowest:

1. `--output-dir` / `-o` when supplied.
2. The configured `DL_DIR` (`build.dl_dir` in `~/.config/bakar/config.toml`), but only when set to a non-empty value and the command runs inside a workspace.
3. The current directory.

`DL_DIR` is frequently unset, so when it is `None` or empty the command falls through to the current directory.

## Byte-stability

The tarball is created with `tar --owner oe:0 --group oe:0 --mtime <committer-date>`, where the committer date comes from `git log --all -1 --format=%cD` in the bare clone. Pinning `--mtime` to the last committer date and forcing `oe:0` ownership makes the tarball byte-stable across re-runs of the same revision - a fresh `bakar mirror` of an unchanged upstream produces an identical file. The `oe:0` ownership matches what BitBake expects when unpacking a `git2_*` premirror tarball.

## Notes

- Requires `git` and `tar` on `PATH`.
- The tarball gets its `git2_*.tar.gz` name only when it is complete. `tar` writes to a hidden `.tmp` file in the output directory, so a failed or interrupted run leaves an earlier tarball unchanged.
- The temporary bare clone and the `.tmp` file are removed at the end, including on failure, Ctrl-C, `SIGTERM` and `SIGHUP`. `SIGKILL` leaves them behind.
- A user and password in the URL are used for the clone only. They are not in the file name, the packed git configuration or the output. They are visible in the process list while `git clone` runs; a git credential helper or `~/.netrc` avoids that.
- When the tarball's name in the output directory is a symbolic link, the command exits 1 and names the link's target instead of replacing the link.
- A name longer than 255 bytes is reported before the clone starts, with exit 1.

## See also

- [prefetch.md](prefetch.md) - pre-fetch recipe sources into `DL_DIR`
- [settings.md](settings.md) - configure `build.dl_dir`
