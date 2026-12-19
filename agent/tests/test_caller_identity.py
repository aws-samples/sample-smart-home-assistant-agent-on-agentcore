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
def test_a_user_token_in_the_headers_is_not_an_identity(agent_mod, monkeypatch):
    """Even a genuine idToken: it is not read, so the turn is refused, not served."""
    monkeypatch.delenv("OBO_PROVIDER", raising=False)
    with patch.object(agent_mod, "invoke_agent") as minvoke:
        out = agent_mod.handle_invocation(
            {"prompt": "hi"}, _ctx({"Authorization": "Bearer a.real.idtoken"}))
    assert out["status"] == "error" and "Unauthenticated" in out["error"]
    minvoke.assert_not_called()


@pytest.mark.unverified
def test_warmup_also_requires_a_token(agent_mod):
    out = agent_mod.handle_invocation({"prompt": "__warmup__"}, _ctx())
    assert out["status"] == "error"


@pytest.mark.unverified
def test_the_module_has_no_way_to_read_a_user_token():
    """What used to read `Authorization` and verify an idToken is gone, by name."""
    assert not hasattr(caller, "bearer_token")
    assert not hasattr(caller, "LEGACY_TOKEN_HEADER")
    assert not hasattr(user_identity, "verify_user_token")


# ---------------------------------------------------------------------------
# Identity by token exchange, the only path: no idToken in the container
# ---------------------------------------------------------------------------

class _FakeExchanger:
    """Stands in for obo.Exchanger: counts what was asked for, per audience."""

    def __init__(self, workload_token, subject="id_token"):
        self.workload_token, self.subject, self.asked = workload_token, subject, []

    def token(self, aud, min_ttl=120, fresh=False):
        self.asked.append((aud, min_ttl))
        return f"derived-for-{aud}"

    def bearer(self, aud, min_ttl=120, fresh=False):
        return "Bearer " + self.token(aud, min_ttl, fresh)

    def httpx_auth(self, aud, min_ttl=120):
        return ("httpx-auth", aud)


@pytest.fixture
def exchange(monkeypatch):
    import obo
    monkeypatch.setenv("OBO_PROVIDER", "smarthome-obo-agent")
    monkeypatch.setenv("OBO_AUD_TOOLS", "smarthome-tools")
    monkeypatch.setenv("OBO_AUD_A2A", "smarthome-a2a")
    monkeypatch.setenv("OBO_CLIENT_IDS", "agent-client")
    monkeypatch.setattr(obo, "Exchanger", _FakeExchanger)
    seen = {}

    def _verify(token, audiences, client_ids):
        seen.update(token=token, audiences=audiences, client_ids=client_ids)
        return {"sub": "s1", "email": "a@b.com", "brand": "aws-a", "token_use": "access"}
    monkeypatch.setattr(user_identity, "verify_exchanged_token", _verify)
    return seen


@pytest.mark.unverified
def test_identity_comes_from_the_exchanged_token(exchange):
    who = caller.verified_caller({"WorkloadAccessToken": "wat-1"})
    assert who.sub == "s1" and who.brand == "aws-a" and who.actor_id == "aws-a_s1"
    # Verified as a derived token for THIS unit's audience from THIS unit's client.
    assert exchange == {"token": "derived-for-smarthome-tools",
                        "audiences": "smarthome-tools", "client_ids": ["agent-client"]}
    assert who.exchanger.workload_token == "wat-1" and who.exchanger.subject == "id_token"


@pytest.mark.unverified
def test_each_gateway_gets_a_token_for_its_own_audience(exchange):
    who = caller.verified_caller({"WorkloadAccessToken": "wat-1"})
    assert who.auth_header == "Bearer derived-for-smarthome-tools"
    assert who.gateway_auth() == ("httpx-auth", "smarthome-tools")
    assert who.a2a_bearer() == "Bearer derived-for-smarthome-a2a"
    # A delegation's token must outlive the specialist's whole turn.
    import obo
    assert who.exchanger.asked[-1] == ("smarthome-a2a", obo.A2A_MIN_TTL)


@pytest.mark.unverified
def test_a_refused_exchange_refuses_the_request(exchange, monkeypatch):
    import obo

    class Refusing(_FakeExchanger):
        def token(self, aud, min_ttl=120, fresh=False):
            raise obo.TokenExchangeError("Invalid subject token")
    monkeypatch.setattr(obo, "Exchanger", Refusing)
    assert caller.verified_caller({"WorkloadAccessToken": "wat-1"}) is None


@pytest.mark.unverified
def test_a_derived_token_that_does_not_verify_refuses_the_request(exchange, monkeypatch):
    def _reject(*a, **k):
        raise user_identity.UserTokenError("token audience 'x' is not this unit's audience")
    monkeypatch.setattr(user_identity, "verify_exchanged_token", _reject)
    assert caller.verified_caller({"WorkloadAccessToken": "wat-1"}) is None


@pytest.mark.unverified
def test_a_runtime_without_exchange_configured_refuses_everyone(monkeypatch, caplog):
    monkeypatch.delenv("OBO_PROVIDER", raising=False)
    with caplog.at_level("ERROR", logger="caller"):
        assert caller.verified_caller({"WorkloadAccessToken": "wat-1"}) is None
    assert "token exchange is not configured" in caplog.text


@pytest.mark.unverified
def test_no_workload_token_is_refused(exchange):
    assert caller.verified_caller({}) is None
    assert caller.verified_caller(None) is None


@pytest.mark.unverified
def test_actor_is_brand_scoped_and_empty_without_a_brand(exchange, monkeypatch):
    monkeypatch.setattr(user_identity, "verify_exchanged_token",
                        lambda *a: {"sub": "s1", "email": " A@b.com ", "brand": "aws-b"})
    who = caller.verified_caller({"WorkloadAccessToken": "wat-1"})
    assert who.actor_id == "aws-b_s1" and who.sub == "s1" and who.email == "A@b.com"
    monkeypatch.setattr(user_identity, "verify_exchanged_token", lambda *a: {"sub": "s2"})
    # No brand claim: no Memory actor at all, rather than a shared default.
    assert caller.verified_caller({"WorkloadAccessToken": "wat-1"}).actor_id == ""


@pytest.mark.unverified
@pytest.mark.parametrize("header", ["Authorization", "authorization",
                                    "X-Amzn-Bedrock-AgentCore-Runtime-Custom-AuthToken"])
def test_an_idtoken_that_arrives_anyway_is_ignored_and_reported(exchange, caplog, header):
    """An allowlist someone widened must not bring the idToken path back."""
    with caplog.at_level("ERROR", logger="caller"):
        who = caller.verified_caller({header: "Bearer secret-idtoken",
                                      "WorkloadAccessToken": "wat-1"})
    # Identity and every credential still come from the exchange.
    assert who.sub == "s1" and who.exchanger is not None
    assert who.auth_header == "Bearer derived-for-smarthome-tools"
    assert who.a2a_bearer() == "Bearer derived-for-smarthome-a2a"
    assert who.token == "derived-for-smarthome-tools"
    # Reported by header name, never by value.
    assert "was ignored" in caplog.text and header.lower() in caplog.text
    assert "secret-idtoken" not in caplog.text


@pytest.mark.unverified
def test_an_idtoken_alone_is_refused_even_when_exchange_is_configured(exchange):
    assert caller.verified_caller({"Authorization": "Bearer a.real.idtoken"}) is None
