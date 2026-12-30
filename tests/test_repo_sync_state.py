"""Vendor repo URLs, unfinished syncs, the full reset's fixed directories and dry-run disk checks."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest

from bakar import diagnostics
from bakar.config_resolve import _configured_repo_url
from bakar.steps import repo
from bakar.vendor_config import VendorEntry
from bakar.workspace import SYNC_INCOMPLETE_MARKER, WorkspaceState

if TYPE_CHECKING:
    from pathlib import Path
    from typing import Any


def test_vendor_repo_url_applies_only_to_its_manifests(monkeypatch: pytest.MonkeyPatch) -> None:
    entry = VendorEntry(
        name="my-board", family="nxp", manifest_regex=r"my-board-.*\.xml", repo_url="https://example.org/bsp.git"
    )
    monkeypatch.delenv("BAKAR_REPO_URL", raising=False)
    monkeypatch.setattr("bakar.vendor_config.load_vendors", lambda: [entry])

    assert _configured_repo_url("nxp", None, "imx-6.12.49-2.2.0.xml") == (None, False)
    assert _configured_repo_url("nxp", None, "boards/my-board-1.xml") == ("https://example.org/bsp.git", True)


def test_unfinished_sync_needs_a_sync_and_says_why() -> None:
    state = WorkspaceState(
        bsp_family="nxp",
        repo_initialized=True,
        repo_manifest_include="m.xml",
        repo_manifests_branch="b",
        sources_populated=True,
        bblayers_present=True,
        requested_manifest="m.xml",
        requested_branch="b",
        sync_incomplete=True,
    )

    assert state.needs_repo_sync
    assert state.drift_reasons == ["the last repo sync did not finish"]
    assert SYNC_INCOMPLETE_MARKER == ".bakar-sync-incomplete"


def test_disk_check_measures_a_workspace_not_created_yet(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    measured: list[Path] = []

    class _Usage:
        free = 1024**3

    monkeypatch.delenv("SSTATE_DIR", raising=False)
    monkeypatch.delenv("DL_DIR", raising=False)
    monkeypatch.setattr(diagnostics.shutil, "disk_usage", lambda path: measured.append(path) or _Usage())

    class _Cfg:
        bsp_family = "generic"
        workspace = tmp_path / "build" / "new-preset"
        sstate_dir = None
        dl_dir = None
        disk_free_threshold_gb = 90.0

    result = diagnostics.check_disk_free(cast("Any", _Cfg()))

    assert measured == [tmp_path]
    assert result.status is diagnostics.Status.FAIL


def test_failed_sync_after_init_stays_marked_until_one_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    failing = [True]

    def _run_repo(argv: list[str], log: object, **_kwargs: object) -> None:
        if argv[1] == "sync" and failing[0]:
            raise repo.RepoSyncError(argv, 1)

    class _Cfg:
        bsp_family = "nxp"
        workspace = tmp_path
        workspace_subdir = "nxp"
        repo_url = "https://example.org/m.git"
        repo_branch = "b"
        manifest = "m.xml"

    class _Log:
        def step_start(self, *_args: object, **_kwargs: object) -> None: ...
        def step_ok(self, *_args: object, **_kwargs: object) -> None: ...

    monkeypatch.setattr(repo, "_run_repo", _run_repo)
    marker = tmp_path / "nxp" / SYNC_INCOMPLETE_MARKER

    with pytest.raises(repo.RepoSyncError):
        repo.init_and_sync(cast("Any", _Cfg()), cast("Any", _Log()), force_init=True)
    assert marker.is_file()

    failing[0] = False
    repo.init_and_sync(cast("Any", _Cfg()), cast("Any", _Log()))
    assert not marker.exists()


@pytest.mark.parametrize("family", ["nxp", "qcom"])
def test_failed_sync_without_init_is_marked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, family: str) -> None:
    ran: list[str] = []

    def _run_repo(argv: list[str], log: object, **_kwargs: object) -> None:
        ran.append(argv[1])
        raise repo.RepoSyncError(argv, 1)

    class _Cfg:
        bsp_family = family
        workspace = tmp_path
        workspace_subdir = family
        repo_url = "https://example.org/m.git"
        repo_branch = "b"
        manifest = "m.xml"

    class _Log:
        def step_start(self, *_args: object, **_kwargs: object) -> None: ...

    monkeypatch.setattr(repo, "_run_repo", _run_repo)
    (tmp_path / family / ".repo").mkdir(parents=True)

    with pytest.raises(repo.RepoSyncError):
        repo.init_and_sync(cast("Any", _Cfg()), cast("Any", _Log()))

    assert ran == ["sync"]
    assert (tmp_path / family / SYNC_INCOMPLETE_MARKER).is_file()


def test_failed_init_leaves_the_checkout_marked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A failed ``repo init`` can have moved the manifest checkout, so the next run must sync."""

    def _run_repo(argv: list[str], log: object, **_kwargs: object) -> None:
        raise repo.RepoSyncError(argv, 1)

    class _Cfg:
        bsp_family = "nxp"
        workspace = tmp_path
        workspace_subdir = "nxp"
        repo_url = "https://example.org/m.git"
        repo_branch = "b"
        manifest = "typo.xml"

    class _Log:
        def step_start(self, *_args: object, **_kwargs: object) -> None: ...

    monkeypatch.setattr(repo, "_run_repo", _run_repo)

    with pytest.raises(repo.RepoSyncError):
        repo.init_and_sync(cast("Any", _Cfg()), cast("Any", _Log()), force_init=True)

    assert (tmp_path / "nxp" / SYNC_INCOMPLETE_MARKER).is_file()
