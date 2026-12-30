"""Head-only publish: heads render, nothing a client could pin is written."""

from __future__ import annotations

from pathlib import Path
from unittest import mock

import pytest

from bakar import feed as feed_mod
from bakar.feed import selfcontained as feed_selfcontained
from tests._feed_sync_fakes import fake_createrepo, listed

pytestmark = pytest.mark.unit


@pytest.fixture
def calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    deploy = tmp_path / "rpm"
    deploy.mkdir()
    (deploy / "avocado-repo.map").write_text("repo=target/qemux86-64\n", encoding="utf-8")
    seen: list[str] = []

    def stage(**_kw) -> Path:
        staged = tmp_path / "staged"
        (staged / "target" / "qemux86-64").mkdir(parents=True, exist_ok=True)
        return staged

    monkeypatch.setattr(feed_mod, "stage_build", stage)
    monkeypatch.setattr(feed_mod, "render_repo", lambda **kw: seen.append(kw["subpath"]))
    monkeypatch.setattr(feed_selfcontained, "_run_createrepo", fake_createrepo)
    return seen


def _publish(tmp_path: Path, **kw) -> feed_mod.FeedPublish:
    return feed_mod.FeedPublish(
        deploy_dir=tmp_path / "rpm",
        scripts=Path("/scripts"),
        release="dev",
        channel="local",
        **kw,
    )


def _roots(tmp_path: Path) -> feed_mod.FeedRoots:
    return feed_mod.FeedRoots(feed_root=tmp_path / "feed", stage_root=tmp_path / "stage")


def test_head_only_writes_no_pointer(tmp_path, calls) -> None:
    result = feed_mod.sync_paths(roots=_roots(tmp_path), publish=_publish(tmp_path, head_only=True, accumulate=False))

    assert result["snapshot"] is None
    assert result["pointers"] == []
    assert result["sboms"] == []
    assert not list((tmp_path / "feed").rglob("snapshots-latest.json"))
    assert calls == ["target/qemux86-64"]


def test_head_only_skips_sbom_publication(tmp_path, calls, monkeypatch) -> None:
    sbom = mock.Mock()
    monkeypatch.setattr(feed_mod.feed_sbom, "publish_sbom", sbom)
    feed_mod.sync_paths(
        roots=_roots(tmp_path),
        publish=_publish(tmp_path, head_only=True, accumulate=False, sboms=[tmp_path / "x.json"]),
    )

    sbom.assert_not_called()


def test_default_still_writes_snapshot_and_pointer(tmp_path, calls) -> None:
    result = feed_mod.sync_paths(roots=_roots(tmp_path), publish=_publish(tmp_path, snapshot="20260101T000000Z"))

    assert result["snapshot"] == "20260101T000000Z"
    channel = tmp_path / "feed" / "dev" / "local"
    assert listed(channel / "target" / "qemux86-64") == []
    assert listed(channel / "snapshots" / "20260101T000000Z" / "target" / "qemux86-64") == []
    assert result["pointers"]


def test_sync_passes_caller_roots_and_snapshot(tmp_path) -> None:
    pub = _publish(tmp_path)
    roots = _roots(tmp_path)
    with mock.patch.object(feed_mod, "sync_paths") as sp:
        feed_mod.sync(
            mock.Mock(),
            publish=pub,
            feed_root=roots.feed_root,
            stage_root=roots.stage_root,
            snapshot="S1",
        )

    kw = sp.call_args.kwargs
    assert kw["roots"] == roots
    assert kw["publish"].snapshot == "S1"


def test_sync_rejects_snapshot_with_head_only(tmp_path) -> None:
    cfg = mock.Mock()
    with pytest.raises(ValueError, match="head_only"):
        feed_mod.sync(
            cfg,
            publish=_publish(tmp_path, head_only=True, accumulate=False),
            feed_root=tmp_path / "feed",
            stage_root=tmp_path / "stage",
            snapshot="20260101",
        )


def test_accumulate_with_head_only_is_refused_before_anything_is_written(tmp_path, calls) -> None:
    with pytest.raises(ValueError, match=r"accumulate.*head_only"):
        feed_mod.sync_paths(roots=_roots(tmp_path), publish=_publish(tmp_path, head_only=True))

    assert calls == []
    assert not (tmp_path / "feed").exists()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("edge", True),
        ("2026", True),
        ("..edge", True),
        ("", False),
        (".", False),
        ("..", False),
        ("a/b", False),
        ("a\\b", False),
        ("a\0b", False),
    ],
)
def test_is_directory_name(value: str, expected: bool) -> None:
    assert feed_mod.is_directory_name(value) is expected
