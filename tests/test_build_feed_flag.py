"""``bakar build --feed``: sync then index, on a real build's success only.

The flag is wired into ``_finish_build`` rather than into each caller. That
function already raises on a non-zero rc before reaching its success path, so
"only on success" is a property of where the call sits rather than a guard every
future call site has to remember to write.

rc alone is not sufficient, though, and that is the subtle half: ``run_build``
returns 0 after printing a dry-run preview, so "rc == 0" reads a dry run as a
success. The dry-run filter therefore lives at request-resolution time, and
``test_dry_run_does_not_touch_the_feed`` is what holds it there.

Order is asserted through a shared call log rather than two independent mocks.
"Both were called" is satisfied by an index that ran against the pre-sync
channel, which is the failure worth catching: it would write a ``targets.json``
describing the previous sync and report success.

The stubs are built with ``create_autospec`` against the real functions rather
than as hand-written lambdas. A hand-written ``fake_sync(cfg, **kwargs)``
swallows any keyword, so renaming a parameter in ``feed.sync`` keeps this file
green while production raises ``TypeError`` on the first real ``--feed`` build.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import create_autospec

import pytest
import typer

from bakar import feed as feed_mod
from bakar.commands import build as build_mod
from bakar.diagnostics import CheckResult, Severity, Status
from bakar.feed import ops as feed_ops
from bakar.feed.merge import FeedMergeError

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.unit

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Strip ANSI SGR escapes so help-text assertions survive colored output."""
    return _ANSI_RE.sub("", text)


@pytest.fixture
def cfg(tmp_path: Path) -> SimpleNamespace:
    """The minimum ``_finish_build`` and ``_sync_feed`` read off a BuildConfig."""
    return SimpleNamespace(
        resolved_tmpdir=tmp_path / "tmp",
        machine="qemux86-64",
        workspace=tmp_path,
        kas_yaml=tmp_path / "machine.yml",
        effective_feed_dir=tmp_path / "_feed",
    )


@pytest.fixture
def log_stub(tmp_path: Path) -> SimpleNamespace:
    """The minimum ``_finish_build`` reads off a RunLogger."""
    return SimpleNamespace(
        run_id="r0",
        run_dir=tmp_path / "run",
        start_monotonic=time.monotonic(),
        step_start=lambda *a, **k: None,
        step_ok=lambda *a, **k: None,
        step_skip=lambda *a, **k: None,
        step_fail=lambda *a, **k: None,
    )


@pytest.fixture
def request_stub(cfg) -> build_mod._FeedRequest:
    return build_mod._FeedRequest(kas_yaml=cfg.kas_yaml, release="dev", channel="local")


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch, cfg) -> list[tuple[str, object]]:
    """Record feed work in invocation order without touching a real feed.

    ``feed.sync`` and ``write_targets_index`` are autospec'd, so a signature
    change in either fails here rather than in production. The recorded deploy
    dir is kept so a test can assert the path ``feed_ops`` derived, which is the
    only real computation on this path.
    """
    log: list[tuple[str, object]] = []

    sync_spec = create_autospec(feed_mod.sync, spec_set=True)

    def record_sync(cfg_arg, *, publish):
        log.append(("sync", publish.deploy_dir))
        return {
            "snapshot": "20260101T000000Z",
            "machines": ["qemux86-64"],
            "channel_root": cfg_arg.effective_feed_dir / publish.release / publish.channel,
            "repos": ["target/qemux86-64"],
            "unstaged": [],
        }

    sync_spec.side_effect = record_sync

    index_spec = create_autospec(feed_ops.feed_index.write_targets_index, spec_set=True)

    def record_index(channel_root):
        log.append(("index", channel_root))
        return channel_root / "targets.json"

    index_spec.side_effect = record_index

    monkeypatch.setattr(feed_ops.feed, "sync", sync_spec)
    monkeypatch.setattr(feed_ops.feed_index, "write_targets_index", index_spec)
    monkeypatch.setattr(feed_ops.feed, "meta_avocado_scripts", lambda _yaml: Path("/scripts"))
    return log


def _names(log: list[tuple[str, object]]) -> list[str]:
    return [name for name, _ in log]


