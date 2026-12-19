"""Verify the derived access token a sub-agent receives on an A2A hop.

COPY of shared/user_identity.py for the A2A sub-agents, whose CodeZip is built from
a2a-agent-registry/ (deploy.py copies common/ as a package). Edit the canonical file
and copy it here; shared/tests/test_user_identity_parity.py fails on any drift.

Body anchor: every line from here on must match the canonical file.

Every unit verifies, even though its Runtime's CUSTOM_JWT authorizer already did.
`agentcore deploy` and a careless `UpdateAgentRuntime` (a full PUT) both silently
revert a runtime to AWS_IAM, after which the edge validates nothing about the user
and a body-supplied identity would be believed. Checking here makes that revert a
refused request instead of a cross-user read.

There is deliberately no idToken verifier in this module. Until 2026-12 there was
one (`verify_user_token`), and with it a unit could be put back to accepting the
browser's own token by configuration alone. Removing the function removes the
switch: accepting an idToken again takes a code change and a deploy.

Note this module never logs the token itself: a unit holds a live credential for
the length of a request, and a token in CloudWatch outlives the request by the log
retention period.
"""

from __future__ import annotations

import logging
import os
import time
from functools import lru_cache
from typing import Any

logger = logging.getLogger(__name__)

# Cognito's own guidance for token validation. Small enough that an expired token
# stays rejected, large enough to absorb ordinary clock drift between hosts.
CLOCK_SKEW_SECONDS = 60


class UserTokenError(Exception):
    """Raised when a token that claims to name a user cannot be trusted."""


@lru_cache(maxsize=4)
def _jwks_for(region: str, pool_id: str, _bucket: int) -> dict[str, Any]:
    """Fetch the pool's JWKS.

    Cached, but with a time bucket in the key so a key rotation is picked up
    within the hour instead of requiring a redeploy. Cognito rotates signing keys
    without notice, and a permanently cached JWKS turns that into a total outage
    where every request fails signature validation.
    """
    import httpx

    url = f"https://cognito-idp.{region}.amazonaws.com/{pool_id}/.well-known/jwks.json"
    resp = httpx.get(url, timeout=5)
    resp.raise_for_status()
    return resp.json()


def _jwks(region: str, pool_id: str) -> dict[str, Any]:
    return _jwks_for(region, pool_id, int(time.time() // 3600))


def _signed_claims(token: str, region: str | None, pool_id: str | None) -> dict[str, Any]:
    """The claims of a token this pool signed and that has not expired.

    Signature (by `kid`, against the pool's JWKS), issuer and expiry only. Which
    KIND of token it is and who it was issued for are `verify_exchanged_token`'s
    rules. Never call this as an identity check on its own: an idToken and a
    user's own access token pass it too, and neither is accepted by any unit.
    """
    from jose import jwt
    from jose.exceptions import JWTError

    region = region or os.environ.get("COGNITO_REGION") or os.environ.get("AWS_REGION", "")
    pool_id = pool_id or os.environ.get("COGNITO_USER_POOL_ID", "")

    if not region or not pool_id:
        raise UserTokenError(
            "COGNITO_REGION / COGNITO_USER_POOL_ID are not configured, so the "
            "token cannot be verified"
        )

    token = (token or "").strip()
    if token.lower().startswith("bearer "):
        token = token.split(" ", 1)[1].strip()
    if not token:
        raise UserTokenError("empty user token")

    try:
        header = jwt.get_unverified_header(token)
    except JWTError as exc:
        raise UserTokenError(f"malformed token header: {exc}") from exc

    kid = header.get("kid")
    if not kid:
        raise UserTokenError("token header has no kid")

    try:
        jwks = _jwks(region, pool_id)
    except Exception as exc:
        raise UserTokenError(f"could not fetch JWKS: {exc}") from exc

    key = next((k for k in jwks.get("keys", []) if k.get("kid") == kid), None)
    if key is None:
        # Could be a rotation the cache hasn't seen; drop the bucket and retry once.
        _jwks_for.cache_clear()
        try:
            jwks = _jwks(region, pool_id)
        except Exception as exc:
            raise UserTokenError(f"could not refetch JWKS: {exc}") from exc
        key = next((k for k in jwks.get("keys", []) if k.get("kid") == kid), None)
    if key is None:
        raise UserTokenError(f"no signing key matches kid={kid}")

    issuer = f"https://cognito-idp.{region}.amazonaws.com/{pool_id}"
    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=[key.get("alg", "RS256")],
            issuer=issuer,
            options={
                # The audience is checked below against a LIST, which python-jose's
                # single-string `audience=` cannot express.
                "verify_aud": False,
                "verify_exp": True,
                "verify_iat": True,
                "verify_signature": True,
                # `at_hash` is an idToken claim, and python-jose refuses a token
                # carrying one unless the access token issued WITH it is passed too.
                # Left off so an idToken that reaches a unit is refused below for
                # what it is (`token_use`), not for a hash nobody here can check.
                "verify_at_hash": False,
                # python-jose reads the skew allowance from `options["leeway"]`.
                "leeway": CLOCK_SKEW_SECONDS,
            },
        )
    except JWTError as exc:
        raise UserTokenError(f"token rejected: {exc}") from exc
    return claims


def verify_exchanged_token(
    token: str,
    audiences: str | list[str] | None,
    client_ids: str | list[str] | None,
    region: str | None = None,
    pool_id: str | None = None,
) -> dict[str, Any]:
    """Verify an access token derived for this unit by token exchange. Returns its claims.

    The only token a unit takes identity from: AgentCore Identity (or the A2A gateway) exchanged the
    user's token at Cognito for a five-minute access token bound to one audience.
    It still names the USER (`sub`, `cognito:groups`, `brand`, `email`), because the
    exchange is an impersonation and the pre-token trigger runs on it.

    Three rules, and each closes a different hole:

      - `token_use == "access"`. An idToken is not accepted, here or by any other
        function of this module: it opens the Runtime edge and nothing behind it.
      - `aud` is one of `audiences`. A token derived for another audience (the A2A
        gateway's, say) is refused, so a token leaked from one hop is no use at the
        next.
      - `client_id` is one of `client_ids`: WHICH exchange client minted it. Any
        exchange client of the pool can ask for any audience, so the audience alone
        does not prove the token came through the hop it should have. A sub-agent
        lists the A2A gateway's client only; a token the orchestrator minted for
        the sub-agent's audience itself, to go around the gateway, is refused.

    Both lists must be configured. An empty one is a configuration error and is
    refused, not read as "any".
    """
    def _as_list(value):
        raw = value if isinstance(value, list) else str(value or "").split(",")
        return [str(v).strip() for v in raw if v and str(v).strip()]

    want_aud, want_clients = _as_list(audiences), _as_list(client_ids)
    if not want_aud or not want_clients:
        raise UserTokenError(
            "the accepted audience and exchange client are not configured, so a "
            "derived token cannot be checked")

    claims = _signed_claims(token, region, pool_id)

    if claims.get("token_use") != "access":
        raise UserTokenError(
            f"token_use is {claims.get('token_use')!r}, expected 'access' — this "
            f"path accepts only a token derived by token exchange")
    aud = claims.get("aud")
    got_aud = aud if isinstance(aud, list) else [aud]
    if not any(a in want_aud for a in got_aud):
        raise UserTokenError(
            f"token audience {aud!r} is not this unit's audience")
    if claims.get("client_id") not in want_clients:
        raise UserTokenError(
            f"token was minted by client {claims.get('client_id')!r}, which is not "
            f"an exchange client this unit accepts")
    if not claims.get("sub"):
        raise UserTokenError("token has no sub")
    return claims
