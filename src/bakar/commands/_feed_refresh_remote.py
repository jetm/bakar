"""Refresh the delta feed from a build another host ran.

:func:`plan_remote_refresh` decides whether a described build may be published.
It is pure: the description, the pins the local kas file declares and the local
checkout head are arguments, so every refusal is testable without a host or a
file tree, and a refusal raises before anything is pulled or written.

:func:`run_refresh_remote` is the orchestration around it. The refresh lock comes
first, so a second refresh is refused before the host is contacted. It builds
nothing: the host's own build data is described, the described files are pulled
into a private staging directory, and the shared publishing tail
(:func:`bakar.feed.refresh.publish_delta`) swaps the delta in.
"""

from __future__ import annotations

import dataclasses
import functools
import shlex
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from bakar import feed
from bakar.commands._feed_refresh import _warn_of_old_named_delta
from bakar.feed import describe as feed_describe
from bakar.feed import lock as feed_lock
from bakar.feed import ops as feed_ops
from bakar.feed.consolidate import publish_pair_refusal
from bakar.feed.describe import LayerCommit
from bakar.feed.pins import (
    DELIVERED_REPO,
    DeliveredFacts,
    DeliveredVerdict,
    compare_pins,
    describe_refusal,
    judge_delivered,
)
from bakar.feed.refresh import (
    RefreshFailedError,
    RefreshRequest,
    RefreshResult,
    _restore_interrupted_swap,
    check_no_mirror_markers,
    check_stage_root,
    check_typed_pair,
    publish_delta,
    refresh_lock,
    resolve_publish_pair,
)
from bakar.feed.refresh_recipes import rpm_files, split_multiconfig
from bakar.gitutil import run_git
from bakar.release_workspace import ReleaseRoutingError
from bakar.steps import dispatch_ssh, host_copy, kas_pins
from bakar.steps.dispatch_ssh import CaptureTimedOut
from bakar.steps.host_copy_script import HOST_OWN
from bakar.steps.remote_dispatch import preflight_or_report, report_unreachable
from bakar.steps.remote_pull import PullRefused, make_staging, pull_files, validate_description
from bakar.worktree import meta_avocado_checkout

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from bakar.feed.delta import RecipeEntry
    from bakar.feed.describe import BuildDescription
    from bakar.steps.host_copy_script import HostBakar

    type Describe = Callable[[str, str, Sequence[str]], BuildDescription]

_UNTOUCHED = "the previous delta is untouched"
OVERRIDE_FLAG = "--allow-pin-mismatch"
# Hashing a large deploy tree on the host outlasts the default probe timeout.
DESCRIBE_TIMEOUT_SECONDS = 300.0


@dataclass(frozen=True)
class RemotePlan:
    """What a remote refresh will publish: the pair, the entries and how the pins were judged."""

    release: str
    channel: str
    entries: tuple[RecipeEntry, ...]
    observed_layers: Mapping[str, str | None]
    pin_override_used: bool
    warnings: tuple[str, ...]
    notes: tuple[str, ...] = ()


def _refuse(message: str) -> RefreshFailedError:
    return RefreshFailedError(f"{message}; {_UNTOUCHED}")


def _has_package_file(desc: BuildDescription, entry: RecipeEntry) -> bool:
    # RPM file names are <name>-<version>-<release>.<arch>.rpm; matching name and
    # version keeps "hello" from claiming the files of "hello-world".
    prefixes = tuple(f"{pkg}-{entry.pv}-" for pkg in entry.packages)
    return any(f.path.rsplit("/", 1)[-1].startswith(prefixes) for f in desc.files)


def _resolve_pair(desc: BuildDescription, release: str | None, channel: str | None) -> tuple[str, str, tuple[str, ...]]:
    # A malformed typed value is judged first, so it is not reported as a missing or differing option.
    try:
        check_typed_pair(release, channel)
    except RefreshFailedError as exc:
        # The local wording ends "nothing was built"; on this path the build ran earlier, on the host.
        raise _refuse(str(exc).removesuffix("; nothing was built")) from exc
    refusal = publish_pair_refusal(desc.release or None, desc.channel or None, release, channel)
    if refusal is not None:
        raise _refuse(refusal)
    pair_release, pair_channel, warnings = resolve_publish_pair(
        desc.release or None, desc.channel or None, release, channel
    )
    pair = (pair_release, pair_channel)
    for kind, value in zip(("release", "channel"), pair, strict=True):
        # The host's document is untrusted and these values name directories under the delta root.
        if value in (".", "..") or any(ch in (value or "") for ch in "/\\\0"):
            raise _refuse(f"{kind} {value!r} is not a single directory name")
    return pair_release or "", pair_channel or "", warnings


