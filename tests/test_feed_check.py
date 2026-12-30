"""``feed_check.check_project``: what a composed project asks for against what a channel lists."""

from __future__ import annotations

import copy
import dataclasses
from html import escape
from typing import TYPE_CHECKING

import pytest

from bakar.feed import check as feed_check
from bakar.feed.check import Missing, ProjectCheckError, check_project

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

pytestmark = pytest.mark.unit

_COMMON = "http://linux.duke.edu/metadata/common"
_RPM = "http://linux.duke.edu/metadata/rpm"
_REPO = "http://linux.duke.edu/metadata/repo"


def _package(name: str, provides: Sequence[str] = (), files: Sequence[str] = ()) -> str:
    entries = "".join(f'<rpm:entry name="{escape(p)}"/>' for p in provides)
    listed = "".join(f"<file>{escape(f)}</file>" for f in files)
    return (
        f'<package type="rpm"><name>{name}</name><format><rpm:provides>{entries}</rpm:provides>'
        f'<rpm:requires><rpm:entry name="only-required"/></rpm:requires>{listed}</format></package>'
    )


def _repo(channel: Path, repo: str, *packages: str, body: str | None = None) -> Path:
    repodata = channel / repo / "repodata"
    repodata.mkdir(parents=True)
    xml = body or f'<metadata xmlns="{_COMMON}" xmlns:rpm="{_RPM}">{"".join(packages)}</metadata>'
    (repodata / "primary.xml").write_text(xml, encoding="utf-8")
    (repodata / "repomd.xml").write_text(
        f'<repomd xmlns="{_REPO}"><revision>1</revision><data type="primary">'
        f'<checksum type="sha256">{"0" * 64}</checksum><location href="repodata/primary.xml"/>'
        f"<size>{len(xml)}</size><open-size>{len(xml)}</open-size></data></repomd>",
        encoding="utf-8",
    )
    return repodata


def _config(
    *,
    runtime: Sequence[str] = (),
    extension: Sequence[str] = (),
    sdk: Sequence[str] | None = None,
    supported: Sequence[str] = ("m", "other"),
) -> dict[str, object]:
    return {
        "distro": {"release": "2026", "channel": "c"},
        "default_target": "m",
        "supported_targets": list(supported),
        "detail": {
            "runtimes": [{"name": "rt", "packages": list(runtime)}],
            "extensions": [{"name": "e", "packages": list(extension)}],
            "sdk": None if sdk is None else {"image": "i", "packages": list(sdk)},
        },
    }


def test_missing_packages_name_who_wants_them(tmp_path: Path) -> None:
    _repo(tmp_path, "target/m", _package("a"))
    config = _config(runtime=["a", "x"], extension=["a", "y"], sdk=["z"])
    report = check_project(config, {}, tmp_path, "m")
    assert report.missing == (Missing("x", "runtime rt"), Missing("y", "extension e"), Missing("z", "sdk"))
    assert report.checked == 5
    assert report.unchecked == ()
    with pytest.raises(dataclasses.FrozenInstanceError):
        report.checked = 0  # ty: ignore[invalid-assignment]


def test_provides_and_files_satisfy_a_request_but_requires_do_not(tmp_path: Path) -> None:
    _repo(tmp_path, "target/m", _package("a", provides=["virtual-a", "perl(A)"], files=["/usr/bin/a"]))
    config = _config(extension=["virtual-a", "perl(A)", "/usr/bin/a", "only-required"])
    report = check_project(config, {}, tmp_path, "m")
    assert [m.package for m in report.missing] == ["only-required"]
    assert report.unchecked == ()


def test_sdk_packages_come_from_three_repositories_and_others_from_one(tmp_path: Path) -> None:
    _repo(tmp_path, "target/m", _package("t"))
    _repo(tmp_path, "sdk/m", _package("s"))
    _repo(tmp_path, "sdk/all", _package("n"))
    _repo(tmp_path, "sdk/other", _package("o"))
    config = _config(extension=["s", "n"], sdk=["t", "s", "n", "o"])
    report = check_project(config, {}, tmp_path, "m")
    assert [(m.package, m.wanted_by) for m in report.missing] == [
        ("s", "extension e"),
        ("n", "extension e"),
        ("o", "sdk"),
    ]


