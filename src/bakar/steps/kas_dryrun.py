"""Render the dry-run preview and the dry-run script of a kas build.

Starts nothing and writes nothing. Split out of :mod:`bakar.steps.kas_build`,
which imports this module, so nothing here may import ``kas_build``. Callers
read these names through the module object, so a test patches them here.
"""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from bakar.fmt import shown_value
from bakar.steps import kas_env
from bakar.steps import kas_yaml as step_yaml
from bakar.steps.kas_overlay import _OVERLAY_DIR_RELPATH
from bakar.workspace import SYNC_INCOMPLETE_MARKER

if TYPE_CHECKING:
    from bakar.config import BuildConfig


@dataclass(frozen=True, kw_only=True, slots=True)
class KasBuildArgs:
    """The kas YAML, overlay chain and build flags that make up one ``kas build`` command line.

    ``sync`` is False when the build it describes syncs nothing: a script then has no sync step.
    """

    kas_yaml: Path
    overlay_source: Path
    extra_overlays: list[Path] | None = None
    keep_going: bool = False
    target: str | None = None
    sync: bool = True


def _friendly_overlay_path(path: Path, root: Path) -> str:
    """Shorten an overlay path for human-readable logging.

    Workspace-relative when under ``root`` (e.g.
    ``meta-avocado/kas/target/bringup.yml``); basename otherwise, which
    covers bakar's bundled tuning overlays living outside the workspace
    (``bakar-tuning-generic.yml``).
    """
    try:
        return str(Path(path).resolve().relative_to(root))
    except ValueError:
        return Path(path).name


def friendly_overlay_lines(overlays: list[Path], root: Path) -> str:
    """Render an overlay stack as a markup-safe vertical bullet list.

    One overlay per line, each shortened via :func:`_friendly_overlay_path`,
    because the merged chain is long and a single colon-joined line soft-wraps
    mid-path. Shared by the build-start summary and the meta-avocado branch so
    both present the same ordered list.

    The RunLogger console handler renders with ``markup=True``, so the message
    must contain no ``[`` - a ``[/path]`` substring is parsed as a closing
    markup tag and raises ``rich.errors.MarkupError``. Bullets use ``-`` and
    the message carries no brackets.
    """
    return "\n".join(f"    - {_friendly_overlay_path(p, root)}" for p in overlays)


def dry_run_preview_lines(cfg: BuildConfig, args: KasBuildArgs) -> list[str]:
    """Return structured ``key: value`` preview lines for a dry-run invocation.

    No filesystem side effects. Callers can print the returned list directly.
    meta-avocado kas_arg requires a kas dump subprocess and shows a placeholder
    instead of a fully resolved path.
    """
    exe = "kas"
    kas_arg = _dry_run_kas_arg(cfg, args.kas_yaml, args.overlay_source, args.extra_overlays)
    cmd = [exe, "build", kas_arg]
    if args.target:
        cmd += ["--target", args.target]
    if args.keep_going:
        cmd += ["--", "-k"]
    lines: list[str] = [f"command: {' '.join(cmd)}", f"overlay: {kas_arg}"]
    for key, value in kas_env._build_env(cfg, ensure_hashserv=False).items():
        if value is not None:
            lines.append(f"env.{key}: {shown_value(key, value)}")
    return lines


def _dry_run_kas_arg(
    cfg: BuildConfig,
    kas_yaml: Path,
    overlay_source: Path,
    extra_overlays: list[Path] | None = None,
) -> str:
    """Return the kas colon-arg without filesystem side effects.

    Mirrors :func:`dry_run_preview_lines`' arg assembly (``_resolve_user_yaml``
    + ``_OVERLAY_DIR_RELPATH``) rather than calling :func:`_build_kas_arg`,
    which copies the overlay into the tree and runs ``kas dump`` for
    meta-avocado. The emitted arg is byte-identical to the preview path.
    """
    if cfg.is_meta_avocado:
        return "<kas-arg: computed by kas dump at build time>"
    kas_yaml_rel = step_yaml._resolve_user_yaml(cfg, kas_yaml)
    parts: list[str] = [
        f"{kas_yaml_rel}:{_OVERLAY_DIR_RELPATH / overlay_source.name}",
        *[str(_OVERLAY_DIR_RELPATH / p.name) for p in extra_overlays or []],
    ]
    return ":".join(parts)


# Over SSH a lone user name is a login; elsewhere it can be a token. BitBake's
# git and gitsm URLs use SSH when they say ;protocol=ssh.
_SSH_LOGIN = re.compile(
    r"(\b(?:(?:[A-Za-z0-9.-]+\+)?ssh://|ssh\+git://|sftp://"
    r"|git(?:sm)?://(?=[^/\s:@]+@(?:(?!://)\S)*;protocol=ssh(?![^;\s]))))"
    r"[^/\s:@]+@"
)


def _script_leaves_out(name: str, value: str) -> bool:
    """Whether a generated script must demand ``value`` instead of writing it.

    As :func:`bakar.fmt.shown_value`, except that an SSH login without a password stays:
    it is no secret, and a script that demands it does not run by itself.
    """
    without_logins = _SSH_LOGIN.sub(r"\1", value)
    return shown_value(name, without_logins) != without_logins


def _demanded(name: str) -> str:
    """Return the script word that takes ``name`` from the caller and stops without it."""
    return f'"${{{name}:?holds a credential and was left out of this script; set it first}}"'


