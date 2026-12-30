"""``-w``/``--workspace`` on the feed verbs that no other test drives.

The option runs an eager callback that resolves the directory and chdirs into it,
so each verb must hand the resolved path to its config resolver, and a missing
directory is a usage error raised before the resolver is reached.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest import mock

import pytest
import typer
from typer.testing import CliRunner

from bakar.commands import app

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

_INGEST = "bakar.commands.feed.ingest._resolve_daemon_cfg"
_SERVE = "bakar.commands.feed.serve._resolve_daemon_cfg"
_REFRESH = "bakar.commands._feed_config._resolve_refresh_cfg"

# verb -> (resolver patched, arguments after the verb that reach the resolver, position of the workspace argument)
_VERBS = {
    "refresh": (_REFRESH, ["{kas}", "--recipe", "r", "--project", "{proj}"], 0),
    "compose": (_INGEST, ["--name", "dev", "--source", "{a}", "--source", "{b}"], 0),
    "index": (_INGEST, [], 0),
    "serve": (_SERVE, [], 0),
    "gc": (_SERVE, [], 0),
}
_FLAGS = ["-w", "--workspace"]


@pytest.fixture
def cli() -> CliRunner:
    return CliRunner()


@pytest.fixture(autouse=True)
def _restore_cwd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # The eager callback chdirs; chdir first so monkeypatch restores the process cwd.
    monkeypatch.chdir(tmp_path)


def _args(verb: str, tmp_path: Path) -> list[str]:
    proj = tmp_path / "proj"
    a, b = tmp_path / "a", tmp_path / "b"
    for d in (proj, a, b):
        d.mkdir(exist_ok=True)
    kas = tmp_path / "kas.yml"
    kas.write_text("header:\n  version: 1\n")
    fmt = {"proj": str(proj), "a": str(a), "b": str(b), "kas": str(kas)}
    return [part.format(**fmt) for part in _VERBS[verb][1]]


@pytest.mark.parametrize("flag", _FLAGS)
@pytest.mark.parametrize("verb", list(_VERBS))
def test_workspace_value_reaches_the_resolver(cli: CliRunner, tmp_path: Path, verb: str, flag: str) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    args = _args(verb, tmp_path)

    with mock.patch(_VERBS[verb][0], side_effect=typer.Exit(code=2)) as resolver:
        result = cli.invoke(app, ["feed", verb, *args, flag, str(ws)])

    assert result.exit_code == 2, result.output
    resolver.assert_called_once()
    assert resolver.call_args.args[_VERBS[verb][2]] == ws.resolve()


@pytest.mark.parametrize("flag", _FLAGS)
@pytest.mark.parametrize("verb", list(_VERBS))
def test_missing_workspace_is_a_usage_error(cli: CliRunner, tmp_path: Path, verb: str, flag: str) -> None:
    missing = tmp_path / "does-not-exist"
    args = _args(verb, tmp_path)

    with mock.patch(_VERBS[verb][0], side_effect=typer.Exit(code=0)) as resolver:
        result = cli.invoke(app, ["feed", verb, *args, flag, str(missing)])

    assert result.exit_code == 2, result.output
    resolver.assert_not_called()
