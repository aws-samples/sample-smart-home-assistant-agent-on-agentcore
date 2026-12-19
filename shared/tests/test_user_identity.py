"""The verifier accepts a derived access token for this unit, and nothing else.

Signed with a throwaway RSA key and a monkeypatched JWKS, so the real decode path
runs: signature, issuer, expiry, token_use, the audience and the exchange client.
An idToken (`_token`'s default shape) is what must NOT pass.
"""
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import user_identity  # noqa: E402

cryptography = pytest.importorskip("cryptography")
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from jose import jwk, jwt  # noqa: E402

REGION, POOL = "us-west-2", "us-west-2_TEST"
ISS = f"https://cognito-idp.{REGION}.amazonaws.com/{POOL}"


@pytest.fixture(scope="module")
def signer():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM,
                            serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    pub = key.public_key().public_bytes(serialization.Encoding.PEM,
                                        serialization.PublicFormat.SubjectPublicKeyInfo)
    public_jwk = jwk.construct(pub, "RS256").to_dict()
    public_jwk.update({"kid": "k1", "alg": "RS256", "use": "sig"})
    public_jwk = {k: (v.decode() if isinstance(v, bytes) else v)
                  for k, v in public_jwk.items()}
    return pem, {"keys": [public_jwk]}


@pytest.fixture(autouse=True)
def _jwks(monkeypatch, signer):
    monkeypatch.setattr(user_identity, "_jwks", lambda region, pool: signer[1])


def _token(signer, **over):
    now = int(time.time())
    claims = {"sub": "s-1", "email": "a@example.com", "aud": "client-a",
              "iss": ISS, "token_use": "id", "iat": now, "exp": now + 600}
    claims.update(over)
    return jwt.encode(claims, signer[0], algorithm="RS256", headers={"kid": "k1"})


def _access(signer, **over):
    claims = {"token_use": "access", "aud": "smarthome-agents", "client_id": "gw-client",
              "cognito:groups": ["a2a-x"], "brand": "aws-a"}
    claims.update(over)
    return _token(signer, **claims)


def _verify_exchanged(token, audiences="smarthome-agents", clients="gw-client"):
    return user_identity.verify_exchanged_token(token, audiences, clients,
                                                region=REGION, pool_id=POOL)


def test_a_derived_token_for_this_audience_from_the_expected_client_passes(signer):
    claims = _verify_exchanged(_access(signer))
    assert claims["sub"] == "s-1" and claims["brand"] == "aws-a"


def test_a_derived_token_for_another_audience_is_refused(signer):
    with pytest.raises(user_identity.UserTokenError, match="audience"):
        _verify_exchanged(_access(signer, aud="smarthome-a2a"))


def test_a_token_minted_by_another_exchange_client_is_refused(signer):
    """The orchestrator can mint the sub-agent's audience itself; that must not pass."""
    with pytest.raises(user_identity.UserTokenError, match="minted by client"):
        _verify_exchanged(_access(signer, client_id="agent-client"))


def test_an_idtoken_is_refused_even_with_the_right_audience_and_client(signer):
    with pytest.raises(user_identity.UserTokenError, match="token_use"):
        _verify_exchanged(_token(signer, aud="smarthome-agents", client_id="gw-client"))


def test_a_managed_login_idtoken_is_refused_for_its_type_not_its_at_hash(signer):
    """Authorization-code idTokens carry at_hash; the refusal must still name token_use."""
    with pytest.raises(user_identity.UserTokenError, match="token_use"):
        _verify_exchanged(_token(signer, aud="smarthome-agents", client_id="gw-client",
                                 at_hash="nJ9mXr5jHd0yRjVvYbTt-w"))


def test_the_module_has_no_idtoken_verifier():
    """The switch back to idTokens was a function. It stays gone."""
    assert not hasattr(user_identity, "verify_user_token")
    assert not hasattr(user_identity, "allowed_audiences")


def test_a_foreign_issuer_is_refused(signer):
    with pytest.raises(user_identity.UserTokenError):
        _verify_exchanged(_access(signer, iss="https://evil.example.com"))


def test_an_unconfigured_audience_or_client_refuses_rather_than_accepts(signer):
    for audiences, clients in (("", "gw-client"), ("smarthome-agents", ""), (None, None)):
        with pytest.raises(user_identity.UserTokenError, match="not configured"):
            _verify_exchanged(_access(signer), audiences, clients)


def test_an_expired_derived_token_is_refused(signer):
    old = int(time.time()) - 600
    with pytest.raises(user_identity.UserTokenError):
        _verify_exchanged(_access(signer, iat=old - 300, exp=old))
