"""The one place bakar starts the avocado executable and writes overlay stanza text.

Keeping both here makes the public repository's coupling to avocado-cli a single
checkable module: every other module receives names and paths as parameters. The
wrapper asks avocado for the project's composed configuration and never parses or
writes the configuration file - the stanza is printed for the user to paste, and
the commands run with the project directory as their working directory and
nothing else.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from typing import TYPE_CHECKING

from bakar.proc_tree import terminate_group

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

AVOCADO_COMMANDS: tuple[str, ...] = ("unlock", "install", "build")

_DEFAULT_TIMEOUT_S = 3600.0
_DEFAULT_GRACE_S = 10.0
_CONFIG_TIMEOUT_S = 60.0
_ERROR_LINE_MAX = 300
_EXEC_FAILED_RC = 127

_YAML_INDICATOR_START = frozenset("-?:,[]{}#&*!|>'\"%@`")
_YAML_NON_STRING = re.compile(r"(?i)(?:~|null|true|false|yes|no|on|off|[-+]?[0-9._:]+(?:e[-+]?[0-9]+)?|0x[0-9a-f]+)")


def _yaml_scalar(value: str) -> str:
    """Render ``value`` as a YAML scalar, quoting only when a plain one would misparse.

    A plain scalar is cut at `` #`` and rejected at ``: ``, so a path holding
    either would corrupt the pasted stanza without any error here. Safe values
    (the common case) stay unquoted.
    """
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        return json.dumps(value)
    needs_quote = (
        not value
        or value[0] in _YAML_INDICATOR_START
        or value != value.strip()
        or ": " in value
        or " #" in value
        or value.endswith(":")
        or _YAML_NON_STRING.fullmatch(value) is not None
    )
    return "'" + value.replace("'", "''") + "'" if needs_quote else value


@dataclass(frozen=True)
class OverlayRepo:
    """One delta sub-repository as the project should list it."""

    name: str
    path: Path
    stages: tuple[str, ...]
    package_count: int


@dataclass(frozen=True)
class UrlRepo:
    """One served delta sub-repository as the project should list it by URL."""

    name: str
    url: str
    stages: tuple[str, ...]
    package_count: int


@dataclass(frozen=True)
class AvocadoRunResult:
    ok: bool
    failed_command: str | None = None
    returncode: int = 0
    timed_out: bool = False


def render_overlay_stanza(project_dir: Path, repos: Sequence[OverlayRepo]) -> str:
    """Return the ``repos:`` map (keyed by feed name) for the non-empty ``repos``, or ``""`` when none.

    Paths are relative to ``project_dir`` so the block stays valid when the
    project and the delta move together.
    """
    entries = [r for r in repos if r.package_count > 0]
    if not entries:
        return ""
    lines = ["repos:"]
    for repo in entries:
        rel = os.path.relpath(repo.path, project_dir)
        lines.append(f"  {repo.name}:")
        lines.append(f"    path: {_yaml_scalar(rel)}")
        lines.append(f"    stages: [{', '.join(repo.stages)}]")
    return "\n".join(lines) + "\n"


def render_url_stanza(repos: Sequence[UrlRepo]) -> str:
    """Return the ``repos:`` map of ``url:`` entries for the non-empty ``repos``, or ``""`` when none."""
    entries = [r for r in repos if r.package_count > 0]
    if not entries:
        return ""
    lines = ["repos:"]
    for repo in entries:
        lines.append(f"  {repo.name}:")
        lines.append(f"    url: {_yaml_scalar(repo.url)}")
        lines.append(f"    stages: [{', '.join(repo.stages)}]")
    return "\n".join(lines) + "\n"


def command_lines() -> list[str]:
    """The commands as the user would type them, for the print-only path."""
    return [f"avocado {sub}" for sub in AVOCADO_COMMANDS]


def _run_one(sub: str, project_dir: Path, timeout: float, grace: float) -> tuple[int, bool]:
    try:
        proc = subprocess.Popen(
            ["avocado", sub],
            cwd=project_dir,
            start_new_session=True,
        )
    except OSError:
        return _EXEC_FAILED_RC, False
    try:
        return proc.wait(timeout=timeout), False
    except subprocess.TimeoutExpired:
        terminate_group(proc, grace=grace)
        return proc.returncode if proc.returncode is not None else -1, True
    except KeyboardInterrupt:
        # start_new_session detaches the child from the terminal's foreground
        # group, so Ctrl-C reaches only this process and the child would be
        # orphaned and keep running.
        terminate_group(proc, grace=grace)
        raise


def run_avocado_commands(
    project_dir: Path,
    *,
    timeout: float = _DEFAULT_TIMEOUT_S,
    grace: float = _DEFAULT_GRACE_S,
) -> AvocadoRunResult:
    """Run unlock, install and build in ``project_dir``, stopping at the first failure.

    ``timeout`` bounds each command, not the sequence. Output goes straight to
    the caller's terminal so long installs stay visible.
    """
    for sub in AVOCADO_COMMANDS:
        rc, timed_out = _run_one(sub, project_dir, timeout, grace)
        if timed_out or rc != 0:
            return AvocadoRunResult(ok=False, failed_command=sub, returncode=rc, timed_out=timed_out)
    return AvocadoRunResult(ok=True)


class AvocadoConfigError(RuntimeError):
    """avocado did not return the project's configuration; the message is one line."""


def project_config(
    project_dir: Path, *, target: str | None = None, timeout: float = _CONFIG_TIMEOUT_S
) -> dict[str, object]:
    """Return the configuration avocado composes for the project in ``project_dir``.

    ``target`` is the machine to compose for; avocado still prefers the project's
    own ``default_target`` when it names one.
    """
    env = {**os.environ, "AVOCADO_TARGET": target} if target else None
    # Files, not pipes: a grandchild that inherits a pipe would hold the read
    # open after avocado itself is gone.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            proc = subprocess.Popen(
                ["avocado", "config", "show", "--detail", "--output", "json"],
                cwd=project_dir,
                env=env,
                stdout=out,
                stderr=err,
                start_new_session=True,
            )
        except OSError as exc:
            # A missing project_dir raises FileNotFoundError too, naming the directory.
            if isinstance(exc, FileNotFoundError) and exc.filename == "avocado":
                raise AvocadoConfigError("avocado is not on the search path") from exc
            raise AvocadoConfigError(f"could not start avocado config show: {exc}") from exc
        try:
            returncode = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            terminate_group(proc, grace=_DEFAULT_GRACE_S)
            raise AvocadoConfigError(f"avocado config show gave no answer within {timeout:g}s") from exc
        except KeyboardInterrupt:
            terminate_group(proc, grace=_DEFAULT_GRACE_S)
            raise
        out.seek(0)
        err.seek(0)
        stdout = out.read().decode(errors="replace")
        stderr = err.read().decode(errors="replace")

    if returncode != 0:
        lines = [line.strip() for line in (stderr.strip() or stdout).splitlines() if line.strip()]
        reason = lines[-1][:_ERROR_LINE_MAX] if lines else f"exit status {returncode}"
        raise AvocadoConfigError(f"avocado config show failed: {reason}")
    # avocado prints warnings, such as an unset variable, to stdout ahead of its one-line object.
    # Not ``splitlines``, which also cuts at characters JSON leaves bare inside a string.
    written = [line for line in stdout.split("\n") if line.strip()]
    try:
        config = json.loads(written[-1]) if written else None
    except ValueError:
        config = None
    if not isinstance(config, dict):
        raise AvocadoConfigError("avocado config show printed no JSON object")
    return config
