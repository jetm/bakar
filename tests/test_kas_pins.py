"""Tests for bakar.steps.kas_pins: the release probe's kas dump."""

from __future__ import annotations

import dataclasses
import os
import shutil
import subprocess
import threading
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
import yaml

from bakar import bsp_detect, gitutil, kas_wrapper
from bakar.bsp_model import get_model
from bakar.config import BSPSpec, ResolveRequest
from bakar.config_resolve import resolve
from bakar.diagnostics import Severity, Status, check_kas_yaml_syntax, run_all
from bakar.release_workspace import ReleaseRoutingError
from bakar.steps import kas_pins

if TYPE_CHECKING:
    from bakar.vendor_config import ManifestFamily


@pytest.fixture(autouse=True)
def _no_git_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    # A patched subprocess.run would otherwise also answer the failure path's git lookup.
    monkeypatch.setattr(kas_pins, "git_stdout", lambda *_args, **_kwargs: None)


def _layout(tmp_path: Path) -> tuple[Path, Path]:
    checkout = tmp_path / "ws" / "meta-avocado"
    kas_yaml = checkout / "kas" / "machine" / "m.yml"
    kas_yaml.parent.mkdir(parents=True)
    kas_yaml.write_text("header:\n  version: 16\n")
    return checkout, kas_yaml


class _Recorder:
    def __init__(self, *, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.calls: list[dict] = []

    def __call__(self, argv, **kwargs):
        cwd = Path(kwargs["cwd"])
        work = Path(kwargs["env"]["KAS_WORK_DIR"])
        self.calls.append(
            {
                "argv": list(argv),
                "cwd": cwd,
                "work": work,
                "work_empty": work.is_dir() and not any(work.iterdir()),
                "wrapper": Path(argv[-1]).read_text(),
            }
        )
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)


