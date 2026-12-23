"""Host-free builders for the bash that finds, installs and runs a copy of bakar on another host.

A copy is the directory ``<root>/<key>``: ``tools/`` and ``bin/`` (uv's tool and
launcher directories), ``pins.txt``, the wheel and, written last, the marker
``bakar-copy.json``. It is ready when the marker is a file and its Python and
launcher can be started, so a copy whose interpreter a system upgrade took away
is not ready.

Its lock file lies beside it. A command that runs from the copy holds the lock
shared; an install, and whatever takes a copy away, holds it exclusively. Nothing
in this module deletes anything.
"""

from __future__ import annotations

import base64
import posixpath
import shlex
from dataclasses import dataclass
from typing import TYPE_CHECKING

from bakar import COPY_MARKER

if TYPE_CHECKING:
    from bakar.self_package import SelfPackage

# Where the copies live, as a shell expression that the host expands.
COPY_ROOT_EXPR = '"${XDG_DATA_HOME:-$HOME/.local/share}/bakar/dispatch"'

# 7, 8 and 9 belong to the pin sync, the delivery script and the build guard.
COPY_LOCK_FD = 6
# How long a command from a copy waits for its lock. A caller that captures such a command allows longer.
COPY_USE_LOCK_WAIT_SECONDS = 60

EXIT_COPY_GONE = 11
EXIT_NO_COPY_LOCK = 12
EXIT_COPY_BUSY = 13
EXIT_COPY_MISMATCH = 14

_PYTHON = "tools/bakar/bin/python"

# Run by the copy's own Python, which sees only what uv installed there.
_COMPARE_PY = """\
import importlib.metadata, re, sys
import bakar

identity, python, pins_file = sys.argv[1:]
with open(pins_file) as f:
    pins = dict(line.split("==", 1) for line in f.read().split())
wrong = []
if bakar.package_identity() != identity:
    wrong.append(f"content hash {bakar.package_identity()}, expected {identity}")
minor = "%d.%d" % sys.version_info[:2]
if minor != python:
    wrong.append(f"Python {minor}, expected {python}")
for dist in importlib.metadata.distributions():
    name = re.sub(r"[-_.]+", "-", dist.name).lower()
    if name != "bakar" and dist.version != pins.get(name):
        wrong.append(f"{name} {dist.version}, expected {pins.get(name, 'none')}")
if wrong:
    sys.exit("bakar: the installed copy differs: " + "; ".join(wrong))
"""


def copy_lock_path(copy_dir: str) -> str:
    """Return the lock file of the copy at ``copy_dir``: ``<root>/.<key>.lock``."""
    root, key = posixpath.split(copy_dir)
    return posixpath.join(root, f".{key}.lock")


def _is_ready(copy: str) -> str:
    """Return the shell condition that the copy at the shell word ``copy`` is ready."""
    # Without the launcher, PATH falls through to the host's own bakar.
    return f"[ -f {copy}/{COPY_MARKER} ] && [ -x {copy}/{_PYTHON} ] && [ -x {copy}/bin/bakar ]"


@dataclass(frozen=True, slots=True)
class HostBakar:
    """The bakar a host script runs: the copy at ``copy_dir``, or the host's own when that is None."""

    copy_dir: str | None = None

    @property
    def command(self) -> str:
        """``bakar``, or the absolute path of the copy's launcher, for a printed ssh command."""
        return "bakar" if self.copy_dir is None else f"{self.copy_dir}/bin/bakar"

    def path_lines(self) -> list[str]:
        """Return the lines that make ``bakar`` this one.

        Only the launcher directory is added: the environment's own program
        directory also holds a ``python3``, which would replace the host's.
        """
        if self.copy_dir is None:
            return []
        return [f'export PATH={shlex.quote(f"{self.copy_dir}/bin")}:"$PATH"']

    def lock_lines(self) -> list[str]:
        """Return the lines that hold the copy for as long as the shell, or what it ``exec``s, runs.

        They belong in the shell that becomes bakar. Each is a complete command,
        so they can be joined with ``"; "``. They set no variable, which bakar
        could inherit. A copy that is not ready ends the shell with
        :data:`EXIT_COPY_GONE`, a lock that cannot be had with
        :data:`EXIT_NO_COPY_LOCK`, each with one line on stderr.
        """
        if self.copy_dir is None:
            return []
        subject = f"bakar: the copy {self.copy_dir}"
        ready = (
            f"{{ {_is_ready(shlex.quote(self.copy_dir))}; }} || "
            f"{_end(f'{subject} is gone; run the command again', EXIT_COPY_GONE)}"
        )
        no_lock = _end(
            f"{subject} cannot be locked, an install or a prune may hold it; run the command again", EXIT_NO_COPY_LOCK
        )
        lock = shlex.quote(copy_lock_path(self.copy_dir))
        return [
            ready,
            # The messages of bash and flock are dropped: callers show the one line above.
            # Read-write: over NFSv4 a shared lock needs a descriptor open for reading.
            f"{{ exec {COPY_LOCK_FD}<>{lock}; }} 2>/dev/null || {no_lock}",
            # Bounded, because an install of the same copy holds the lock exclusively.
            f"flock -w {COPY_USE_LOCK_WAIT_SECONDS} -s {COPY_LOCK_FD} 2>/dev/null || {no_lock}",
            # The copy may have been taken away before the lock was held.
            ready,
        ]

    def script(self, command: str) -> str:
        """Return the ``bash -s`` script that runs the shell text ``command`` with this bakar."""
        return "\n".join([*self.path_lines(), *self.lock_lines(), command]) + "\n"


