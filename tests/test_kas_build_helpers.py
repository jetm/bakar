"""Hermetic unit tests for the standalone helpers in ``bakar.steps.kas_build``.

These tests exercise the pure-logic helpers around ``run_build``: overlay
materialization, the meta-avocado wrapper writer, the user-YAML
relative-path resolver, the ccache argv builder, the env-dict builder,
the dump branch stripper, the ``kas dump`` driver, and the stale
bitbake lock cleaner. Every test runs entirely against ``tmp_path``
with no network, no Docker, no real subprocess; bare ``subprocess.run``
is monkey-patched at the ``bakar.steps.kas_yaml.subprocess.run``
attribute so the underlying logic in ``_run_kas_dump`` runs end-to-end
against in-memory fixtures.

``run_build`` and its ``handle_line`` closure are intentionally NOT
exercised here - they are kernel-PTY + threading orchestration with no
testable logic seam and remain ``# pragma: no cover`` in the source.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import socket
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from bakar import lock_gate, proc_tree
from bakar.bsp_model import get_model
from bakar.build_layout import GENERATED_BUILD_YAML
from bakar.config import BuildConfig
from bakar.kas_errors import KasConfigError
from bakar.native_ledger import CaptureResult
from bakar.observability import RunLogger
from bakar.steps import kas_env, kas_overlay, kas_pty
from bakar.steps.kas_artifacts import (
    NativeRunSummary,
    _find_oe_eventlog,
    copy_oe_eventlog_to_run_dir,
    persist_run_artifacts,
)
from bakar.steps.kas_build import (
    KasBuildContext,
    LockHeldByPeerError,
    _autocalibrate_psi,
    _build_fail_reason,
    _inject_literal_ccache,
    clear_stale_bitbake_locks,
    lock_owner_marker,
    run_build,
    run_shell_live,
)
from bakar.steps.kas_env import _build_env
from bakar.steps.kas_overlay import materialize_overlay
from bakar.steps.kas_pty import _PtyOutcome
from bakar.steps.kas_shell import (
    KasSubcommand,
    ShellCapture,
    _finish_step,
    run_kas_subcommand,
    run_shell_capture,
)
from bakar.steps.kas_yaml import (
    _build_kas_arg,
    _entry_without_bakar_sections,
    _resolve_user_yaml,
    _run_kas_dump,
    _strip_branch_from_dump,
    _write_meta_avocado_wrapper,
    regenerate_yaml,
)
from bakar.user_config import load_user_config

pytestmark = pytest.mark.unit

# ---------------------------------------------------------------------------
# Config fixtures
# ---------------------------------------------------------------------------


def _make_nxp_cfg(workspace: Path) -> BuildConfig:
    """Construct a minimal NXP BuildConfig anchored at ``workspace``.

    The ``nxp`` subdirectory is created so ``cfg.bsp_root`` resolves to
    a real directory; helpers that ``mkdir(parents=True, exist_ok=True)``
    or read/write inside ``bsp_root`` can run unchanged.
    """
    bsp_root = workspace / "nxp"
    bsp_root.mkdir(parents=True, exist_ok=True)
    cfg = BuildConfig(
        workspace=workspace,
        bsp_family="nxp",
        machine="imx8mp-var-dart",
        distro="fsl-imx-xwayland",
        image="core-image-minimal",
        manifest="imx-6.6.52-2.2.2.xml",
        repo_url="https://example.invalid/repo.git",
        repo_branch="scarthgap",
    )
    cfg.bitbake_bin_path.mkdir(parents=True, exist_ok=True)
    return cfg


def _make_meta_avocado_cfg(workspace: Path) -> tuple[BuildConfig, Path]:
    """Construct a generic BuildConfig pointing at a meta-avocado YAML.

    Returns ``(cfg, kas_yaml)`` where ``kas_yaml`` lives inside a
    ``meta-avocado`` directory under ``workspace``. ``cfg.is_meta_avocado``
    is True for this config and ``cfg.bsp_root`` is
    ``workspace/build-<stem>``.
    """
    # Directly under the workspace: a checkout anywhere else gets an absolute wrapper.
    meta = workspace / "meta-avocado"
    kas_dir = meta / "kas" / "machine"
    kas_dir.mkdir(parents=True, exist_ok=True)
    kas_yaml = kas_dir / "qemux86-64.yml"
    kas_yaml.write_text("header:\n  version: 16\n", encoding="utf-8")
    cfg = BuildConfig(
        workspace=workspace,
        bsp_family="generic",
        machine="generic",
        distro="generic",
        image="generic",
        manifest="",
        repo_url="",
        repo_branch="",
        kas_yaml_override=kas_yaml,
    )
    cfg.bsp_root.mkdir(parents=True, exist_ok=True)
    return cfg, kas_yaml


# ---------------------------------------------------------------------------
# materialize_overlay
# ---------------------------------------------------------------------------


def test_materialize_overlay_copies_to_bsp_root(tmp_path: Path) -> None:
    """The overlay file is copied into ``<bsp_root>/.bakar/overlays/``."""
    cfg = _make_nxp_cfg(tmp_path)
    overlay = tmp_path / "src-overlay.yml"
    overlay.write_text('local_conf_header:\n  bakar: |\n    BB_NUMBER_THREADS = "4"\n', encoding="utf-8")

    rel = materialize_overlay(cfg, overlay)

    dest = cfg.bsp_root / rel
    assert dest.is_file()
    assert not dest.is_symlink()
    assert dest.read_text(encoding="utf-8") == overlay.read_text(encoding="utf-8")


def test_materialize_overlay_returns_relative_to_bsp_root(tmp_path: Path) -> None:
    """The returned path is relative to ``cfg.bsp_root`` (overlay name preserved)."""
    cfg = _make_nxp_cfg(tmp_path)
    overlay = tmp_path / "tuning.yml"
    overlay.write_text("# overlay\n", encoding="utf-8")

    rel = materialize_overlay(cfg, overlay)

    assert rel.is_absolute() is False
    assert rel.parts[-1] == "tuning.yml"
    assert rel.parts[0] == ".bakar"


def test_materialize_overlay_overwrites_existing_destination(tmp_path: Path) -> None:
    """Every invocation refreshes the destination file byte-for-byte."""
    cfg = _make_nxp_cfg(tmp_path)
    overlay = tmp_path / "overlay.yml"
    overlay.write_text("first\n", encoding="utf-8")
    first_rel = materialize_overlay(cfg, overlay)
    assert (cfg.bsp_root / first_rel).read_text(encoding="utf-8") == "first\n"

    overlay.write_text("second\n", encoding="utf-8")
    second_rel = materialize_overlay(cfg, overlay)

    assert second_rel == first_rel
    assert (cfg.bsp_root / second_rel).read_text(encoding="utf-8") == "second\n"


# ---------------------------------------------------------------------------
# _write_meta_avocado_wrapper
# ---------------------------------------------------------------------------


def test_write_meta_avocado_wrapper_returns_bsp_root_wrapper_path(tmp_path: Path) -> None:
    """Wrapper lands at ``<bsp_root>/avocado-wrapper.yml`` and content is well-formed."""
    cfg, kas_yaml = _make_meta_avocado_cfg(tmp_path)

    wrapper = _write_meta_avocado_wrapper(cfg, kas_yaml)

    assert wrapper == cfg.bsp_root / "avocado-wrapper.yml"
    assert wrapper.is_file()
    parsed = yaml.safe_load(wrapper.read_text(encoding="utf-8"))
    assert parsed["header"]["version"] == 16
    assert parsed["repos"]["meta-avocado"]["path"] == "meta-avocado"
    include = parsed["header"]["includes"][0]
    assert include["repo"] == "meta-avocado"
    # The file path is relative to the meta-avocado boundary.
    assert include["file"] == "kas/machine/qemux86-64.yml"


def test_write_meta_avocado_wrapper_names_the_repo_the_yaml_lives_in(tmp_path: Path) -> None:
    """An entry YAML in a repo beside meta-avocado is included from *that* repo.

    An entitled build starts from a private repo that includes the public
    meta-avocado config across repos, because kas refuses to concatenate config
    files belonging to two different repositories. The wrapper has to name the
    repo the entry file actually lives in; naming meta-avocado would point kas
    at a file that is not there.
    """
    meta = tmp_path / "meta-avocado"
    (meta / "kas").mkdir(parents=True)
    private = tmp_path / "meta-avocado-cve"
    private.mkdir()
    entry = private / "qemuarm64-sbom-cve.yml"
    entry.write_text("header:\n  version: 16\n", encoding="utf-8")
    cfg = BuildConfig(
        workspace=tmp_path,
        bsp_family="generic",
        machine="generic",
        distro="generic",
        image="generic",
        manifest="",
        repo_url="",
        repo_branch="",
        kas_yaml_override=entry,
    )
    cfg.bsp_root.mkdir(parents=True, exist_ok=True)

    wrapper = _write_meta_avocado_wrapper(cfg, entry)

    parsed = yaml.safe_load(wrapper.read_text(encoding="utf-8"))
    include = parsed["header"]["includes"][0]
    assert include["repo"] == "meta-avocado-cve"
    assert include["file"] == "qemuarm64-sbom-cve.yml"
    assert parsed["repos"]["meta-avocado-cve"]["path"] == "meta-avocado-cve"
    # kas defaults an absent `layers:` key to {'': None} (repo root as an
    # enabled bitbake layer), so it demands repo_root/conf/layer.conf. This
    # sibling directory is a build-invocation workspace, not a bitbake layer
    # source - nothing else in the kas config graph supplies layers for it
    # the way meta-avocado's own machine YAML does for the "meta-avocado"
    # repo key. The wrapper must zero its layers explicitly.
    assert parsed["repos"]["meta-avocado-cve"]["layers"] == {}


def test_write_meta_avocado_wrapper_raises_outside_meta_avocado(tmp_path: Path) -> None:
    """A YAML outside any ``meta-avocado`` parent triggers ``RuntimeError``."""
    cfg = _make_nxp_cfg(tmp_path)
    stray = tmp_path / "not-meta-avocado" / "yaml.yml"
    stray.parent.mkdir()
    stray.write_text("header: {}\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="meta-avocado"):
        _write_meta_avocado_wrapper(cfg, stray)


def test_write_meta_avocado_wrapper_worktree_pins_absolute_path(meta_avocado_worktree_layout) -> None:
    """A kas file in a linked worktree yields an absolute path under repo ``meta-avocado``."""
    layout = meta_avocado_worktree_layout
    cfg = BuildConfig(
        workspace=layout.ws,
        bsp_family="generic",
        machine="generic",
        distro="generic",
        image="generic",
        manifest="",
        repo_url="",
        repo_branch="",
        kas_yaml_override=layout.kas_yaml,
    )
    assert cfg.bsp_root == layout.ws / "build-m-wt1"
    cfg.bsp_root.mkdir(parents=True, exist_ok=True)

    wrapper = _write_meta_avocado_wrapper(cfg, layout.kas_yaml)

    assert wrapper == cfg.bsp_root / "avocado-wrapper.yml"
    data = yaml.safe_load(wrapper.read_text(encoding="utf-8"))
    assert data["repos"] == {"meta-avocado": {"path": str(layout.worktree)}}
    assert data["header"]["includes"] == [{"repo": "meta-avocado", "file": "kas/machine/m.yml"}]
    assert "wt1" not in data["repos"]


# ---------------------------------------------------------------------------
# _resolve_user_yaml
# ---------------------------------------------------------------------------


def test_resolve_user_yaml_returns_relative_when_inside_bsp_root(tmp_path: Path) -> None:
    """A YAML living inside ``bsp_root`` is returned as a relative path."""
    cfg = _make_nxp_cfg(tmp_path)
    kas_yaml = cfg.bsp_root / "kas-nxp.yml"
    kas_yaml.write_text("# kas\n", encoding="utf-8")

    rel = _resolve_user_yaml(cfg, kas_yaml)

    assert rel == kas_yaml.relative_to(cfg.bsp_root)
    assert rel.is_absolute() is False


def test_resolve_user_yaml_raises_when_outside_bsp_root(tmp_path: Path) -> None:
    """Non-meta-avocado config: a YAML outside ``bsp_root`` raises ``RuntimeError``."""
    cfg = _make_nxp_cfg(tmp_path)
    outside = tmp_path / "elsewhere" / "kas.yml"
    outside.parent.mkdir()
    outside.write_text("# kas\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="outside bsp_root"):
        _resolve_user_yaml(cfg, outside)


def test_resolve_user_yaml_meta_avocado_path_via_symlink(tmp_path: Path) -> None:
    """meta-avocado branch: the path is expressed via the ``meta-avocado`` symlink."""
    cfg, kas_yaml = _make_meta_avocado_cfg(tmp_path)
    assert cfg.is_meta_avocado is True

    rel = _resolve_user_yaml(cfg, kas_yaml)

    assert rel.parts[0] == "meta-avocado"
    assert rel.as_posix().endswith("kas/machine/qemux86-64.yml")


# ---------------------------------------------------------------------------
# _build_env
# ---------------------------------------------------------------------------


def test_build_env_returns_minimum_required_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``_build_env`` always populates KAS_WORK_DIR, PATH, HOME, and NPROC."""
    monkeypatch.delenv("NPROC", raising=False)
    cfg = _make_nxp_cfg(tmp_path)

    env = _build_env(cfg)

    assert env["KAS_WORK_DIR"] == str(cfg.bsp_root)
    assert "PATH" in env
    assert "HOME" in env
    assert env["NPROC"] != ""


