"""The lock gate returns plain refusal details and its console keeps emoji codes."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from bakar import lock_gate

if TYPE_CHECKING:
    from pathlib import Path


def test_peer_held_detail_is_not_pre_escaped(tmp_path: Path) -> None:
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / ".bakar-lock-host").write_text("pc[/x]\n", encoding="utf-8")
    cfg = cast("Any", SimpleNamespace(bsp_root=tmp_path, build_dir_name="build"))

    refusal = lock_gate.lock_mutation_guard(cfg)

    assert refusal is not None
    assert refusal.detail == "lock marker names pc[/x]"


def test_console_keeps_emoji_codes() -> None:
    with lock_gate.console.capture() as captured:
        lock_gate.console.print("task :smile: in layer")

    assert ":smile:" in captured.get()
