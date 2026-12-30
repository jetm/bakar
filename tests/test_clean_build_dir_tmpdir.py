"""``_clean_build_dir`` removes the build directory and the TMPDIR inside it.

The build TMPDIR always sits under ``bsp_root/build_dir_name``, so the clean
moves that one tree aside, deletes it, and on a leftover or an interrupt puts
it back and exits non-zero.
"""

from __future__ import annotations

import os
import socket
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest
import typer

from bakar.commands._tree_removal import _clean_build_dir
from bakar.config import BuildConfig

if TYPE_CHECKING:
    import subprocess
    from collections.abc import Callable
    from contextlib import AbstractContextManager
    from pathlib import Path

    from typer.testing import CliRunner


def _cfg(workspace: Path) -> BuildConfig:
    return BuildConfig(
        workspace=workspace,
        bsp_family="nxp",
        machine="imx8mp-var-dart",
        distro="fsl-imx-wayland",
        image="core-image-minimal",
        manifest="",
        repo_url="",
        repo_branch="scarthgap",
    )


@pytest.mark.unit
def test_clean_build_dir_removes_the_build_dir_and_its_in_tree_tmp(tmp_path: Path) -> None:
    """The resolved TMPDIR sits under build_dir and goes with it; nothing beside it is touched."""
    workspace = tmp_path / "ws"
    sibling = workspace / "nxp" / "keep-me"
    sibling.mkdir(parents=True)
    cfg = _cfg(workspace)

    build_dir = cfg.bsp_root / cfg.build_dir_name
    tmpdir = cfg.resolved_tmpdir
    (tmpdir / "work").mkdir(parents=True)
    assert tmpdir.is_relative_to(build_dir)

    _clean_build_dir(cfg)

    assert not build_dir.exists()
    assert not tmpdir.exists()
    assert sibling.exists()


@pytest.mark.unit
def test_clean_build_dir_residue_exits_1_without_removed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A partial removal names the surviving path, never says "removed", and exits 1."""
    cfg = _cfg(tmp_path / "ws")
    build_dir = cfg.bsp_root / cfg.build_dir_name
    (build_dir / "tmp").mkdir(parents=True)
    stuck = build_dir / "tmp" / "stuck"

    printed: list[str] = []
    monkeypatch.setattr("bakar.commands.console.print", lambda *a, **kw: printed.append(str(a[0])))
    monkeypatch.setattr("bakar.fsremove.parallel_rmtree", lambda root, description="": (stuck, OSError("busy")))

    with pytest.raises(typer.Exit) as excinfo:
        _clean_build_dir(cfg)

    assert excinfo.value.exit_code == 1
    out = " ".join(printed)
    assert "could not fully remove" in out
    assert "stuck" in out
    assert "busy" in out
    assert "removed" not in out.replace("could not fully remove", "")


@pytest.mark.unit
def test_remove_tree_report_returns_false_and_prints_the_leftover_without_exiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reporting function returns False and names the residue; it never exits."""
    from bakar.commands import console
    from bakar.commands._tree_removal import _remove_tree_report

    target = tmp_path / "tree"
    stuck = target / "stuck"
    err = OSError("busy")
    # fsremove attaches residue_count/residue_sample to the OSError it raises.
    err.residue_count = 3  # ty: ignore[missing-attribute]
    monkeypatch.setattr("bakar.fsremove.parallel_rmtree", lambda root, description="": (stuck, err))

    with console.capture() as cap:
        result = _remove_tree_report(target, "tree")

    out = cap.get()
    assert result is False
    assert "could not fully remove" in out
    assert "stuck" in out
    assert "busy" in out
    assert "(+2 more undeletable entries)" in out
    assert "removed" not in out.replace("could not fully remove", "")