@pytest.mark.parametrize("name", ["x", "/usr/bin/x"])
def test_a_hit_only_in_the_ext_repository_is_missing_with_a_note(tmp_path: Path, name: str) -> None:
    _repo(tmp_path, "target/m", _package("a"))
    _repo(tmp_path, "target/m-ext", _package("a"), _package("x", files=["/usr/bin/x"]))
    report = check_project(_config(runtime=["a", name], sdk=[name]), {}, tmp_path, "m")
    assert [(m.package, m.wanted_by) for m in report.missing] == [(name, "runtime rt"), (name, "sdk")]
    assert all("target/m-ext" in m.note for m in report.missing)
    assert report.unchecked == ()


@pytest.mark.parametrize("how", ["compile", "extensions"])
def test_a_package_the_project_builds_is_skipped(tmp_path: Path, how: str) -> None:
    _repo(tmp_path, "target/m", _package("a"))
    own = {"packages": {"own": {how: "section"}, "versioned": {"version": "1"}, "plain": "*"}}
    document = {"runtimes": {"rt": own}, "extensions": {"e": own}, "sdk": own}
    asked = ["own", "versioned", "plain"]
    report = check_project(_config(runtime=asked, extension=asked, sdk=asked), document, tmp_path, "m")
    assert {m.package for m in report.missing} == {"versioned", "plain"}
    assert report.checked == 6


def test_the_same_name_in_another_section_is_still_checked(tmp_path: Path) -> None:
    _repo(tmp_path, "target/m", _package("a"))
    document = {"extensions": {"e": {"packages": {"own": {"compile": "own"}}}}}
    report = check_project(_config(runtime=["own"], extension=["own"]), document, tmp_path, "m")
    assert report.missing == (Missing("own", "runtime rt"),)


def test_names_that_cannot_be_judged_are_not_checked(tmp_path: Path) -> None:
    _repo(tmp_path, "target/m", _package("a"))
    names = ["{{ env.X }}", "a*", "b?", "c[12]", "/usr/bin/nowhere"]
    report = check_project(_config(extension=names), {}, tmp_path, "m")
    assert report.missing == ()
    assert report.checked == 0
    assert report.unchecked == tuple(f"{name} (extension e)" for name in names)


def test_blocks_for_the_selected_machine_and_a_kernel_are_named(tmp_path: Path) -> None:
    _repo(tmp_path, "target/m", _package("a"))
    packages = {"packages": {"p": "*"}}
    document = {
        "runtimes": {"rt": {"kernel-6.8": packages, "kernel": packages}},
        "extensions": {
            "e": {
                "target-m": {**packages, "kernel-6.12": packages, "target-other": packages},
                "m": {"summary": "no packages", "kernel-6.8": packages},
            }
        },
        "sdk": {"m": packages},
    }
    report = check_project(_config(), document, tmp_path, "m")
    assert report.missing == ()
    assert report.unchecked == (
        "runtimes.rt.kernel-6.8",
        "extensions.e.target-m",
        "extensions.e.target-m.kernel-6.12",
        "extensions.e.m.kernel-6.8",
        "sdk.m",
    )


def test_blocks_for_other_machines_are_ignored(tmp_path: Path) -> None:
    _repo(tmp_path, "target/m", _package("a"))
    block = {"packages": {"p": "*"}, "target-m": {"packages": {"p": "*"}}}
    document = {"extensions": {"e": {"target-other": block, "other": block, "kernel-box": block, "overlay": block}}}
    config = _config(supported=["m", "other", "kernel-box"])
    assert check_project(config, document, tmp_path, "m").unchecked == ()


def test_kernel_named_packages_are_not_blocks(tmp_path: Path) -> None:
    _repo(tmp_path, "target/m", _package("a"))
    packages = {"kernel-module-x": {"packages": {"p": "*"}}, "target-m": {"packages": {"p": "*"}}}
    section = {"packages": packages, "target-m": {"packages": packages}}
    document = {"runtimes": {"rt": {"packages": packages}}, "extensions": {"e": section}}
    report = check_project(_config(extension=["kernel-module-x"]), document, tmp_path, "m")
    assert report.unchecked == ("extensions.e.target-m",)
    assert [m.package for m in report.missing] == ["kernel-module-x"]


