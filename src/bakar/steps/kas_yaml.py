"""Generate the kas YAML a build runs from.

Covers the topology-only generator, the meta-avocado and layer wrappers, the
repository reuse overlay and the ``kas dump`` that merges them. Split out of
:mod:`bakar.steps.kas_build`, which imports this module, so nothing here may
import ``kas_build``. Callers read these names through the module object, bound
as ``step_yaml`` because ``kas_yaml`` is the usual name of a kas file path, so a
test patches them here.
"""

from __future__ import annotations

import itertools
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import yaml

from bakar import build_layout, fmt, kas_errors, log_text
from bakar.bsp_detect import LayerRepo, layer_repo_of
from bakar.kas import KasGenOptions, write_yaml
from bakar.kas_errors import KasConfigError
from bakar.kas_read import KasYamlError, read_kas_yaml
from bakar.kas_wrapper import (
    layer_pin_text,
    layer_wrapper_text,
    meta_avocado_pin_text,
    meta_avocado_wrapper_text,
)
from bakar.release_workspace import (
    REPO_POLICY_ENV,
    REPO_POLICY_KAS,
    REPO_POLICY_REUSE,
    ReleaseRoutingError,
    parse_repo_policy,
)
from bakar.steps import kas_pins, repo_reuse
from bakar.steps.kas_overlay import (
    _MOLD_LAYER_NAME,
    materialize_cache_classify_layer,
    materialize_host_layer,
    materialize_layer,
    materialize_overlay,
    materialize_sccache_layer,
)
from bakar.worktree import meta_avocado_checkout

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from bakar.bsp_model import BspModel
    from bakar.config import BuildConfig
    from bakar.observability import RunLogger


def _setup_meta_avocado_build_dir(cfg: BuildConfig) -> None:
    """Create the build directory for Avocado OS builds.

    Idempotent: safe to call on every build invocation.
    """
    cfg.bsp_root.mkdir(parents=True, exist_ok=True)


def _pinned_checkout(cfg: BuildConfig, kas_yaml: Path) -> Path | None:
    """Return the meta-avocado checkout to pin by absolute path, or None.

    Set for a linked worktree or a checkout outside ``cfg.workspace``; None for
    the workspace's own clone (also through a symlinked workspace) and for an
    entry that is not inside a meta-avocado checkout.
    """
    checkout = meta_avocado_checkout(kas_yaml)
    if checkout is not None and checkout.resolve() != (cfg.workspace / "meta-avocado").resolve():
        return checkout
    return None


