"""Dispatch error output keeps bracketed text instead of reading it as markup."""

from __future__ import annotations

from typing import TYPE_CHECKING

from bakar.release_workspace import ReleaseRoutingError
from bakar.steps import avocado_dispatch as ad
from tests.test_avocado_dispatch import Recorder, _dispatch, checkout, rec  # noqa: F401

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

TOKEN = "[/x] [build]"
KAS = "kas/machine/m.yml"


def test_routing_error_text_is_not_parsed_as_markup(
    rec: Recorder,  # noqa: F811
    checkout: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def refuse(_value: str | None) -> None:
        raise ReleaseRoutingError(f"bad value {TOKEN}")

    monkeypatch.setattr(ad, "parse_repo_policy", refuse)
    assert _dispatch(checkout, KAS, ["build", KAS]) == 2
    err = capsys.readouterr().err
    assert "cannot dispatch:" in err
    assert TOKEN in err


def test_workspace_check_error_text_is_not_parsed_as_markup(
    rec: Recorder,  # noqa: F811
    checkout: Path,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    rec.workspace_error = f"workspace {TOKEN} missing"
    assert _dispatch(checkout, KAS, ["build", KAS]) == 1
    err = capsys.readouterr().err
    assert "remote workspace check failed:" in err
    assert f"workspace {TOKEN} missing" in err
