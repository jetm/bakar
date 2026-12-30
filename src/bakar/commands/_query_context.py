"""The options and the kas context the query commands share.

A query command (``getvar``, ``graph`` and their siblings) asks kas a question
and prints the answer. It is not a build, so its run directory is temporary.
``_query_on`` answers the same commands on another host; ``_query_context`` is
the local half.
"""

from __future__ import annotations

import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer

from bakar.observability import RunLogger
from bakar.steps.kas_build import KasBuildContext

if TYPE_CHECKING:
    from collections.abc import Generator

    from bakar.commands._helpers import QueryTarget

KasYamlArgument = Annotated[
    str | None,
    typer.Argument(
        help="Optional kas YAML (BYO/bbsetup); supports colon-overlay syntax: machine.yml:overlay.yml; "
        "resolves the workspace next to it.",
    ),
]

ManifestOption = Annotated[
    str | None,
    typer.Option("--manifest", "-f", help="Manifest filename used to dispatch BSP family"),
]

MachineOption = Annotated[
    str | None,
    typer.Option("--machine", "-m", help="Override the target machine"),
]


def on_option(action: str) -> Any:
    """The ``--on`` option; ``action`` opens its help, such as "Run the graph on this host"."""
    return typer.Option(
        "--on",
        help=f"{action} (ssh alias or user@ip) in the release workspace the kas file "
        "maps to there. Needs a meta-avocado machine kas file; prints the host's output.",
    )


@contextmanager
def query_context(target: QueryTarget) -> Generator[KasBuildContext]:
    """Yield the kas context for ``target``, with a run directory that lasts for the block.

    The temporary run directory keeps a query out of the build directory's
    ``runs/``, so ``report``, ``triage`` and ``feed refresh --from`` never see it
    as the newest run. Captures go in ``kas_ctx.log.run_dir`` and are deleted
    with it, so read them inside the block.
    """
    cfg = target.cfg
    with tempfile.TemporaryDirectory() as runs_tmp, RunLogger(runs_dir=Path(runs_tmp)) as log:
        yield KasBuildContext(cfg, log, cfg.kas_yaml, target.overlay_source, extra_overlays=target.extra_overlays)