@pytest.mark.unit
def test_remove_tree_or_exit_still_exits_one_on_a_leftover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The exiting wrapper raises typer.Exit(1) when the report function says False."""
    from bakar.commands._tree_removal import _remove_tree_or_exit

    target = tmp_path / "tree"
    monkeypatch.setattr(
        "bakar.fsremove.parallel_rmtree", lambda root, description="": (target / "stuck", OSError("busy"))
    )

    with pytest.raises(typer.Exit) as excinfo:
        _remove_tree_or_exit(target, "tree")

    assert excinfo.value.exit_code == 1


@pytest.mark.unit
def test_clean_build_dir_absent_directory_does_not_fail(tmp_path: Path) -> None:
    """Nothing to remove is a no-op, not an error."""
    cfg = _cfg(tmp_path / "ws")
    _clean_build_dir(cfg)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("]y.go", "]y.go"),
        ("[id].js", "[id].js"),
        ("x[", "x["),
        ("evil\x1b]0;pwn\x07.txt", "evil]0;pwn.txt"),
    ],
)
def test_residue_report_neutralizes_filenames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, expected: str
) -> None:
    """Build-tree filenames reach Rich markup and the terminal only after neutralize()."""
    from bakar.commands import console

    cfg = _cfg(tmp_path / "ws")
    build_dir = cfg.bsp_root / cfg.build_dir_name
    (build_dir / "tmp").mkdir(parents=True)
    stuck = build_dir / "tmp" / name
    monkeypatch.setattr("bakar.fsremove.parallel_rmtree", lambda root, description="": (stuck, OSError(f"busy {name}")))

    with console.capture() as cap, pytest.raises(typer.Exit):
        _clean_build_dir(cfg)

    out = cap.get()
    assert "could not fully remove" in out
    assert expected in out
    assert "\x1b]" not in out


# ---------------------------------------------------------------------------
# Removal gate: a live build blocks the deletion, an unreadable lock does not
# ---------------------------------------------------------------------------


def _live_cfg(tmp_path: Path) -> tuple[BuildConfig, Path]:
    cfg = _cfg(tmp_path / "ws")
    build_dir = cfg.bsp_root / cfg.build_dir_name
    (build_dir / "tmp").mkdir(parents=True)
    return cfg, build_dir


@pytest.mark.unit
def test_clean_build_dir_refuses_when_a_peer_holds_the_marker(tmp_path: Path) -> None:
    from bakar import lock_gate
    from bakar.commands import console

    cfg, build_dir = _live_cfg(tmp_path)
    marker = lock_gate.lock_marker_path(cfg)
    marker.write_text("peer-node-that-is-not-this-host")

    with console.capture() as cap, pytest.raises(typer.Exit) as excinfo:
        _clean_build_dir(cfg)

    assert excinfo.value.exit_code == 1
    assert (build_dir / "tmp").exists()
    out = "".join(cap.get().split())
    assert "peer-node-that-is-not-this-host" in out
    assert str(marker) in out
    assert "byhand" in out


@pytest.mark.unit
def test_clean_build_dir_refuses_when_a_local_build_is_live(
    tmp_path: Path, bitbake_server: Callable[..., AbstractContextManager[subprocess.Popen[bytes]]]
) -> None:
    from bakar import lock_gate
    from bakar.commands import console

    cfg, build_dir = _live_cfg(tmp_path)
    lock_gate.lock_marker_path(cfg).write_text(socket.gethostname())
    with bitbake_server(build_dir, children="worker") as server:
        (build_dir / "bitbake.lock").write_text(f"{server.pid}\n")

        with console.capture() as cap, pytest.raises(typer.Exit) as excinfo:
            _clean_build_dir(cfg)

    assert excinfo.value.exit_code == 1
    assert (build_dir / "tmp").exists()
    out = "".join(cap.get().split())
    assert str(server.pid) in out
    assert "byhand" in out


@pytest.mark.unit
def test_clean_build_dir_refuses_while_a_childless_server_has_a_live_launch_record(
    tmp_path: Path,
    bitbake_server: Callable[..., AbstractContextManager[subprocess.Popen[bytes]]],
    live_child: Callable[..., AbstractContextManager[subprocess.Popen[bytes]]],
) -> None:
    """bitbake initialises tasks before it starts a worker; the build is live all the same."""
    from bakar import launch_record, lock_gate
    from bakar.commands import console

    cfg, build_dir = _live_cfg(tmp_path)
    lock_gate.lock_marker_path(cfg).write_text(socket.gethostname())
    run_dir = cfg.runs_dir / "20261017-120000-4242"
    run_dir.mkdir(parents=True)
    with bitbake_server(build_dir) as server, live_child("kas-container") as wrapper:
        (build_dir / "bitbake.lock").write_text(f"{server.pid}\n")
        launch_record.write_launch_record(run_dir, pgid=wrapper.pid, mode="host")

        with console.capture() as cap, pytest.raises(typer.Exit) as excinfo:
            _clean_build_dir(cfg)

    assert excinfo.value.exit_code == 1
    assert (build_dir / "tmp").exists()
    assert str(server.pid) in "".join(cap.get().split())


@pytest.mark.unit
def test_clean_build_dir_refuses_a_build_in_its_checkout_phase(
    tmp_path: Path,
    live_child: Callable[..., AbstractContextManager[subprocess.Popen[bytes]]],
) -> None:
    """kas has launched and written its record, but bitbake has not created the lock yet."""
    from bakar import launch_record
    from bakar.commands import console

    cfg, build_dir = _live_cfg(tmp_path)
    assert not (build_dir / "bitbake.lock").exists()
    run_dir = cfg.runs_dir / "20261017-120000-4242"
    run_dir.mkdir(parents=True)
    with live_child("kas-container") as wrapper:
        launch_record.write_launch_record(run_dir, pgid=wrapper.pid, mode="host")

        with console.capture() as cap, pytest.raises(typer.Exit) as excinfo:
            _clean_build_dir(cfg)

    assert excinfo.value.exit_code == 1
    assert (build_dir / "tmp").exists()
    assert str(wrapper.pid) in "".join(cap.get().split())


@pytest.mark.unit
def test_clean_build_dir_ignores_an_idle_local_cooker(
    tmp_path: Path, bitbake_server: Callable[..., AbstractContextManager[subprocess.Popen[bytes]]]
) -> None:
    from bakar import lock_gate

    cfg, build_dir = _live_cfg(tmp_path)
    lock_gate.lock_marker_path(cfg).write_text(socket.gethostname())
    with bitbake_server(build_dir, children="service") as server:
        (build_dir / "bitbake.lock").write_text(f"{server.pid}\n")
        _clean_build_dir(cfg)

    assert not build_dir.exists()


@pytest.mark.unit
def test_clean_build_dir_warns_and_proceeds_when_unattributable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bakar import lock_gate
    from bakar.commands import console

    cfg, build_dir = _live_cfg(tmp_path)
    marker = lock_gate.lock_marker_path(cfg)
    refusal = lock_gate.LockRefusal(reason="unattributable", marker=marker)
    monkeypatch.setattr("bakar.lock_gate.lock_mutation_guard", lambda c: refusal)
    monkeypatch.setattr("bakar.steps.kas_lock.local_build_holder", lambda c: None)

    with console.capture() as cap:
        _clean_build_dir(cfg)

    assert not build_dir.exists()
    assert str(marker) in "".join(cap.get().split())


@pytest.mark.unit
def test_clean_build_dir_proceeds_when_the_gate_has_no_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, build_dir = _live_cfg(tmp_path)
    monkeypatch.setattr("bakar.lock_gate.lock_mutation_guard", lambda c: None)
    monkeypatch.setattr("bakar.steps.kas_lock.local_build_holder", lambda c: None)

    _clean_build_dir(cfg)

    assert not build_dir.exists()


@pytest.mark.unit
def test_clean_build_dir_gate_runs_before_any_removal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, _ = _live_cfg(tmp_path)
    events: list[str] = []

    def guard(c: BuildConfig) -> None:
        events.append("guard")

    def holder(c: BuildConfig) -> None:
        events.append("holder")

    def rmtree(root: Path, description: str = "") -> None:
        events.append("rmtree")

    monkeypatch.setattr("bakar.lock_gate.lock_mutation_guard", guard)
    monkeypatch.setattr("bakar.steps.kas_lock.local_build_holder", holder)
    monkeypatch.setattr("bakar.fsremove.parallel_rmtree", rmtree)

    _clean_build_dir(cfg)

    assert events == ["guard", "holder", "rmtree"]


@pytest.mark.unit
def test_clean_build_dir_warns_and_proceeds_on_shared_inaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bakar import lock_gate
    from bakar.commands import console

    cfg, build_dir = _live_cfg(tmp_path)
    marker = lock_gate.lock_marker_path(cfg)
    refusal = lock_gate.LockRefusal(reason="shared-inaction", marker=marker)
    monkeypatch.setattr("bakar.lock_gate.lock_mutation_guard", lambda c: refusal)
    monkeypatch.setattr("bakar.steps.kas_lock.local_build_holder", lambda c: None)
    monkeypatch.setattr("bakar.steps.lock_marker._MARKER_REREAD_DELAY_S", 0)

    with console.capture() as cap:
        _clean_build_dir(cfg)

    assert not build_dir.exists()
    out = "".join(cap.get().split())
    assert "warning" in out
    assert str(marker) in out


@pytest.mark.unit
def test_clean_build_dir_rereads_after_one_failed_marker_read_and_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A single OSError on the marker read must not delete a peer's build."""
    from pathlib import Path as RealPath

    from bakar import lock_gate

    cfg, build_dir = _live_cfg(tmp_path)
    marker = lock_gate.lock_marker_path(cfg)
    marker.write_text("peer-node-that-is-not-this-host")
    monkeypatch.setattr("bakar.mounts.is_path_on_nfs", lambda p: True)
    monkeypatch.setattr("bakar.steps.lock_marker._MARKER_REREAD_DELAY_S", 0)
    real = RealPath.read_bytes
    calls = {"n": 0}

    def flaky(self: Path) -> bytes:
        if self == marker and calls["n"] == 0:
            calls["n"] += 1
            raise OSError("EIO")
        return real(self)

    monkeypatch.setattr(RealPath, "read_bytes", flaky)

    with pytest.raises(typer.Exit) as excinfo:
        _clean_build_dir(cfg)

    assert excinfo.value.exit_code == 1
    assert calls["n"] == 1
    assert (build_dir / "tmp").exists()


