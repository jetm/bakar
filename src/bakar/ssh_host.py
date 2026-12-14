"""Shared check for a value about to be handed to ssh as its destination.

Standard library only, so any layer may import it.
"""

from __future__ import annotations


def require_ssh_host(host: str, *, what: str = "host") -> str:
    """Return ``host`` unchanged when it is a safe ssh destination, else raise ``ValueError``.

    An alias beginning with ``-`` parses as an ssh option (``-oProxyCommand=...``
    runs a local command), and whitespace or a control character would split or
    corrupt the argument.
    """
    if not host or host.isspace():
        raise ValueError(f"invalid {what} {host!r}: must not be empty")
    if host.startswith("-"):
        raise ValueError(f"invalid {what} {host!r}: must not begin with '-' (it would parse as an ssh option)")
    if any(ch.isspace() for ch in host):
        raise ValueError(f"invalid {what} {host!r}: must not contain whitespace")
    if any(not ch.isprintable() for ch in host):
        raise ValueError(f"invalid {what} {host!r}: must not contain control characters")
    return host
