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

from bakar.feed import layout as feed_layout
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
# A ``kernel`` block with one of these keys is one kernel, else a map of named kernels.
_KERNEL_FIELDS = frozenset(("package", "version", "compile", "install", "image", "cmdline", "cmdline_extra"))
# Avocado's own rule: a ``rootfs`` or ``initramfs`` with one of these keys is one image, else a map of named images.
_IMAGE_KEYS = frozenset((*_PACKAGE_KEYS, "filesystem", "overlay", "image", "post_install", "permissions"))

# The repositories avocado installs a request from: ``target/<m>`` alone; that and the SDK repositories;
# or that and ``target/<m>-ext``, which only the root file system installs leave enabled.
type _Source = Literal["target", "sdk", "image", "unjudged"]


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


@dataclass(frozen=True, slots=True)
class _Project:
    """avocado's answer, the project file, the checked machine and the project's other machines."""

    config: Mapping[str, object]
    document: Mapping[str, object]
    target: str
    others: frozenset[str]


@dataclass(frozen=True, slots=True)
class _Scope:
    """What ``avocado install`` leaves alone for the checked machine.

    ``doubtful`` extensions look unused, but an extension kept elsewhere may
    depend on them, so what the feed lacks of theirs is reported as not checked.
    """

    runtimes: frozenset[str] = frozenset()
    extensions: frozenset[str] = frozenset()
    doubtful: frozenset[str] = frozenset()


def _detail(config: Mapping[str, object], kind: str) -> list[Mapping[object, object]]:
    listed = _mapping(config.get("detail")).get(kind)
    return [_mapping(one) for one in listed] if isinstance(listed, list) else []


def _merged(base: object, over: object) -> object:
    """Avocado's merge of a machine block: mappings key by key, anything else replaces."""
    if isinstance(base, Mapping) and isinstance(over, Mapping):
        return {**base, **{key: _merged(base.get(key), value) for key, value in over.items()}}
    return over


def _for_machine(section: object, project: _Project) -> Mapping[object, object]:
    """Return ``section`` as it holds for the machine: its ``<m>`` and ``target-<m>`` blocks laid over it."""
    written = _mapping(section)
    body: object = {
        key: value
        for key, value in written.items()
        if key != project.target and key not in project.others and not str(key).startswith("target-")
    }
    for key in (project.target, f"target-{project.target}"):
        if isinstance(block := written.get(key), Mapping):
            body = _merged(body, block)
    return _mapping(body)


def _serves(project: _Project, runtime: Mapping[object, object]) -> bool:
    """Avocado's rule: ``targets`` wins over ``target``, a machine block counts, and neither means every machine."""
    declared = [_mapping(one) for one in _declared(project.document.get("runtimes"), str(runtime.get("name")))]
    for body in (*(_for_machine(one, project) for one in declared), runtime):
        targets, single = body.get("targets"), body.get("target")
        if isinstance(targets, list):
            return project.target in targets
        if isinstance(single, str) and "{{" not in single:
            return single == project.target
    # A runtime that names a machine only inside another machine's block is that machine's.
    own = f"target-{project.target}"
    return any(own in one for one in declared) or not any(
        key.startswith("target-") and {"target", "targets"} & _mapping(block).keys()
        for one in declared
        for key, block in one.items()
        if isinstance(key, str)
    )


def _resolved(name: str, target: str) -> str:
    return re.sub(r"\{\{\s*avocado\.target\s*\}\}", lambda _: target, name)


def _listed(entries: object, target: str) -> Iterator[str]:
    """Yield the names in an extension list: ``x``, ``{name: x}`` or ``{x: settings}``."""
    for entry in entries if isinstance(entries, list) else []:
        name = entry
        if isinstance(entry, Mapping):
            name = entry.get("name") or next(iter(entry), None)
        if isinstance(name, str):
            yield _resolved(name, target)


