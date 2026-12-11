"""Unit test for the executable the kas steps spawn.

``run_build()`` in :mod:`bakar.steps.kas_build` is impractical to drive end
to end: it allocates a PTY, starts daemon sampler threads and drives a Rich
progress UI. ``_run_kas_dump`` is the smallest real function that assembles a
kas argv and spawns it, so this test patches ``subprocess.run`` under it and
inspects the argv it was given.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from bakar.steps.kas_build import _run_kas_dump
from tests.conftest import make_build_config

pytestmark = pytest.mark.unit


def test_kas_dump_spawns_plain_kas(tmp_path: Path) -> None:
    cfg = make_build_config(workspace=tmp_path, host_mode=True, ccache=True)
    wrapper = cfg.bsp_root / "wrapper.yml"
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    wrapper.write_text("header:\n  version: 16\n", encoding="utf-8")
    done = subprocess.CompletedProcess(args=[], returncode=0, stdout="header:\n  version: 16\n", stderr="")

    with patch("bakar.steps.kas_build.subprocess.run", return_value=done) as run:
        _run_kas_dump(cfg, wrapper, Path("overlay.yml"))

    argv = run.call_args.args[0]
    assert argv[0] == "kas"
    assert not any("kas-container" in part for part in argv)
