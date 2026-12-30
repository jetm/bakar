"""bakar lock subcommand - pin floating layer SHAs to exact commits."""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Annotated

import typer
import yaml

import bakar.commands._app as _state
from bakar import build_layout
from bakar.atomic_write import atomic_write_text
from bakar.commands._app import app, console
from bakar.commands._helpers import (
    WorkspaceOption,
    _combine_overlays_with_tuning,
    _normalize_dispatch,
    _overlay_for,
    _resolve_workspace,
    resolve_global_config,
)
from bakar.config import BSPSpec, BuildConfig, ResolveRequest
from bakar.fmt import neutralize
from bakar.kas_read import KasYamlError, read_kas_yaml
from bakar.observability import RunLogger
from bakar.pin_state import kas_lockfile_name
from bakar.steps import kas_shell
from bakar.steps.kas_build import KasBuildContext


def _read_mapping(path: Path) -> dict:
    """Return the content of the kas file ``path``; raise ``KasYamlError`` when it holds no mapping."""
    config = read_kas_yaml(path)
    if not isinstance(config, dict):
        raise KasYamlError(f"{path}: not a kas configuration mapping")
    return config


def _override_repos(config: dict) -> dict:
    """Return ``overrides.repos`` of a kas file's content, or ``{}`` when it has none."""
    overrides = config.get("overrides")
    repos = overrides.get("repos") if isinstance(overrides, dict) else None
    return repos if isinstance(repos, dict) else {}


def _floating_repos(stack: dict) -> set[str]:
    """Return the repositories a merged kas configuration leaves without a commit, the ones a lockfile may pin."""
    repos = stack.get("repos")
    held = _override_repos(stack)
    return {
        name
        for name, entry in (repos.items() if isinstance(repos, dict) else ())
        if isinstance(entry, dict) and entry.get("url") and not entry.get("commit") and name not in held
    }


def _merge_lockfile(source: Path, generated: Path, target: Path) -> list[str]:
    """Move the pins of ``source`` into ``target`` and remove ``source``; return the pins left out.

    ``generated`` is the merged configuration kas locked, which already carries
    the pins of ``target``: kas writes only what they do not cover, so
    ``target`` is extended, not replaced. A pin of a repository that is not
    floating there comes from a lock of another stack, and in ``target`` it
    would override a commit the user's files give.
    """
    locked = _read_mapping(source)
    pins = _override_repos(locked)
    floating = _floating_repos(_read_mapping(generated))
    valid = {name: pin for name, pin in pins.items() if name in floating}
    if valid:
        kept = _read_mapping(target) if target.exists() else {"header": locked.get("header")}
        overrides = kept.get("overrides") or {}
        merged = {**kept, "overrides": {**overrides, "repos": {**_override_repos(kept), **valid}}}
        # kas parses a .json lockfile with a JSON parser.
        text = (
            json.dumps(merged, indent=4) + "\n"
            if target.suffix == ".json"
            else yaml.safe_dump(merged, sort_keys=False, indent=4)
        )
        atomic_write_text(target, text)
    source.unlink()
    return sorted(str(name) for name in pins if name not in valid)


def _move_lockfile_beside_kas_yaml(cfg: BuildConfig) -> None:
    """Put the lockfile kas wrote for the generated YAML beside the kas file the user named.

    A meta-avocado or layer entry is locked through the generated YAML in the
    build directory, so kas names the lockfile after that file. kas looks for
    an included file's lockfile beside the file itself, with links resolved.
    """
    generated = cfg.bsp_root / build_layout.GENERATED_BUILD_YAML
    source = generated.with_name(kas_lockfile_name(generated))
    kas_yaml = cfg.kas_yaml.resolve()
    if cfg.bsp_family != "generic" or kas_yaml.parent == cfg.bsp_root.resolve() or not source.is_file():
        return
    target = kas_yaml.with_name(kas_lockfile_name(kas_yaml)).resolve()
    try:
        left_out = _merge_lockfile(source, generated, target)
    except (OSError, KasYamlError) as exc:
        console.print(
            f"[red]cannot move the lockfile beside the kas file:[/] {neutralize(exc)}; "
            f"it stays at {neutralize(source)}",
            soft_wrap=True,
            emoji=False,
        )
        raise typer.Exit(code=1) from None
    if left_out:
        console.print(
            f"left out pins of repositories this kas file does not leave floating: {neutralize(', '.join(left_out))}",
            soft_wrap=True,
            emoji=False,
        )
    if target.is_file():
        console.print(f"lockfile: {neutralize(target)}", soft_wrap=True, highlight=False, emoji=False)


