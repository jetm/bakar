"""Apply a :class:`~bakar.setup.plan.SetupPlan` to the host.

:func:`apply_plan` is the orchestration layer ``bakar setup`` delegates to once
the plan is built and shown. It enforces the change's escalation model:

- **One sudo, ever.** Every privileged operation across all actions is collected,
  rendered to a bash script, and piped to exactly one ``sudo bash -s`` via stdin
  - never a per-action ``sudo``, never written to disk.
- **Confirm before escalating (interactive).** When privileged operations exist
  and ``assume_yes`` is False, the caller's ``confirm`` callable asks the user;
  declining applies *nothing* (no privileged script, no unprivileged op, no
  config persist) and returns without error. Without a callable the plan is
  refused, never applied.
- **Passwordless precheck (non-interactive).** With ``assume_yes`` True the
  runner runs ``sudo -n true`` first; if passwordless sudo is unavailable it
  raises after a clear message rather than blocking on a password prompt.

Unprivileged operations (``needs_root=False`` :class:`RunCommand` / :class:`WriteFile`)
run inline in the current user context - plain ``subprocess.run`` / file write,
no ``sudo``. The :class:`~bakar.setup.actions.config_write.ConfigWriteAction`
(which yields no operations and persists via its ``apply()`` method) is invoked
last, only when the run was not declined, so the recorded ``[host]`` values
reflect a successful apply.

The bare ``subprocess.run`` / ``sudo`` invocation lines are ``# pragma: no
cover`` per recap ``test-steps-executors`` (running real ``sudo`` / ``systemctl``
under test is not feasible); the surrounding routing logic - the confirm-decline
path, the ``sudo -n`` precheck branch, and the privileged-vs-unprivileged split -
is exercised by monkeypatching ``subprocess.run``.
"""

from __future__ import annotations

import shlex
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from rich.console import Console

from bakar.fmt import neutralize
from bakar.setup.actions.base import RunCommand
from bakar.setup.script import render_script

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from bakar.setup.actions.base import Action, WriteFile
    from bakar.setup.plan import SetupPlan


class SetupApplyError(RuntimeError):
    """The plan was refused or one of its steps failed; the reason is already printed.

    A refusal happens before any change. After a failed step, the steps before
    it stay applied.
    """


def _has_passwordless_sudo() -> bool:
    """Whether ``sudo`` can run without prompting for a password.

    Runs ``sudo -n true``: ``-n`` makes sudo fail immediately instead of
    prompting, so this never blocks. Returns True only on a clean exit, and
    False when ``sudo`` cannot be started at all.
    """
    try:
        result = subprocess.run(  # pragma: no cover - bare sudo invocation
            ["sudo", "-n", "true"],
            capture_output=True,
            check=False,
        )
    except OSError:
        return False
    return result.returncode == 0


@contextmanager
def _step(
    what: str, console: Console, *, also: tuple[type[Exception], ...] = (), partial: str | None = None
) -> Generator[None]:
    """Report a failure of the enclosed step as one line and raise :class:`SetupApplyError`.

    ``also`` names further exception types this particular step fails with.
    ``partial`` names a step that can stop half way; a nonzero exit then adds
    that part of it may already be applied.
    """
    try:
        yield
    except SetupApplyError:
        raise
    except (subprocess.CalledProcessError, OSError, RuntimeError, *also) as exc:
        if isinstance(exc, subprocess.CalledProcessError):
            reason = f"exit status {exc.returncode}"
        else:
            reason = str(exc).removesuffix(".")
        message = f"Setup failed at {what}: {reason}. The steps before it stay applied."
        # An OSError means the process never started, so nothing of it ran.
        if partial and isinstance(exc, subprocess.CalledProcessError):
            message += f" Part of {partial} may already be applied."
        console.print(neutralize(message), highlight=False, soft_wrap=True)
        raise SetupApplyError(message) from exc


def _run_unprivileged(op: RunCommand | WriteFile) -> None:
    """Apply one unprivileged operation inline in the user context.

    A :class:`RunCommand` is executed via ``subprocess.run``; a
    :class:`WriteFile` writes its content directly (with an optional backup of a
    pre-existing target). Neither path uses ``sudo`` - these operations only ever
    touch user-owned paths.
    """
    if isinstance(op, RunCommand):
        subprocess.run(op.argv, check=True)  # pragma: no cover - bare subprocess invocation
        return
    target = Path(op.path)
    if op.backup and target.exists():
        target.with_name(target.name + ".bak").write_bytes(target.read_bytes())
    content = op.content if op.content.endswith("\n") else op.content + "\n"
    target.write_text(content, encoding="utf-8")


