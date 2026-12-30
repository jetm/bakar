"""Compare a composed overlay with the public feed, for ``bakar feed compose``.

A package the overlay carries at an older version than the public feed offers is
"hidden": a client that sees both repositories resolves to the newer public one
and never installs the overlay build. This module fetches only the public
metadata (``repomd.xml`` and the primary listing of each repository) and never
a package file; only names and versions are read.

The overlay is taken structurally (anything with ``name``, ``epoch``,
``version`` and ``release``), so the compose engine does not import this module.
``fetch`` is injected; the default is a small https-only ``urllib`` GET.
"""

from __future__ import annotations

import io
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from bakar.feed import layout as feed_layout
from bakar.feed_compose_source import ComposeError, PrimaryEntry, parse_primary
from bakar.feed_mirror_meta import MetadataError, _decompressor, parse_repomd
from bakar.feed_mirror_paths import UnsafePathError, confine_metadata_href

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

# Ceiling on one fetched body and on one decompressed primary.
MAX_BODY_BYTES = 256 * 1024 * 1024
FETCH_TIMEOUT_SECONDS = 60
USER_AGENT = "bakar"


class FetchNotFound(Exception):  # noqa: N818 - named for the HTTP condition, not an error class family
    """The server answered 404 for a URL; a tolerated outcome for a repository."""


class ShadowSkipped(Exception):  # noqa: N818 - a skip signal, not a fault
    """The shadow report could not be produced; ``reason`` says why."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class PackageVersion(Protocol):
    """What the report reads of a package."""

    @property
    def name(self) -> str: ...
    @property
    def epoch(self) -> str: ...
    @property
    def version(self) -> str: ...
    @property
    def release(self) -> str: ...


@dataclass(frozen=True, slots=True)
class ShadowReport:
    """``hidden`` holds ``(name, local_evr, public_evr)``; ``counts`` summarises."""

    hidden: tuple[tuple[str, str, str], ...]
    local_only: tuple[str, ...]
    counts: dict[str, int]


def _is_digit(ch: str) -> bool:
    return "0" <= ch <= "9"


def _is_alpha(ch: str) -> bool:
    return "a" <= ch <= "z" or "A" <= ch <= "Z"


def _is_alnum(ch: str) -> bool:
    return _is_digit(ch) or _is_alpha(ch)


def _skip_separators(text: str, pos: int) -> int:
    while pos < len(text) and not _is_alnum(text[pos]) and text[pos] not in "~^":
        pos += 1
    return pos


def _segment_end(text: str, pos: int, test: Callable[[str], bool]) -> int:
    while pos < len(text) and test(text[pos]):
        pos += 1
    return pos


def _cmp(left: str, right: str) -> int:
    return (left > right) - (left < right)


def rpm_vercmp(a: str, b: str) -> int:
    """Compare two version strings as rpm's ``rpmvercmp`` does; returns -1, 0 or 1."""
    if a == b:
        return 0
    i = j = 0
    while i < len(a) or j < len(b):
        i = _skip_separators(a, i)
        j = _skip_separators(b, j)
        ca = a[i] if i < len(a) else ""
        cb = b[j] if j < len(b) else ""
        if ca == "~" or cb == "~":
            if ca != "~":
                return 1
            if cb != "~":
                return -1
            i += 1
            j += 1
            continue
        if ca == "^" or cb == "^":
            if not ca:
                return -1
            if not cb:
                return 1
            if ca != "^":
                return 1
            if cb != "^":
                return -1
            i += 1
            j += 1
            continue
        if not (ca and cb):
            break
        numeric = _is_digit(ca)
        test = _is_digit if numeric else _is_alpha
        i_end = _segment_end(a, i, test)
        j_end = _segment_end(b, j, test)
        seg_a, seg_b = a[i:i_end], b[j:j_end]
        i, j = i_end, j_end
        if not seg_b:
            return 1 if numeric else -1
        if not seg_a:
            return -1
        if numeric:
            seg_a, seg_b = seg_a.lstrip("0"), seg_b.lstrip("0")
            if len(seg_a) != len(seg_b):
                return 1 if len(seg_a) > len(seg_b) else -1
        result = _cmp(seg_a, seg_b)
        if result:
            return result
    if i >= len(a) and j >= len(b):
        return 0
    return 1 if i < len(a) else -1


def evr_compare(left: tuple[str, str, str], right: tuple[str, str, str]) -> int:
    """Compare ``(epoch, version, release)`` triples; an empty epoch is 0."""
    for a, b in zip(
        (left[0] or "0", left[1], left[2]),
        (right[0] or "0", right[1], right[2]),
        strict=True,
    ):
        result = rpm_vercmp(a, b)
        if result:
            return result
    return 0