def test_argv_carries_three_skips_and_isolated_work_dir(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    merged = {"repos": {"openembedded-core": {"branch": "wrynose-avocado"}}}
    rec = _Recorder(stdout=yaml.safe_dump(merged))
    with patch.object(kas_pins.subprocess, "run", rec):
        assert kas_pins.read_merged_config(kas_yaml, checkout=checkout) == merged

    (call,) = rec.calls
    argv = call["argv"]
    assert argv[:2] == ["kas", "dump"]
    for step in ("repos_checkout", "finish_setup_repos", "repos_apply_patches"):
        idx = argv.index(step)
        assert argv[idx - 1] == "--skip"
    work = call["work"]
    assert work.resolve() not in {checkout.resolve(), checkout.resolve().parent}
    assert call["work_empty"]
    assert call["cwd"] != work
    assert call["cwd"] == Path(argv[-1]).parent
    wrapper = yaml.safe_load(call["wrapper"])
    assert wrapper["repos"]["meta-avocado"]["path"] == str(checkout.resolve())
    assert wrapper["header"]["includes"] == [{"repo": "meta-avocado", "file": "kas/machine/m.yml"}]
    # Both temporary directories are gone after the call.
    assert not work.exists()
    assert not call["cwd"].exists()


def test_probe_release_strips_avocado_suffix(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    rec = _Recorder(stdout=yaml.safe_dump({"repos": {"openembedded-core": {"branch": "scarthgap-avocado"}}}))
    with patch.object(kas_pins.subprocess, "run", rec):
        assert kas_pins.probe_release(kas_yaml, checkout) == "scarthgap"


def test_probe_pins_returns_release_and_repos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repos = {"openembedded-core": {"branch": "scarthgap-avocado"}}
    calls: list[tuple[Path, Path]] = []

    def fake(kas_yaml: Path, checkout: Path) -> dict:
        calls.append((kas_yaml, checkout))
        return {"repos": repos}

    monkeypatch.setattr(kas_pins, "read_merged_config", fake)
    assert kas_pins.probe_pins(tmp_path / "a.yml", tmp_path) == ("scarthgap", repos)
    assert len(calls) == 1


def test_probe_release_delegates_to_probe_pins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kas_pins, "probe_pins", lambda kas_yaml, checkout: ("wrynose", {}))
    assert kas_pins.probe_release(tmp_path / "a.yml", tmp_path) == "wrynose"


def test_missing_include_repos_are_named(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    stderr = (
        "2026-10-15 10:00:00 - INFO     - kas 5.5 started\n"
        "2026-10-15 10:00:00 - ERROR    - Could not fetch all repos needed by includes. "
        "Missing repos: meta-extra, meta-other\n"
    )
    rec = _Recorder(returncode=1, stderr=stderr)
    with patch.object(kas_pins.subprocess, "run", rec), pytest.raises(ReleaseRoutingError) as exc:
        kas_pins.read_merged_config(kas_yaml, checkout=checkout)
    assert "meta-extra, meta-other" in str(exc.value)


def test_other_failure_quotes_error_line(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    rec = _Recorder(
        returncode=1,
        stderr="2026-10-15 - INFO     - kas 5.5 started\n2026-10-15 - ERROR    - Unknown config key: frobnicate\n",
    )
    with patch.object(kas_pins.subprocess, "run", rec), pytest.raises(ReleaseRoutingError) as exc:
        kas_pins.read_merged_config(kas_yaml, checkout=checkout)
    assert "Unknown config key: frobnicate" in str(exc.value)
    assert str(kas_yaml) in str(exc.value)


def test_failure_without_error_marker_quotes_first_line(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    rec = _Recorder(returncode=2, stderr="usage: kas dump [-h]\nkas: error: bad flag\n")
    with patch.object(kas_pins.subprocess, "run", rec), pytest.raises(ReleaseRoutingError) as exc:
        kas_pins.read_merged_config(kas_yaml, checkout=checkout)
    assert "usage: kas dump [-h]" in str(exc.value)


@pytest.mark.parametrize(
    "stderr",
    [
        "2026-10-15 - ERROR    - Cannot fetch https://bob:hunter2@host/r.git\n",
        "fatal: unable to access 'https://bob:hunter2@host/r.git/'\n",
        # A colour sequence glued to the scheme must not hide the password from the mask.
        "2026-10-15 - ERROR    - Cannot fetch \x1b[31mhttps://bob:hunter2@host/r.git\x1b[0m\n",
    ],
    ids=["error-line", "first-line", "colour"],
)
def test_failure_masks_password_in_the_quoted_line(tmp_path: Path, stderr: str) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    rec = _Recorder(returncode=1, stderr=stderr)
    with patch.object(kas_pins.subprocess, "run", rec), pytest.raises(ReleaseRoutingError) as exc:
        kas_pins.read_merged_config(kas_yaml, checkout=checkout)
    message = str(exc.value)
    assert "hunter2" not in message
    assert "https://***@host/r.git" in message
    assert "\x1b" not in message


def test_kas_not_installed_is_a_routing_error(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    with (
        patch.object(kas_pins.subprocess, "run", side_effect=FileNotFoundError("kas")),
        pytest.raises(ReleaseRoutingError, match="kas is not installed"),
    ):
        kas_pins.read_merged_config(kas_yaml, checkout=checkout)


def test_non_mapping_output_is_a_routing_error(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    rec = _Recorder(stdout="- just\n- a list\n")
    with patch.object(kas_pins.subprocess, "run", rec), pytest.raises(ReleaseRoutingError):
        kas_pins.read_merged_config(kas_yaml, checkout=checkout)


def _git(repo: Path, *args: str) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)


@pytest.mark.skipif(shutil.which("kas") is None, reason="kas is not on PATH")
def test_real_kas_probe_release(tmp_path: Path) -> None:
    checkout = tmp_path / "meta-avocado"
    kas_yaml = checkout / "kas" / "machine" / "m.yml"
    kas_yaml.parent.mkdir(parents=True)
    kas_yaml.write_text(
        "header:\n"
        "  version: 16\n"
        "machine: qemux86-64\n"
        "repos:\n"
        "  openembedded-core:\n"
        "    url: https://git.openembedded.org/openembedded-core\n"
        "    commit: 0123456789abcdef0123456789abcdef01234567\n"
        "    branch: wrynose-avocado\n"
        "    layers:\n"
        "      meta:\n"
    )
    _git(checkout, "init", "-q")
    _git(checkout, "add", ".")
    _git(checkout, "commit", "-q", "-m", "init")
    sibling = tmp_path / "openembedded-core"

    assert kas_pins.probe_release(kas_yaml, checkout) == "wrynose"
    # The throwaway work dir kept kas away from the checkout's parent.
    assert not sibling.exists()


# ---------------------------------------------------------------------------
# Include walk: a foreign repository is refused before kas runs
# ---------------------------------------------------------------------------


def _no_kas(*_args, **_kwargs):
    raise AssertionError("kas must not run when an include needs another repository")


def test_foreign_include_found_through_nested_includes_is_refused(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    kas_yaml.write_text("header:\n  version: 16\n  includes:\n    - kas/include/a.yml\n")
    (checkout / "kas" / "include").mkdir()
    (checkout / "kas" / "include" / "a.yml").write_text(
        "header:\n  version: 16\n  includes:\n    - repo: meta-avocado\n      file: kas/include/b.yml\n"
    )
    (checkout / "kas" / "include" / "b.yml").write_text(
        "header:\n  version: 16\n  includes:\n    - repo: meta-extra\n      file: conf.yml\n"
    )
    with patch.object(kas_pins.subprocess, "run", _no_kas), pytest.raises(ReleaseRoutingError) as exc:
        kas_pins.read_merged_config(kas_yaml, checkout=checkout)
    assert "meta-extra" in str(exc.value)
    assert str(kas_yaml) in str(exc.value)


def test_include_cycle_terminates_and_reaches_kas(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    kas_yaml.write_text("header:\n  version: 16\n  includes:\n    - kas/machine/other.yml\n")
    (checkout / "kas" / "machine" / "other.yml").write_text(
        "header:\n  version: 16\n  includes:\n    - kas/machine/m.yml\n"
    )
    rec = _Recorder(stdout=yaml.safe_dump({"repos": {}}))
    with patch.object(kas_pins.subprocess, "run", rec):
        assert kas_pins.read_merged_config(kas_yaml, checkout=checkout) == {"repos": {}}
    assert len(rec.calls) == 1


def test_file_relative_include_is_followed(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    kas_yaml.write_text("header:\n  version: 16\n  includes:\n    - sibling.yml\n")
    (checkout / "kas" / "machine" / "sibling.yml").write_text(
        "header:\n  version: 16\n  includes:\n    - repo: meta-extra\n      file: conf.yml\n"
    )
    with patch.object(kas_pins.subprocess, "run", _no_kas), pytest.raises(ReleaseRoutingError, match="meta-extra"):
        kas_pins.read_merged_config(kas_yaml, checkout=checkout)


def test_foreign_include_with_unreachable_url_is_refused_before_any_fetch(tmp_path: Path) -> None:
    """The include repo's url names a path that does not exist: kas would fail cloning it, so a
    refusal naming the repo proves the walk ran first and nothing was contacted."""
    checkout = tmp_path / "meta-avocado"
    kas_yaml = checkout / "kas" / "machine" / "m.yml"
    kas_yaml.parent.mkdir(parents=True)
    absent = tmp_path / "absent" / "meta-inc.git"
    kas_yaml.write_text(
        "header:\n"
        "  version: 16\n"
        "  includes:\n"
        "    - repo: meta-inc\n"
        "      file: kas/inc.yml\n"
        "repos:\n"
        "  meta-inc:\n"
        f"    url: file://{absent}\n"
        "    commit: 0123456789abcdef0123456789abcdef01234567\n"
    )
    _git(checkout, "init", "-q")
    _git(checkout, "add", ".")
    _git(checkout, "commit", "-q", "-m", "init")

    with pytest.raises(ReleaseRoutingError) as exc:
        kas_pins.read_merged_config(kas_yaml, checkout=checkout)

    assert "meta-inc" in str(exc.value)
    assert "other than its own checkout" in str(exc.value)
    assert not absent.parent.exists()
    assert not (tmp_path / "meta-inc").exists()


# ---------------------------------------------------------------------------
# extra_files: merged after the entry, in order
# ---------------------------------------------------------------------------


def test_extra_files_follow_the_wrapper_in_order(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    bsp = tmp_path / "ws" / "build-m"
    bsp.mkdir()
    first = bsp / "main.yml"
    first.write_text("header:\n  version: 16\nmachine: one\n")
    second = bsp / "sub" / "main.yml"
    second.parent.mkdir()
    second.write_text("header:\n  version: 16\nmachine: two\n")
    seen: list[list[str]] = []

    def run(argv, **kwargs):
        files = argv[-1].split(":")
        seen.append([Path(f).read_text() for f in files])
        assert all(Path(f).parent == Path(kwargs["cwd"]) for f in files)
        return subprocess.CompletedProcess(argv, 0, "repos: {}\n", "")

    with patch.object(kas_pins.subprocess, "run", run):
        kas_pins.read_merged_config(kas_yaml, checkout=checkout, extra_files=[first, second])

    ((wrapper, one, two, pin),) = seen
    assert "repo: meta-avocado" in wrapper
    assert one == first.read_text()
    assert two == second.read_text()
    assert pin == kas_wrapper.meta_avocado_pin_text(checkout)


# ---------------------------------------------------------------------------
# wrap_parent: the build's probe sits beside its own wrapper
# ---------------------------------------------------------------------------


def test_wrap_parent_names_extras_in_place_beside_the_probe(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    bsp = tmp_path / "ws" / "build-m"
    overlay = bsp / ".bakar" / "overlays" / "main.yml"
    overlay.parent.mkdir(parents=True)
    overlay.write_text("header:\n  version: 16\n")
    seen: list[tuple[list[str], Path, str]] = []

    def run(argv, **kwargs):
        files = argv[-1].split(":")
        seen.append((files, Path(kwargs["cwd"]), Path(files[0]).read_text()))
        return subprocess.CompletedProcess(argv, 0, "repos: {}\n", "")

    with patch.object(kas_pins.subprocess, "run", run):
        kas_pins.read_merged_config(kas_yaml, checkout=checkout, extra_files=[overlay], wrap_parent=bsp)

    ((files, cwd, wrapper_text),) = seen
    wrapper = Path(files[0])
    # Directly in bsp_root, not a subdirectory: outside git kas roots string
    # includes at the first file's directory.
    assert wrapper.parent == bsp
    assert wrapper.name.startswith(kas_pins.PROBE_PREFIX)
    assert "repo: meta-avocado" in wrapper_text
    assert files[1:-1] == [str(overlay)]
    pin = Path(files[-1])
    assert pin.parent == bsp
    assert pin.name.startswith(kas_pins.PROBE_PREFIX)
    assert cwd == bsp
    assert not wrapper.exists()
    assert list(bsp.glob(f"{kas_pins.PROBE_PREFIX}*")) == []


@pytest.mark.parametrize(
    "outcome",
    [
        subprocess.CompletedProcess([], 1, "", "ERROR - Configuration file not found: x.yml\n"),
        subprocess.TimeoutExpired(["kas"], 120),
        FileNotFoundError("kas"),
    ],
)
def test_wrap_parent_probe_is_removed_after_a_failure(tmp_path: Path, outcome: object) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    bsp = tmp_path / "ws" / "build-m"
    bsp.mkdir()

    def run(argv, **_kwargs):
        assert len(list(bsp.glob(f"{kas_pins.PROBE_PREFIX}*"))) == 1
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    with patch.object(kas_pins.subprocess, "run", run), pytest.raises(ReleaseRoutingError):
        kas_pins.read_merged_config(kas_yaml, checkout=checkout, wrap_parent=bsp)

    assert list(bsp.iterdir()) == []


# ---------------------------------------------------------------------------
# Pin file: merged after the extras so an overlay cannot move meta-avocado
# ---------------------------------------------------------------------------


class _FilesRecorder:
    """Read every file the dump names; ``_Recorder`` reads only the last argument as one path."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, argv, **kwargs):
        paths = [Path(f) for f in argv[-1].split(":")]
        self.calls.append({"paths": paths, "texts": [p.read_text() for p in paths], "cwd": Path(kwargs["cwd"])})
        return subprocess.CompletedProcess(argv, 0, "repos: {}\n", "")


def _expected_pin(checkout: Path) -> dict:
    return {"header": {"version": 16}, "repos": {"meta-avocado": {"path": str(checkout.resolve())}}}


def test_pinfile_follows_the_extras_in_the_temporary_layout(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    first = tmp_path / "one.yml"
    first.write_text("header:\n  version: 16\nmachine: one\n")
    second = tmp_path / "two.yml"
    second.write_text("header:\n  version: 16\nmachine: two\n")
    rec = _FilesRecorder()
    with patch.object(kas_pins.subprocess, "run", rec):
        kas_pins.read_merged_config(kas_yaml, checkout=checkout, extra_files=[first, second])

    (call,) = rec.calls
    paths, texts = call["paths"], call["texts"]
    assert [p.name for p in paths] == ["avocado-wrapper.yml", "extra-00-one.yml", "extra-01-two.yml", "avocado-pin.yml"]
    assert texts[1:3] == [first.read_text(), second.read_text()]
    assert yaml.safe_load(texts[-1]) == _expected_pin(checkout)
    assert len({p.parent for p in paths}) == 1
    assert not paths[0].parent.exists()


def test_pinfile_sits_beside_the_wrap_parent_probe(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    bsp = tmp_path / "ws" / "build-m"
    overlay = bsp / ".bakar" / "overlays" / "main.yml"
    overlay.parent.mkdir(parents=True)
    overlay.write_text("header:\n  version: 16\n")
    rec = _FilesRecorder()
    with patch.object(kas_pins.subprocess, "run", rec):
        kas_pins.read_merged_config(kas_yaml, checkout=checkout, extra_files=[overlay], wrap_parent=bsp)

    (call,) = rec.calls
    wrapper, named, pin = call["paths"]
    assert named == overlay
    assert wrapper.parent == bsp
    assert pin.parent == bsp
    assert wrapper.name.startswith(kas_pins.PROBE_PREFIX)
    assert pin.name.startswith(kas_pins.PROBE_PREFIX)
    assert wrapper != pin
    assert yaml.safe_load(call["texts"][-1]) == _expected_pin(checkout)
    assert list(bsp.glob(f"{kas_pins.PROBE_PREFIX}*")) == []


@pytest.mark.parametrize(
    "outcome",
    [
        subprocess.CompletedProcess([], 0, "repos: {}\n", ""),
        subprocess.CompletedProcess([], 1, "", "ERROR - Configuration file not found: x.yml\n"),
        subprocess.TimeoutExpired(["kas"], 120),
        FileNotFoundError("kas"),
    ],
)
def test_pinfile_is_removed_from_the_build_dir_after_every_outcome(tmp_path: Path, outcome: object) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    bsp = tmp_path / "ws" / "build-m"
    bsp.mkdir()
    extra = tmp_path / "extra.yml"
    extra.write_text("header:\n  version: 16\n")

    def run(argv, **_kwargs):
        # The wrapper and the pin, nothing else.
        assert len(list(bsp.glob(f"{kas_pins.PROBE_PREFIX}*"))) == 2
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    failing = not (isinstance(outcome, subprocess.CompletedProcess) and outcome.returncode == 0)
    with patch.object(kas_pins.subprocess, "run", run):
        if failing:
            with pytest.raises(ReleaseRoutingError):
                kas_pins.read_merged_config(kas_yaml, checkout=checkout, extra_files=[extra], wrap_parent=bsp)
        else:
            kas_pins.read_merged_config(kas_yaml, checkout=checkout, extra_files=[extra], wrap_parent=bsp)

    assert list(bsp.iterdir()) == []


@pytest.mark.parametrize("in_build_dir", [False, True])
def test_pinfile_is_not_merged_without_extras(tmp_path: Path, in_build_dir: bool) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    bsp = tmp_path / "ws" / "build-m"
    bsp.mkdir()
    rec = _FilesRecorder()
    with patch.object(kas_pins.subprocess, "run", rec):
        kas_pins.read_merged_config(kas_yaml, checkout=checkout, wrap_parent=bsp if in_build_dir else None)

    (call,) = rec.calls
    (wrapper,) = call["paths"]
    assert "repo: meta-avocado" in call["texts"][0]
    if in_build_dir:
        assert wrapper.parent == bsp
    else:
        assert wrapper.name == "avocado-wrapper.yml"


def _real_checkout(tmp_path: Path) -> tuple[Path, Path]:
    checkout = tmp_path / "meta-avocado"
    entry = checkout / "kas" / "machine" / "m.yml"
    entry.parent.mkdir(parents=True)
    entry.write_text(
        "header:\n"
        "  version: 16\n"
        "machine: qemux86-64\n"
        "repos:\n"
        "  meta-avocado:\n"
        "    path: meta-avocado\n"
        "    layers:\n"
        "      meta-x:\n"
    )
    _git(checkout, "init", "-q")
    _git(checkout, "add", ".")
    _git(checkout, "commit", "-q", "-m", "init")
    return checkout, entry


@pytest.mark.skipif(shutil.which("kas") is None, reason="kas is not on PATH")
@pytest.mark.parametrize("in_build_dir", [True, False])
def test_real_kas_pinfile_keeps_meta_avocado_on_the_checkout(tmp_path: Path, in_build_dir: bool) -> None:
    checkout, entry = _real_checkout(tmp_path)
    bsp = tmp_path / "build-m"
    bsp.mkdir()
    overlay = bsp / "overlay.yml"
    overlay.write_text(
        "header:\n  version: 16\nrepos:\n  meta-avocado:\n    path: meta-avocado\n    layers:\n      meta-extra:\n"
    )

    merged = kas_pins.read_merged_config(
        entry, checkout=checkout, extra_files=[overlay], wrap_parent=bsp if in_build_dir else None
    )

    repo = merged["repos"]["meta-avocado"]
    assert repo["path"] == str(checkout.resolve())
    assert {"meta-x", "meta-extra"} <= set(repo["layers"])


@pytest.mark.skipif(shutil.which("kas") is None, reason="kas is not on PATH")
def test_real_kas_pinfile_leaves_an_unrelated_overlay_unchanged(tmp_path: Path) -> None:
    checkout, entry = _real_checkout(tmp_path)
    overlay = tmp_path / "overlay.yml"
    overlay.write_text('header:\n  version: 16\nlocal_conf_header:\n  pinfile-test: |\n    FOO = "1"\n')

    merged = kas_pins.read_merged_config(entry, checkout=checkout, extra_files=[overlay])

    manual = tmp_path / "manual"
    manual.mkdir()
    work = tmp_path / "manual-work"
    work.mkdir()
    wrapper = manual / "avocado-wrapper.yml"
    wrapper.write_text(kas_wrapper.meta_avocado_wrapper_text(checkout, entry))
    copy = manual / "overlay.yml"
    shutil.copyfile(overlay, copy)
    out_path = tmp_path / "manual.out"
    err_path = tmp_path / "manual.err"
    argv = ["kas", "dump", "--skip", "repos_checkout", "--skip", "finish_setup_repos", "--skip", "repos_apply_patches"]
    with out_path.open("w") as out, err_path.open("w") as err:
        proc = subprocess.run(
            [*argv, f"{wrapper}:{copy}"],
            stdout=out,
            stderr=err,
            stdin=subprocess.DEVNULL,
            cwd=manual,
            env={**os.environ, "KAS_WORK_DIR": str(work)},
            check=False,
            start_new_session=True,
        )
    assert proc.returncode == 0, err_path.read_text()
    assert merged == yaml.safe_load(out_path.read_text())
    assert merged["local_conf_header"]["pinfile-test"] == 'FOO = "1"\n'


# ---------------------------------------------------------------------------
# Failure context: overlays, checkout revision and the work-dir hint
# ---------------------------------------------------------------------------

_LINE = "2026-10-15 - ERROR    - Unknown config key: frobnicate"


def _extras(tmp_path: Path, *names: str) -> list[Path]:
    out = []
    for name in names:
        path = tmp_path / "overlays" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("header:\n  version: 16\n")
        out.append(path)
    return out


def _fails(stderr: str):
    """Stand-in for a failed dump; ``_Recorder`` cannot read a stack of files from one argument."""

    def run(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 1, "", stderr)

    return run


def _failure(kas_yaml: Path, checkout: Path, rec, **kwargs) -> str:
    with patch.object(kas_pins.subprocess, "run", rec), pytest.raises(ReleaseRoutingError) as exc:
        kas_pins.read_merged_config(kas_yaml, checkout=checkout, **kwargs)
    return str(exc.value)


def test_failure_context_names_overlays_and_checkout_revision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    extras = _extras(tmp_path, "bakar-tuning.yml", "feature-a.yml")
    h = "0123456789abcdef0123456789abcdef01234567"
    seen: list[tuple] = []

    def fake_git(*args, **_kwargs):
        seen.append(args)
        return h + "\n"

    monkeypatch.setattr(kas_pins, "git_stdout", fake_git)
    rec = _fails(f"2026-10-15 - INFO     - kas 5.5 started\n{_LINE}\n")

    message = _failure(kas_yaml, checkout, rec, extra_files=extras)

    assert message == (
        f"kas dump of {kas_yaml} (overlays: bakar-tuning.yml, feature-a.yml; checkout at {h[:12]}) failed: {_LINE}"
    )
    assert seen == [(checkout, "rev-parse", "HEAD")]


def test_failure_context_is_empty_without_extras_or_revision(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    rec = _fails(f"{_LINE}\n")

    assert _failure(kas_yaml, checkout, rec) == f"kas dump of {kas_yaml} failed: {_LINE}"


def test_failure_context_names_overlays_without_revision(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    extras = _extras(tmp_path, "bakar-tuning.yml", "feature-a.yml")
    rec = _fails(f"{_LINE}\n")

    message = _failure(kas_yaml, checkout, rec, extra_files=extras)

    assert message == f"kas dump of {kas_yaml} (overlays: bakar-tuning.yml, feature-a.yml) failed: {_LINE}"
    assert "checkout at" not in message


@pytest.mark.parametrize("in_build_dir", [True, False])
def test_failure_context_hints_at_a_relative_repo_path(tmp_path: Path, in_build_dir: bool) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    bsp = tmp_path / "ws" / "build-m"
    bsp.mkdir()
    lines: list[str] = []

    def run(argv, **kwargs):
        work = kwargs["env"]["KAS_WORK_DIR"]
        line = f"2026-10-15 - ERROR    - Configuration file not found: {work}/meta-avocado/kas/machine/m.yml"
        lines.append(line)
        return subprocess.CompletedProcess(argv, 1, "", f"{line}\n")

    message = _failure(kas_yaml, checkout, run, wrap_parent=bsp if in_build_dir else None)

    (line,) = lines
    assert f"failed: {line}" in message
    assert message.endswith(
        " - kas resolved a repository path against bakar's empty work directory, "
        "so a kas file in the merged stack declares a repository by a relative path"
    )


def test_failure_context_gives_no_hint_when_the_line_names_no_work_dir(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    rec = _fails("2026-10-15 - ERROR    - Configuration file not found: /elsewhere/m.yml\n")

    message = _failure(kas_yaml, checkout, rec)

    assert "empty work directory" not in message
    assert message.endswith("Configuration file not found: /elsewhere/m.yml")


@pytest.mark.parametrize("in_build_dir", [True, False])
def test_failure_context_replaces_the_wrapper_path_with_kas_yaml(tmp_path: Path, in_build_dir: bool) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    bsp = tmp_path / "ws" / "build-m"
    bsp.mkdir()

    def run(argv, **_kwargs):
        wrapper = argv[-1].split(":")[0]
        return subprocess.CompletedProcess(argv, 1, "", f"2026-10-15 - ERROR    - Bad file: {wrapper}\n")

    message = _failure(kas_yaml, checkout, run, wrap_parent=bsp if in_build_dir else None)

    assert message == f"kas dump of {kas_yaml} failed: 2026-10-15 - ERROR    - Bad file: {kas_yaml}"


@pytest.mark.skipif(shutil.which("kas") is None, reason="kas is not on PATH")
def test_failure_context_real_kas_names_overlay_and_revision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kas_pins, "git_stdout", gitutil.git_stdout)
    checkout, entry = _real_checkout(tmp_path)
    overlay = tmp_path / "overlay-missing.yml"
    overlay.write_text("header:\n  version: 16\n  includes:\n    - kas/feature/missing.yml\n")
    head = subprocess.run(
        ["git", "-C", str(checkout), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()

    with pytest.raises(ReleaseRoutingError) as exc:
        kas_pins.read_merged_config(entry, checkout=checkout, extra_files=[overlay])

    message = str(exc.value)
    assert overlay.name in message
    assert f"checkout at {head[:12]}" in message
    assert "Configuration file not found" in message


# ---------------------------------------------------------------------------
# Layer entry reader: the dependency is read from its pin, read-only
# ---------------------------------------------------------------------------


def _git_out(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def _clone_state(clone: Path) -> tuple[str, str, str, str]:
    return (
        _git_out(clone, "rev-parse", "HEAD"),
        _git_out(clone, "show-ref"),
        _git_out(clone, "status", "--porcelain"),
        _git_out(clone, "ls-files", "-s"),
    )


def _layer_fixture(tmp_path: Path, entry_body: str | None = None) -> tuple[bsp_detect.LayerRepo, Path, str, str]:
    """Return (layer, dependency clone, pinned commit, later commit); the clone sits on the later commit."""
    clone = tmp_path / "ws" / "meta-avocado"
    (clone / "kas").mkdir(parents=True)
    _git(clone, "init", "-q", "-b", "main")
    (clone / "kas" / "base.yml").write_text("header:\n  version: 16\ndistro: pinned\n")
    _git(clone, "add", ".")
    _git(clone, "commit", "-q", "-m", "pinned")
    pin = _git_out(clone, "rev-parse", "HEAD").strip()
    (clone / "kas" / "base.yml").write_text("header:\n  version: 16\ndistro: later\n")
    _git(clone, "commit", "-q", "-am", "later")
    later = _git_out(clone, "rev-parse", "HEAD").strip()

    checkout = tmp_path / "meta-board"
    (checkout / "kas").mkdir(parents=True)
    entry = checkout / "kas" / "m.yml"
    entry.write_text(
        entry_body
        or (
            "header:\n  version: 16\n  includes:\n    - repo: meta-avocado\n      file: kas/base.yml\n"
            f"machine: m\nrepos:\n  meta-board:\n  meta-avocado:\n    url: file://{clone}\n"
            f"    branch: main\n    commit: {pin}\n"
        )
    )
    _git(checkout, "init", "-q", "-b", "main")
    layer = bsp_detect.LayerRepo(
        checkout=checkout.resolve(),
        name="meta-board",
        dependency={"url": f"file://{clone}", "branch": "main", "commit": pin},
        is_linked_worktree=False,
        checkout_name="meta-board",
        branch="main",
        entry=entry.resolve(),
    )
    return layer, clone, pin, later


def _with_commit(layer: bsp_detect.LayerRepo, commit: str) -> bsp_detect.LayerRepo:
    return dataclasses.replace(layer, dependency={**layer.dependency, "commit": commit})


def test_layer_renderers_pin_by_path_only(tmp_path: Path) -> None:
    layer, _clone, _pin, _later = _layer_fixture(tmp_path)
    export = tmp_path / "export"

    probe = yaml.safe_load(kas_wrapper.layer_probe_wrapper_text(layer, export))
    assert probe["header"]["includes"] == [{"repo": "meta-board", "file": "kas/m.yml"}]
    assert probe["repos"] == {
        "meta-board": {"path": str(layer.checkout)},
        "meta-avocado": {"path": str(export.resolve()), "url": None},
    }
    build = yaml.safe_load(kas_wrapper.layer_wrapper_text(layer, export))
    assert build["repos"]["meta-avocado"] == {"path": str(export.resolve())}
    assert "layers" not in kas_wrapper.layer_wrapper_text(layer, export)
    pin = yaml.safe_load(kas_wrapper.layer_pin_text(layer))
    assert pin["repos"] == {"meta-board": {"path": str(layer.checkout)}}


def test_layer_read_exports_the_pin_without_touching_the_clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layer, clone, _pin, _later = _layer_fixture(tmp_path)
    before = _clone_state(clone)
    seen: dict = {}

    def fake_dump(kas_yaml, wrapper, extras, *, cwd, work_dir):
        wrapped = yaml.safe_load(wrapper.read_text())
        export = Path(wrapped["repos"]["meta-avocado"]["path"])
        seen["base"] = (export / "kas" / "base.yml").read_text()
        seen["export"] = export
        seen["work"] = Path(work_dir)
        seen["extras"] = list(extras)
        seen["url"] = wrapped["repos"]["meta-avocado"].get("url")
        return subprocess.CompletedProcess([], 0, "machine: m\n", "")

    monkeypatch.setattr(kas_pins, "_run_dump", fake_dump)
    assert kas_pins.read_merged_config_layer(layer, clone) == {"machine": "m"}

    assert "distro: pinned" in seen["base"]
    assert seen["url"] is None
    assert seen["extras"] == []
    assert seen["work"] != tmp_path / "ws"
    assert not seen["export"].exists()
    assert _clone_state(clone) == before


def test_layer_read_merges_the_layer_pin_after_extras_beside_wrap_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layer, clone, _pin, _later = _layer_fixture(tmp_path)
    overlay = tmp_path / "overlay.yml"
    overlay.write_text("header:\n  version: 16\n")
    build = tmp_path / "build"
    build.mkdir()
    seen: dict = {}

    def fake_dump(kas_yaml, wrapper, extras, *, cwd, work_dir):
        seen.update(wrapper=wrapper, extras=list(extras), pin=yaml.safe_load(extras[-1].read_text()))
        return subprocess.CompletedProcess([], 0, "machine: m\n", "")

    monkeypatch.setattr(kas_pins, "_run_dump", fake_dump)
    kas_pins.read_merged_config_layer(layer, clone, extra_files=[overlay], wrap_parent=build)

    assert seen["wrapper"].parent == build.absolute()
    assert seen["extras"][0] == overlay.absolute()
    assert seen["pin"]["repos"] == {"meta-board": {"path": str(layer.checkout)}}
    assert list(build.iterdir()) == []


def test_layer_read_refuses_a_missing_pin_without_fetching(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layer, clone, _pin, _later = _layer_fixture(tmp_path)
    missing = "f" * 40
    layer = _with_commit(layer, missing)
    before = _clone_state(clone)
    monkeypatch.setattr(kas_pins, "_run_dump", _no_kas)

    with pytest.raises(ReleaseRoutingError) as exc:
        kas_pins.read_merged_config_layer(layer, clone)

    text = str(exc.value)
    assert missing in text
    assert str(clone) in text
    assert f"git -C {clone} fetch" in text
    assert _clone_state(clone) == before


def test_layer_read_names_an_absent_clone_without_a_fetch_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layer, clone, pin, _later = _layer_fixture(tmp_path)
    shutil.rmtree(clone)
    monkeypatch.setattr(kas_pins, "_run_dump", _no_kas)

    with pytest.raises(ReleaseRoutingError) as exc:
        kas_pins.read_merged_config_layer(layer, clone)

    text = str(exc.value)
    assert str(clone) in text
    assert pin in text
    assert "no meta-avocado clone" in text
    assert "fetch" not in text


def test_a_git_read_that_times_out_is_a_routing_error_naming_the_command_and_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def hang(argv, **_kw):
        raise subprocess.TimeoutExpired(argv, 60)

    monkeypatch.setattr(kas_pins.subprocess, "run", hang)

    with pytest.raises(ReleaseRoutingError) as exc:
        kas_pins._git_read(tmp_path, "cat-file", "-e", "abc")

    assert "cat-file" in str(exc.value)
    assert str(tmp_path) in str(exc.value)
    assert "did not finish" in str(exc.value)


def test_layer_read_refuses_a_third_repository_before_kas(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layer, clone, _pin, _later = _layer_fixture(
        tmp_path,
        entry_body=(
            "header:\n  version: 16\n  includes:\n    - repo: meta-avocado\n      file: kas/base.yml\n"
            "    - repo: meta-other\n      file: kas/x.yml\n"
            f"repos:\n  meta-board:\n  meta-avocado:\n    url: file://x\n    commit: {'0' * 40}\n"
        ),
    )
    monkeypatch.setattr(kas_pins, "_run_dump", _no_kas)

    with pytest.raises(ReleaseRoutingError, match="meta-other"):
        kas_pins.read_merged_config_layer(layer, clone)


def test_layer_read_refuses_a_third_repository_in_the_dependency_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layer, clone, _pin, _later = _layer_fixture(tmp_path)
    (clone / "kas" / "base.yml").write_text(
        "header:\n  version: 16\n  includes:\n    - repo: meta-third\n      file: kas/y.yml\n"
    )
    _git(clone, "commit", "-q", "-am", "third")
    third = _git_out(clone, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(kas_pins, "_run_dump", _no_kas)

    with pytest.raises(ReleaseRoutingError, match="meta-third"):
        kas_pins.read_merged_config_layer(_with_commit(layer, third), clone)


def _require_kas() -> None:
    if shutil.which("kas") is None:
        if os.environ.get("BAKAR_REQUIRE_KAS"):
            pytest.fail("kas is not on PATH but BAKAR_REQUIRE_KAS is set")
        pytest.skip("kas is not on PATH")


def test_real_kas_layer_read_uses_the_pinned_content(tmp_path: Path) -> None:
    _require_kas()
    layer, clone, _pin, _later = _layer_fixture(tmp_path)
    before = _clone_state(clone)

    merged = kas_pins.read_merged_config_layer(layer, clone)

    assert merged["distro"] == "pinned"
    assert merged["machine"] == "m"
    assert _clone_state(clone) == before


# ---------------------------------------------------------------------------
# included_kas_files: every file a kas stack reads, plus lock siblings
# ---------------------------------------------------------------------------


def _inc(path: Path, *entries: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "header:\n  version: 16\n"
    if entries:
        body += "  includes:\n" + "".join(entries)
    path.write_text(body)


def test_included_files_follow_a_chain_of_three(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    a, b = checkout / "kas" / "a.yml", checkout / "kas" / "b.yml"
    _inc(kas_yaml, "    - kas/a.yml\n")
    _inc(a, "    - kas/b.yml\n")
    _inc(b)

    result = kas_pins.included_kas_files([kas_yaml], checkout)

    assert set(result) == {kas_yaml.resolve(), a.resolve(), b.resolve()}


def test_included_files_fall_back_to_the_including_directory(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    sibling = kas_yaml.parent / "sibling.yml"
    _inc(kas_yaml, "    - sibling.yml\n")
    _inc(sibling)

    assert sibling.resolve() in kas_pins.included_kas_files([kas_yaml], checkout)


def test_included_files_resolve_an_own_repo_dict_entry(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    target = checkout / "kas" / "own.yml"
    _inc(kas_yaml, "    - repo: meta-avocado\n      file: kas/own.yml\n")
    _inc(target)

    assert target.resolve() in kas_pins.included_kas_files([kas_yaml], checkout)


def test_included_files_skip_a_foreign_entry(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    _inc(kas_yaml, "    - repo: meta-extra\n      file: conf.yml\n")

    assert kas_pins.included_kas_files([kas_yaml], checkout) == [kas_yaml.resolve()]


def test_included_files_add_the_lock_sibling_when_present(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    inc = checkout / "kas" / "a.yml"
    _inc(kas_yaml, "    - kas/a.yml\n")
    _inc(inc)
    entry_lock = kas_yaml.with_name("m.lock.yml")
    inc_lock = inc.with_name("a.lock.yml")
    entry_lock.write_text("overrides: {}\n")
    inc_lock.write_text("overrides: {}\n")

    result = kas_pins.included_kas_files([kas_yaml], checkout)

    assert entry_lock.resolve() in result
    assert inc_lock.resolve() in result


def test_included_files_have_no_lock_entry_when_none_exists(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)

    assert kas_pins.included_kas_files([kas_yaml], checkout) == [kas_yaml.resolve()]


def test_included_files_terminate_on_a_cycle(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    other = checkout / "kas" / "other.yml"
    _inc(kas_yaml, "    - kas/other.yml\n")
    _inc(other, "    - kas/machine/m.yml\n")

    result = kas_pins.included_kas_files([kas_yaml], checkout)

    assert sorted(result) == sorted([kas_yaml.resolve(), other.resolve()])


def test_included_files_skip_a_missing_file(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)
    _inc(kas_yaml, "    - kas/missing.yml\n")
    ghost = checkout / "kas" / "ghost.yml"

    result = kas_pins.included_kas_files([kas_yaml, ghost], checkout)

    assert result == [kas_yaml.resolve()]


@pytest.mark.parametrize(
    "payload",
    [b"stamp: 2026-02-30\n", b"name: caf\xe9\n"],
    ids=["invalid-date", "not-utf8"],
)
def test_an_unreadable_overlay_is_left_to_kas_to_report(tmp_path: Path, payload: bytes) -> None:
    # Overlays are parsed locally on every delivery now; a file kas would reject must not raise here.
    checkout, kas_yaml = _layout(tmp_path)
    overlay = checkout / "kas" / "overlay.yml"
    overlay.write_bytes(payload)

    assert kas_pins.included_kas_files([kas_yaml, overlay], checkout) == [kas_yaml.resolve(), overlay.resolve()]


def test_layer_foreign_repos_skips_a_file_with_an_impossible_date(tmp_path: Path) -> None:
    layer, _clone, _pin, _later = _layer_fixture(tmp_path, entry_body="stamp: 2026-02-30\n")

    assert kas_pins._layer_foreign_repos(layer, tmp_path / "export") == []


@pytest.mark.parametrize("stdout", ["a: [unclosed\n", "stamp: 2026-02-30\n"], ids=["syntax", "invalid-date"])
def test_garbage_dump_stdout_raises_a_single_line_release_routing_error(tmp_path: Path, stdout: str) -> None:
    out = subprocess.CompletedProcess(args=["kas"], returncode=0, stdout=stdout, stderr="")
    kas_yaml = tmp_path / "m.yml"

    with pytest.raises(ReleaseRoutingError) as exc:
        kas_pins._parse_dump(out, kas_yaml, tmp_path / "wrapper.yml", set(), "")

    assert "\n" not in str(exc.value)
    assert "kas dump" in str(exc.value)


def test_dump_overrides_are_folded_into_repos(tmp_path: Path) -> None:
    stdout = "repos:\n  poky:\n    url: u\n    branch: b\noverrides:\n  repos:\n    poky:\n      commit: abc\n"
    out = subprocess.CompletedProcess(args=["kas"], returncode=0, stdout=stdout, stderr="")

    config = kas_pins._parse_dump(out, tmp_path / "m.yml", tmp_path / "wrapper.yml", set(), "")

    assert config["repos"]["poky"] == {"url": "u", "branch": "b", "commit": "abc"}


_MULTI_LINE_ERROR = (
    "2026-10-15 10:00:00 - INFO     - kas 5.5 started\n"
    "2026-10-15 10:00:00 - ERROR    - Error loading m.yml: while parsing a block mapping\n"
    '  in "m.yml", line 3, column 1\n'
    "expected <block end>, fetching \x1b[31mhttps://bob:hunter2@host/r.git\x1b[0m\n"
    "\n"
    "2026-10-15 10:00:00 - INFO     - unrelated later record\n"
)


def _assert_cause_lines(message: str) -> None:
    assert "while parsing a block mapping" in message
    assert 'in "m.yml", line 3, column 1' in message
    assert "expected <block end>, fetching https://***@host/r.git" in message
    assert "hunter2" not in message
    assert "\x1b" not in message
    assert "unrelated later record" not in message
    assert "kas 5.5 started" not in message


def test_pin_read_keeps_the_cause_lines(tmp_path: Path) -> None:
    checkout, kas_yaml = _layout(tmp_path)

    _assert_cause_lines(_failure(kas_yaml, checkout, _fails(_MULTI_LINE_ERROR)))


def test_doctor_check_keeps_the_cause_lines(tmp_path: Path) -> None:
    kas_yaml = tmp_path / "m.yml"
    kas_yaml.write_text("header:\n  version: 16\n")
    cfg = resolve(ResolveRequest(workspace=tmp_path, bsp_family="nxp", spec=BSPSpec(manifest="m.xml")))
    cfg = dataclasses.replace(cfg, kas_yaml_override=kas_yaml)

    with patch.object(subprocess, "run", _fails(_MULTI_LINE_ERROR)):
        result = check_kas_yaml_syntax(cfg)

    assert (result.status, result.severity) == (Status.FAIL, Severity.BLOCK)
    _assert_cause_lines(result.message)


@pytest.mark.parametrize("fault", ["crash", "timeout"])
@pytest.mark.parametrize(
    "case",
    [
        ("nxp", "kas", Severity.WARN),
        ("qcom", "kas", Severity.WARN),
        ("qcom", "skip-sync", Severity.WARN),
        ("qcom", "sync", Severity.BLOCK),
        ("nxp", "skip-sync", Severity.BLOCK),
        ("nxp", "sync", Severity.BLOCK),
    ],
    ids=lambda case: f"{case[0]}-{case[1]}",
)
def test_a_failed_manifest_check_blocks_only_a_build_that_reads_the_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str, case: tuple[ManifestFamily, str, Severity]
) -> None:
    family, form, severity = case
    release = threading.Event()

    def _fault(_cfg: object) -> None:
        if fault == "crash":
            raise RuntimeError("boom")
        release.wait(5)

    monkeypatch.setattr("bakar.workspace.detect", _fault)
    cfg = resolve(ResolveRequest(workspace=tmp_path, bsp_family=family, spec=BSPSpec(manifest="m.xml")))
    cfg = dataclasses.replace(
        cfg,
        skip_sync=form == "skip-sync",
        kas_yaml_override=tmp_path / "m.yml" if form == "kas" else None,
    )

    try:
        (result,) = run_all(cfg, get_model(family), only={"manifest"}, deadline=0.2)
    finally:
        release.set()

    assert (result.status, result.severity) == (Status.FAIL, severity)
