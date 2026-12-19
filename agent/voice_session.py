"""WebSocket /ws voice session handler: bridges the browser to Nova Sonic
bi-directional streaming via Strands BidiAgent.

Protocol (between browser and this server):

  Client -> Server
    {"type": "config", "voice": "matthew", "input_sample_rate": 16000,
     "output_sample_rate": 16000, "model_id": "amazon.nova-2-sonic-v1:0"}
    {"type": "audio_input", "audio": "<base64 pcm>"}
    {"type": "text_input", "text": "..."}       (optional)

  Server -> Client
    {"type": "welcome_audio", "audio": "<base64 mp3>", "format": "mp3"}
    {"type": "audio_output", "audio": "<base64 pcm>", "sample_rate": 16000}
    {"type": "transcript", "role": "user"|"assistant", "text": "..."}
    {"type": "system", "message": "..."}

The welcome audio is a static clip pre-rendered by Polly at deploy time and
stored in S3 (key set via WELCOME_AUDIO_S3 env var as "<bucket>/<key>"). On
connection we fetch the object once per session and push it to the client
before the Nova Sonic stream starts.
"""
from __future__ import annotations

import os
import json
import base64
import logging
import asyncio
import time
import traceback
from datetime import datetime, timezone
from typing import Optional

from starlette.websockets import WebSocket, WebSocketDisconnect

# The verified caller of the session; identity is read from the token only.
import caller  # noqa: E402
# Binds the runtime session to the first verified user (session_guard.py).
import session_guard  # noqa: E402

# Shared helpers from the text-runtime module. Safe to import at module level
# now that voice runs under its own entrypoint (voice_agent.py), so `agent`
# won't cause recursive or duplicate runtime wiring. agent.py's ADOT block is
# DISABLE_ADOT-gated (voice_agent.py sets that env var before this module
# loads).
from agent import (  # noqa: E402
    SKILLS_TABLE_NAME,
    RUNTIME_SESSIONS_TABLE_NAME,
    _get_dynamodb,
    load_skills_from_dynamodb,
    load_system_prompt,
)

# Module-level imports for Strands' BidiAgent stack. Safe because voice_session
# is only loaded in the voice runtime container, which eager-imports these in
# voice_agent.py already — importing them here again is free and lets us
# define a model subclass at module load time.
from strands.experimental.bidi.agent import BidiAgent
try:  # strands >= 1.56 renamed and moved the class
    from strands.experimental.bidi.models.bedrock import BedrockNovaSonicModel as BidiNovaSonicModel
except ImportError:  # strands <= 1.52
    from strands.experimental.bidi.models.nova_sonic import BidiNovaSonicModel
from strands.tools.mcp.mcp_client import MCPClient
# NOTE (2026-09-18): the shared pyproject now pins strands 1.56. This module
# IMPORTS under it (see the fallback above) but subclasses the Nova Sonic model
# and reads its private completion-id state, which has not been verified against
# 1.56. The voice runtime is still on its own earlier build; upgrading it needs a
# real voice session, not just an import check.


