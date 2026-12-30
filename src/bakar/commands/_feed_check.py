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
from bakar.commands._app import console
from bakar.diagnostics import markup_safe
from bakar.feed import check as feed_check
from bakar.feed import layout as feed_layout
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


def _mapping(value: object) -> Mapping[object, object]:
    return value if isinstance(value, Mapping) else {}


def _distro(document: Mapping[str, object], target: str) -> Mapping[object, object]:
    """Return the project file's ``distro`` as it holds for ``target``."""
    written = _mapping(document.get("distro"))
    distro = {key: value for key, value in written.items() if not str(key).startswith("target-")}
    block = _mapping(written.get(f"target-{target}"))
    # ``version`` is the older spelling of ``release``, so a block with either replaces both.
    if {"release", "version"} & block.keys():
        distro.pop("release", None)
        distro.pop("version", None)
    return {**distro, **block}


def _split_releasever(value: object) -> tuple[str, str]:
    """Split ``<release>/<channel>``, which may go on to pin ``/snapshots/<id>``."""
    parts = str(value).split("/")
    if len(parts) == 4 and parts[2] == feed_layout.SNAPSHOTS_DIR:
        parts = parts[:2]
    if len(parts) != 2 or "{" in str(value) or not all(map(feed_mod.is_directory_name, parts)):
        raise _fail(f"cannot tell the channel from the release version {value!r}; pass --release and --channel")
    return parts[0], parts[1]


def _install_pair(document: Mapping[str, object], config: Mapping[str, object], target: str) -> tuple[object, object]:
    """Return the release and channel avocado would install from, in the order it looks for them."""
    distro = _distro(document, target)
    composed = _mapping(config.get("distro"))

    def written(env: str, *keys: str) -> object:
        if value := os.environ.get(env):
            return value
        value = next((distro[key] for key in keys if key in distro), None)
        if value is None:
            return composed.get(keys[0])
        if "{{" not in str(value):
            return value
        # avocado filled the template in for the default machine only.
        return composed.get(keys[0]) if config.get("default_target") in (None, target) else None

    release = written("AVOCADO_DISTRO_RELEASE", "release", "version")
    channel = written("AVOCADO_DISTRO_CHANNEL", "channel")
    repo = distro.get("repo")
    for given in (
        os.environ.get("AVOCADO_RELEASEVER"),
        os.environ.get("AVOCADO_SDK_REPO_RELEASE"),
        _mapping(repo).get("releasever"),
    ):
        if given is not None:
            return _split_releasever(given)
    if repo is None or isinstance(repo, str):
        feed = _mapping(_mapping(document.get("repos")).get(repo or "avocado"))
        if feed.get("releasever") is not None:
            return _split_releasever(feed["releasever"])
        pair = feed.get("release"), feed.get("channel")
        if all(pair):
            # Whether the feed's pair or the distro's wins then depends on what is pinned and published.
            if release and channel and (str(release), str(channel)) != (str(pair[0]), str(pair[1])):
                raise _fail("the distro feed and the distro name different channels; pass --release and --channel")
            return pair
    if (given := _mapping(document.get("sdk")).get("repo_release")) is not None:
        return _split_releasever(given)
    if os.environ.get("AVOCADO_DISTRO_ORG") or distro.get("org"):
        raise _fail("the project uses an organization's channel; pass --release and --channel")
    return release, channel


def _release_channel(
    document: Mapping[str, object],
    config: Mapping[str, object],
    target: str,
    release: str | None,
    channel: str | None,
) -> tuple[str, str]:
    """Return what was given, else what an install would use."""
    if release is not None and channel is not None:
        return release, channel
    found_release, found_channel = _install_pair(document, config, target)
    return (
        _default("--release", release, found_release, "release"),
        _default("--channel", channel, found_channel, "channel"),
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
    # Asked first: avocado composes for this machine when the project names no default.
    requested = target or os.environ.get("AVOCADO_TARGET")
    try:
        config = avocado_cli.project_config(project, target=requested)
    except avocado_cli.AvocadoConfigError as exc:
        raise _fail(str(exc)) from None

    target = _default("--target", target, requested or config.get("default_target"), "machine")
    release, channel = _release_channel(document, config, target, release, channel)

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
