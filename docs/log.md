# bakar log

Tail a run's log file live (`tail -f` behavior). Shows the last 40 lines of existing content, then streams new writes. With `--no-follow` it prints the last lines and exits.

## Synopsis

```text
bakar log [KAS_YAML] [OPTIONS]
```

## Options

| Flag | Description |
|------|-------------|
| `--run` | Run ID (`YYYYMMDD-HHMMSS-PID`). Latest run if omitted |
| `--which` | Log file to follow: `kas`, `console`, or `events` (default: `kas`) |
| `--manifest`, `-f` | Manifest filename for BSP family dispatch |
| `--workspace`, `-w` | Workspace root override |
| `--lines` | Lines of history to print (default: 40). Before a follow starts, or the whole output with `--no-follow`. Must be at least 1, else exit 2. Long form only |
| `--follow/--no-follow` | Keep streaming new lines (default), or print the last `--lines` lines and exit 0 without waiting |
| `--on` | Read the log of a run on this host over ssh instead of locally. Refuses a positional kas YAML, `-w` and `-f` (exit 2) |

## Log files

| `--which` | File | Content |
|-----------|------|---------|
| `kas` | `kas.log` | stdout+stderr from kas-container (raw knotty output); falls back to `console.log` if build hasn't reached kas_build yet |
| `console` | `console.log` | Human-readable step progress lines and, under a `run_error` header, the error that ended the run. An unexpected exception is written as its full traceback; see [Run errors in the console log](#run-errors-in-the-console-log) |
| `events` | `events.jsonl` | Structured JSON events (step_start, step_ok, step_fail) |

## Examples

```bash
# Follow kas.log for the current build (most common - opened mid-build)
bakar log

# Follow console.log for high-level step progress
bakar log --which console

# Follow events.jsonl for structured output
bakar log --which events

# Follow log for a specific past run
bakar log --run 20260601-143022-48213

# Follow log for a BYO build
bakar log my-project.yml

# Follow events for a BYO build
bakar log my-project.yml --which events
```

## Reading the end of a log

`--no-follow` prints the last `--lines` lines to stdout and exits 0, so an agent or script can read the end of a log without a follower to stop. `showing <path>` goes to stderr.

```bash
# Last 50 lines of a run's kas.log, then exit
bakar log --run 20260601-143022-48213 --lines 50 --no-follow

# The same for a run on another host
bakar log --on pc3 --run 20260601-143022-48213 --lines 50 --no-follow
```

The read window starts small and grows up to 8 MiB until it holds the lines you asked for. When that limit cuts the output short, stderr says `bakar log: read limit reached, showing the last K lines`, with K the number of lines printed.

## Following a run on another host

`bakar log --on HOST` runs `bakar log` on the host over ssh and streams its stdout to your stdout. The `following <path>` line and any errors stay on stderr, so a pipe sees only log text.

- `--run` takes a run id or a detached unit name that the host registered. Without `--run` it follows the newest unit's latest run.
- `--which` is forwarded. A positional kas YAML, `-w` and `-f` each name a local path, so `--on` refuses them with exit 2 and starts no ssh.
- With `--on`, `--lines` is forwarded only when it differs from 40 and `--no-follow` only when given, so a plain follow still works against a host on an older bakar. The command runs from a copy of your local bakar on the host, so both flags work whatever the host has installed. Where no copy is possible, a host on an older bakar rejects them, and a different version is refused; see [dispatch.md](dispatch.md).
- Ctrl+C ends the stream and exits 0. An ssh transport failure exits 2 with the failure named on stderr.
- The ssh link is bounded by the keepalive options, so a dead link ends the stream.
- A follower stops within about 3 s once its reader is gone, whether the reader was local or the stream is read from the host: the local command ends its ssh child, and the host's follower sees its stdout close. The remaining limit is a network partition with no TCP close, which lasts until sshd's keepalive fires.

```bash
# Follow the newest registered run on pc3
bakar log --on pc3

# Follow a specific run's console log on pc3
bakar log --on pc3 --which console --run 20260601-143022-48213
```

## Run errors in the console log

When an exception ends a run with a non-zero exit code, bakar appends it to `console.log` under a `run_error` header.

- An unexpected exception, meaning one whose type neither bakar nor its CLI framework (click, typer) defines, is written as the full traceback. This applies when its message is empty too.
- An error that bakar, click or typer defines is written as one `Type: message` line, and only when it has a message.
- A deliberate exit or a Ctrl+C adds no error text.

The traceback goes to `console.log` only. The `run_error` record in `events.jsonl` carries the error type, the message and the exit code.

## Notes

- Press Ctrl+C to stop following.
- When `kas.log` does not exist yet (build is between steps), `bakar log` automatically falls back to `console.log` with a note.
- A run that ended on an uncaught exception before kas started has no `kas.log`, so the fallback shows that error at the end of the console log.
- `--which` accepts exactly `kas`, `console`, or `events`; any other value exits 2.
- Outside a workspace, `bakar log --run ID` finds a run that a detached or dispatched unit registered. A workspace, a positional kas YAML or `-w` always takes precedence over the registry.

## See also

- [triage.md](triage.md) - post-mortem using the same log files
- [report.md](report.md) - summary of a completed run
