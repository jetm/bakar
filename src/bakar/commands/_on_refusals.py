"""Top-level commands that refuse ``--on HOST``, each with the reason.

``bakar.cli.main`` consults this table when Click reports an unknown ``--on``,
so the user reads why the command stays local instead of "No such option".
A group is keyed by its top-level name. ``tests/test_on_refusals.py`` walks the
command tree and fails when a top-level command has neither an ``--on`` option
nor an entry here.
"""

from __future__ import annotations

_DELETES_OR_RUNS_ANY = "it deletes data or runs arbitrary commands, which remote dispatch refuses by design"
_LOCAL_FILES = "it acts on local files or on the machine it runs on"

ON_REFUSALS: dict[str, str] = {
    "shell": "it is interactive",
    "run": "it is interactive",
    "monitor": "it is a live view",
    "clean": _DELETES_OR_RUNS_ANY,
    "clean-cache": _DELETES_OR_RUNS_ANY,
    "clean-recipe": _DELETES_OR_RUNS_ANY,
    "rebuild": _DELETES_OR_RUNS_ANY,
    "lock": _DELETES_OR_RUNS_ANY,
    "stress-parse": _DELETES_OR_RUNS_ANY,
    "sstate-seed": _DELETES_OR_RUNS_ANY,
    "for-all": _DELETES_OR_RUNS_ANY,
    "bitbake-override": _DELETES_OR_RUNS_ANY,
    "gen-kas": _LOCAL_FILES,
    "init": _LOCAL_FILES,
    "setup": _LOCAL_FILES,
    "changelog": _LOCAL_FILES,
    "diff": _LOCAL_FILES,
    "mirror": _LOCAL_FILES,
    "cache": _LOCAL_FILES,
    "cluster-info": _LOCAL_FILES,
    "feed": f"{_LOCAL_FILES}; `feed refresh` has its own `--from HOST` form",
    "presets": _LOCAL_FILES,
    "settings": _LOCAL_FILES,
    "sched-triage": _LOCAL_FILES,
    "hashserv": _LOCAL_FILES,
    "prserv": _LOCAL_FILES,
    "dispatch": "it takes the host as an argument; use `dispatch prune HOST`",
    "prefetch": "it downloads into the host's shared download directory and can run longer than a query's bound",
    "doctor": "it checks and repairs the machine it runs on, and its exit status 2 already means a blocking check",
    "layers": (
        "the bare form reads this machine's layers; use `layers inspect KAS --on HOST` or `layers status KAS --on HOST`"
    ),
}


def on_refusal_message(command: str) -> str | None:
    """The one-line refusal for ``command --on``, or None when the table has no entry."""
    reason = ON_REFUSALS.get(command)
    if reason is None:
        return None
    return f"{command} stays local: {reason}"