@pytest.mark.unit
def test_held_locally_refusal_omits_the_marker_hint_when_no_marker_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bakar.commands import console

    cfg, build_dir = _live_cfg(tmp_path)
    monkeypatch.setattr("bakar.lock_gate.lock_mutation_guard", lambda c: None)
    monkeypatch.setattr("bakar.steps.kas_lock.local_build_holder", lambda c: 4242)

    with console.capture() as cap, pytest.raises(typer.Exit) as excinfo:
        _clean_build_dir(cfg)

    assert excinfo.value.exit_code == 1
    out = "".join(cap.get().split())
    assert "4242" in out
    assert "byhand" not in out
    assert (build_dir / "tmp").exists()


@pytest.mark.unit
def test_removal_moves_the_tree_aside_so_a_marker_published_during_the_delete_survives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build starting mid-delete creates a fresh directory the removal never touches."""
    from bakar.fsremove import parallel_rmtree

    cfg, build_dir = _live_cfg(tmp_path)
    (build_dir / "tmp" / "work").mkdir()

    def racing_rmtree(root: Path, description: str = "") -> Any:
        # A peer starts after the gate, while the delete is running.
        build_dir.mkdir()
        (build_dir / ".bakar-lock-host").write_text("peer-node")
        (build_dir / "bitbake.lock").write_text("1\n")
        return parallel_rmtree(root, description)

    monkeypatch.setattr("bakar.lock_gate.lock_mutation_guard", lambda c: None)
    monkeypatch.setattr("bakar.steps.kas_lock.local_build_holder", lambda c: None)
    monkeypatch.setattr("bakar.fsremove.parallel_rmtree", racing_rmtree)

    _clean_build_dir(cfg)

    assert (build_dir / ".bakar-lock-host").read_text() == "peer-node"
    assert (build_dir / "bitbake.lock").exists()
    assert not list(build_dir.parent.glob(".bakar-trash-*"))


@pytest.mark.unit
def test_removal_falls_back_in_place_when_the_rename_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pathlib import Path as RealPath

    from bakar.commands import console

    cfg, build_dir = _live_cfg(tmp_path)
    monkeypatch.setattr("bakar.lock_gate.lock_mutation_guard", lambda c: None)
    monkeypatch.setattr("bakar.steps.kas_lock.local_build_holder", lambda c: None)

    def no_rename(self: Path, target: object) -> None:
        raise OSError("EXDEV")

    monkeypatch.setattr(RealPath, "rename", no_rename)

    with console.capture() as cap:
        _clean_build_dir(cfg)

    assert not build_dir.exists()
    assert "in place" in cap.get()


@pytest.mark.unit
def test_second_removal_gets_its_own_trash_when_the_first_leaves_residue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two targets sharing a parent never collide on one trash name."""
    from bakar.commands._tree_removal import _remove_tree_or_exit
    from bakar.fsremove import parallel_rmtree

    first = tmp_path / "first"
    second = tmp_path / "second"
    (first / "x").mkdir(parents=True)
    (second / "y").mkdir(parents=True)
    seen: list[Path] = []

    def remover(root: Path, description: str = "") -> tuple[Path, OSError] | None:
        seen.append(root)
        if root.name.endswith("first"):
            return (root / "x", OSError("busy"))  # residue stays behind
        return parallel_rmtree(root, description)

    monkeypatch.setattr("bakar.fsremove.parallel_rmtree", remover)

    with pytest.raises(typer.Exit):
        _remove_tree_or_exit(first, "first")
    _remove_tree_or_exit(second, "second")

    assert [p.name.rsplit("-", 1)[-1] for p in seen] == ["first", "second"]
    assert len({p.name for p in seen}) == 2
    assert not second.exists()
    assert not seen[1].exists()


