"""How a conversation turn is written to, and read back from, short-term memory.

The Strands default (`AgentCoreMemoryConverter`) has three properties that each
cost something on this deployment, all measured 2026-10-03:

1. **A tool result is written as the USER speaking.** Converse puts a `toolResult`
   inside a user-role message, and the default converter keeps that role. Memory's
   built-in extraction is told to extract facts about the user from user turns, so
   a device inventory, a wattage or a PM2.5 reading came back as a "fact about the
   user" (live records: "The user has 12 smart home devices ... ID: living-strip-1,
   22W"). Here a message whose content is tool results is written with role TOOL,
   which the API has always offered and Strands never used. Reading it back is
   unchanged: the role is not used to rebuild the message.

2. **Chinese is stored as `\\uXXXX`.** `json.dumps` escapes non-ASCII by default, so
   every Chinese character the extraction model reads costs six ASCII characters.
   Written with `ensure_ascii=False` instead; `json.loads` reads both.

3. **One bare-string event erases the whole history.** `events_to_messages` runs
   `json.loads` on every conversational event; the voice runtime wrote its
   transcripts as plain strings, so the first voice turn made the restore raise,
   the session manager logged "Failed to list messages" and returned `[]`, and the
   text agent lost every earlier turn for the 30-day life of that event. A bare
   string is read here as a plain text message in its role, which is what it is.
   The voice writer now writes the envelope too (voice_session.py), so new events
   are uniform and old ones still read.

Everything else (blob payloads, empty-text filtering, the size limit) is the base
class's behaviour.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Tuple

from bedrock_agentcore.memory.integrations.strands.bedrock_converter import (
    AgentCoreMemoryConverter,
)
from strands.types.session import SessionMessage

logger = logging.getLogger(__name__)


def payload_role(message: dict) -> str:
    """The event role for one Converse message: `tool` when it carries tool results."""
    content = message.get("content") or []
    if content and all(isinstance(c, dict) and "toolResult" in c for c in content):
        return "tool"
    return message.get("role", "user")


class SmartHomeMemoryConverter(AgentCoreMemoryConverter):
    @staticmethod
    def message_to_payload(session_message: SessionMessage) -> list[Tuple[str, str]]:
        session_dict = session_message.to_dict()
        filtered = AgentCoreMemoryConverter._filter_empty_text(session_dict["message"])
        if not filtered.get("content"):
            return []
        session_dict["message"] = filtered
        return [(json.dumps(session_dict, ensure_ascii=False), payload_role(filtered))]

    @staticmethod
    def events_to_messages(events: list[dict[str, Any]]) -> list[SessionMessage]:
        messages: list[SessionMessage] = []
        for event in reversed(events):
            for item in event.get("payload", []):
                if "conversational" in item:
                    msg = _conversational(item["conversational"])
                    if msg is not None:
                        messages.append(msg)
                elif "blob" in item:
                    # Agent state and oversized messages: the base class's rules.
                    messages.extend(AgentCoreMemoryConverter.events_to_messages(
                        [{"payload": [item]}]))
        return messages


def _conversational(conv: dict) -> SessionMessage | None:
    text = ((conv.get("content") or {}).get("text")) or ""
    try:
        doc = json.loads(text)
        msg = SessionMessage.from_dict(doc) if isinstance(doc, dict) and "message" in doc else None
    except (ValueError, TypeError, KeyError):
        msg = None
    if msg is None:
        # A bare string (see point 3 in the module docstring).
        if not text.strip():
            return None
        role = "assistant" if (conv.get("role") or "").upper() == "ASSISTANT" else "user"
        msg = SessionMessage(message={"role": role, "content": [{"text": text.strip()}]},
                             message_id=0)
    msg.message = AgentCoreMemoryConverter._filter_empty_text(msg.message)
    return msg if msg.message.get("content") else None
