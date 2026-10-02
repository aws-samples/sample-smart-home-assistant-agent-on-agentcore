"""Who is calling this runtime, read only from a verified token.

The identity of a turn decides whose memory is read, whose skills and prompt are
loaded, whose devices the tools address and which knowledge-base documents are in
scope. Per-user DynamoDB rows are keyed by `sub` (`Caller.user_key`); Memory by
`{brand}_{sub}` (`Caller.actor_id`). It used to come from `payload["userId"]`, a field the client writes: any
signed-in user could name another user's email in the body and get that user's
memory and settings, while the device tools stayed safe only because they took
`sub` from the token. One request, two identities.

Now there is one source. The Runtime's CUSTOM_JWT authorizer validates the
`Authorization` bearer at the edge, and this module validates it again
(`user_identity.verify_user_token`) because a deploy that silently reverts the
runtime to AWS_IAM would otherwise leave the container believing whatever token
arrived. The body's `userId` is ignored.

Import-light on purpose so tests and the voice path can use it without strands.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Mapping

import memory_actor
import user_identity

logger = logging.getLogger(__name__)

# The header the chatbot used while this runtime was AWS_IAM, when `Authorization`
# could not be allowlisted. Still read so a rollback to AWS_IAM keeps working; the
# token in it is verified exactly like a bearer, so it widens nothing.
LEGACY_TOKEN_HEADER = "x-amzn-bedrock-agentcore-runtime-custom-authtoken"


@dataclass(frozen=True)
class Caller:
    """The verified end user behind one request."""

    sub: str
    email: str
    claims: Mapping[str, Any]
    token: str

    @property
    def brand(self) -> str:
        """The brand claim the pre-token trigger put on the token, or "" if none."""
        return str(self.claims.get("brand") or "").strip()

    @property
    def actor_id(self) -> str:
        """The AgentCore Memory actor this user's memory is stored under.

        `{brand}_{sub}` (memory_actor.memory_actor_id). It used to be the email,
        which put two brands' users with one email in one memory. "" when the token
        carries no brand claim: that request reads and writes no memory at all.
        Memory ONLY — DynamoDB rows use `user_key`.
        """
        return memory_actor.memory_actor_id(sub=self.sub, brand=self.brand)

    @property
    def user_key(self) -> str:
        """The key every per-user DynamoDB row is stored under: the Cognito `sub`.

        Not the email. Several brands share one user pool, and a brand that
        federates its own IdP can produce a user with the SAME email as a user of
        another brand — keyed by email, the two would share skills, settings,
        prompts and sub-agent grants. `sub` is immutable and unique in the pool.
        """
        return self.sub

    @property
    def auth_header(self) -> str:
        """The same verified token, as the bearer forwarded to the gateways."""
        return f"Bearer {self.token}"


def bearer_token(headers: Mapping[str, Any] | None) -> str | None:
    """The raw token from `Authorization` (or the legacy header), or None."""
    if not headers or not hasattr(headers, "items"):
        return None
    lowered = {str(k).lower(): v for k, v in headers.items()}
    value = lowered.get("authorization") or lowered.get(LEGACY_TOKEN_HEADER)
    if not value:
        return None
    value = str(value).strip()
    if value.lower().startswith("bearer "):
        value = value.split(" ", 1)[1].strip()
    return value or None


def verified_caller(headers: Mapping[str, Any] | None) -> Caller | None:
    """The verified caller, or None when there is no token or it does not verify.

    None means "refuse the request". There is no fallback identity: a shared
    default actor would pool unrelated users' memory into one namespace.
    """
    token = bearer_token(headers)
    if not token:
        logger.warning("request carries no user token; refusing")
        return None
    try:
        claims = user_identity.verify_user_token(token)
    except user_identity.UserTokenError as exc:
        # The reason, never the token: a live credential must not reach the logs.
        logger.warning("user token rejected: %s", exc)
        return None
    return Caller(sub=str(claims.get("sub") or ""),
                  email=str(claims.get("email") or "").strip(),
                  claims=claims, token=token)