def _set_aside_leftover_lockfile(cfg: BuildConfig) -> tuple[Path, Path] | None:
    """Rename a lockfile already in the build directory, which `kas lock` would read as its own.

    A lock run moves its lockfile away, so one found there is from an earlier
    version or a failed move, and its pins would pass into the new lockfile.
    """
    generated = cfg.bsp_root / build_layout.GENERATED_BUILD_YAML
    source = generated.with_name(kas_lockfile_name(generated))
    if cfg.bsp_family != "generic" or cfg.kas_yaml.resolve().parent == cfg.bsp_root.resolve() or not source.is_file():
        return None
    aside = source.with_name(f"{source.name}.old")
    source.replace(aside)
    console.print(
        f"set aside a leftover lockfile, its pins are not used: {neutralize(aside)}",
        soft_wrap=True,
        highlight=False,
        emoji=False,
    )
    return source, aside


@app.command("lock")
def lock(
    kas_yaml: Annotated[
        Path | None,
        typer.Argument(
            exists=False,
            help="Optional kas YAML (BYO); resolves the workspace next to it.",
        ),
    ] = None,
    manifest: Annotated[
        str | None,
        typer.Option("--manifest", "-f", help="Manifest filename used to dispatch BSP family"),
    ] = None,
    workspace: WorkspaceOption = None,
    output: Annotated[
        Path | None,
        typer.Option(
            "--output",
            "-o",
            help="Write the pinned manifest here instead of the default location (NXP only).",
        ),
    ] = None,
) -> None:
    """Pin every floating layer revision to an exact commit.

    NXP manifest workspaces wrap `repo manifest -r` to write a SHA-pinned
    manifest XML (to `--output` when given, else `<bsp_root>/pinned-manifest.xml`).
    BYO and bbsetup/TI workspaces wrap `kas lock`. The lockfile is written next to the
    kas YAML under that YAML's name with `.lock` before the suffix
    (`my-project.yml` gives `my-project.lock.yml`), also for a meta-avocado kas file.
    """
    family, bsp, kas_yaml, manifest = _normalize_dispatch(kas_yaml, manifest)
    ws = _resolve_workspace(workspace, kas_yaml=kas_yaml, family=family)
    cfg = resolve_global_config(
        ResolveRequest(
            workspace=ws,
            bsp_family=family,
            spec=BSPSpec(manifest=manifest),
            kas_yaml=kas_yaml,
            user_config=_state._USER_CONFIG,
        )
    )

    if bsp is not None and bsp.manifest_kind == "repo-xml":
        out = (output if output is not None else cfg.bsp_root / "pinned-manifest.xml").resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            ["repo", "manifest", "-r", "-o", str(out)],
            cwd=cfg.bsp_root,
            check=False,
        )
        raise typer.Exit(code=proc.returncode)

    overlay_source = _overlay_for(bsp)
    leftover = _set_aside_leftover_lockfile(cfg)
    rc = None
    # lock is not a build: use an ephemeral run dir so it does not leave a
    # bogus build/runs/<ts>/ entry that `report`/`triage` would surface.
    with tempfile.TemporaryDirectory() as runs_tmp, RunLogger(runs_dir=Path(runs_tmp)) as log:
        kas_ctx = KasBuildContext(
            cfg, log, cfg.kas_yaml, overlay_source, extra_overlays=_combine_overlays_with_tuning([], cfg)
        )
        try:
            rc = kas_shell.run_kas_subcommand(
                kas_ctx,
                kas_shell.KasSubcommand(subcommand="lock", extra_args=[]),
            )
        except FileNotFoundError:
            console.print("[red]kas not found[/]; install kas and put it on PATH")
            raise typer.Exit(code=2) from None
        finally:
            # No new lockfile was written, so later builds still need the old pins.
            if rc != 0 and leftover is not None:
                leftover[1].replace(leftover[0])
    if rc == 0:
        _move_lockfile_beside_kas_yaml(cfg)
    raise typer.Exit(code=rc)