def _tree_cfg(tmp_path: Path) -> tuple[BuildConfig, Path, Path]:
    cfg = _cfg(tmp_path / "ws")
    build_dir = cfg.bsp_root / cfg.build_dir_name
    (build_dir / "conf").mkdir(parents=True)
    tmpdir = cfg.resolved_tmpdir
    (tmpdir / "work").mkdir(parents=True)
    assert tmpdir.parent == build_dir
    return cfg, build_dir, tmpdir


def _no_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bakar.lock_gate.lock_mutation_guard", lambda c: None)
    monkeypatch.setattr("bakar.steps.kas_lock.local_build_holder", lambda c: None)


@pytest.mark.unit
def test_residue_renames_the_tree_back_and_the_rerun_exits_one_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, build_dir, tmpdir = _tree_cfg(tmp_path)
    _no_gate(monkeypatch)
    monkeypatch.setattr(
        "bakar.fsremove.parallel_rmtree", lambda root, description="": (root / "stuck", OSError("busy"))
    )

    for _ in range(2):
        with pytest.raises(typer.Exit) as excinfo:
            _clean_build_dir(cfg)
        assert excinfo.value.exit_code == 1
        # The tree is back under its original name, tmp included; nothing is stranded.
        assert (build_dir / "conf").is_dir()
        assert (tmpdir / "work").is_dir()
        assert not list(build_dir.parent.glob(".bakar-trash-*"))
        assert not list(build_dir.glob(".bakar-trash-*"))