def _write_meta_avocado_wrapper(cfg: BuildConfig, kas_yaml: Path) -> Path:
    """Write a wrapper YAML that includes the machine YAML via repo reference.

    The wrapper is the single top-level file fed to ``kas dump``. It declares
    the entry YAML's own repo as a local repo so kas can resolve the
    ``repo: <name>`` include. The overlay is passed separately as
    the second colon-joined argument to ``kas dump`` (both wrapper and
    overlay live in ``bsp_root``, which shares the same git root, so
    the same-repo check passes).

    The entry YAML is usually inside meta-avocado itself, but it need not be: a
    build can start from a repo beside it that pulls the public config in with a
    cross-repo ``include``. That indirection is not a preference - kas rejects
    concatenating config files from two different repositories outright, so a
    config living in another repo cannot be appended to a meta-avocado one and
    has to be the entry point instead.

    Returns the wrapper path (``bsp_root/avocado-wrapper.yml``).
    """
    checkout = _pinned_checkout(cfg, kas_yaml)
    if checkout is not None:
        # A linked worktree, or a checkout outside the workspace the build
        # runs in (a routed release workspace): the relative ``path:
        # meta-avocado`` would resolve against KAS_WORK_DIR and name a
        # different clone, so pin meta-avocado to the checkout's absolute path.
        abs_wrapper = cfg.bsp_root / "avocado-wrapper.yml"
        abs_wrapper.write_text(meta_avocado_wrapper_text(checkout, kas_yaml), encoding="utf-8")
        return abs_wrapper
    abs_yaml = kas_yaml.resolve()
    repo_dir: Path | None = None
    for parent in [abs_yaml, *abs_yaml.parents]:
        if parent.name == "meta-avocado":
            repo_dir = parent
            break
    is_sibling_repo = False
    if repo_dir is None:
        # Look for the entry YAML in a repo checked out beside meta-avocado.
        # Anchored on meta-avocado's own parent rather than on cfg.workspace,
        # because the repos are not always directly under it - a manifest
        # checkout nests them one level down, in sources/.
        meta = cfg.workspace / "meta-avocado"
        if meta.is_dir():
            siblings = meta.resolve().parent
            for parent in abs_yaml.parents:
                if parent.parent == siblings:
                    repo_dir = parent
                    is_sibling_repo = True
                    break
    if repo_dir is None:
        raise KasConfigError(f"kas YAML {kas_yaml} is not inside a meta-avocado repository")
    repo_name = repo_dir.name
    yaml_in_repo = abs_yaml.relative_to(repo_dir)
    wrapper = cfg.bsp_root / "avocado-wrapper.yml"
    # kas defaults an omitted `layers:` key to {'': None} - the repo root as
    # an enabled bitbake layer, which then requires repo_root/conf/layer.conf.
    # meta-avocado always gets a real `layers:` mapping from whatever machine
    # YAML this wrapper includes, so the default is harmless there. A sibling
    # repo is only a build-invocation workspace hosting the entry YAML for
    # kas's cross-repo include - nothing else in the config graph declares
    # layers for it, so the default silently turns it into a bitbake layer
    # with no conf/layer.conf and bitbake fails to parse it.
    layers_line = "    layers: {}\n" if is_sibling_repo else ""
    wrapper.write_text(
        "header:\n"
        "  version: 16\n"
        "  includes:\n"
        f"    - repo: {repo_name}\n"
        f"      file: {yaml_in_repo.as_posix()}\n"
        "repos:\n"
        f"  {repo_name}:\n"
        f"    path: {repo_name}\n"
        f"{layers_line}",
        encoding="utf-8",
    )
    return wrapper


# The start of a new record in kas's log, which ends the lines of the one before.
_KAS_LOG_LINE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} ")
_FATAL_LINE = re.compile(r"^\s*(?:fatal|error):")  # git's own, lower case; kas records say ERROR
_REUSE_OVERLAY_YAML = "avocado-reuse.yml"
_PIN_YAML = "avocado-pin.yml"


def _write_meta_avocado_pin(cfg: BuildConfig, kas_yaml: Path) -> Path | None:
    """Write the file that re-pins meta-avocado to its checkout after every overlay.

    kas lets the last file win, so an overlay naming its own ``meta-avocado``
    repo would otherwise move the build off the checkout the wrapper pins.
    Only a checkout the wrapper pins by absolute path gets one; the workspace's
    own clone returns None and nothing is written.

    Returns its path relative to ``cfg.bsp_root``.
    """
    checkout = _pinned_checkout(cfg, kas_yaml)
    if checkout is None:
        return None
    (cfg.bsp_root / _PIN_YAML).write_text(meta_avocado_pin_text(checkout), encoding="utf-8")
    return Path(_PIN_YAML)


def _write_layer_wrapper(cfg: BuildConfig, layer: LayerRepo, dependency_path: Path) -> Path:
    """Write the wrapper ``kas dump`` starts from for a layer repository entry.

    ``dependency_path`` is the meta-avocado directory the classification chose
    (the workspace clone when frozen, the side checkout when side). The clone
    always exists here: reading the entry's pin needs it.
    Returns ``bsp_root/avocado-wrapper.yml``.
    """
    wrapper = cfg.bsp_root / "avocado-wrapper.yml"
    wrapper.write_text(layer_wrapper_text(layer, dependency_path), encoding="utf-8")
    return wrapper


def _write_layer_pin(cfg: BuildConfig, layer: LayerRepo) -> Path:
    """Write the file merged after every overlay that keeps the layer repository on its checkout.

    Returns its path relative to ``cfg.bsp_root``.
    """
    (cfg.bsp_root / _PIN_YAML).write_text(layer_pin_text(layer), encoding="utf-8")
    return Path(_PIN_YAML)


