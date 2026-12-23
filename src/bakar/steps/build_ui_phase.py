"""Build phase and elapsed-time format shared by the build UI and its renderer.

A leaf, so the state machine and the renderer can both read these without
importing each other. It stays rich-free because ``build_ui`` imports it.
"""

from __future__ import annotations

from enum import Enum

from bakar.fmt import fmt_duration


class _Phase(Enum):
    SETUP = "setup"
    BUILD = "build"


def _fmt_stall(seconds: int) -> str:
    return fmt_duration(seconds)
