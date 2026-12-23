"""``probe_cluster`` shows nothing from a config file sccache cannot load."""

from __future__ import annotations

import subprocess

import pytest

from bakar import probes

_LOAD_ERROR = (
    "sccache: error: Failed to load config file\n"
    "sccache: caused by: Failed to load toml config file from /home/u/my conf\n"
    "sccache: caused by: TOML parse error at line 2, column 17\n"
    "  |\n"
)


@pytest.mark.parametrize("returncode", [2, 0])
@pytest.mark.parametrize(
    "quoted",
    [
        '2 | scheduler_url = "user:s3cret@h"\n  |   ^^^\nurl not http or https',
        '5 | token = "s3cret\n  |   ^\ninvalid basic string',
        '2 | "s3cret" = 1\nunknown field `s3cret`, expected one of `auth`',
    ],
)
def test_a_config_load_error_keeps_only_its_position(
    monkeypatch: pytest.MonkeyPatch, returncode: int, quoted: str
) -> None:
    """Without a parseable status, both error branches carry sccache's stderr."""
    status = subprocess.CompletedProcess([], returncode, stdout="", stderr=_LOAD_ERROR + quoted)
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: status)

    error = probes.probe_cluster("http://sched.example:10600").error

    assert error is not None
    assert "s3cret" not in error
    assert "sccache could not load its config file (at line 2, column 17)" in error
    assert "run `SCCACHE_CONF='/home/u/my conf' sccache --show-stats` to read it" in error


@pytest.mark.parametrize("returncode", [2, 0])
def test_a_server_startup_failure_shows_nothing_of_its_reason(monkeypatch: pytest.MonkeyPatch, returncode: int) -> None:
    """The reason quotes the cache endpoint, which can have no scheme to mask by."""
    stderr = (
        "sccache: error: Server startup failed: create redis cache failed: ConfigInvalid (permanent) at , "
        "context: { service: redis, endpoint: user:s3 cret@h:bad } => endpoint is invalid\n\n"
        "Caused by:\n    invalid uri character\n"
    )
    status = subprocess.CompletedProcess([], returncode, stdout="", stderr=stderr)
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: status)

    error = probes.probe_cluster("http://sched.example:10600").error

    assert error is not None
    assert "cret" not in error
    assert "user" not in error
    assert "h:bad" not in error
    assert "sccache could not start its server" in error
    assert "run `sccache --start-server`" in error


def test_any_other_error_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    status = subprocess.CompletedProcess([], 2, stdout="", stderr="connection refused")
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: status)

    assert probes.probe_cluster().error == "sccache --dist-status exited 2: connection refused"
