"""Exchange the caller's inbound token for a short-lived token bound to one audience.

Why this exists
---------------
The agents used to hold the end user's Cognito idToken and forward it: to the tools
gateway, to the A2A gateway, and from there into every sub-agent. One hour of the
user's whole identity sat in the memory of a process that runs a model over text it
does not control, and the same token was accepted by every audience in the system.

Now the idToken stops at the Runtime edge. AgentCore validates it, keeps it, and
hands the container an opaque **workload access token** instead. That token names
this workload acting for that user and is useless to anyone without this runtime's
IAM role. With it, AgentCore Identity exchanges the user's token at Cognito
(RFC 8693, impersonation) for an ACCESS token that

  - is good for ONE audience (`aud`), so the tools gateway refuses a token minted
    for the A2A gateway and the other way round;
  - lives five minutes, and never longer than the token it was derived from;
  - is recomputed by the pre-token trigger on every exchange, so it carries the
    grants and brand the user has NOW, and a user who was signed out or disabled
    cannot be exchanged for at all.

Three things about the service that the code below is shaped by, all measured
(2026-12-09 and 2026-12-17), none of them obvious from the API reference:

  - **Identity caches the derived token** per inbound token until it expires, and
    hands it out again without asking Cognito. `forceAuthentication` bypasses and
    replaces the cache.
  - **The cache hands out tokens that are about to stop working.** A gateway refuses
    a token in its last 60 seconds, and Identity renews at about the same point, so
    a cached token can arrive already refused. Hence `min_ttl`: a token with less
    life than the caller needs is exchanged again, forced.
  - **A derived token is a ceiling for everything derived from it.** The A2A gateway
    exchanges ours for the sub-agent's, and the sub-agent exchanges that for the
    tools gateway's; each is capped by the one before. A delegation therefore asks
    for a token with enough life left for the whole chain (`A2A_MIN_TTL`).

Cognito answers "Unsupported token type" unless `subject_token_type` is sent
explicitly, which is why it is a custom parameter and not left to the default.

This module is copied into each deployment unit (agent/, a2a-agent-registry/common/);
shared/tests/test_obo_parity.py fails on drift. It imports nothing from the repo, so
the same file works under either unit's import layout.

Body anchor: every line from here on must match the canonical file.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import threading
import time
from typing import Any, Callable, Mapping

logger = logging.getLogger(__name__)

# The headers AgentCore Runtime delivers the workload access token on, lower-cased.
WORKLOAD_TOKEN_HEADERS = ("workloadaccesstoken", "x-amz-bedrock-agentcore-identity-wat")

SUBJECT_ID_TOKEN = "id_token"
SUBJECT_ACCESS_TOKEN = "access_token"
_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:"

# Seconds of life a token must still have to be handed out. A gateway refuses a
# token inside its last 60 s, so 120 leaves a minute for the call itself.
DEFAULT_MIN_TTL = 120
# A delegation's token is the ceiling for the sub-agent's whole turn: its own
# exchange for the tools gateway, plus every tool call it makes, each needing 60 s
# of life. The orchestrator waits 55 s for a specialist, so 180 covers the turn.
A2A_MIN_TTL = 180


class TokenExchangeError(Exception):
    """The exchange was refused or could not be made. Carries no token."""


def provider_name() -> str:
    """This unit's AgentCore Identity credential provider, or "" when not configured."""
    return os.environ.get("OBO_PROVIDER", "").strip()


def configured() -> bool:
    return bool(provider_name())


def audience(kind: str) -> str:
    """The audience this unit asks for: `tools` or `a2a` (OBO_AUD_TOOLS / OBO_AUD_A2A)."""
    return os.environ.get(f"OBO_AUD_{kind.upper()}", "").strip()


def accepted_clients() -> list[str]:
    """The exchange clients whose derived tokens this unit takes identity from."""
    return [c.strip() for c in os.environ.get("OBO_CLIENT_IDS", "").split(",") if c.strip()]


def workload_token_from_headers(headers: Mapping[str, Any] | None) -> str:
    """The workload access token from raw request headers, or ""."""
    if not headers or not hasattr(headers, "items"):
        return ""
    lowered = {str(k).lower(): v for k, v in headers.items()}
    for name in WORKLOAD_TOKEN_HEADERS:
        value = lowered.get(name)
        if value:
            return str(value).strip()
    return ""