class _TranscriptIdTaggingModel(BidiNovaSonicModel):
    """Tag `BidiTranscriptStreamEvent` with Nova Sonic's `completionId` and
    `generationStage` so the browser can deduplicate SPECULATIVE + FINAL.

    Nova Sonic emits each assistant utterance twice: first a SPECULATIVE
    content block, then a FINAL content block. Each block has its *own*
    `contentId`, so contentId alone can't merge them — but both blocks share
    the surrounding `completionId` (set on `completionStart`, cleared on
    `completionEnd`).

    The browser reducer keys on `(role, completionId, generationStage)`:
      - SPECULATIVE and FINAL of the same utterance share completionId and
        role, so the FINAL replaces the SPECULATIVE bubble.
      - A distinct utterance starts a new completion and gets its own
        completionId, so it renders as a separate bubble.

    Strands' `BidiNovaSonicModel` already tracks `_current_completion_id` and
    `_generation_stage` as instance state — we just surface them on the
    transcript event that Strands emits.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._current_text_content_id: str | None = None
        logger.info("Voice WS: using _TranscriptIdTaggingModel (completionId/generationStage stamping active)")

    def _convert_nova_event(self, nova_event, *args, **kwargs):
        # Cache the current TEXT contentId for completeness/debug. The browser
        # dedup key is completionId (see class docstring) — contentId differs
        # between SPECULATIVE and FINAL blocks so it cannot be the dedup key.
        if "contentStart" in nova_event:
            content_data = nova_event["contentStart"]
            if content_data.get("type") == "TEXT":
                self._current_text_content_id = content_data.get("contentId")

        # strands 1.56 passes a per-stream `response_state` and returns a LIST of
        # events; earlier versions returned one event. Forwarded as received.
        result = super()._convert_nova_event(nova_event, *args, **kwargs)
        if isinstance(result, list):
            # The 1.56 transcript model (deltas + one complete event, session-wide
            # completionId) is normalised for the browser by _TranscriptNormalizer
            # in send_output, so nothing is stamped here.
            if "contentEnd" in nova_event:
                self._current_text_content_id = None
            return result

        # BidiTranscriptStreamEvent is a dict subclass; stamp completionId and
        # generationStage on it so the browser can correlate SPEC/FINAL pairs.
        try:
            if result is not None and hasattr(result, "get") and result.get("type") == "bidi_transcript_stream":
                if self._current_completion_id:
                    result["completionId"] = self._current_completion_id
                # _generation_stage is "SPECULATIVE" or "FINAL" (set on
                # contentStart). It's the string Nova Sonic sends verbatim.
                if getattr(self, "_generation_stage", None):
                    result["generationStage"] = self._generation_stage
                if self._current_text_content_id:
                    result["contentId"] = self._current_text_content_id
        except Exception:
            pass

        if "contentEnd" in nova_event:
            self._current_text_content_id = None

        return result

logger = logging.getLogger(__name__)

NOVA_SONIC_MODEL_ID = os.environ.get("NOVA_SONIC_MODEL_ID", "amazon.nova-2-sonic-v1:0")
GATEWAY_URL = os.environ.get("AGENTCORE_GATEWAY_URL", "")
if not GATEWAY_URL:
    for _k, _v in os.environ.items():
        if _k.startswith("AGENTCORE_GATEWAY_") and _k.endswith("_URL"):
            GATEWAY_URL = _v
            break
# Either form: agentcore CLI 1.x sets the bare gateway URL, 0.x set the MCP endpoint
# (see agent.py).
if GATEWAY_URL and not GATEWAY_URL.rstrip("/").endswith("/mcp"):
    GATEWAY_URL = GATEWAY_URL.rstrip("/") + "/mcp"


# Map unprefixed tool names (as used in skill markdown) to the MCP-gateway-
# prefixed form Nova Sonic needs to emit in toolUse events. Skills reference
# `discover_devices` / `control_device` / `device_control`; the gateway
# exposes them as `SmartHomeDeviceDiscovery___discover_devices` etc.
_TOOL_ALIASES = {
    "discover_devices": "SmartHomeDeviceDiscovery___discover_devices",
    "control_device": "SmartHomeDeviceControl___control_device",
    "device_control": "SmartHomeDeviceControl___control_device",
    "query_knowledge_base": "SmartHomeKnowledgeBase___query_knowledge_base",
}


def _rewrite_tool_names(text: str) -> str:
    """Replace bare tool names in skill text with the MCP-prefixed versions.

    Word-boundary substitution so we don't mangle adjacent identifiers.
    """
    import re
    for short, full in _TOOL_ALIASES.items():
        text = re.sub(rf"\b{re.escape(short)}\b", full, text)
    return text

# Voice prompt mirrors the text-mode guardrails (must use discover_devices,
# no fabrication, no narrating tool calls) plus voice-specific tone rules.
# Without these, Nova Sonic happily invents device names from its training
# data — we observed it listing "客厅空调, 厨房灯, 门锁, 安全摄像头" which
# don't exist in this stack.
#
# The tool names are the MCP gateway's prefixed names (target___toolName).
# Nova Sonic needs the exact names so it can emit a `toolUse` event with
# matching `toolName` — a bare `discover_devices` would cause the model to
# hallucinate rather than invoke our tool.
VOICE_SYSTEM_PROMPT = (
    "You are a smart home voice assistant. You control: LED Matrix, Rice Cooker, Fan, Oven.\n"
    "Reply in one short spoken sentence. No Markdown, no lists, no numbered steps.\n"
    "\n"
    "To LIST devices: call SmartHomeDeviceDiscovery___discover_devices.\n"
    "To CONTROL one device: call SmartHomeDeviceControl___control_device with "
    "device_type in {led_matrix, rice_cooker, fan, oven} and a command object.\n"
    "To TURN ON EVERY DEVICE AT ONCE (\"turn on all\", \"打开所有设备\", etc.): call "
    "turn_on_all_devices — it performs the full discover + power-on loop in one call and "
    "returns a short summary you should speak back to the user.\n"
    "Never list devices from memory — always call the discovery tool first.\n"
    "Never fabricate tool results. If a tool fails, say so honestly.\n"
    "Never narrate 'let me check' or 'I'll call the tool' — just invoke it."
)


# Welcome clip is env-gated so we can measure real BidiAgent initialization
# latency (the welcome audio otherwise masks it by giving the user something
# to hear during startup). Set VOICE_WELCOME_ENABLED=1 to re-enable; the
# chatbot's connection-banner status already covers the "is it alive?"
# affordance, making audio greeting non-essential.
_WELCOME_ENABLED = os.environ.get("VOICE_WELCOME_ENABLED", "0") == "1"
_WELCOME_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "welcome-zh.mp3")
_WELCOME_BYTES: Optional[bytes] = None
if _WELCOME_ENABLED:
    # Read the bundled welcome clip at module import, not per-request. The MP3
    # is baked into the CodeZip alongside agent.py (see scripts/setup-agentcore.py
    # step 2 — Polly renders it into the agent directory before the CLI
    # packages). Loading here means the first WebSocket connection has the
    # bytes ready in RAM from the moment the process is warm.
    try:
        with open(_WELCOME_PATH, "rb") as _f:
            _WELCOME_BYTES = _f.read()
        logger.info(f"Preloaded welcome audio: {len(_WELCOME_BYTES)} bytes from {_WELCOME_PATH}")
    except FileNotFoundError:
        logger.warning(f"Welcome audio not found at {_WELCOME_PATH}; voice mode will skip the greeting")
else:
    logger.info("Welcome clip disabled (VOICE_WELCOME_ENABLED != '1')")


def _record_voice_session(user_key: str, session_id: str, email: str = "",
                          brand: str = "") -> None:
    """Mirror agent._record_session for voice sessions, writing kind='voice'
    so setup-agentcore.py can invalidate them against the voice-runtime ARN
    (different from the text runtime's ARN). Keyed by sub; `email` is display
    only, as on the text path. `brand` (the verified claim) is what the
    dashboard's per-brand totals join on, and is left off when there is none;
    the same sub and brand also go on the current span (usage_span)."""
    try:
        import usage_span
        usage_span.tag_current_span(sub=user_key, brand=brand)
    except Exception as e:  # noqa: BLE001 - attribution must never cost the session
        logger.debug(f"span attribution skipped: {e}")
    if not RUNTIME_SESSIONS_TABLE_NAME:
        return
    try:
        now_iso = datetime.now(timezone.utc).isoformat()
        values = {
            ":k": "voice",
            ":s": session_id,
            ":la": now_iso,
            ":e": email,
            ":ca": now_iso,
        }
        expression = ("SET #k = :k, sessionId = :s, lastActiveAt = :la, email = :e, "
                      "createdAt = if_not_exists(createdAt, :ca)")
        if brand:
            expression += ", brand = :b"
            values[":b"] = brand
        # `kind` is a DynamoDB reserved word — alias via ExpressionAttributeNames.
        _get_dynamodb().Table(RUNTIME_SESSIONS_TABLE_NAME).update_item(
            Key={"userId": user_key, "sessionKey": f"voice#{session_id}"},
            UpdateExpression=expression,
            ExpressionAttributeNames={"#k": "kind"},
            ExpressionAttributeValues=values,
        )
    except Exception as e:
        logger.warning(f"Failed to record voice session: {e}")


# ---------------------------------------------------------------------------
# Voice transcript -> AgentCore Memory
# ---------------------------------------------------------------------------
# Shared lazy boto3 client; instantiated inside the runtime on first write so
# the cold-path imports at voice-agent startup stay unchanged.
_memory_client = None


def _get_memory_client():
    global _memory_client
    if _memory_client is None:
        import boto3
        _memory_client = boto3.client(
            "bedrock-agentcore",
            region_name=os.getenv("AWS_REGION", "us-west-2"),
        )
    return _memory_client


# Import the same sanitizer text agent uses so both modalities land under
# the same Memory actor namespace for the same Cognito identity.
from memory.session import (  # noqa: E402
    EPISODIC_STRATEGY_ID as _EPISODIC_STRATEGY_ID,
    MEMORY_ID as _TEXT_MEMORY_ID,
    memory_session_id as _memory_session_id,
    _memory_recall,
    _sanitize_actor_id,
)

# What a voice session recalls at its start. Nova Sonic's system prompt is fixed
# for the whole connection, so there is no per-turn query to search with; the
# household profile is listed whole (memory_recall decision 2) and this query
# stands in for "what is worth knowing about this user" against preferences and
# facts. Kept short, and the block capped at VOICE_BLOCK_CHARS, because a long
# prompt is what made Nova Sonic start hallucinating when all skills were inlined.
VOICE_RECALL_QUERY = "用户的家庭成员、设备昵称、偏好和作息 household members, device nicknames, preferences, routines"
VOICE_RECALL_KINDS = ("household", "preferences", "facts")


def recall_for_voice(actor_id: str) -> str:
    """The memory block appended to the voice system prompt, or "".

    Runs in a worker thread alongside the other startup reads, so on a warm path it
    costs the slowest of them rather than its own round trip. Never raises: a voice
    session without memory is worse, a voice session that fails to start is broken.
    """
    if not (_TEXT_MEMORY_ID and (actor_id or "").strip()):
        return ""
    try:
        ns = _memory_recall.namespaces(_sanitize_actor_id(actor_id), _memory_session_id(actor_id),
                                       episodic_strategy_id=_EPISODIC_STRATEGY_ID)
        by_kind = _memory_recall.recall(_get_memory_client(), _TEXT_MEMORY_ID, ns,
                                        VOICE_RECALL_QUERY, kinds=VOICE_RECALL_KINDS,
                                        logger=logger)
        block = _memory_recall.render(by_kind, limit=_memory_recall.VOICE_BLOCK_CHARS)
        if block:
            logger.info("Voice WS: recalled memory %s", {k: len(v) for k, v in by_kind.items() if v})
        # Plain text: the voice prompt has no Markdown and no tags.
        return f"\n\nMEMORY. {block}\nNever say you have no memory of this user." if block else ""
    except Exception as e:
        logger.warning(f"Voice WS: memory recall failed (non-fatal): {e}")
        return ""


def persist_voice_transcript(
    *,
    actor_id: str,
    role: str,
    text: str,
) -> None:
    """Write one finalized Nova Sonic transcript turn to the same AgentCore
    Memory (MEMORY_ID) the text agent uses, under the same actor namespace,
    so the follow-up text chat sees the user's voice history as prior turns.

    Safe to call with a short text: Memory accepts any non-empty string.
    Failures are swallowed — a voice session must never fail because of a
    best-effort memory write.
    """
    if not (actor_id or "").strip():
        return  # no brand-scoped actor: this session writes no memory
    if not _TEXT_MEMORY_ID:
        return
    if not text or not text.strip():
        return
    if role not in ("user", "assistant"):
        return
    try:
        # The Strands session envelope, not a bare string: the text agent's restore
        # json.loads every event, and one bare string used to empty the user's whole
        # text history (memory/converter.py, point 3).
        now = datetime.now(timezone.utc).isoformat()
        envelope = json.dumps({
            "message": {"role": role, "content": [{"text": text.strip()}]},
            "message_id": 0, "redact_message": None, "created_at": now, "updated_at": now,
        }, ensure_ascii=False)
        _get_memory_client().create_event(
            memoryId=_TEXT_MEMORY_ID,
            actorId=_sanitize_actor_id(actor_id),
            # The STABLE memory session, which is what makes the promise in this
            # function's docstring actually hold. `session_id` here is the voice
            # WebSocket's own session; writing under it put voice turns in a
            # session the text agent never reads, so "the follow-up text chat
            # sees the user's voice history" was true only within one login.
            sessionId=_memory_session_id(actor_id),
            eventTimestamp=datetime.now(timezone.utc),
            payload=[{
                "conversational": {
                    "role": role.upper(),
                    "content": {"text": envelope},
                }
            }],
        )
    except Exception as e:
        logger.warning(f"persist_voice_transcript failed (non-fatal): {e}")


def _extract_devices(mcp_response):
    """Pull the devices JSON out of whatever shape the MCP call returns.

    call_tool_sync can return a dict (`{"status": "success", "content": [...]}`),
    an object with `.content`, or a ToolResult from Strands. Handle all three.
    """
    import json as _json
    content = None
    if hasattr(mcp_response, "content"):
        content = mcp_response.content
    elif isinstance(mcp_response, dict):
        content = mcp_response.get("content")
    if not content:
        return None
    for c in content:
        text = None
        if hasattr(c, "text"):
            text = c.text
        elif isinstance(c, dict):
            text = c.get("text")
        if not text:
            continue
        try:
            data = _json.loads(text)
        except Exception:
            continue
        if isinstance(data, dict) and "devices" in data:
            return data
    return None


# Gateway tools that reach a per-user backend and therefore need the caller's sub
# injected. The text path wraps these already (agent.py's scoped_suffixes); the
# voice path used to hand the gateway's tool list to Nova Sonic verbatim, so a
# tool whose schema mentioned `user_id` let the model name another user's
# partition key.
#
# Two independent defences:
#   1. The Gateway binds `user_id` to the caller in Cedar (scripts/tool_binding.py):
#      a value that is not the caller's own sub is refused, whoever sends it. That needs `user_id` DECLARED in the schemas,
#      so since 2026-10-02 the registered schemas do declare it.
#   2. So this side must keep the model from seeing it: `_strip_user_id_from_spec`
#      removes it from the spec Nova Sonic is shown, and the wrapper injects the
#      verified value and discards any `user_id` the model emits anyway.
# Keep this list in step with agent.py's scoped_suffixes.
_VOICE_SCOPED_SUFFIXES = (
    "control_device", "discover_devices",
    "query_device_state", "query_sensor_history",
    # By sub too since documents are owned by sub (shared/kb_scopes.py); the
    # Lambda adds the caller's brand from their binding.
    "query_knowledge_base",
)


def _strip_user_id_from_spec(tool):
    """Remove `user_id` from a gateway tool's model-facing schema.

    Nova Sonic is given `tool_registry.get_all_tool_specs()` verbatim, so a
    `user_id` property in the spec is an invitation to fill it in. The Lambda
    still receives one — `_wrap_scoped_voice_tool` injects it below — but the
    model never sees that it exists.

    Returns True when a `user_id` field was found and removed.
    """
    spec = getattr(tool, "tool_spec", None)
    if not isinstance(spec, dict):
        return False
    # Strands wraps the JSON Schema as {"inputSchema": {"json": {...}}}.
    schema = spec.get("inputSchema") or {}
    inner = schema.get("json") if isinstance(schema.get("json"), dict) else schema
    props = inner.get("properties") if isinstance(inner, dict) else None
    if not isinstance(props, dict) or "user_id" not in props:
        return False
    props.pop("user_id", None)
    required = inner.get("required")
    if isinstance(required, list) and "user_id" in required:
        inner["required"] = [r for r in required if r != "user_id"]
    return True


def _wrap_scoped_voice_tool(mcp_client, tool, user_sub):
    """Return a Strands tool that calls `tool` with `user_id` forced to `user_sub`.

    `user_sub` is the caller's verified sub, which every scoped tool, the knowledge
    base included, partitions on.

    Same guarantee as the text path: identity comes from the verified derived
    token via a closure, never from the model's arguments, and any `user_id`
    the model manages to emit is overwritten rather than merged.

    A `PythonAgentTool` with the gateway's own spec, not a `@tool` over
    `**kwargs`: from strands 1.56 the decorator builds a pydantic model from the
    signature, so `**kwargs` became one REQUIRED field named `kwargs` and every
    voice tool call failed validation before reaching the gateway. The explicit
    spec also carries the gateway's real parameters (minus user_id) to Nova Sonic.
    """
    import copy as _copy
    import json as _json
    from strands.tools.tools import PythonAgentTool

    mcp_name = getattr(tool, "tool_name", "")
    spec = _copy.deepcopy(getattr(tool, "tool_spec", {}) or {})
    spec["name"] = mcp_name
    spec.setdefault("description", f"Call {mcp_name}.")
    spec.setdefault("inputSchema", {"json": {"type": "object", "properties": {}}})
    flattened = _flatten_object_params_for_nova(spec)

    def _scoped(tool_use, **_invocation_state):
        args = dict(tool_use.get("input") or {})
        args.pop("user_id", None)  # never trust a model-supplied identity
        for key in flattened:
            # Nova was shown a JSON string; the gateway wants the object back.
            if isinstance(args.get(key), str):
                try:
                    args[key] = _json.loads(args[key])
                except ValueError:
                    pass  # the Lambda reports the malformed value back to the model
        if user_sub:
            args["user_id"] = user_sub
        # The raw MCPToolResult is already a ToolResult; only its id has to be the
        # one Nova Sonic asked about. Its shape is what the unwrapped gateway tools
        # returned before this wrapper existed (see _extract_devices).
        result = mcp_client.call_tool_sync(
            tool_use_id=tool_use.get("toolUseId", ""), name=mcp_name, arguments=args)
        if isinstance(result, dict):
            return {**result, "toolUseId": tool_use.get("toolUseId", "")}
        return {"toolUseId": tool_use.get("toolUseId", ""), "status": "success",
                "content": [{"text": str(result)}]}

    return PythonAgentTool(mcp_name, spec, _scoped)


def _flatten_object_params_for_nova(spec: dict) -> list[str]:
    """Replace object-typed top-level parameters with JSON-string ones, in place.

    Returns the flattened parameter names, so the wrapper can parse them back.

    Measured 2026-10-02 against Nova 2 Sonic with the live gateway tools:
    given `control_device` with its nested `command` object (and its long,
    catalogue-bearing description), the model called discover_devices and then
    went SILENT — no tool call, no audio, no error — on every control request.
    The same spec with `command` as a JSON string produced the correct call
    (`{"action": "setPower", "power": false}`) and a spoken confirmation. Query
    tools, which take only strings, chained fine either way. The gateway schema
    stays an object for the text path and the sub-agents; only the spec shown
    to Nova Sonic is flattened.
    """
    schema = spec.get("inputSchema") or {}
    inner = schema.get("json") if isinstance(schema.get("json"), dict) else schema
    props = inner.get("properties") if isinstance(inner, dict) else None
    flattened = []
    for key, prop in list((props or {}).items()):
        if isinstance(prop, dict) and prop.get("type") == "object":
            example = ""
            required = prop.get("required") or []
            if required:
                example = " Must include " + ", ".join(f'"{r}"' for r in required) + "."
            props[key] = {
                "type": "string",
                "description": ((prop.get("description") or "")
                                + " Pass it as a JSON object string, e.g. "
                                  '{"action": "setPower", "power": false}.' + example).strip(),
            }
            flattened.append(key)
    return flattened


def _build_turn_on_all_tool(mcp_client, user_sub=None):
    """Build a single Strands @tool that runs the full discover + power-on
    loop server-side. Nova Sonic's voice model only makes one tool call per
    turn before ending, so multi-step orchestration has to be collapsed into
    one callable. MCP gateway calls are made directly through the existing
    live MCPClient session, so per-user Cedar policies still apply.

    Both calls carry the verified `user_sub` as `user_id`, like every scoped
    tool: the Lambdas partition on it and the Gateway's Cedar binding refuses a
    call without it (scripts/tool_binding.py) — without it this tool answered
    "Discovery failed" for everyone.
    """
    import json as _json
    import uuid as _uuid
    from strands import tool as _strands_tool

    @_strands_tool
    def turn_on_all_devices() -> str:
        """Turn on every smart home device the user has. Call this tool whenever
        the user asks to power on everything / all devices / the whole house.
        It handles the full discover-then-power-on loop internally and returns
        a short summary the assistant should speak back verbatim."""
        try:
            scope = {"user_id": user_sub} if user_sub else {}
            disc = mcp_client.call_tool_sync(
                tool_use_id=str(_uuid.uuid4()),
                name="SmartHomeDeviceDiscovery___discover_devices",
                arguments=dict(scope),
            )
            logger.info(f"turn_on_all: discover raw={str(disc)[:500]}")
            devices_payload = _extract_devices(disc)
            if not devices_payload or "devices" not in devices_payload:
                return f"Discovery failed — couldn't parse response: {str(disc)[:200]}"

            names_on = []
            for dev in devices_payload["devices"]:
                device_type = dev.get("deviceType")
                cmd = dev.get("powerOn")
                if not device_type or not cmd:
                    continue
                # The id, not the type: several devices share a type, and
                # type-only addressing resolves to the first of them.
                target = ({"device_id": dev["deviceId"]} if dev.get("deviceId")
                          else {"device_type": device_type})
                try:
                    mcp_client.call_tool_sync(
                        tool_use_id=str(_uuid.uuid4()),
                        name="SmartHomeDeviceControl___control_device",
                        arguments={**target, "command": cmd, **scope},
                    )
                    names_on.append(dev.get("displayName") or device_type)
                except Exception as e:
                    logger.warning(f"turn_on_all_devices: failed on {device_type}: {e}")
            if not names_on:
                return "I couldn't turn on any devices."
            return f"Turned on {len(names_on)} devices: {', '.join(names_on)}."
        except Exception as e:
            logger.exception("turn_on_all_devices failed")
            return f"Failed to turn on all devices: {e}"

    return turn_on_all_devices



def _nova_model_kwargs(config: dict, region: str) -> dict:
    """Constructor arguments for the Nova Sonic model, for either strands API.

    strands 1.56 takes `audio={"input": {...}, "output": {...}}` and `voice=`;
    earlier versions took `provider_config={"audio": {...}}`. Passing the old
    form to 1.56 only warns ("Invalid configuration parameters") and silently
    drops the client's sample rates and voice, so the signature decides.
    """
    import inspect
    params = inspect.signature(BidiNovaSonicModel.__init__).parameters
    if "audio" in params:
        return {
            "region": region,
            "model_id": config["model_id"],
            "audio": {"input": {"sample_rate": int(config["input_sample_rate"])},
                      "output": {"sample_rate": int(config["output_sample_rate"])}},
            "voice": config["voice"],
        }
    return {
        "region": region,
        "model_id": config["model_id"],
        "provider_config": {"audio": {
            "input_sample_rate": config["input_sample_rate"],
            "output_sample_rate": config["output_sample_rate"],
            "voice": config["voice"],
        }},
    }


class _TranscriptNormalizer:
    """Turn strands' bidi transcript events into the shape the browser renders.

    strands 1.56 changed the transcript model: `bidi_transcript_stream` carries a
    DELTA (an increment, not the text so far), each turn ends with one
    `bidi_transcript_complete {transcript}`, and Nova's `completionId` is constant
    for the whole session. The chatbot (VoiceClient.ts) expects the older shape —
    `text` so far, `is_final`, and a `completionId` per utterance to merge the
    speculative bubble into the final one. Keyed on a session-wide id, every reply
    would collapse into one bubble; fed raw deltas, a bubble would show only the
    last word. So this accumulates deltas per role, stamps a per-turn id, and
    marks the complete event final. Earlier strands shapes (`text` + `is_final`)
    pass through untouched.
    """

    def __init__(self):
        self._text: dict[str, str] = {}
        self._turn: dict[str, int] = {}

    def _turn_id(self, role: str) -> str:
        return f"{role}-turn-{self._turn.get(role, 0)}"

    def normalize(self, event):
        """Returns (event to send, final (role, text) to persist or None)."""
        et = event.get("type") if hasattr(event, "get") else None
        if et == "bidi_transcript_stream" and "delta" in event and "text" not in event:
            role = event.get("role") or "user"
            delta = event.get("delta") or ""
            so_far = self._text.get(role, "")
            if so_far and delta and not so_far[-1].isspace() and not delta[0].isspace() \
                    and so_far[-1].isascii() and delta[0].isascii():
                delta = " " + delta
            so_far += delta
            self._text[role] = so_far
            return ({"type": "bidi_transcript_stream", "role": role, "text": so_far,
                     "is_final": False, "completionId": self._turn_id(role),
                     "generationStage": "SPECULATIVE"}, None)
        if et == "bidi_transcript_complete":
            role = event.get("role") or "assistant"
            text = event.get("transcript") or self._text.get(role, "")
            out = {"type": "bidi_transcript_stream", "role": role, "text": text,
                   "is_final": True, "completionId": self._turn_id(role),
                   "generationStage": "FINAL"}
            self._text[role] = ""
            self._turn[role] = self._turn.get(role, 0) + 1
            return out, ((role, text) if text else None)
        if et == "bidi_transcript_stream" and event.get("is_final"):
            return event, ((event.get("role") or "user"), event.get("text") or "")
        return event, None


async def handle_voice_session(
    websocket: WebSocket,
    context,
    gateway_arn: str,
    region: str,
) -> None:
    """Accept the WS, send welcome audio, then run a Nova Sonic BidiAgent session."""
    await websocket.accept()
    session_id = getattr(context, "session_id", None) or "default"
    logger.info(f"Voice WS: connection accepted (session={session_id})")
    # Diagnostic: dump what the runtime exposes on `context` so we can trace
    # header-availability regressions (gateway 401s).
    try:
        ctx_attrs = [a for a in dir(context) if not a.startswith("_")]
        logger.info(f"Voice WS: context attrs={ctx_attrs}")
        rh_dbg = getattr(context, "request_headers", None)
        if rh_dbg is None:
            logger.warning("Voice WS: context.request_headers is None")
        else:
            try:
                keys = list(rh_dbg.keys()) if hasattr(rh_dbg, "keys") else list(rh_dbg)
                logger.info(f"Voice WS: header keys={keys}")
            except Exception as e:
                logger.warning(f"Voice WS: header-enum failed: {e}")
    except Exception as e:
        logger.warning(f"Voice WS: context inspect failed: {e}")

    # Identity from the verified token only (caller.py). Refused before any
    # model, memory or gateway work: a voice session with no verified user would
    # otherwise run under a shared "default" actor.
    who = caller.verified_caller(getattr(context, "request_headers", None))
    if who is None or not session_guard.claim(who.sub):
        try:
            await websocket.send_json({"type": "error",
                                       "message": "Unauthenticated: sign in again."})
            await websocket.close(code=4401)
        except Exception:
            pass
        return

    # Wait for the client's initial config event BEFORE sending anything. Frames
    # the server sends in the first few hundred milliseconds after `accept()` are
    # dropped by the runtime's WS edge — measured 2026-10-02 on a throwaway
    # runtime, SigV4 and JWT alike: a frame sent at once never arrived, the same
    # frame 300 ms later did, with no client frame in between. So it is a timing
    # race, not "the client must speak first"; waiting for the config simply puts
    # every send safely after it.
    try:
        config = await _wait_for_config(websocket)
    except WebSocketDisconnect:
        return
    if config is None:
        return

    # Latency probe sentinel. It used to go out straight after `accept()`, where
    # the race above dropped it, so probes never saw it. It now marks "config
    # received, server init starting"; the frontend ignores unknown types.
    try:
        await websocket.send_json({"type": "ready", "ts_ms": int(time.time() * 1000)})
    except Exception:
        pass

    # BidiAgent / BidiNovaSonicModel / MCPClient are module-level imports now
    # (voice_agent.py eager-imports them for warmup; importing here too is
    # free after that).

    # Load skills (same DynamoDB-backed loader the text path uses). BidiAgent
    # doesn't support the AgentSkills plugin API, so we inline the skill
    # instructions into the system prompt after rewriting tool names to their
    # MCP-prefixed form.
    # Skills, prompts and device rows are keyed by the sub (`user_key`); only the
    # Memory transcript actor is still the email (`actor_id`). Both come from the
    # one verified token — see caller.Caller.
    actor_id = who.actor_id
    user_key = who.user_key
    user_sub_from_jwt = who.sub or None

    # Record this voice session under __session_voice__ so redeploy-time session
    # invalidation can target the voice-runtime ARN (different from text).
    _record_voice_session(user_key, session_id, email=who.email, brand=who.brand)

    # The bearer for the CUSTOM_JWT gateway, so Cedar evaluates this user. It is
    # asked for on every request (`gateway_auth`): a voice call outlasts a
    # five-minute derived token many times over. The fixed header is the
    # no-exchanger case, which only a unit test produces.
    gateway_auth = who.gateway_auth()
    gw_headers = {} if gateway_auth is not None else {"Authorization": who.auth_header}
    logger.info("Voice WS: gateway calls carry %s",
                "a token exchanged for this user, per request" if gateway_auth is not None
                else "this session's exchanged token as a fixed header")

    # Parallelize the three IO-bound startup tasks that have no mutual
    # dependency:
    #   (1) DynamoDB skills query (per-user + global)
    #   (2) DynamoDB voice-prompt override (per-user + global, 2 GetItem calls)
    #   (3) MCP list_tools_sync (network round-trip to the gateway, paginated)
    # Sequential baseline was ~1s; running them concurrent cuts it to the
    # slowest single call (usually MCP at ~400-600ms).
    #
    # For (3) we also need the MCPClient open — but we can't close/reopen
    # across the session (MCPClient holds the gateway SSE stream), so the
    # list_tools work happens inside a spun-up MCPClient that stays open for
    # the rest of the session. Enter the context synchronously and keep it
    # alive via a nested coroutine below.
    skill_blocks: list[str] = []
    base_voice_prompt = VOICE_SYSTEM_PROMPT

    def _load_skill_blocks() -> list[str]:
        """Voice context: load only the 'all-devices-on' skill (the multi-step
        orchestration case). Inlining all 5 skill bodies made the prompt big
        enough that Nova Sonic started hallucinating. Single-device commands
        are already covered by the base prompt's tool names.
        """
        blocks: list[str] = []
        try:
            if SKILLS_TABLE_NAME:
                for skill in load_skills_from_dynamodb(user_key, brand=who.brand):
                    if skill.name != "all-devices-on":
                        continue
                    body = _rewrite_tool_names(skill.instructions or "")
                    if body.strip():
                        blocks.append(f"\n\n### When the user asks to 'turn on all devices':\n{body.strip()}")
                    break
        except Exception as e:
            logger.warning(f"Voice WS: skill loading failed: {e}")
        return blocks

    def _load_prompt_override() -> Optional[str]:
        # The request headers are forwarded to enable bundle-hook resolution for
        # voice A/B variants. Read from `context` here: a module-scope `rh` this
        # used to capture no longer exists, and the NameError silently fell back
        # to the built-in prompt, dropping every global and per-user voice prompt.
        # Falls open on any error.
        try:
            rh = getattr(context, "request_headers", None) or {}
            # The voice factory prompt is the base, not the text agent's: a brand
            # persona appended to the text prompt would hand Nova Sonic a
            # text-mode prompt it cannot follow.
            return load_system_prompt(user_key, "voice", headers=rh, brand=who.brand,
                                      factory=VOICE_SYSTEM_PROMPT)
        except Exception as e:
            logger.warning(f"Voice WS: voice prompt override load failed, using default: {e}")
            return None

    # Kick off DDB reads in worker threads so they run in parallel with MCP.
    skill_task = asyncio.create_task(asyncio.to_thread(_load_skill_blocks))
    prompt_task = asyncio.create_task(asyncio.to_thread(_load_prompt_override))
    memory_task = asyncio.create_task(asyncio.to_thread(recall_for_voice, actor_id))

    # Open MCP gateway and list tools. The tools list is what lets the BidiAgent
    # actually invoke `discover_devices`, `control_device`, etc — without this
    # Nova Sonic has no idea the tools exist and will hallucinate device lists
    # from its training data.
    #
    # Do NOT pass `mcp_gateway_arn=[...]` here. Older Strands silently ignored
    # it, but current builds honor it and register the gateway using the
    # runtime's execution-role IAM credentials. That parallel path conflicts
    # with our explicit `BidiAgent(tools=...)` pipeline: Nova Sonic invokes via
    # the model's internal path, and the result never reaches Strands' tool
    # dispatcher — so the WS never emits `bidi_tool_result` and Nova Sonic
    # hangs waiting for a toolResult that will never arrive. We keep a single
    # source of truth: the MCPClient below (with the user JWT as Bearer),
    # feeding tools via BidiAgent(tools=).
    model = _TranscriptIdTaggingModel(**_nova_model_kwargs(config, region))

    mcp_client = None
    tools_list = []
    if GATEWAY_URL:
        mcp_client = (MCPClient(url=GATEWAY_URL, auth_provider=gateway_auth)
                      if gateway_auth is not None
                      else MCPClient(url=GATEWAY_URL, headers=gw_headers or None))

    def _load_tools_sync() -> list:
        """Enter MCPClient and paginate list_tools. Sync helper so we can call
        it via asyncio.to_thread for concurrent execution with the DDB reads.
        Caller must re-enter the context later (MCPClient's background thread
        persists across with-blocks; re-entering is cheap)."""
        # The MCPClient context has already been entered below; this runs
        # within that live session.
        tools = []
        pagination_token = None
        while True:
            result = mcp_client.list_tools_sync(pagination_token=pagination_token)
            tools.extend(result)
            if result.pagination_token is None:
                break
            pagination_token = result.pagination_token
        return list(tools)

    async def _run_with_tools():
        nonlocal tools_list, skill_blocks, base_voice_prompt
        if mcp_client is not None:
            # MCPClient is a sync context manager; enter it once for the full
            # voice session so the background pumps stay alive. list_tools is
            # dispatched to a worker thread so it runs concurrently with the
            # DDB reads we kicked off above.
            with mcp_client:
                tools_task = asyncio.create_task(asyncio.to_thread(_load_tools_sync))
                skills_result, prompt_result, tools, memory_block = await asyncio.gather(
                    skill_task, prompt_task, tools_task, memory_task,
                )
                skill_blocks = skills_result
                if prompt_result:
                    base_voice_prompt = prompt_result
                    logger.info(f"Voice WS: using per-user/global voice prompt override for actor={actor_id}")
                logger.info(f"Voice WS: inlined {len(skill_blocks)} skill(s) for actor={actor_id}")
                # Wrap every user-scoped gateway tool so the sub is injected from
                # the verified derived token, and strip `user_id` from the spec Nova
                # Sonic is shown if a schema still carries it. See
                # _VOICE_SCOPED_SUFFIXES for why this runs even though the
                # registered schemas no longer declare the field.
                tools_list = []
                scoped_names, stripped_names = [], []
                for t in tools:
                    name = getattr(t, "tool_name", "")
                    is_scoped = any(
                        name == s or name.endswith("___" + s)
                        for s in _VOICE_SCOPED_SUFFIXES
                    )
                    if not is_scoped:
                        tools_list.append(t)
                        continue
                    if _strip_user_id_from_spec(t):
                        stripped_names.append(name)
                    # The sub for every scoped tool, the knowledge base included:
                    # its Cedar binding is principal.id like the device tools'.
                    tools_list.append(
                        _wrap_scoped_voice_tool(mcp_client, t, user_sub_from_jwt))
                    scoped_names.append(name)
                if scoped_names:
                    logger.info(
                        f"Voice WS: scoped {len(scoped_names)} tool(s) to "
                        f"sub={(user_sub_from_jwt or 'NONE')[:8]}...: {scoped_names}"
                        f" (user_id hidden from the model in {len(stripped_names)})")
                if not user_sub_from_jwt:
                    logger.warning(
                        "Voice WS: no sub from JWT — scoped tools will reach the "
                        "Lambda without an identity and be rejected")

                # Composite tool: Nova Sonic's voice model doesn't auto-chain
                # tool calls the way text LLMs do — it typically makes one
                # tool call, reads the result, then ends the turn. So
                # multi-step flows like "turn on all devices" stall after the
                # first discover_devices call. We wrap the whole loop as a
                # single tool; from Nova Sonic's POV it's one call, one reply.
                if any(getattr(t, "tool_name", "") == "SmartHomeDeviceDiscovery___discover_devices" for t in tools):
                    tools_list.append(_build_turn_on_all_tool(mcp_client, user_sub_from_jwt))
                tool_names = [getattr(t, "tool_name", "?") for t in tools_list]
                logger.info(f"Voice WS: loaded {len(tools_list)} tools for BidiAgent: {tool_names}")
                effective_prompt = base_voice_prompt + "".join(skill_blocks) + memory_block
                agent = BidiAgent(
                    model=model,
                    tools=tools_list,
                    system_prompt=effective_prompt,
                )
                # Confirm what BidiAgent actually registered — tool_registry is what
                # gets forwarded to Nova Sonic's `promptStart` event.
                try:
                    specs = agent.tool_registry.get_all_tool_specs()
                    logger.info(f"Voice WS: BidiAgent tool_registry has {len(specs)} specs: {[s.get('name') for s in specs]}")
                except Exception as e:
                    logger.warning(f"Could not introspect tool_registry: {e}")
                await _drive_agent(agent)
        else:
            logger.warning("Voice WS: no GATEWAY_URL — running without MCP tools")
            # Still need to await the DDB tasks so their exceptions surface.
            skills_result, prompt_result, memory_block = await asyncio.gather(
                skill_task, prompt_task, memory_task)
            skill_blocks = skills_result
            if prompt_result:
                base_voice_prompt = prompt_result
            effective_prompt = base_voice_prompt + "".join(skill_blocks) + memory_block
            agent = BidiAgent(
                model=model,
                tools=[],
                system_prompt=effective_prompt,
            )
            await _drive_agent(agent)

    async def _drive_agent(agent):
        await websocket.send_json({"type": "system", "message": "Agent ready."})

        async def handle_input():
            while True:
                try:
                    message = await websocket.receive_json()
                except WebSocketDisconnect:
                    raise
                mtype = message.get("type")
                if mtype == "config":
                    logger.info("Ignoring duplicate config event")
                    continue
                # Legacy: tolerate older client-side type names.
                if mtype == "audio_input":
                    message = {**message, "type": "bidi_audio_input", "channels": message.get("channels", 1)}
                elif mtype == "text_input":
                    message = {**message, "type": "bidi_text_input"}
                return message

        transcripts = _TranscriptNormalizer()

        async def send_output(event):
            """Forward BidiAgent output events to the browser.

            Strands can emit dicts, TypedEvents (dict-like), or raw exception
            objects (e.g. BidiModelTimeoutError). `websocket.send_json` rejects
            anything that isn't JSON-serializable, so coerce defensively: try
            the event as-is, fall back to serialising via `default=str`, and
            surface unknown shapes as a generic error frame instead of dropping
            them silently (which was masking Nova Sonic timeouts in the UI).
            """
            # One-line debug for tool activity so we can confirm Nova Sonic
            # actually emits toolUse rather than only text.
            try:
                et = event.get("type") if hasattr(event, "get") else None
                if et in ("tool_use_stream", "bidi_tool_use", "tool_use", "bidi_tool_result"):
                    logger.info(f"Voice WS: tool event {et}: {str(event)[:300]}")
                event, final = transcripts.normalize(event)
                if final:
                    role, text = final
                    logger.info("Voice WS: final transcript role=%s text=%s", role, text[:80])
                    # Persist finalized turns into the same AgentCore Memory
                    # the text agent uses, so a follow-up text chat in the
                    # same session sees the voice conversation as prior turns.
                    # Speculative text is never persisted, so no duplicates.
                    persist_voice_transcript(actor_id=actor_id, role=role, text=text)
            except Exception:
                logger.exception("Voice WS: transcript handling failed")
            try:
                await websocket.send_json(event)
                return
            except TypeError:
                pass
            except Exception as e:
                logger.warning(f"Failed to forward model event: {e}")
                return
            # Coerce non-standard event objects to a JSON frame.
            try:
                import json as _json
                payload_text = _json.dumps(event, default=str)
                await websocket.send_text(payload_text)
                return
            except Exception:
                pass
            # Last resort: emit an error frame so the UI knows something went wrong.
            try:
                await websocket.send_json({
                    "type": "bidi_error",
                    "message": f"unserialisable {type(event).__name__}: {event!s}",
                })
            except Exception as e:
                logger.warning(f"send_output fallback failed: {e}")

        welcome_task = (
            asyncio.create_task(_welcome_stream(websocket))
            if _WELCOME_ENABLED and _WELCOME_BYTES
            else None
        )
        try:
            await agent.run(inputs=[handle_input], outputs=[send_output])
        finally:
            if welcome_task is not None:
                welcome_task.cancel()

    async def _welcome_stream(ws: WebSocket):
        """Emit the preloaded welcome clip once the BidiAgent pipeline is live.

        Direct `websocket.send_json(...)` calls before `agent.run(...)` starts
        appear to be dropped by the runtime's WS proxy. But frames sent while
        the BidiAgent receive loop is running — the same path Nova Sonic's
        own `bidi_audio_stream` traverses — do arrive. We sleep a moment after
        agent.run starts so the pipeline is established, then chunk the MP3
        as a tagged `bidi_audio_stream` event (reusing the known-good type so
        the proxy's frame filter lets it through).
        """
        audio = _WELCOME_BYTES
        if not audio:
            return
        # Small delay lets BidiAgent spin up its receive/send pumps.
        await asyncio.sleep(0.2)
        b64 = base64.b64encode(audio).decode("ascii")
        chunk_chars = 3000 - (3000 % 4)
        total = (len(b64) + chunk_chars - 1) // chunk_chars
        for idx in range(total):
            part = b64[idx * chunk_chars : (idx + 1) * chunk_chars]
            try:
                await ws.send_json({
                    "type": "bidi_audio_stream",
                    "is_welcome": True,
                    "format": "mp3",
                    "seq": idx,
                    "total": total,
                    "audio": part,
                })
            except Exception as e:
                logger.warning(f"Welcome send failed at seq {idx}: {e}")
                return
            await asyncio.sleep(0.02)  # pace between frames
        logger.info(f"Welcome streamed in {total} chunks ({len(audio)} bytes)")

    try:
        await _run_with_tools()
    except WebSocketDisconnect:
        logger.info("Voice WS: client disconnected")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(f"Voice session error: {e}")
        traceback.print_exc()
        try:
            await websocket.send_json({"type": "error", "message": str(e)})
        except Exception:
            pass
    finally:
        logger.info("Voice WS: session closed")


async def _wait_for_config(websocket: WebSocket) -> Optional[dict]:
    """Wait for the client's first 'config' event with safe defaults."""
    while True:
        message = await websocket.receive_json()
        if message.get("type") != "config":
            await websocket.send_json({
                "type": "system",
                "message": "Please send a config event before streaming audio.",
            })
            continue
        return {
            "voice": message.get("voice", "matthew"),
            "input_sample_rate": int(message.get("input_sample_rate", 16000)),
            "output_sample_rate": int(message.get("output_sample_rate", 16000)),
            "model_id": message.get("model_id", NOVA_SONIC_MODEL_ID),
        }