HOST_OWN = HostBakar()


def _end(message: str, status: int) -> str:
    return f"{{ printf '%s\\n' {shlex.quote(message)} >&2; exit {status}; }}"


def probe_script(key: str, python: str) -> str:
    """Return the script that reports whether copy ``key`` is there or can be installed.

    It changes nothing on the host. It prints ``BAKAR_COPY_ROOT=<root>``,
    ``BAKAR_COPY=ready`` or ``absent`` and, when absent, one ``BAKAR_MISSING=``
    line for each thing an install needs and the host lacks.
    """
    q = shlex.quote
    return f"""\
root={COPY_ROOT_EXPR}
copy="$root"/{q(key)}
printf 'BAKAR_COPY_ROOT=%s\\n' "$root"
if {_is_ready('"$copy"')}; then
    echo BAKAR_COPY=ready
    exit 0
fi
echo BAKAR_COPY=absent
for tool in uv flock base64; do
    command -v "$tool" >/dev/null 2>&1 || echo "BAKAR_MISSING=$tool"
done
if command -v uv >/dev/null 2>&1; then
    uv python find --no-cache --no-project --system --no-python-downloads {q(python)} </dev/null >/dev/null 2>&1 ||
        printf 'BAKAR_MISSING=python%s\\n' {q(python)}
fi
exit 0
"""


def install_script(copy_dir: str, package: SelfPackage, marker: str, *, lock_wait_seconds: int = 60) -> str:
    """Return the script that installs ``package`` at ``copy_dir`` and records ``marker`` once it is verified.

    A ready copy is left as it is. Exit statuses: 0 the copy is ready,
    :data:`EXIT_COPY_BUSY` the lock was not free within ``lock_wait_seconds``,
    :data:`EXIT_COPY_MISMATCH` what was installed is not ``package``; any other
    status is that of the step that failed, uv in most cases.
    """
    q = shlex.quote
    # For uv and Python: a process they leave behind must not keep the lock, and
    # reading stdin would swallow the rest of this script.
    detached = f"{COPY_LOCK_FD}>&- </dev/null"
    busy = f"bakar: the copy {copy_dir} is locked by another install or a prune; waited {lock_wait_seconds} s"
    return f"""\
set -euo pipefail
copy={q(copy_dir)}
marker="$copy/{COPY_MARKER}"
wheel="$copy"/{q(package.wheel_name)}
if {_is_ready('"$copy"')}; then exit 0; fi
mkdir -p -- {q(posixpath.dirname(copy_dir))}
exec {COPY_LOCK_FD}>>{q(copy_lock_path(copy_dir))}
flock -w {lock_wait_seconds} -x {COPY_LOCK_FD} || {_end(busy, EXIT_COPY_BUSY)}
if {_is_ready('"$copy"')}; then exit 0; fi
# Only now: a prune that held the lock may have taken the directory away.
mkdir -p -- "$copy"
# uv recreates a missing interpreter, which would make an old marker vouch for
# a copy nobody has verified.
if [ -e "$marker" ]; then mv -f -- "$marker" "$marker.old"; fi
printf '%s\\n' {q("\n".join(package.pins))} > "$copy/pins.txt"
base64 -d > "$wheel" <<'END_OF_WHEEL'
{base64.encodebytes(package.wheel()).decode()}END_OF_WHEEL
UV_TOOL_DIR="$copy/tools" UV_TOOL_BIN_DIR="$copy/bin" \\
    uv tool install --quiet --no-progress --force --no-python-downloads \\
    --python {q(package.python)} --constraints "$copy/pins.txt" "$wheel" {detached}
"$copy/{_PYTHON}" -I -c {q(_COMPARE_PY)} \\
    {q(package.identity)} {q(package.python)} "$copy/pins.txt" {detached} || exit {EXIT_COPY_MISMATCH}
printf '%s\\n' {q(marker)} > "$marker.tmp"
mv -f -- "$marker.tmp" "$marker"
"""