def test_build_env_kas_work_dir_points_at_bsp_root(tmp_path: Path) -> None:
    """For non-meta-avocado builds, KAS_WORK_DIR equals ``cfg.bsp_root``."""
    cfg = _make_nxp_cfg(tmp_path)

    env = _build_env(cfg)

    assert env["KAS_WORK_DIR"] == str(cfg.bsp_root)
    assert env["KAS_WORK_DIR"].endswith("/nxp")


def test_build_env_nproc_defaults_when_unset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """NPROC falls back to ``os.cpu_count()`` (or 16) when the env var is absent."""
    monkeypatch.delenv("NPROC", raising=False)
    cfg = _make_nxp_cfg(tmp_path)

    env = _build_env(cfg)

    assert int(env["NPROC"]) >= 1


# ---------------------------------------------------------------------------
# _strip_branch_from_dump
# ---------------------------------------------------------------------------


def test_strip_branch_from_dump_removes_branch_when_commit_present(tmp_path: Path) -> None:
    """When both ``commit:`` and ``branch:`` are present, ``branch:`` is stripped."""
    dump = tmp_path / "avocado-bakar.yml"
    dump.write_text(
        "header:\n"
        "  version: 16\n"
        "repos:\n"
        "  meta-foo:\n"
        "    url: https://example.invalid/meta-foo.git\n"
        "    commit: deadbeefcafe1234567890\n"
        "    branch: scarthgap\n",
        encoding="utf-8",
    )

    result = _strip_branch_from_dump(dump)

    assert result is None  # mutates in place; returns None
    rewritten = dump.read_text(encoding="utf-8")
    assert "branch:" not in rewritten
    assert "commit:" in rewritten
    assert "deadbeefcafe1234567890" in rewritten


def test_strip_branch_from_dump_leaves_branch_alone_when_commit_absent(tmp_path: Path) -> None:
    """A repo with ``branch:`` but no ``commit:`` is untouched."""
    dump = tmp_path / "avocado-bakar.yml"
    original = (
        "header:\n"
        "  version: 16\n"
        "repos:\n"
        "  meta-bar:\n"
        "    url: https://example.invalid/meta-bar.git\n"
        "    branch: scarthgap\n"
    )
    dump.write_text(original, encoding="utf-8")

    _strip_branch_from_dump(dump)

    # File content equivalent: branch key still present, value unchanged.
    parsed = yaml.safe_load(dump.read_text(encoding="utf-8"))
    assert parsed["repos"]["meta-bar"]["branch"] == "scarthgap"


def test_strip_branch_from_dump_handles_missing_repos_block(tmp_path: Path) -> None:
    """A dump without a ``repos:`` mapping is a no-op (no exception)."""
    dump = tmp_path / "avocado-bakar.yml"
    dump.write_text("header:\n  version: 16\n", encoding="utf-8")

    _strip_branch_from_dump(dump)

    # Content unchanged after the early-return path.
    assert yaml.safe_load(dump.read_text(encoding="utf-8")) == {"header": {"version": 16}}


# ---------------------------------------------------------------------------
# _entry_without_bakar_sections
# ---------------------------------------------------------------------------


def test_entry_without_bakar_sections_filters_owned_layers(tmp_path: Path) -> None:
    """A valid generated entry is rewritten without ``meta-bakar-*`` repos."""
    entry = tmp_path / GENERATED_BUILD_YAML
    entry.write_text(
        "header:\n  version: 16\nrepos:\n  meta-bakar-x:\n    url: u\n  meta-keep:\n    url: v\n",
        encoding="utf-8",
    )

    result = _entry_without_bakar_sections(entry)

    assert result != entry
    parsed = yaml.safe_load(result.read_text(encoding="utf-8"))
    assert "meta-keep" in parsed["repos"]
    assert "meta-bakar-x" not in parsed["repos"]


@pytest.mark.parametrize(
    "payload",
    [
        b"header:\n  date: 2026-02-30\n",
        b"header: \xff\xfe\n",
        b"[" * 100000 + b"]" * 100000,
    ],
    ids=["impossible-date", "invalid-utf8", "deep-nesting"],
)
def test_entry_without_bakar_sections_returns_unparseable_entry(tmp_path: Path, payload: bytes) -> None:
    """An entry safe_load rejects with a non-YAMLError is returned unchanged, not raised."""
    entry = tmp_path / GENERATED_BUILD_YAML
    entry.write_bytes(payload)

    assert _entry_without_bakar_sections(entry) == entry


# ---------------------------------------------------------------------------
# _run_kas_dump
# ---------------------------------------------------------------------------


