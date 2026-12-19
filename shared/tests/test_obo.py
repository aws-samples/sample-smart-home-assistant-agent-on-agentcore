"""The exchanger hands out a token only while it has enough life left.

The service caches derived tokens until they expire and a gateway refuses one in
its last minute, so "whatever Identity returned" is not good enough: these pin the
re-exchange rule, the forced path, and that a refusal carries no token.
"""
import base64
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import obo  # noqa: E402

NOW = 1_800_000_000.0


def _jwt(exp, **claims):
    body = base64.urlsafe_b64encode(json.dumps({"exp": exp, **claims}).encode()).rstrip(b"=")
    return "h." + body.decode() + ".s"


class FakeIdentity:
    """Answers like AgentCore Identity: a cached token unless forced."""

    def __init__(self, cached_ttl, fresh_ttl=300):
        self.cached_ttl, self.fresh_ttl, self.calls = cached_ttl, fresh_ttl, []

    def get_resource_oauth2_token(self, **kw):
        self.calls.append(kw)
        ttl = self.fresh_ttl if kw.get("forceAuthentication") else self.cached_ttl
        return {"accessToken": _jwt(NOW + ttl, aud=kw["audiences"][0], n=len(self.calls))}


def _exchanger(identity, **kw):
    return obo.Exchanger("wat", provider="p", client=identity, clock=lambda: NOW, **kw)


def test_a_token_with_enough_life_is_used_as_is():
    identity = FakeIdentity(cached_ttl=250)
    token = _exchanger(identity).token("tools")
    assert obo.seconds_left(token, NOW) == 250
    assert len(identity.calls) == 1 and "forceAuthentication" not in identity.calls[0]


def test_the_request_names_the_flow_the_audience_and_the_subject_type():
    identity = FakeIdentity(cached_ttl=250)
    _exchanger(identity, subject=obo.SUBJECT_ACCESS_TOKEN).token("smarthome-tools")
    call = identity.calls[0]
    assert call["oauth2Flow"] == "ON_BEHALF_OF_TOKEN_EXCHANGE"
    assert call["audiences"] == ["smarthome-tools"]
    assert call["resourceCredentialProviderName"] == "p"
    # Cognito answers "Unsupported token type" without this.
    assert call["customParameters"] == {
        "subject_token_type": "urn:ietf:params:oauth:token-type:access_token"}


def test_a_cached_token_near_expiry_is_exchanged_again_forced():
    """Identity's cache hands out tokens a gateway is about to refuse."""
    identity = FakeIdentity(cached_ttl=70)
    token = _exchanger(identity).token("tools")
    assert obo.seconds_left(token, NOW) == 300
    assert [bool(c.get("forceAuthentication")) for c in identity.calls] == [False, True]


def test_a_delegation_needs_more_life_than_a_tool_call():
    identity = FakeIdentity(cached_ttl=150)
    ex = _exchanger(identity)
    assert obo.seconds_left(ex.token("tools"), NOW) == 150
    assert obo.seconds_left(ex.token("a2a", min_ttl=obo.A2A_MIN_TTL), NOW) == 300


def test_the_held_token_is_reused_per_audience_until_it_runs_low():
    identity = FakeIdentity(cached_ttl=250)
    clock = [NOW]
    ex = obo.Exchanger("wat", provider="p", client=identity, clock=lambda: clock[0])
    first = ex.token("tools")
    assert ex.token("tools") == first and len(identity.calls) == 1
    ex.token("a2a")
    assert len(identity.calls) == 2, "one audience's token is never handed out for another"
    clock[0] = NOW + 200                       # 50 s left: below the floor
    assert ex.token("tools") != first


def test_fresh_always_asks_cognito_again():
    identity = FakeIdentity(cached_ttl=250)
    ex = _exchanger(identity)
    ex.token("tools")
    ex.token("tools", fresh=True)
    assert identity.calls[-1].get("forceAuthentication") is True


def test_a_refusal_raises_and_names_no_token():
    class Refusing:
        def get_resource_oauth2_token(self, **kw):
            raise RuntimeError("Invalid subject token")
    with pytest.raises(obo.TokenExchangeError, match="refused") as err:
        _exchanger(Refusing()).token("tools")
    assert "wat" not in str(err.value)


def test_no_workload_token_or_no_provider_is_refused(monkeypatch):
    monkeypatch.delenv("OBO_PROVIDER", raising=False)
    with pytest.raises(obo.TokenExchangeError):
        obo.Exchanger("", provider="p")
    with pytest.raises(obo.TokenExchangeError):
        obo.Exchanger("wat")
    assert not obo.configured()


def test_the_workload_token_is_read_from_either_header():
    assert obo.workload_token_from_headers({"WorkloadAccessToken": "w1"}) == "w1"
    assert obo.workload_token_from_headers({"X-Amz-Bedrock-AgentCore-Identity-WAT": "w2"}) == "w2"
    assert obo.workload_token_from_headers({"authorization": "Bearer x"}) == ""
    assert obo.workload_token_from_headers(None) == ""


def test_httpx_auth_puts_a_current_token_on_every_request():
    httpx = pytest.importorskip("httpx")
    identity = FakeIdentity(cached_ttl=250)
    auth = _exchanger(identity).httpx_auth("tools")
    request = httpx.Request("POST", "https://gateway.example/mcp")
    next(auth.auth_flow(request))
    assert request.headers["Authorization"].startswith("Bearer h.")
