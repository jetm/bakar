"""An entity or DTD in ``repomd.xml`` is an ordinary refusal in import and mirror, and neither writes anything."""

from __future__ import annotations

from unittest import mock

import pytest
from typer.testing import CliRunner

from bakar.commands import app
from bakar.feed import mirror as feed_mirror
from tests._feed_import_src import build_source
from tests._feed_upstream import FeedSpec, build_feed

pytest_plugins = ["tests._feed_upstream"]

pytestmark = pytest.mark.unit

_REPO = "target/m1"
_ENTITY_DOC = (
    b'<?xml version="1.0"?>\n<!DOCTYPE repomd [<!ENTITY x "boom">]>\n'
    b'<repomd xmlns="http://linux.duke.edu/metadata/repo"><revision>&x;</revision></repomd>\n'
)


def _listing(root) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*")) if root.exists() else []


def test_import_refuses_entity_repomd_naming_source(tmp_path) -> None:
    src = build_source(tmp_path)
    (src.path / "repodata" / "repomd.xml").write_bytes(_ENTITY_DOC)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("render-pool-local.py", "repo-stage-rpms.sh"):
        (scripts / name).write_text("#!/bin/sh\n")
        (scripts / name).chmod(0o755)
    feed_dir = tmp_path / "feed"
    cfg = mock.Mock(effective_feed_dir=feed_dir, resolved_tmpdir=tmp_path / "build" / "tmp", workspace=tmp_path)
    before = _listing(tmp_path)

    with (
        mock.patch("bakar.feed.preflight.shutil.which", side_effect=lambda name: f"/usr/bin/{name}"),
        mock.patch("bakar.commands.feed.ingest._resolve_daemon_cfg", return_value=cfg),
    ):
        result = CliRunner().invoke(
            app,
            [
                "feed",
                "import",
                str(src.path),
                "--release",
                "r",
                "--channel",
                "c",
                "--repo",
                "target/m1-ext",
                "--scripts",
                str(scripts),
            ],
        )

    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "Traceback" not in result.output
    assert str(src.path) in result.output.replace("\n", "")
    # The lock may create the feed root itself; nothing else may appear.
    after = [p for p in _listing(tmp_path) if not p.startswith("feed")]
    assert after == [p for p in before if not p.startswith("feed")]
    assert not list(feed_dir.rglob("*.rpm")) if feed_dir.exists() else True


def test_mirror_refuses_entity_repomd_naming_repository(tmp_path, feed_server) -> None:
    upstream = build_feed(tmp_path / "upstream", FeedSpec(repos={_REPO: 1}))
    repomd = next(upstream.root.rglob(f"{_REPO}/repodata/repomd.xml"))
    repomd.write_bytes(_ENTITY_DOC)
    server = feed_server(upstream)
    feed_root = tmp_path / "local-feed"
    request = feed_mirror.MirrorRequest(
        source_url=server.url, release="2024", channel="edge", feed_root=feed_root, repos=(_REPO,), metadata_only=False
    )

    with pytest.raises(feed_mirror.MirrorError, match=_REPO) as excinfo:
        feed_mirror.mirror(request)

    assert "entity" in str(excinfo.value)
    assert not feed_root.exists() or not list(feed_root.rglob("*.rpm"))
    assert not list(feed_root.rglob("repomd.xml")) if feed_root.exists() else True