def _repo_policy(kas_yaml: Path) -> str:
    """Return the repository policy in effect for ``kas_yaml``.

    ``reuse`` needs the meta-avocado checkout to read the merged pins from. An
    entry with none (a sibling-repo entry, or a generated ``avocado-bakar.yml``
    rebuilt with the variable exported by hand) falls back to ``kas``.
    """
    try:
        policy = parse_repo_policy(os.environ.get(REPO_POLICY_ENV))
    except ReleaseRoutingError as exc:
        raise KasConfigError(str(exc)) from exc
    if policy != REPO_POLICY_REUSE:
        return REPO_POLICY_KAS
    if meta_avocado_checkout(kas_yaml) is None:
        print(
            f"repo policy reuse skipped for {kas_yaml}: not inside a meta-avocado checkout, using the kas policy",
            file=sys.stderr,
        )
        return REPO_POLICY_KAS
    return REPO_POLICY_REUSE


def _main_file_pins(
    cfg: BuildConfig, states: list[repo_reuse.RepoState], sync_kas: Path, extras: list[str]
) -> dict[str, str | None] | None:
    """The pins ``bakar sync <sync_kas>`` reads, when user overlays could make them differ from the build's.

    None when no user overlay is merged or no blocker is one sync could move,
    since the refusal then needs no comparison, and when the main file cannot
    be read alone, which leaves the refusal to withhold the sync advice.
    """
    if not extras or not any(repo_reuse.sync_can_fix(st) for st in repo_reuse.blocking(states)):
        return None
    checkout = meta_avocado_checkout(sync_kas)
    if checkout is None:
        return None
    try:
        # The dump probe_pins takes the sync's repositories from, without the release key it also reads.
        repos = kas_pins.read_merged_config(sync_kas, checkout=checkout).get("repos") or {}
    except ReleaseRoutingError:
        return None
    return {entry.name: entry.pin for entry in repo_reuse.pinned_entries(repos, cfg.workspace)}


def _write_reuse_overlay(
    cfg: BuildConfig,
    kas_yaml: Path,
    overlay_rels: list[Path],
    user_kas: Path | None = None,
    user_extras: Sequence[Path] = (),
) -> Path:
    """Write the overlay that keeps kas off the workspace's shared clones.

    ``overlay_rels`` are the overlays the dump merges after the wrapper, in
    order and relative to ``cfg.bsp_root``. The pins are classified from that
    same merge, since an overlay may add a repository or re-pin one.
    ``user_kas`` is the kas file the user named, which the refusal's repair
    line cites; ``kas_yaml`` may be the filtered copy of it. ``user_extras``
    are the user's own colon-joined overlays among ``overlay_rels``; bakar sync
    never reads them, so the refusal does not offer it when they re-pin a
    repository it could move.

    Returns its path relative to ``cfg.bsp_root``, ready for the dump's
    overlay list. Repositories that cannot be reused fail the build once, with
    every blocker in the one message.
    """
    checkout = meta_avocado_checkout(kas_yaml)
    if checkout is None:  # pragma: no cover - _repo_policy already fell back
        raise KasConfigError(f"kas YAML {kas_yaml} is not inside a meta-avocado checkout")
    try:
        # wrap_parent puts the probe's wrapper beside the build's own, so the
        # overlays' string includes resolve as they will in the real dump.
        merged = kas_pins.read_merged_config(
            kas_yaml,
            checkout=checkout,
            extra_files=[cfg.bsp_root / rel for rel in overlay_rels],
            wrap_parent=cfg.bsp_root,
        )
        states = repo_reuse.classify(merged.get("repos") or {}, cfg.workspace, pair_core_with_bitbake=True)
    except ReleaseRoutingError as exc:
        raise _pin_read_error(kas_yaml, exc) from exc

    def refusal(states: list[repo_reuse.RepoState]) -> str:
        # -w names this build's workspace: bare `bakar sync <kas>` resolves the
        # routed one, which differs after `bakar build -w /other <kas>`.
        sync_kas = user_kas or kas_yaml
        repair = shlex.join(["bakar", "sync", str(sync_kas), "-w", str(cfg.workspace)])
        extras = [str(p) for p in user_extras]
        return repo_reuse.render_refusal(
            states, repair=repair, extra_overlays=extras, main_pins=_main_file_pins(cfg, states, sync_kas, extras)
        )

    return _apply_reuse_states(cfg, states, refusal)