def test_another_machine_than_the_default_is_said(tmp_path: Path) -> None:
    _repo(tmp_path, "target/other", _package("a"))
    report = check_project(_config(runtime=["a"]), {}, tmp_path, "other")
    assert report.missing == ()
    (entry,) = report.unchecked
    assert "default machine m" in entry
    assert "other" in entry


def test_a_document_with_empty_sections_is_accepted(tmp_path: Path) -> None:
    _repo(tmp_path, "target/m", _package("a"))
    document = {"runtimes": None, "extensions": {"e": None}, "sdk": {"packages": None}}
    report = check_project(_config(extension=["a"], sdk=["a"]), document, tmp_path, "m")
    assert (report.checked, report.missing, report.unchecked) == (2, (), ())


@pytest.mark.parametrize("part", ["detail", "runtimes", "extensions", "sdk"])
def test_a_missing_part_of_the_configuration_is_named(tmp_path: Path, part: str) -> None:
    _repo(tmp_path, "target/m", _package("a"))
    config = copy.deepcopy(_config())
    detail = config["detail"]
    assert isinstance(detail, dict)
    if part == "detail":
        del config["detail"]
    else:
        del detail[part]
    with pytest.raises(ProjectCheckError, match=part):
        check_project(config, {}, tmp_path, "m")


def test_no_index_for_the_machine_is_an_error(tmp_path: Path) -> None:
    _repo(tmp_path, "sdk/all", _package("a"))
    with pytest.raises(ProjectCheckError, match="target/m"):
        check_project(_config(), {}, tmp_path, "m")


@pytest.mark.parametrize("repo", ["target/m", "sdk/all", "target/m-ext"])
@pytest.mark.parametrize("body", ["<metadata\n\n<broken", "<other/>"])
def test_an_unreadable_list_is_a_one_line_error(tmp_path: Path, repo: str, body: str) -> None:
    if repo != "target/m":
        _repo(tmp_path, "target/m", _package("a"))
    _repo(tmp_path, repo, body=body)
    with pytest.raises(ProjectCheckError, match=repo) as caught:
        check_project(_config(sdk=["a"]), {}, tmp_path, "m")
    assert "\n" not in str(caught.value)


def test_a_missing_primary_file_is_an_error(tmp_path: Path) -> None:
    (_repo(tmp_path, "target/m", _package("a")) / "primary.xml").unlink()
    with pytest.raises(ProjectCheckError, match="target/m"):
        check_project(_config(), {}, tmp_path, "m")


def test_each_repository_is_read_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for repo in ("target/m", "target/m-ext", "sdk/m", "sdk/all"):
        _repo(tmp_path, repo, _package("a"))
    read: list[str] = []
    real = feed_check.primary_xml

    def counting(repo_dir: Path, repo: str) -> bytes:
        read.append(repo)
        return real(repo_dir, repo)

    monkeypatch.setattr(feed_check, "primary_xml", counting)
    check_project(_config(runtime=["a", "x"], extension=["a", "x"], sdk=["a", "x"]), {}, tmp_path, "m")
    assert sorted(read) == ["sdk/all", "sdk/m", "target/m", "target/m-ext"]


@pytest.mark.parametrize("how", ["compile", "extensions"])
def test_a_built_package_in_a_template_named_section_is_skipped(tmp_path: Path, how: str) -> None:
    _repo(tmp_path, "target/m", _package("a"))
    own = {"packages": {"own": {how: "section"}, "plain": "*"}}
    document = {"runtimes": {"{{ avocado.target }}": own}, "extensions": {"bsp.{{avocado.target}}-{{ env.X }}": own}}
    config = _config()
    config["detail"] = {
        "runtimes": [{"name": "m", "packages": ["own", "plain"]}],
        "extensions": [{"name": "bsp.m-x", "packages": ["own", "plain"]}],
        "sdk": None,
    }
    report = check_project(config, document, tmp_path, "m")
    assert report.missing == (Missing("plain", "runtime m"), Missing("plain", "extension bsp.m-x"))


