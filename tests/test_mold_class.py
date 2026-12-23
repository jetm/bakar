"""Static invariants of mold.bbclass, and a run of the linker timing wrapper it stages.

The class runs inside bitbake, so its tests read its text. They pin the parts
where a plausible edit silently disables a fix. The wrapper is plain POSIX sh,
so its tests execute a copy of it against a stub linker.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

import bakar

_LAYER = Path(bakar.__file__).parent / "overlays/meta-bakar-mold"
_CLASS = _LAYER / "classes/mold.bbclass"
_WRAPPER = _LAYER / "files/ld-timing-wrapper.sh"


@pytest.mark.unit
def test_gcs_report_flag_is_stripped_for_mold() -> None:
    """mold has no -z gcs*; meson's --fatal-warnings turns its warning into a failed link probe."""
    text = _CLASS.read_text()
    default = re.search(r'^MOLD_UNSUPPORTED_LDFLAGS \?= "(.*)"$', text, re.MULTILINE)
    assert default, "MOLD_UNSUPPORTED_LDFLAGS default not found"
    assert "-Wl,-z,gcs-report-dynamic=none" in default.group(1).split()


@pytest.mark.unit
def test_ldflags_remove_uses_setvar_not_appendvar() -> None:
    """appendVar on a ':remove' name is a silent no-op in bitbake's datastore, so the flag would stay."""
    text = _CLASS.read_text()
    assert re.search(r"d\.setVar\('LDFLAGS:remove'", text)
    assert not re.search(r"d\.appendVar\('LDFLAGS:remove'", text)


@pytest.mark.unit
def test_marking_check_defaults_to_a_warning() -> None:
    """A loss of BTI/PAC marking must be visible by default but must not break existing builds."""
    text = _CLASS.read_text()
    assert re.search(r'^MOLD_MARKING_CHECK \?\?= "warn"$', text, re.MULTILINE)


@pytest.mark.unit
def test_marking_check_is_hooked_into_aarch64_images_only() -> None:
    """Per-recipe QA is an sstate task, so a cached recipe never reports; the scan belongs on the image."""
    text = _CLASS.read_text()
    hook = re.search(r"python \(\) \{\n(    if not bb\.data\.inherits_class\('image', d\):.*?)\n\}", text, re.DOTALL)
    assert hook, "image hook not found"
    body = hook.group(1)
    assert "TARGET_ARCH') != 'aarch64'" in body
    assert "ROOTFS_POSTPROCESS_COMMAND" in body
    assert "mold_report_marking" in body
    assert re.search(r"^python mold_report_marking \(\) \{$", text, re.MULTILINE)


@pytest.mark.unit
def test_marking_check_finds_its_helper_next_to_the_classes_directory() -> None:
    """The class adds <classes>/../lib to sys.path itself, so the helper has to live exactly there."""
    text = _CLASS.read_text()
    assert "os.path.join(d.getVar('MOLD_CLASSDIR') or '', '..', 'lib')" in text
    assert "addpylib" not in text
    assert (_CLASS.parent.parent / "lib/bakar_mold/__init__.py").is_file()
    assert (_CLASS.parent.parent / "lib/bakar_mold/aarch64_marking.py").is_file()


def _debt_markers(text: str) -> list[str]:
    """Return each ``devtool-debt:`` comment block in the class, joined into one string."""
    blocks: list[str] = []
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not line.startswith("# devtool-debt:"):
            continue
        block = [line.removeprefix("# ")]
        for follow in lines[index + 1 :]:
            if not follow.startswith("# "):
                break
            block.append(follow.removeprefix("# "))
        blocks.append(" ".join(block))
    return blocks


@pytest.mark.unit
def test_debt_markers_name_a_ceiling_and_an_upgrade_trigger() -> None:
    """A marker without a trigger never gets replaced, and one without a ceiling cannot be judged."""
    markers = _debt_markers(_CLASS.read_text())
    assert len(markers) == 2, "expected one marker for the flag strip and one for the marking check"
    for marker in markers:
        assert "Ceiling:" in marker, marker[:60]
        assert "Upgrade trigger:" in marker, marker[:60]
        assert "rui314/mold#1725" in marker, marker[:60]


@pytest.mark.unit
def test_marking_comment_points_at_the_commit_that_reverted_the_support() -> None:
    """The next reader should find why mold lacks the marking without redoing the research."""
    assert "6c0d688966" in _CLASS.read_text()


