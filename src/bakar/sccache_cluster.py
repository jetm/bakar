"""Pure sccache-dist cluster computation: server discovery, host-list parsing.

Extracted from ``commands/clean_cache.py`` (855 lines, 4.8x the median module
size). These helpers do the arithmetic and text-parsing side of the
``--full`` cold-reset: resolving which secondary build servers exist, parsing
``sccache --dist-status`` output, and building the shell command strings the
command layer runs over ssh/subprocess. They import no ``bakar.commands`` or
``bakar.fsremove`` symbol, so they sit in the foundation layer; the printing
(``console.print``) and prompting (``typer.confirm``/``typer.Exit``) wrappers
around them stay in ``commands/_cache_reset.py`` and
``commands/_cache_reset_cluster.py``, which is the layer allowed to reach those
effects.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

# ``sccache --dist-status`` routes through the local client daemon, which the
# first call auto-starts, so it is retried until the scheduler reports its
# ``servers``.
_DIST_STATUS_RETRIES = 3

# Exit statuses of a guarded ``_remote_reset_cmd`` that deleted nothing.
RESET_BUSY = 75
RESET_UNKNOWN = 76

# Emptied on every node by ``_reset_dist_server_cmd``: the toolchains, then the build tree.
SCCACHE_DIST_DIRS = (Path("/var/cache/sccache-dist/toolchains"), Path("/var/cache/sccache-dist/build"))

_BUILD_PROGRAMS = ("bitbake", "bitbake-worker", "bitbake-server")
_MARKER = "bakar-build:"

# Python options whose value is the next word, which is then not the script.
_PYTHON_VALUE_OPTIONS = ("-W", "-X", "--check-hash-based-pycs")

# The rule of ``is_build_process`` in bash, for a node that need not have bakar.
# No backslash and no single quote: fish reads both differently inside single quotes.
_SCAN = """n=0
running=
for d in "{proc}"/[0-9]*; do
  mapfile -d "" -t a 2>/dev/null <"$d/cmdline" || continue
  n=$((n + 1))
  p=${{a[0]##*/}}
  case $p in
    python*)
      p=
      skip=
      for s in "${{a[@]:1}}"; do
        if [ -n "$skip" ]; then
          skip=
          continue
        fi
        case $s in
          {value_options}) skip=1 ;;
          -*) ;;
          *)
            p=${{s##*/}}
            break
            ;;
        esac
      done
      ;;
  esac
  case $p in
    {programs})
      running="${{a[*]}}"
      break
      ;;
  esac
done
# Process 1 is readable by everyone, unless /proc hides the processes of other users.
[ -n "$running" ] || mapfile -d "" -t a 2>/dev/null <"{proc}/1/cmdline" || n=0
"""

_ANSWER = f"""if [ "$n" = 0 ]; then
  echo "{_MARKER} unknown"
elif [ -n "$running" ]; then
  echo "{_MARKER} running $running"
else
  echo "{_MARKER} idle"
fi
"""


# The link rule of ``commands/_cache_reset_guards.py`` and ``_cache_reset_wipe.py`` in
# bash, for the build directories in ``dirs``: ``has_conf`` is ``_has_bitbake_conf``,
# ``is_empty`` is ``_is_empty_dir`` and ``refused`` is ``_refused_wipe_target``. A
# bitbake-setup workspace is known by its two files alone here, which refuses more.
# Every link is judged before the first delete, as on the local host: a link may lead
# to another directory of the list. ``refused`` also keeps a target that is or holds one
# of ``caches``, as written or resolved on the node: the check on the local host sees
# only the links there. ``printf %q`` keeps control characters off the terminal.
_WIPE = """failed=0
place() {
  at=$1
  if [ -n "$1" ] && cd -P -- "$1" 2>/dev/null; then at=$PWD; fi
}
has_conf() {
  case ${2##*/} in
    build-*) ;;
    *)
      for m in .git .repo sources; do
        [ ! -e "$2/$m" ] || return 1
      done
      ;;
  esac
  [ ! -f "$2/conf/bblayers.conf" ] || return 0
  case "/${1##*/}/${2##*/}" in
    */build-*) [ -f "$2/build/conf/bblayers.conf" ] || return 1 ;;
    *) return 1 ;;
  esac
  case ${2##*/} in
    build-*) return 0 ;;
  esac
  for c in "$2"/*/ "$2"/.[!.]*/ "$2"/*/*/ "$2"/*/.[!.]*/ "$2"/.[!.]*/*/ "$2"/.[!.]*/.[!.]*/; do
    case $c in "$2"/build/*) continue ;; esac
    [ ! -e "$c.git" ] || return 1
  done
}
is_empty() {
  [ -d "$1" ] && names=$(ls -Aq -- "$1/" 2>/dev/null) && [ -z "$names" ]
}
refused() {
  case $1 in / | //)
    why="the filesystem root"
    return 0
    ;;
  esac
  why="a workspace root"
  [ ! -f "$1/.bakar.toml" ] || return 0
  for m in nxp ti qcom; do
    [ ! -d "$1/$m" ] || return 0
  done
  [ ! -f "$1/config/config-upstream.json" ] || [ ! -f "$1/build/init-build-env" ] || return 0
  why="the home directory or an ancestor of it"
  case "$home/" in "$1"/*) return 0 ;; esac
  why="a directory that holds a build directory or a link to one"
  for p in "${parents[@]}"; do
    case "$p/" in "$1"/*) return 0 ;; esac
  done
  for p in "${real[@]}"; do
    [ "$p" != "$1" ] || continue
    case "$p/" in "$1"/*) return 0 ;; esac
  done
  for p in "${caches[@]}"; do
    printf -v why "the sstate or download directory %q or holds it" "$p"
    case "$p/" in "$1"/*) return 0 ;; esac
    if ! at=$(readlink -mn -- "$p" && echo x); then
      printf -v why "refused because the sstate or download directory %q could not be resolved" "$p"
      return 0
    fi
    case "${at%x}/" in "$1"/*) return 0 ;; esac
  done
  return 1
}
wipe_link() {
  if [ "$3" = keep ]; then
    if is_empty "$1"; then return 0; fi
    printf "kept %q -> %q" "$1" "$(readlink -- "$1")"
    echo ": the target holds no BitBake configuration or is a source checkout"
    return 1
  fi
  [ -d "$2" ] || return 0
  if refused "$2"; then
    printf "refusing to empty %q -> %q" "$1" "$2"
    echo ": the target is $why"
    return 1
  fi
  find "$2" -mindepth 1 -delete
}
place "$HOME"
home=$at
real=()
parents=()
kinds=()
for d in "${dirs[@]}"; do
  place "${d%/*}/"
  parents+=("$at")
  place "$d"
  real+=("$at")
  if [ ! -L "$d" ]; then
    kinds+=(tree)
  elif has_conf "$d" "$at"; then
    kinds+=(empty)
  else
    kinds+=(keep)
  fi
done
cd /
for i in "${!dirs[@]}"; do
  if [ "${kinds[i]}" = tree ]; then
    rm -rf -- "${dirs[i]}" || failed=1
  else
    wipe_link "${dirs[i]}" "${real[i]}" "${kinds[i]}" || failed=1
  fi
done
"""


def _local_ips() -> set[str]:
    """Return this host's interface IPs via ``ip -o addr show`` (empty on failure).

    Column 4 of each ``ip -o addr`` row is ``<addr>/<prefix>``; the prefix is
    stripped so a server ``id`` can be matched against the bare address.
    """
    try:
        out = subprocess.run(
            ["ip", "-o", "addr", "show"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except FileNotFoundError, subprocess.TimeoutExpired:
        return set()
    ips: set[str] = set()
    for line in out.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 4:
            ips.add(parts[3].split("/", 1)[0])
    return ips


def _parse_dist_status_servers(status_json: str, local_ips: set[str]) -> list[str] | None:
    """Return the secondary server hosts named in a ``sccache --dist-status`` blob.

    Mirrors the bash python filter: reads ``SchedulerStatus[1].servers[].id``,
    strips the ``:port`` suffix, drops this host's own IPs, and dedupes while
    preserving order. A ``Disabled`` client has no cluster and returns [].
    Returns None when the blob holds no server list (malformed JSON,
    ``NotConnected``, any other shape), because a cluster may still be there.
    """
    try:
        status = json.loads(status_json)
    except ValueError, TypeError:
        return None
    if not isinstance(status, dict):
        return None
    if "Disabled" in status:
        return []
    sched = status.get("SchedulerStatus")
    if not isinstance(sched, list) or len(sched) < 2 or not isinstance(sched[1], dict):
        return None
    servers = sched[1].get("servers")
    if not isinstance(servers, list):
        return None
    hosts: list[str] = []
    seen: set[str] = set()
    for srv in servers:
        if not isinstance(srv, dict):
            continue
        # An IPv6 id is ``[addr]:port``; neither ssh nor the local address list takes the brackets.
        host = (srv.get("id") or "").rsplit(":", 1)[0].removeprefix("[").removesuffix("]")
        if host and host not in local_ips and host not in seen:
            seen.add(host)
            hosts.append(host)
    return hosts


def _resolve_secondaries() -> list[str] | None:
    """Resolve the secondary (non-local) sccache-dist build servers to reset.

    Precedence mirrors clean-all-cache.sh: an explicit ``SECONDARY_NODES`` env
    override (space-split) wins; otherwise the live server list reported by
    ``sccache --dist-status`` with this host's own IPs filtered out. ``--dist-status``
    routes through the local client daemon, which the first call auto-starts, so it
    is retried until the scheduler reports its ``servers``. Returns [] when there
    is no node to reset (no sccache, a ``Disabled`` client, or only this host) and
    None when the status gives no server list, so the nodes are unknown.
    """
    # A blank value is usually an unset shell variable, so "no node" takes a word.
    override = os.environ.get("SECONDARY_NODES", "").split()
    if override == ["none"]:
        return []
    if override:
        return override
    if shutil.which("sccache") is None:
        return []
    status_json = ""
    for attempt in range(_DIST_STATUS_RETRIES):
        try:
            out = subprocess.run(
                ["sccache", "--dist-status"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except FileNotFoundError:
            return []
        except subprocess.TimeoutExpired:
            # The call that starts the client daemon can be slow.
            continue
        status_json = out.stdout
        if '"servers"' in status_json:
            break
        if attempt < _DIST_STATUS_RETRIES - 1:
            time.sleep(1)
    return _parse_dist_status_servers(status_json, _local_ips())


def _sccache_client_cache_dirs() -> list[Path]:
    """Return the sccache client disk-cache dirs under ``~/.cache`` to wipe."""
    cache = Path.home() / ".cache"
    dirs = [cache / "sccache", cache / "sccache-dist-client"]
    dirs.extend(sorted(cache.glob("sccache-dist-client.stale.*")))
    return dirs


def _reset_dist_server_cmd() -> str:
    """Return the shell command that wipes and reinitialises the sccache-dist server.

    The build server does a NON-recursive ``mkdir`` of ``build/toolchains/<hash>``
    per job, so ``build/toolchains`` must exist or every distributed compile fails
    with "failed to prepare overlay dirs" (HTTP 500). Recreate that subdir
    explicitly and restart the service so its in-memory toolchain refs match the
    wiped disk.
    """
    toolchains, build = SCCACHE_DIST_DIRS
    return (
        f"sudo rm -rf {toolchains} {build} "
        f"&& sudo mkdir -p {toolchains} {build}/toolchains "
        "&& sudo systemctl restart sccache-server"
    )


def is_build_process(argv: Sequence[bytes]) -> bool:
    """Return whether *argv* runs the BitBake command, server or worker.

    The program decides, or the script when a Python interpreter runs one. A
    BitBake path in any other argument (an editor, git) does not count.
    ``_SCAN`` holds the same rule for a secondary node.
    """
    if not argv:
        return False
    program = argv[0].rsplit(b"/", 1)[-1]
    if program.startswith(b"python"):
        program = _python_script(argv[1:]).rsplit(b"/", 1)[-1]
    return program.decode(errors="replace") in _BUILD_PROGRAMS


def _python_script(args: Sequence[bytes]) -> bytes:
    """Return the first word of an interpreter's *args* that is no option or option value."""
    words = iter(args)
    for word in words:
        if word.decode(errors="replace") in _PYTHON_VALUE_OPTIONS:
            next(words, None)
        elif not word.startswith(b"-"):
            return word
    return b""


def _scan_script(proc: str) -> str:
    return _SCAN.format(
        proc=proc,
        programs=" | ".join(_BUILD_PROGRAMS),
        value_options=" | ".join(_PYTHON_VALUE_OPTIONS),
    )


def build_probe_script(proc: str = "/proc") -> str:
    """Return the bash script that answers whether a BitBake build runs on its host.

    It prints one marker line for :func:`parse_build_probe`. A scan that read no
    process (no *proc*, or a bash without ``mapfile -d``), or that found no build
    and cannot read process 1 (``hidepid``), answers ``unknown``.
    """
    return _scan_script(proc) + _ANSWER


def parse_build_probe(stdout: str) -> tuple[str, str]:
    """Return ``("running", command line)``, ``("idle", "")`` or ``("unknown", "")``.

    A command line can hold a newline followed by a marker, so any ``running``
    line wins and a second marker line of any kind rules out ``idle``.
    """
    markers = [line for line in stdout.split("\n") if line.startswith(_MARKER)]
    running = f"{_MARKER} running "
    for line in markers:
        if line.startswith(running):
            return "running", line.removeprefix(running)
    if markers == [f"{_MARKER} idle"]:
        return "idle", ""
    return "unknown", ""


def _quote_for_login_shell(text: str) -> str:
    """Quote *text* as one word that fish reads like a POSIX shell.

    Inside single quotes fish turns two backslashes into one, so a directory name
    holding them would name another directory. Between double quotes both agree.
    """
    return shlex.quote(text).replace("\\", "'\"\\\\\"'")


def _remote_reset_cmd(
    build_dirs: list[Path], reset_cmd: str, *, guarded: bool = False, caches: Sequence[Path] = ()
) -> str:
    """Build the ssh command run on a secondary: wipe its build dir(s), then reset.

    The secondary runs its own bitbake into a per-node (not shared) build dir, so a
    cold multi-node run must clear it too. The shared SSTATE_DIR is NOT re-wiped
    remotely - the local in-place empty already cooled the single NFS copy. Each
    build dir path is shell-quoted: an unquoted path containing spaces or shell
    metacharacters would otherwise break or reinterpret the remote command.
    A build dir that is a link there is kept: ``_WIPE`` empties its target when that
    is a build directory, and else reports it as a failure unless it is already empty.
    A target that is or holds one of *caches*, the absolute sstate and download
    directories in effect, is kept and reported too.

    With *guarded* the node first looks for a running build and deletes nothing
    when it finds one (exit ``RESET_BUSY``) or cannot tell (``RESET_UNKNOWN``).
    A failed wipe or server reset exits 1; the server reset runs in either case,
    in a subshell so that its own exit status cannot pass for the guard's.
    """
    guard = ""
    if guarded:
        guard = (
            _scan_script("/proc")
            + f'if [ "$n" = 0 ]; then exit {RESET_UNKNOWN}; fi\n'
            + f'if [ -n "$running" ]; then exit {RESET_BUSY}; fi\n'
        )
    dirs = " ".join(shlex.quote(str(b)) for b in build_dirs)
    kept = " ".join(shlex.quote(os.path.normpath(c)) for c in caches)
    script = f"{guard}dirs=({dirs})\ncaches=({kept})\n{_WIPE}(\n{reset_cmd}\n) || failed=1\nexit $failed\n"
    return f"bash -c {_quote_for_login_shell(script)}"
