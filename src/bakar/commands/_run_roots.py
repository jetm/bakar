"""Where run directories live, and the configuration that owns one."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Literal

from bakar import detach_records
from bakar.bsp_detect import is_bbsetup_workspace
from bakar.observability import run_id_epoch

if TYPE_CHECKING:
    from bakar.config import BuildConfig

RunFamily = Literal["nxp", "ti", "qcom", "generic", "bbsetup"]


def candidate_runs_dirs(workspace: Path, kas_yaml: Path | None = None) -> list[tuple[Path, RunFamily]]:
    """Return every run-search root for ``workspace``, each tagged with its family.

    The union of the locations ``report``, ``insights``, ``triage`` and
    ``triage.find_runs`` each used to spell for themselves, in a stable order:

    - ``<ws>/nxp``, ``<ws>/ti`` run roots (``BuildConfig.bsp_root/build/runs``);
    - the qcom roots ``<ws>/qcom/build-<distro>/runs`` (``BuildConfig`` names the
      qcom BUILDDIR ``build-<distro>`` under ``bsp_root = <ws>/qcom``);
    - ``<ws>/build/runs`` (generic, or ``bbsetup`` when ``ws`` is a bitbake-setup
      workspace) and every ``<ws>/build-*/build/runs`` (meta-avocado);
    - the preset fan-outs ``<ws>/build/*/build/runs`` (generic or bbsetup),
      ``<ws>/build/*/{nxp,ti}/build/runs`` and ``<ws>/build/*/qcom/build-*/runs``;
    - ``<yaml-parent>/build/runs`` when ``kas_yaml`` is given (BYO build).

    Fixed roots are listed whether or not they exist (callers skip missing
    directories); glob-derived roots only appear when present. Duplicates are
    dropped by resolved path, first tag wins.
    """
    root_family: RunFamily = "bbsetup" if is_bbsetup_workspace(workspace) else "generic"
    out: list[tuple[Path, RunFamily]] = [
        (workspace / "nxp" / "build" / "runs", "nxp"),
        (workspace / "ti" / "build" / "runs", "ti"),
    ]
    out.extend((d, "qcom") for d in sorted(workspace.glob("qcom/build-*/runs")))
    out.append((workspace / "build" / "runs", root_family))
    out.extend((d, "generic") for d in sorted(workspace.glob("build-*/build/runs")))
    out.extend((d, root_family) for d in sorted(workspace.glob("build/*/build/runs")))
    out.extend((d, "nxp") for d in sorted(workspace.glob("build/*/nxp/build/runs")))
    out.extend((d, "ti") for d in sorted(workspace.glob("build/*/ti/build/runs")))
    out.extend((d, "qcom") for d in sorted(workspace.glob("build/*/qcom/build-*/runs")))
    if kas_yaml is not None:
        out.append((kas_yaml.resolve().parent / "build" / "runs", "generic"))

    seen: set[Path] = set()
    unique: list[tuple[Path, RunFamily]] = []
    for runs_dir, family in out:
        key = runs_dir.resolve()
        if key not in seen:
            seen.add(key)
            unique.append((runs_dir, family))
    return unique


def resolve_run_config(run_dir: Path, family: RunFamily, manifest: str | None = None) -> BuildConfig:
    """Resolve the ``BuildConfig`` rooted at the workspace that owns ``run_dir``.

    ``report`` and ``insights`` read layer hashes, buildhistory and timing
    baselines off ``cfg.bsp_root``, so it must come from the selected run's own
    location rather than the workspace the user passed: a preset fan-out run
    (``<ws>/build/<preset>/{nxp,ti,qcom}/...``) lives in a sub-workspace.

    - ``generic``/``bbsetup``: ``run_dir.parents[2]`` is the bsp root
      (``ws/build/runs/ID`` -> ``ws``; ``ws/build/<p>/build/runs/ID`` ->
      ``ws/build/<p>``), resolved as ``bbsetup`` so ``bsp_root == workspace``
      (a kas-yaml sentinel would mis-detect meta-avocado from the path).
    - ``nxp``/``ti``/``qcom``: ``run_dir.parents[3]`` is the workspace that
      holds the ``<family>`` dir (``ws/nxp/build/runs/ID`` -> ``ws``).
    """
    import bakar.commands._app as _state
    from bakar.config import BSPSpec, ResolveRequest
    from bakar.config_resolve import resolve

    if family in ("generic", "bbsetup"):
        workspace = run_dir.parents[2]
        bsp_family: RunFamily = "bbsetup"
    else:
        workspace = run_dir.parents[3]
        bsp_family = family
    distro: str | None = None
    if family == "qcom":
        # ``<ws>/qcom/build-<distro>/runs/<id>``: the distro is encoded in the
        # run's own path, and resolving the default would read another
        # distro's bblayers.conf and TMPDIR.
        dir_name = run_dir.parents[1].name
        distro = dir_name.removeprefix("build-") or None
    return resolve(
        ResolveRequest(
            workspace=workspace,
            bsp_family=bsp_family,
            spec=BSPSpec(manifest=manifest, distro=distro),
            user_config=_state._USER_CONFIG,
        )
    )


def _find_run[Family: str](
    runs_dirs: list[tuple[Path, Family]],
    run_id: str | None,
) -> tuple[Path, Family] | None:
    """Locate a run directory by ID across the supplied search roots.

    Each entry is a ``(runs_dir, label)`` pair so the caller can mix
    the per-BSP roots (``workspace/nxp/build/runs``,
    ``workspace/ti/build/runs``) with a generic BYO root
    (``<yaml-parent>/build/runs``). With ``run_id=None`` returns the
    most recent run across all roots; with an explicit ID, the first
    matching entry. Returns ``None`` when nothing matches.
    """
    candidates: list[tuple[Path, Family]] = []
    for runs_dir, label in runs_dirs:
        if not runs_dir.is_dir():
            continue
        candidates.extend((entry, label) for entry in runs_dir.iterdir() if entry.is_dir())

    if not candidates:
        return None

    if run_id is None:
        candidates.sort(key=lambda pair: pair[0].name, reverse=True)
        return candidates[0]

    for run_dir, label in candidates:
        if run_dir.name == run_id:
            return (run_dir, label)
    return None


def registered_run_dir(run_id: str | None) -> Path | None:
    """The recorded run directory of a detached run registered under ``run_id``.

    Resolves through the host's detach registry, the only source when the
    current directory is no workspace.
    """
    if run_id is None:
        return None
    return detach_records.run_dir_for_run(run_id)


def registered_run_root(run_dir: Path) -> Path:
    """The build root of a run dir laid out ``<root>/build/runs/<id>``; its parent otherwise."""
    parts = run_dir.parents
    return parts[2] if len(parts) > 2 else run_dir.parent


def registered_run_entry(run_dir: Path) -> tuple[Path, RunFamily]:
    """A registered run as a ``(run_dir, family)`` pair; the registry records no family, so ``generic``."""
    return (run_dir, "generic")


def _unit_run(unit: str) -> tuple[str | None, Path | None]:
    """Latest registered (run_id, run_dir) of ``unit``; (None, None) before registration."""
    regs = detach_records.read_registrations(unit)
    for rec in reversed(regs):
        run_id = rec.get("run_id")
        if isinstance(run_id, str) and run_id:
            raw_dir = rec.get("run_dir")
            return run_id, Path(raw_dir) if isinstance(raw_dir, str) and raw_dir else None
    return None, None


def _run_started_epoch(run_dir: Path) -> float | None:
    """Best-effort build start time (epoch seconds) from the run-dir name.

    bitbake's BuildStarted event carries no timestamp, so the event log cannot
    supply one. The run directory is named ``YYYYMMDD-HHMMSS-<pid>`` at the
    start time in UTC (the pid suffix disambiguates two builds started in
    the same second - see RunLogger.run_id), so parse the leading 15-char
    timestamp and ignore the rest. Returns None when the name does not parse.
    """
    return run_id_epoch(run_dir.name)