def unverified_claims(token: str) -> dict:
    """A JWT's payload, NOT verified. For reading `exp` and `token_use` only.

    Never a source of identity: the verified path is user_identity.py.
    """
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return claims if isinstance(claims, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def seconds_left(token: str, now: float | None = None) -> float:
    """Seconds until the token's `exp`; 0 when it cannot be read."""
    try:
        return float(unverified_claims(token).get("exp") or 0) - (now or time.time())
    except (TypeError, ValueError):
        return 0.0


def _identity_client(region: str | None):
    import boto3
    return boto3.client("bedrock-agentcore", region_name=region
                        or os.environ.get("AWS_REGION") or "us-west-2")


class Exchanger:
    """One caller's token exchanges, for the life of a request, turn or voice session.

    Holds the workload access token and the tokens derived with it, per audience.
    Not shared between callers: the workload token names one user. Thread-safe,
    because Strands calls tools from its own threads and the MCP transport asks for
    a token from its own loop.

    `subject` is the type of the token the Runtime authenticated this request with:
    the user's idToken at the orchestrator, a derived access token at a sub-agent.
    """

    def __init__(self, workload_token: str, *, subject: str = SUBJECT_ID_TOKEN,
                 provider: str | None = None, region: str | None = None,
                 client: Any = None, clock: Callable[[], float] = time.time):
        if not workload_token:
            raise TokenExchangeError("no workload access token on this request")
        self._workload_token = workload_token
        self._subject = subject
        self._provider = provider or provider_name()
        if not self._provider:
            raise TokenExchangeError("OBO_PROVIDER is not configured")
        self._region = region
        self._client = client
        self._clock = clock
        self._lock = threading.Lock()
        self._tokens: dict[str, str] = {}

    def _fetch(self, aud: str, force: bool) -> str:
        if self._client is None:
            self._client = _identity_client(self._region)
        kwargs: dict[str, Any] = {}
        if force:
            kwargs["forceAuthentication"] = True
        try:
            resp = self._client.get_resource_oauth2_token(
                workloadIdentityToken=self._workload_token,
                resourceCredentialProviderName=self._provider,
                oauth2Flow="ON_BEHALF_OF_TOKEN_EXCHANGE",
                scopes=["openid"],
                audiences=[aud],
                customParameters={"subject_token_type": _TOKEN_TYPE + self._subject},
                **kwargs)
        except Exception as exc:  # noqa: BLE001
            # The reason, never a token. A signed-out or disabled user lands here.
            raise TokenExchangeError(
                f"token exchange for {aud!r} was refused: {type(exc).__name__}: "
                f"{str(exc)[:200]}") from exc
        token = resp.get("accessToken") or ""
        if not token:
            raise TokenExchangeError(f"token exchange for {aud!r} returned no token")
        return token

    def token(self, aud: str, min_ttl: float = DEFAULT_MIN_TTL, fresh: bool = False) -> str:
        """A token for `aud` with at least `min_ttl` seconds of life left.

        `fresh` skips every cache and asks Cognito again, which is what makes a
        revoked grant take effect now rather than at the cached token's expiry.
        """
        if not aud:
            raise TokenExchangeError("no audience configured for this exchange")
        with self._lock:
            now = self._clock()
            held = self._tokens.get(aud)
            if held and not fresh and seconds_left(held, now) > min_ttl:
                return held
            token = "" if fresh else self._fetch(aud, force=False)
            if not token or seconds_left(token, now) <= min_ttl:
                # Identity's own cache answered with a token too close to expiry
                # (or the caller wants a fresh one): exchange again, for real.
                token = self._fetch(aud, force=True)
            self._tokens[aud] = token
            return token

    def bearer(self, aud: str, min_ttl: float = DEFAULT_MIN_TTL, fresh: bool = False) -> str:
        return f"Bearer {self.token(aud, min_ttl, fresh)}"

    def httpx_auth(self, aud: str, min_ttl: float = DEFAULT_MIN_TTL):
        """An `httpx.Auth` that puts a current token on EVERY request.

        For a client that outlives one token: the MCP session of a long turn or of a
        voice call. A header fixed when the client was built would start being
        refused four minutes in.
        """
        import httpx

        exchanger = self

        class _Bearer(httpx.Auth):
            def auth_flow(self, request):
                request.headers["Authorization"] = exchanger.bearer(aud, min_ttl)
                yield request

        return _Bearer()