@dataclass
class _Link:
    """A staged wrapper, a stub real linker and a recipe workdir, all below ``root``."""

    root: Path
    wrapper: Path
    stub_dir: Path
    tools: Path
    workdir: Path

    def run(
        self, *args: str, code: int = 0, log: Path | None = None, path: list[Path] | None = None
    ) -> tuple[int, str]:
        """Link through the wrapper and return its exit code and stderr."""
        dirs = path if path is not None else [self.wrapper.parent, self.stub_dir]
        env = {
            "PATH": os.pathsep.join(str(d) for d in [*dirs, self.tools]),
            "PWD": str(self.workdir),
            "HOME": str(self.root),
            "TMPDIR": str(self.root),
            "STUB_ARGS": str(self.root / "stub-args"),
            "STUB_EXIT": str(code),
        }
        if log is not None:
            env["BAKAR_MOLD_LINKLOG"] = str(log)
        err = self.root / "stderr"
        with err.open("wb") as stderr:
            child = subprocess.Popen(
                [str(self.wrapper), *args],
                cwd=self.workdir,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=stderr,
                start_new_session=True,
            )
            try:
                rc = child.wait(timeout=10)
            finally:
                # A recursing wrapper forks a chain, so the whole session has to go.
                if child.poll() is None and os.getpgid(child.pid) == child.pid:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait()
        return rc, err.read_text()

    def linked_args(self) -> list[str]:
        """Return the arguments of every stub invocation, NUL-separated on disk."""
        return (self.root / "stub-args").read_text().split("\0")[:-1]


@pytest.fixture
def link(tmp_path: Path) -> _Link:
    wrapper = tmp_path / "wrap/ld.mold"
    wrapper.parent.mkdir()
    shutil.copyfile(_WRAPPER, wrapper)
    wrapper.chmod(0o755)

    stub = tmp_path / "real/ld.mold"
    stub.parent.mkdir()
    stub.write_text('#!/bin/sh\nprintf \'%s\\0\' "$@" >>"$STUB_ARGS"\nexit "$STUB_EXIT"\n')
    stub.chmod(0o755)

    # PATH holds only these, so a linker installed on the host can never be picked up.
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("date", "grep", "nproc", "sed"):
        found = shutil.which(name)
        assert found, f"{name} not found"
        (tools / name).symlink_to(found)

    workdir = tmp_path / "work/cortexa53-poky-linux/busybox/1.0"
    workdir.mkdir(parents=True)
    return _Link(tmp_path, wrapper, stub.parent, tools, workdir)


@pytest.mark.unit
@pytest.mark.parametrize("logged", [False, True], ids=["unlogged", "logged"])
@pytest.mark.parametrize("code", [0, 3])
def test_wrapper_passes_arguments_and_exit_code_through(link: _Link, logged: bool, code: int) -> None:
    args = ["-o", "a b.so", "", 'q"uote', "back\\slash", "$HOME", "*"]
    rc, _ = link.run(*args, code=code, log=link.root / "links.jsonl" if logged else None)
    assert rc == code
    assert link.linked_args() == args


@pytest.mark.unit
def test_wrapper_writes_no_log_when_the_variable_is_unset(link: _Link) -> None:
    before = set(link.root.rglob("*"))
    link.run("-o", "out.so")
    assert set(link.root.rglob("*")) - before == {link.root / "stub-args", link.root / "stderr"}


@pytest.mark.unit
def test_wrapper_logs_one_json_record_per_link(link: _Link) -> None:
    log = link.root / "links.jsonl"
    output = 'lib/a"quo\\te.so'
    link.run("-o", output, "--thread-count=4", log=log)
    link.run(f"-o{output}", "--thread-count", "4", code=1, log=log)

    records = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(records) == 2
    for record in records:
        assert set(record) == {"linker", "recipe", "output", "wall_ms", "nproc", "loadavg", "threads"}
        assert record["linker"] == "ld.mold"
        assert record["output"] == output
        assert record["threads"] == 4
        assert record["recipe"] == "busybox"


@pytest.mark.unit
def test_wrapper_stays_silent_and_keeps_the_exit_code_when_the_log_is_unwritable(link: _Link) -> None:
    # A directory cannot be appended to, even by root.
    log = link.root / "not-a-file"
    log.mkdir()
    for code in (0, 3):
        rc, stderr = link.run("-o", "out.so", code=code, log=log)
        assert rc == code
        assert stderr == ""


@pytest.mark.unit
def test_wrapper_exits_127_without_a_real_linker(link: _Link) -> None:
    rc, stderr = link.run("-o", "out.so", path=[link.wrapper.parent])
    assert rc == 127
    assert "cannot locate real 'ld.mold'" in stderr


@pytest.mark.unit
@pytest.mark.parametrize("logged", [False, True], ids=["unlogged", "logged"])
def test_wrapper_first_on_path_does_not_recurse(link: _Link, logged: bool) -> None:
    # The trailing slash spells the wrapper's directory differently from $0.
    own = Path(f"{link.wrapper.parent}/")
    log = link.root / "links.jsonl" if logged else None
    rc, _ = link.run("-o", "out.so", code=5, log=log, path=[own, link.wrapper.parent, link.stub_dir])
    assert rc == 5
    assert link.linked_args() == ["-o", "out.so"]
    if log is not None:
        assert len(log.read_text().splitlines()) == 1
