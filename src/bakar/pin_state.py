"""Unified pin-state reading across the three bakar workspace families.

Pins are expressed differently per family:

- **NXP**: a SHA-pinned ``repo`` manifest XML. Pins are read via
  :func:`bakar.workspace.parse_manifest_pins`.
- **Qualcomm**: a ``repo`` manifest whose pins sit in included files, so they are
  read from what ``repo manifest`` prints with the includes resolved.
- **TI**: an ``oe-layertool`` ``.txt`` config, whose lines name a source and a ref.
- **BYO/bbsetup**: the kas lockfile ``kas lock`` writes (YAML, or JSON) whose
  ``overrides.repos.<name>.commit`` fields carry the pinned SHA. When no lockfile is
  present, the pin falls back to each cloned source's current git ``HEAD``.

This module keeps the family branch in one tested place so ``drift`` and
``changelog`` stay thin wrappers over :func:`read_pins`. Commit distances reuse
the best-effort ``git rev-list --count`` logic already in
:mod:`bakar.manifest_diff`.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import PurePath
from typing import TYPE_CHECKING

import yaml
from defusedxml import ElementTree as ET  # noqa: N817 - ET for ElementTree is the established convention

from bakar.fmt import mask_url_userinfo
from bakar.gitutil import git_stdout, run_git
from bakar.log_text import excerpt_line
from bakar.manifest_diff import _rev_list_count
from bakar.workspace import ManifestReadError, parse_manifest_pins, read_repo_manifest_include

if TYPE_CHECKING:
    from pathlib import Path

# Families that resolve pins from a manifest (XML for NXP and Qualcomm, a layer config for TI);
# everything else reads a kas lockfile (with a git-HEAD fallback).
MANIFEST_PIN_FAMILIES = frozenset({"nxp", "qcom", "ti"})

_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
# The lines oe-layertool-setup.sh takes as settings; the last two can hold commas like a source line.
_TI_SETTING_RE = re.compile(r"OECORE.*=|BITBAKE.*=|LOCALCONF:|MOTD:")
# It parses XML and reads git config, no network; bounded for a stalled mount.
_REPO_MANIFEST_TIMEOUT = 60

# Subdirectories scanned for cloned source repos, mirroring
# ``layers.discover_source_repos``.
_SOURCE_ROOTS = ("sources", "layers")

# Older name for a kas lockfile, still read as a fallback.
LEGACY_LOCKFILE_NAME = "kas.lock"

_LOCKFILE_SUFFIXES = (".lock.yml", ".lock.yaml", ".lock.json")


def kas_lockfile_name(kas_yaml: Path) -> str:
    """Return the lockfile name ``kas lock`` writes for ``kas_yaml``.

    kas inserts ``.lock`` before the suffix and drops the directories, so
    ``my-project.yml`` gives ``my-project.lock.yml``.
    """
    return kas_yaml.stem + ".lock" + kas_yaml.suffix


def is_kas_lockfile_name(name: str) -> bool:
    """Return True for a bare file name of the form ``<name>.lock.yml|yaml|json``."""
    if "/" in name:
        return False
    return any(name.endswith(suffix) and len(name) > len(suffix) for suffix in _LOCKFILE_SUFFIXES)


def _first_line(exc: Exception) -> str:
    # A YAML parser error opens with its context ("while parsing a flow node"); the fault is in problem.
    if isinstance(exc, yaml.MarkedYAMLError) and exc.problem:
        where = f" (line {exc.problem_mark.line + 1})" if exc.problem_mark else ""
        return exc.problem.splitlines()[0] + where
    lines = str(exc).splitlines()
    return lines[0] if lines else type(exc).__name__


def _pins_from_repos(repos: object, *, lockfile: str) -> dict[str, str]:
    pins: dict[str, str] = {}
    if isinstance(repos, dict):
        for name, entry in repos.items():
            if isinstance(entry, dict):
                commit = entry.get("commit")
                if isinstance(commit, str) and commit:
                    # Pins become git arguments, where a leading "-" is an option.
                    if commit.startswith("-"):
                        raise ValueError(
                            f"kas lockfile {lockfile}: the commit of {name!r} is {commit!r}; "
                            "a commit cannot begin with '-'"
                        )
                    pins[name] = commit
    return pins


def parse_kas_lockfile_text(text: str, *, name: str) -> dict[str, str]:
    """Return ``{<repo name>: <commit sha>}`` from kas lockfile text.

    ``name`` is the file's path as a string, or its name inside a git tree:
    its suffix picks the format and it appears in error messages. A ``.yml``
    or ``.yaml`` name is read as YAML with the pins under ``overrides.repos``
    (what ``kas lock`` writes). Any other name is read as JSON, then as YAML,
    and may carry pins under ``overrides.repos`` or the older top-level
    ``repos`` key; ``overrides.repos`` wins for a repository named in both.
    Repos without a ``commit`` field are skipped.

    Raises:
        ValueError: when the text is not valid JSON/YAML, holds no mapping
            of repositories in a supported place, or a commit begins with
            ``-``.
    """
    yaml_only = PurePath(name).suffix in (".yml", ".yaml")
    if yaml_only:
        try:
            raw = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ValueError(f"invalid YAML in kas lockfile {name}: {_first_line(exc)}") from exc
    else:
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as json_exc:
            try:
                raw = yaml.safe_load(text)
            except yaml.YAMLError as exc:
                raise ValueError(f"invalid JSON in kas lockfile {name}: {_first_line(json_exc)}") from exc

    overrides = raw.get("overrides") if isinstance(raw, dict) else None
    override_repos = overrides.get("repos") if isinstance(overrides, dict) else None
    legacy_repos = None if yaml_only or not isinstance(raw, dict) else raw.get("repos")
    if not isinstance(override_repos, dict) and not isinstance(legacy_repos, dict):
        expected = "'overrides.repos'" if yaml_only else "'overrides.repos' or a top-level 'repos'"
        raise ValueError(  # noqa: TRY004 - callers catch ValueError for every bad lockfile
            f"kas lockfile {name} has no {expected} mapping; "
            "expected {'overrides': {'repos': {<name>: {'commit': <sha>}}}}"
        )

    return {**_pins_from_repos(legacy_repos, lockfile=name), **_pins_from_repos(override_repos, lockfile=name)}


def parse_kas_lockfile(path: Path) -> dict[str, str]:
    """Return ``{<repo name>: <commit sha>}`` from a kas lockfile.

    The file is the YAML ``kas lock`` writes (pins under ``overrides.repos``)
    or JSON; see :func:`parse_kas_lockfile_text` for the accepted shapes.

    Raises:
        ValueError: when the file cannot be read, holds no pins mapping, or
            pins a commit that begins with ``-``.
    """
    try:
        text = path.read_text()
    except OSError as exc:
        raise ValueError(f"cannot read kas lockfile {path}: {exc}") from exc
    return parse_kas_lockfile_text(text, name=str(path))


def _git_head(checkout: Path) -> str | None:
    """Return the resolved ``HEAD`` SHA of a checkout, or None on failure."""
    if not checkout.is_dir():
        return None
    out = run_git(["git", "-C", str(checkout), "rev-parse", "HEAD"])
    if out is None or out.returncode != 0:
        return None
    sha = out.stdout.strip()
    return sha or None


def _git_head_pins(workspace: Path) -> dict[str, str]:
    """Return ``{<repo name>: <HEAD sha>}`` for every cloned source repo.

    Scans ``workspace/sources`` then ``workspace/layers`` for immediate
    subdirectories that are git repos, mirroring
    :func:`bakar.layers.discover_source_repos`. Never raises: an unreadable
    directory or a repo whose ``HEAD`` cannot be resolved is skipped.
    """
    pins: dict[str, str] = {}
    for root_name in _SOURCE_ROOTS:
        root = workspace / root_name
        if not root.is_dir():
            continue
        try:
            entries = list(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.name in pins:
                continue
            if not entry.is_dir() or not (entry / ".git").exists():
                continue
            sha = _git_head(entry)
            if sha is not None:
                pins[entry.name] = sha
    return pins


def _strip_path_prefix(key: str) -> str:
    """Return the bare repo name from a manifest pin key.

    Manifest pins use keys like ``"sources/meta-imx"``; stripping the leading
    path component gives the bare name that matches the checkout directory
    under ``sources/`` or ``layers/``.
    """
    return key.split("/", 1)[-1]


def _normalize_pin_keys(pins: dict[str, str], *, is_manifest: bool) -> dict[str, str]:
    """Return ``{bare_name: sha}`` from a raw pins dict.

    Manifest pins carry a leading path component (``"sources/meta-imx"``), which
    is dropped; the rest of a deeper path is kept. Lockfile, git-HEAD and TI
    config pins already use bare names, so they come out unchanged.
    """
    if is_manifest:
        return {_strip_path_prefix(k): v for k, v in pins.items()}
    return dict(pins)


def _repo_failure(stderr: str) -> str:
    """Return the ``fatal:`` or ``error:`` line of repo's stderr, else its last line, safe to print."""
    lines = [line for line in stderr.splitlines() if line.strip()]
    cause = next((line for line in lines if line.startswith(("fatal:", "error:"))), lines[-1] if lines else "")
    return excerpt_line(mask_url_userinfo(cause))


