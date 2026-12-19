"""Who is calling this runtime, read only from a verified token.

The identity of a turn decides whose memory is read, whose skills and prompt are
loaded, whose devices the tools address and which knowledge-base documents are in
scope. Per-user DynamoDB rows are keyed by `sub` (`Caller.user_key`); Memory by
`{brand}_{sub}` (`Caller.actor_id`). It used to come from `payload["userId"]`, a field the client writes: any
signed-in user could name another user's email in the body and get that user's
memory and settings, while the device tools stayed safe only because they took
`sub` from the token. One request, two identities.

Now there is one source: a token Cognito signed for this user, verified here. The
body's `userId` is ignored.

Which token: NOT the user's idToken. The Runtime's CUSTOM_JWT authorizer validates
the idToken at the edge and keeps it (`Authorization` is off the header allowlist),
and the container receives an opaque workload access token instead. `obo.Exchanger`
exchanges that for a five-minute access token bound to the tools gateway's
audience, and identity is read from THAT token after
`user_identity.verify_exchanged_token` checks its signature, audience and the
exchange client that minted it. The same exchanger then supplies the token for
every gateway call, per call, so nothing the agent holds outlives five minutes or
is accepted anywhere but the audience it was minted for.

That is the only path. Until 2026-12-18 an idToken that did arrive (because
`Authorization` had been put back on the allowlist) was verified and forwarded, as
a rollback that needed no deploy. It was also a way to put the browser's token back
into the agent by configuration alone, so it is gone: a user token in the request
headers is never read as identity and never forwarded, and its presence is logged
as a misconfiguration (`_warn_if_user_token_arrived`). Going back takes a code
change and a deploy.

Verification happens here even though the edge already did it, because a deploy
that silently reverts the runtime to AWS_IAM would otherwise leave the container
believing whatever token arrived.

Import-light on purpose so tests and the voice path can use it without strands.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Mapping

import memory_actor
import obo
import user_identity

logger = logging.getLogger(__name__)

# Headers that would carry the END USER's own token into this container. Neither is
# on the runtime's allowlist, so neither should ever be here; they are named only so
# their arrival can be reported. The second is what the chatbot used while this
# runtime was AWS_IAM.
USER_TOKEN_HEADERS = ("authorization",
                      "x-amzn-bedrock-agentcore-runtime-custom-authtoken")


@dataclass(frozen=True)
class Caller:
    """The verified end user behind one request."""

    sub: str
    email: str
    claims: Mapping[str, Any]
    # The derived tools-gateway token this request's identity was read from. A live
    # credential (five minutes): kept out of the generated repr, so formatting a
    # Caller into a log line or an assertion message cannot print it.
    token: str = field(repr=False)
    # What every later credential is asked of. `verified_caller` always sets it; a
    # Caller built without one (unit tests) hands out `token` as it stands.
    exchanger: Any = field(default=None, repr=False)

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
        """A bearer for the tools gateway, and the token this turn reads claims from.

        A current derived token, re-exchanged when the held one runs low. Never
        the user's idToken: this container does not have it.
        """
        if self.exchanger is not None:
            return self.exchanger.bearer(obo.audience("tools"))
        return f"Bearer {self.token}"

    def gateway_auth(self):
        """An `httpx.Auth` for a tools-gateway client that outlives one token, or None.

        A derived token lasts five minutes and a gateway refuses it in its last
        one, so an MCP session of a long turn or a voice call must ask again on
        every request. None only for a Caller without an exchanger (unit tests):
        then `auth_header` is used as a fixed header.
        """
        if self.exchanger is None:
            return None
        return self.exchanger.httpx_auth(obo.audience("tools"))

    def a2a_bearer(self) -> str:
        """A bearer for the A2A gateway, with enough life for a whole delegation.

        Its own audience: the tools-gateway token is refused there. The A2A gateway
        exchanges it again for the sub-agent, and that one is capped by this one,
        hence the longer floor (obo.A2A_MIN_TTL).
        """
        if self.exchanger is not None:
            return self.exchanger.bearer(obo.audience("a2a"), obo.A2A_MIN_TTL)
        return f"Bearer {self.token}"


def _warn_if_user_token_arrived(headers: Mapping[str, Any] | None) -> None:
    """Say so, loudly, when the end user's own token reached this container.

    It is not read: not as identity, not to forward. But it should not be here at
    all, and the only way it gets here is a runtime whose header allowlist was
    widened, so the log line is how that is noticed. Never logs the value.
    """
    if not headers or not hasattr(headers, "items"):
        return
    present = sorted(str(k).lower() for k, v in headers.items()
                     if v and str(k).lower() in USER_TOKEN_HEADERS)
    if present:
        logger.error(
            "a user token arrived in %s and was ignored: this runtime's "
            "requestHeaderAllowlist must not list it (run "
            "scripts/restore-text-runtime-config.py)", ", ".join(present))


def _workload_token(headers: Mapping[str, Any] | None) -> str:
    """The workload access token AgentCore put on this request, or ""."""
    try:
        from bedrock_agentcore.runtime.context import BedrockAgentCoreContext
        token = BedrockAgentCoreContext.get_workload_access_token()
        if token:
            return str(token)
    except Exception:  # noqa: BLE001 - not under the AgentCore app (tests, local)
        pass
    return obo.workload_token_from_headers(headers)


def _exchanged_caller(workload_token: str) -> Caller | None:
    """The caller behind a workload access token, by token exchange. None if refused."""
    try:
        exchanger = obo.Exchanger(workload_token, subject=obo.SUBJECT_ID_TOKEN)
        token = exchanger.token(obo.audience("tools"))
        claims = user_identity.verify_exchanged_token(
            token, obo.audience("tools"), obo.accepted_clients())
    except (obo.TokenExchangeError, user_identity.UserTokenError) as exc:
        # A signed-out or disabled user lands here too: Cognito refuses the exchange.
        logger.warning("token exchange did not yield a verified user: %s", exc)
        return None
    # Kept as a positive marker: the line to count when checking from the logs that
    # turns are being identified this way.
    logger.info("caller verified by token exchange (no idToken in this container)")
    return Caller(sub=str(claims.get("sub") or ""),
                  email=str(claims.get("email") or "").strip(),
                  claims=claims, token=token, exchanger=exchanger)


def verified_caller(headers: Mapping[str, Any] | None) -> Caller | None:
    """The verified caller, or None when the workload token yields no verified user.

    None means "refuse the request". There is no fallback identity: a shared
    default actor would pool unrelated users' memory into one namespace. And there
    is no second path: identity comes from the workload access token by token
    exchange, or the request is refused. A user token in the headers changes
    nothing about that.
    """
    _warn_if_user_token_arrived(headers)
    if not obo.configured():
        logger.error("token exchange is not configured on this runtime (OBO_* "
                     "environment); refusing, there is no other source of identity")
        return None
    workload_token = _workload_token(headers)
    if not workload_token:
        logger.warning("request carries no workload access token; refusing")
        return None
    return _exchanged_caller(workload_token)