def test_failed_build_does_not_touch_the_feed(calls, cfg, log_stub, request_stub) -> None:
    """A partial deploy must never be staged, however the flag was passed."""
    with pytest.raises(typer.Exit) as exc:
        build_mod._finish_build(cfg, log_stub, 1, cfg.machine, feed=request_stub)

    assert exc.value.exit_code == 1
    assert calls == []


def test_successful_build_syncs_then_indexes(calls, cfg, log_stub, request_stub) -> None:
    """Index reads what sync rendered, so it can only run afterwards."""
    build_mod._finish_build(cfg, log_stub, 0, cfg.machine, feed=request_stub)

    assert _names(calls) == ["sync", "index"]


def test_index_targets_the_channel_the_sync_rendered(calls, cfg, log_stub, request_stub) -> None:
    """Recomputing the channel would agree only while both used the defaults.

    ``write_targets_index`` MKDIRS its channel rather than refusing, so a
    non-default release would otherwise leave a second, empty channel beside the
    one the sync just filled - with no error.
    """
    build_mod._finish_build(cfg, log_stub, 0, cfg.machine, feed=request_stub)

    assert dict(calls)["index"] == cfg.effective_feed_dir / "dev" / "local"


def test_sync_stages_the_rpm_deploy_directory(calls, cfg, log_stub, request_stub) -> None:
    """The map that declares which repos to render lives in deploy/rpm.

    Staging one level up finds no map; staging a nonexistent path renders an
    empty repo and still writes a valid targets.json, so a wrong path here is
    success-shaped rather than loud.
    """
    build_mod._finish_build(cfg, log_stub, 0, cfg.machine, feed=request_stub)

    assert dict(calls)["sync"] == cfg.resolved_tmpdir / "deploy" / "rpm"


def test_absent_flag_leaves_the_build_unchanged(calls, cfg, log_stub) -> None:
    """The default path must not acquire a feed side effect."""
    build_mod._finish_build(cfg, log_stub, 0, cfg.machine)

    assert calls == []


@pytest.mark.parametrize(
    "failure",
    [
        subprocess.CalledProcessError(1, ["/scripts/render-pool-local.py"]),
        FileNotFoundError("meta-avocado scripts not found"),
        # Neither is an OSError, and both are reachable: parse_repo_map reads the
        # map with no encoding, and a signature drift in the feed layer raises
        # TypeError. A narrow except tuple lets these escape as a traceback after
        # "build succeeded" has already printed.
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
        TypeError("sync() got an unexpected keyword argument 'deploy_dir'"),
    ],
)
def test_a_feed_failure_never_fails_the_build(monkeypatch, calls, cfg, log_stub, failure) -> None:
    """The build succeeded and its artifacts are on disk.

    Turning a feed problem into a non-zero exit would discard hours of work over
    a step the user can repeat, so this must return normally - and must not go on
    to index a channel the sync never rendered.
    """
    request = build_mod._FeedRequest(kas_yaml=cfg.kas_yaml, release="dev", channel="local")
    monkeypatch.setattr(feed_ops.feed, "sync", lambda *a, **k: (_ for _ in ()).throw(failure))

    build_mod._finish_build(cfg, log_stub, 0, cfg.machine, feed=request)

    assert _names(calls) == []


def test_dry_run_resolves_no_feed_request(cfg) -> None:
    """run_build returns 0 for a dry run, so rc cannot tell "built" from "never ran".

    Syncing here would stage whatever a previous build left in the deploy tree
    and repin every client onto a fresh snapshot of stale RPMs - from a command
    documented to exit before invoking kas.
    """
    assert build_mod._resolve_feed_request(cfg, feed=True, dry_run=True, release="dev", channel="local") is None


def test_feed_request_carries_the_requested_release_and_channel(monkeypatch, cfg) -> None:
    """--feed-release/--feed-channel must reach the sync, not silently default."""
    monkeypatch.setattr(feed_ops, "preflight_results", lambda *a, **k: [])

    request = build_mod._resolve_feed_request(cfg, feed=True, dry_run=False, release="dev", channel="local")

    assert request == build_mod._FeedRequest(kas_yaml=cfg.kas_yaml, release="dev", channel="local")


