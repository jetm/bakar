"""Tests for ``bakar feed import``.

The library call is mocked except where a test says otherwise: the CLI's job
is plumbing, the preflight, the feed lock and reporting.
"""

from __future__ import annotations

import re
import subprocess
import sys
from typing import TYPE_CHECKING, Any
from unittest import mock

import pytest
from typer.testing import CliRunner

from bakar import feed as feed_mod
from bakar.commands import app
from bakar.feed import import_args as feed_import_args
from bakar.feed import importer as feed_import
from bakar.feed import lock as feed_lock

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_FLAGS = ("--release", "--channel", "--repo", "--scripts", "--label", "--layout", "--workspace")


@pytest.fixture
def cli() -> CliRunner:
    return CliRunner()


@pytest.fixture
def cfg(tmp_path: Path):
    return mock.Mock(
        effective_feed_dir=tmp_path / "feed",
        resolved_tmpdir=tmp_path / "build" / "tmp",
        workspace=tmp_path,
    )


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "rpms"
    path.mkdir()
    return path


@pytest.fixture
def scripts(tmp_path: Path) -> Path:
    path = tmp_path / "scripts"
    path.mkdir()
    for name in ("render-pool-local.py", "repo-stage-rpms.sh"):
        (path / name).write_text("#!/bin/sh\n")
        (path / name).chmod(0o755)
    return path


@pytest.fixture(autouse=True)
def _tools_present():
    with mock.patch("bakar.feed.preflight.shutil.which", side_effect=lambda name: f"/usr/bin/{name}"):
        yield


def _result(cfg, **over) -> feed_import.ImportResult:
    root = feed_mod.resolve_feed_root(cfg)
    values: dict[str, Any] = {
        "feed_root": root,
        "channel_dir": root / "2024" / "edge",
        "repo": "target/m-ext",
        "label": "x",
        "packages": 3,
        "newly_pooled": 2,
    }
    values.update(over)
    return feed_import.ImportResult(**values)


def _args(source: Path, scripts: Path | None, *extra: str) -> list[str]:
    out = ["feed", "import", str(source), "--release", "r", "--channel", "c", "--repo", "target/m-ext"]
    if scripts is not None:
        out += ["--scripts", str(scripts)]
    return [*out, *extra]


def _run(cli: CliRunner, cfg, args: list[str], *, library):
    with (
        mock.patch("bakar.commands.feed.ingest._resolve_daemon_cfg", return_value=cfg),
        mock.patch("bakar.commands.feed.ingest.feed_import.import_directory", library),
    ):
        return cli.invoke(app, args)


def test_registered_and_help_lists_options(cli: CliRunner) -> None:
    result = cli.invoke(app, ["feed", "import", "--help"])

    assert result.exit_code == 0
    text = _ANSI.sub("", result.output)
    for flag in _FLAGS:
        assert flag in text


@pytest.mark.parametrize("missing", ["--release", "--channel", "--repo"])
def test_required_options_have_no_default(cli: CliRunner, source: Path, scripts: Path, missing: str) -> None:
    args = _args(source, scripts)
    i = args.index(missing)
    del args[i : i + 2]

    result = cli.invoke(app, args)

    assert result.exit_code == 2


def test_neither_script_source_exits_2(cli: CliRunner, cfg, source: Path) -> None:
    library = mock.Mock()
    result = _run(cli, cfg, _args(source, None), library=library)

    assert result.exit_code == 2
    assert "--scripts" in result.output
    assert "kas YAML" in result.output
    library.assert_not_called()


def test_both_script_sources_exit_2(cli: CliRunner, cfg, source: Path, scripts: Path, tmp_path: Path) -> None:
    yaml = tmp_path / "m.yml"
    yaml.write_text("header: {}\n")
    library = mock.Mock()
    result = _run(cli, cfg, [*_args(source, scripts), str(yaml)], library=library)

    assert result.exit_code == 2
    assert "--scripts" in result.output
    assert "kas YAML" in result.output
    library.assert_not_called()


def test_scripts_without_renderer_exits_1(cli: CliRunner, cfg, source: Path, tmp_path: Path) -> None:
    bare = tmp_path / "bare"
    bare.mkdir()
    (bare / "repo-stage-rpms.sh").write_text("#!/bin/sh\n")
    (bare / "repo-stage-rpms.sh").chmod(0o755)
    library = mock.Mock()
    result = _run(cli, cfg, _args(source, bare), library=library)

    assert result.exit_code == 1
    assert "render-pool-local.py" in result.output
    library.assert_not_called()


def test_missing_createrepo_exits_1_with_hint(cli: CliRunner, cfg, source: Path, scripts: Path) -> None:
    library = mock.Mock()
    with mock.patch(
        "bakar.feed.preflight.shutil.which",
        side_effect=lambda name: None if name == "createrepo_c" else f"/usr/bin/{name}",
    ):
        result = _run(cli, cfg, _args(source, scripts), library=library)

    assert result.exit_code == 1
    assert "createrepo_c" in result.output
    assert "install it" in " ".join(result.output.split())
    library.assert_not_called()


def test_no_finished_build_needed(cli: CliRunner, cfg, source: Path, scripts: Path) -> None:
    library = mock.Mock(return_value=_result(cfg))
    result = _run(cli, cfg, _args(source, scripts), library=library)

    assert result.exit_code == 0, result.output
    assert not (cfg.resolved_tmpdir / "deploy").exists()
    library.assert_called_once()


