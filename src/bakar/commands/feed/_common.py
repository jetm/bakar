"""The ``bakar feed`` Typer app, its option aliases and the helpers its verbs share.

The verb modules import from here and never from the package, whose ``__init__``
imports them.
"""

from __future__ import annotations

import contextlib
from collections.abc import Generator
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
from rich.markup import escape

from bakar import feed as feed_mod
from bakar.commands._app import console
from bakar.diagnostics import Status, markup_safe
from bakar.feed import lock as feed_lock
from bakar.feed import ops as feed_ops
from bakar.feed import preflight as feed_preflight

if TYPE_CHECKING:
    from bakar.config import BuildConfig

feed_app = typer.Typer(
    help="Manage the local package feed (doctor/sync/refresh/mirror/import/compose/check/index/serve/stop/status/gc).",
    no_args_is_help=True,
)

KasYamlArgument = Annotated[
    Path,
    typer.Argument(exists=True, help="kas YAML naming the build whose RPMs are staged"),
]

OptionalKasYaml = Annotated[
    Path | None,
    typer.Argument(exists=False, help="Optional kas YAML; selects the build whose feed settings apply"),
]

ReleaseOption = Annotated[str, typer.Option("--release", help="Feed release directory")]
ChannelOption = Annotated[str, typer.Option("--channel", help="Feed channel directory")]
# sync and index (given a kas YAML) default to what the build declares, so None
# means "not given" rather than a value; the other verbs address the feed alone
# and keep the constants above.
InferredReleaseOption = Annotated[
    str | None,
    typer.Option(
        "--release",
        help=f"Feed release directory. Default: the build's declared release; "
        f"{feed_mod.DEFAULT_RELEASE} when it declares none",
        show_default=False,
    ),
]
InferredChannelOption = Annotated[
    str | None,
    typer.Option(
        "--channel",
        help=f"Feed channel directory. Default: the build's declared channel; "
        f"{feed_mod.DEFAULT_CHANNEL} when it declares none",
        show_default=False,
    ),
]
PortOption = Annotated[int, typer.Option("--port", help="Port the static server binds")]
BindOption = Annotated[
    str,
    typer.Option("--bind", help="Interface to bind; the loopback default keeps the feed off the network"),
]

SourceUrlArgument = Annotated[
    str,
    typer.Argument(help="Root URL of a published feed; release and channel are appended"),
]
RepoOption = Annotated[
    list[str] | None,
    typer.Option("--repo", help="Repository path to mirror (repeatable), e.g. sdk/all"),
]
TargetOption = Annotated[
    list[str] | None,
    typer.Option("--target", help="Machine name looked up in the source's targets.json (repeatable)"),
]
MetadataOnlyOption = Annotated[
    bool,
    typer.Option(
        "--metadata-only",
        help="Mirror repository metadata only; no package files are downloaded",
    ),
]
RecipeOption = Annotated[
    list[str] | None,
    typer.Option(
        "--recipe",
        help=(
            "Recipe to build and publish into the delta (repeatable, required); "
            "mc:<multiconfig>:<recipe> names one built in an alternate multiconfig"
        ),
    ),
]
ProjectOption = Annotated[
    Path | None,
    typer.Option(
        "--project",
        help=(
            "avocado project directory the printed repository stanzas are relative to; "
            "required, and the directory must exist"
        ),
    ),
]
ServeOption = Annotated[bool, typer.Option("--serve", help="Serve the delta over HTTP after publishing")]
AdvertiseOption = Annotated[
    str | None,
    typer.Option("--advertise", help="Host printed in the url stanza; defaults to the bound address"),
]
BaseReleaseOption = Annotated[
    str | None,
    typer.Option(
        "--base-release",
        help="Release of the published feed the delta is built against; defaults to the resolved --release",
    ),
]
BaseChannelOption = Annotated[
    str | None,
    typer.Option(
        "--base-channel",
        help="Channel of the published feed the delta is built against; defaults to the resolved --channel",
    ),
]
BaseSnapshotOption = Annotated[
    str | None,
    typer.Option(
        "--base-snapshot",
        help="Snapshot id of the published feed the delta is built against; recorded as null when omitted",
    ),
]
SnapshotOption = Annotated[bool, typer.Option("--snapshot", help="Mint a snapshot, as `feed sync` does")]
RunOption = Annotated[
    bool, typer.Option("--run-avocado", help="Run the printed avocado unlock, install and build commands")
]


