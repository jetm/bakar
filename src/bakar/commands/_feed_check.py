"""The body of ``bakar feed check``: read the project, compare, report.

The ``missing:`` lines are the command's data and go to stdout; everything else
goes to the console on stderr. Nothing here creates or locks the feed.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import TYPE_CHECKING

import typer

from bakar import feed as feed_mod
from bakar import feed_check
from bakar.commands._app import console
from bakar.diagnostics import markup_safe
from bakar.kas_read import KasYamlError, read_kas_yaml
from bakar.log_text import clean_text
from bakar.steps import avocado_cli

if TYPE_CHECKING:
    from pathlib import Path

_PROJECT_FILE = "avocado.yaml"
_NEVER_CHECKED = (
    "never checked: package versions, packages avocado itself adds to the root file systems, "
    "extensions fetched as packages, feeds the project adds, and the SDK packages, compile sections "
    "and blocks of extensions kept outside avocado.yaml"
)


def _one_line(value: object) -> str:
    """Return text from a file or from avocado without line breaks or escape sequences."""
    return clean_text(" ".join(str(value).split()))


def _say(line: str) -> None:
    """Print one report line on stderr; ``line`` is plain text, never markup."""
    console.print(markup_safe(line), soft_wrap=True, highlight=False, emoji=False)


def _fail(message: str) -> typer.Exit:
    _say(_one_line(message))
    return typer.Exit(code=2)


def _require_name(option: str, value: str) -> str:
    if not feed_mod.is_directory_name(value):
        raise _fail(f"{option} must be one directory name, got {value!r}")
    return value


def _default(option: str, given: str | None, answer: object, what: str) -> str:
    """Return ``given``, else avocado's ``answer`` as text, refusing what is not a directory name."""
    if given is not None:
        return given
    if not isinstance(answer, str | int | float):
        raise _fail(f"avocado's configuration names no {what}; pass {option}")
    return _require_name(option, str(answer))


def _release_channel(
    document: Mapping[str, object], config: Mapping[str, object], release: str | None, channel: str | None
) -> tuple[str, str]:
    """Return what was given, else what an install would use: the environment wins over the project file."""
    if release is not None and channel is not None:
        return release, channel
    repo = document.get("distro")
    repo = repo.get("repo") if isinstance(repo, Mapping) else None
    # A release version, ``<release>/<channel>``, replaces both.
    releasever = os.environ.get("AVOCADO_RELEASEVER") or (repo.get("releasever") if isinstance(repo, Mapping) else None)
    if releasever is not None:
        parts = str(releasever).split("/")
        if len(parts) != 2 or "{" in str(releasever) or not all(map(feed_mod.is_directory_name, parts)):
            raise _fail(
                f"cannot tell the channel from the release version {releasever!r}; pass --release and --channel"
            )
        return release or parts[0], channel or parts[1]
    distro = config.get("distro")
    distro = distro if isinstance(distro, Mapping) else {}
    return (
        _default("--release", release, os.environ.get("AVOCADO_DISTRO_RELEASE") or distro.get("release"), "release"),
        _default("--channel", channel, os.environ.get("AVOCADO_DISTRO_CHANNEL") or distro.get("channel"), "channel"),
    )


def _read_document(path: Path) -> Mapping[str, object]:
    try:
        document = read_kas_yaml(path)
    except KasYamlError as exc:
        cause = exc.__cause__
        raise _fail(f"cannot read {path}: {type(cause).__name__}: {cause}") from None
    if not isinstance(document, Mapping):
        raise _fail(f"cannot read {path}: it is not a YAML mapping")
    return document


def run_check(project: Path, feed_root: Path, *, release: str | None, channel: str | None, target: str | None) -> int:
    """Print the comparison and return the exit status: 1 missing, else 2 not checked, else 0.

    A comparison that cannot be made raises ``typer.Exit(2)``.
    """
    for option, value in (("--release", release), ("--channel", channel), ("--target", target)):
        if value is not None:
            _require_name(option, value)
    document = _read_document(project / _PROJECT_FILE)
    try:
        config = avocado_cli.project_config(project)
    except avocado_cli.AvocadoConfigError as exc:
        raise _fail(str(exc)) from None

    release, channel = _release_channel(document, config, release, channel)
    target = _default("--target", target, os.environ.get("AVOCADO_TARGET") or config.get("default_target"), "machine")

    channel_dir = feed_mod.channel_root(feed_root, release=release, channel=channel)
    if not channel_dir.is_dir():
        raise _fail(f"no such channel: {channel_dir}. Check --release, --channel and --workspace.")
    try:
        report = feed_check.check_project(config, document, channel_dir, target)
    except (feed_check.ProjectCheckError, OSError) as exc:
        raise _fail(str(exc)) from None

    _say(f"channel: {_one_line(channel_dir)} (current packages, not the snapshot the project is pinned to)")
    _say(f"machine: {_one_line(target)}")
    for missing in report.missing:
        note = f" ({_one_line(missing.note)})" if missing.note else ""
        typer.echo(f"missing: {_one_line(missing.package)} - {_one_line(missing.wanted_by)}{note}")
    for entry in report.unchecked:
        _say(f"not checked: {_one_line(entry)}")
    _say(_NEVER_CHECKED)
    _say(f"{report.checked} checked, {len(report.missing)} missing, {len(report.unchecked)} not checked")

    if report.missing:
        return 1
    return 2 if report.unchecked else 0