@pytest.mark.parametrize(("release", "channel"), [(None, None), ("2026", None), (None, "edge")])
def test_a_feed_request_holds_only_what_was_typed(capsys, ready_host, cfg, release, channel) -> None:
    """The finished build decides the rest, so nothing is filled or announced before it."""
    request = build_mod._resolve_feed_request(cfg, feed=True, dry_run=False, release=release, channel=channel)

    assert request == build_mod._FeedRequest(kas_yaml=cfg.kas_yaml, release=release, channel=channel)
    assert "codename" not in capsys.readouterr().err


def test_blocking_preflight_refuses_before_the_build(monkeypatch, capsys, cfg) -> None:
    """A missing createrepo_c must cost milliseconds to learn, not a whole build."""
    missing = CheckResult(
        name="createrepo_c",
        severity=Severity.BLOCK,
        status=Status.FAIL,
        message="not found on PATH",
        fix_hint="pacman -S createrepo_c",
    )
    monkeypatch.setattr(feed_ops, "preflight_results", lambda *a, **k: [missing])

    with pytest.raises(typer.Exit) as exc:
        build_mod._resolve_feed_request(cfg, feed=True, dry_run=False, release="dev", channel="local")

    assert exc.value.exit_code == 2
    # The failing check and its fix must both reach the user; a bare refusal
    # leaves them to re-run `bakar feed doctor` to learn what this already knew.
    printed = _plain(capsys.readouterr().err)
    assert "createrepo_c" in printed
    assert "pacman -S createrepo_c" in printed