def _shell_export_lines(cfg: BuildConfig, *, sync: bool) -> list[str]:
    """Return ``export KEY="value"`` lines for the build environment.

    Mirrors the env :func:`_build_env` hands to kas, with
    ``ensure_hashserv=False`` so generating the script never starts the
    persistent hashserv daemon. Each value is shell-quoted via
    :func:`shlex.quote`, which single-quotes the string so ``$`` is already
    literal and no further escaping is needed.

    A value :func:`_script_leaves_out` names holds a credential and is not
    written: the line demands the variable from the caller instead. An empty
    value holds none. A comment above the exports names what was left out,
    including the ``BAKAR_REPO_URL`` of :func:`_sync_step_lines` when ``sync``
    puts that step in the script.
    """
    lines: list[str] = []
    left_out: list[str] = []
    for key, value in kas_env._build_env(cfg, ensure_hashserv=False).items():
        if _script_leaves_out(key, value):
            left_out.append(key)
            lines.append(f"export {key}={_demanded(key)}")
        else:
            lines.append(f"export {key}={shlex.quote(value)}")
    if sync and cfg.bsp_family == "nxp" and _script_leaves_out("BAKAR_REPO_URL", cfg.repo_url):
        left_out.append("BAKAR_REPO_URL")
    if left_out:
        lines.insert(0, f"# Set before running, left out because they hold a credential: {', '.join(left_out)}")
    return lines


def _sync_step_lines(cfg: BuildConfig, kas_arg: str) -> list[str]:
    """Return the family-correct sync-step command lines.

    Branches on ``cfg.bsp_family``: ``repo init`` + ``repo sync`` for nxp,
    the oe-layertool setup script for ti, and ``kas checkout`` for
    bbsetup/generic (and any other family). The commands match what a real
    sync would invoke (see :mod:`bakar.commands.sync` and
    :func:`bakar.steps.ti_layertool._build_layertool_cmd`), except that a
    repo URL with a credential is demanded as ``BAKAR_REPO_URL``.
    """
    if cfg.bsp_family == "nxp":
        nproc = shlex.quote(os.environ.get("NPROC", str(os.cpu_count() or 8)))
        secret = _script_leaves_out("BAKAR_REPO_URL", cfg.repo_url)
        repo_url = _demanded("BAKAR_REPO_URL") if secret else shlex.quote(cfg.repo_url)
        init = f"repo init -u {repo_url} -b {shlex.quote(cfg.repo_branch)} -m {shlex.quote(cfg.manifest)} --config-name"
        sync = f"repo sync -j {nproc} --force-sync --no-clone-bundle"
        nxp_dir = cfg.workspace / "nxp"
        # As in init_and_sync: the marker stays when the sync does not succeed.
        marker = SYNC_INCOMPLETE_MARKER
        unmark = f"{{ rm -f {marker} 2>/dev/null || :; }}"
        return [f"(cd {shlex.quote(str(nxp_dir))} && : > {marker} && {init} && {sync} && {unmark})"]
    if cfg.bsp_family == "ti":
        from bakar.steps.ti_layertool import _build_layertool_cmd

        layertool = " ".join(_build_layertool_cmd(cfg))
        layertool_dir = cfg.workspace / "ti" / "oe-layertool"
        return [f"(cd {shlex.quote(str(layertool_dir))} && {layertool})"]
    return [f"kas checkout {shlex.quote(kas_arg)}"]


def generate_dry_run_script(
    cfg: BuildConfig,
    args: KasBuildArgs,
    *,
    generating_command: str = "bakar build --dry-run-script",
) -> str:
    """Return a runnable bash script reproducing the build invocation.

    The script starts with a ``#!/usr/bin/env bash`` shebang, ``set -euo
    pipefail``, and provenance comments (the generating command and the
    resolved ``cfg.bsp_family``). It exports the same env vars
    :func:`_build_env` produces, runs the family-correct sync step
    (``repo`` for nxp, oe-layertool for ti, ``kas checkout`` for
    bbsetup/generic) unless ``args.sync`` is False, then the family-agnostic
    ``kas build`` step assembled from the same kas colon-arg the preview path
    shows.

    ``$`` is escaped to ``\\$`` inside emitted env values so the script
    passes ``bash -n`` and the host environment captured at generation time
    is reproduced literally rather than re-expanded at run time. No
    filesystem side effects: unlike :func:`_build_kas_arg`, the overlay is
    referenced by its destination path without copying it.

    Raises:
        ValueError: for Qualcomm, whose build runs bitbake under
            ``setup-environment`` rather than kas, and for meta-avocado
            workspaces, where the kas colon-arg is computed by ``kas dump`` at
            build time and cannot be represented as a static string without
            filesystem side effects.
    """
    if cfg.bsp_family == "qcom":
        raise ValueError(
            "bakar cannot generate a dry-run script for Qualcomm builds: they run bitbake "
            "under setup-environment, not kas. Use 'bakar sync --dry-run' to preview the sync."
        )
    if cfg.is_meta_avocado:
        raise ValueError(
            "bakar cannot generate a dry-run script for meta-avocado workspaces: "
            "the kas colon-arg is computed by 'kas dump' at build time and cannot "
            "be captured statically. Use 'bakar build --dry-run' for a preview instead."
        )
    exe = "kas"
    kas_arg = _dry_run_kas_arg(cfg, args.kas_yaml, args.overlay_source, args.extra_overlays)
    build_cmd = [exe, "build", kas_arg]
    if args.target:
        build_cmd += ["--target", args.target]
    if args.keep_going:
        build_cmd += ["--", "-k"]
    build_line = " ".join(shlex.quote(part) if " " in part else part for part in build_cmd)

    lines: list[str] = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        "",
        f"# Generated by: {generating_command}",
        f"# bsp_family: {cfg.bsp_family}",
        "",
        "# Environment",
        *_shell_export_lines(cfg, sync=args.sync),
        "",
        *(["# Sync step", *_sync_step_lines(cfg, kas_arg), ""] if args.sync else []),
        "# Build step",
        build_line,
        "",
    ]
    return "\n".join(lines)