def test_success_output_and_packed_request(cli: CliRunner, cfg, source: Path, scripts: Path) -> None:
    library = mock.Mock(return_value=_result(cfg, stale_metadata=1, orphan_pool=4))
    result = _run(cli, cfg, _args(source, scripts, "--label", "nightly"), library=library)

    assert result.exit_code == 0, result.output
    out = " ".join(result.output.split())
    assert "repository: target/m-ext (3 package(s))" in out
    assert "imported: 3, newly pooled: 2" in out
    assert "stale: 1 metadata file(s), 4 pool RPM(s) (bakar feed gc removes them)" in out
    assert "bakar applies no access control" in out
    (request,) = library.call_args.args
    assert request == feed_import.ImportRequest(
        source_dir=source,
        release="r",
        channel="c",
        repo="target/m-ext",
        feed_root=feed_mod.resolve_feed_root(cfg),
        stage_root=feed_mod.resolve_stage_root(cfg),
        scripts=scripts,
        label="nightly",
    )


def test_zero_stale_counts_are_still_printed(cli: CliRunner, cfg, source: Path, scripts: Path) -> None:
    library = mock.Mock(return_value=_result(cfg))
    result = _run(cli, cfg, _args(source, scripts), library=library)

    assert result.exit_code == 0, result.output
    assert "stale: 0 metadata file(s), 0 pool RPM(s)" in " ".join(result.output.split())


def test_held_lock_exits_1_without_calling_library(cli: CliRunner, cfg, source: Path, scripts: Path) -> None:
    library = mock.Mock()
    with mock.patch("bakar.commands.feed._common.feed_lock.feed_lock", side_effect=feed_lock.FeedLockTimeout("held")):
        result = _run(cli, cfg, _args(source, scripts), library=library)

    assert result.exit_code == 1
    assert "feed locked" in result.output
    library.assert_not_called()


def test_refusal_exits_1_with_reason(cli: CliRunner, cfg, source: Path, scripts: Path) -> None:
    library = mock.Mock(side_effect=feed_import_args.ImportRefused("no RPMs found"))
    result = _run(cli, cfg, _args(source, scripts), library=library)

    assert result.exit_code == 1
    assert "feed import failed: no RPMs found" in result.output


def test_a_bad_option_is_refused_before_the_lock_creates_the_feed_root(
    cli: CliRunner, cfg, source: Path, scripts: Path, tmp_path: Path
) -> None:
    library = mock.Mock()
    args = _args(source, scripts)
    args[args.index("--repo") + 1] = "sdk/all"
    result = _run(cli, cfg, args, library=library)

    assert result.exit_code == 1
    assert "target/<machine>-ext" in result.output
    library.assert_not_called()
    assert not (tmp_path / "feed").exists()


def test_layout_defaults_to_pooled(cli: CliRunner, cfg, source: Path, scripts: Path) -> None:
    library = mock.Mock(return_value=_result(cfg))
    result = _run(cli, cfg, _args(source, scripts), library=library)

    assert result.exit_code == 0, result.output
    (request,) = library.call_args.args
    assert request.layout == "pooled"


def test_layout_self_contained_is_forwarded_and_printed(cli: CliRunner, cfg, source: Path, scripts: Path) -> None:
    library = mock.Mock(return_value=_result(cfg, layout="self-contained"))
    result = _run(cli, cfg, _args(source, scripts, "--layout", "self-contained"), library=library)

    assert result.exit_code == 0, result.output
    (request,) = library.call_args.args
    assert request.layout == "self-contained"
    assert "layout: self-contained" in " ".join(result.output.split())


def test_default_layout_line_is_printed(cli: CliRunner, cfg, source: Path, scripts: Path) -> None:
    library = mock.Mock(return_value=_result(cfg))
    result = _run(cli, cfg, _args(source, scripts), library=library)

    assert "layout: pooled" in " ".join(result.output.split())


def test_unknown_layout_is_refused_before_the_lock_creates_the_feed_root(
    cli: CliRunner, cfg, source: Path, scripts: Path, tmp_path: Path
) -> None:
    library = mock.Mock()
    result = _run(cli, cfg, _args(source, scripts, "--layout", "flat"), library=library)

    assert result.exit_code == 1
    assert "feed import failed:" in result.output
    library.assert_not_called()
    assert not (tmp_path / "feed").exists()


def test_refusal_quoting_markup_is_printed_literally(cli: CliRunner, cfg, source: Path, scripts: Path) -> None:
    # An RPM name or a SHA256SUMS line from the untrusted source can look like Rich markup.
    library = mock.Mock(side_effect=feed_import_args.ImportRefused("bad line [/x] in SHA256SUMS"))
    result = _run(cli, cfg, _args(source, scripts), library=library)

    assert result.exit_code == 1
    assert "feed import failed: bad line [/x] in SHA256SUMS" in result.output


_HOLDER = """
import sys, time
from pathlib import Path
from bakar.commands.feed._common import _locked

root, out = Path(sys.argv[1]), Path(sys.argv[2])
with _locked(root):
    start = time.monotonic()
    time.sleep(0.5)
    end = time.monotonic()
out.write_text(f"{start} {end}")
"""


def test_two_imports_never_overlap(tmp_path: Path) -> None:
    # The feed lock is reentrant within a process, so two threads would not
    # exclude each other; the writers that matter are separate processes.
    root = tmp_path / "feed"
    root.mkdir()
    outs = [tmp_path / "a.txt", tmp_path / "b.txt"]
    logs = [(tmp_path / f"{n}.log").open("w") for n in "ab"]
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", _HOLDER, str(root), str(out)],
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        for out, log in zip(outs, logs, strict=True)
    ]
    for proc in procs:
        assert proc.wait(timeout=20) == 0
    for log in logs:
        log.close()

    spans = sorted(tuple(map(float, out.read_text().split())) for out in outs)
    assert spans[1][0] >= spans[0][1]