def _format_evr(evr: tuple[str, str, str]) -> str:
    epoch, version, release = evr
    prefix = f"{epoch}:" if epoch not in ("", "0") else ""
    return f"{prefix}{version}-{release}" if release else f"{prefix}{version}"


def _newest(packages: Iterable[PackageVersion]) -> dict[str, tuple[str, str, str]]:
    newest: dict[str, tuple[str, str, str]] = {}
    for package in packages:
        evr = (package.epoch, package.version, package.release)
        current = newest.get(package.name)
        if current is None or evr_compare(evr, current) > 0:
            newest[package.name] = evr
    return newest


def shadow_report(overlay: Iterable[PackageVersion], public: Iterable[PackageVersion]) -> ShadowReport:
    """Names whose newest overlay version is older than the newest public one."""
    local = _newest(overlay)
    remote = _newest(public)
    hidden = tuple(
        (name, _format_evr(local[name]), _format_evr(remote[name]))
        for name in sorted(local)
        if name in remote and evr_compare(local[name], remote[name]) < 0
    )
    local_only = tuple(sorted(name for name in local if name not in remote))
    counts = {
        "overlay": len(local),
        "public": len(remote),
        "hidden": len(hidden),
        "local_only": len(local_only),
    }
    return ShadowReport(hidden=hidden, local_only=local_only, counts=counts)


class _HttpsOnlyRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: PLR0913
        if not newurl.lower().startswith("https://"):
            raise urllib.error.URLError(f"refusing a redirect to a non-https URL: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def default_fetch(url: str) -> bytes:
    """GET ``url`` over https, bounded in size and time; 404 raises ``FetchNotFound``."""
    if not url.lower().startswith("https://"):
        raise ValueError(f"refusing a non-https URL: {url}")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    opener = urllib.request.build_opener(_HttpsOnlyRedirects)
    try:
        with opener.open(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
            body = response.read(MAX_BODY_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise FetchNotFound(url) from None
        raise
    if len(body) > MAX_BODY_BYTES:
        raise ValueError(f"{url}: body exceeds {MAX_BODY_BYTES} bytes")
    return body


def _repositories(machines: Sequence[str]) -> list[str]:
    repos = [feed_layout.SDK_ALL_REPO]
    for machine in machines:
        target = f"{feed_layout.TARGET_DIR}/{machine}"
        repos += [f"{feed_layout.SDK_DIR}/{machine}", target, f"{target}{feed_layout.EXT_SUFFIX}"]
    return repos


def _decode_primary(raw: bytes, href: str) -> bytes:
    stream = _decompressor(io.BytesIO(raw), href)
    try:
        xml = stream.read(MAX_BODY_BYTES + 1)
    finally:
        stream.close()
    if len(xml) > MAX_BODY_BYTES:
        raise ValueError(f"{href}: decompressed listing exceeds {MAX_BODY_BYTES} bytes")
    return xml


def fetch_public(
    base_url: str,
    release: str,
    channel: str,
    machines: Sequence[str],
    *,
    fetch: Callable[[str], bytes] = default_fetch,
) -> list[PrimaryEntry]:
    """Read the public primaries of a channel; a repository answering 404 is skipped.

    Any other failure raises ``ShadowSkipped``, never a partial list, and so does
    a channel in which every repository answered 404: a mistyped release, channel
    or machine looks exactly like an empty public feed, and comparing against it
    would report nothing hidden.
    """
    entries: list[PrimaryEntry] = []
    root = base_url.rstrip("/")
    answered = 0
    for repo in _repositories(machines):
        repo_url = f"{root}/{release}/{channel}/{repo}"
        try:
            try:
                repomd = fetch(f"{repo_url}/{feed_layout.REPODATA_DIR}/{feed_layout.REPOMD}")
            except FetchNotFound:
                continue
            answered += 1
            meta = parse_repomd(repomd).primary
            name = confine_metadata_href(meta.href)
            raw = fetch(f"{repo_url}/{feed_layout.REPODATA_DIR}/{name}")
            entries.extend(parse_primary(_decode_primary(raw, meta.href)))
        except ShadowSkipped, KeyboardInterrupt:
            raise
        except FetchNotFound:
            raise ShadowSkipped(f"{repo_url}: primary listing answered 404") from None
        except (MetadataError, UnsafePathError, ComposeError) as exc:
            raise ShadowSkipped(f"{repo_url}: unreadable metadata: {exc}") from None
        except Exception as exc:  # noqa: BLE001 - network, codec and ssl errors are not one family; all mean skip
            raise ShadowSkipped(f"{repo_url}: {type(exc).__name__}: {exc}") from None
    if not answered:
        raise ShadowSkipped(
            f"{root}/{release}/{channel}: no repository answered; check --against, --release, --channel and --target"
        )
    return entries
