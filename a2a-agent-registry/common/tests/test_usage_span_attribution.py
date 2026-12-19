"""A specialist tags its request span with the VERIFIED caller's brand and sub.

The orchestrator does the same (agent/agent.py `_record_session`), so a trace query
grouping by `smarthome.brand` sees a delegated turn's specialist spans too. The
values come from the token this container verified, never from the request body,
and a refused caller is never attributed at all.
"""
import asyncio
import contextlib
import sys
import types
from unittest.mock import MagicMock, patch

import pytest

from common import server, usage_span

AGENT = "energy-optimization-agent"


@pytest.fixture(autouse=True)
def _skills(monkeypatch):
    monkeypatch.setattr(server, "_SKILL_IDS", frozenset({"estimate_savings"}))
    monkeypatch.setattr(server, "_AGENT_NAME", AGENT)


def _context(headers=None):
    ctx = MagicMock()
    ctx.call_context = MagicMock()
    ctx.call_context.state = {"headers": dict(headers or {})}
    return ctx


def _bearer(token="a.b.c"):
    return {"Authorization": f"Bearer {token}"}


def _granted_claims(sub="sub-alice", brand="aws-a"):
    return {"sub": sub, "email": "", "brand": brand,
            "cognito:groups": [f"a2a-{AGENT}", f"a2a-{AGENT}.estimate_savings"]}


def _fake_identity(claims):
    fake = types.ModuleType("common.user_identity")
    fake.UserTokenError = type("UserTokenError", (Exception,), {})
    fake.verify_exchanged_token = lambda tok, audiences, client_ids: dict(claims)
    return fake


@contextlib.contextmanager
def _identity(fake):
    """Swap only `common.user_identity` (see test_server_identity.py for why)."""
    key = "common.user_identity"
    missing = object()
    saved = sys.modules.get(key, missing)
    sys.modules[key] = fake
    try:
        yield
    finally:
        if saved is missing:
            sys.modules.pop(key, None)
        else:
            sys.modules[key] = saved


class _FakeBase:
    def __init__(self, agent):
        self.agent = agent

    async def execute(self, context, event_queue):
        return None


def _executor(require_user_identity=True):
    cls = server._make_per_request_executor(
        _FakeBase, dict(system_prompt="p", model_id="m", name="n", description="d"),
        lambda caller: [], require_user_identity=require_user_identity)
    return cls("startup-agent")


def test_a_verified_request_tags_the_span_with_its_brand_and_sub():
    tagged = []
    claims = _granted_claims(sub="sub-bob", brand="aws-b")
    with _identity(_fake_identity(claims)), \
         patch.object(usage_span, "tag_current_span",
                      side_effect=lambda **kw: tagged.append(kw) or True), \
         patch.object(server, "_build_strands_agent", side_effect=lambda **kw: "agent"):
        asyncio.run(_executor().execute(_context(_bearer()), MagicMock()))
    assert tagged == [{"sub": "sub-bob", "brand": "aws-b"}]


def test_a_refused_request_is_never_attributed():
    tagged = []
    queue = MagicMock()

    async def enqueue(ev):
        return None

    queue.enqueue_event = enqueue
    with patch.object(usage_span, "tag_current_span",
                      side_effect=lambda **kw: tagged.append(kw) or True):
        asyncio.run(_executor().execute(_context({}), queue))
    assert tagged == []


def test_a_broken_span_tag_does_not_refuse_a_granted_caller():
    ran = []

    class Base(_FakeBase):
        async def execute(self, context, event_queue):
            ran.append(True)

    cls = server._make_per_request_executor(
        Base, dict(system_prompt="p", model_id="m", name="n", description="d"),
        lambda caller: [], require_user_identity=True)
    with _identity(_fake_identity(_granted_claims())), \
         patch.object(usage_span, "tag_current_span", side_effect=RuntimeError("otel")), \
         patch.object(server, "_build_strands_agent", side_effect=lambda **kw: "agent"):
        asyncio.run(cls("startup-agent").execute(_context(_bearer()), MagicMock()))
    assert ran == [True]