@pytest.fixture
def ready_host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Satisfy the host tools and the layer scripts; every other check stays real."""
    scripts = tmp_path / "meta-avocado" / "scripts"
    scripts.mkdir(parents=True)
    for name in ("render-pool-local.py", "repo-stage-rpms.sh"):
        (scripts / name).write_text("#!/bin/sh\n")
        (scripts / name).chmod(0o755)
    monkeypatch.setattr("shutil.which", lambda tool, *a, **k: f"/usr/bin/{tool}")
    monkeypatch.setattr(feed_ops.feed, "meta_avocado_scripts", lambda _yaml: scripts)
    return scripts


def _declare_codename(cfg, codename: str) -> None:
    """Leave the package output of a build that declares ``codename``, replacing an earlier one."""
    rpm = cfg.resolved_tmpdir / "deploy" / "rpm"
    rpm.mkdir(parents=True, exist_ok=True)
    (rpm / "avocado-repo.map").write_text("repo=target/qemux86-64\n")
    images = cfg.resolved_tmpdir / "deploy" / "images" / "qemux86-64"
    images.mkdir(parents=True, exist_ok=True)
    (images / "image-qemux86-64.testdata.json").write_text(json.dumps({"DISTRO_CODENAME": codename}))


def _refusal(capsys, cfg, *, release: str | None = None, channel: str | None = None, clean: bool = False) -> str:
    """Return what a refused request prints, joined to one line."""
    with pytest.raises(typer.Exit) as exc:
        build_mod._resolve_feed_request(cfg, feed=True, dry_run=False, release=release, channel=channel, clean=clean)
    assert exc.value.exit_code == 2
    return " ".join(_plain(capsys.readouterr().err).split())


@pytest.mark.parametrize("clean", [False, True])
@pytest.mark.parametrize(("release", "channel"), [(None, None), ("dev", "local")])
def test_a_first_build_needs_no_earlier_package_output(ready_host, cfg, clean, release, channel) -> None:
    """The build writes the RPM output, so its absence before the build is no failure."""
    assert not cfg.resolved_tmpdir.exists()

    request = build_mod._resolve_feed_request(
        cfg, feed=True, dry_run=False, release=release, channel=channel, clean=clean
    )

    assert request is not None


def test_output_without_a_repo_map_does_not_refuse_the_build(ready_host, cfg) -> None:
    """An earlier build of a leaf recipe leaves deploy/rpm without a map; this build writes one."""
    (cfg.resolved_tmpdir / "deploy" / "rpm").mkdir(parents=True)

    assert build_mod._resolve_feed_request(cfg, feed=True, dry_run=False, release=None, channel=None) is not None


@pytest.mark.parametrize("clean", [False, True])
def test_a_missing_renderer_is_refused_without_earlier_output(monkeypatch, capsys, ready_host, cfg, clean) -> None:
    monkeypatch.setattr("shutil.which", lambda tool, *a, **k: None if tool == "createrepo_c" else f"/usr/bin/{tool}")

    printed = _refusal(capsys, cfg, clean=clean)

    assert "FAIL createrepo_c" in printed
    assert "build output" not in printed


@pytest.mark.parametrize("clean", [False, True])
def test_a_kas_file_outside_meta_avocado_is_refused_without_earlier_output(monkeypatch, capsys, cfg, clean) -> None:
    """Leaving out the build-output rows must not leave out the row for the checkout."""
    monkeypatch.setattr("shutil.which", lambda tool, *a, **k: f"/usr/bin/{tool}")
    cfg.kas_yaml.write_text("header: {}\n")

    assert "no meta-avocado checkout found" in _refusal(capsys, cfg, clean=clean)


def test_an_unwritable_feed_root_is_refused_without_earlier_output(monkeypatch, capsys, ready_host, cfg) -> None:
    monkeypatch.setattr("bakar.feed.preflight.os.access", lambda _path, mode: mode != os.W_OK)

    printed = _refusal(capsys, cfg)

    assert "FAIL feed root" in printed
    assert "FAIL stage root" in printed


@pytest.mark.parametrize(
    ("typed", "targets"),
    [
        ({"release": "2025"}, "2025/edge"),
        ({"channel": "local"}, "2026/local"),
        ({"release": "2025", "channel": "local"}, "2025/local"),
    ],
)
def test_a_typed_pair_the_kept_output_contradicts_is_refused(capsys, ready_host, cfg, typed, targets) -> None:
    """The half that was not typed comes from the build, so only the typed half can disagree."""
    _declare_codename(cfg, "2026/edge")

    printed = _refusal(capsys, cfg, **typed)

    assert f"build declares DISTRO_CODENAME=2026/edge but this sync targets {targets}" in printed


def test_a_typed_pair_the_kept_output_confirms_is_accepted(ready_host, cfg) -> None:
    """The half that was not typed stays open: the build may still change it."""
    _declare_codename(cfg, "2026/edge")

    request = build_mod._resolve_feed_request(cfg, feed=True, dry_run=False, release="2026", channel=None)

    assert request == build_mod._FeedRequest(kas_yaml=cfg.kas_yaml, release="2026", channel=None)


@pytest.mark.parametrize("release", [None, "2025"])
def test_a_clean_build_ignores_the_output_it_is_about_to_remove(monkeypatch, ready_host, cfg, release) -> None:
    _declare_codename(cfg, "2026/edge")
    read = create_autospec(feed_ops.feed_consolidate.declared_release_channel, return_value=("2026", "edge"))
    monkeypatch.setattr(feed_ops.feed_consolidate, "declared_release_channel", read)

    request = build_mod._resolve_feed_request(cfg, feed=True, dry_run=False, release=release, channel=None, clean=True)

    assert request == build_mod._FeedRequest(kas_yaml=cfg.kas_yaml, release=release, channel=None)
    read.assert_not_called()


def test_a_refused_codename_cannot_write_control_characters(capsys, ready_host, cfg) -> None:
    """The codename is read from a file of the build tree, so it is not trusted."""
    _declare_codename(cfg, "20\x1b]0;x\x0726/edge")

    with pytest.raises(typer.Exit):
        build_mod._resolve_feed_request(cfg, feed=True, dry_run=False, release="2025", channel=None)

    assert "\x1b]0;" not in capsys.readouterr().err


@dataclass
class _Finished:
    """What one successful build did with its feed request."""

    pairs: list[tuple[str, str]] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    raw: str = ""

    @property
    def printed(self) -> str:
        """The output joined to one line."""
        return " ".join(_plain(self.raw).split())


@pytest.fixture
def publish(monkeypatch):
    """The stand-in for the publishing step; ``finish`` gives it its default result."""
    spec = create_autospec(feed_ops.sync_then_index, spec_set=True)
    monkeypatch.setattr(feed_ops, "sync_then_index", spec)
    return spec


@pytest.fixture
def finish(publish, capsys, cfg, log_stub) -> Callable[[build_mod._FeedRequest | None], _Finished]:
    """Finish a successful build; only the publishing itself is replaced.

    Returning normally is the exit status of a successful build, so each test
    that calls this also checks that no feed problem changes it.
    """
    done = _Finished()

    def record(_cfg, _yaml, *, release, channel, sboms=None):
        done.pairs.append((release, channel))
        return {"snapshot": "20260101T000000Z", "machines": ["qemux86-64"], "unstaged": []}

    publish.side_effect = record
    log_stub.step_fail = lambda _step, *, reason: done.failures.append(reason)

    def run(request: build_mod._FeedRequest | None) -> _Finished:
        capsys.readouterr()
        build_mod._finish_build(cfg, log_stub, 0, cfg.machine, feed=request)
        done.raw = capsys.readouterr().err
        return done

    return run


@pytest.mark.parametrize("clean", [False, True])
def test_the_pair_comes_from_the_finished_build(ready_host, cfg, finish, clean) -> None:
    """The build may change the release, so the output that was there before it does not count."""
    _declare_codename(cfg, "2025/edge")
    request = build_mod._resolve_feed_request(cfg, feed=True, dry_run=False, release=None, channel=None, clean=clean)
    _declare_codename(cfg, "2026/edge")

    done = finish(request)

    assert done.pairs == [("2026", "edge")]
    assert "no usable codename" not in done.printed


@pytest.mark.parametrize(
    ("release", "channel", "targets"),
    [("2025", None, "2025/edge"), (None, "local", "2026/local"), ("2025", "local", "2025/local")],
)
def test_a_typed_pair_the_finished_build_contradicts_is_not_published(cfg, finish, release, channel, targets) -> None:
    _declare_codename(cfg, "2026/edge")

    done = finish(build_mod._FeedRequest(kas_yaml=cfg.kas_yaml, release=release, channel=channel))

    assert done.pairs == []
    reason = f"build declares DISTRO_CODENAME=2026/edge but this sync targets {targets}"
    assert f"build succeeded but the feed was not updated: {reason}" in done.printed
    assert "bakar feed sync --release 2026 --channel edge " in done.printed
    assert len(done.failures) == 1
    assert reason in done.failures[0]


@pytest.mark.parametrize(
    ("release", "pair"),
    [(None, (feed_mod.DEFAULT_RELEASE, feed_mod.DEFAULT_CHANNEL)), ("dev", ("dev", feed_mod.DEFAULT_CHANNEL))],
)
def test_a_finished_build_without_a_codename_publishes_under_the_constants(cfg, finish, release, pair) -> None:
    done = finish(build_mod._FeedRequest(kas_yaml=cfg.kas_yaml, release=release, channel=None))

    assert done.pairs == [pair]
    assert f"build declares no usable codename; using {pair[0]}/{pair[1]}" in done.printed


@pytest.mark.parametrize(
    ("release", "channel", "options"),
    [(None, None, ""), ("dev", None, "--release dev "), (None, "local", "--channel local ")],
)
def test_an_unreadable_pair_keeps_the_build_successful(monkeypatch, finish, release, channel, options) -> None:
    """The repeat hint names only what was typed when the pair could not be completed."""
    unreadable = create_autospec(feed_ops.default_release_channel, side_effect=PermissionError("unreadable testdata"))
    monkeypatch.setattr(feed_ops, "default_release_channel", unreadable)

    done = finish(build_mod._FeedRequest(kas_yaml=Path("m.yml"), release=release, channel=channel))

    assert done.pairs == []
    assert "the feed was not updated: unreadable testdata" in done.printed
    assert f"bakar feed sync {options}--workspace " in done.printed
    assert " m.yml`" in done.printed


def test_a_codename_of_the_finished_build_cannot_write_control_characters(cfg, finish) -> None:
    _declare_codename(cfg, "20\x1b]0;x\x0726/[red]edge")

    done = finish(build_mod._FeedRequest(kas_yaml=cfg.kas_yaml, release="2025", channel=None))

    assert done.pairs == []
    assert "\x1b]0;" not in done.raw
    assert "--channel '[red]edge'" in done.printed


def test_the_repeat_hint_names_the_built_workspace_quoted_for_a_shell(cfg, finish, tmp_path) -> None:
    """Without ``--workspace`` the printed command publishes whatever tree the CWD walk finds."""
    _declare_codename(cfg, "2026/edge")
    cfg.workspace = tmp_path / "my ws; [red]" / ("long-component-" * 8)
    kas_yaml = tmp_path / "my machine.yml"

    done = finish(build_mod._FeedRequest(kas_yaml=kas_yaml, release="2025", channel=None))

    hint = next(line for line in _plain(done.raw).splitlines() if "bakar feed sync" in line)
    words = shlex.split(hint.split("`")[1])
    assert words[words.index("--workspace") + 1] == str(cfg.workspace)
    assert words[-1] == str(kas_yaml)


@pytest.mark.parametrize(
    "case",
    [
        ("machine: qemux86-64\n", "qemux86-64", None, ""),
        ("machine: qemux86-64\n", "qemux86-64", "qemuarm64", "KAS_MACHINE=qemuarm64 "),
        # A stacked overlay or --machine: the configured machine is not the file's.
        ("machine: qemux86-64\n", "qemuarm64", None, "KAS_MACHINE=qemuarm64 "),
        ("machine: qemuarm64\n", "qemux86-64", "qemuarm64", ""),
        ("header: {}\n", "qemux86-64", None, "KAS_MACHINE=qemux86-64 "),
        ("machine: qemux86-64\n", "qemux86-64", "odd machine;x", "KAS_MACHINE='odd machine;x' "),
    ],
)
def test_the_repeat_hint_carries_a_machine_its_kas_file_does_not_name(
    monkeypatch: pytest.MonkeyPatch, cfg, finish, case
) -> None:
    """The hint names one kas file, so ``feed sync`` would otherwise publish that file's machine."""
    file_text, configured, exported, prefix = case
    monkeypatch.delenv("KAS_MACHINE", raising=False)
    if exported is not None:
        monkeypatch.setenv("KAS_MACHINE", exported)
    cfg.machine = configured
    cfg.kas_yaml.write_text(file_text)
    unreadable = create_autospec(feed_ops.default_release_channel, side_effect=PermissionError("unreadable testdata"))
    monkeypatch.setattr(feed_ops, "default_release_channel", unreadable)

    done = finish(build_mod._FeedRequest(kas_yaml=cfg.kas_yaml, release=None, channel=None))

    assert f"Re-run `{prefix}bakar feed sync --workspace " in done.printed


