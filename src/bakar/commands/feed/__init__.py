"""bakar feed subcommand - stage, render, serve and prune the local package feed.

Mirrors ``bakar prserv``: verbs over a module, workspace resolved per verb via
``--workspace/-w`` or by walking up from CWD.

``sync`` takes the kas YAML rather than deriving the machine from the workspace,
because the deploy tree a sync stages belongs to one build and the YAML is what
names it. Every other verb addresses the feed itself, which the config already
locates, so the YAML stays optional there - but every verb PRINTS the feed root
it resolved. Without the YAML the workspace comes from a CWD walk, which can land
on a different root than the one a sync used, and a destructive verb planning
against a feed the operator did not mean is not a failure they would otherwise
see.

``gc`` previews by default and needs ``--confirm`` to remove anything. That
asymmetry is deliberate: a retained snapshot costs disk, a wrongly removed pool
entry costs a rebuild.

Library failures are translated here rather than allowed to propagate. The feed
modules raise on a missing scripts checkout and let ``subprocess`` raise on a
failed render, both by design; ``cli.py`` catches neither, so an untranslated
one reaches the user as a traceback.

Importing a submodule registers its verbs, so the import order below is the
order ``bakar feed --help`` lists them in.
"""

from __future__ import annotations

from bakar.commands._app import app
from bakar.commands.feed import _common, deliver, ingest, serve  # noqa: F401

app.add_typer(_common.feed_app, name="feed")
