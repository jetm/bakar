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


def test_any_other_error_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    status = subprocess.CompletedProcess([], 2, stdout="", stderr="connection refused")
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: status)

    assert probes.probe_cluster().error == "sccache --dist-status exited 2: connection refused"
