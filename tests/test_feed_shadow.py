"""``feed_shadow``: rpm version comparison and the shadow report (fake fetch only)."""

from __future__ import annotations

import gzip
from typing import NamedTuple

import pytest

from bakar.feed_shadow import (
    FetchNotFound,
    ShadowSkipped,
    default_fetch,
    evr_compare,
    fetch_public,
    rpm_vercmp,
    shadow_report,
)

pytestmark = pytest.mark.unit

BASE = "https://feed.example/"


class Pkg(NamedTuple):
    name: str
    epoch: str = "0"
    version: str = "1.0"
    release: str = "r0"


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("1.9", "1.10", -1),
        ("1.10", "1.9", 1),
        ("r0.3", "r0.21", -1),
        ("r0.21", "r0.3", 1),
        ("1.0", "1.0", 0),
        ("1.0~rc1", "1.0", -1),
        ("1.0", "1.0~rc1", 1),
        ("1.0~rc1", "1.0~rc2", -1),
        ("1.0^git1", "1.0", 1),
        ("1.0^git1", "1.0.1", -1),
        ("1.0", "1.0.1", -1),
        ("1.0a", "1.0", 1),
        ("1.0", "1.a", 1),
        ("010", "10", 0),
        ("1_0", "1.0", 0),
    ],
)
def test_rpm_vercmp(a: str, b: str, expected: int) -> None:
    assert rpm_vercmp(a, b) == expected


def test_evr_compare_epoch_wins() -> None:
    assert evr_compare(("1", "0.1", "r0"), ("0", "9.9", "r9")) == 1
    assert evr_compare(("", "1.0", "r0"), ("0", "1.0", "r0")) == 0
    assert evr_compare(("0", "1.0", "r1"), ("0", "1.0", "r2")) == -1


def test_hidden_package_is_listed() -> None:
    report = shadow_report([Pkg("a", version="1.0"), Pkg("b", version="2.0")], [Pkg("a", version="1.1")])
    assert report.hidden == (("a", "1.0-r0", "1.1-r0"),)
    assert report.local_only == ("b",)
    assert report.counts == {"overlay": 2, "public": 1, "hidden": 1, "local_only": 1}


def test_newer_or_equal_overlay_is_not_hidden() -> None:
    report = shadow_report(
        [Pkg("new", version="2.0"), Pkg("same"), Pkg("multi", version="1.9"), Pkg("multi", version="1.10")],
        [Pkg("new", version="1.0"), Pkg("same"), Pkg("multi", version="1.10")],
    )
    assert report.hidden == ()
    assert report.local_only == ()


def test_epoch_is_shown_in_hidden_evr() -> None:
    report = shadow_report([Pkg("a")], [Pkg("a", epoch="1", version="0.5")])
    assert report.hidden == (("a", "1.0-r0", "1:0.5-r0"),)


def _repomd(primary: str) -> bytes:
    return (
        '<repomd xmlns="http://linux.duke.edu/metadata/repo"><revision>1</revision>'
        f'<data type="primary"><checksum type="sha256">abc</checksum><location href="repodata/{primary}"/>'
        "</data></repomd>"
    ).encode()


def _primary(*pkgs: Pkg) -> bytes:
    body = "".join(
        f"<package type='rpm'><name>{p.name}</name><arch>noarch</arch>"
        f"<version epoch='{p.epoch}' ver='{p.version}' rel='{p.release}'/>"
        "<checksum type='sha256'>x</checksum><location href='p.rpm'/></package>"
        for p in pkgs
    )
    return f'<metadata xmlns="http://linux.duke.edu/metadata/common" packages="{len(pkgs)}">{body}</metadata>'.encode()


class FakeFeed:
    def __init__(self, repos: dict[str, bytes | Exception], *, primary_name: str = "p-primary.xml.gz") -> None:
        self.repos = repos
        self.primary_name = primary_name
        self.urls: list[str] = []

    def __call__(self, url: str) -> bytes:
        self.urls.append(url)
        prefix = f"{BASE}2026/edge/"
        rest = url.removeprefix(prefix)
        repo, _, tail = rest.partition("/repodata/")
        if repo not in self.repos:
            raise FetchNotFound(url)
        value = self.repos[repo]
        if isinstance(value, Exception):
            raise value
        if tail == "repomd.xml":
            return _repomd(self.primary_name)
        assert tail == self.primary_name
        return gzip.compress(value)


def test_fetch_public_reads_the_four_repositories_and_decodes_gzip() -> None:
    fake = FakeFeed(
        {
            "sdk/all": _primary(Pkg("a")),
            "sdk/m1": _primary(Pkg("b")),
            "target/m1": _primary(Pkg("c", version="2.0")),
            "target/m1-ext": _primary(Pkg("d")),
        }
    )
    entries = fetch_public(BASE, "2026", "edge", ["m1"], fetch=fake)
    assert sorted(e.name for e in entries) == ["a", "b", "c", "d"]
    assert next(e for e in entries if e.name == "c").version == "2.0"
    assert all(url.startswith(f"{BASE}2026/edge/") for url in fake.urls)
    assert not any(url.endswith(".rpm") for url in fake.urls)


def test_missing_repository_is_tolerated() -> None:
    fake = FakeFeed({"sdk/all": _primary(Pkg("a"))})
    entries = fetch_public(BASE, "2026", "edge", ["m1"], fetch=fake)
    assert [e.name for e in entries] == ["a"]


def test_a_channel_where_every_repository_is_missing_skips() -> None:
    # A mistyped release, channel or machine looks like an empty public feed; reporting
    # nothing hidden against it would be a false all-clear.
    with pytest.raises(ShadowSkipped, match=r"2026/edge: no repository answered"):
        fetch_public(BASE, "2026", "edge", ["m1"], fetch=FakeFeed({}))


def test_other_failures_skip_without_a_partial_report() -> None:
    fake = FakeFeed({"sdk/all": _primary(Pkg("a")), "sdk/m1": OSError("connection reset")})
    with pytest.raises(ShadowSkipped, match="sdk/m1"):
        fetch_public(BASE, "2026", "edge", ["m1"], fetch=fake)


def test_unreadable_metadata_skips() -> None:
    def fetch(url: str) -> bytes:
        return b"not xml"

    with pytest.raises(ShadowSkipped):
        fetch_public(BASE, "2026", "edge", [], fetch=fetch)


def test_primary_404_after_repomd_skips() -> None:
    def fetch(url: str) -> bytes:
        if url.endswith("repomd.xml"):
            return _repomd("p-primary.xml.gz")
        raise FetchNotFound(url)

    with pytest.raises(ShadowSkipped, match="404"):
        fetch_public(BASE, "2026", "edge", [], fetch=fetch)


def test_default_fetch_refuses_non_https() -> None:
    with pytest.raises(ValueError, match="non-https"):
        default_fetch("http://feed.example/x")
    with pytest.raises(ValueError, match="non-https"):
        default_fetch("file:///etc/passwd")
