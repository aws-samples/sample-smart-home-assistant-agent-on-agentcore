"""Gateway tools for the knowledge-QA agent, built per request.

One tool, scoped like every other per-user tool: by the caller's Cognito `sub`.
The knowledge base used to scope by EMAIL, and this module passed `caller.email`.
An email is not unique across brands (two brands can each have a user with the
same one), so documents are now owned by sub (shared/kb_scopes.py) and the Gateway's
Cedar binding requires `user_id == principal.id`, the sub. An email here would now
be refused outright, so there is deliberately no email fallback.

The brand is not passed: the kb-query Lambda reads the caller's brand from their
server-side binding, so a request cannot name another brand.
"""

from __future__ import annotations

import logging

from common.gateway_tools import QUERY_KB, GatewaySession

logger = logging.getLogger(__name__)

WANTED = (QUERY_KB,)


def build_tools(caller) -> list:
    """Return this request's tools, scoped to `caller`."""
    try:
        session = GatewaySession(caller, WANTED)
    except RuntimeError as exc:
        logger.error("could not open a gateway session: %s", exc)
        return []

    if not session.has(QUERY_KB):
        logger.warning(
            "sub=%s... is not permitted query_knowledge_base — Cedar policy or "
            "the user's tool permissions", caller.sub[:8])
        return []

    from strands import tool as strands_tool

    @strands_tool
    def query_knowledge_base(query: str) -> str:
        """Search the enterprise knowledge base and return the matching passages
        with their source documents.

        Pass the user's question largely as they asked it, plus the obvious
        keywords — this is a vector search, so a phrase that reads like the target
        document retrieves better than a single word. Search again with different
        wording before concluding something is absent."""
        return session.call(QUERY_KB, {"query": query}, user_id=caller.sub)

    return [query_knowledge_base]