@pytest.mark.unit
def test_every_target_is_moved_aside_before_any_is_deleted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The multi-target helper renames all its targets before its first delete."""
    from bakar.commands._tree_removal import _remove_trees_or_exit
    from bakar.fsremove import parallel_rmtree

    first = tmp_path / "a" / "first"
    second = tmp_path / "b" / "second"
    (first / "x").mkdir(parents=True)
    (second / "y").mkdir(parents=True)
    seen: list[tuple[bool, bool]] = []

    def remover(root: Path, description: str = "") -> Any:
        seen.append((first.exists(), second.exists()))
        return parallel_rmtree(root, description)

    monkeypatch.setattr("bakar.fsremove.parallel_rmtree", remover)

    _remove_trees_or_exit([(first, "first"), (second, "second")])

    assert seen == [(False, False), (False, False)]
    assert not first.exists()
    assert not second.exists()
    assert not list(first.parent.glob(".bakar-trash-*"))
    assert not list(second.parent.glob(".bakar-trash-*"))


@pytest.mark.unit
def test_marker_published_during_the_tmpdir_delete_survives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A build starting while the build directory's trash (tmp inside it) is deleted keeps its fresh tree."""
    from bakar.fsremove import parallel_rmtree

    cfg, build_dir, tmpdir = _tree_cfg(tmp_path)
    _no_gate(monkeypatch)
    raced: list[Path] = []

    def racing(root: Path, description: str = "") -> Any:
        if not raced and root.name.endswith(build_dir.name) and root != build_dir:
            raced.append(root)
            # A build starts after the gate, while the build directory's trash is deleted.
            build_dir.mkdir()
            (build_dir / ".bakar-lock-host").write_text("peer-node")
            tmpdir.mkdir()
            (tmpdir / "fresh").write_text("x")
        return parallel_rmtree(root, description)

    monkeypatch.setattr("bakar.fsremove.parallel_rmtree", racing)

    _clean_build_dir(cfg)

    assert raced
    assert (build_dir / ".bakar-lock-host").read_text() == "peer-node"
    assert (tmpdir / "fresh").exists()
    assert not (build_dir / "conf").exists()
    assert not raced[0].exists()


@pytest.mark.unit
def test_interrupt_mid_delete_restores_the_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, build_dir, tmpdir = _tree_cfg(tmp_path)
    _no_gate(monkeypatch)

    def interrupted(root: Path, description: str = "") -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr("bakar.fsremove.parallel_rmtree", interrupted)

    with pytest.raises(KeyboardInterrupt):
        _clean_build_dir(cfg)

    assert (build_dir / "conf").is_dir()
    assert (tmpdir / "work").is_dir()
    assert not list(build_dir.parent.glob(".bakar-trash-*"))


@pytest.mark.unit
def test_residue_with_the_name_retaken_leaves_the_trash_and_prints_its_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bakar.commands import console

    cfg, build_dir, _tmpdir = _tree_cfg(tmp_path)
    _no_gate(monkeypatch)

    def residue(root: Path, description: str = "") -> Any:
        build_dir.mkdir(exist_ok=True)  # a build started meanwhile
        return (root / "stuck", OSError("busy"))

    monkeypatch.setattr("bakar.fsremove.parallel_rmtree", residue)

    with console.capture() as cap, pytest.raises(typer.Exit):
        _clean_build_dir(cfg)

    trash = build_dir.with_name(f".bakar-trash-{os.getpid()}-{build_dir.name}")
    assert trash.is_dir()
    assert str(trash) in "".join(cap.get().split("\n"))