@contextlib.contextmanager
def _locked(feed_root: Path) -> Generator[None]:
    """Hold the feed lock for a writer, turning a refusal into a clean exit 1.

    Only acquiring is translated. The body's own failures keep their own
    handling, and an exception raised inside must not be mistaken for the lock
    failing, so the ``with`` is entered by hand rather than around the body.
    """
    stack = contextlib.ExitStack()
    try:
        stack.enter_context(feed_lock.feed_lock(feed_root))
    except feed_lock.FeedLockTimeout as exc:
        console.print(f"feed locked: {exc}", markup=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        console.print(f"cannot lock the feed {feed_root}: {exc}", markup=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc
    except ValueError as exc:
        # A malformed BAKAR_FEED_LOCK_TIMEOUT; the message already names the variable.
        console.print(f"cannot lock the feed {feed_root}: {exc}", markup=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc
    with stack:
        yield


def _report_preflight(results: list) -> bool:
    """Print prerequisite results and return whether any of them blocks.

    Only prints the passing INFO lines and every failure - a wall of green ticks
    on the common path buries the one line that matters.
    """
    blockers = feed_preflight.blocking(results)
    failures = [r for r in results if r.status is Status.FAIL]

    for result in failures:
        console.print(f"{escape(f'[{result.severity}]')} {escape(result.name)}: {markup_safe(result.message)}")
        if result.fix_hint:
            console.print(f"    -> {markup_safe(result.fix_hint)}")

    if blockers:
        console.print(
            f"{len(blockers)} prerequisite(s) missing; nothing was staged. Run `bakar feed doctor` after fixing them."
        )
    return bool(blockers)


def _default_release_channel(cfg: BuildConfig, release: str | None, channel: str | None) -> tuple[str, str]:
    """Fill an omitted release or channel from the build's DISTRO_CODENAME.

    A given flag is kept as given; the preflight cross-check then still blocks a
    pair the build disagrees with. A build declaring no usable codename gets the
    constants, said once, as the preflight's skip message does.
    """
    release, channel, used_constants = feed_ops.default_release_channel(cfg, release, channel)
    if used_constants:
        console.print(f"build declares no usable codename; using {release}/{channel}")
    return release, channel


def _require_index_channel(feed_root: Path, release: str, channel: str) -> Path:
    channel_dir = feed_mod.channel_root(feed_root, release=release, channel=channel)
    if not channel_dir.is_dir():
        # Writing the index would mkdir the channel, so a typo in --channel would
        # otherwise create a new empty one and report "(none rendered yet)" as if
        # the channel were merely unbuilt.
        console.print(f"no such channel: {channel_dir}. Run `bakar feed sync` first, or check --release/--channel.")
        raise typer.Exit(code=1)
    return channel_dir


FromHostOption = Annotated[
    str | None,
    typer.Option(
        "--from",
        help="Pull the packages of a finished remote build from this ssh host instead of building (needs --run)",
    ),
]
RunIdOption = Annotated[
    str | None,
    typer.Option("--run", help="Run id the host printed as `remote run-id` (needs --from)"),
]
AllowPinMismatchOption = Annotated[
    bool,
    typer.Option(
        "--allow-pin-mismatch",
        help="Publish even when the host's layer commits differ from the local kas pins (needs --from)",
    ),
]
RefreshYesOption = Annotated[
    bool,
    typer.Option(
        "--yes",
        "-y",
        help="Run the host's own, different bakar when no copy of this one can be used (needs --from)",
    ),
]

ImportSourceArgument = Annotated[
    Path,
    typer.Argument(exists=True, file_okay=False, help="Directory holding the RPMs to import"),
]
ImportReleaseOption = Annotated[str, typer.Option("--release", help="Feed release directory (required)")]
ImportChannelOption = Annotated[str, typer.Option("--channel", help="Feed channel directory (required)")]
ImportRepoOption = Annotated[str, typer.Option("--repo", help="Repository path to import into: target/<machine>-ext")]
ImportScriptsOption = Annotated[
    Path | None,
    typer.Option("--scripts", help="meta-avocado scripts directory; alternative to a kas YAML"),
]
ImportLabelOption = Annotated[str | None, typer.Option("--label", help="Label recorded for this import")]
ImportLayoutOption = Annotated[
    str,
    typer.Option(
        "--layout",
        help=(
            "Repository layout: pooled (RPMs shared through the channel's _pkgs pool, the default) or "
            "self-contained (RPMs inside the repository, usable as an avocado path: repository)"
        ),
    ),
]

ComposeNameOption = Annotated[
    str, typer.Option("--name", help="Overlay name; the repository lands at <feed>-overlay/<name>")
]
ComposeSourceOption = Annotated[
    list[Path],
    typer.Option(
        "--source",
        exists=True,
        file_okay=False,
        resolve_path=True,
        help="Source channel directory (repeatable, highest priority first); only read",
    ),
]
ComposeAgainstOption = Annotated[
    str | None,
    typer.Option(
        "--against",
        help="Root URL of the public feed to check the overlay against; needs --release, --channel and one --target",
    ),
]
ComposeReleaseOption = Annotated[str | None, typer.Option("--release", help="Public feed release for --against")]
ComposeChannelOption = Annotated[str | None, typer.Option("--channel", help="Public feed channel for --against")]
ComposeTargetOption = Annotated[
    list[str] | None,
    typer.Option("--target", help="Machine whose repositories are taken from the sources (repeatable)"),
]
ComposeStrictOption = Annotated[
    bool,
    typer.Option("--strict", help="With --against, exit 1 when a package is hidden or the report was skipped"),
]

# No default, unlike ReleaseOption and ChannelOption: without them the whole feed is served.
ServeReleaseOption = Annotated[
    str | None, typer.Option("--release", help="Serve only one channel of this release; needs --channel")
]
ServeChannelOption = Annotated[str | None, typer.Option("--channel", help="Serve only this channel; needs --release")]
