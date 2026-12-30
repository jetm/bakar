"""The ``--machine/-m`` and ``--manifest/-f`` declarations forwarded to config resolution.

Each case drives the command through the Typer ``CliRunner`` with a config
resolver replaced by a recorder that captures the ``ResolveRequest`` and stops
the command with a sentinel exit code. The test then reads the ``BSPSpec`` the
command built, so a declaration whose short form is wired to a different
parameter than its long form fails here. The ``--machine`` cases patch
``bakar.config_resolve.resolve``, which ``resolve_global_config`` imports when called,
so they hold whichever helper a command resolves through.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, NoReturn

import pytest
import typer

from bakar.cli import app

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import CliRunner as _CliRunner

    from bakar.config import ResolveRequest

pytestmark = pytest.mark.unit

_STOP = 77
_MACHINE = "imx8mp-var-dart"
_MANIFEST = "imx-6.6.52-2.2.0.xml"

# (argv prefix, module holding the resolver, resolver name, spec field, long flag, short flag, value)
_CASES = [
    (["clean-recipe", "busybox"], "bakar.config_resolve", "resolve", "machine", "--machine", "-m", _MACHINE),
    (["rebuild", "busybox"], "bakar.config_resolve", "resolve", "machine", "--machine", "-m", _MACHINE),
    (["diffsigs", "busybox", "do_compile"], "bakar.config_resolve", "resolve", "machine", "--machine", "-m", _MACHINE),
    (["inspect", "busybox"], "bakar.config_resolve", "resolve", "machine", "--machine", "-m", _MACHINE),
    (["graph", "busybox"], "bakar.config_resolve", "resolve", "machine", "--machine", "-m", _MACHINE),
    (["changelog", "v1", "v2"], "bakar.commands.changelog", "resolve", "manifest", "--manifest", "-f", _MANIFEST),
    (["for-all", "true"], "bakar.commands.for_all", "resolve", "manifest", "--manifest", "-f", _MANIFEST),
]
_IDS = [
    "clean-recipe-machine",
    "rebuild-machine",
    "diffsigs-machine",
    "inspect-machine",
    "graph-machine",
    "changelog-manifest",
    "for-all-manifest",
]


@pytest.mark.parametrize("flag_kind", ["long", "short"])
@pytest.mark.parametrize("case", _CASES, ids=_IDS)
def test_option_reaches_the_resolved_spec(
    runner: _CliRunner,
    nxp_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[list[str], str, str, str, str, str, str],
    flag_kind: str,
) -> None:
    """Both spellings of the option land in the spec the command hands the resolver."""
    argv, module, resolver, field, long_flag, short_flag, value = case
    seen: list[ResolveRequest] = []

    def _record(request: ResolveRequest) -> NoReturn:
        seen.append(request)
        raise typer.Exit(code=_STOP)

    monkeypatch.setattr(importlib.import_module(module), resolver, _record)
    flag = long_flag if flag_kind == "long" else short_flag

    result = runner.invoke(app, [*argv, flag, value, "--workspace", str(nxp_workspace)])

    assert result.exit_code == _STOP, result.output
    assert len(seen) == 1
    assert getattr(seen[0].spec, field) == value