def _resolved_manifest_pins(client: Path, manifest: str) -> dict[str, str]:
    """Return ``{<path>: <sha>}`` from ``manifest`` as ``repo manifest`` resolves it in ``client``.

    Raises:
        ManifestReadError: when ``client`` is not a repo client, ``repo manifest``
            fails, or the resolved manifest pins no project to a commit.
    """
    repo_dir = client / ".repo"
    # repo looks in the parent directories too, and would answer for an outer client.
    if not repo_dir.is_dir():
        raise ManifestReadError(f"{client} is not a repo client; run 'bakar sync' first")
    # Never -r: it replaces each pin with the checkout's current HEAD.
    argv = ["repo", "manifest", "-o", "-"]
    # Only when needed: -m drops the client's local manifests.
    if read_repo_manifest_include(repo_dir) != manifest:
        argv += ["-m", manifest]
    try:
        proc = subprocess.run(
            argv,
            cwd=client,
            # Otherwise every repo command appends to .repo/TRACE_FILE.
            env={**os.environ, "REPO_TRACE": "0"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=_REPO_MANIFEST_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ManifestReadError(f"cannot run repo manifest in {client}: {exc}") from exc
    if proc.returncode != 0:
        raise ManifestReadError(f"repo manifest exited {proc.returncode} in {client}: {_repo_failure(proc.stderr)}")
    try:
        root = ET.fromstring(proc.stdout)
    except (ET.ParseError, ValueError) as exc:
        raise ManifestReadError(f"cannot read the output of repo manifest in {client}: {exc}") from exc

    default = root.find("default")
    default_attrs = default.attrib if default is not None else {}
    remote_revisions = {remote.get("name"): remote.get("revision") for remote in root.findall("remote")}
    pins: dict[str, str] = {}
    for project in root.findall("project"):
        # repo omits a path equal to the name, and a revision equal to the remote's or the default's.
        path = project.get("path") or project.get("name")
        remote = project.get("remote") or default_attrs.get("remote")
        revision = project.get("revision") or remote_revisions.get(remote) or default_attrs.get("revision")
        if path and revision and _COMMIT_RE.fullmatch(revision):
            pins[path] = revision
    if not pins:
        raise ManifestReadError(f"manifest {manifest} in {client} pins no project to a commit")
    return pins


def _parse_ti_config(path: Path) -> dict[str, str]:
    """Return ``{<name>: <ref>}`` from an oe-layertool config.

    A source line is ``name,uri,branch,commit[,layers=...]``. A source whose
    commit is ``HEAD`` follows its branch, so it has no pin and is left out.

    Raises:
        ValueError: when the file cannot be read, names no source, or a ref
            begins with ``-``.
    """
    try:
        text = path.read_text(errors="replace")
    except OSError as exc:
        raise ValueError(f"cannot read TI layer config {path}: {exc}") from exc
    refs: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#") or _TI_SETTING_RE.match(line) or "," not in line:
            continue
        name, *fields = (field.strip() for field in line.split(","))
        ref = fields[2] if len(fields) > 2 else ""
        # Pins become git arguments, where a leading "-" is an option.
        if ref.startswith("-"):
            raise ValueError(
                f"TI layer config {path}: the commit of {name!r} is {ref!r}; a commit cannot begin with '-'"
            )
        # oe-layertool-setup.sh skips a second entry for the same source.
        refs.setdefault(name, ref)
    if not refs:
        raise ValueError(f"TI layer config {path} names no source")
    return {name: ref for name, ref in refs.items() if ref not in ("", "HEAD")}


def resolve_commit(checkout: Path, ref: str) -> str | None:
    """Return the commit ``ref`` names in ``checkout``, or None when git cannot resolve it.

    A full SHA is returned as it is, whether or not the checkout holds it.
    """
    if _COMMIT_RE.fullmatch(ref):
        return ref
    out = git_stdout(checkout, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    return (out or "").strip() or None


def read_pins(
    family: str,
    *,
    manifest: Path | None = None,
    lockfile: Path | None = None,
    workspace: Path | None = None,
) -> dict[str, str]:
    """Return ``{<source>: <pinned sha>}`` for a workspace family.

    The NXP family reads pins from the ``manifest`` XML via
    :func:`bakar.workspace.parse_manifest_pins`. The Qualcomm family reads them
    from the manifest ``repo manifest`` resolves in ``workspace``. The TI family
    reads the refs of its layer config, which may be a tag or a short SHA; see
    :func:`resolve_commit`. BYO/bbsetup families read the kas ``lockfile`` when
    present, falling back to each cloned source's git ``HEAD`` under ``workspace``.

    Args:
        family: one of ``nxp``, ``qcom``, ``ti``, ``bbsetup``, ``generic``.
        manifest: manifest XML path (NXP, Qualcomm), or layer config path (TI).
        lockfile: kas lockfile path, YAML or JSON (BYO/bbsetup).
        workspace: the repo client (Qualcomm), or the workspace root for the
            git-HEAD fallback (BYO/bbsetup).

    Raises:
        ValueError: when a manifest family is requested without a manifest, or
            a lockfile family is requested with neither a lockfile nor a
            workspace, or a TI layer config cannot be used, or a Qualcomm
            manifest yields no commit pin.
    """
    if family in MANIFEST_PIN_FAMILIES:
        if manifest is None:
            raise ValueError(f"family {family!r} requires a manifest path")
        if family == "ti":
            return _parse_ti_config(manifest)
        if family == "qcom":
            if workspace is None:
                raise ValueError(f"family {family!r} requires a workspace")
            # `repo` names a manifest by its path below .repo/manifests.
            parts = manifest.parts
            below = parts[parts.index(".repo") + 2 :] if ".repo" in parts else ()
            return _resolved_manifest_pins(workspace, "/".join(below) or manifest.name)
        return dict(parse_manifest_pins(manifest))

    if lockfile is not None and lockfile.is_file():
        return parse_kas_lockfile(lockfile)

    if workspace is not None:
        return _git_head_pins(workspace)

    raise ValueError(f"family {family!r} requires a kas lockfile or a workspace for the git-HEAD fallback")


def commit_distance(checkout: Path, old_sha: str, new_sha: str) -> int | None:
    """Return the commit count of ``old_sha..new_sha`` in a checkout, or None.

    Best-effort: a missing checkout, a non-git directory, a failed ``git``
    command, or unparseable output all yield ``None``. Reuses the
    ``git rev-list --count`` logic in :mod:`bakar.manifest_diff`.
    """
    return _rev_list_count(checkout, old_sha, new_sha)