@pytest.mark.parametrize("sboms", [None, [], [Path("image.spdx.json")]])
def test_the_repeat_hint_says_when_it_does_not_publish_the_inventory(monkeypatch, capsys, cfg, log_stub, sboms) -> None:
    """``bakar feed sync`` has no way to take the inventory, so repeating it drops the SBOM."""
    failing = create_autospec(feed_ops.sync_then_index, side_effect=OSError("disk full"))
    monkeypatch.setattr(feed_ops, "sync_then_index", failing)

    request = build_mod._FeedRequest(kas_yaml=cfg.kas_yaml, release="dev", channel="local")
    build_mod._sync_feed(cfg, log_stub, request, sboms=sboms)

    printed = " ".join(_plain(capsys.readouterr().err).split())
    assert ("will not publish the SBOM inventory" in printed) is bool(sboms)


def test_a_sync_warning_is_printed(publish, finish) -> None:
    """A warning names something the sync left wrong, and no other output repeats it."""
    publish.side_effect = None
    publish.return_value = {
        "snapshot": "20260101T000000Z",
        "machines": ["qemux86-64"],
        "unstaged": [],
        "warnings": ["first \x1b]0;x\x07[red] warning", "second warning"],
    }

    done = finish(build_mod._FeedRequest(kas_yaml=Path("m.yml"), release="dev", channel="local"))

    assert "warning: first ]0;x[red] warning" in done.printed
    assert "warning: second warning" in done.printed
    assert "\x1b]0;" not in done.raw


