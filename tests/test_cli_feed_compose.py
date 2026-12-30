"""Tests for ``bakar feed compose``: plumbing, usage errors, stdout contract, shadow report."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest import mock

import pytest
from typer.testing import CliRunner

from bakar.commands import app
from bakar.feed import compose as feed_compose
from bakar.feed import shadow as feed_shadow

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


class _Pkg:
    def __init__(self, name: str, version: str) -> None:
        self.name, self.epoch, self.version, self.release = name, "0", version, "1"


@pytest.fixture
def cli() -> CliRunner:
    return CliRunner()


@pytest.fixture
def cfg(tmp_path: Path):
    return mock.Mock(
        effective_feed_dir=tmp_path / "feed", resolved_tmpdir=tmp_path / "build" / "tmp", workspace=tmp_path
    )


@pytest.fixture
def src(tmp_path: Path) -> Path:
    path = tmp_path / "src"
    path.mkdir()
    return path


def _result(tmp_path: Path) -> feed_compose.ComposeResult:
    return feed_compose.ComposeResult(
        overlay_dir=tmp_path / "feed-overlay" / "dev",
        packages=2,
        taken_from={"a": 0, "b": 1},
        shadowed=(("b", 1, (0,)),),
    )


def _run(cli: CliRunner, cfg, args: list[str], *, compose=None, public=None, overlay=None):  # noqa: PLR0913
    with (
        mock.patch("bakar.commands.feed.ingest._resolve_daemon_cfg", return_value=cfg),
        mock.patch("bakar.commands.feed.ingest.feed_compose.compose", compose or mock.Mock()),
        mock.patch("bakar.commands.feed.ingest.feed_shadow.fetch_public", public or mock.Mock(return_value=[])),
        mock.patch("bakar.commands.feed.ingest.feed_compose_source.primary_entries", return_value=overlay or []),
    ):
        return cli.invoke(app, args)


def _base(src: Path, *extra: str) -> list[str]:
    # Two distinct sources: the request is validated before the lock, and a repeated source is refused there.
    other = src.parent / "other-src"
    other.mkdir(exist_ok=True)
    return ["feed", "compose", "--name", "dev", "--source", str(src), "--source", str(other), *extra]


def test_stdout_is_exactly_the_snippet(cli: CliRunner, cfg, src: Path, tmp_path: Path) -> None:
    result = _run(cli, cfg, _base(src), compose=mock.Mock(return_value=_result(tmp_path)))

    assert result.exit_code == 0
    assert result.stdout == (
        "distro:\n  feeds: [bakar-overlay-dev, avocado]\nrepos:\n  bakar-overlay-dev:\n"
        f"    path: {(tmp_path / 'feed-overlay' / 'dev').resolve()}\n"
    )
    assert "shadowed: b" in result.stderr
    assert "before avocado" in result.stderr


def test_overlay_root_is_a_sibling_and_feed_root_untouched(cli: CliRunner, cfg, src: Path, tmp_path: Path) -> None:
    compose = mock.Mock(return_value=_result(tmp_path))
    _run(cli, cfg, _base(src, "--target", "m"), compose=compose)

    request = compose.call_args.args[0]
    assert request.overlay_root == tmp_path / "feed-overlay"
    assert request.machines == ("m",)
    assert not (tmp_path / "feed").exists()


@pytest.mark.parametrize(
    "extra",
    [
        ["--against", "https://x"],
        ["--against", "https://x", "--release", "r", "--channel", "c"],
        ["--against", "https://x", "--release", "r", "--target", "m"],
        ["--against", "https://x", "--release", "r", "--channel", "c", "--target", "a", "--target", "b"],
        ["--strict"],
    ],
)
def test_against_usage_errors_write_nothing(cli: CliRunner, cfg, src: Path, extra: list[str]) -> None:
    compose = mock.Mock()
    result = _run(cli, cfg, _base(src, *extra), compose=compose)

    assert result.exit_code == 2
    compose.assert_not_called()


def test_source_must_exist_and_be_given(cli: CliRunner, cfg, src: Path, tmp_path: Path) -> None:
    compose = mock.Mock()
    assert (
        _run(
            cli, cfg, ["feed", "compose", "--name", "d", "--source", str(tmp_path / "nope")], compose=compose
        ).exit_code
        == 2
    )
    assert _run(cli, cfg, ["feed", "compose", "--name", "d"], compose=compose).exit_code == 2
    compose.assert_not_called()


def test_compose_error_exits_1_without_traceback(cli: CliRunner, cfg, src: Path) -> None:
    compose = mock.Mock(side_effect=feed_compose.ComposeError("bad [x] source"))
    result = _run(cli, cfg, _base(src), compose=compose)

    assert result.exit_code == 1
    assert "feed compose failed: bad [x] source" in result.stderr
    assert result.stdout == ""
    assert result.exception is None or isinstance(result.exception, SystemExit)


_AGAINST = ["--against", "https://pub", "--release", "r", "--channel", "c", "--target", "m"]


def test_hidden_package_reported_on_stderr(cli: CliRunner, cfg, src: Path, tmp_path: Path) -> None:
    result = _run(
        cli,
        cfg,
        _base(src, *_AGAINST),
        compose=mock.Mock(return_value=_result(tmp_path)),
        public=mock.Mock(return_value=[_Pkg("p", "2.0")]),
        overlay=[_Pkg("p", "1.0")],
    )

    assert result.exit_code == 0
    assert "hidden: p 1.0-1 (overlay) is older than 2.0-1 (public)" in result.stderr
    assert "a plain-name install takes the overlay's older version, so the newer public one is hidden" in result.stderr
    assert "older than" not in result.stdout


def test_local_only_names_and_counts_reported(cli: CliRunner, cfg, src: Path, tmp_path: Path) -> None:
    result = _run(
        cli,
        cfg,
        _base(src, *_AGAINST),
        compose=mock.Mock(return_value=_result(tmp_path)),
        public=mock.Mock(return_value=[_Pkg("p", "2.0")]),
        overlay=[_Pkg("p", "2.0"), _Pkg("only-here", "1.0")],
    )

    assert result.exit_code == 0
    assert "local only: only-here is not in the public feed" in result.stderr
    assert "shadow report: 2 overlay package(s), 1 public, 0 hidden, 1 local only" in result.stderr
    assert "only-here" not in result.stdout


def test_local_only_lines_capped_with_exact_total(cli: CliRunner, cfg, src: Path, tmp_path: Path) -> None:
    result = _run(
        cli,
        cfg,
        _base(src, *_AGAINST),
        compose=mock.Mock(return_value=_result(tmp_path)),
        public=mock.Mock(return_value=[_Pkg("p", "2.0")]),
        overlay=[_Pkg("p", "2.0")] + [_Pkg(f"n{i:03d}", "1.0") for i in range(150)],
    )

    assert result.exit_code == 0
    assert result.stderr.count("is not in the public feed") == 20
    assert "local only: and 130 more not listed" in result.stderr
    assert "151 overlay package(s), 1 public, 0 hidden, 150 local only" in result.stderr


def test_local_only_short_list_has_no_more_line(cli: CliRunner, cfg, src: Path, tmp_path: Path) -> None:
    result = _run(
        cli,
        cfg,
        _base(src, *_AGAINST),
        compose=mock.Mock(return_value=_result(tmp_path)),
        public=mock.Mock(return_value=[_Pkg("p", "2.0")]),
        overlay=[_Pkg("p", "2.0")] + [_Pkg(f"n{i}", "1.0") for i in range(3)],
    )

    assert result.stderr.count("is not in the public feed") == 3
    assert "more not listed" not in result.stderr


def test_refused_request_creates_nothing_inside_a_source(cli: CliRunner, cfg, tmp_path: Path) -> None:
    # The overlay root (<feed>-overlay) is inside this source: the lock would create it there before the refusal.
    compose = mock.Mock()
    other = tmp_path.parent / f"{tmp_path.name}-other"
    other.mkdir()
    args = ["feed", "compose", "--name", "dev", "--source", str(tmp_path), "--source", str(other)]
    result = _run(cli, cfg, args, compose=compose)

    assert result.exit_code == 1
    assert "nested" in result.stderr
    compose.assert_not_called()
    assert not (tmp_path / "feed-overlay").exists()


def test_strict_exits_1_on_hidden_after_overlay_written(cli: CliRunner, cfg, src: Path, tmp_path: Path) -> None:
    compose = mock.Mock(return_value=_result(tmp_path))
    result = _run(
        cli,
        cfg,
        _base(src, *_AGAINST, "--strict"),
        compose=compose,
        public=mock.Mock(return_value=[_Pkg("p", "2.0")]),
        overlay=[_Pkg("p", "1.0")],
    )

    assert result.exit_code == 1
    compose.assert_called_once()
    assert "bakar-overlay-dev" in result.stdout


def test_strict_clean_exits_0(cli: CliRunner, cfg, src: Path, tmp_path: Path) -> None:
    result = _run(
        cli,
        cfg,
        _base(src, *_AGAINST, "--strict"),
        compose=mock.Mock(return_value=_result(tmp_path)),
        public=mock.Mock(return_value=[_Pkg("p", "1.0")]),
        overlay=[_Pkg("p", "1.0")],
    )

    assert result.exit_code == 0


@pytest.mark.parametrize(("strict", "code"), [(False, 0), (True, 1)])
def test_skipped_report(cli: CliRunner, cfg, src: Path, tmp_path: Path, strict: bool, code: int) -> None:  # noqa: PLR0913
    result = _run(
        cli,
        cfg,
        _base(src, *_AGAINST, *(["--strict"] if strict else [])),
        compose=mock.Mock(return_value=_result(tmp_path)),
        public=mock.Mock(side_effect=feed_shadow.ShadowSkipped("offline")),
    )

    assert result.exit_code == code
    assert "shadow report skipped: offline" in result.stderr