@pytest.mark.unit
def test_dead_pid_trash_is_swept_and_live_pid_trash_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess as sp

    cfg, build_dir, _tmpdir = _tree_cfg(tmp_path)
    _no_gate(monkeypatch)
    proc = sp.Popen(["true"])
    proc.wait()
    dead = build_dir.with_name(f".bakar-trash-{proc.pid}-build")
    live = build_dir.with_name(f".bakar-trash-{os.getppid()}-build")
    for d in (dead, live):
        (d / "x").mkdir(parents=True)

    _clean_build_dir(cfg)

    assert not dead.exists()
    assert live.exists()


@pytest.mark.unit
@pytest.mark.parametrize("pid", ["0", "99999999999999999999"])
def test_trash_named_with_an_impossible_pid_is_swept(tmp_path: Path, pid: str) -> None:
    """No process can have these numbers; pid 0 would otherwise signal our own group and look alive."""
    from bakar.commands._tree_removal import _sweep_dead_trash

    trash = tmp_path / f".bakar-trash-{pid}-build"
    (trash / "x").mkdir(parents=True)

    _sweep_dead_trash(tmp_path)

    assert not trash.exists()


# ---------------------------------------------------------------------------
# A linked tree: the link goes, the target stays, and the output says so
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("relative", [False, True])
def test_clean_of_a_linked_build_dir_keeps_the_target_and_names_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, relative: bool
) -> None:
    from bakar.commands import console

    _no_gate(monkeypatch)
    cfg = _cfg(tmp_path / "ws")
    build_dir = cfg.bsp_root / cfg.build_dir_name
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    build_dir.parent.mkdir(parents=True)
    build_dir.symlink_to(os.path.relpath(outside, build_dir.parent) if relative else outside)

    with console.capture() as cap:
        _clean_build_dir(cfg)

    assert not os.path.lexists(build_dir)
    assert (outside / "keep").read_text() == "keep"
    out = "".join(cap.get().split())
    assert f"removedthelink{build_dir}" in out
    assert "outsidewasnottouched" in out
    assert f"removed{build_dir}" not in out


@pytest.mark.unit
def test_clean_removes_a_dangling_build_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bakar.commands import console

    _no_gate(monkeypatch)
    cfg = _cfg(tmp_path / "ws")
    build_dir = cfg.bsp_root / cfg.build_dir_name
    build_dir.parent.mkdir(parents=True)
    missing = tmp_path / "gone"
    build_dir.symlink_to(missing)

    with console.capture() as cap:
        _clean_build_dir(cfg)

    assert not os.path.lexists(build_dir)
    assert not list(build_dir.parent.glob(".bakar-trash-*"))
    out = "".join(cap.get().split())
    assert f"removedthelink{build_dir}" in out
    assert f"{missing}wasnottouched" in out


@pytest.mark.unit
def test_link_removed_in_place_still_names_the_kept_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pathlib import Path as RealPath

    from bakar.commands import console
    from bakar.commands._tree_removal import _remove_tree_or_exit

    outside = tmp_path / "outside"
    outside.mkdir()
    link = tmp_path / "link"
    link.symlink_to(outside)

    def no_rename(self: Path, target: object) -> None:
        raise OSError("EXDEV")

    monkeypatch.setattr(RealPath, "rename", no_rename)

    with console.capture() as cap:
        _remove_tree_or_exit(link, "link")

    assert outside.is_dir()
    assert not os.path.lexists(link)
    out = "".join(cap.get().split())
    assert f"removedthelink{link}" in out
    assert "outsidewasnottouched" in out