def _completed(returncode: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    """Build a ``CompletedProcess`` with str output (matches text=True)."""
    return subprocess.CompletedProcess(args=["kas", "dump"], returncode=returncode, stdout=stdout, stderr=stderr)


DUMP_YAML = (
    "header:\n"
    "  version: 16\n"
    "repos:\n"
    "  meta-foo:\n"
    "    url: https://example.invalid/meta-foo.git\n"
    "    commit: deadbeefcafe1234567890\n"
    "    branch: scarthgap\n"
)


def test_run_kas_dump_success_writes_dump_and_strips_branch(tmp_path: Path) -> None:
    """First-try success: dump is written, ``_strip_branch_from_dump`` runs."""
    cfg = _make_nxp_cfg(tmp_path)
    wrapper = cfg.bsp_root / "avocado-wrapper.yml"
    wrapper.write_text("header:\n  version: 16\n", encoding="utf-8")
    overlay_rel = materialize_overlay(cfg, _write_overlay(tmp_path, "overlay.yml"))

    with patch("bakar.steps.kas_yaml.subprocess.run", return_value=_completed(0, stdout=DUMP_YAML)) as run:
        dump = _run_kas_dump(cfg, wrapper, overlay_rel)

    assert dump == cfg.bsp_root / "avocado-bakar.yml"
    assert dump.is_file()
    # _strip_branch_from_dump ran on the written file.
    text = dump.read_text(encoding="utf-8")
    assert "commit:" in text
    assert "branch:" not in text
    assert run.call_count == 1


def test_run_kas_dump_retries_on_rebased_remote_branch(tmp_path: Path) -> None:
    """First call fails with the rebase marker; retry with ``--skip repos_checkout`` succeeds."""
    cfg = _make_nxp_cfg(tmp_path)
    wrapper = cfg.bsp_root / "avocado-wrapper.yml"
    wrapper.write_text("header:\n  version: 16\n", encoding="utf-8")
    overlay_rel = materialize_overlay(cfg, _write_overlay(tmp_path, "overlay.yml"))

    responses = [
        _completed(1, stderr="error: origin/scarthgap does not contain commit deadbeef"),
        _completed(0, stdout=DUMP_YAML),
    ]
    with patch("bakar.steps.kas_yaml.subprocess.run", side_effect=responses) as run:
        dump = _run_kas_dump(cfg, wrapper, overlay_rel)

    assert dump.is_file()
    assert run.call_count == 2
    # The retry call must include the --skip repos_checkout flag.
    retry_argv = run.call_args_list[1].args[0]
    assert "--skip" in retry_argv
    assert "repos_checkout" in retry_argv
    # Stripping ran on the retry output too.
    assert "branch:" not in dump.read_text(encoding="utf-8")


def test_run_kas_dump_raises_when_initial_failure_is_unrecognised(tmp_path: Path) -> None:
    """A non-zero exit without the rebase marker raises ``RuntimeError`` (no retry)."""
    cfg = _make_nxp_cfg(tmp_path)
    wrapper = cfg.bsp_root / "avocado-wrapper.yml"
    wrapper.write_text("header:\n  version: 16\n", encoding="utf-8")
    overlay_rel = materialize_overlay(cfg, _write_overlay(tmp_path, "overlay.yml"))

    with (
        patch(
            "bakar.steps.kas_yaml.subprocess.run",
            return_value=_completed(2, stderr="syntax error in YAML"),
        ) as run,
        pytest.raises(RuntimeError, match="kas dump failed"),
    ):
        _run_kas_dump(cfg, wrapper, overlay_rel)

    assert run.call_count == 1


def _write_overlay(tmp_path: Path, name: str) -> Path:
    """Write a placeholder overlay file outside any BSP root for materialization tests."""
    p = tmp_path / name
    p.write_text('local_conf_header:\n  bakar: |\n    BB_NUMBER_THREADS = "4"\n', encoding="utf-8")
    return p


# ---------------------------------------------------------------------------
# clear_stale_bitbake_locks
# ---------------------------------------------------------------------------


def _seed_build_dir(cfg: BuildConfig) -> Path:
    """Create ``<bsp_root>/build/`` and return the path."""
    build_dir = cfg.bsp_root / "build"
    build_dir.mkdir(parents=True, exist_ok=True)
    return build_dir


def _write_marker(cfg: BuildConfig, host: str) -> Path:
    """Write ``host`` into the ownership marker and return its path."""
    marker = lock_gate.lock_marker_path(cfg)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(host, encoding="utf-8")
    return marker


def test_clear_stale_bitbake_locks_dead_pid_lock_is_removed(tmp_path: Path) -> None:
    """A lock owned by a dead PID is removed and reported (confirmed-local fs, no marker)."""
    cfg = _make_nxp_cfg(tmp_path)
    build = _seed_build_dir(cfg)
    lock = build / "bitbake.lock"
    lock.write_text("999999\n", encoding="utf-8")

    def _raise_dead(_pid: int, _sig: int) -> None:
        raise ProcessLookupError

    with (
        patch("bakar.steps.kas_lock.os.kill", side_effect=_raise_dead),
        patch("bakar.mounts.is_path_on_nfs", return_value=False),
    ):
        outcome = clear_stale_bitbake_locks(cfg)

    assert lock in outcome.removed
    assert outcome.refusal is None
    assert not lock.exists()


def test_clear_stale_bitbake_locks_orphan_sockets_removed_with_no_lock(tmp_path: Path) -> None:
    """Sockets present without a lock file are removed unconditionally (confirmed-local fs)."""
    cfg = _make_nxp_cfg(tmp_path)
    build = _seed_build_dir(cfg)
    bb_sock = build / "bitbake.sock"
    hs_sock = build / "hashserve.sock"
    bb_sock.write_text("", encoding="utf-8")
    hs_sock.write_text("", encoding="utf-8")
    assert not (build / "bitbake.lock").exists()

    with patch("bakar.mounts.is_path_on_nfs", return_value=False):
        outcome = clear_stale_bitbake_locks(cfg)

    assert bb_sock in outcome.removed
    assert hs_sock in outcome.removed
    assert outcome.refusal is None
    assert not bb_sock.exists()
    assert not hs_sock.exists()


def test_clear_stale_bitbake_locks_live_bitbake_pid_leaves_lock(tmp_path: Path) -> None:
    """A live, ACTIVE PID whose ``/proc`` cmdline contains ``bitbake`` refuses as held-locally (row 5)."""
    cfg = _make_nxp_cfg(tmp_path)
    build = _seed_build_dir(cfg)
    lock = build / "bitbake.lock"
    lock.write_text("1234\n", encoding="utf-8")

    # os.kill(pid, 0) must succeed (return None) to signal the PID is alive.
    # Then the cmdline path is read and 'bitbake' must be detected. The
    # source reads /proc/<pid>/cmdline via Path.exists / Path.read_bytes,
    # so patch the Path methods directly rather than mocking the filesystem.
    real_read_bytes = type(lock).read_bytes
    real_exists = type(lock).exists

    def fake_exists(self: Path) -> bool:
        if str(self) == "/proc/1234/cmdline":
            return True
        return real_exists(self)

    def fake_read_bytes(self: Path) -> bytes:
        if str(self) == "/proc/1234/cmdline":
            return b"bitbake-server\x00--server-only\x00"
        return real_read_bytes(self)

    # Activity beyond the bare server PID (a worker) - genuine held-locally.
    active_procs = proc_tree._ScopedProcs(cooker=frozenset({1234}), all_pids=frozenset({1234, 1235}))

    with (
        patch("bakar.steps.kas_lock.os.kill", return_value=None),
        patch("bakar.steps.kas_lock.Path.exists", new=fake_exists),
        patch("bakar.steps.kas_lock.Path.read_bytes", new=fake_read_bytes),
        patch("bakar.mounts.is_path_on_nfs", return_value=False),
        patch("bakar.steps.kas_lock.proc_tree._collect_build_pids", return_value=active_procs),
    ):
        outcome = clear_stale_bitbake_locks(cfg)

    assert outcome.removed == []
    assert outcome.refusal is not None
    assert outcome.refusal.reason == "held-locally"
    assert outcome.refusal.pid == 1234
    assert lock.exists()
    assert lock.read_text(encoding="utf-8").strip() == "1234"


def test_clear_stale_bitbake_locks_live_non_bitbake_pid_removes_lock(tmp_path: Path) -> None:
    """A live PID whose cmdline is NOT bitbake gets the lock removed (row 5, reused PID)."""
    cfg = _make_nxp_cfg(tmp_path)
    build = _seed_build_dir(cfg)
    lock = build / "bitbake.lock"
    lock.write_text("4321\n", encoding="utf-8")

    real_read_bytes = type(lock).read_bytes
    real_exists = type(lock).exists

    def fake_exists(self: Path) -> bool:
        if str(self) == "/proc/4321/cmdline":
            return True
        return real_exists(self)

    def fake_read_bytes(self: Path) -> bytes:
        if str(self) == "/proc/4321/cmdline":
            return b"vim\x00/etc/hosts\x00"
        return real_read_bytes(self)

    with (
        patch("bakar.steps.kas_lock.os.kill", return_value=None),
        patch("bakar.steps.kas_lock.Path.exists", new=fake_exists),
        patch("bakar.steps.kas_lock.Path.read_bytes", new=fake_read_bytes),
        patch("bakar.mounts.is_path_on_nfs", return_value=False),
    ):
        outcome = clear_stale_bitbake_locks(cfg)

    assert lock in outcome.removed
    assert outcome.refusal is None
    assert not lock.exists()


def test_clear_stale_bitbake_locks_no_lock_no_sockets_returns_empty(tmp_path: Path) -> None:
    """When neither lock nor sockets exist, the cleaner returns an empty removed list."""
    cfg = _make_nxp_cfg(tmp_path)
    _seed_build_dir(cfg)

    with patch("bakar.mounts.is_path_on_nfs", return_value=False):
        outcome = clear_stale_bitbake_locks(cfg)

    assert outcome.removed == []
    assert outcome.refusal is None


def test_clear_stale_bitbake_locks_peer_marker_no_lock_refuses_and_touches_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Row 1: a foreign marker refuses, and the marker file is left byte-identical."""
    cfg = _make_nxp_cfg(tmp_path)
    _seed_build_dir(cfg)
    marker = _write_marker(cfg, "peer-host")
    monkeypatch.setattr(socket, "gethostname", lambda: "this-host")

    outcome = clear_stale_bitbake_locks(cfg)

    assert outcome.removed == []
    assert outcome.refusal is not None
    assert outcome.refusal.reason == "peer-held"
    assert outcome.refusal.host == "peer-host"
    # The critical regression check: the marker itself must be untouched.
    assert marker.read_text(encoding="utf-8") == "peer-host"


def test_clear_stale_bitbake_locks_peer_marker_lock_present_refuses_and_removes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Row 1 also fires with a lock present: nothing gets removed."""
    cfg = _make_nxp_cfg(tmp_path)
    build = _seed_build_dir(cfg)
    lock = build / "bitbake.lock"
    lock.write_text("4242\n", encoding="utf-8")
    _write_marker(cfg, "peer-host")
    monkeypatch.setattr(socket, "gethostname", lambda: "this-host")

    outcome = clear_stale_bitbake_locks(cfg)

    assert outcome.removed == []
    assert outcome.refusal is not None
    assert outcome.refusal.reason == "peer-held"
    assert lock.exists()


def test_clear_stale_bitbake_locks_garbled_marker_never_classified_as_peer_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A torn/multiline marker is garbled -> treated as absent, never peer-held."""
    cfg = _make_nxp_cfg(tmp_path)
    build_dir = _seed_build_dir(cfg)
    marker = lock_gate.lock_marker_path(cfg)
    marker.write_text("hosta\nhostb\n", encoding="utf-8")
    monkeypatch.setattr(socket, "gethostname", lambda: "this-host")

    with patch("bakar.mounts.is_path_on_nfs", return_value=False):
        outcome = clear_stale_bitbake_locks(cfg)

    assert outcome.refusal is None or outcome.refusal.reason != "peer-held"
    assert not (build_dir / "bitbake.lock").exists()


def test_clear_stale_bitbake_locks_empty_lock_not_removed_local_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty/unparseable lock is a server mid-startup, never removed (row 3)."""
    cfg = _make_nxp_cfg(tmp_path)
    build = _seed_build_dir(cfg)
    lock = build / "bitbake.lock"
    lock.write_text("", encoding="utf-8")
    _write_marker(cfg, "this-host")
    monkeypatch.setattr(socket, "gethostname", lambda: "this-host")

    outcome = clear_stale_bitbake_locks(cfg)

    assert outcome.removed == []
    assert outcome.refusal is None
    assert lock.exists()


def test_clear_stale_bitbake_locks_empty_lock_not_removed_no_marker_confirmed_local(
    tmp_path: Path,
) -> None:
    """Row 5: an unparseable lock on a confirmed-local fs is left intact, no refusal."""
    cfg = _make_nxp_cfg(tmp_path)
    build = _seed_build_dir(cfg)
    lock = build / "bitbake.lock"
    lock.write_text("not-a-pid\n", encoding="utf-8")

    with patch("bakar.mounts.is_path_on_nfs", return_value=False):
        outcome = clear_stale_bitbake_locks(cfg)

    assert outcome.removed == []
    assert outcome.refusal is None
    assert lock.exists()


def test_clear_stale_bitbake_locks_local_marker_live_pid_refuses_held_locally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Row 3: a local-owned marker with a live, ACTIVE bitbake PID refuses; nothing removed."""
    cfg = _make_nxp_cfg(tmp_path)
    build = _seed_build_dir(cfg)
    lock = build / "bitbake.lock"
    lock.write_text("1234\n", encoding="utf-8")
    _write_marker(cfg, "this-host")
    monkeypatch.setattr(socket, "gethostname", lambda: "this-host")

    real_read_bytes = type(lock).read_bytes
    real_exists = type(lock).exists

    def fake_exists(self: Path) -> bool:
        if str(self) == "/proc/1234/cmdline":
            return True
        return real_exists(self)

    def fake_read_bytes(self: Path) -> bytes:
        if str(self) == "/proc/1234/cmdline":
            return b"bitbake-server\x00--server-only\x00"
        return real_read_bytes(self)

    # Activity beyond the bare server PID (a worker) - genuine held-locally.
    active_procs = proc_tree._ScopedProcs(cooker=frozenset({1234}), all_pids=frozenset({1234, 1235}))

    with (
        patch("bakar.steps.kas_lock.os.kill", return_value=None),
        patch("bakar.steps.kas_lock.Path.exists", new=fake_exists),
        patch("bakar.steps.kas_lock.Path.read_bytes", new=fake_read_bytes),
        patch("bakar.steps.kas_lock.proc_tree._collect_build_pids", return_value=active_procs),
    ):
        outcome = clear_stale_bitbake_locks(cfg)

    assert outcome.removed == []
    assert outcome.refusal is not None
    assert outcome.refusal.reason == "held-locally"
    assert outcome.refusal.pid == 1234
    assert lock.exists()


def test_clear_stale_bitbake_locks_local_marker_idle_pid_not_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Row 3: a local-owned marker with a live but IDLE bitbake PID is NOT held-locally.

    A bare cookerdaemon (no worker/client descendants) is bitbake's warm-daemon
    reconnect happy path - refusing here would regress the next build on this
    node into a refusal instead of a reconnect.
    """
    cfg = _make_nxp_cfg(tmp_path)
    build = _seed_build_dir(cfg)
    lock = build / "bitbake.lock"
    lock.write_text("1234\n", encoding="utf-8")
    _write_marker(cfg, "this-host")
    monkeypatch.setattr(socket, "gethostname", lambda: "this-host")

    real_read_bytes = type(lock).read_bytes
    real_exists = type(lock).exists

    def fake_exists(self: Path) -> bool:
        if str(self) == "/proc/1234/cmdline":
            return True
        return real_exists(self)

    def fake_read_bytes(self: Path) -> bytes:
        if str(self) == "/proc/1234/cmdline":
            return b"bitbake-server\x00--server-only\x00"
        return real_read_bytes(self)

    # Only the bare server PID - no worker/client descendants.
    idle_procs = proc_tree._ScopedProcs(cooker=frozenset({1234}), all_pids=frozenset({1234}))

    with (
        patch("bakar.steps.kas_lock.os.kill", return_value=None),
        patch("bakar.steps.kas_lock.Path.exists", new=fake_exists),
        patch("bakar.steps.kas_lock.Path.read_bytes", new=fake_read_bytes),
        patch("bakar.steps.kas_lock.proc_tree._collect_build_pids", return_value=idle_procs),
    ):
        outcome = clear_stale_bitbake_locks(cfg)

    assert outcome.removed == []
    assert outcome.refusal is None
    assert lock.exists()


def test_clear_stale_bitbake_locks_local_marker_dead_pid_removes_lock_and_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Row 3: a local-owned marker with a dead PID removes the lock AND the marker."""
    cfg = _make_nxp_cfg(tmp_path)
    build = _seed_build_dir(cfg)
    lock = build / "bitbake.lock"
    lock.write_text("999999\n", encoding="utf-8")
    marker = _write_marker(cfg, "this-host")
    monkeypatch.setattr(socket, "gethostname", lambda: "this-host")

    def _raise_dead(_pid: int, _sig: int) -> None:
        raise ProcessLookupError

    with patch("bakar.steps.kas_lock.os.kill", side_effect=_raise_dead):
        outcome = clear_stale_bitbake_locks(cfg)

    assert lock in outcome.removed
    assert outcome.refusal is None
    assert not lock.exists()
    assert not marker.exists()


def test_clear_stale_bitbake_locks_no_marker_lock_present_live_bitbake_confirmed_local_refuses(
    tmp_path: Path,
) -> None:
    """Row 5's new behavior: no marker + a live, ACTIVE bitbake lock on confirmed-local fs refuses."""
    cfg = _make_nxp_cfg(tmp_path)
    build = _seed_build_dir(cfg)
    lock = build / "bitbake.lock"
    lock.write_text("1234\n", encoding="utf-8")

    real_read_bytes = type(lock).read_bytes
    real_exists = type(lock).exists

    def fake_exists(self: Path) -> bool:
        if str(self) == "/proc/1234/cmdline":
            return True
        return real_exists(self)

    def fake_read_bytes(self: Path) -> bytes:
        if str(self) == "/proc/1234/cmdline":
            return b"bitbake-server\x00--server-only\x00"
        return real_read_bytes(self)

    # Activity beyond the bare server PID (a worker) - genuine held-locally.
    active_procs = proc_tree._ScopedProcs(cooker=frozenset({1234}), all_pids=frozenset({1234, 1235}))

    with (
        patch("bakar.steps.kas_lock.os.kill", return_value=None),
        patch("bakar.steps.kas_lock.Path.exists", new=fake_exists),
        patch("bakar.steps.kas_lock.Path.read_bytes", new=fake_read_bytes),
        patch("bakar.mounts.is_path_on_nfs", return_value=False),
        patch("bakar.steps.kas_lock.proc_tree._collect_build_pids", return_value=active_procs),
    ):
        outcome = clear_stale_bitbake_locks(cfg)

    assert outcome.removed == []
    assert outcome.refusal is not None
    assert outcome.refusal.reason == "held-locally"


def test_clear_stale_bitbake_locks_no_marker_lock_present_idle_bitbake_confirmed_local_not_refused(
    tmp_path: Path,
) -> None:
    """Row 5: a live but IDLE bitbake lock (bare cookerdaemon, no worker/client) is NOT held-locally.

    bitbake's warm-daemon reconnect is a documented happy path (stress-parse
    relies on it staying up); refusing here would regress the next build to
    a refusal instead of a reconnect.
    """
    cfg = _make_nxp_cfg(tmp_path)
    build = _seed_build_dir(cfg)
    lock = build / "bitbake.lock"
    lock.write_text("1234\n", encoding="utf-8")

    real_read_bytes = type(lock).read_bytes
    real_exists = type(lock).exists

    def fake_exists(self: Path) -> bool:
        if str(self) == "/proc/1234/cmdline":
            return True
        return real_exists(self)

    def fake_read_bytes(self: Path) -> bytes:
        if str(self) == "/proc/1234/cmdline":
            return b"bitbake-server\x00--server-only\x00"
        return real_read_bytes(self)

    # Only the bare server PID - no worker/client descendants.
    idle_procs = proc_tree._ScopedProcs(cooker=frozenset({1234}), all_pids=frozenset({1234}))

    with (
        patch("bakar.steps.kas_lock.os.kill", return_value=None),
        patch("bakar.steps.kas_lock.Path.exists", new=fake_exists),
        patch("bakar.steps.kas_lock.Path.read_bytes", new=fake_read_bytes),
        patch("bakar.mounts.is_path_on_nfs", return_value=False),
        patch("bakar.steps.kas_lock.proc_tree._collect_build_pids", return_value=idle_procs),
    ):
        outcome = clear_stale_bitbake_locks(cfg)

    assert outcome.removed == []
    assert outcome.refusal is None
    assert lock.exists()


def test_clear_stale_bitbake_locks_no_marker_lock_present_shared_fs_unattributable(
    tmp_path: Path,
) -> None:
    """Row 4: no marker + lock present + shared/unverifiable fs refuses (unattributable)."""
    cfg = _make_nxp_cfg(tmp_path)
    build = _seed_build_dir(cfg)
    lock = build / "bitbake.lock"
    lock.write_text("4242\n", encoding="utf-8")

    with patch("bakar.mounts.is_path_on_nfs", return_value=True):
        outcome = clear_stale_bitbake_locks(cfg)

    assert outcome.removed == []
    assert outcome.refusal is not None
    assert outcome.refusal.reason == "unattributable"
    assert lock.exists()


def test_clear_stale_bitbake_locks_no_marker_lock_absent_shared_fs_no_deletion(
    tmp_path: Path,
) -> None:
    """Row 7: no marker + lock absent + shared/unverifiable fs never deletes leftover sockets."""
    cfg = _make_nxp_cfg(tmp_path)
    build = _seed_build_dir(cfg)
    bb_sock = build / "bitbake.sock"
    bb_sock.write_text("", encoding="utf-8")

    with patch("bakar.mounts.is_path_on_nfs", return_value=None):
        outcome = clear_stale_bitbake_locks(cfg)

    assert outcome.removed == []
    assert outcome.refusal is None
    assert bb_sock.exists()


# Verbatim PC3 `/proc/mounts` lines (task 1.1's fixture): an nfs4 share mounted
# over its systemd autofs trap at the same mountpoint. See
# tests/test_mounts_stack.py for the full provenance note.
_PC3_AUTOFS_LINE = (
    "systemd-1 /home/tiamarin/yocto-cache/ccache autofs "
    "rw,relatime,fd=69,pgrp=1,timeout=600,minproto=5,maxproto=5,direct,pipe_ino=10747 0 0"
)
_PC3_NFS4_LINE = (
    "192.168.8.174:/mnt/YOCTO_CACHE/ccache /home/tiamarin/yocto-cache/ccache nfs4 "
    "rw,relatime,vers=4.2,rsize=1048576,wsize=1048576,namlen=255,hard,proto=tcp,nconnect=8,"
    "timeo=600,retrans=2,sec=sys,clientaddr=192.168.8.187,local_lock=none,addr=192.168.8.174 0 0"
)
_PC3_STACKED_MOUNTS = f"{_PC3_AUTOFS_LINE}\n{_PC3_NFS4_LINE}\n"
_PC3_CCACHE_MOUNTPOINT = "/home/tiamarin/yocto-cache/ccache"


def _patch_proc_mounts(monkeypatch: pytest.MonkeyPatch, content: str) -> None:
    """Patch ``Path.read_text`` so reads of ``/proc/mounts`` return ``content``."""
    real_read_text = Path.read_text

    def fake_read_text(self: Path, *args, **kwargs):
        if str(self) == "/proc/mounts":
            return content
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fake_read_text)