def _matching(name: str, composed: list[str]) -> list[str]:
    """Return the composed names that ``name`` stands for; an unresolved template stands for any text."""
    if name in composed or "{{" not in name:
        return [one for one in composed if one == name]
    pattern = ".+".join(re.escape(part) for part in _TEMPLATE.split(name))
    return [one for one in composed if re.fullmatch(pattern, one)]


def _scope(project: _Project) -> _Scope:
    """Return what only other machines install, walking from the runtimes that serve this one.

    Nothing is left out when no runtime serves it, or when neither avocado nor
    the project file says which extensions a runtime uses.
    """
    listed = project.config.get("runtimes")
    runtimes = [_mapping(one) for one in listed] if isinstance(listed, list) else []
    serving = [one for one in runtimes if _serves(project, one)]
    if not serving:
        return _Scope()
    others = frozenset(str(one.get("name")) for one in runtimes if one not in serving)

    extensions = _detail(project.config, "extensions")
    composed = [str(one.get("name")) for one in extensions]
    used = {str(one.get("name")): one.get("used_by_runtimes") for one in extensions}
    used_known = any(used.values())
    roots: set[str] = set()
    for runtime in serving:
        name = str(runtime.get("name"))
        bodies = [_for_machine(one, project) for one in _declared(project.document.get("runtimes"), name)]
        lists = [body["extensions"] for body in bodies if isinstance(body.get("extensions"), list)]
        if lists:
            used_known = True
            for entries in lists:
                for wanted in _listed(entries, project.target):
                    roots.update(_matching(wanted, composed))
        else:
            roots.update(one for one, users in used.items() if isinstance(users, list) and name in users)
    if not used_known:
        return _Scope(runtimes=others)

    unseen = False
    pending = list(roots)
    while pending:
        declared = _declared(project.document.get("extensions"), pending.pop())
        bodies = [_for_machine(one, project) for one in declared]
        if not declared:
            unseen = unseen or _external_extensions(project.document)
        for body in bodies:
            unseen = unseen or ("source" in body and "depends_on" not in body)
            for wanted in _listed(body.get("depends_on"), project.target):
                for found in _matching(wanted, composed):
                    if found not in roots:
                        roots.add(found)
                        pending.append(found)
    rest = frozenset(composed) - roots
    return _Scope(others, doubtful=rest) if unseen else _Scope(others, extensions=rest)


def _composed_elsewhere(document: Mapping[str, object], declared: list[object]) -> bool:
    """Whether an extension's package list comes from a file of its own, which alone says what it compiles.

    That is one the project file takes from a ``source`` without listing
    packages, or one it does not mention although it takes others from elsewhere.
    """
    if not declared:
        return _external_extensions(document)
    sections = [_mapping(one) for one in declared]
    return any("source" in one for one in sections) and not any(set(_PACKAGE_KEYS) & one.keys() for one in sections)


def _composed_requests(project: _Project, scope: _Scope) -> Iterator[_Request]:
    """Yield every package of avocado's composed lists: runtimes, then extensions, then the SDK."""
    document = project.document
    detail = project.config.get("detail")
    if not isinstance(detail, Mapping):
        raise ProjectCheckError("avocado's configuration has no 'detail'")

    def section(packages: list[str], wanted_by: str, source: _Source, declared: list[object]) -> Iterator[_Request]:
        entries = [_mapping(_mapping(one).get("packages")) for one in declared]
        for package in packages:
            if not any(_is_built(entry.get(package)) for entry in entries):
                yield _Request(package, wanted_by, source)

    for kind, label, left_alone in (
        ("runtimes", "runtime", scope.runtimes),
        ("extensions", "extension", scope.extensions),
    ):
        composed = detail.get(kind)
        if not isinstance(composed, list):
            raise ProjectCheckError(f"avocado's configuration has no 'detail.{kind}'")
        for item in composed:
            entry = _mapping(item)
            name = entry.get("name")
            if not isinstance(name, str):
                raise ProjectCheckError(f"avocado's configuration has an entry without a name in 'detail.{kind}'")
            packages = _packages(entry, f"'detail.{kind}' for {name}")
            if name in left_alone:
                continue
            declared = _declared(document.get(kind), name)
            source: _Source = "target"
            if kind == "extensions" and (name in scope.doubtful or _composed_elsewhere(document, declared)):
                source = "unjudged"
            yield from section(packages, f"{label} {name}", source, declared)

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