def test_a_refused_sync_keeps_the_build_successful(publish, finish) -> None:
    reason = "target/qemux86-64: package list is unreadable; nothing was staged"
    publish.side_effect = FeedMergeError(reason)

    done = finish(build_mod._FeedRequest(kas_yaml=Path("m.yml"), release="dev", channel="local"))

    assert f"build succeeded but the feed was not updated: {reason}" in done.printed
    assert done.failures == [reason]


def test_the_refusal_before_the_build_names_flags_of_build(capsys, ready_host, cfg) -> None:
    """``bakar build`` has no ``--release``, so the hint of ``feed sync`` cannot be repeated here."""
    _declare_codename(cfg, "2026/edge")

    printed = _refusal(capsys, cfg, release="2025")

    assert "-> pass --feed-release 2026 --feed-channel edge" in printed
    assert "--release " not in printed
    assert "--channel " not in printed


def test_a_sync_still_requires_package_output(ready_host, cfg) -> None:
    """The default keeps the full check that ``bakar feed sync`` runs."""
    results = feed_ops.preflight_results(cfg, cfg.kas_yaml, release="dev", channel="local")

    assert [r.name for r in feed_ops.feed_preflight.blocking(results)] == ["build output"]


def test_feed_flags_are_discoverable() -> None:
    """A flag absent from --help is a flag nobody finds."""
    from typer.testing import CliRunner

    from bakar.cli import app

    output = _plain(CliRunner().invoke(app, ["build", "--help"]).output)
    assert "--feed" in output
    assert "--feed-release" in output
    assert "--feed-channel" in output