def _patch_resolve_maps_build_dir_to_pc3_mountpoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, build_dir: Path
) -> Path:
    """Make the bounded symlink resolution read ``build_dir`` as living under
    the literal PC3 mountpoint text, without touching this developer's real
    ``~/yocto-cache`` directory (a real symlink on this dev machine).

    ``is_path_on_nfs`` no longer calls ``Path.resolve()`` in this process to
    find which mount-table entry covers a path - it forks a real ``realpath``
    child instead (``bakar.bounded_probe._resolve_bounded``), bounded so a wedged
    automount ancestor cannot hang the caller. A patch aimed at
    ``Path.resolve`` therefore no longer reaches anything this classifier
    calls; this fixture replaces the ``realpath`` binary on ``PATH`` instead,
    which is the actual mechanism now in play. Every invocation appends one
    line to the returned call-log file, so a caller can assert the
    bounded-resolution path was genuinely exercised rather than silently
    skipped - the same failure mode (a fixture patching a method nobody calls
    any more) that made the old ``Path.resolve``-based version of this
    fixture dead in the first place.

    Every other operation in this test (``.exists()``, ``.write_text()``)
    still addresses the real ``tmp_path``-backed ``build_dir`` untouched.
    """
    build_dir_str = str(build_dir)
    bin_dir = tmp_path / "realpath-stub-bin"
    bin_dir.mkdir(exist_ok=True)
    call_log = tmp_path / "realpath-calls.log"
    stub = bin_dir / "realpath"
    stub.write_text(
        "#!/bin/sh\n"
        f'echo call >> "{call_log}"\n'
        "shift\n"
        'p="$1"\n'
        'case "$p" in\n'
        f"  {build_dir_str})\n"
        f"    printf '%s\\n' '{_PC3_CCACHE_MOUNTPOINT}'\n"
        "    ;;\n"
        f"  {build_dir_str}/*)\n"
        f"    printf '%s\\n' \"{_PC3_CCACHE_MOUNTPOINT}${{p#{build_dir_str}/}}\"\n"
        "    ;;\n"
        "  *)\n"
        '    exec /usr/bin/realpath -- "$p"\n'
        "    ;;\n"
        "esac\n"
    )
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return call_log