def _apply_reuse_states(
    cfg: BuildConfig, states: list[repo_reuse.RepoState], refusal: Callable[[list[repo_reuse.RepoState]], str]
) -> Path:
    """Refuse a build with a blocking state, else write the reuse overlay for ``states``.

    ``refusal`` renders the message for the blocked states. Shared by the
    meta-avocado and the layer repository paths. Returns the overlay's path
    relative to ``cfg.bsp_root``.
    """
    if repo_reuse.blocking(states):
        raise KasConfigError(refusal(states), whole=True)
    # Still under the workspace lock _build_kas_arg holds.
    for st in states:
        if st.name == "openembedded-core" and st.state == "side" and st.paired_bitbake is not None:
            try:
                repo_reuse.ensure_core_bitbake_link(st)
            except repo_reuse.RepoReuseError as exc:
                raise KasConfigError(str(exc)) from exc
            except OSError as exc:
                # EACCES, or a concurrent build creating the same link (EEXIST).
                raise KasConfigError(
                    f"cannot link openembedded-core's side checkout to the workspace's bitbake clone: "
                    f"{repo_reuse.printable(exc)}"
                ) from exc
    for st in states:
        if st.state == "side" and st.pin is not None:
            note = " (reused)" if st.side_exists else ""
            print(
                f"side checkout {repo_reuse.printable(st.name)} at {st.pin[:12]}: "
                f"{repo_reuse.printable(st.side_path)}{note}",
                file=sys.stderr,
            )
    overlay = cfg.bsp_root / _REUSE_OVERLAY_YAML
    overlay.write_text(repo_reuse.reuse_overlay_text(states, cfg.workspace), encoding="utf-8")
    return Path(_REUSE_OVERLAY_YAML)


def _classify_layer(
    cfg: BuildConfig, layer: LayerRepo, overlay_rels: list[Path]
) -> tuple[list[repo_reuse.RepoState], Path]:
    """Classify a layer entry's pinned repositories; return the states and where meta-avocado is declared.

    Reads the merged configuration through the read-only layer reader, so
    nothing is written under ``bsp_root`` and no shared clone is touched before
    the build either refuses or knows where each repository will live. The
    dependency is classified from the entry's own declaration: the reader
    declares it without a url, which would hide it from the classification.
    The returned path is the workspace clone when meta-avocado is frozen and its
    side checkout path when it is not at its pin. A missing clone never gets
    this far: the reader needs it to read the pin and refuses first.
    """
    try:
        merged = kas_pins.read_merged_config_layer(
            layer,
            cfg.workspace / "meta-avocado",
            extra_files=[cfg.bsp_root / rel for rel in overlay_rels],
            wrap_parent=cfg.bsp_root,
        )
    except ReleaseRoutingError as exc:
        raise _pin_read_error(layer.entry or cfg.bsp_root, exc) from exc
    repos = {name: entry for name, entry in (merged.get("repos") or {}).items() if name != "meta-avocado"}
    repos["meta-avocado"] = {**layer.dependency, "path": "meta-avocado"}
    states = repo_reuse.classify(repos, cfg.workspace, pair_core_with_bitbake=True)
    dependency_path = cfg.workspace / "meta-avocado"
    for st in states:
        if st.name == "meta-avocado" and st.state == "side" and st.side_path is not None:
            dependency_path = st.side_path
    return states, dependency_path


def _layer_refusal(cfg: BuildConfig, states: list[repo_reuse.RepoState]) -> str:
    # bakar sync reads meta-avocado kas files only, so a layer entry's blockers are fixed by hand.
    repair = f"git -C <clone> checkout <pin> in each clean clone listed above (workspace {cfg.workspace})"
    return repo_reuse.render_refusal(states, repair=repair)


def _layer_reuse_entry(kas_yaml: Path) -> LayerRepo | None:
    """Return the layer repository ``kas_yaml`` is an entry of when the reuse policy applies, else None.

    The policy is the one routing sets for a configured release workspace (or
    the caller set explicitly); under any other value the existing flow runs
    unchanged, so an explicit ``kas`` policy is honoured. A policy value that
    does not parse is left to the existing flow, which refuses it. Raises
    ``KasConfigError`` for an entry that is recognisably a layer entry but
    ambiguous or unreadable, since the build must not fall back to the kas
    policy for it.
    """
    if not build_layout.layer_reuse_applies(kas_yaml):
        return None
    try:
        return layer_repo_of(kas_yaml)
    except ReleaseRoutingError as exc:
        raise _pin_read_error(kas_yaml, exc) from exc


