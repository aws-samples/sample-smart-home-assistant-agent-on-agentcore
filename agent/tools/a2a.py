"""A2A client tools for the smarthome text agent.

``build_a2a_tools(grants, registry_id, user_token, session_id, brand, user_utterance)``
resolves each granted agent's AgentCard from AgentCore Registry, then returns one
Strands tool per (agentCardName, grantedSkillId) pair.

``grants`` is keyed on the AgentCard **name**, not a Registry recordId, because a
grant is a Cognito group named ``a2a-<agent>.<skill>`` and the name is what the
sub-agent knows itself as. See ``a2a_groups.py``.

Each tool:
  - Has a name like ``a2a_energy_optimization_agent_estimate_savings``.
  - Description = AgentCard skill description + examples (AI-readable).
  - Closure pins endpoint_url and the user's token so the LLM cannot forge either.
    The LLM-facing signature is ``_invoke(message: str)`` and nothing else —
    identity is never a parameter.
  - Sends an A2A JSON-RPC ``message/send`` with one credential header:
      Authorization: Bearer <an access token exchanged for the end user, minted
                             for the A2A gateway's audience>
    plus this turn's runtime session id, which is not a credential — see
    shared/a2a_session.py for why it travels on a header AND in the message
    metadata — and, in the metadata only, the user's own words for this turn.

One token, because the authorization now lives in that token's claims. Each
sub-agent Runtime's ``customJWTAuthorizer.customClaims`` matches ``cognito:groups``
against its own grant groups, so a caller with no grant is refused by AgentCore
before the container is reached, and the sub-agent derives *which* skills from the
same verified claim.

That replaced three separate mechanisms: a ``client_credentials`` m2m token in
``Authorization`` (which had no ``sub``, hence a second header carrying the user),
and ``X-A2A-Allowed-Skills``, which the client set itself and could therefore widen.
A signed claim cannot be widened by the caller, and it is checked by the platform
rather than by us. The sub-agent still re-verifies the token independently rather
than trusting this hop — see a2a-agent-registry/common/user_identity.py.

The endpoint comes from the AgentCard and nothing here knows or cares whether it is
a Runtime or a Gateway. Since 2026-08-15 the cards point at `smarthome-a2a-gw`, a
dedicated inbound gateway with one A2A passthrough target per sub-agent (see
scripts/setup-a2a-gateway.py). Rolling back is a card edit, not a code change —
scripts/cutover-a2a-cards.py --to runtime.

Measured over that hop, so none of it is assumed: the caller's `cognito:groups` is
still enforced (a user narrowed to no grant gets 401), per-user identity still
resolves in the container, the session id still arrives, the span-level join still
works, and the added latency is inside noise (±0.1s over a ~4.8s call). What the
gateway adds is a Cedar per-agent `forbid` that denies on the next request for
everyone — the one thing a claim-based grant cannot do, since a claim only changes
when a token does.

All failures are soft: the tool returns a string beginning with
``"A2A agent call failed: ..."`` so the LLM can apologise / fall back rather
than crashing the whole agent turn.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
import uuid
from concurrent.futures import TimeoutError as FuturesTimeout
from functools import lru_cache
from typing import Any, Callable

import boto3

import a2a_prompt
import a2a_session

logger = logging.getLogger(__name__)

# AWS Agent Registry GA namespace. Duplicated from shared/agent_registry.py rather
# than imported: only `agent/` is packaged into this runtime's CodeZip, and adding
# a build-time copy step for two constants and one accessor would be more moving
# parts than the duplication costs. shared/tests/test_registry_namespace.py
# asserts the two stay in agreement.
REGISTRY_CLIENT = "agent-registry-control"


def read_agent_card(record: dict) -> str:
    """The AgentCard JSON string from a Registry record.

    GA flattened the descriptor and renamed the field; the preview path is tried
    as a fallback so a record written before the migration still resolves.
    Mirrors shared/agent_registry.read_agent_card.
    """
    descriptors = record.get("descriptors") or {}
    ga = (descriptors.get("a2aAgentCard") or {}).get("data")
    if ga:
        return ga
    preview = ((descriptors.get("a2a") or {}).get("agentCard") or {}).get("inlineContent")
    return preview or ""

_SLUG_RE = re.compile(r"[^a-z0-9_]+")


def _slug(raw: str) -> str:
    """Kept as a thin alias so this module reads unchanged.

    The definition lives in a2a_prompt because the routing table and the tool builder
    must derive identical names: if they disagreed, the prompt would confidently name
    a tool that does not exist and the model would fall back to its own knowledge
    with nothing logged.
    """
    return a2a_prompt.slug(raw)


# ----------------------------------------------------------------------------
# Context trimming (spec 5 S2)
# ----------------------------------------------------------------------------
#
# A specialist's FIRST event-loop cycle exists only to call `discover_devices`.
# The call is cheap (~0.2s); the cycle around it is a whole LLM turn, measured at
# 1.0-1.3s of the ~7s the specialist takes. Delegation is already two serial agent
# turns, and the catalog is static — so the devices can be named up front.
#
# Attached HERE rather than left to the orchestrator's prompt, deliberately. The
# alternative was to instruct the model to include device details in the message
# it composes, which makes a latency optimisation depend on the model complying
# every time, and it complies unevenly. This is a mechanical append: the tool has
# the request text, so it can do it on every call without being asked.
#
# `shared/device_brief.py` decides what is relevant and keeps it to ~100-200
# tokens; the full discovery payload is ~1,800, and pasting that in would move the
# cost from a round trip into the prompt rather than removing it.


_skills_table_handle = None


def _brand_row(brand: str):
    """The caller's brand registry row, which scopes the brief to that brand's devices.

    None for a caller with no brand claim: platform staff, who get the whole catalog,
    as they do from the device Lambdas. Raises when a branded caller's row cannot be
    read; `_device_context` then sends no brief at all rather than one built from
    the whole catalog, which could name a device this brand does not sell and send
    the specialist to command something iot-control refuses as unknown. The registry
    read is cached for a minute by brands.registry, so this is not a read per call.
    """
    if not brand:
        return None
    import brands
    import device_catalog

    global _skills_table_handle
    if _skills_table_handle is None:
        name = os.environ.get("SKILLS_TABLE_NAME", "")
        if not name:
            raise device_catalog.BrandScopeError("SKILLS_TABLE_NAME is not configured")
        _skills_table_handle = boto3.resource(
            "dynamodb", region_name=os.environ.get("AWS_REGION", "us-east-1")).Table(name)
    return device_catalog.brand_row_for(brand, brands.registry(_skills_table_handle))


def _device_context(message: str, brand: str = "") -> str:
    """The relevant-devices brief for `message`, scoped to `brand`, or "".

    Soft-fails to "" on any error, including the module simply not being present:
    the brief is an optimisation, and a delegation that failed because a hint could
    not be built would trade seconds for the whole answer. The specialist still
    has `discover_devices`, which is exactly the path this skips when it works.
    """
    try:
        from device_brief import delegation_context

        return delegation_context(message, brand_row=_brand_row(brand))
    except Exception as exc:  # noqa: BLE001
        logger.info("no device brief for this delegation (%s)", exc)
        return ""


# ----------------------------------------------------------------------------
# AgentCard resolution (LRU-cached; ~60s TTL via time-bucketed key)
# ----------------------------------------------------------------------------

def _registry_client():
    """AWS Agent Registry control plane (GA namespace).

    Registry moved to its own namespace at GA; the old `bedrock-agentcore`
    namespace stops serving it on 2026-09-17. This is a Registry-only client — the
    Gateway MCP calls elsewhere in this runtime stay where they are.

    The runtime's execution role needs `agent-registry:GetRegistryRecord`
    explicitly: the broad `bedrock-agentcore:*` grant it used to rely on does NOT
    cover Registry after GA. That failure mode is silent — `build_a2a_tools`
    warns and continues on a card it cannot fetch, so the A2A tools simply stop
    appearing rather than erroring.
    """
    return boto3.client(
        REGISTRY_CLIENT,
        region_name=os.environ.get("AWS_REGION", "us-east-1"),
    )


@lru_cache(maxsize=32)
def _fetch_agent_card_cached(registry_id: str, record_id: str, _time_bucket: int) -> dict:
    """Fetch a Registry record's AgentCard as a plain dict.

    The ``_time_bucket`` arg is the invocation time / 60s, forcing lru_cache
    to miss after at most ~60s so we don't serve stale AgentCards forever.
    """
    ac = _registry_client()
    detail = ac.get_registry_record(registryId=registry_id, recordId=record_id)
    # GA flattened the descriptor and renamed the field:
    #   preview  descriptors.a2a.agentCard.inlineContent
    #   GA       descriptors.a2aAgentCard.data
    # `read_agent_card` tries GA first and falls back, so a record written before
    # the migration still resolves.
    raw = read_agent_card(detail)
    if not raw:
        raise ValueError(
            f"record {record_id}: no AgentCard in descriptors "
            f"(looked for a2aAgentCard.data and the preview path)")
    return json.loads(raw)


def fetch_agent_card(registry_id: str, record_id: str) -> dict:
    bucket = int(time.time() // 60)
    return _fetch_agent_card_cached(registry_id, record_id, bucket)


# ----------------------------------------------------------------------------
# Tool construction
# ----------------------------------------------------------------------------

@lru_cache(maxsize=4)
def _cards_by_name_cached(registry_id: str, _time_bucket: int) -> dict[str, dict]:
    """{AgentCard name: card} for every APPROVED agent record in the registry.

    Grants arrive keyed on the card NAME, because that is what a Cognito grant group
    encodes and what the sub-agent knows itself as. Records are still where the card
    lives, so this is the name -> card lookup.

    One paginated list per minute per container rather than a get per grant: a user
    with five grants used to cost five sequential round trips on the request path.
    Listing is also what makes a grant for a deprecated record resolve to "no such
    agent" instead of a 404 mid-turn.
    """
    client = _registry_client()
    out: dict[str, dict] = {}
    token = None
    while True:
        kwargs: dict[str, Any] = {
            "registryId": registry_id,
            "filters": [
                {"name": "recordType", "values": ["AGENT"]},
                {"name": "status", "values": ["APPROVED"]},
            ],
        }
        if token:
            kwargs["nextToken"] = token
        resp = client.list_registry_records(**kwargs)
        for summary in (resp.get("registryRecords") or resp.get("records") or []):
            record_id = summary.get("recordId")
            if not record_id:
                continue
            # The list response carries no descriptors, so the card still needs a
            # get. Cached with the whole map, so this is once a minute, not per turn.
            try:
                detail = client.get_registry_record(
                    registryId=registry_id, recordId=record_id)
                raw = read_agent_card(detail)
                if not raw:
                    continue
                card = json.loads(raw)
            except Exception as exc:  # noqa: BLE001
                logger.warning("could not read the card for %s: %s", record_id, exc)
                continue
            name = card.get("name", "")
            if name:
                out[name] = card
        token = resp.get("nextToken")
        if not token:
            return out


def cards_by_name(registry_id: str) -> dict[str, dict]:
    return _cards_by_name_cached(registry_id, int(time.time() // 60))


def build_a2a_tools(
    grants: dict[str, list[str]],
    registry_id: str,
    user_token: str | None = None,
    session_id: str | None = None,
    brand: str = "",
    user_utterance: str | None = None,
) -> list[Any]:
    """Return a list of Strands tools — one per granted (agent, skill) pair.

    ``grants`` is keyed on AgentCard name, as a Cognito grant group encodes it. A
    skill id of ``"*"`` (the claim's ``a2a-<agent>.*``) grants every skill that
    agent's card publishes, and only that agent's.

    ``user_token`` is the caller's own token and is now the ONLY credential: the
    sub-agent's Runtime authorizer validates it and checks its `cognito:groups` claim
    for a grant, so there is no separate service token. Without it no tool can be
    built, because there is nothing to authenticate with.

    ``session_id`` is this turn's own runtime session id, forwarded so a delegated
    turn can be joined to the turn that caused it and so the specialist can read
    the session summary. Threaded through rather than read from the environment
    because it is per-request state; see shared/a2a_session.py for both channels it
    travels on. Omitted or unusable means the hop carries no session id, exactly as
    before.

    ``brand`` is the verified token's brand claim. It scopes the device brief
    appended to each delegation to that brand's devices (see `_device_context`);
    "" (no brand) briefs from the whole catalog, as the device Lambdas serve it.

    ``user_utterance`` is what the user typed this turn. The specialist otherwise
    sees only the model's restatement, and the customer-service specialist judges
    the user's sentiment, and takes their "yes" to a hand-off, from the user's own
    words (shared/a2a_session.py). Pinned in the closure like the token, so the
    model can neither invent nor soften it; cut to 2000 characters here, once.

    Soft-fails per agent: logs a warning and skips one whose card cannot be
    resolved. Returns an empty list if ``grants`` is empty.
    """
    if not grants:
        return []

    # Validated once here rather than per call. A warmup invocation's session id is
    # the literal "default", which AgentCore would reject as too short — and a
    # rejected delegation is a worse outcome than an unjoinable one.
    usable_session = a2a_session.usable_session_id(session_id)
    if session_id and not usable_session:
        logger.info(
            "session id %r cannot be forwarded (AgentCore requires >=%d safe "
            "characters); this turn's delegations carry none",
            session_id, a2a_session.MIN_SESSION_ID_LEN)

    utterance = a2a_session.usable_user_utterance(user_utterance)

    # Import lazily so test code that patches strands works consistently.
    from strands import tool as strands_tool

    try:
        catalog = cards_by_name(registry_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("A2A card catalog fetch failed: %s", e)
        return []

    tools: list[Any] = []
    for agent_name, skill_ids in grants.items():
        if not skill_ids:
            continue
        card = catalog.get(agent_name)
        if card is None:
            # A grant group for an agent with no approved record. Skipped rather
            # than guessed: the group may predate a record being deprecated.
            logger.warning(
                "grant names agent %r, which has no approved Registry record; "
                "skipped", agent_name)
            continue
        # The URL we were GRANTED, whatever it points at. It is the gateway now
        # (see the module docstring); it was the runtime before, and it can be again
        # without touching this file. A sub-agent's self-reported URL is never
        # consulted, which is what keeps that true.
        endpoint_url = card.get("url", "")
        if not endpoint_url:
            logger.warning("A2A card %s has no endpoint; skipped", agent_name)
            continue

        # `a2a-<agent>.*` arrives as "*" and becomes every skill THIS card has —
        # the same expansion the routing table applies, so the two still agree.
        granted = a2a_prompt.granted_skill_ids(skill_ids, card)
        for skill in card.get("skills") or []:
            sid = skill.get("id", "")
            if not sid or sid not in granted:
                continue
            tool = _make_skill_tool(
                strands_tool=strands_tool,
                agent_name=agent_name,
                endpoint_url=endpoint_url,
                skill=skill,
                user_token=user_token,
                session_id=usable_session,
                # The card we already have. Passing it removes the per-call
                # GET /.well-known/agent-card.json whose only used field was
                # overwritten on the next line anyway.
                card_dict=card,
                brand=brand,
                user_utterance=utterance,
            )
            if tool is not None:
                tools.append(tool)
    return tools


def _make_skill_tool(
    strands_tool,
    agent_name: str,
    endpoint_url: str,
    skill: dict,
    user_token: str | None = None,
    card_dict: dict | None = None,
    session_id: str = "",
    brand: str = "",
    user_utterance: str = "",
):
    tool_name = a2a_prompt.tool_name(agent_name, skill.get("id", "x"))
    desc_parts = [skill.get("description", "").strip() or skill.get("name", "")]
    examples = skill.get("examples") or []
    if examples:
        desc_parts.append("Examples:")
        desc_parts.extend(f"- {e}" for e in examples)
    doc = "\n".join(desc_parts).strip() or "Invoke the remote A2A agent skill."

    # Bind loop-local copies so every tool closure captures its own values.
    # `_user_token` is pinned here for the same reason the MCP wrappers pin the
    # sub: it must not be reachable from the LLM-facing signature. `_session_id`
    # is pinned for the same reason — a model that could choose the session id
    # could point a specialist at another turn's summary.
    _endpoint = endpoint_url
    _user_token = user_token
    _card = dict(card_dict or {})
    _session_id = session_id
    # The token's brand claim, pinned like the token: it decides which devices the
    # brief may name, so a model must not be able to choose it.
    _brand = brand or ""
    # The user's own words, pinned for the same reason: a model that could write
    # them could manufacture the "yes" a hand-off needs, or calm a furious message
    # down before its sentiment is judged. Only for an agent whose approved card
    # asks for them (shared/a2a_session.py); every other agent gets the restatement.
    _utterance = ((user_utterance or "")
                  if a2a_session.card_requests_user_utterance(card_dict) else "")

    @strands_tool(name=tool_name, description=doc)
    def _invoke(message: str) -> str:
        """Send a natural-language request to the remote A2A agent skill."""
        try:
            return _send_a2a_message(
                endpoint_url=_endpoint,
                # The model's message plus a mechanical device brief. Appended
                # rather than prepended so the request stays the first thing the
                # specialist reads.
                message=message + _device_context(message, _brand),
                user_token=_user_token,
                card_dict=_card,
                session_id=_session_id,
                user_utterance=_utterance,
            )
        except A2AUnavailable as e:
            # Distinguished from a failure: the call was never attempted, so the
            # model should say the specialist is unavailable rather than imply it
            # was asked and gave a bad answer.
            logger.info("A2A call %s skipped by breaker: %s", tool_name, e)
            return f"A2A agent unavailable: {e}"
        except Exception as e:
            logger.warning("A2A call %s failed: %s", tool_name, e)
            return f"A2A agent call failed: {e}"

    return _invoke


# ----------------------------------------------------------------------------
# JSON-RPC message/send transport
# ----------------------------------------------------------------------------

# ----------------------------------------------------------------------------
# Latency: one event loop, one connection pool, a local card, and a breaker
#
# Three measured costs on the delegation path, all avoidable (spec 3 §2.5, §4.4):
#
#  1. `asyncio.run` per call built a NEW event loop every time, so two
#     delegations in one turn could not overlap and neither could reuse a
#     connection. Three delegations stacked to 15-45s.
#  2. `A2ACardResolver.get_agent_card()` was a whole extra round trip to the
#     sub-agent whose only used field — `card.url` — was overwritten on the very
#     next line. The Registry record already carries the full card.
#  3. A bare 60s timeout with no retry and no breaker: one sick sub-agent cost
#     every turn a full minute before the model could say anything.
# ----------------------------------------------------------------------------

# Connect fast, read slow. A sub-agent that cannot be reached fails in a second;
# one that is thinking gets time to answer, because an LLM turn behind it is
# genuinely slow. A single 60s number could not express both.
_CONNECT_TIMEOUT = 5.0
_READ_TIMEOUT = 55.0

# Circuit breaker. After this many consecutive failures an endpoint is skipped
# outright until the cooldown passes, so a dead specialist costs one timeout
# rather than one per turn. Deliberately small: the point is to stop repeating a
# known failure inside a single conversation, not to model uptime.
_BREAKER_THRESHOLD = 3
_BREAKER_COOLDOWN_SECONDS = 60.0

# endpoint -> [consecutive_failures, opened_at]
_breaker: dict[str, list[float]] = {}


# (endpoint, session id) -> lock serialising delegations to one specialist session.
_session_locks: dict[tuple[str, str], threading.Lock] = {}
_session_locks_guard = threading.Lock()


def _session_lock(endpoint_url: str, session_id: str) -> threading.Lock:
    """The lock for one specialist session, created on first use."""
    key = (endpoint_url, session_id or "")
    with _session_locks_guard:
        lock = _session_locks.get(key)
        if lock is None:
            if len(_session_locks) > 1024:
                # Bounded: one entry per (specialist, turn session); dropping
                # idle ones is safe because a missing lock is simply recreated.
                for k in [k for k, v in _session_locks.items() if not v.locked()]:
                    del _session_locks[k]
            lock = _session_locks[key] = threading.Lock()
        return lock


class A2AUnavailable(RuntimeError):
    """Raised when the breaker is open, so the caller reports it as a refusal."""


def _breaker_open(endpoint: str) -> bool:
    state = _breaker.get(endpoint)
    if not state:
        return False
    failures, opened_at = state
    if failures < _BREAKER_THRESHOLD:
        return False
    if time.time() - opened_at >= _BREAKER_COOLDOWN_SECONDS:
        # Cooldown elapsed: allow one probe through rather than resetting
        # outright, so a still-broken endpoint re-opens on its next failure.
        _breaker[endpoint] = [_BREAKER_THRESHOLD - 1, opened_at]
        return False
    return True


def _record_failure(endpoint: str) -> None:
    state = _breaker.setdefault(endpoint, [0.0, 0.0])
    state[0] += 1
    if state[0] >= _BREAKER_THRESHOLD:
        state[1] = time.time()


def _record_success(endpoint: str) -> None:
    _breaker.pop(endpoint, None)


# ----------------------------------------------------------------------------
# Parallel delegation (spec 5 S4)
#
# Strands ALREADY issues independent tool calls concurrently — measured: two tools
# in one turn both started within 0.00s of each other, in separate threads. So a
# multi-domain request ("my security gap and my energy usage") is already two
# overlapping delegations and needs no prompt change to become parallel.
#
# What did not work was this module's transport. It kept one module-level loop and
# drove it with `run_until_complete`, which a loop can only do from one thread at a
# time. Measured with three concurrent delegations: two ran, and the third raised
#
#     RuntimeError: This event loop is already running
#
# which `_send_a2a_message` catches, counts as an endpoint FAILURE, and returns to
# the model as "A2A agent call failed: ...". So a three-domain request showed the
# user an internal asyncio error attributed to a perfectly healthy specialist, and
# three of those in a turn would trip the circuit breaker against it.
#
# The loop now runs on its own daemon thread and work is submitted with
# `run_coroutine_threadsafe`, which is the thread-safe entry point. Any number of
# delegations can overlap, they share one connection pool as before, and no caller
# ever drives the loop itself.
# ----------------------------------------------------------------------------

_loop: Any = None
_loop_thread: Any = None
# Guards loop creation. Without it, two tool threads arriving together could each
# see `_loop is None` and start a second loop and thread — which would work, and
# would quietly halve the connection reuse this design exists for.
_loop_lock = threading.Lock()


def _get_loop():
    """The shared event loop, running on its own thread.

    Started on demand rather than at import so a fork-based worker does not
    inherit a thread bound to the parent. The thread is a daemon: the loop holds
    no state worth draining at shutdown, and a non-daemon thread would keep the
    container alive after the runtime asked it to stop.
    """
    global _loop, _loop_thread
    with _loop_lock:
        if _loop is not None and not _loop.is_closed() and _loop.is_running():
            return _loop
        _loop = asyncio.new_event_loop()
        _loop_thread = threading.Thread(
            target=_loop.run_forever, name="a2a-loop", daemon=True)
        _loop_thread.start()
        return _loop


def _run_on_loop(coro, timeout: float):
    """Run `coro` on the shared loop from any thread and return its result.

    `run_coroutine_threadsafe` rather than `run_until_complete`: the latter can
    only be called from the thread that owns the loop, and Strands calls tools
    from a pool of threads. The timeout is a backstop only — httpx already applies
    its own connect/read timeouts inside the coroutine — so it is set above them,
    and exists so a hung coroutine cannot pin a tool thread forever.
    """
    future = asyncio.run_coroutine_threadsafe(coro, _get_loop())
    try:
        return future.result(timeout=timeout)
    except FuturesTimeout:
        # Stop the coroutine rather than leaving it running on the shared loop,
        # where it would keep a connection open for a request nobody is waiting on.
        future.cancel()
        raise TimeoutError(
            f"the specialist did not respond within {timeout:.0f}s") from None


def _local_agent_card(card_dict: dict, endpoint_url: str):
    """Build an AgentCard from the Registry record instead of fetching it.

    `ClientFactory.create()` needs a card object, which is the only reason the
    HTTP fetch existed — its `url` was overwritten with the Registry's
    invocation URL immediately afterwards, so the round trip bought nothing. The
    Registry record already holds every required field.

    Returns None if the record cannot satisfy the model, in which case the caller
    falls back to fetching, because a wrong card is worse than a slow one.
    """
    from a2a.types import AgentCapabilities, AgentCard, AgentSkill

    # AgentCard validates TYPES, not emptiness — `AgentCard(name="", url="")`
    # constructs happily and would be sent, to be rejected at the far end as a
    # malformed request. Check the two fields that must be real before building.
    if not card_dict.get("name") or not endpoint_url:
        return None

    try:
        skills = [
            AgentSkill(
                id=s.get("id", ""),
                name=s.get("name", s.get("id", "")),
                description=s.get("description", ""),
                tags=list(s.get("tags") or []),
                examples=list(s.get("examples") or []),
            )
            for s in (card_dict.get("skills") or [])
        ]
        return AgentCard(
            name=card_dict.get("name", ""),
            description=card_dict.get("description", ""),
            version=card_dict.get("version", "1.0.0"),
            # The URL we were GRANTED, not one the sub-agent reports about
            # itself. This was already the behaviour; now it is the only source.
            url=endpoint_url,
            capabilities=AgentCapabilities(streaming=False),
            default_input_modes=card_dict.get("defaultInputModes") or ["text"],
            default_output_modes=card_dict.get("defaultOutputModes") or ["text"],
            skills=skills,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("could not build a local AgentCard (%s); will fetch", exc)
        return None


def _send_a2a_message(
    endpoint_url: str,
    message: str,
    user_token=None,
    card_dict: dict | None = None,
    session_id: str = "",
    user_utterance: str = "",
) -> str:
    """Send one A2A ``message/send`` and collect the reply text.

    ``user_token`` is the bearer, or a zero-argument callable returning it (see
    ``caller.Caller.a2a_bearer``), called once per send.

    streaming=False so the server emits a single Task with artifacts; the reply
    text comes out of artifacts[0].parts. Left non-streaming deliberately — the
    change is wide and the sub-agent's marker is applied to the RESULT, not the
    stream (see a2a-agent-registry/common/server.py). The cost is that a
    delegated turn is silent until the specialist answers, which raises TTFT;
    that is documented on the Overview dashboard rather than hidden.
    """
    import httpx
    from a2a.client import A2ACardResolver, ClientConfig, ClientFactory
    from a2a.types import Message, Part, Role, TextPart

    if _breaker_open(endpoint_url):
        raise A2AUnavailable(
            "this specialist has failed repeatedly and is being skipped for a "
            "short cooldown; report it as unavailable rather than retrying")

    async def _run(bearer: str | None) -> str:
        # One token, and it speaks for the end user: an access token minted for
        # the A2A gateway's audience, which the gateway exchanges again for the
        # sub-agent. The sub-agent's Runtime authorizer checks that one's
        # `cognito:groups` claim for a grant on itself, and the sub-agent verifies
        # it again independently rather than trusting this hop. The user's own
        # idToken is not in this container and is refused at the gateway anyway.
        token = (bearer or "").strip()
        if token.lower().startswith("bearer "):
            token = token.split(" ", 1)[1].strip()
        if not token:
            raise A2AUnavailable(
                "no user token on this turn, and the end user's token is the only "
                "credential a specialist accepts")
        headers = {"Authorization": f"Bearer {token}"}
        # This turn's session id, on the platform's own header. Its job is to make
        # AgentCore adopt the id as the sub-agent's runtimeSessionId, which is what
        # puts it on the sub-agent's spans; the container never sees this header
        # (see the metadata note below). Validated by the caller, so an empty string
        # here means "there was nothing sendable" and the header is omitted rather
        # than sent empty — AgentCore rejects a too-short value and would take the
        # whole delegation down with it.
        if session_id:
            headers[a2a_session.RUNTIME_SESSION_ID_HEADER] = session_id
        timeout = httpx.Timeout(_READ_TIMEOUT, connect=_CONNECT_TIMEOUT)
        async with httpx.AsyncClient(headers=headers, timeout=timeout) as http:
            card = _local_agent_card(card_dict or {}, endpoint_url)
            if card is None:
                # Fallback: the record could not produce a valid card, so pay for
                # the round trip rather than sending a malformed one.
                card = await A2ACardResolver(http, endpoint_url).get_agent_card()
                card.url = endpoint_url
            factory = ClientFactory(
                ClientConfig(httpx_client=http, streaming=False)
            )
            client = factory.create(card)
            msg = Message(
                message_id=str(uuid.uuid4()),
                role=Role.user,
                parts=[Part(root=TextPart(text=message))],
                # The same session id, in the body — and this is the copy the
                # sub-agent's own code actually reads. AgentCore's header allowlist
                # cannot admit an `x-amzn-` header, so the one set above reaches the
                # platform (which adopts the session) but never the container. The
                # memory namespace needs it in the container, hence both.
                # The user's own words travel here too, and only here. Both keys
                # are written by shared/a2a_session.py, which defines them; None
                # when there is neither, as before.
                metadata=a2a_session.outbound_metadata(
                    session_id=session_id, user_utterance=user_utterance),
            )
            reply_text: str | None = None
            async for event in client.send_message(msg):
                items = event if isinstance(event, tuple) else (event,)
                for item in items:
                    if item is None:
                        continue
                    for art in getattr(item, "artifacts", None) or []:
                        for p in getattr(art, "parts", None) or []:
                            r = getattr(p, "root", p)
                            if getattr(r, "kind", "") == "text":
                                reply_text = r.text
                    if reply_text:
                        continue
                    for p in getattr(item, "parts", None) or []:
                        r = getattr(p, "root", p)
                        if getattr(r, "kind", "") == "text":
                            reply_text = r.text
            return reply_text or "(no response from A2A agent)"

    # Submitted to the shared loop from whichever thread Strands called this tool
    # on. `run_until_complete` used to be called here directly, which failed on the
    # THIRD concurrent delegation with "This event loop is already running" — see
    # the note above _get_loop.
    try:
        # One delegation at a time per specialist session. The specialist's runtime
        # session IS this turn's session id, and AgentCore refuses a second
        # concurrent invocation of one session with 409 Conflict: a compound
        # question the model split into four parallel calls to the knowledge
        # specialist got one answer and three 409s (measured 2026-10-02). Calls to
        # DIFFERENT specialists still run in parallel.
        with _session_lock(endpoint_url, session_id):
            # Resolved here, inside the lock and off the shared loop: a callable
            # asks AgentCore Identity for a token with a whole delegation's life
            # left, and time spent queued behind another call must not eat into it.
            bearer = user_token() if callable(user_token) else user_token
            result = _run_on_loop(_run(bearer),
                                  timeout=_READ_TIMEOUT + _CONNECT_TIMEOUT + 5)
    except Exception:
        _record_failure(endpoint_url)
        raise
    _record_success(endpoint_url)
    return result