def test_clear_stale_bitbake_locks_stacked_autofs_nfs4_leaves_leftover_socket(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Row 7, exercised through the real mount-table classifier rather than a
    stubbed ``is_path_on_nfs``: a live NFS mount licenses removing leftover
    sockets no more than an idle automount does. No ``bitbake.lock`` is
    present, but a leftover ``bitbake.sock`` must survive the clear.
    """
    cfg = _make_nxp_cfg(tmp_path)
    build = _seed_build_dir(cfg)
    bb_sock = build / "bitbake.sock"
    bb_sock.write_text("", encoding="utf-8")
    _patch_proc_mounts(monkeypatch, _PC3_STACKED_MOUNTS)
    call_log = _patch_resolve_maps_build_dir_to_pc3_mountpoint(monkeypatch, tmp_path, build)

    outcome = clear_stale_bitbake_locks(cfg)

    assert "bitbake.sock" not in {p.name for p in outcome.removed}
    assert outcome.refusal is None
    assert bb_sock.exists()
    assert call_log.exists() and call_log.read_text().strip(), (
        "the bounded realpath resolution was never invoked - this test no longer exercises "
        "the real symlink-aware classification path"
    )


# ---------------------------------------------------------------------------
# lock_owner_marker
# ---------------------------------------------------------------------------


def test_lock_owner_marker_writes_local_hostname_when_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _make_nxp_cfg(tmp_path)
    _seed_build_dir(cfg)
    monkeypatch.setattr(socket, "gethostname", lambda: "this-host")
    log = RunLogger(runs_dir=cfg.runs_dir)

    with lock_owner_marker(cfg, log):
        marker = lock_gate.lock_marker_path(cfg)
        assert marker.exists()
        assert marker.read_text(encoding="utf-8") == "this-host"


def test_lock_owner_marker_raises_on_foreign_marker_and_skips_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_nxp_cfg(tmp_path)
    _seed_build_dir(cfg)
    _write_marker(cfg, "peer-host")
    monkeypatch.setattr(socket, "gethostname", lambda: "this-host")
    log = RunLogger(runs_dir=cfg.runs_dir)

    entered_body = False
    with pytest.raises(LockHeldByPeerError) as exc_info, lock_owner_marker(cfg, log):
        entered_body = True

    assert entered_body is False
    assert exc_info.value.host == "peer-host"


def test_lock_owner_marker_removes_marker_when_lock_gone_on_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_nxp_cfg(tmp_path)
    _seed_build_dir(cfg)
    monkeypatch.setattr(socket, "gethostname", lambda: "this-host")
    log = RunLogger(runs_dir=cfg.runs_dir)

    with lock_owner_marker(cfg, log):
        pass

    assert not lock_gate.lock_marker_path(cfg).exists()


def test_lock_owner_marker_leaves_marker_when_lock_still_present_on_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_nxp_cfg(tmp_path)
    build = _seed_build_dir(cfg)
    monkeypatch.setattr(socket, "gethostname", lambda: "this-host")
    log = RunLogger(runs_dir=cfg.runs_dir)

    with lock_owner_marker(cfg, log):
        (build / "bitbake.lock").write_text("1234\n", encoding="utf-8")

    assert lock_gate.lock_marker_path(cfg).exists()


# ---------------------------------------------------------------------------
# Acquirer abort-on-refusal (run_build)
# ---------------------------------------------------------------------------


def test_run_build_aborts_without_launch_or_marker_on_lock_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refusal from ``clear_stale_bitbake_locks`` aborts before any bitbake launch.

    No marker is written and ``_run_pty_with_ui`` (the actual launch) is
    never called - the refusal check runs before the marker CM and before
    the command is even assembled.
    """
    cfg = _make_nxp_cfg(tmp_path)
    _seed_build_dir(cfg)
    refusal = lock_gate.LockRefusal(reason="peer-held", host="peer-host")
    monkeypatch.setattr(
        "bakar.steps.kas_build.clear_stale_bitbake_locks",
        lambda _cfg: lock_gate.LockClearOutcome(removed=[], refusal=refusal),
    )

    def _fail_if_launched(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("_run_pty_with_ui must not be called after a lock refusal")

    monkeypatch.setattr("bakar.steps.kas_build._run_pty_with_ui", _fail_if_launched)

    with RunLogger(runs_dir=cfg.runs_dir) as log:
        ctx = KasBuildContext(cfg=cfg, log=log, kas_yaml=tmp_path / "user.yml", overlay_source=tmp_path / "overlay.yml")
        rc = run_build(ctx)

    assert rc == 1
    assert not lock_gate.lock_marker_path(cfg).exists()


def test_run_shell_live_single_terminal_event_on_lock_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``LockHeldByPeerError`` raised during marker acquisition logs exactly one terminal event.

    ``run_shell_live`` must not also fall through to the ``finally`` block's
    fallback step_ok/step_fail - that would emit a contradictory second
    ``step_fail`` (reason ``wrapper-crash``) for what is really a clean,
    deliberate ownership refusal, and would make ``bakar triage`` misreport
    the refusal as a crash.
    """
    cfg = _make_nxp_cfg(tmp_path)
    bsp_root = cfg.bsp_root
    kas_yaml = bsp_root / "build.yml"
    kas_yaml.write_text("header:\n  version: 14\nmachine: qemux86-64\n")
    overlay = bsp_root / "overlay.yml"
    overlay.write_text("header:\n  version: 14\n")

    monkeypatch.setattr(
        "bakar.steps.kas_build.clear_stale_bitbake_locks",
        lambda _cfg: lock_gate.LockClearOutcome(removed=[], refusal=None),
    )

    def _fail_if_launched(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("_run_pty_with_ui must not be called after a lock refusal")

    monkeypatch.setattr("bakar.steps.kas_build._run_pty_with_ui", _fail_if_launched)

    @contextlib.contextmanager
    def _fake_lock_owner_marker(_cfg: object, _log: object):
        raise LockHeldByPeerError(host="peer-host")
        yield  # pragma: no cover - unreachable, required to keep this a generator

    monkeypatch.setattr("bakar.steps.kas_build.lock_owner_marker", _fake_lock_owner_marker)

    with RunLogger(runs_dir=cfg.runs_dir) as log:
        ctx = KasBuildContext(cfg=cfg, log=log, kas_yaml=kas_yaml, overlay_source=overlay)
        rc = run_shell_live(ctx, "bitbake core-image-minimal")
        events_path = log.events_path

    assert rc == 1
    events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line]
    fail_events = [e for e in events if e.get("event") == "step_fail" and e.get("step") == "kas_shell_live"]
    assert len(fail_events) == 1, f"expected exactly one step_fail for kas_shell_live, got {fail_events!r}"
    assert "peer host" in fail_events[0]["reason"]


# ---------------------------------------------------------------------------
# run_shell_capture: the timeout/isolation opt-in
# ---------------------------------------------------------------------------


class _FakeCaptureProc:
    """Popen stand-in recording how it was launched and how it was waited on."""

    def __init__(self, *, pid: int = 4242, rc: int = 0, timeouts: int = 0) -> None:
        self.pid = pid
        self._rc = rc
        self._timeouts_left = timeouts
        self.wait_timeouts: list[float | None] = []
        # Mirrors real Popen: unset until a wait() call actually completes,
        # which is what run_shell_capture reads for its step_fail exit_code.
        self.returncode: int | None = None

    def wait(self, timeout: float | None = None) -> int:
        self.wait_timeouts.append(timeout)
        if self._timeouts_left > 0:
            self._timeouts_left -= 1
            raise subprocess.TimeoutExpired(cmd="kas", timeout=timeout or 0.0)
        self.returncode = self._rc
        return self._rc


def _stub_capture_launch(monkeypatch: pytest.MonkeyPatch, proc: _FakeCaptureProc) -> list[dict[str, object]]:
    """Neutralize everything ``run_shell_capture`` does around the launch.

    Leaves exactly the Popen call and the wait under test. Returns the list the
    Popen kwargs are recorded into.
    """
    monkeypatch.setattr(
        "bakar.steps.kas_shell.clear_stale_bitbake_locks",
        lambda _cfg: lock_gate.LockClearOutcome(removed=[], refusal=None),
    )
    # Not exercising the cache-mount/daemon-state launch gate here - it probes
    # real subprocesses via bakar.mounts, which would otherwise pick up the
    # fake Popen patched below onto the shared subprocess module.
    monkeypatch.setattr("bakar.steps.kas_shell.cache_mount_refusal", lambda _cfg, **_kw: None)
    # _build_env pre-starts the prserv/hashserv daemons, which probe
    # real subprocesses and would pick up the fake Popen patched below.
    monkeypatch.setattr("bakar.steps.kas_env.prserv.ensure_running", lambda *_a, **_kw: None)
    monkeypatch.setattr("bakar.steps.kas_env.hashserv.ensure_running", lambda *_a, **_kw: None)

    @contextlib.contextmanager
    def _noop_marker(_cfg: object, _log: object):
        yield

    monkeypatch.setattr("bakar.steps.kas_shell.lock_owner_marker", _noop_marker)

    launches: list[dict[str, object]] = []

    def _fake_popen(_cmd: object, **kwargs: Any) -> _FakeCaptureProc:
        launches.append(kwargs)
        return proc

    monkeypatch.setattr("bakar.steps.kas_shell.subprocess.Popen", _fake_popen)
    return launches


def _capture_ctx(cfg: BuildConfig, log: RunLogger) -> KasBuildContext:
    """Context whose YAML lives inside ``bsp_root``, which ``_build_kas_arg`` requires."""
    kas_yaml = cfg.bsp_root / "build.yml"
    kas_yaml.write_text("header:\n  version: 14\nmachine: qemux86-64\n")
    overlay = cfg.bsp_root / "overlay.yml"
    overlay.write_text("header:\n  version: 14\n")
    return KasBuildContext(cfg=cfg, log=log, kas_yaml=kas_yaml, overlay_source=overlay)


def test_run_shell_capture_stays_unbounded_and_shares_the_group_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The seven callers that never opted in must see today's behaviour exactly.

    Both new parameters are keyword-only with defaults chosen so this holds: an
    unbounded wait, and a child left in bakar's own process group so a terminal
    Ctrl-C still reaches it.
    """
    cfg = _make_nxp_cfg(tmp_path)
    proc = _FakeCaptureProc(rc=0)
    launches = _stub_capture_launch(monkeypatch, proc)

    with RunLogger(runs_dir=cfg.runs_dir) as log:
        ctx = _capture_ctx(cfg, log)
        rc = run_shell_capture(ctx, "bitbake -e", ShellCapture(stdout_path=log.run_dir / "out.log"))

    assert rc == 0
    assert proc.wait_timeouts == [None]
    assert launches[0]["start_new_session"] is False


def test_run_shell_capture_keyboard_interrupt_skips_escalation_when_not_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Ctrl-C on one of the non-capture callers must propagate exactly as it
    did before the timeout/escalation path existed - no warn, no escalation
    attempt, no step_fail event.

    A caller that never asked for isolation shares bakar's own process group,
    so escalate_process_tree's pgid check would refuse it. Gating on
    isolate_process_group is what
    keeps the seven callers that never set timeout=/isolate_process_group=True
    seeing an ordinary Ctrl-C.
    """
    cfg = _make_nxp_cfg(tmp_path)

    class _InterruptingProc(_FakeCaptureProc):
        def wait(self, timeout: float | None = None) -> int:
            self.wait_timeouts.append(timeout)
            raise KeyboardInterrupt

    proc = _InterruptingProc()
    _stub_capture_launch(monkeypatch, proc)
    escalate_calls: list[object] = []
    monkeypatch.setattr(
        "bakar.steps.kas_shell.build_stop.escalate_process_tree",
        lambda *a, **k: escalate_calls.append((a, k)) or [],
    )

    with RunLogger(runs_dir=cfg.runs_dir) as log:
        ctx = _capture_ctx(cfg, log)
        with pytest.raises(KeyboardInterrupt):
            run_shell_capture(ctx, "bitbake -e", ShellCapture(stdout_path=log.run_dir / "out.log"))
        events_path = log.events_path

    assert escalate_calls == []  # the ladder was not even consulted
    # Only the reap wait must be absent too - a single wait() call, not the
    # timeout-path's wait-then-reap pair.
    assert proc.wait_timeouts == [None]
    events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line]
    fails = [e for e in events if e.get("event") == "step_fail" and e.get("step") == "kas_shell_capture"]
    assert fails == []  # no step_fail event for an ordinary interrupt


def test_run_shell_capture_isolates_the_group_only_when_asked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``isolate_process_group=True`` is what makes the escalation targetable.

    Without it the child's process group is bakar's own, and
    ``escalate_process_tree`` refuses to signal it.
    """
    cfg = _make_nxp_cfg(tmp_path)
    proc = _FakeCaptureProc(rc=0)
    launches = _stub_capture_launch(monkeypatch, proc)

    with RunLogger(runs_dir=cfg.runs_dir) as log:
        ctx = _capture_ctx(cfg, log)
        rc = run_shell_capture(
            ctx,
            "bitbake -g x",
            ShellCapture(stdout_path=log.run_dir / "out.log", timeout=900.0, isolate_process_group=True),
        )

    assert rc == 0
    assert proc.wait_timeouts == [900.0]
    assert launches[0]["start_new_session"] is True


def test_run_shell_capture_timeout_escalates_the_tree_and_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A timeout must kill the whole tree and raise, not return a sentinel.

    Returning quietly would orphan the cooker still holding ``bitbake.lock``,
    which is worse than the hang: the next build on this directory is refused
    with an error naming neither this capture nor the run that caused it. The
    raise keeps a hang distinguishable from a command that merely exited
    non-zero, which the return code cannot express.
    """
    cfg = _make_nxp_cfg(tmp_path)
    # One timeout on the bounded wait, then the post-kill reap succeeds.
    proc = _FakeCaptureProc(pid=4242, rc=-9, timeouts=1)
    _stub_capture_launch(monkeypatch, proc)

    escalated: list[tuple[int, Path]] = []
    monkeypatch.setattr(
        "bakar.steps.kas_shell.build_stop.escalate_process_tree",
        lambda pid, run_dir: escalated.append((pid, run_dir)) or [],
    )

    with RunLogger(runs_dir=cfg.runs_dir) as log:
        ctx = _capture_ctx(cfg, log)
        with pytest.raises(subprocess.TimeoutExpired):
            run_shell_capture(
                ctx,
                "bitbake -g x",
                ShellCapture(stdout_path=log.run_dir / "out.log", timeout=900.0, isolate_process_group=True),
            )
        events_path = log.events_path

    assert escalated == [(4242, log.run_dir)]
    # The reap is bounded too: a second wait, with its own short deadline.
    assert proc.wait_timeouts == [900.0, 5.0]
    events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line]
    fails = [e for e in events if e.get("event") == "step_fail" and e.get("step") == "kas_shell_capture"]
    assert len(fails) == 1
    assert "no exit after" in fails[0]["reason"]
    assert fails[0]["exit_code"] == -9


# ---------------------------------------------------------------------------
# run_kas_subcommand: the timeout opt-in
# ---------------------------------------------------------------------------


def test_run_kas_subcommand_stays_unbounded_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The two existing callers (bakar dump, BYO bakar lock) must see today's behaviour exactly."""
    cfg = _make_nxp_cfg(tmp_path)
    seen: dict[str, Any] = {}

    def _fake_run(_cmd, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("bakar.steps.kas_shell.subprocess.run", _fake_run)

    with RunLogger(runs_dir=cfg.runs_dir) as log:
        ctx = _capture_ctx(cfg, log)
        rc = run_kas_subcommand(ctx, KasSubcommand(subcommand="dump", extra_args=[]))

    assert rc == 0
    assert seen["timeout"] is None


def test_run_kas_subcommand_timeout_returns_124_without_raising(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bound target-resolution call (kas_graph_capture's _resolve_capture_target) must
    degrade to a plain non-zero exit on timeout, not raise - this command never holds the
    bitbake lock, so there is nothing to escalate to, only a wasted wait to stop."""
    cfg = _make_nxp_cfg(tmp_path)

    def _fake_run(_cmd, *, timeout, **_kwargs):
        raise subprocess.TimeoutExpired(cmd="kas", timeout=timeout)

    monkeypatch.setattr("bakar.steps.kas_shell.subprocess.run", _fake_run)

    with RunLogger(runs_dir=cfg.runs_dir) as log:
        ctx = _capture_ctx(cfg, log)
        rc = run_kas_subcommand(ctx, KasSubcommand(subcommand="dump", extra_args=[], timeout=60.0))

    assert rc == 124


# ---------------------------------------------------------------------------
# _autocalibrate_psi
# ---------------------------------------------------------------------------


class _FakeLog:
    """Minimal RunLogger stand-in capturing info() messages."""

    def __init__(self) -> None:
        self.messages: list[str] = []
        self.warnings: list[str] = []

    def info(self, msg: str, **_fields: Any) -> None:
        self.messages.append(msg)

    def warn(self, msg: str, **_fields: Any) -> None:
        self.warnings.append(msg)


def test_autocalibrate_psi_disabled_is_noop(tmp_path: Path) -> None:
    """With psi_autocalibrate False, nothing is written and {} is returned."""
    cfg = _make_nxp_cfg(tmp_path)  # psi_autocalibrate defaults False
    log = _FakeLog()
    config_file = tmp_path / "config.toml"

    # _FakeLog stands in for RunLogger.
    assert _autocalibrate_psi(cfg, {"cpu": 40.0}, log, config_file) == {}  # ty: ignore[invalid-argument-type]
    assert not config_file.exists()
    assert log.messages == []


def test_autocalibrate_psi_writes_and_reports(tmp_path: Path) -> None:
    """When enabled, recommended thresholds are written and the update is reported."""
    cfg = replace(_make_nxp_cfg(tmp_path), psi_autocalibrate=True)
    log = _FakeLog()
    config_file = tmp_path / "config.toml"

    # _FakeLog stands in for RunLogger.
    changes = _autocalibrate_psi(cfg, {"cpu": 40.0, "io": 10.0, "memory": 5.0}, log, config_file)  # ty: ignore[invalid-argument-type]

    assert set(changes) == {"cpu", "io", "memory"}
    assert any("PSI auto-calibrated" in m for m in log.messages)
    assert load_user_config(config_file).pressure_max_cpu == changes["cpu"]


def test_autocalibrate_psi_no_peaks_is_noop(tmp_path: Path) -> None:
    """Enabled but with no sampled peaks (PSI unavailable): no write, no report."""
    cfg = replace(_make_nxp_cfg(tmp_path), psi_autocalibrate=True)
    log = _FakeLog()
    config_file = tmp_path / "config.toml"

    # _FakeLog stands in for RunLogger.
    assert _autocalibrate_psi(cfg, {}, log, config_file) == {}  # ty: ignore[invalid-argument-type]
    assert not config_file.exists()


@pytest.mark.parametrize("broken", ["parent_is_a_file", "invalid_toml"])
def test_autocalibrate_unwritable_config_warns(tmp_path: Path, broken: str) -> None:
    """A config that cannot be read or written warns instead of failing a good build."""
    cfg = replace(_make_nxp_cfg(tmp_path), psi_autocalibrate=True)
    log = _FakeLog()
    if broken == "parent_is_a_file":
        (tmp_path / "blocker").write_text("")
        config_file = tmp_path / "blocker" / "config.toml"
    else:
        config_file = tmp_path / "config.toml"
        config_file.write_text("[build\n")

    assert _autocalibrate_psi(cfg, {"cpu": 40.0}, log, config_file) == {}  # ty: ignore[invalid-argument-type]
    assert any("auto-calibrat" in m and str(config_file) in m for m in log.warnings)


def test_autocalibrate_unwritable_guard_keeps_value_raised_during_build(tmp_path: Path) -> None:
    """A threshold raised on disk after the build loaded its config is not lowered."""
    cfg = replace(_make_nxp_cfg(tmp_path), psi_autocalibrate=True, pressure_max_cpu=50.0)
    log = _FakeLog()
    config_file = tmp_path / "config.toml"
    config_file.write_text("[build]\npressure_max_cpu = 80\n")

    changes = _autocalibrate_psi(cfg, {"cpu": 45.0, "io": 10.0}, log, config_file)  # ty: ignore[invalid-argument-type]

    assert changes == {"io": 12}
    written = load_user_config(config_file)
    assert written.pressure_max_cpu == 80
    assert written.pressure_max_io == 12


# ---------------------------------------------------------------------------
# _find_oe_eventlog / copy_oe_eventlog_to_run_dir
# ---------------------------------------------------------------------------


def _oe_eventlog_cfg(workspace: Path) -> BuildConfig:
    return _make_nxp_cfg(workspace)


def test_find_oe_eventlog_returns_none_when_dir_absent(tmp_path: Path) -> None:
    """No eventlog dir -> None, no crash."""
    cfg = _oe_eventlog_cfg(tmp_path)
    log = RunLogger(runs_dir=cfg.runs_dir)
    log.run_dir.mkdir(parents=True, exist_ok=True)
    assert _find_oe_eventlog(cfg, log) is None


def test_find_oe_eventlog_returns_none_when_no_new_files(tmp_path: Path) -> None:
    """Eventlog dir exists but all files predate the run start -> None."""
    import calendar

    cfg = _oe_eventlog_cfg(tmp_path)
    log = RunLogger(runs_dir=cfg.runs_dir)
    log.run_dir.mkdir(parents=True, exist_ok=True)
    elog_dir = cfg.bsp_root / "build" / "tmp" / "log" / "eventlog"
    elog_dir.mkdir(parents=True)
    old_file = elog_dir / "20260101120000.json"
    old_file.write_text("{}")
    # backdate: set mtime 10 seconds before the run_id-derived watermark
    watermark = calendar.timegm(time.strptime(log.run_id[:15], "%Y%m%d-%H%M%S"))
    os.utime(old_file, (watermark - 10, watermark - 10))
    assert _find_oe_eventlog(cfg, log) is None


def test_find_oe_eventlog_returns_newest_file_after_watermark(tmp_path: Path) -> None:
    """Two new files -> the newer one is returned."""
    cfg = _oe_eventlog_cfg(tmp_path)
    log = RunLogger(runs_dir=cfg.runs_dir)
    log.run_dir.mkdir(parents=True, exist_ok=True)
    elog_dir = cfg.bsp_root / "build" / "tmp" / "log" / "eventlog"
    elog_dir.mkdir(parents=True)
    time.sleep(0.01)
    first = elog_dir / "20260604120000.json"
    first.write_text('{"a":1}')
    time.sleep(0.02)
    second = elog_dir / "20260604130000.json"
    second.write_text('{"b":2}')
    result = _find_oe_eventlog(cfg, log)
    assert result == second


def test_copy_oe_eventlog_noop_when_primary_exists(tmp_path: Path) -> None:
    """If log.eventlog_path already exists, nothing is copied and False is returned."""
    cfg = _oe_eventlog_cfg(tmp_path)
    log = RunLogger(runs_dir=cfg.runs_dir)
    log.run_dir.mkdir(parents=True, exist_ok=True)
    log.eventlog_path.write_text('{"existing":true}')
    assert copy_oe_eventlog_to_run_dir(cfg, log) is False
    assert log.eventlog_path.read_text() == '{"existing":true}'


def test_copy_oe_eventlog_copies_when_primary_absent(tmp_path: Path) -> None:
    """When primary path is absent and OE log exists, it is copied and True is returned."""
    cfg = _oe_eventlog_cfg(tmp_path)
    log = RunLogger(runs_dir=cfg.runs_dir)
    log.run_dir.mkdir(parents=True, exist_ok=True)
    elog_dir = cfg.bsp_root / "build" / "tmp" / "log" / "eventlog"
    elog_dir.mkdir(parents=True)
    time.sleep(0.01)
    oe_file = elog_dir / "20260604145000.json"
    oe_file.write_text('{"oe":true}')
    result = copy_oe_eventlog_to_run_dir(cfg, log)
    assert result is True
    assert log.eventlog_path.read_text() == '{"oe":true}'


def test_find_oe_eventlog_uses_workspace_tmpdir(tmp_path: Path) -> None:
    """The fallback scans bsp_root/build/tmp/log/eventlog."""
    cfg = _make_nxp_cfg(tmp_path)
    log = RunLogger(runs_dir=cfg.runs_dir)
    log.run_dir.mkdir(parents=True, exist_ok=True)
    elog_dir = cfg.bsp_root / "build" / "tmp" / "log" / "eventlog"
    assert elog_dir == cfg.resolved_tmpdir / "log" / "eventlog"
    elog_dir.mkdir(parents=True)
    time.sleep(0.01)
    oe_file = elog_dir / "20260604150000.json"
    oe_file.write_text('{"oe":true}')
    assert _find_oe_eventlog(cfg, log) == oe_file


def test_deploy_dir_resolves_under_workspace_tmpdir(tmp_path: Path) -> None:
    """The deploy dir resolves under bsp_root/build/tmp."""
    cfg = _make_nxp_cfg(tmp_path)
    deploy = cfg.resolved_tmpdir / "deploy" / "images" / cfg.machine
    assert deploy == cfg.bsp_root / "build" / "tmp" / "deploy" / "images" / cfg.machine


# ---------------------------------------------------------------------------
# persist_run_artifacts
# ---------------------------------------------------------------------------


def test_persist_run_artifacts_calls_eventlog_copy_and_bitbake_events(tmp_path: Path) -> None:
    """Without a timings_path, the eventlog copy and bitbake-events persist run, timings do not."""
    cfg = _oe_eventlog_cfg(tmp_path)
    log = RunLogger(runs_dir=cfg.runs_dir)
    log.run_dir.mkdir(parents=True, exist_ok=True)
    with (
        patch("bakar.steps.kas_artifacts.copy_oe_eventlog_to_run_dir") as copy_mock,
        patch("bakar.observability.RunLogger.persist_bitbake_events") as persist_events,
        patch("bakar.observability.RunLogger.persist_task_timings") as persist_timings,
    ):
        persist_run_artifacts(cfg, log)
    copy_mock.assert_called_once_with(cfg, log)
    persist_events.assert_called_once_with(exit_status=0)
    persist_timings.assert_not_called()


def test_persist_run_artifacts_persists_timings_when_path_given(tmp_path: Path) -> None:
    """With a timings_path, persist_task_timings is called with it."""
    cfg = _oe_eventlog_cfg(tmp_path)
    log = RunLogger(runs_dir=cfg.runs_dir)
    log.run_dir.mkdir(parents=True, exist_ok=True)
    timings_path = tmp_path / "timings.json"
    with (
        patch("bakar.steps.kas_artifacts.copy_oe_eventlog_to_run_dir"),
        patch("bakar.observability.RunLogger.persist_bitbake_events"),
        patch("bakar.observability.RunLogger.persist_task_timings") as persist_timings,
    ):
        persist_run_artifacts(cfg, log, timings_path=timings_path)
    persist_timings.assert_called_once_with(timings_path)


def test_persist_run_artifacts_swallows_any_exception_and_warns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A broad exception from any wrapped call is caught and printed as a warning, not raised."""
    cfg = _oe_eventlog_cfg(tmp_path)
    with (
        RunLogger(runs_dir=cfg.runs_dir) as log,
        patch("bakar.steps.kas_artifacts.copy_oe_eventlog_to_run_dir", side_effect=RuntimeError("boom")),
    ):
        persist_run_artifacts(cfg, log)
    assert "failed to persist run artifacts: boom" in capsys.readouterr().err
    events = [json.loads(line) for line in log.events_path.read_text().splitlines() if line.strip()]
    warns = [e for e in events if e["event"] == "warn" and "failed to persist run artifacts: boom" in e["message"]]
    assert len(warns) == 1


def _native_artifact(log: RunLogger, *, executed: int = 1, restored: int = 0) -> None:
    """Write a minimal bitbake-events.json with native executed/restored rows."""
    tasks = [{"recipe": f"tool{i}-native", "task": "do_compile", "outcome": "succeeded"} for i in range(executed)]
    tasks += [
        {"recipe": f"pre{i}-native", "task": "do_populate_sysroot_setscene", "outcome": "succeeded"}
        for i in range(restored)
    ]
    tasks.append({"recipe": "target-pkg", "task": "do_compile", "outcome": "succeeded"})
    log.bitbake_events_path.write_text(json.dumps({"build": {"outcome": "success"}, "tasks": tasks}))


def _native_persist_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, sstate: bool
) -> tuple[BuildConfig, RunLogger]:
    monkeypatch.delenv("SSTATE_DIR", raising=False)
    cfg = _oe_eventlog_cfg(tmp_path)
    if sstate:
        cfg = replace(cfg, sstate_dir=str(tmp_path / "sstate"))
    log = RunLogger(runs_dir=cfg.runs_dir)
    # warn() needs the logger that __enter__ creates; closing is left to teardown of the tmp dir.
    log.__enter__()
    return cfg, log


def _persist_native(cfg: BuildConfig, log: RunLogger, **capture: Any) -> Any:
    with (
        patch("bakar.steps.kas_artifacts.copy_oe_eventlog_to_run_dir"),
        patch("bakar.observability.RunLogger.persist_bitbake_events"),
    ):
        return persist_run_artifacts(cfg, log)


def test_persist_run_artifacts_returns_native_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The summary counts executed and restored native rows and ignores target rows."""
    cfg, log = _native_persist_setup(tmp_path, monkeypatch, sstate=False)
    _native_artifact(log, executed=3, restored=2)
    assert _persist_native(cfg, log) == NativeRunSummary(executed=3, restored=2)


def test_persist_run_artifacts_no_artifact_returns_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, log = _native_persist_setup(tmp_path, monkeypatch, sstate=True)
    assert _persist_native(cfg, log) is None


def test_persist_run_artifacts_skips_capture_without_sstate_but_returns_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, log = _native_persist_setup(tmp_path, monkeypatch, sstate=False)
    _native_artifact(log)
    with (
        patch("bakar.native_ledger.capture_run") as capture,
        patch("bakar.native_provenance.write_record") as record,
    ):
        summary = _persist_native(cfg, log)
    capture.assert_not_called()
    record.assert_not_called()
    assert summary == NativeRunSummary(executed=1, restored=0)


def test_persist_run_artifacts_uses_environment_sstate_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """SSTATE_DIR in the environment wins over the config value, as bitbake sees it."""
    cfg, log = _native_persist_setup(tmp_path, monkeypatch, sstate=True)
    env_dir = tmp_path / "env-sstate"
    monkeypatch.setenv("SSTATE_DIR", str(env_dir))
    _native_artifact(log)
    with (
        patch("bakar.native_ledger.capture_run", return_value=CaptureResult(executed=1)) as capture,
        patch("bakar.native_provenance.write_record") as record,
    ):
        _persist_native(cfg, log)
    assert capture.call_args.kwargs["sstate_dir"] == env_dir
    assert record.call_args.args[0].sstate_dir == env_dir
    assert record.call_args.kwargs["sighting"].run_id == log.run_id
    assert record.call_args.kwargs["sighting"].outcome == "success"


def test_persist_run_artifacts_unwritable_ledger_warns_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A non-zero failed count prints exactly one ledger warning and still returns the summary."""
    cfg, log = _native_persist_setup(tmp_path, monkeypatch, sstate=True)
    _native_artifact(log)
    with (
        patch("bakar.native_ledger.capture_run", return_value=CaptureResult(executed=1, failed=1, missing=2)),
        patch("bakar.native_provenance.write_record"),
    ):
        summary = _persist_native(cfg, log)
    err = capsys.readouterr().err
    assert err.count("native signature ledger could not be written") == 1
    assert "1 failed, 0 invalid, 2 missing" in " ".join(err.split())
    assert summary == NativeRunSummary(executed=1, restored=0)


def test_persist_run_artifacts_missing_alone_does_not_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, log = _native_persist_setup(tmp_path, monkeypatch, sstate=True)
    _native_artifact(log)
    with (
        patch("bakar.native_ledger.capture_run", return_value=CaptureResult(executed=1, missing=1)),
        patch("bakar.native_provenance.write_record"),
    ):
        _persist_native(cfg, log)
    assert "could not be written" not in capsys.readouterr().err


def test_persist_run_artifacts_raising_capture_steps_do_not_propagate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, log = _native_persist_setup(tmp_path, monkeypatch, sstate=True)
    _native_artifact(log, executed=2)
    with (
        patch("bakar.native_ledger.capture_run", side_effect=RuntimeError("ledger boom")),
        patch("bakar.native_provenance.write_record", side_effect=RuntimeError("record boom")),
    ):
        summary = _persist_native(cfg, log)
    err = capsys.readouterr().err
    assert err.count("native signature ledger could not be written: ledger boom") == 1
    assert err.count("native revision record could not be written: record boom") == 1
    assert summary == NativeRunSummary(executed=2, restored=0)


_RECORD_WARNING = "native revision record could not be written"


def _init_workspace_repo(workspace: Path) -> None:
    """Create one real git repository with a commit under the workspace's layer root."""
    repo = workspace / "layers" / "meta-x"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.email=a@b",
            "-c",
            "user.name=a",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "x",
        ],
        check=True,
    )


def _record_warning_count(capsys: pytest.CaptureFixture[str]) -> int:
    """Count record-write warnings after collapsing Rich's line wrapping."""
    return " ".join(capsys.readouterr().err.split()).count(_RECORD_WARNING)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_persist_run_artifacts_read_only_sstate_warns_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A repository is readable but the read-only sstate refuses the record: one warning, same summary."""
    cfg, log = _native_persist_setup(tmp_path, monkeypatch, sstate=True)
    _init_workspace_repo(tmp_path)
    sstate = tmp_path / "sstate"
    sstate.mkdir()
    sstate.chmod(0o500)
    _native_artifact(log)
    try:
        summary = _persist_native(cfg, log)
    finally:
        sstate.chmod(0o700)
    assert _record_warning_count(capsys) == 1
    assert summary == NativeRunSummary(executed=1, restored=0)


def test_persist_run_artifacts_unwritable_bakar_dir_warns_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``.bakar`` being a regular file blocks the record even for root: one warning naming the directory."""
    cfg, log = _native_persist_setup(tmp_path, monkeypatch, sstate=True)
    _init_workspace_repo(tmp_path)
    sstate = tmp_path / "sstate"
    sstate.mkdir()
    (sstate / ".bakar").write_text("not a directory")
    _native_artifact(log)
    summary = _persist_native(cfg, log)
    text = " ".join(capsys.readouterr().err.split())
    assert text.count(_RECORD_WARNING) == 1
    assert "cannot write under" in text
    assert summary == NativeRunSummary(executed=1, restored=0)


def test_persist_run_artifacts_no_readable_repository_is_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With no repository there is no revision set to record, so nothing is warned."""
    cfg, log = _native_persist_setup(tmp_path, monkeypatch, sstate=True)
    (tmp_path / "sstate").mkdir()
    _native_artifact(log)
    summary = _persist_native(cfg, log)
    assert _record_warning_count(capsys) == 0
    assert summary == NativeRunSummary(executed=1, restored=0)


_HOSTILE = "bad [/] path [on red]x"


def _flat_err(capsys: pytest.CaptureFixture[str]) -> str:
    return " ".join(capsys.readouterr().err.split())


@pytest.mark.parametrize(
    ("target", "warning"),
    [
        ("bakar.native_ledger.capture_run", "native signature ledger could not be written"),
        ("bakar.native_provenance.write_record", "native revision record could not be written"),
    ],
)
def test_persist_run_artifacts_capture_failure_text_is_not_markup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    target: str,
    warning: str,
) -> None:
    """Exception text carrying Rich markup is printed literally and never raises."""
    cfg, log = _native_persist_setup(tmp_path, monkeypatch, sstate=True)
    (tmp_path / "sstate").mkdir()
    _native_artifact(log)
    with patch(target, side_effect=OSError(_HOSTILE)):
        summary = _persist_native(cfg, log)
    text = _flat_err(capsys)
    assert text.count(warning) == 1
    assert "bad [/] path [on red]x" in text
    assert summary == NativeRunSummary(executed=1, restored=0)


def test_persist_run_artifacts_persist_failure_text_is_not_markup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, log = _native_persist_setup(tmp_path, monkeypatch, sstate=True)
    with patch("bakar.steps.kas_artifacts.copy_oe_eventlog_to_run_dir", side_effect=OSError(_HOSTILE)):
        assert persist_run_artifacts(cfg, log) is None
    text = _flat_err(capsys)
    assert text.count("failed to persist run artifacts") == 1
    assert "bad [/] path [on red]x" in text


def test_persist_run_artifacts_unresolvable_sstate_dir_warns_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """effective_sstate_dir raising (e.g. deleted cwd) costs one warning, not the summary."""
    cfg, log = _native_persist_setup(tmp_path, monkeypatch, sstate=True)
    _native_artifact(log)
    with patch("bakar.native_ledger.effective_sstate_dir", side_effect=OSError(_HOSTILE)):
        summary = _persist_native(cfg, log)
    text = _flat_err(capsys)
    assert text.count("sstate directory unresolved") == 1
    assert "bad [/] path [on red]x" in text
    assert summary == NativeRunSummary(executed=1, restored=0)


def test_persist_run_artifacts_failed_build_records_failed_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build that reaches bitbake and fails still publishes a record with outcome failed."""
    from bakar import native_provenance
    from bakar.diagnostics import resolve_oe_core_release_key

    cfg, log = _native_persist_setup(tmp_path, monkeypatch, sstate=True)
    _init_workspace_repo(tmp_path)
    sstate = tmp_path / "sstate"
    sstate.mkdir()
    log.bitbake_events_path.write_text(
        json.dumps(
            {
                "build": {"outcome": "failed"},
                "tasks": [{"recipe": "t-native", "task": "do_compile", "outcome": "failed"}],
            }
        )
    )
    _persist_native(cfg, log)
    records, bad = native_provenance.load_records(sstate, resolve_oe_core_release_key(cfg.workspace))
    assert not bad
    assert [r.last_outcome for r in records] == ["failed"]


def test_persist_run_artifacts_without_sstate_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, log = _native_persist_setup(tmp_path, monkeypatch, sstate=False)
    _init_workspace_repo(tmp_path)
    _native_artifact(log)
    summary = _persist_native(cfg, log)
    assert summary == NativeRunSummary(executed=1, restored=0)
    assert capsys.readouterr().err == ""
    assert not (tmp_path / "sstate").exists()
    assert not list(tmp_path.rglob(".bakar"))


def _run_build_with_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, summary: NativeRunSummary | None) -> str:
    cfg = _make_nxp_cfg(tmp_path)
    monkeypatch.setattr(
        "bakar.steps.kas_build.clear_stale_bitbake_locks",
        lambda _cfg: lock_gate.LockClearOutcome(removed=[]),
    )
    monkeypatch.setattr("bakar.steps.kas_shell.cache_mount_refusal", lambda _cfg, **_kw: None)
    monkeypatch.setattr("bakar.steps.kas_build.build_stop.check_unclean_stop", lambda *a, **kw: None)
    monkeypatch.setattr("bakar.steps.kas_build._run_pty_with_ui", lambda *a, **kw: _PtyOutcome(rc=0))
    monkeypatch.setattr("bakar.steps.kas_artifacts.persist_run_artifacts", lambda *a, **kw: summary)
    monkeypatch.setattr("bakar.steps.kas_build._capture_dependency_graph", lambda *a, **kw: None)

    @contextlib.contextmanager
    def _noop_marker(_cfg: object, _log: object):
        yield

    monkeypatch.setattr("bakar.steps.kas_build.lock_owner_marker", _noop_marker)
    with RunLogger(runs_dir=cfg.runs_dir) as log:
        ctx = _capture_ctx(cfg, log)
        rc = run_build(ctx)
        run_id = log.run_id
    assert rc == 0
    return run_id


def test_run_build_prints_native_summary_line_last(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_id = _run_build_with_summary(tmp_path, monkeypatch, NativeRunSummary(executed=4, restored=9))
    # The console wraps at terminal width; compare the unwrapped text.
    text = " ".join(capsys.readouterr().err.split())
    expected = (
        f"native/cross: 4 tasks executed, 9 restored from sstate - bakar insights --natives {run_id} explains why"
    )
    assert text.endswith(expected)
    assert text.count("native/cross:") == 1


@pytest.mark.parametrize("summary", [None, NativeRunSummary(executed=0, restored=5)])
def test_run_build_omits_native_summary_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    summary: NativeRunSummary | None,
) -> None:
    _run_build_with_summary(tmp_path, monkeypatch, summary)
    assert "native/cross:" not in capsys.readouterr().err


@pytest.mark.unit
def test_build_fail_reason_stall_names_tasks() -> None:
    """A stall abort reports stall-timeout with the wedged task labels."""
    reason = _build_fail_reason(-2, ["u-boot:do_compile", "nodejs:do_compile"])
    assert reason == "stall-timeout: u-boot:do_compile, nodejs:do_compile"


@pytest.mark.unit
def test_build_fail_reason_exit_code_when_no_stall() -> None:
    """A plain nonzero exit reports the exit code."""
    assert _build_fail_reason(1, None) == "exit_code=1"


@pytest.mark.unit
def test_build_fail_reason_wrapper_crash_when_rc_none() -> None:
    """No exit code and no stall is a wrapper crash."""
    assert _build_fail_reason(None, None) == "wrapper-crash"


# ---------------------------------------------------------------------------
# _inject_rm_work
# ---------------------------------------------------------------------------

_RM_WORK_OVERLAY = (
    "local_conf_header:\n"
    "  zz-bakar-10-base: |\n"
    '    BB_NUMBER_THREADS = "4"\n'
    "    # Disable rm_work while bakar is in use. Strip both inherit paths.\n"
    '    INHERIT:remove = "rm_work"\n'
    '    USER_CLASSES:remove = "rm_work"\n'
)


def _materialize_rm_work_overlay(tmp_path: Path, *, rm_work: bool) -> str:
    """Materialize a base-shaped overlay and return the resulting text."""
    import dataclasses

    cfg = dataclasses.replace(_make_nxp_cfg(tmp_path), rm_work=rm_work)
    src = tmp_path / "bakar-tuning-base.yml"
    src.write_text(_RM_WORK_OVERLAY, encoding="utf-8")
    rel = materialize_overlay(cfg, src)
    return (cfg.bsp_root / rel).read_text(encoding="utf-8")


def test_inject_rm_work_keeps_strip_when_rm_work_off(tmp_path: Path) -> None:
    """Default (rm_work off): the rm_work-removal block survives materialization."""
    text = _materialize_rm_work_overlay(tmp_path, rm_work=False)

    assert 'INHERIT:remove = "rm_work"' in text
    assert 'USER_CLASSES:remove = "rm_work"' in text


def test_inject_rm_work_strips_block_when_rm_work_on(tmp_path: Path) -> None:
    """rm_work=True deletes the whole block (comment + both lines), no stale comment."""
    text = _materialize_rm_work_overlay(tmp_path, rm_work=True)

    assert 'INHERIT:remove = "rm_work"' not in text
    assert 'USER_CLASSES:remove = "rm_work"' not in text
    assert "Disable rm_work while bakar" not in text
    # Untouched content stays.
    assert 'BB_NUMBER_THREADS = "4"' in text


# ---------------------------------------------------------------------------
# _inject_literal_ccache
# ---------------------------------------------------------------------------

_CCACHE_OVERLAY = (
    "local_conf_header:\n"
    "  zz-bakar-20-ccache: |\n"
    '    CCACHE_DIR = "${TOPDIR}/ccache"\n'
    '    INHERIT += "ccache"\n'
    '    CCACHE_MAXSIZE = "50G"\n'
    "    export CCACHE_MAXSIZE\n"
    '    CCACHE_DISABLE:pn-nodejs = "1"\n'
)


def test_inject_literal_ccache_rewrites_dir(tmp_path: Path) -> None:
    """Rewrites CCACHE_DIR to the effective host path; leaves the rest."""
    cfg = _make_nxp_cfg(tmp_path)

    result = _inject_literal_ccache(cfg, _CCACHE_OVERLAY)

    assert f'CCACHE_DIR = "{cfg.effective_ccache_dir}"' in result
    assert "/work/ccache" not in result
    assert "${TOPDIR}/ccache" not in result  # neutral default rewritten away
    # Sibling lines untouched.
    assert 'CCACHE_MAXSIZE = "50G"' in result
    assert "export CCACHE_MAXSIZE" in result
    assert 'INHERIT += "ccache"' in result
    assert "CCACHE_DISABLE:pn-nodejs" in result


def test_inject_literal_ccache_uses_explicit_ccache_dir(tmp_path: Path) -> None:
    import dataclasses

    explicit = tmp_path / "my-cache"
    cfg = dataclasses.replace(_make_nxp_cfg(tmp_path), ccache_dir=str(explicit))
    result = _inject_literal_ccache(cfg, _CCACHE_OVERLAY)
    assert f'CCACHE_DIR = "{cfg.effective_ccache_dir}"' in result
    assert str(explicit) in result


def test_inject_literal_ccache_uses_shared_dir(tmp_path: Path) -> None:
    import dataclasses

    cfg = dataclasses.replace(_make_nxp_cfg(tmp_path), ccache_shared=True)
    result = _inject_literal_ccache(cfg, _CCACHE_OVERLAY)
    assert f'CCACHE_DIR = "{cfg.effective_ccache_dir}"' in result


def test_inject_literal_ccache_preserves_indentation(tmp_path: Path) -> None:
    """The rewritten line keeps the original 4-space indentation."""
    cfg = _make_nxp_cfg(tmp_path)
    result = _inject_literal_ccache(cfg, _CCACHE_OVERLAY)
    assert f'    CCACHE_DIR = "{cfg.effective_ccache_dir}"\n' in result


def test_materialize_ccache_overlay_rewrites_dir(tmp_path: Path) -> None:
    """materialize_overlay rewrites the ccache dir and creates it."""
    cfg = _make_nxp_cfg(tmp_path)
    src = tmp_path / "bakar-tuning-ccache.yml"
    src.write_text(_CCACHE_OVERLAY, encoding="utf-8")

    rel = materialize_overlay(cfg, src)
    text = (cfg.bsp_root / rel).read_text(encoding="utf-8")

    assert f'CCACHE_DIR = "{cfg.effective_ccache_dir}"' in text
    assert "/work/ccache" not in text
    assert cfg.effective_ccache_dir.is_dir()


def test_shipped_ccache_overlay_has_no_work_path() -> None:
    """The shipped ccache overlay source carries a neutral default, never a /work path.

    Guards the host-default contract: the overlay must not name a container
    /work path; the per-mode value is constructed by _inject_literal_ccache.
    """
    import importlib.resources

    text = (importlib.resources.files("bakar") / "overlays" / "bakar-tuning-ccache.yml").read_text(encoding="utf-8")
    assert "/work" not in text


# ---------------------------------------------------------------------------
# materialize_overlay writes no TMPDIR
# ---------------------------------------------------------------------------

_TMPDIR_OVERLAY = (
    'local_conf_header:\n  zz-bakar-10-base: |\n    BB_NUMBER_THREADS = "4"\n    INHERIT += "buildstats"\n'
)


def test_materialize_overlays_carry_no_tmpdir(tmp_path: Path) -> None:
    """With sccache+mold enabled, no materialized overlay, main or extra, assigns TMPDIR."""
    cfg = replace(_make_nxp_cfg(tmp_path), sccache_dist=True, mold=True)
    main = tmp_path / "bakar-tuning-nxp.yml"
    main.write_text(_TMPDIR_OVERLAY, encoding="utf-8")
    sccache = tmp_path / "bakar-tuning-sccache.yml"
    sccache.write_text(_TMPDIR_OVERLAY, encoding="utf-8")
    mold = tmp_path / "bakar-tuning-mold.yml"
    mold.write_text(_TMPDIR_OVERLAY, encoding="utf-8")

    for src in (main, sccache, mold):
        rel = materialize_overlay(cfg, src)
        text = (cfg.bsp_root / rel).read_text(encoding="utf-8")
        assert not re.search(r"^\s*TMPDIR\s*\S?=", text, re.MULTILINE), src.name


# ---------------------------------------------------------------------------
# _finish_step
# ---------------------------------------------------------------------------


class _FakeStepLog:
    """Minimal RunLogger stand-in recording step_ok/step_fail calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []

    def step_ok(self, step: str, **fields: Any) -> None:
        self.calls.append(("step_ok", step, fields))

    def step_fail(self, step: str, reason: str, **fields: Any) -> None:
        self.calls.append(("step_fail", step, {"reason": reason, **fields}))


def test_finish_step_run_shell_rc_zero_emits_step_ok_with_exit_code() -> None:
    log = _FakeStepLog()

    # _FakeStepLog stands in for RunLogger.
    _finish_step(log, "kas_shell", 0)  # ty: ignore[invalid-argument-type]

    assert log.calls == [("step_ok", "kas_shell", {"exit_code": 0})]


@pytest.mark.parametrize("rc", [1, 137])
def test_finish_step_run_shell_nonzero_rc_emits_step_fail_with_reason_and_exit_code(rc: int) -> None:
    """A failing run_shell/run_shell_capture call must carry a structured exit_code,
    not just embed it in the reason string.
    """
    log = _FakeStepLog()

    # _FakeStepLog stands in for RunLogger.
    _finish_step(log, "kas_shell_capture", rc)  # ty: ignore[invalid-argument-type]

    assert log.calls == [
        ("step_fail", "kas_shell_capture", {"reason": f"exit_code={rc}", "exit_code": rc}),
    ]


def test_regenerate_yaml_artifact_line_goes_to_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The ``INFO artifact:`` announcement is human-facing, so it leaves stdout empty.

    stdout is reserved for machine-readable payloads a caller can pipe; a
    ``bakar build ... > payload`` that picked up this line would carry prose the
    caller cannot parse.
    """
    cfg = _make_nxp_cfg(tmp_path)
    _seed_build_dir(cfg)
    monkeypatch.setattr("bakar.steps.kas_yaml.write_yaml", lambda opts: None)

    with RunLogger(runs_dir=cfg.runs_dir) as log:
        regenerate_yaml(cfg, log, bsp=get_model("nxp"))

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "INFO     artifact:" in captured.err


def test_regenerate_yaml_gen_kas_step_fail_on_unreadable_manifest(tmp_path: Path) -> None:
    """A manifest ``gen_kas`` cannot read closes the step as failed, not left open."""
    cfg = _make_nxp_cfg(tmp_path)
    _seed_build_dir(cfg)
    cfg.manifest_path.unlink(missing_ok=True)

    with RunLogger(runs_dir=cfg.runs_dir) as log, pytest.raises(KasConfigError) as excinfo:
        regenerate_yaml(cfg, log, bsp=get_model("nxp"))

    events = [json.loads(line) for line in log.events_path.read_text(encoding="utf-8").splitlines()]
    gen_kas = [e for e in events if e.get("step") == "gen_kas"]
    assert [e["event"] for e in gen_kas] == ["step_start", "step_fail"]
    assert gen_kas[-1]["reason"] == "kas-config"
    assert gen_kas[-1]["error"] == excinfo.value.summary


# ---------------------------------------------------------------------------
# a build that runs without its persistent services or its cluster
# ---------------------------------------------------------------------------

_SERVICES = ("hashserv", "prserv")


def _stub_services(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    synced: bool | None = True,
    hashserv_url: str | None = None,
    prserv_addr: str | None = None,
) -> tuple[BuildConfig, list[str]]:
    """Return a cfg plus the list of started services; no daemon is ever spawned.

    ``synced=None`` leaves the real BitBake lookup in place.
    """
    monkeypatch.delenv("BB_HASHSERVE", raising=False)
    started: list[str] = []
    for service, answer in (("hashserv", hashserv_url), ("prserv", prserv_addr)):

        def _ensure(*_a: object, _service: str = service, _answer: str | None = answer, **_kw: object) -> str | None:
            started.append(_service)
            return _answer

        monkeypatch.setattr(f"bakar.steps.kas_env.{service}.ensure_running", _ensure)
    if synced is not None:
        monkeypatch.setattr("bakar.steps.kas_env.hashserv.binary_available", lambda _root: synced)
    return replace(_make_nxp_cfg(tmp_path), use_hashequiv=True, bb_hashserve=None, prserv_host=None), started


def test_build_env_warns_once_per_unserved_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, _started = _stub_services(monkeypatch, tmp_path)
    warnings: list[str] = []

    env = _build_env(cfg, warn=warnings.append)

    assert "BB_HASHSERVE" not in env
    assert "PRSERV_HOST" not in env
    assert len(warnings) == 2
    hash_warning, pr_warning = warnings
    assert "BitBake's own per-build server" in hash_warning
    assert str(cfg.hashserv_state_key / ".bakar" / "hashserv.stderr") in hash_warning
    assert "BitBake's own per-build server" in pr_warning
    assert "go backwards after the build directory is wiped" in pr_warning
    assert str(cfg.prserv_state_key / ".bakar" / "prserv.stderr") in pr_warning


def test_build_env_is_silent_when_both_services_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, _started = _stub_services(
        monkeypatch, tmp_path, hashserv_url="ws://localhost:8686", prserv_addr="localhost:8687"
    )
    warnings: list[str] = []

    _build_env(cfg, warn=warnings.append)

    assert warnings == []


def test_build_env_is_silent_before_bitbake_is_synced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, started = _stub_services(monkeypatch, tmp_path, synced=None)
    warnings: list[str] = []

    _build_env(cfg, warn=warnings.append)

    assert started == list(_SERVICES)
    assert warnings == []


def test_build_env_is_silent_with_central_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, started = _stub_services(monkeypatch, tmp_path)
    cfg = replace(cfg, bb_hashserve="ws://central:8686", prserv_host="central:8585")
    warnings: list[str] = []

    _build_env(cfg, warn=warnings.append)

    assert started == []
    assert warnings == []


def test_build_env_without_hashequiv_warns_about_prserv_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, started = _stub_services(monkeypatch, tmp_path)
    warnings: list[str] = []

    _build_env(replace(cfg, use_hashequiv=False), warn=warnings.append)

    assert started == ["prserv"]
    assert len(warnings) == 1
    assert "prserv.stderr" in warnings[0]


def test_build_env_keeps_quiet_about_an_exported_hash_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A caller's BB_HASHSERVE is what BitBake uses, so there is no per-build server to report."""
    cfg, _started = _stub_services(monkeypatch, tmp_path, prserv_addr="localhost:8687")
    monkeypatch.setenv("BB_HASHSERVE", "ws://elsewhere:8686")
    warnings: list[str] = []

    _build_env(cfg, warn=warnings.append)

    assert warnings == []


def test_build_env_query_and_dry_run_do_not_warn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, started = _stub_services(monkeypatch, tmp_path)
    warnings: list[str] = []

    _build_env(cfg, ensure_hashserv=False, warn=warnings.append)

    assert started == []
    assert warnings == []


def test_build_env_without_warn_stays_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, started = _stub_services(monkeypatch, tmp_path)

    _build_env(cfg)

    assert started == list(_SERVICES)
    captured = capsys.readouterr()
    assert "per-build server" not in captured.out + captured.err


def test_run_pty_with_ui_passes_the_run_log_warn_to_build_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[object] = []

    class _StopError(Exception):
        pass

    def _fake_env(_cfg: object, **kwargs: object) -> dict[str, str]:
        seen.append(kwargs.get("warn"))
        raise _StopError

    monkeypatch.setattr(kas_env, "_build_env", _fake_env)
    cfg = _make_nxp_cfg(tmp_path)
    unused_ui: Any = SimpleNamespace()
    with RunLogger(runs_dir=cfg.runs_dir) as log:
        ctx = kas_pty._PtyCtx(cmd=["true"], cfg=cfg, log=log, ui=unused_ui, stop_event=threading.Event())
        with pytest.raises(_StopError):
            kas_pty._run_pty_with_ui(ctx)

    assert seen == [log.warn]


def test_build_kas_arg_reports_a_failed_cluster_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        kas_overlay, "probe_cluster", lambda _url: SimpleNamespace(reachable=False, capacity=None, error="refused")
    )
    cfg = replace(
        _make_nxp_cfg(tmp_path), sccache_dist=True, ccache=False, sccache_scheduler_url="http://localhost:10600"
    )
    kas_yaml = cfg.bsp_root / "build.yml"
    kas_yaml.write_text("header:\n  version: 14\n")
    # Only a bakar-tuning- overlay gets the literal parallelism, hence the probe.
    overlay = tmp_path / "bakar-tuning-test.yml"
    overlay.write_text(
        "header:\n  version: 14\nlocal_conf_header:\n  perf: |\n"
        "    PARALLEL_MAKE = \"-j ${@os.environ.get('BAKAR_PARALLEL_MAKE', '1')}\"\n"
    )
    warnings: list[str] = []

    _build_kas_arg(cfg, kas_yaml, overlay, None, warnings.append)

    assert len(warnings) == 1
    assert "refused" in warnings[0]


