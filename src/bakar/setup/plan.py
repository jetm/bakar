"""The :class:`SetupPlan` builder for ``bakar setup``.

:func:`build` resolves one ``cfg`` (mirroring ``commands/doctor.py``'s dispatch),
runs the host-environment ``doctor`` checks, maps each host-scoped check that
FAILed to its remediation :class:`~bakar.setup.actions.base.Action` by
``check_name``, and drops any action the live :class:`HostProfile` already
satisfies - so a fully prepared host (every host check PASS) yields an empty
plan.

Two gates decide the plan:

1. **Doctor status.** The primary gate is the ``CheckResult.status``: an action
   is a candidate only for a host-scoped check whose status is
   :data:`~bakar.diagnostics.Status.FAIL`. A passing check needs no action. This
   matters because some actions have an ``is_satisfied`` that returns ``False``
   unconditionally - the live state is not on :class:`HostProfile` - so without
   the status gate a prepared host would never empty its plan.
2. **`is_satisfied(profile)`.** Of the candidates, any whose
   ``is_satisfied(profile)`` is ``True`` is dropped (the host already meets the
   target).

Only host-environment checks are mapped (host-tools, sysctl,
git-global-config, cache-dirs, host-preflight); workspace/runtime checks
(manifest, forks-*,
ti-*, bbsetup-*, kas-yaml-syntax, hashserv, bitbake-locks, bitbake-override,
sstate-hash-leak) are never mapped. The memory / disk-free /
workspace-filesystem checks stay advisory: they
are reported as text, never turned into an applied action.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from bakar import config, config_resolve
from bakar.buildtools import resolve_oe_core_release_key
from bakar.diagnostics import (
    Status,
    _git_identity_probe_dir,
    run_all,
)
from bakar.setup.actions.cache import CacheDirsAction
from bakar.setup.actions.config_write import ConfigWriteAction
from bakar.setup.actions.git import GitConfigAction
from bakar.setup.actions.sysctl import SysctlAction
from bakar.setup.actions.tools import (
    DEFAULT_BUILDTOOLS_DIR,
    BuildtoolsConfigPersistAction,
    BuildtoolsInstallAction,
    KasInstallAction,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from bakar.config import BuildConfig
    from bakar.setup.actions.base import Action
    from bakar.setup.profile import HostProfile
    from bakar.user_config import UserConfig

# Host-environment checks ``setup`` remediates. A check NOT in this set is never
# mapped to an action - that excludes every workspace/runtime check (manifest,
# forks-*, ti-*, bbsetup-*, kas-yaml-syntax, hashserv, bitbake-locks,
# bitbake-override, sstate-hash-leak) and every advisory check (below).
_HOST_SCOPED_CHECKS: frozenset[str] = frozenset(
    {
        "host-tools",
        "sysctl",
        "git-global-config",
        "cache-dirs",
        "host-preflight",
    }
)

# Path under the active workspace where oe-core's buildtools installer lives.
# The plan only adds the buildtools remediation when this script resolves; the
# no-workspace fallback (a bakar-pinned release) is a non-goal.
_INSTALL_BUILDTOOLS_REL = Path("openembedded-core") / "scripts" / "install-buildtools"

# Checks reported as advisory text, never turned into an applied action. These
# are host-environment conditions setup surfaces but deliberately does not fix
# (a hardware fact or a host-policy decision the user must make).
_ADVISORY_CHECKS: frozenset[str] = frozenset(
    {
        "memory",
        "disk-free",
        "workspace-filesystem",
    }
)

# Actions whose inclusion means setup applied a system knob whose value must be
# recorded in the global ``[host]`` config (so a follow-up doctor verifies
# against it). When any of these is in the plan, ``ConfigWriteAction`` is
# appended so the runner persists the applied values.
_VALUE_APPLYING_CHECKS: frozenset[str] = frozenset({"sysctl"})


@dataclass(frozen=True)
class SetupPlan:
    """The computed remediation plan for one host.

    ``actions`` are the remediations to apply, in deterministic order, already
    filtered to FAILing host-scoped checks the host does not already satisfy.
    ``advisories`` are the reported-only conditions (advisory checks) the runner
    prints but never acts on.
    """

    actions: list[Action] = field(default_factory=list)
    advisories: list[str] = field(default_factory=list)


def _resolve_install_buildtools(cfg: BuildConfig) -> Path | None:
    """Resolve the active workspace's ``install-buildtools`` script, or ``None``.

    The release the toolchain installs is tied to the workspace's oe-core
    checkout, so the script is sourced from ``cfg.workspace``. When the workspace
    does not expose ``openembedded-core/scripts/install-buildtools`` there is
    nothing to run - the no-workspace fallback is a non-goal - so the buildtools
    remediation is skipped entirely.
    """
    workspace = getattr(cfg, "workspace", None)
    if workspace is None:
        return None
    script = Path(workspace) / _INSTALL_BUILDTOOLS_REL
    return script if script.is_file() else None


@dataclass(frozen=True, slots=True)
class _DispatchContext:
    """Per-build context the check->action dispatcher needs beyond cfg.

    Groups the git identity (supplied by the command) so the dispatcher signature
    stays within the project's argument-count limit.
    """

    git_email: str | None
    git_name: str | None


def _candidate_actions(
    check_name: str,
    cfg: BuildConfig,
    ctx: _DispatchContext,
) -> list[Action]:
    """Map one FAILing host-scoped ``check_name`` to its candidate action(s)."""
    if check_name == "host-tools":
        # Only the kas install is bakar-owned.
        return [KasInstallAction()]
    if check_name == "sysctl":
        return [SysctlAction()]
    if check_name == "cache-dirs":
        return [CacheDirsAction()]
    if check_name == "host-preflight":
        # With no workspace install-buildtools script there is nothing to run.
        install_buildtools = _resolve_install_buildtools(cfg)
        if install_buildtools is None:
            return []
        # A toolchain built for one Yocto release must not silently satisfy a
        # build against a different one (they can pin different host
        # gcc/glibc/python baselines), so the install target is scoped to the
        # workspace's oe-core commit when resolvable. Workspaces where oe-core
        # is not (yet) a git checkout - e.g. bbsetup families, or before kas
        # has cloned anything - get None and fall back to the pre-scoping flat
        # dir, matching the prior behavior exactly for those cases.
        release_key = resolve_oe_core_release_key(Path(cfg.workspace))
        install_dir = DEFAULT_BUILDTOOLS_DIR / release_key if release_key is not None else DEFAULT_BUILDTOOLS_DIR
        # Share one install_dir across both actions so the install target and the
        # persisted location can never diverge. A fresh host has no configured
        # dir (an already-configured one is found by detect_buildtools, which
        # drops both actions via is_satisfied), so the default is correct here.
        return [
            BuildtoolsInstallAction(
                install_buildtools=str(install_buildtools), install_dir=install_dir, release_key=release_key
            ),
            BuildtoolsConfigPersistAction(install_dir=install_dir, release_key=release_key),
        ]
    if check_name == "git-global-config":
        # The identity comes from the command (CLI options or a prompt); without
        # it there is no value to write, so the action is skipped.
        if ctx.git_email is None or ctx.git_name is None:
            return []
        return [
            GitConfigAction(
                email=ctx.git_email,
                name=ctx.git_name,
                probe_dir=_git_identity_probe_dir(cfg.workspace),
            )
        ]

    return []


def build(  # noqa: PLR0913 - keyword-only options; callers pass them by name
    profile: HostProfile,
    *,
    cfg: BuildConfig | None = None,
    workspace: Path | None = None,
    git_email: str | None = None,
    git_name: str | None = None,
    user_config: UserConfig | None = None,
) -> SetupPlan:
    """Build the :class:`SetupPlan` for ``profile``.

    ``cfg`` is resolved here when not supplied; ``user_config`` is forwarded to
    ``config_resolve.resolve()`` and should be ``_app._USER_CONFIG`` from the CLI layer.

    The git identity (``git_email`` / ``git_name``) is passed in by the command;
    when either is absent the ``git-global-config`` remediation is omitted.
    """
    if cfg is None:
        cfg = config_resolve.resolve(config.ResolveRequest(workspace=workspace or Path.cwd(), user_config=user_config))

    results = run_all(cfg, None)

    dispatch_ctx = _DispatchContext(git_email=git_email, git_name=git_name)
    actions: list[Action] = []
    advisories: list[str] = []
    applied_value_checks: set[str] = set()

    for result in results:
        name = result.name
        if name in _ADVISORY_CHECKS:
            if result.status is Status.FAIL:
                advisories.append(f"{name}: {result.message}")
            continue
        if name not in _HOST_SCOPED_CHECKS:
            # Workspace/runtime check - never a setup action.
            continue
        if result.status is not Status.FAIL:
            # A passing host check needs no remediation.
            continue
        # git-global-config needs both options to be useful; surface as advisory when absent.
        if name == "git-global-config" and (git_email is None or git_name is None):
            advisories.append("git-global-config: pass --git-email and --git-name to configure git identity")
            continue
        for action in _candidate_actions(name, cfg, dispatch_ctx):
            if action.is_satisfied(profile):
                continue
            actions.append(action)
            if name in _VALUE_APPLYING_CHECKS:
                applied_value_checks.add(name)

    # When any value-applying action ran, persist the applied host knobs into
    # the global [host] config so a follow-up doctor verifies against them.
    if applied_value_checks:
        persist = ConfigWriteAction(applied_checks=frozenset(applied_value_checks))
        if not persist.is_satisfied(profile):
            actions.append(persist)

    return SetupPlan(actions=actions, advisories=advisories)


def build_init_plan(  # noqa: PLR0913 - mirrors build()'s keyword-only options
    profile: HostProfile,
    *,
    workspace: Path,
    extra_actions: Sequence[Action],
    git_email: str | None = None,
    git_name: str | None = None,
    user_config: UserConfig | None = None,
) -> SetupPlan:
    """Build the host plan for ``workspace`` with ``extra_actions`` appended last.

    The extra actions run after every host remediation so they can rely on the
    host being provisioned; advisories from the host plan are kept.
    """
    plan = build(profile, workspace=workspace, git_email=git_email, git_name=git_name, user_config=user_config)
    return SetupPlan(actions=[*plan.actions, *extra_actions], advisories=plan.advisories)
