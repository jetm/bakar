"""Source `setup-environment` in a clean bash subshell for the QLI build.

The Qualcomm QLI tree ships a ``setup-environment`` script (a repo-sync
linkfile) that writes ``build/conf/{local,bblayers}.conf`` on disk. As with
the NXP ``var-setup-release.sh`` step, only those files need to survive; the
env vars exported inside the subshell do not, so we discard them.
"""

from __future__ import annotations

import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from bakar.fmt import mask_url_userinfo
from bakar.log_text import clean_text
from bakar.steps.qcom_common import qcom_buildtools_prefix, qcom_env

if TYPE_CHECKING:
    from bakar.config import BuildConfig
    from bakar.observability import RunLogger

_STDERR_TAIL_LINES = 20


class SetupEnvError(RuntimeError):
    """A toolchain setup script could not be run, failed, or left no configuration."""


class SetupScriptMissingError(SetupEnvError, FileNotFoundError):
    """The setup script is not in the synced tree."""


def fail(
    log: RunLogger, error: SetupEnvError, reason: str, *, step: str = "setup_env", **fields: object
) -> SetupEnvError:
    """Record ``step`` as failed and return ``error`` for the caller to raise."""
    log.step_fail(step, reason=reason, error=str(error), **fields)
    return error


def source_setup_script(log: RunLogger, script: Path, source: str, *, cwd: Path, env: dict[str, str]) -> None:
    """Run the shell text ``source``, which sources ``script``, showing its output live.

    A non-zero exit fails ``setup_env`` with the status and the masked tail of stderr.
    """
    with tempfile.TemporaryDirectory() as tmp:
        captured = Path(tmp) / "stderr"
        # tee, not a captured pipe: a prompt the script writes to stderr must show while it waits.
        command = (
            f"{{ {{ {source}; }} 2>&1 1>&3 3>&- | tee {shlex.quote(str(captured))} >&2 3>&-; "
            'exit "${PIPESTATUS[0]}"; } 3>&1'
        )
        result = subprocess.run(["bash", "-c", command], cwd=cwd, env=env, check=False)  # pragma: no cover
        stderr = captured.read_text(encoding="utf-8", errors="replace") if captured.is_file() else ""
    if result.returncode != 0:
        lines = [mask_url_userinfo(clean_text(line)) for line in stderr.splitlines()]
        tail = [line for line in lines if line.strip()][-_STDERR_TAIL_LINES:]
        failed = SetupEnvError("\n".join([f"{script} exited with status {result.returncode}", *tail]))
        raise fail(log, failed, "script-failed", script=str(script), returncode=result.returncode)


def run(cfg: BuildConfig, log: RunLogger) -> None:
    log.step_start("setup_env", machine=cfg.machine, distro=cfg.distro)
    qcom = cfg.workspace / cfg.workspace_subdir
    script = qcom / "setup-environment"
    if not script.exists():
        missing = SetupScriptMissingError(
            f"{script} missing - did repo sync complete? "
            "The script is a repo-sync linkfile produced by the QLI manifest checkout."
        )
        raise fail(log, missing, "script-missing", script=str(script))
    env = qcom_env(cfg)
    source = f"{qcom_buildtools_prefix(log, step='setup_env')}. {shlex.quote(str(script))}"
    source_setup_script(log, script, source, cwd=qcom, env=env)
    if not cfg.bblayers_conf.is_file():
        failed = SetupEnvError(f"{cfg.bblayers_conf} missing after setup-environment; check the script output above.")
        raise fail(log, failed, "no-bblayers", script=str(script))
    log.step_ok("setup_env", bblayers=str(cfg.bblayers_conf))
