"""Compare the packages an avocado project asks for with what a feed channel lists.

Pure logic for ``bakar feed check``: it opens the channel's lists for reading
and nothing else. Composing extensions, paths and variables is avocado's work,
so the package lists of runtimes, extensions and the SDK come from ``avocado
config show --detail``. That report drops how a package is obtained, the blocks
that hold for one machine or one kernel, and the packages of the root file
systems, the compile sections and an extension's own SDK part; only those are
looked up in the project file.
"""

from __future__ import annotations

import io
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from defusedxml import DefusedXmlException
from defusedxml import ElementTree as ET  # noqa: N817 - ET for ElementTree is the established convention

from bakar.feed_compose_source import (
    _COMMON_NS,
    _METADATA_TAG,
    _PACKAGE_TAG,
    _RPM_NS,
    ComposeError,
    primary_xml,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from pathlib import Path

_NAME = f"{{{_COMMON_NS}}}name"
_FILE = f"{{{_COMMON_NS}}}format/{{{_COMMON_NS}}}file"
_PROVIDED = f"{{{_COMMON_NS}}}format/{{{_RPM_NS}}}provides/{{{_RPM_NS}}}entry"

# A mapping with one of these keys is built from the project, not taken from the feed.
_BUILT_BY_PROJECT = ("compile", "extensions")
# A template that avocado left in place, or a glob that dnf expands.
_NOT_A_NAME = ("{{", "*", "?", "[")
_TEMPLATE = re.compile(r"\{\{.*?\}\}")
# ``dependencies`` is avocado's older spelling of ``packages`` in image and compile sections.
_PACKAGE_KEYS = ("packages", "dependencies")
# Avocado's own rule: a ``rootfs`` or ``initramfs`` with one of these keys is one image, else a map of named images.
_IMAGE_KEYS = frozenset((*_PACKAGE_KEYS, "filesystem", "overlay", "image", "post_install", "permissions"))

# The repositories avocado installs a request from: ``target/<m>`` alone; that and the SDK repositories;
# or that and ``target/<m>-ext``, which only the root file system installs leave enabled.
type _Source = Literal["target", "sdk", "image"]


class ProjectCheckError(RuntimeError):
    """The comparison cannot be made; the message is one line."""

    def __init__(self, message: str) -> None:
        super().__init__(" ".join(message.split()))


@dataclass(frozen=True, slots=True)
class Missing:
    """A package the channel cannot provide.

    ``wanted_by`` is ``runtime <n>``, ``extension <n>``, ``extension <n> sdk``,
    ``sdk``, ``sdk compile <n>``, ``rootfs`` or ``initramfs``; the last two are
    followed by the name when the project names its images.
    """

    package: str
    wanted_by: str
    note: str = ""


@dataclass(frozen=True, slots=True)
class ProjectReport:
    """``checked`` counts the requests looked up; ``unchecked`` names what could not be judged."""

    checked: int
    missing: tuple[Missing, ...]
    unchecked: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Request:
    package: str
    wanted_by: str
    source: _Source


def _mapping(value: object) -> Mapping[object, object]:
    return value if isinstance(value, Mapping) else {}


def _packages(entry: Mapping[object, object], where: str) -> list[str]:
    packages = entry.get("packages")
    if not isinstance(packages, list) or not all(isinstance(p, str) for p in packages):
        raise ProjectCheckError(f"avocado's configuration has no package list in {where}")
    return packages


def _is_built(entry: object) -> bool:
    return any(key in _mapping(entry) for key in _BUILT_BY_PROJECT)


def _declared(sections: object, name: str) -> list[object]:
    """Return the sections of the project file that avocado composed into ``name``.

    An exact name wins. Otherwise a template in a section's name stands for any
    text, because only avocado knows its value.
    """
    entries = _mapping(sections)
    if name in entries:
        return [entries[name]]
    return [
        section
        for key, section in entries.items()
        if isinstance(key, str)
        and "{{" in key
        and re.fullmatch(".+".join(re.escape(part) for part in _TEMPLATE.split(key)), name)
    ]


def _composed_requests(config: Mapping[str, object], document: Mapping[str, object]) -> Iterator[_Request]:
    """Yield every package of avocado's composed lists: runtimes, then extensions, then the SDK."""
    detail = config.get("detail")
    if not isinstance(detail, Mapping):
        raise ProjectCheckError("avocado's configuration has no 'detail'")

    def section(packages: list[str], wanted_by: str, source: _Source, declared: list[object]) -> Iterator[_Request]:
        entries = [_mapping(_mapping(one).get("packages")) for one in declared]
        for package in packages:
            if not any(_is_built(entry.get(package)) for entry in entries):
                yield _Request(package, wanted_by, source)

    for kind, label in (("runtimes", "runtime"), ("extensions", "extension")):
        composed = detail.get(kind)
        if not isinstance(composed, list):
            raise ProjectCheckError(f"avocado's configuration has no 'detail.{kind}'")
        for item in composed:
            entry = _mapping(item)
            name = entry.get("name")
            if not isinstance(name, str):
                raise ProjectCheckError(f"avocado's configuration has an entry without a name in 'detail.{kind}'")
            packages = _packages(entry, f"'detail.{kind}' for {name}")
            yield from section(packages, f"{label} {name}", "target", _declared(document.get(kind), name))

    if "sdk" not in detail:
        raise ProjectCheckError("avocado's configuration has no 'detail.sdk'")
    if detail["sdk"] is not None:
        yield from section(_packages(_mapping(detail["sdk"]), "'detail.sdk'"), "sdk", "sdk", [document.get("sdk")])


@dataclass(frozen=True, slots=True)
class _Section:
    """A part of the project file with packages that avocado's composed lists leave out."""

    path: str
    wanted_by: str
    source: _Source
    body: Mapping[object, object]


def _is_override(key: object) -> bool:
    return isinstance(key, str) and key.startswith(("target-", "kernel-"))


def _left_out(document: Mapping[str, object], others: frozenset[str]) -> Iterator[_Section]:
    for name, extension in _mapping(document.get("extensions")).items():
        body = _mapping(_mapping(extension).get("sdk"))
        yield _Section(f"extensions.{name}.sdk", f"extension {name} sdk", "sdk", body)
    for name, section in _mapping(_mapping(document.get("sdk")).get("compile")).items():
        yield _Section(f"sdk.compile.{name}", f"sdk compile {name}", "target", _mapping(section))
    for kind in ("rootfs", "initramfs"):
        image = _mapping(document.get(kind))
        named = not _IMAGE_KEYS.intersection(image)
        # Override blocks may stand beside named images, so the section itself is always one part.
        shared = {key: value for key, value in image.items() if not named or _is_override(key)}
        yield _Section(kind, kind, "image", shared)
        if named:
            for name, section in image.items():
                if not _is_override(name) and name not in others:
                    yield _Section(f"{kind}.{name}", f"{kind} {name}", "image", _mapping(section))


def _left_out_requests(sections: Iterable[_Section]) -> Iterator[_Request]:
    for section in sections:
        entries: dict[object, object] = {}
        for key in reversed(_PACKAGE_KEYS):
            entries.update(_mapping(section.body.get(key)))
        for package, entry in entries.items():
            if isinstance(package, str) and not _is_built(entry):
                yield _Request(package, section.wanted_by, section.source)


def _blocks(section: object, path: str, target: str, others: frozenset[str]) -> Iterator[str]:
    """Yield the path of every block below ``section`` that holds for ``target`` and asks for packages.

    Only block keys are entered, never ``packages``: real packages are called
    ``kernel-module-*``.
    """
    for key, block in _mapping(section).items():
        if not isinstance(key, str) or key in others:
            continue
        if key not in (target, f"target-{target}") and not key.startswith("kernel-"):
            continue
        here = f"{path}.{key}"
        body = _mapping(block)
        if any(part.get(name) for part in (body, _mapping(body.get("sdk"))) for name in _PACKAGE_KEYS):
            yield here
        yield from _blocks(block, here, target, others)


def _unchecked_blocks(
    document: Mapping[str, object], left_out: Iterable[_Section], target: str, others: frozenset[str]
) -> Iterator[str]:
    for kind in ("runtimes", "extensions"):
        for name, section in _mapping(document.get(kind)).items():
            yield from _blocks(section, f"{kind}.{name}", target, others)
    yield from _blocks(document.get("sdk"), "sdk", target, others)
    for section in left_out:
        yield from _blocks(section.body, section.path, target, others)


def _has_index(repo_dir: Path) -> bool:
    try:
        (repo_dir / "repodata" / "repomd.xml").lstat()
    except FileNotFoundError, NotADirectoryError:
        return False
    except OSError as exc:
        raise ProjectCheckError(f"cannot read the index of {repo_dir}: {exc.strerror or exc}") from None
    return True


def _provided(channel_dir: Path, repo: str) -> frozenset[str]:
    """Return every package name, provided name and file that ``repo`` lists; no index provides nothing."""
    repo_dir = channel_dir / repo
    if not _has_index(repo_dir):
        return frozenset()
    found: set[str] = set()
    last = None
    try:
        for _event, element in ET.iterparse(io.BytesIO(primary_xml(repo_dir, repo)), events=("end",)):
            last = element
            if element.tag != _PACKAGE_TAG:
                continue
            found.add((element.findtext(_NAME) or "").strip())
            found.update(entry.get("name", "") for entry in element.iterfind(_PROVIDED))
            found.update((file.text or "").strip() for file in element.iterfind(_FILE))
            element.clear()
    except ComposeError as exc:
        raise ProjectCheckError(str(exc)) from None
    except (ET.ParseError, DefusedXmlException) as exc:
        raise ProjectCheckError(f"repository {repo!r}: primary listing is not readable XML: {exc}") from None
    if last is None or last.tag != _METADATA_TAG:
        raise ProjectCheckError(f"repository {repo!r}: primary listing root element is not metadata in {_COMMON_NS}")
    return frozenset(found)


def check_project(
    config: Mapping[str, object], document: Mapping[str, object], channel_dir: Path, target: str
) -> ProjectReport:
    """Compare what the project asks for with the lists of ``channel_dir`` for ``target``.

    ``config`` is avocado's composed configuration and ``document`` the parsed
    ``avocado.yaml``. Raises ``ProjectCheckError`` when ``config`` lacks a part,
    ``target/<target>`` has no index, or a list cannot be read.
    """
    supported = config.get("supported_targets")
    names = supported if isinstance(supported, list) else []
    others = frozenset(name for name in names if isinstance(name, str) and name != target)
    left_out = list(_left_out(document, others))
    requests = [*_composed_requests(config, document), *_left_out_requests(left_out)]

    target_repo, ext_repo = f"target/{target}", f"target/{target}-ext"
    if not _has_index(channel_dir / target_repo):
        raise ProjectCheckError(f"no index for {target_repo} in {channel_dir}")
    in_target = _provided(channel_dir, target_repo)
    in_ext = _provided(channel_dir, ext_repo)
    provided_from: dict[_Source, frozenset[str]] = {
        "target": in_target,
        "sdk": in_target | _provided(channel_dir, f"sdk/{target}") | _provided(channel_dir, "sdk/all"),
        "image": in_target | in_ext,
    }

    checked = 0
    missing: list[Missing] = []
    unchecked: list[str] = []
    for request in requests:
        package = request.package
        provided = package in provided_from[request.source]
        # A primary listing names only some files, so an unlisted path may still be in a package.
        unlisted_path = package.startswith("/") and not provided and package not in in_ext
        if unlisted_path or any(mark in package for mark in _NOT_A_NAME):
            unchecked.append(f"{package} ({request.wanted_by})")
            continue
        checked += 1
        if not provided:
            note = f"only {ext_repo} has it, and avocado disables that repository here" if package in in_ext else ""
            missing.append(Missing(package, request.wanted_by, note))

    unchecked.extend(_unchecked_blocks(document, left_out, target, others))
    default = config.get("default_target")
    if target != default:
        unchecked.append(f"what differs for {target}: the lists were composed for the default machine {default}")
    return ProjectReport(checked=checked, missing=tuple(missing), unchecked=tuple(unchecked))