# ---------------------------------------------------------------------------
# Callers of persist_run_artifacts hand it the run's exit status
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("build_rc", [0, 1, -9, None])
def test_run_build_persists_exit_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build_rc: int | None) -> None:
    cfg = _make_nxp_cfg(tmp_path)
    monkeypatch.setattr(
        "bakar.steps.kas_build.clear_stale_bitbake_locks",
        lambda _cfg: lock_gate.LockClearOutcome(removed=[]),
    )
    monkeypatch.setattr("bakar.steps.kas_shell.cache_mount_refusal", lambda _cfg, **_kw: None)
    monkeypatch.setattr("bakar.steps.kas_build.build_stop.check_unclean_stop", lambda *a, **kw: None)
    monkeypatch.setattr("bakar.steps.kas_build._run_pty_with_ui", lambda *a, **kw: _PtyOutcome(rc=build_rc))
    monkeypatch.setattr("bakar.steps.kas_build._capture_dependency_graph", lambda *a, **kw: None)
    monkeypatch.setattr("bakar.steps.kas_build.lock_owner_marker", lambda _cfg, _log: contextlib.nullcontext())
    with (
        patch("bakar.steps.kas_artifacts.persist_run_artifacts", return_value=None) as persist,
        RunLogger(runs_dir=cfg.runs_dir) as log,
    ):
        # run_build itself reports a missing exit code as -1.
        assert run_build(_capture_ctx(cfg, log)) == (-1 if build_rc is None else build_rc)
    assert persist.call_args.kwargs["exit_status"] == (-1 if build_rc is None else build_rc)