def _dump_layer_entry(cfg: BuildConfig, layer: LayerRepo, overlay_rel: Path, extra_overlay_rels: list[Path]) -> Path:
    """Run the build's ``kas dump`` for a layer entry in a release workspace, protected by the reuse overlay.

    Classification comes first and a build that cannot be classified refuses
    here, before any file is written and before kas runs; there is no fall
    back to the kas policy. The wrapper is written only once the dependency's
    location is known, and the pin is merged after the reuse overlay so no
    overlay can move the layer repository off its checkout. Everything runs
    under the workspace lock, which is held through the dump because the dump
    is where kas clones whatever classify found missing.
    """
    # Shared and process-long, so a sync cannot move a clone mid-build.
    repo_reuse.hold_workspace_in_use(cfg.workspace)
    with repo_reuse.workspace_lock(cfg.workspace):
        states, dependency_path = _classify_layer(cfg, layer, [overlay_rel, *extra_overlay_rels])
        reuse_rel = _apply_reuse_states(cfg, states, lambda blocked: _layer_refusal(cfg, blocked))
        wrapper = _write_layer_wrapper(cfg, layer, dependency_path)
        pin_rel = _write_layer_pin(cfg, layer)
        return _run_kas_dump(cfg, wrapper, overlay_rel, [*extra_overlay_rels, reuse_rel, pin_rel])


# Sections bakar itself writes into the generated YAML. Each run regenerates them from
# the current config (an overlay supplies a section only while its feature is on), so a
# copy inherited from an earlier dump can only ever be stale.
_BAKAR_OWNED_PREFIXES: tuple[tuple[str, str], ...] = (
    ("local_conf_header", "zz-bakar-"),
    ("repos", "meta-bakar-"),
    ("env", "BAKAR_"),
)
_FILTERED_ENTRY_YAML = ".avocado-entry.yml"


def _entry_without_bakar_sections(entry: Path) -> Path:
    """Return the kas entry to include, minus bakar-owned sections of a previous dump.

    ``kas dump`` writes ``<bsp_root>/avocado-bakar.yml``, and that file is itself a
    supported entry for the next run. Included verbatim, each dump inherits the one
    before it: switch mold on once and its ``zz-bakar-*`` block and ``meta-bakar-*``
    layer stay in the file, so turning it off in config changes nothing. Names with
    these prefixes are reserved for bakar; sections from meta-avocado or from a user
    overlay (``zz-local-*``) are kept, so a user overlay dropped from the command line
    still carries over from the previous dump.

    The filtered copy sits beside the entry (kas needs every config in one repository)
    and the caller removes it after the dump. A source entry, or a generated file that
    does not parse to a mapping, is returned as-is; kas parses with the same
    ``yaml.safe_load`` and reports it itself.
    """
    if entry.name != build_layout.GENERATED_BUILD_YAML:
        return entry
    try:
        data = read_kas_yaml(entry)
    except KasYamlError:
        return entry
    if not isinstance(data, dict):
        return entry
    for section, prefix in _BAKAR_OWNED_PREFIXES:
        entries = data.get(section)
        if isinstance(entries, dict):
            for key in [k for k in entries if str(k).startswith(prefix)]:
                del entries[key]
    filtered = entry.resolve().with_name(_FILTERED_ENTRY_YAML)
    filtered.write_text(yaml.dump(data, default_flow_style=False, sort_keys=False, indent=4), encoding="utf-8")
    return filtered


