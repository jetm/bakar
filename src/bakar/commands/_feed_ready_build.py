"""Feed-ready build helpers: option guards, the overlay file and the narrowing probe.

``bakar build --feed-recipe`` narrows an avocado-distro build to the named
recipes. These helpers refuse option combinations that would misrepresent a
narrowed build, write the narrowing overlay, and prove through a probe query
that the layer honored it before any build time is spent.

Imported by ``bakar.commands.bitbake`` and ``bakar.commands._build_flavors``, so
it must not import either.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import typer

from bakar import log_text
from bakar.feed.ready import (
    FeedReadyError,
    FeedSelection,
    judge,
    overlay_name,
    overlay_text,
    parse_probe,
    probe_command,
)
from bakar.kas_errors import KasConfigError
from bakar.steps.kas_build import KasBuildContext
from bakar.steps.kas_shell import ShellCapture, run_shell_capture

if TYPE_CHECKING:
    from bakar.config import BuildConfig

# devtool-debt: the narrowing is checked by a separate probe query, which adds one
# recipe parse (about 2 minutes on pc2) before every feed-ready build.
# Ceiling: a narrowed build of a few minutes, where the parse is a visible share.
# Upgrade trigger: users minding the parse; upgrade to a check inside the build's
# own parse through a materialized bakar layer.
PROBE_TIMEOUT_S = 900.0

_STEP = "feed_ready"


def feed_recipe_refusal(
    *,
    feed: bool,
    cve: bool,
    sbom: bool,
    target: str | None,
    image: str | None,
    dry_run_script: bool,
    multi_release_preset: bool,
    kas_task: str | None,
    avocado_build: bool,
) -> str | None:
    """Return the first reason ``--feed-recipe`` cannot combine with the other options, else None."""
    if feed:
        return (
            "--feed-recipe cannot be used with --feed: a narrowed build holds only the named recipes, "
            "so publish it as a delta with `bakar feed refresh` rather than into the shared channel"
        )
    if cve:
        return "--feed-recipe cannot be used with --cve: a feed report needs the full feed"
    if sbom:
        return "--feed-recipe cannot be used with --sbom: a feed report needs the full feed"
    if target:
        return "--feed-recipe cannot be used with --target: the feed-ready build owns the target"
    if image:
        return "--feed-recipe cannot be used with --image: the feed-ready build owns the target"
    if dry_run_script:
        return "--feed-recipe cannot be used with --dry-run-script: the script would not carry the narrowing check"
    if multi_release_preset:
        return "--feed-recipe cannot be used with a multi-release preset: the narrowing applies to one release"
    if kas_task not in (None, "", "build"):
        return f"--feed-recipe cannot be used with KAS_TASK={kas_task}: only a build task is narrowed"
    if not avocado_build:
        return (
            "--feed-recipe needs a meta-avocado kas file or a layer entry: "
            "the narrowing variables exist only in avocado builds"
        )
    return None


def write_overlay(cfg: BuildConfig, selection: FeedSelection) -> Path:
    """Write the narrowing overlay into the build directory and return its path.

    It is not written under ``.bakar/overlays/``: a same-named source there would
    collide with the copy ``materialize_overlay`` makes. The build directory is
    created here because the first build of a machine, or of a new linked
    worktree, has none yet and kas setup only creates it later.
    """
    path = cfg.bsp_root / overlay_name(selection)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(overlay_text(selection), encoding="utf-8")
    return path


@dataclass(frozen=True)
class NarrowingResult:
    """Outcome of the narrowing check: a refusal reason, or the release codename."""

    refusal: str | None
    codename: str | None


PROBE_LOG_NAME = "feed-ready-probe.log"
PROBE_ERR_NAME = "feed-ready-probe.err"


def probe_capture_hint(run_dir: Path) -> str:
    """Name the probe's captured output files; they hold the codename a publish-pair refusal rests on."""
    return f"see {run_dir / PROBE_LOG_NAME} and {run_dir / PROBE_ERR_NAME}"


def verify_narrowing(
    kas_ctx: KasBuildContext,
    selection: FeedSelection,
    *,
    runner: Callable[[KasBuildContext, str, ShellCapture], int] = run_shell_capture,
    timeout: float = PROBE_TIMEOUT_S,
) -> NarrowingResult:
    """Prove avocado-distro waits on exactly ``selection`` and record it in the run.

    Never falls back to an unchecked build: every failure is returned as a
    refusal naming its cause and the capture file. The probe's capture logs no
    step events of its own, so a failed check leaves exactly one failed step.
    """
    log = kas_ctx.log
    log.step_start(_STEP)
    run_dir = log.run_dir
    out_path = run_dir / PROBE_LOG_NAME
    err_path = run_dir / PROBE_ERR_NAME

    def refuse(cause: str, summary: str | None = None) -> NarrowingResult:
        captured = f"see {out_path} and {err_path}"
        message = f"the narrowing check failed: {cause} ({captured}); nothing was built"
        # The run record takes one line; the paths are appended after the collapse so they stay verbatim.
        recorded = f"{log_text.one_line(summary or cause)} ({captured})"
        log.step_fail(_STEP, reason="narrowing check failed", error=recorded)
        return NarrowingResult(message, None)

    capture = ShellCapture(
        stdout_path=out_path,
        stderr_path=err_path,
        env_overrides={"SHELL": "/bin/bash"},
        timeout=timeout,
        isolate_process_group=True,
        emit_events=False,
    )
    try:
        code = runner(kas_ctx, probe_command(), capture)
    # RuntimeError covers a held workspace lock and the missing-buildtools/bitbake errors.
    except (OSError, RuntimeError, subprocess.TimeoutExpired, typer.Exit) as exc:
        short = exc.summary if isinstance(exc, KasConfigError) else exc
        return refuse(f"{type(exc).__name__}: {exc}", f"{type(exc).__name__}: {short}")
    if code != 0:
        return refuse(f"the probe exited with status {code}")
    try:
        facts = parse_probe(out_path.read_text(errors="replace"))
        reason = judge(selection, facts)
    except OSError as exc:
        return refuse(f"cannot read the probe output: {exc}")
    except FeedReadyError as exc:
        return refuse(str(exc))
    if reason is not None:
        return refuse(reason)
    try:
        log.feed_ready(selection.names, facts.codename)
    except OSError as exc:
        return refuse(str(exc))
    log.step_ok(_STEP, entries=len(selection.names))
    return NarrowingResult(None, facts.codename)