@pytest.mark.parametrize(
    ("narrowing_refusal", "pair_refusal", "build_rc", "expected"),
    [
        ("probe failed", None, 0, 1),
        (None, "pair refused", 0, 1),
        (None, None, 3, 3),
        (None, None, 0, 0),
    ],
)
def test_build_targets_persists_exit_status(
    nxp_workspace: Path, narrowing_refusal: str | None, pair_refusal: str | None, build_rc: int, expected: int
) -> None:
    from bakar.commands._feed_ready_build import NarrowingResult
    from bakar.commands.bitbake import build_targets
    from bakar.feed_ready import FeedSelection

    with (
        patch(
            "bakar.commands.bitbake.verify_narrowing",
            return_value=NarrowingResult(narrowing_refusal, "scarthgap"),
        ),
        patch("bakar.commands.bitbake.run_shell_live", return_value=build_rc),
        patch("bakar.commands.bitbake.persist_run_artifacts") as persist,
    ):
        build_targets(
            ["htop"],
            manifest="imx-6.6.52-2.2.0.xml",
            workspace=nxp_workspace,
            feed_selection=FeedSelection(names=("htop",), plain=("htop",), multiconfig=()),
            pair_check=lambda _codename: pair_refusal,
        )
    assert [c.kwargs["exit_status"] for c in persist.call_args_list] == [expected]


