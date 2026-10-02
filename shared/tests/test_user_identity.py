"""The verifier accepts exactly the configured app clients' idTokens.

Signed with a throwaway RSA key and a monkeypatched JWKS, so the real decode path
runs: signature, issuer, expiry, token_use and the audience LIST.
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


def _verify(token, clients):
    return user_identity.verify_user_token(token, region=REGION, pool_id=POOL,
                                           client_id=clients)


def test_accepts_any_listed_client(signer):
    assert _verify(_token(signer, aud="client-b"), "client-a,client-b")["sub"] == "s-1"
    assert _verify(_token(signer), ["client-a"])["email"] == "a@example.com"


def test_refuses_unlisted_client(signer):
    with pytest.raises(user_identity.UserTokenError, match="audience"):
        _verify(_token(signer, aud="client-x"), "client-a,client-b")


def test_no_configured_audience_refuses_rather_than_opens(signer, monkeypatch):
    monkeypatch.delenv("COGNITO_APP_CLIENT_IDS", raising=False)
    monkeypatch.delenv("COGNITO_APP_CLIENT_ID", raising=False)
    with pytest.raises(user_identity.UserTokenError, match="not configured"):
        _verify(_token(signer), None)


def test_env_list_wins_over_legacy_single(monkeypatch):
    monkeypatch.setenv("COGNITO_APP_CLIENT_IDS", "a, b ,")
    monkeypatch.setenv("COGNITO_APP_CLIENT_ID", "legacy")
    assert user_identity.allowed_audiences() == ["a", "b"]
    monkeypatch.delenv("COGNITO_APP_CLIENT_IDS")
    assert user_identity.allowed_audiences() == ["legacy"]


def test_access_token_is_not_an_identity(signer):
    with pytest.raises(user_identity.UserTokenError, match="token_use"):
        _verify(_token(signer, token_use="access"), "client-a")


def test_expired_and_foreign_issuer_refused(signer):
    old = int(time.time()) - 3600
    with pytest.raises(user_identity.UserTokenError):
        _verify(_token(signer, iat=old - 600, exp=old), "client-a")
    with pytest.raises(user_identity.UserTokenError):
        _verify(_token(signer, iss="https://evil.example.com"), "client-a")


def test_a_managed_login_token_with_at_hash_is_accepted(signer):
    """Authorization-code idTokens carry at_hash; the access token is never sent here."""
    claims = user_identity.verify_user_token(
        _token(signer, at_hash="nJ9mXr5jHd0yRjVvYbTt-w"), region=REGION, pool_id=POOL,
        client_id="client-a")
    assert claims["sub"] == "s-1"