def test_a_template_name_hides_nothing_in_a_section_it_does_not_name(tmp_path: Path) -> None:
    _repo(tmp_path, "target/m", _package("a"))
    own = {"packages": {"own": {"compile": "own"}}}
    names = ["bsp.m", "bsp.", "bspxm", "my-bsp.m", "bsp.declared"]
    document = {"extensions": {"bsp.{{ avocado.target }}": own, "bsp.declared": {"packages": {"own": "*"}}}}
    config = _config()
    config["detail"] = {
        "runtimes": [],
        "extensions": [{"name": name, "packages": ["own"]} for name in names],
        "sdk": None,
    }
    report = check_project(config, document, tmp_path, "m")
    assert [m.wanted_by for m in report.missing] == [f"extension {name}" for name in names[1:]]


_NAMES_OWN: dict[str, object] = {"extensions": {"user": {"packages": {"tool": {"compile": "own"}}}}}


def _image_document(kind: str, packages: object) -> dict[str, object]:
    section: dict[str, object] = {"packages": packages}
    documents: dict[str, dict[str, object]] = {
        "rootfs": {"rootfs": section},
        "initramfs": {"initramfs": section},
        "rootfs prod": {"rootfs": {"prod": section}},
        "initramfs prod": {"initramfs": {"prod": section}},
        "sdk compile own": {"sdk": {"compile": {"own": section}}, **_NAMES_OWN},
        "extension e sdk": {"extensions": {"e": {"sdk": section}}},
    }
    return documents[kind]


@pytest.mark.parametrize(
    ("kind", "found"),
    [
        ("rootfs", {"t", "x"}),
        ("initramfs", {"t", "x"}),
        ("rootfs prod", {"t", "x"}),
        ("initramfs prod", {"t", "x"}),
        ("sdk compile own", {"t"}),
        ("extension e sdk", {"t", "s", "n"}),
    ],
)
def test_requests_that_avocado_leaves_out_are_looked_up_where_it_installs_from(
    tmp_path: Path, kind: str, found: set[str]
) -> None:
    for repo, name in (("target/m", "t"), ("target/m-ext", "x"), ("sdk/m", "s"), ("sdk/all", "n")):
        _repo(tmp_path, repo, _package(name))
    asked = {"t": "*", "x": "*", "s": "*", "n": "*", "own": {"compile": "own"}, "g*": "*", "{{ env.X }}": "*"}
    report = check_project(_config(), _image_document(kind, asked), tmp_path, "m")
    assert {m.package for m in report.missing} == {"t", "x", "s", "n"} - found
    assert {m.wanted_by for m in report.missing} == {kind}
    assert {m.package for m in report.missing if m.note} == {"x"} - found
    assert report.checked == 4
    assert report.unchecked == (f"g* ({kind})", f"{{{{ env.X }}}} ({kind})")


def test_the_dependencies_spelling_is_read_where_avocado_accepts_it(tmp_path: Path) -> None:
    _repo(tmp_path, "target/m", _package("a"))
    document = {
        "rootfs": {"dependencies": {"r": "*"}, "target-m": {"dependencies": {"p": "*"}}},
        "sdk": {"compile": {"own": {"dependencies": {"c": "*"}}}},
        **_NAMES_OWN,
    }
    report = check_project(_config(), document, tmp_path, "m")
    assert report.missing == (Missing("c", "sdk compile own"), Missing("r", "rootfs"))
    assert report.unchecked == ("rootfs.target-m",)


def test_blocks_of_the_sections_that_avocado_leaves_out_are_named(tmp_path: Path) -> None:
    _repo(tmp_path, "target/m", _package("a"))
    block = {"packages": {"p": "*"}}
    document = {
        "rootfs": {"filesystem": "erofs", "target-m": block, "target-other": block},
        "initramfs": {"default": {"target-m": block}, "target-m": block, "target-other": block, "other": block},
        "sdk": {"compile": {"kernel-own": {"target-m": block}}},
        "extensions": {
            "e": {"target-m": {"sdk": block}, "target-other": {"sdk": block}, "sdk": {"m": block}},
            "user": {"packages": {"own": {"compile": "kernel-own"}}},
        },
    }
    report = check_project(_config(), document, tmp_path, "m")
    assert report.missing == ()
    assert set(report.unchecked) == {
        "rootfs.target-m",
        "initramfs.target-m",
        "initramfs.default.target-m",
        "sdk.compile.kernel-own.target-m",
        "extensions.e.target-m",
        "extensions.e.sdk.m",
    }
    assert len(report.unchecked) == 6