def _bbsetup_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A bitbake-setup workspace with every build step and check stubbed."""
    import bakar.commands._app as state
    from bakar import diagnostics
    from bakar.commands import _build_flavors as flavors
    from bakar.commands import build as build_cmd
    from bakar.user_config import UserConfig

    setup_dir = tmp_path / "bbsetup"
    (setup_dir / "build").mkdir(parents=True)
    monkeypatch.chdir(setup_dir)
    monkeypatch.setattr(state, "_load_user_config_safe", lambda: UserConfig(hashserv=False))
    monkeypatch.setattr(build_cmd, "_bbsetup_workspace", lambda _ws: setup_dir)
    monkeypatch.setattr(flavors, "translate_bbsetup_config", lambda *_a, **_kw: {"machine": "qemux86-64"})
    monkeypatch.setattr(flavors, "write_bbsetup_yaml", lambda *_a, **_kw: None)
    monkeypatch.setattr("bakar.commands._doctor_gate._refuse_clean_if_blocked", lambda *_a, **_kw: None)
    monkeypatch.setattr("bakar.commands._doctor_gate._run_doctor_gate", lambda *_a, **_kw: None)
    monkeypatch.setattr(flavors.step_kas, "run_build", lambda *_a, **_kw: 0)
    monkeypatch.setattr(flavors, "_finish_build", lambda *_a, **_kw: None)
    monkeypatch.setattr(diagnostics, "SHARED_CHECKS", ())
    return setup_dir


@pytest.mark.unit
@pytest.mark.parametrize("dangling", [False, True])
def test_bbsetup_clean_removes_a_linked_tmpdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner: CliRunner, *, dangling: bool
) -> None:
    from bakar.cli import app

    _no_gate(monkeypatch)
    setup_dir = _bbsetup_workspace(tmp_path, monkeypatch)
    outside = tmp_path / "outside"
    if not dangling:
        outside.mkdir()
        (outside / "keep").write_text("keep")
    link = setup_dir / "build" / "tmp"
    link.symlink_to(outside)

    result = runner.invoke(app, ["build", "--clean"])

    assert result.exit_code == 0, result.output
    assert not os.path.lexists(link)
    assert dangling or (outside / "keep").read_text() == "keep"
    out = "".join(result.output.split())
    assert f"removedthelink{link}" in out
    assert "outsidewasnottouched" in out


@pytest.mark.unit
def test_build_clean_with_a_dangling_build_link_removes_it_and_builds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner: CliRunner
) -> None:
    import bakar.commands._app as state
    from bakar import diagnostics
    from bakar.cli import app
    from bakar.commands import build as build_cmd
    from bakar.user_config import UserConfig

    (tmp_path / ".bakar.toml").write_text("")
    (tmp_path / "my.yml").write_text("header:\n  version: 14\nmachine: qemux86-64\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(state, "_load_user_config_safe", lambda: UserConfig(hashserv=False))
    monkeypatch.setattr(diagnostics, "SHARED_CHECKS", ())
    built: list[object] = []
    monkeypatch.setattr(build_cmd, "_run_byo_build", lambda *a: built.append(a))
    link = tmp_path / "build"
    link.symlink_to(tmp_path / "gone")

    result = runner.invoke(app, ["build", "my.yml", "--clean"])

    assert result.exit_code == 0, result.output
    assert built
    assert not link.is_symlink()
    assert f"removedthelink{link}" in "".join(result.output.split())


# ---------------------------------------------------------------------------
# A configured cache directory inside the tree refuses the removal
# ---------------------------------------------------------------------------


def _refused_clean(cfg: BuildConfig) -> str:
    from bakar.commands import console

    with console.capture() as cap, pytest.raises(typer.Exit) as excinfo:
        _clean_build_dir(cfg)
    assert excinfo.value.exit_code == 2
    out = " ".join(cap.get().split())
    assert "nothing was removed" in out
    assert "anyway" not in out
    return out


@pytest.mark.unit
@pytest.mark.parametrize("name", ["SSTATE_DIR", "DL_DIR"])
@pytest.mark.parametrize("source", ["env", "config"])
@pytest.mark.parametrize("where", ["inside", "same", "link-into", "link-out", "dotdot"])
def test_clean_refuses_a_cache_directory_inside_the_build_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, source: str, where: str
) -> None:
    """By written or by resolved path, and before the trash of a killed run is swept."""
    cfg, build_dir, _tmpdir = _tree_cfg(tmp_path)
    cache = build_dir / "cache"
    cache.mkdir()
    (cache / "keep").write_text("keep")
    value = cache
    if where == "same":
        value = build_dir
    elif where == "link-into":
        value = tmp_path / "alias"
        value.symlink_to(cache)
    elif where == "link-out":
        value = build_dir / "alias"
        value.symlink_to(tmp_path)
    elif where == "dotdot":
        value = build_dir.parent / "other" / ".." / build_dir.name / "cache"
    trash = build_dir.with_name(".bakar-trash-99999999999-build")
    trash.mkdir()
    if source == "env":
        monkeypatch.setenv(name, str(value))
    else:
        cfg = replace(cfg, **{name.lower(): str(value)})

    out = _refused_clean(cfg)

    assert (name if source == "env" else name.lower()) in out
    assert (cache / "keep").read_text() == "keep"
    assert trash.is_dir()


@pytest.mark.unit
def test_clean_refuses_a_cache_inside_a_build_dir_reached_through_a_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The workspace path goes through a link and the setting names the real directory."""
    cfg, build_dir, _tmpdir = _tree_cfg(tmp_path)
    alias = tmp_path / "alias"
    alias.symlink_to(cfg.workspace)
    monkeypatch.setenv("DL_DIR", str(build_dir / "downloads"))

    _refused_clean(replace(cfg, workspace=alias))

    assert build_dir.is_dir()