def _compiles(body: Mapping[object, object]) -> Iterator[str]:
    """Yield every compile section that a package of ``body`` names."""
    for key in _PACKAGE_KEYS:
        for entry in _mapping(body.get(key)).values():
            if isinstance(name := _mapping(entry).get("compile"), str):
                yield name


def _kernels(document: Mapping[str, object]) -> Mapping[object, object]:
    """Return the kernels by name; a ``kernel`` block with fields of its own is the one named ``default``."""
    block = _mapping(document.get("kernel"))
    if _KERNEL_FIELDS.intersection(block):
        return {"default": {key: value for key, value in block.items() if not _is_override(key)}}
    return block


def _runtime_views(project: _Project, scope: _Scope) -> Iterator[tuple[str, Mapping[object, object]]]:
    """Yield every runtime that serves the machine, as the project file declares it for that machine."""
    for item in _detail(project.config, "runtimes"):
        name = str(item.get("name"))
        if name not in scope.runtimes:
            for section in _declared(project.document.get("runtimes"), name):
                yield name, _for_machine(section, project)


def _active_compiles(project: _Project, scope: _Scope) -> frozenset[str]:
    kernels = _kernels(project.document)
    found: set[str] = set()
    for name, extension in _mapping(project.document.get("extensions")).items():
        if name not in scope.extensions:
            # Avocado reads an extension's own ``packages`` here, never those of a block.
            found.update(_compiles(_mapping(extension)))
    for _name, body in _runtime_views(project, scope):
        found.update(_compiles(body))
        kernel = body.get("kernel")
        spec = _mapping(kernels.get(kernel) if isinstance(kernel, str) else kernel)
        if isinstance(compiled := spec.get("compile"), str):
            found.add(compiled)
    return frozenset(found)


def _external_extensions(document: Mapping[str, object]) -> bool:
    return any("source" in _mapping(one) for one in _mapping(document.get("extensions")).values())


def _left_out(project: _Project, scope: _Scope) -> Iterator[_Section]:
    document = project.document
    for name, extension in _mapping(document.get("extensions")).items():
        if name not in scope.extensions:
            body = _mapping(_mapping(extension).get("sdk"))
            source: _Source = "unjudged" if name in scope.doubtful else "sdk"
            yield _Section(f"extensions.{name}.sdk", f"extension {name} sdk", source, body)
    # Avocado installs a compile section only when something names it. An extension kept
    # elsewhere may name one unseen, so such a section is then reported, not dropped.
    active, external = _active_compiles(project, scope), _external_extensions(document)
    for name, section in _mapping(_mapping(document.get("sdk")).get("compile")).items():
        if name in active or external:
            source = "target" if name in active else "unjudged"
            yield _Section(f"sdk.compile.{name}", f"sdk compile {name}", source, _mapping(section))
    for kind in ("rootfs", "initramfs"):
        image = {key: value for key, value in _mapping(document.get(kind)).items() if key != "source"}
        named = not _IMAGE_KEYS.intersection(image)
        # Override blocks may stand beside named images, so the section itself is always one part.
        shared = {key: value for key, value in image.items() if not named or _is_override(key)}
        yield _Section(kind, kind, "image", shared)
        if named:
            # Avocado installs ``default``, else the only image, else none of the project's.
            # It counts override blocks as images for the initramfs alone.
            images = [key for key in image if kind == "initramfs" or not _is_override(key)]
            chosen = "default" if "default" in images else images[0] if len(images) == 1 else None
            if isinstance(chosen, str) and not _is_override(chosen) and chosen not in project.others:
                yield _Section(f"{kind}.{chosen}", f"{kind} {chosen}", "image", _mapping(image[chosen]))