@pytest.mark.parametrize("task", [None, "listtasks"])
def test_bitbake_task_persists_exit_status(nxp_workspace: Path, task: str | None) -> None:
    import typer

    from bakar.commands.bitbake import _run_task

    with (
        patch("bakar.commands.bitbake.run_shell_live", return_value=3),
        patch("bakar.commands.bitbake.run_shell_capture", return_value=3),
        patch("bakar.commands.bitbake.persist_run_artifacts") as persist,
        pytest.raises(typer.Exit),
    ):
        _run_task(
            "htop",
            task,
            keep_going=False,
            manifest="imx-6.6.52-2.2.0.xml",
            machine=None,
            workspace=nxp_workspace,
            kas_yaml=None,
            step="bitbake",
        )
    assert persist.call_args.kwargs["exit_status"] == 3


def test_byo_feed_ready_refusal_persists_exit_status(tmp_path: Path) -> None:
    import typer

    from bakar.commands import _build_flavors as flavors
    from bakar.commands._feed_ready_build import NarrowingResult
    from bakar.feed_ready import select

    cfg = _make_nxp_cfg(tmp_path)
    ctx = flavors._BuildCtx(
        overlay_source=tmp_path / "overlay.yml",
        extra_overlays=[],
        bsp=None,
        family="generic",
        effective_show_layers=False,
        dry_run=False,
        keep_going=False,
        skip_sync=False,
        feed_selection=select(["curl"]),
    )
    with (
        RunLogger(runs_dir=cfg.runs_dir) as log,
        patch("bakar.commands._doctor_gate._run_doctor_gate"),
        patch.object(flavors, "_make_kas_ctx", return_value=_capture_ctx(cfg, log)),
        patch.object(flavors, "verify_narrowing", return_value=NarrowingResult("nope", None)),
        patch.object(flavors.step_artifacts, "persist_run_artifacts") as persist,
        pytest.raises(typer.Exit),
    ):
        flavors._run_byo_build(cfg, log, ctx)
    assert persist.call_args.kwargs["exit_status"] == 1
