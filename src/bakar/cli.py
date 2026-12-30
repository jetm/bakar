"""bakar entry point - imports all command modules to register @app.command() handlers."""

from __future__ import annotations

import sys

import typer

# Typer >= 0.26 vendored Click as ``typer._click``; the exceptions raised
# inside Typer's parser are ``typer._click.exceptions.*``, not the external
# ``click.exceptions.*``. Older Typer still raises from the external module.
# Catch from both so the entry point works regardless of which Typer ships.
try:
    from typer._click import exceptions as _click_exc  # ty: ignore[import-not-found]
except ImportError:  # pragma: no cover - typer < 0.26 path
    from click import exceptions as _click_exc

import bakar.commands.bitbake
import bakar.commands.build
import bakar.commands.cache
import bakar.commands.changelog
import bakar.commands.clean
import bakar.commands.clean_cache
import bakar.commands.cluster_info
import bakar.commands.diff
import bakar.commands.diffsigs
import bakar.commands.dispatch
import bakar.commands.doctor
import bakar.commands.drift
import bakar.commands.dump
import bakar.commands.feed
import bakar.commands.for_all
import bakar.commands.gen_kas
import bakar.commands.getvar
import bakar.commands.graph
import bakar.commands.hashserv
import bakar.commands.init
import bakar.commands.insights
import bakar.commands.inspect
import bakar.commands.layers
import bakar.commands.lock
import bakar.commands.log
import bakar.commands.mirror
import bakar.commands.monitor
import bakar.commands.override
import bakar.commands.prefetch
import bakar.commands.presets
import bakar.commands.prserv
import bakar.commands.ps
import bakar.commands.report
import bakar.commands.sched_triage
import bakar.commands.settings
import bakar.commands.setup
import bakar.commands.shell
import bakar.commands.show
import bakar.commands.sstate_seed
import bakar.commands.status
import bakar.commands.stop
import bakar.commands.stress_parse
import bakar.commands.sync
import bakar.commands.triage
import bakar.commands.wait  # noqa: F401
from bakar.commands import app
from bakar.commands._app import console
from bakar.commands._on_refusals import on_refusal_message
from bakar.hashserv import NetworkStateDirError
from bakar.kas_errors import KasConfigError
from bakar.log_text import clean_text
from bakar.release_workspace import ReleaseRoutingError
from bakar.steps.kas_env import BitbakeBinMissingError, BuildtoolsMissingError, KasMissingError
from bakar.steps.qcom_setup_env import SetupEnvError
from bakar.steps.repo import RepoSyncError
from bakar.workspace_config import ConfigError

__all__ = ["app", "main"]


def _on_refusal_or(exc: _click_exc.UsageError) -> str:
    """Replace Click's "No such option: --on" with the reason the command stays local."""
    if getattr(exc, "option_name", None) == "--on" and exc.ctx is not None:
        ctx = exc.ctx
        while ctx.parent is not None and ctx.parent.parent is not None:
            ctx = ctx.parent
        message = on_refusal_message(ctx.info_name or "")
        if message is not None:
            return message
    return exc.format_message()


def main() -> int:
    """Run the bakar CLI with plain (non-Rich-panel) error output."""
    try:
        # standalone_mode=False prevents Click from calling sys.exit AND prevents
        # Typer's rich_utils from rendering UsageError/BadParameter inside a Panel.
        return app(standalone_mode=False) or 0
    except _click_exc.UsageError as exc:
        # Captures NoSuchOption, MissingParameter, BadParameter, and bare UsageError.
        ctx = exc.ctx
        if ctx is not None:
            console.print(ctx.get_usage())
            console.print(f"Try '{ctx.command_path} --help' for help.")
        # soft_wrap: a refusal reason is one line however narrow the terminal (or the width Rich assumes without one).
        console.print(f"Error: {_on_refusal_or(exc)}", soft_wrap=True, markup=False)
        return exc.exit_code if exc.exit_code is not None else 2
    except _click_exc.ClickException as exc:
        # Non-usage Click errors (e.g. FileError, BadOptionUsage, custom ClickException).
        console.print(f"Error: {exc.format_message()}", markup=False)
        return exc.exit_code if exc.exit_code is not None else 1
    except typer.Abort:
        # SIGINT during a prompt; Click convention is exit 1 with no traceback.
        # Read from typer's top level: ``typer._click.exceptions`` stopped
        # defining Abort/Exit in 0.26, so reaching for them through the shim
        # raised AttributeError on every clean exit, ``--help`` included.
        console.print("Aborted.")
        return 1
    except typer.Exit as exc:
        # typer.Exit (used everywhere in our commands) -> the carried exit code.
        return int(exc.exit_code) if getattr(exc, "exit_code", 0) is not None else 0
    except (
        BuildtoolsMissingError,
        BitbakeBinMissingError,
        KasMissingError,
        NetworkStateDirError,
        ReleaseRoutingError,
    ) as exc:
        # A host build/inspection prerequisite (the pinned buildtools-extended
        # toolchain, its bitbake bin, ``kas`` itself, or a hashserv/prserv state
        # directory that resolved to NFS) is missing or unsafe. These are raised
        # at the kas spawn or deep inside ``bakar.steps.kas_env._build_env`` - reachable from
        # every launcher (run_build, run_shell_live, run_shell_capture,
        # run_shell) and, for run_build/run_shell_live, from further inside
        # ``kas_pty._run_pty_with_ui`` - so no per-launcher try/except call
        # site is uniform enough to catch it; only this entry point is. The
        # exception message already names the problem and the fix, so surface
        # it cleanly - a read-only `bakar getvar`/`dump` on a workspace whose
        # daemon state sits on NFS must not dump a raw traceback either.
        console.print(f"Error: {exc}", soft_wrap=True, markup=False)
        return 1
    except SetupEnvError as exc:
        # The script's lines arrive cleaned and stay whole; step_fail is already recorded.
        console.print(f"Error: {exc}", soft_wrap=True, markup=False, highlight=False, emoji=False)
        return 1
    except KasConfigError as exc:
        text = "\n".join(clean_text(line) for line in str(exc).splitlines())
        # soft_wrap: kas's lines hold commit ids and addresses. emoji=False: ``a:bug:b`` is text.
        console.print(f"Error: {text}", soft_wrap=True, markup=False, highlight=False, emoji=False)
        return 1
    except ConfigError as exc:
        console.print(f"Error: {clean_text(str(exc))}", soft_wrap=True, markup=False, highlight=False, emoji=False)
        return 2
    except RepoSyncError as exc:
        # step_fail("repo_sync") is already recorded by the repo step.
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
