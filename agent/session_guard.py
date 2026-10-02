"""Bind a runtime session to the first verified user who uses it.

AgentCore Runtime does not tie a `runtimeSessionId` to a user: any valid token for
the pool may invoke, run commands in, or stop any session of the runtime
(measured 2026-10-02 on a CUSTOM_JWT runtime — user B's token worked against user
A's session). The microVM, its process memory and its `/mnt/workspace` volume all
belong to the session id, so a second user who learned the id would be served
from the first user's workspace: their uploaded images, browser screenshots and
charts. The service's guidance is that the application binds sessions to users.

So the first verified `sub` to reach a session owns it, and a different `sub` is
refused. The owner is held in memory (the container serves one session) and in a
marker on the session volume, because the volume outlives the process across a
stop/resume while memory does not. This protects every path that runs our code
(/invocations, /ws). It cannot protect InvokeAgentRuntimeCommand, which runs a
shell in the microVM without entering this process — that is why session ids are
random and never shown to other users (chatbot: loginSessionIdFor).
"""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

_ROOT_ENV = "AGENT_SESSION_ROOT"
_DEFAULT_ROOT = "/mnt/workspace"
MARKER = ".session-owner"

_owner: str | None = None


def _marker_path() -> str | None:
    root = os.environ.get(_ROOT_ENV, _DEFAULT_ROOT)
    return os.path.join(root, MARKER) if os.path.isdir(root) else None


def claim(sub: str) -> bool:
    """True if `sub` owns this session (claiming it if unowned), else False."""
    global _owner
    if not sub:
        return False
    if _owner is None:
        path = _marker_path()
        if path and os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    _owner = fh.read().strip() or None
            except OSError as exc:
                logger.warning("session owner marker unreadable: %s", exc)
        if _owner is None:
            _owner = sub
            if path:
                try:
                    with open(path, "x", encoding="utf-8") as fh:
                        fh.write(sub)
                except FileExistsError:
                    # Lost a race with a concurrent first request; whoever wrote
                    # the marker owns the session.
                    with open(path, encoding="utf-8") as fh:
                        _owner = fh.read().strip() or sub
                except OSError as exc:
                    logger.warning("session owner marker not written: %s", exc)
    if _owner != sub:
        logger.warning("refusing a second user on this session (owner %s..., caller %s...)",
                       _owner[:8], sub[:8])
        return False
    return True


def _reset_for_tests() -> None:
    global _owner
    _owner = None
