"""The sccache-dist check fails when ``sccache --dist-status`` exits non-zero."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from bakar.diagnostics import CheckResult, Severity, Status, check_sccache_dist

if TYPE_CHECKING:
    from bakar.config import BuildConfig


def _check(monkeypatch: pytest.MonkeyPatch, stderr: str, *, url: str = "http://host:10600") -> CheckResult:
    """Run the check against a reachable scheduler and a client that exits 2."""

    def _connect(*_a: Any, **_k: Any) -> Any:
        return SimpleNamespace(close=lambda: None)

    status = subprocess.CompletedProcess([], 2, stdout="", stderr=stderr)
    monkeypatch.setattr("bakar.diagnostics.shutil.which", lambda _n: "/usr/bin/sccache")
    monkeypatch.setattr("bakar.diagnostics.socket.create_connection", _connect)
    monkeypatch.setattr("bakar.diagnostics.subprocess.run", lambda *_a, **_k: status)
    cfg = SimpleNamespace(use_sccache_dist=True, sccache_scheduler_url=url)
    return check_sccache_dist(cast("BuildConfig", cfg))


@pytest.mark.parametrize(
    ("stderr", "shown"),
    [
        (
            "sccache: error: Failed to load config file\n"
            "sccache: caused by: Failed to load toml config file from /home/u/conf\n"
            "sccache: caused by: TOML parse error at line 5, column 9\n"
            '5 | token = "s3cret\ninvalid basic string',
            "sccache could not load its config file (at line 5, column 9)",
        ),
        (
            "sccache: error: Server startup failed: create redis cache failed: ConfigInvalid (permanent) at , "
            "context: { service: redis, endpoint: user:s3cret@h:bad } => endpoint is invalid",
            "sccache could not start its server",
        ),
    ],
    ids=["config-load", "server-startup"],
)
def test_a_client_that_cannot_run_blocks_without_its_error(
    monkeypatch: pytest.MonkeyPatch, stderr: str, shown: str
) -> None:
    result = _check(monkeypatch, stderr)

    assert result.status is Status.FAIL
    assert result.severity is Severity.BLOCK
    assert "sccache --dist-status exited 2" in result.message
    assert shown in result.message
    assert "s3cret" not in f"{result.message} {result.fix_hint}"


def test_any_other_error_is_shown_with_the_scheduler_credential_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _check(monkeypatch, "cannot reach http://u:s3cret@host:10600", url="http://u:s3cret@host:10600")

    assert result.status is Status.FAIL
    assert result.severity is Severity.WARN
    assert "cannot reach http://***@host:10600" in result.message
    assert "s3cret" not in result.message


def test_a_silent_failure_only_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    """The client asked here may not be the daemon the build uses, so only a broken config blocks."""
    result = _check(monkeypatch, "")

    assert result.status is Status.FAIL
    assert result.severity is Severity.WARN
    assert result.message == "sccache --dist-status exited 2"
