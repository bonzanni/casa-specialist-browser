"""Which kind of session this process serves.

Casa starts the server of the specialist's own chat session with
`CASA_SESSION_KIND=main`. That one process serves the session and everything it
starts, for as long as the session lives, so several tool calls can be open in
it at once. Every other session has a process of its own that answers one call
at a time. Standard library only.
"""
from __future__ import annotations

import os

ENV_KIND = "CASA_SESSION_KIND"


def in_tree() -> bool:
    """Whether this process serves the specialist's own chat session (read at each call)."""
    return os.environ.get(ENV_KIND) == "main"