def _left_out_requests(sections: Iterable[_Section]) -> Iterator[_Request]:
    for section in sections:
        entries: dict[object, object] = {}
        for key in reversed(_PACKAGE_KEYS):
            entries.update(_mapping(section.body.get(key)))
        for package, entry in entries.items():
            if isinstance(package, str) and not _is_built(entry):
                yield _Request(package, section.wanted_by, section.source)


def _kernel_requests(project: _Project, scope: _Scope) -> Iterator[_Request]:
    """Yield the kernel package of every runtime, which the composed lists do not name."""
    kernels = _kernels(project.document)
    for name, body in _runtime_views(project, scope):
        kernel = body.get("kernel")
        if kernel is None:
            continue
        if isinstance(kernel, str) and kernel not in kernels:
            yield _Request(f"the kernel {kernel}", f"runtime {name}", "unjudged")
            continue
        spec = _mapping(kernels[kernel] if isinstance(kernel, str) else kernel)
        # Only ``package`` names something to install from the feed.
        if "compile" not in spec and isinstance(package := spec.get("package"), str):
            yield _Request(package, f"runtime {name}", "target")


def _unfetched(project: _Project, scope: _Scope) -> Iterator[str]:
    """Yield what is kept outside the project file and came back without any package."""
    for kind in ("rootfs", "initramfs"):
        image = _mapping(project.document.get(kind))
        if "source" in image and not set(_PACKAGE_KEYS) & image.keys():
            yield f"{kind} (taken from another directory)"
    for entry in _detail(project.config, "extensions"):
        name = str(entry.get("name"))
        if entry.get("packages") or name in scope.extensions:
            continue
        for section in map(_mapping, _declared(project.document.get("extensions"), name)):
            source = _mapping(section.get("source"))
            if source and source.get("type") != "path" and not set(_PACKAGE_KEYS) & section.keys():
                yield f"extension {name} (avocado listed no package for it; it may not be fetched)"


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
        (repo_dir / feed_layout.REPODATA_DIR / feed_layout.REPOMD).lstat()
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
    project = _Project(config, document, target, others)
    scope = _scope(project)
    left_out = list(_left_out(project, scope))
    requests = [
        *_composed_requests(project, scope),
        *_left_out_requests(left_out),
        *_kernel_requests(project, scope),
    ]

    target_repo = f"{feed_layout.TARGET_DIR}/{target}"
    ext_repo = f"{target_repo}{feed_layout.EXT_SUFFIX}"
    if not _has_index(channel_dir / target_repo):
        raise ProjectCheckError(f"no index for {target_repo} in {channel_dir}")
    in_target = _provided(channel_dir, target_repo)
    in_ext = _provided(channel_dir, ext_repo)
    provided_from: dict[_Source, frozenset[str]] = {
        "target": in_target,
        "sdk": in_target
        | _provided(channel_dir, f"{feed_layout.SDK_DIR}/{target}")
        | _provided(channel_dir, feed_layout.SDK_ALL_REPO),
        "image": in_target | in_ext,
    }

    checked = 0
    missing: list[Missing] = []
    unchecked: list[str] = []
    for request in requests:
        package = request.package
        if request.source == "unjudged":
            # What the feed has is fine either way; what it lacks may be built by the project.
            if package in in_target:
                checked += 1
            else:
                unchecked.append(f"{package} ({request.wanted_by})")
            continue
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

    unchecked.extend(_unfetched(project, scope))
    unchecked.extend(_unchecked_blocks(document, left_out, target, others))
    default = config.get("default_target")
    # With no default, avocado composed the lists for the machine it was asked about.
    if default is not None and target != default:
        unchecked.append(f"what differs for {target}: the lists were composed for the default machine {default}")
    return ProjectReport(checked=checked, missing=tuple(missing), unchecked=tuple(unchecked))