def plan_remote_refresh(
    desc: BuildDescription,
    *,
    recipes: Sequence[str],
    release: str | None,
    channel: str | None,
    declared_pins: Mapping[str, object],
    delivered: DeliveredVerdict,
    allow_pin_mismatch: bool,
) -> RemotePlan:
    """Return the plan for publishing ``desc``, or raise ``RefreshFailedError``."""
    if desc.state != "succeeded":
        code = f" (exit code {desc.exit_code})" if desc.exit_code is not None else ""
        raise _refuse(f"run {desc.run_id} is in state {desc.state}{code}, not succeeded")
    if desc.live:
        raise _refuse(f"run {desc.run_id} is still live: {desc.live_reason}")
    by_recipe = {e.recipe: e for e in desc.entries}
    chosen: list[RecipeEntry] = []
    for recipe in recipes:
        # The host records an ``mc:<multiconfig>:<recipe>`` request under its bare recipe name.
        entry = by_recipe.get(split_multiconfig(recipe)[1])
        if entry is None:
            raise _refuse(f"recipe {recipe} has no recipe-map entry in run {desc.run_id}")
        if not _has_package_file(desc, entry):
            raise _refuse(f"recipe {recipe} has no package file in run {desc.run_id}")
        chosen.append(entry)
    pair_release, pair_channel, pair_warnings = _resolve_pair(desc, release, channel)
    # The recipe map records each entry's release; it must be the one the delta is published under.
    chosen = [dataclasses.replace(entry, release=pair_release) for entry in chosen]
    # The host reports bitbake beside the layer list, never in it, yet kas pins it like a layer.
    observed = desc.layers
    if desc.bitbake_commit is not None and all(layer.repo != "bitbake" for layer in observed):
        observed = (*observed, LayerCommit("bitbake", desc.bitbake_commit))
    report = compare_pins(declared_pins, observed)
    if report.refusals and not allow_pin_mismatch:
        raise _refuse(
            f"the host build does not match the pins the kas file declares: {describe_refusal(report)}. "
            f"Pass {OVERRIDE_FLAG} to publish it anyway"
        )
    warnings = [*desc.warnings, *pair_warnings]
    notes: list[str] = [*desc.notes]
    delivered_overridden = False
    if delivered.kind == "snapshot":
        notes.append(delivered.message)
    elif delivered.kind == "behind":
        warnings.append(delivered.message)
    elif delivered.kind == "unknown":
        if not allow_pin_mismatch:
            raise _refuse(f"{delivered.message}; pass {OVERRIDE_FLAG} to publish it anyway")
        delivered_overridden = True
        warnings.append(delivered.message)
    return RemotePlan(
        release=pair_release,
        channel=pair_channel,
        entries=tuple(chosen),
        observed_layers=report.observed,
        pin_override_used=bool(report.refusals) or delivered_overridden,
        warnings=tuple(warnings),
        notes=tuple(notes),
    )