@pytest.mark.unit
@pytest.mark.parametrize("case", ["unset", "empty", "sibling", "parent", "env-wins"])
def test_clean_proceeds_when_no_configured_cache_is_inside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """bitbake's default ``build/downloads`` stays cleanable, and the environment wins over the config."""
    cfg, build_dir, _tmpdir = _tree_cfg(tmp_path)
    (build_dir / "downloads").mkdir()
    if case == "empty":
        monkeypatch.setenv("DL_DIR", "")
    elif case == "sibling":
        monkeypatch.setenv("DL_DIR", f"{build_dir}-downloads")
    elif case == "parent":
        monkeypatch.setenv("DL_DIR", str(build_dir.parent))
    elif case == "env-wins":
        cfg = replace(cfg, dl_dir=str(build_dir / "downloads"))
        monkeypatch.setenv("DL_DIR", str(tmp_path / "downloads"))

    _clean_build_dir(cfg)

    assert not build_dir.exists()


@pytest.mark.unit
def test_clean_of_a_linked_build_dir_ignores_a_cache_in_the_kept_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the link goes, so a cache named by its real path is safe; named through the link it is refused."""
    cfg = _cfg(tmp_path / "ws")
    build_dir = cfg.bsp_root / cfg.build_dir_name
    downloads = tmp_path / "outside" / "downloads"
    downloads.mkdir(parents=True)
    build_dir.parent.mkdir(parents=True)
    build_dir.symlink_to(downloads.parent)

    monkeypatch.setenv("DL_DIR", str(build_dir / "downloads"))
    _refused_clean(cfg)
    assert build_dir.is_symlink()

    monkeypatch.setenv("DL_DIR", str(downloads))
    _clean_build_dir(cfg)
    assert not os.path.lexists(build_dir)
    assert downloads.is_dir()


@pytest.mark.unit
def test_clean_refuses_when_the_cache_path_cannot_be_resolved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A dead mount gives no resolved path, so nothing says that the cache lies outside."""
    cfg, build_dir, _tmpdir = _tree_cfg(tmp_path)
    monkeypatch.setattr("bakar.bounded_probe._resolve_bounded", dict.fromkeys)

    monkeypatch.setenv("SSTATE_DIR", "/mnt/dead/sstate")

    assert "cannot tell whether SSTATE_DIR /mnt/dead/sstate" in _refused_clean(cfg)
    assert build_dir.is_dir()


@pytest.mark.unit
def test_clean_all_refuses_an_inside_cache_before_stopping_hashserv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner: CliRunner
) -> None:
    from bakar import hashserv
    from bakar.cli import app
    from bakar.user_config import UserConfig

    (tmp_path / ".bakar.toml").write_text("")
    downloads = tmp_path / "nxp" / "build" / "downloads"
    downloads.mkdir(parents=True)
    monkeypatch.setattr("bakar.commands._app._load_user_config_safe", lambda: UserConfig(dl_dir=str(downloads)))
    monkeypatch.chdir(tmp_path)
    stopped: list[object] = []
    monkeypatch.setattr(hashserv, "stop", stopped.append)

    result = runner.invoke(app, ["clean", "--all", "--bsp", "nxp"])

    assert result.exit_code == 2, result.output
    assert "dl_dir" in result.output
    assert downloads.is_dir()
    assert stopped == []


@pytest.mark.unit
def test_bbsetup_clean_refuses_a_cache_directory_inside_the_tmpdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner: CliRunner
) -> None:
    """Only the TMPDIR goes there, so a cache beside it in ``build/`` does not refuse."""
    from bakar.cli import app

    _no_gate(monkeypatch)
    setup_dir = _bbsetup_workspace(tmp_path, monkeypatch)
    tmpdir = setup_dir / "build" / "tmp"
    (tmpdir / "sstate").mkdir(parents=True)
    trash = tmpdir.with_name(".bakar-trash-99999999999-tmp")
    trash.mkdir()

    monkeypatch.setenv("SSTATE_DIR", str(tmpdir / "sstate"))
    refused = runner.invoke(app, ["build", "--clean"])
    assert refused.exit_code == 2, refused.output
    assert "SSTATE_DIR" in refused.output
    assert (tmpdir / "sstate").is_dir()
    assert trash.is_dir()

    beside = setup_dir / "build" / "sstate"
    beside.mkdir()
    monkeypatch.setenv("SSTATE_DIR", str(beside))
    cleaned = runner.invoke(app, ["build", "--clean"])
    assert cleaned.exit_code == 0, cleaned.output
    assert not tmpdir.exists()
    assert beside.is_dir()