def test_feed_without_a_kas_yaml_is_refused() -> None:
    """Sync stages one build's deploy tree, and the YAML is what names it.

    Exiting 2 beats defaulting to some other form's tree: the wrong tree still
    stages and still renders, so the mistake would surface as a feed quietly
    describing a build the caller did not ask about.
    """
    from typer.testing import CliRunner

    from bakar.cli import app

    result = CliRunner().invoke(app, ["build", "--feed"])
    assert result.exit_code == 2
    # The specific refusal, not merely a mention of the flag: an UNRECOGNISED
    # --feed also exits 2 and also names it, so a substring check on "--feed"
    # passes before the flag exists at all.
    assert "needs a kas YAML" in _plain(result.output)


def test_feed_with_remote_dispatch_is_refused(tmp_path: Path) -> None:
    """The feed would render on the remote, where the next rsync --delete removes it.

    The feed roots are not in RSYNC_EXCLUDES, so a subsequent --on dispatch
    mirrors the local tree over them and takes every retained snapshot with it.
    """
    from typer.testing import CliRunner

    from bakar.cli import app

    yaml = tmp_path / "machine.yml"
    yaml.write_text("header: {}\n")

    result = CliRunner().invoke(app, ["build", str(yaml), "--feed", "--on", "pc2"])
    assert result.exit_code == 2
    assert "cannot be combined with --on" in _plain(result.output)


def test_an_exported_machine_decides_whose_codename_is_read(cfg, monkeypatch: pytest.MonkeyPatch) -> None:
    """``KAS_MACHINE`` overrides the kas files, so older output of the configured machine is not this build's."""
    _declare_codename(cfg, "2024/edge")
    images = cfg.resolved_tmpdir / "deploy" / "images" / "qemuarm64"
    images.mkdir(parents=True)
    (images / "image-qemuarm64.testdata.json").write_text(json.dumps({"DISTRO_CODENAME": "2026/edge"}))
    monkeypatch.setenv("KAS_MACHINE", "qemuarm64")

    assert feed_ops.declared_release_channel(cfg) == ("2026", "edge")


def test_an_exported_machine_is_the_one_checked_before_the_build(
    cfg, ready_host, monkeypatch: pytest.MonkeyPatch
) -> None:
    _declare_codename(cfg, "2024/edge")
    images = cfg.resolved_tmpdir / "deploy" / "images" / "qemuarm64"
    images.mkdir(parents=True)
    (images / "image-qemuarm64.testdata.json").write_text(json.dumps({"DISTRO_CODENAME": "2026/edge"}))
    monkeypatch.setenv("KAS_MACHINE", "qemuarm64")

    request = build_mod._resolve_feed_request(
        cfg, feed=True, dry_run=False, release="2026", channel="edge", clean=False
    )

    assert request is not None
    assert (request.release, request.channel) == ("2026", "edge")