def _strip_branch_from_dump(dump_path: Path) -> None:
    """Remove ``branch:`` from repos that have a pinned ``commit:``.

    When both are present, kas validates that ``origin/<branch>`` contains
    the commit after a remote fetch. If the remote was
    rebased the hash is no longer reachable from the branch, failing the
    build even though the commit is locally present. Keeping only ``commit:``
    avoids that validation without changing the checkout target.
    """
    data = yaml.safe_load(dump_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("repos"), dict):
        return
    changed = False
    for repo in data["repos"].values():
        if isinstance(repo, dict) and repo.get("commit") and "branch" in repo:
            del repo["branch"]
            changed = True
    if changed:
        dump_path.write_text(
            yaml.dump(data, default_flow_style=False, sort_keys=False, indent=4),
            encoding="utf-8",
        )


def _dump_summary(head: str, lines: list[str]) -> str:
    """``head`` whole, then git's ``fatal:`` and ``error:`` lines, then the other ``lines``, in one bounded line."""
    fatal = [line for line in lines if _FATAL_LINE.match(line)]
    other = [line for line in lines if not _FATAL_LINE.match(line)]
    # Two entries, so a long command shares the room with the fatal line instead of pushing it out.
    # kas's long command line goes last, where the cut falls, so the reason below it survives.
    other.sort(key=lambda line: 'Command "' in line)
    entries = [entry for entry in (log_text.one_line(" ".join(part)) for part in (fatal, other)) if entry]
    body = log_text.join_bounded(entries, limit=log_text.MAX_LINE_CHARS - len(head) - 1, sep=" ")
    return f"{head} {body}"


def _kas_dump_error(command: str, result: subprocess.CompletedProcess[str]) -> KasConfigError:
    """The error for a failed ``command``: all of kas's standard error, summarised by its cause."""
    # Cleaned and masked before error_line cuts a long line, which could leave part of a password.
    lines = [fmt.mask_url_userinfo(log_text.clean_text(line)) for line in result.stderr.splitlines()]
    text = "\n".join(lines)
    head = f"{command} failed (exit {result.returncode}, phase: {kas_errors.classify(text)}):"
    at = next((i for i, line in enumerate(lines) if log_text.error_line(line)), None)
    if at is None:
        last = next((line for line in reversed(lines) if line.strip()), "")
        parts = [line for line in lines if _FATAL_LINE.match(line)] or [last]
    else:
        parts = [log_text.error_line(lines[at]) or ""]
        # Looked at on the whole line: error_line cuts a long command, colon and all.
        if lines[at].rstrip().endswith(":"):
            # kas puts the reason of a failed command or schema check on the lines below.
            parts += itertools.takewhile(lambda line: not _KAS_LOG_LINE.match(line), lines[at + 1 :])
    return KasConfigError(f"{head}\n{text}", summary=_dump_summary(head, parts))


def _pin_read_error(kas_file: Path, exc: ReleaseRoutingError) -> KasConfigError:
    """The error for a failed read of the pins, its summary led by the cause."""
    message = str(exc)
    # The summary names the kas file once, so its path does not take the cause's room.
    # Masked before join_bounded shortens it: a cut inside a password drops the ``@`` the mask needs.
    lines = [
        fmt.mask_url_userinfo(log_text.clean_text(line.replace(str(kas_file), kas_file.name)))
        for line in message.splitlines()
    ]
    if lines:
        _, failed, cause = lines[0].partition(" failed: ")
        lines[0] = cause if failed else lines[0]
    return KasConfigError(message, summary=_dump_summary(f"kas file {kas_file.name};", lines))