def _run_privileged_script(operations: list[RunCommand | WriteFile]) -> None:
    """Render the privileged operations and pipe them to ``sudo bash -s`` via stdin.

    Passing the script via stdin rather than a path eliminates the TOCTOU window
    between writing and executing a temporary file.
    """
    script = render_script(operations)
    subprocess.run(["sudo", "bash", "-s"], input=script, text=True, check=True)  # pragma: no cover


def apply_plan(
    plan: SetupPlan,
    *,
    assume_yes: bool = False,
    confirmed: bool = False,
    confirm: Callable[..., bool] | None = None,
    console: Console | None = None,
) -> None:
    """Apply ``plan`` to the host, escalating privileges exactly once.

    Order:

    1. Collect every ``needs_root`` operation. If any exist, gate the escalation:
       interactive mode confirms (declining returns without applying anything);
       ``assume_yes`` mode runs a ``sudo -n true`` precheck and exits non-zero
       when passwordless sudo is unavailable. Then run the single privileged
       script.
    2. Run every unprivileged operation inline.
    3. Persist applied host knobs via the config-write action's ``apply()``,
       only when step 1 was not declined.

    ``confirmed=True`` means the caller already obtained the user's consent, so
    the prompt is skipped (sudo still asks for its own password).

    ``confirm`` asks the interactive question. It is called like
    ``typer.confirm``: the question, plus ``err`` telling it to prompt on stderr.

    Raises :class:`SetupApplyError`, after printing why, when ``assume_yes`` is
    set but passwordless sudo is not available, or when a confirmation is needed
    and no ``confirm`` was given; nothing has been applied in either case. It is
    also raised when a step fails (the privileged script, a command, a file
    write or a config write): no later step runs, and the steps before it stay
    applied. A privileged script that exits nonzero may itself be partly applied.
    """
    # stdout is reserved for payloads. emoji=False: ``a:bug:b`` in a command or path is text.
    _con = console or Console(stderr=True, emoji=False)
    privileged_ops: list[RunCommand | WriteFile] = []
    for action in plan.actions:
        privileged_ops.extend(op for op in action.operations() if op.needs_root)

    if privileged_ops:
        if assume_yes:
            if not _has_passwordless_sudo():
                _con.print(
                    "[red]Passwordless sudo unavailable:[/] --yes needs `sudo -n true` to "
                    "succeed so the privileged setup script can run without prompting. "
                    "Re-run without --yes to confirm interactively, or configure passwordless sudo."
                )
                raise SetupApplyError("passwordless sudo unavailable")
        elif not confirmed:
            if confirm is None:
                message = "Refusing to apply privileged operations: no confirmation was given and none can be asked."
                _con.print(message)
                raise SetupApplyError(message)
            question = f"Apply {len(privileged_ops)} privileged operation(s) via one sudo script?"
            accepted = confirm(question, err=_con.stderr)
            if not accepted:
                _con.print("Declined - no changes made.")
                return
        # After the consent gate, so a declined plan changes nothing.
        for action in plan.actions:
            for op in action.operations():
                if not op.needs_root and getattr(op, "before_privileged", False):
                    _run_step(op, _con)
        with _step("the privileged script", _con, partial="the script"):
            _run_privileged_script(privileged_ops)

    for action in plan.actions:
        for op in action.operations():
            if op.needs_root:
                continue
            if privileged_ops and getattr(op, "before_privileged", False):
                continue  # already ran ahead of the privileged script
            _run_step(op, _con)

    for action in plan.actions:
        _apply_config_write(action, _con)


def _run_step(op: RunCommand | WriteFile, console: Console) -> None:
    """Run one unprivileged operation, naming its command or file if it fails."""
    what = f"command `{shlex.join(op.argv)}`" if isinstance(op, RunCommand) else f"file {op.path}"
    with _step(what, console):
        _run_unprivileged(op)


def _apply_config_write(action: Action, console: Console) -> None:
    """Invoke a config-write action's ``apply()`` to persist host knobs.

    The :class:`~bakar.setup.actions.config_write.ConfigWriteAction` yields no
    shell operations - it persists directly. It is detected by the presence of an
    ``apply`` method so the runner need not import the concrete class.
    """
    apply = getattr(action, "apply", None)
    if callable(apply):
        # ValueError: an existing config file that does not parse.
        with _step(action.describe(), console, also=(ValueError,)):
            apply()
