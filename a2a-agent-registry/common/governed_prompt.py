"""Read an admin-governed system prompt override for this sub-agent.

Until now a sub-agent's prompt was whatever `system_prompt.md` said in the image
it was built from, so changing one meant a redeploy. The orchestrator's prompt has
been editable from the Admin Console since §8.10; the specialists were the part of
the fleet that governance did not reach, which is backwards — a specialist is
exactly what an operator wants to retune without shipping a container.

Resolution mirrors the orchestrator's `load_system_prompt`, over the same three
layers (`shared/config_layers.py`):

    platform override      -> replaces the shipped prompt entirely
    brand override         -> appended, for callers whose token carries that brand
    per-user override      -> appended after the brand's
    none of them           -> the shipped `system_prompt.md`

An admin who writes a platform prompt for a specialist has replaced it, not
annotated it. A brand or user row is only ever an ADDENDUM: on its own it is
appended to the shipped prompt, never substituted for it, or the specialist would
run with a persona note as its entire instructions. A caller with no brand claim
reads no brand's layer at all, which is the least privilege the spec asks for.

`config_layers` is found the way `common/memory.py` finds `memory_actor`: imported
directly when it is already importable (a bundle that carries it next to
`common/`), else from the `shared/` that `deploy.py` copies next to the agent code,
else from the repo checkout. A payload with none of them still answers, with the
platform and user layers only, and says so in the log: a brand persona is the one
layer such a payload cannot name, and guessing its key would be worse.

Failure is soft, in one direction only. If DynamoDB is unreachable the shipped
prompt is used and the request proceeds, because the alternative — refusing to
answer because a governance table was throttled — degrades an agent that has a
perfectly good prompt compiled into it. The inverse (silently ignoring an override
that IS readable) would be a governance hole, so a read that succeeds is always
honoured.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Set on the runtime by deploy.py; absent means prompt governance is not wired up
# for this agent and the shipped prompt is authoritative.
TABLE_ENV = "SKILLS_TABLE_NAME"

# The sort key the Admin Console writes. Keyed by AgentCard name — the one
# identifier the console, the Registry record and this process each derive
# independently. `agent/agent.py` uses the same `__prompt_<type>__` shape with
# "text"/"voice" in the slot.
GLOBAL_SCOPE = "__global__"

_table: Any = None


def _get_table():
    """The skills table, created once per container."""
    global _table
    if _table is None:
        import boto3

        name = os.environ.get(TABLE_ENV, "")
        if not name:
            return None
        _table = boto3.resource(
            "dynamodb", region_name=os.environ.get("AWS_REGION", "us-west-2"),
        ).Table(name)
    return _table


def prompt_sort_key(agent_name: str) -> str:
    return f"__prompt_{agent_name}__"


def _config_layers():
    try:
        import config_layers  # type: ignore

        return config_layers
    except ImportError:
        pass
    for candidate in (
        # Rendered container: shared/ sits next to common/.
        Path(__file__).resolve().parent.parent / "shared",
        # Repo checkout: a2a-agent-registry/common/ -> <root>/shared.
        Path(__file__).resolve().parent.parent.parent / "shared",
    ):
        if candidate.is_dir() and str(candidate) not in sys.path:
            sys.path.insert(0, str(candidate))
    import config_layers  # type: ignore

    return config_layers


def _scopes(brand: str, user_id: str) -> list[str]:
    """The userIds to read, least specific first: platform, brand?, user?."""
    try:
        return _config_layers().scopes(brand, user_id)
    except ImportError as exc:
        logger.warning("config_layers is not importable (%s); reading the platform "
                       "and user prompt layers only, no brand layer", exc)
        return [GLOBAL_SCOPE] + ([user_id] if user_id else [])


def _read_body(table, user_id: str, sk: str) -> str:
    resp = table.get_item(Key={"userId": user_id, "skillName": sk})
    item = resp.get("Item") or {}
    body = item.get("promptBody")
    return body.strip() if isinstance(body, str) else ""


def resolve_system_prompt(agent_name: str, shipped: str,
                          user_id: str | None = None, brand: str | None = None) -> str:
    """The prompt this request should run with.

    `agent_name` is the AgentCard name. `shipped` is the contents of
    `system_prompt.md`. `user_id` is the verified caller's Cognito sub, or None
    for an unauthenticated (prompt-only) agent, in which case no user layer is
    read. `brand` is the verified token's `brand` claim; None or "" reads no brand
    layer.

    Never raises and never returns empty: the caller always gets a usable prompt.
    """
    table = _get_table()
    if table is None:
        return shipped

    sk = prompt_sort_key(agent_name)
    try:
        bodies = [_read_body(table, uid, sk)
                  for uid in _scopes(brand or "", user_id or "")]
    except Exception as exc:  # noqa: BLE001
        # Logged at warning, not error: the request is about to succeed with the
        # shipped prompt, and paging on this would be noise. It IS logged, because
        # "my override isn't taking effect" is otherwise unanswerable.
        logger.warning("prompt override unreadable for %s: %s", agent_name, exc)
        return shipped

    base = bodies[0] or shipped
    return "\n\n".join(p for p in [base, *bodies[1:]] if p)