def _run_kas_dump(
    cfg: BuildConfig,
    wrapper: Path,
    overlay_rel: Path,
    extra_overlay_rels: list[Path] | None = None,
) -> Path:
    """Run ``kas dump`` on wrapper + overlay and write the resolved output.

    The overlay is the second colon-joined argument; both wrapper and
    overlay live in ``bsp_root`` (same git root as the peridio workspace),
    so kas's same-repo check passes. Runs with ``KAS_WORK_DIR=cfg.workspace``
    so ``path: meta-avocado`` and sibling repos resolve against ``sources/``.

    The dump output is a self-contained YAML: no ``header.includes``, all
    repos pinned by commit, overlay content merged in. The build never
    needs to do include resolution or access overlay files directly.

    For a meta-avocado checkout outside the workspace, the caller passes the
    pin file (``avocado-pin.yml``) as the last extra, after the reuse overlay,
    so no overlay can move meta-avocado off that checkout.

    Returns the dump file path (``bsp_root/avocado-bakar.yml``).
    """
    env = {**os.environ, "KAS_WORK_DIR": str(cfg.workspace)}
    kas_files = f"{wrapper.name}:{overlay_rel.as_posix()}"
    for extra in extra_overlay_rels or []:
        kas_files += f":{extra.as_posix()}"
    result = subprocess.run(  # pragma: no cover
        ["kas", "dump", kas_files],
        cwd=str(cfg.bsp_root),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    dump = cfg.bsp_root / build_layout.GENERATED_BUILD_YAML
    if result.returncode == 0:
        dump.write_text(result.stdout, encoding="utf-8")
        _strip_branch_from_dump(dump)
        return dump

    # Remote branch was rebased: the commit hash in the YAML is no longer
    # reachable from origin/<branch> even though it is present locally.
    # kas validates against the remote tracking ref, so the checkout step
    # fails. Retry skipping that validation - all repos are locally present.
    # Never under the reuse policy (the reuse overlay is in the stack): the
    # workspace is shared, and skipping the checkout step there would hide a
    # clone kas cannot place at its pin.
    _git_state_markers = ("does not contain commit", "no such remote ref")
    reuse = Path(_REUSE_OVERLAY_YAML) in (extra_overlay_rels or [])
    if not reuse and any(m in result.stderr for m in _git_state_markers):
        retry = subprocess.run(  # pragma: no cover
            ["kas", "dump", "--skip", "repos_checkout", kas_files],
            cwd=str(cfg.bsp_root),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if retry.returncode == 0:
            dump.write_text(retry.stdout, encoding="utf-8")
            _strip_branch_from_dump(dump)
            return dump
        raise _kas_dump_error("kas dump --skip repos_checkout", retry)

    raise _kas_dump_error("kas dump", result)


def _resolve_user_yaml(cfg: BuildConfig, kas_yaml: Path) -> Path:
    """Return ``kas_yaml`` as a path relative to ``cfg.bsp_root``.

    kas resolves the YAML relative to ``KAS_WORK_DIR`` (= ``bsp_root``), so a
    YAML living outside that subtree cannot be found. Reject those inputs with
    a clear error rather than letting kas fail with an opaque
    "config file not found" message.

    meta-avocado exception: the YAML lives inside the ``meta-avocado``
    source tree, which is accessible from ``bsp_root`` via the
    ``meta-avocado`` symlink created by :func:`_setup_meta_avocado_build_dir`.
    For those builds the relative path is derived via that symlink
    (e.g. ``meta-avocado/kas/machine/qemux86-64.yml``) so kas can resolve it.
    """
    abs_path = kas_yaml.resolve()
    try:
        return abs_path.relative_to(cfg.bsp_root)
    except ValueError as exc:
        if cfg.is_meta_avocado:
            # Walk up from the YAML to find the meta-avocado boundary,
            # then express the path via the symlink in bsp_root.
            for parent in [abs_path, *abs_path.parents]:
                if parent.name == "meta-avocado":
                    return Path("meta-avocado") / abs_path.relative_to(parent)
        raise KasConfigError(
            f"kas YAML {abs_path} is outside bsp_root {cfg.bsp_root}; "
            f"copy it under {cfg.bsp_root}/ (e.g. as {cfg.bsp_root}/my-build.yml) and re-run."
        ) from exc


def regenerate_yaml(cfg: BuildConfig, log: RunLogger, *, bsp: BspModel) -> None:
    """Run the topology-only kas YAML generator, writing to ``cfg.default_kas_yaml``."""
    log.step_start("gen_kas", target=cfg.image)
    output = cfg.default_kas_yaml
    opts = KasGenOptions(
        manifest=cfg.manifest_path,
        bblayers=cfg.bblayers_conf if cfg.bblayers_conf.is_file() else None,
        machine=cfg.machine,
        distro=cfg.distro,
        target=cfg.image,
        output=output,
        workspace=cfg.workspace,
        template=bsp.kas_template,
        skip_manifest=(bsp.manifest_kind != "repo-xml"),
    )
    try:
        write_yaml(opts)
    except KasConfigError as exc:
        log.step_fail("gen_kas", reason="kas-config", error=exc.summary)
        raise
    log.step_ok("gen_kas", yaml=str(output))
    artifact = f"{cfg.resolved_tmpdir}/deploy/images/{cfg.machine}/{cfg.image}-{cfg.machine}.wic"
    # stderr, not stdout: this is a human-facing announcement, and stdout is
    # reserved for machine-readable payloads a caller can pipe. See
    # ``commands/_app.py`` for the full rationale.
    sys.stderr.write(f"INFO     artifact: {artifact}\n")
    sys.stderr.flush()


def _build_kas_arg(
    cfg: BuildConfig,
    kas_yaml: Path,
    overlay_source: Path,
    extra_overlays: list[Path] | None = None,
    warn: Callable[[str], object] | None = None,
) -> str:
    """Resolve the kas YAML + overlay colon-arg, handling the meta-avocado wrapper path.

    ``warn`` goes to every :func:`materialize_overlay` call, which reports a
    failed cluster probe through it.
    """
    # The cache-classify overlay is the one unconditional entry in
    # _tuning_extra_overlays - every build references it, so materialize it
    # unconditionally too, unlike the two gated layers below.
    materialize_cache_classify_layer(cfg)
    # The sccache overlay references the meta-bakar-sccache layer by a relative
    # repos path; materialize it under .bakar/ so kas can resolve and inherit it.
    if cfg.use_sccache_dist:
        materialize_sccache_layer(cfg)
    materialize_host_layer(cfg)
    # The mold overlay references the meta-bakar-mold layer by a relative repos
    # path; materialize it under .bakar/ so kas can resolve and inherit it.
    if cfg.mold:
        materialize_layer(cfg, _MOLD_LAYER_NAME)
    layer = _layer_reuse_entry(kas_yaml)
    if layer is not None:
        _setup_meta_avocado_build_dir(cfg)
        overlay_rel = materialize_overlay(cfg, overlay_source, warn=warn)
        extra_overlay_rels = [materialize_overlay(cfg, p, warn=warn) for p in extra_overlays or []]
        return str(_dump_layer_entry(cfg, layer, overlay_rel, extra_overlay_rels))
    if cfg.is_meta_avocado:
        _setup_meta_avocado_build_dir(cfg)
        overlay_rel = materialize_overlay(cfg, overlay_source, warn=warn)
        extra_overlay_rels = [materialize_overlay(cfg, p, warn=warn) for p in extra_overlays or []]
        entry = _entry_without_bakar_sections(kas_yaml)
        try:
            wrapper = _write_meta_avocado_wrapper(cfg, entry)
            pin = _write_meta_avocado_pin(cfg, entry)
            pin_rels = [pin] if pin is not None else []
            if _repo_policy(entry) == REPO_POLICY_REUSE:
                # Shared and process-long, so a sync cannot move a clone mid-build.
                repo_reuse.hold_workspace_in_use(cfg.workspace)
                # Held through the dump, because the dump is where kas clones
                # whatever classify found missing.
                with repo_reuse.workspace_lock(cfg.workspace):
                    # The probe merges its own pin, so the stack goes in without ours.
                    stack = [overlay_rel, *extra_overlay_rels]
                    bundled = build_layout._overlay_dir().resolve()
                    user_extras = [p for p in extra_overlays or [] if not p.resolve().is_relative_to(bundled)]
                    extra_overlay_rels.append(_write_reuse_overlay(cfg, entry, stack, kas_yaml, user_extras))
                    dump = _run_kas_dump(cfg, wrapper, overlay_rel, [*extra_overlay_rels, *pin_rels])
            else:
                dump = _run_kas_dump(cfg, wrapper, overlay_rel, [*extra_overlay_rels, *pin_rels])
        finally:
            if entry != kas_yaml:
                entry.unlink(missing_ok=True)
        return str(dump)
    kas_yaml_rel = _resolve_user_yaml(cfg, kas_yaml)
    overlay_rel = materialize_overlay(cfg, overlay_source, warn=warn)
    if extra_overlays:
        extra_rels = [materialize_overlay(cfg, p, warn=warn) for p in extra_overlays]
        return ":".join([str(kas_yaml_rel), str(overlay_rel), *[str(r) for r in extra_rels]])
    return f"{kas_yaml_rel}:{overlay_rel}"
