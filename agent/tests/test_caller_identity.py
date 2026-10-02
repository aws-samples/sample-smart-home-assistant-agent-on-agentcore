"""The identity of a turn comes from the verified token, never the body."""
import importlib.util
import os
from unittest.mock import MagicMock, patch

import pytest

import caller
import user_identity

_AGENT_PY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agent.py")


@pytest.fixture(scope="module")
def agent_mod():
    spec = importlib.util.spec_from_file_location("agent_script_caller", _AGENT_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _ctx(headers=None):
    ctx = MagicMock()
    ctx.session_id = "s" * 40
    ctx.request_headers = headers or {}
    return ctx


def test_body_user_id_is_ignored(agent_mod):
    with patch.object(agent_mod, "invoke_agent", return_value="ok") as minvoke, \
         patch.object(agent_mod, "_record_session"):
        agent_mod.handle_invocation(
            {"prompt": "show my memory", "userId": "victim@example.com"}, _ctx())
    kwargs = minvoke.call_args.kwargs
    assert kwargs["actor_id"] == "aws-a_sub-test"   # Memory actor: {brand}_{sub}
    assert kwargs["user_key"] == "sub-test"     # every per-user DynamoDB row
    assert kwargs["auth_header"] == "Bearer tok"


@pytest.mark.unverified
def test_missing_token_is_refused(agent_mod):
    with patch.object(agent_mod, "invoke_agent") as minvoke:
        out = agent_mod.handle_invocation({"prompt": "hi", "userId": "a@b"}, _ctx())
    assert out["status"] == "error" and "Unauthenticated" in out["error"]
    minvoke.assert_not_called()


@pytest.mark.unverified
def test_token_that_fails_verification_is_refused(agent_mod, monkeypatch):
    def _reject(token):
        raise user_identity.UserTokenError("bad signature")
    monkeypatch.setattr(user_identity, "verify_user_token", _reject)
    with patch.object(agent_mod, "invoke_agent") as minvoke:
        out = agent_mod.handle_invocation(
            {"prompt": "hi"}, _ctx({"Authorization": "Bearer forged"}))
    assert out["status"] == "error"
    minvoke.assert_not_called()


@pytest.mark.unverified
def test_warmup_also_requires_a_token(agent_mod):
    out = agent_mod.handle_invocation({"prompt": "__warmup__"}, _ctx())
    assert out["status"] == "error"


@pytest.mark.unverified
def test_bearer_and_legacy_header_both_read():
    assert caller.bearer_token({"Authorization": "Bearer abc"}) == "abc"
    assert caller.bearer_token({"authorization": "abc"}) == "abc"
    assert caller.bearer_token(
        {"X-Amzn-Bedrock-AgentCore-Runtime-Custom-AuthToken": "xyz"}) == "xyz"
    assert caller.bearer_token({}) is None


@pytest.mark.unverified
def test_actor_is_brand_scoped_and_empty_without_a_brand(monkeypatch):
    monkeypatch.setattr(user_identity, "verify_user_token",
                        lambda t: {"sub": "s1", "email": " A@b.com ", "brand": "aws-b"})
    who = caller.verified_caller({"Authorization": "Bearer t"})
    assert who.actor_id == "aws-b_s1" and who.sub == "s1" and who.email == "A@b.com"
    monkeypatch.setattr(user_identity, "verify_user_token", lambda t: {"sub": "s2"})
    # No brand claim: no Memory actor at all, rather than a shared default.
    assert caller.verified_caller({"Authorization": "Bearer t"}).actor_id == ""