def _failure_lines(text: str) -> str:
    """The first three lines of a failed command's stderr that are not bakar's own warnings.

    A host config written for another bakar version warns on every start, ahead of
    the reason, and some reasons span more than one line.
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    reason = [line for line in lines if not line.startswith("bakar: warning:")]
    return " ".join((reason or lines)[:3]) or "no output"


def _ssh_describe(
    host: str,
    run_id: str,
    recipes: Sequence[str],
    release: str | None = None,
    *,
    host_bakar: HostBakar = HOST_OWN,
) -> BuildDescription:
    """Run ``bakar feed describe`` on ``host`` and parse its answer, or refuse naming the host.

    ``release`` is the caller's typed release, used by the host only when the build declares none.
    ``host_bakar`` is the bakar that runs there.
    """
    argv = ["bakar", "feed", "describe", run_id]
    for recipe in recipes:
        argv += ["--recipe", recipe]
    if release:
        argv += ["--release", release]
    try:
        result = dispatch_ssh._ssh_bash_capture(
            host, host_bakar.script(shlex.join(argv)), timeout=DESCRIBE_TIMEOUT_SECONDS
        )
    except ValueError as exc:
        raise _refuse(str(exc)) from exc
    if isinstance(result, CaptureTimedOut):
        raise _refuse(f"describing run {run_id} on {host} timed out after {result.timeout:g}s")
    stopped = host_copy.stopped_before_start(result, host_bakar)
    if stopped is not None:
        raise _refuse(stopped)
    stderr = result.stderr or ""
    if result.returncode != 0:
        # An older bakar has no such verb; no --yes overrides that, so it is named apart.
        if "no such command" in stderr.lower():
            raise _refuse(
                f"{host} runs a bakar that lacks `bakar feed describe`; install `uv` on {host}, so that a copy "
                "of this bakar can run there, or update the host's own bakar"
            )
        raise _refuse(f"describing run {run_id} on {host} failed (exit {result.returncode}): {_failure_lines(stderr)}")
    try:
        return feed_describe.parse(result.stdout)
    except feed_describe.DescriptionError as exc:
        raise _refuse(f"{host} returned an unreadable description of run {run_id}: {exc}") from exc


def _local_head(checkout: Path) -> str | None:
    """HEAD of the meta-avocado checkout, or None when git cannot say."""
    out = run_git(["git", "-C", str(checkout), "rev-parse", "HEAD"])
    head = out.stdout.strip() if out is not None and out.returncode == 0 else ""
    return head or None


_SNAPSHOT_SUBJECT = "bakar dispatch snapshot of"


def _git_out(checkout: Path, *args: str) -> str | None:
    out = run_git(["git", "-C", str(checkout), *args])
    if out is None or out.returncode != 0:
        return None
    return out.stdout.strip()


def _delivered_facts(checkout: Path, observed: str | None, local_head: str | None) -> DeliveredFacts:
    """Read what the local checkout knows about the commit the host built; an unreadable fact stays unknown."""
    unknown = DeliveredFacts(observed, local_head, present=False, first_parent=None, snapshot=False, behind=None)
    if observed is None or local_head is None:
        return unknown
    probe = run_git(["git", "-C", str(checkout), "cat-file", "-e", f"{observed}^{{commit}}"])
    if probe is None or probe.returncode != 0:
        return unknown
    subject = _git_out(checkout, "log", "-1", "--format=%s", observed)
    snapshot = subject is not None and subject.startswith(_SNAPSHOT_SUBJECT)
    first_parent = _git_out(checkout, "rev-parse", f"{observed}^1") or None
    base = first_parent if snapshot else observed
    behind = None
    if base is not None and base != local_head:
        ancestor = run_git(["git", "-C", str(checkout), "merge-base", "--is-ancestor", base, local_head])
        if ancestor is not None and ancestor.returncode == 0:
            count = _git_out(checkout, "rev-list", "--count", f"{base}..{local_head}")
            behind = int(count) if count is not None and count.isdigit() else None
    return DeliveredFacts(
        observed, local_head, present=True, first_parent=first_parent, snapshot=snapshot, behind=behind
    )


def _observed_delivered(desc: BuildDescription) -> str | None:
    return next((layer.commit for layer in desc.layers if layer.repo == DELIVERED_REPO), None)


def _declared_pins(kas_yaml: Path, checkout: Path) -> Mapping[str, object]:
    try:
        return kas_pins.probe_pins(kas_yaml, checkout)[1]
    except ReleaseRoutingError as exc:
        raise _refuse(f"cannot read the pins {kas_yaml} declares: {exc}") from exc


def _host_bakar(host: str, *, assume_yes: bool) -> HostBakar:
    """Return the bakar that describes the run on ``host``, installing a missing copy, or refuse."""

    def own_ok(reason: str) -> bool:
        if preflight_or_report(host, assume_yes=assume_yes):
            return True
        dispatch_ssh.console.print(
            f"bakar could not use a copy of itself on {host}: {reason}", markup=False, soft_wrap=True
        )
        return False

    found = host_copy.probe(host)
    if found.state == "unreachable":
        report_unreachable(host, found.reason)
    host_bakar = host_copy.settle(found, own_ok)
    if host_bakar is None:
        raise _refuse(f"the host {host} was refused by the preflight")
    if found.state == "unavailable":
        # A refresh prints no plan that would say it; after a failed install ``settle`` has said it.
        dispatch_ssh.console.print(
            f"bakar: {host} runs its own bakar, because {found.reason}", markup=False, soft_wrap=True
        )
    return host_bakar


def run_refresh_remote(
    req: RefreshRequest,
    *,
    host: str,
    run_id: str,
    allow_pin_mismatch: bool,
    assume_yes: bool,
    requested_release: str | None = None,
    requested_channel: str | None = None,
    requested_base_release: str | None = None,
    requested_base_channel: str | None = None,
    describe: Describe | None = None,
    puller: Callable[..., None] | None = None,
) -> RefreshResult:
    """Replace the delta with the packages of ``run_id`` built on ``host``.

    Order is the contract. The lock and the local guards come before any host
    contact, the pins and the pair are judged before any file is copied, and the
    delta is swapped in last, so a refusal or failure at any step leaves the
    previous delta in place and the staging directory removed. ``req.release``
    and ``req.channel`` are the local defaults; only ``requested_release`` and
    ``requested_channel``, the values the caller explicitly asked for, are held
    against the pair the build declares, and the declared pair replaces them.
    The base pair recorded in the delta is the typed one, else the declared pair.
    """
    recipes = tuple(dict.fromkeys(req.recipes))
    if not recipes:
        raise RefreshFailedError("name at least one recipe to pull; nothing was pulled")
    try:
        feed_lock.validate_timeout()
    except ValueError as exc:
        raise RefreshFailedError(f"{exc}; nothing was pulled") from exc
    with refresh_lock(req.feed_root):
        # No live-build check: a remote refresh reads no local build output.
        for root in (req.delta_root, req.work_root):
            check_stage_root(root, feed_root=req.feed_root, sync_stage_root=req.sync_stage_root)
        # Before any host contact, so that a refusal or a failed pull still leaves a delta to serve.
        _warn_of_old_named_delta(req.delta_root)
        _restore_interrupted_swap(req)
        scripts = feed_ops.scripts_dir(req.kas_yaml)
        if scripts is None:
            raise RefreshFailedError(f"meta-avocado scripts not found for {req.kas_yaml}; nothing was pulled")
        checkout = meta_avocado_checkout(req.kas_yaml)
        if checkout is None:
            raise _refuse(f"no meta-avocado checkout holds {req.kas_yaml}, so its pins cannot be read")
        declared = _declared_pins(req.kas_yaml, checkout)
        host_bakar = _host_bakar(host, assume_yes=assume_yes)
        # Bound once, so that the second describe runs the same bakar as the first.
        describe_host = describe or functools.partial(_ssh_describe, release=requested_release, host_bakar=host_bakar)
        desc = describe_host(host, run_id, recipes)
        plan = plan_remote_refresh(
            desc,
            recipes=recipes,
            release=requested_release,
            channel=requested_channel,
            declared_pins=declared,
            delivered=judge_delivered(_delivered_facts(checkout, _observed_delivered(desc), _local_head(checkout))),
            allow_pin_mismatch=allow_pin_mismatch,
        )
        req = dataclasses.replace(
            req,
            release=plan.release,
            channel=plan.channel,
            base_release=requested_base_release or plan.release,
            base_channel=requested_base_channel or plan.channel,
        )
        for root in (req.delta_root, req.work_root):
            check_no_mirror_markers(feed.channel_root(root, release=req.release, channel=req.channel))
        try:
            validate_description(desc)
            req.work_root.parent.mkdir(parents=True, exist_ok=True)
            staging = make_staging(req.work_root.parent)
        except (PullRefused, OSError) as exc:
            raise _refuse(str(exc)) from exc
        try:
            try:
                (puller or pull_files)(host, desc, staging, describe_again=lambda: describe_host(host, run_id, recipes))
            except PullRefused as exc:
                raise _refuse(str(exc)) from exc
            deploy = staging / "rpm"
            sync, channel_dir = publish_delta(
                req,
                deploy=deploy,
                scripts=scripts,
                own_names=frozenset(pkg for entry in plan.entries for pkg in entry.packages),
                rpms=rpm_files(deploy),
                entries=list(plan.entries),
                recipes=recipes,
                run_id=run_id,
                source={
                    "host": host,
                    "run_id": run_id,
                    "pulled_at": datetime.now(UTC).isoformat(timespec="seconds"),
                    "observed_layers": dict(plan.observed_layers),
                    "pin_override": plan.pin_override_used,
                },
            )
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    return RefreshResult(
        channel_dir=channel_dir,
        run_id=run_id,
        recipes=recipes,
        sync=sync,
        entries=list(plan.entries),
        warnings=plan.warnings,
        notes=plan.notes,
        release=req.release,
        channel=req.channel,
    )
