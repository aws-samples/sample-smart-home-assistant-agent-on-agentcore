"""Token exchange (on-behalf-of) settings, defined once for every script that writes them.

The agents do not hold the end user's idToken (see shared/obo.py for why and how).
What that needs, outside the code, is spread over five kinds of resource, and each
has its own writer:

  Cognito                 resource servers (the audiences) and one exchange client per
                          hop, with AgentCore Identity credential providers named
                          after them                          cdk/lib/smarthome-stack.ts
  orchestrator runtimes   env naming their provider and audiences; `Authorization`
                          OFF the header allowlist            runtime_inbound.py
  sub-agent runtimes      env; an authorizer that accepts only the sub-agents'
                          audience from the gateway's client, on a request the
                          A2A gateway itself forwarded        a2a-agent-registry/deploy.py
  gateways                the derived audiences in `allowedAudience`; A2A targets
                          that exchange instead of passing through      setup-obo.py
  IAM                     each role may exchange through its OWN provider only
                                     the writer of the runtime; setup-obo.py for the
                                     gateway role

They must agree, and they used to have nothing to agree about. This module is the
one place the names and shapes live, so a writer cannot spell an audience its reader
does not accept. Pure: no AWS calls, so the rules are testable; the calls are in
scripts/exchange_ops.py.

There is no off. The agents' code has one identity path (the exchange) and nothing
behind the entry points accepts a user's idToken, so every writer here converges on
that one state and none can leave it. Until 2026-12-18 this module had the other
direction too (`SMARTHOME_FORWARD_IDTOKEN=1`, passthrough targets, unlocked doors,
gateways that also took idTokens), as a rollback that needed no deploy. It was
removed for the same reason it was convenient: one environment variable on one
script run put the browser's token back inside the agents. Going back now takes a
revert of the code and a redeploy.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Mapping

# A credential provider is named after the exchange client it holds
# (cdk/lib/smarthome-stack.ts, `oboExchange`).
AGENT_PROVIDER = "smarthome-obo-agent"
GATEWAY_PROVIDER = "smarthome-obo-a2a-gateway"
SUB_AGENT_PROVIDER = "smarthome-obo-sub-agent"

ROLE_POLICY_NAME = "TokenExchangeAccess"

_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:"

# Every variable `orchestrator_env` / `sub_agent_env` can set.
ENV_KEYS = ("OBO_PROVIDER", "OBO_AUD_TOOLS", "OBO_AUD_A2A", "OBO_AUD_SELF", "OBO_CLIENT_IDS")

# The header that would carry the user's idToken into a container, in both of the
# spellings a runtime has ever allowlisted. No runtime of the orchestrator lists
# either (runtime_inbound.header_allowlist).
USER_TOKEN_HEADERS = ("authorization",
                      "x-amzn-bedrock-agentcore-runtime-custom-authtoken")


class NotProvisioned(ValueError):
    """The stack carries no (or only some) token-exchange outputs."""


@dataclass(frozen=True)
class Settings:
    """The audiences and exchange clients of one deployment."""

    aud_tools: str
    aud_a2a: str
    aud_agents: str
    agent_client: str
    gateway_client: str
    sub_agent_client: str


def settings(cdk_out: Mapping[str, Any]) -> Settings:
    """This deployment's token-exchange settings, read from the CDK outputs.

    Raises `NotProvisioned` when the stack lacks the `Obo*` outputs, all or some of
    them. That is never read as "run without exchange": the agents have no other
    way to learn who is calling, so a writer that carried on would configure
    runtimes that refuse every request. Deploy the CDK stack first.
    """
    keys = ("OboAudienceTools", "OboAudienceA2a", "OboAudienceAgents",
            "OboAgentClientId", "OboA2aGatewayClientId", "OboSubAgentClientId")
    values = [str(cdk_out.get(k) or "").strip() for k in keys]
    if not all(values):
        missing = [k for k, v in zip(keys, values) if not v]
        raise NotProvisioned(
            f"token exchange is not provisioned: the stack outputs lack {missing}. "
            f"Deploy the CDK stack (cdk/lib/smarthome-stack.ts) before this script; "
            f"there is no mode without it")
    return Settings(*values)


def orchestrator_env(s: Settings) -> dict[str, str]:
    """What agent/caller.py and agent/obo.py read on the text, bundles and voice runtimes."""
    return {
        "OBO_PROVIDER": AGENT_PROVIDER,
        "OBO_AUD_TOOLS": s.aud_tools,
        "OBO_AUD_A2A": s.aud_a2a,
        # Identity is read from the tools-gateway token this runtime's own client minted.
        "OBO_CLIENT_IDS": s.agent_client,
    }


def sub_agent_env(s: Settings) -> dict[str, str]:
    """What a sub-agent's common/server.py and common/obo.py read."""
    return {
        "OBO_PROVIDER": SUB_AGENT_PROVIDER,
        "OBO_AUD_TOOLS": s.aud_tools,
        # The audience of the token it RECEIVES, and the only client it accepts one
        # from: the A2A gateway's.
        "OBO_AUD_SELF": s.aud_agents,
        "OBO_CLIENT_IDS": s.gateway_client,
    }


def gateway_only(gateway_arn: str) -> dict:
    """`allowedWorkloadConfiguration` admitting requests the A2A gateway forwarded.

    AgentCore accepts a request at such a door only when its workload identity
    chain includes the listed gateway; a direct call is refused with "Transaction
    token required", whatever bearer it carries.
    """
    if not gateway_arn:
        raise ValueError("the A2A gateway's ARN is needed to pin a door to it")
    return {"hostingEnvironments": [{"arn": gateway_arn}]}


_DOOR_FIELDS = ("allowedAudience", "allowedClients", "allowedWorkloadConfiguration")


def sub_agent_authorizer(jwt: Mapping[str, Any], s: Settings, gateway_arn: str = "") -> dict:
    """A sub-agent Runtime's `customJWTAuthorizer`: the front door, closed.

    `jwt` supplies everything else (the discovery URL and the `cognito:groups` door
    claim) and is not modified.

    ONLY the sub-agents' audience, and ONLY from the A2A gateway's exchange client.
    Both, because any exchange client of the pool can request any audience: the
    audience alone would let the orchestrator mint this token itself and call the
    runtime around the gateway (measured 2026-12-17). No app client is in the
    audience, so the user's own idToken does not open this door, directly or passed
    through the gateway, and the container refuses one as well
    (common/server.resolve_caller).

    And ONLY on a request the A2A gateway forwarded (`gateway_only`). The client
    says who minted the token, not who is presenting it: a principal with IAM
    rights on the gateway's credential provider can mint the same token and call
    the runtime directly, past Cedar, the guardrail and the gateway's audit trail.
    Measured 2026-12-21: with the gateway listed, that call is refused and the
    gateway's own is answered. It works because the targets EXCHANGE, so the
    gateway authenticates as itself and stamps the request; under JWT passthrough
    the same setting refused the gateway too (2026-10-03, 2026-12-03).

    `gateway_arn` is "" only while there is no A2A gateway yet, which is a fresh
    install between a2a-agent-registry/deploy.py and setup-a2a-gateway.py. The
    door then has the audience and the client and no gateway to name, and
    setup-a2a-gateway.py pins it once the gateway exists. Any restriction `jwt`
    already carries is dropped, never kept: it names a gateway that is gone.

    The door therefore requires an A2A gateway target that EXCHANGES, which is what
    setup-a2a-gateway.py and the admin API's reconcile create. A target that still
    passes the caller's token through (one created before token exchange) gets
    every delegation refused until setup-obo.py converts it; that is the safe
    failure, and the door is not widened to wait for it.
    """
    out = {k: v for k, v in dict(jwt).items() if k not in _DOOR_FIELDS}
    out["allowedAudience"] = [s.aud_agents]
    out["allowedClients"] = [s.gateway_client]
    if gateway_arn:
        out["allowedWorkloadConfiguration"] = gateway_only(gateway_arn)
    return out


def door_summary(jwt: Mapping[str, Any]) -> str:
    """One line saying what a door admits, for the writers' logs."""
    arns = [e.get("arn", "") for e in
            ((jwt.get("allowedWorkloadConfiguration") or {}).get("hostingEnvironments") or [])]
    via = ", ".join(a.rsplit("/", 1)[-1] for a in arns) if arns else "ANY caller (no gateway pinned)"
    return (f"audience {jwt.get('allowedAudience')} clients {jwt.get('allowedClients') or '-'} "
            f"via {via}")


def gateway_audiences(s: Settings, kind: str) -> list[str]:
    """`allowedAudience` of a gateway the agents call. `kind` is `tools` (the tools and
    web-search gateways) or `a2a`.

    The exchange audience and nothing else: every caller reaches these gateways
    with a token minted for them, so a user's idToken, which opens the Runtime
    edge, opens nothing behind it. Cedar then decides what that user's derived
    token may do. The A/B gateway is not one of these: it is an entry point the
    browser calls with the idToken, like the Runtime edge.
    """
    if kind not in ("tools", "a2a"):
        raise ValueError(f"unknown gateway kind {kind!r}")
    return [s.aud_tools if kind == "tools" else s.aud_a2a]


def exchange_only(allowed_audience: list[str], app_client_ids: list[str]) -> bool:
    """True for an authorizer that takes exchanged tokens and no app client's idToken.

    Read from the live authorizer, so a writer that adds a new brand's app client
    (setup-brands.py) can leave such a gateway alone instead of reopening it.
    """
    have = [a for a in (allowed_audience or []) if a]
    return bool(have) and not set(have) & set(app_client_ids)


EXCHANGING = "exchange:access_token"


def a2a_target_credentials(s: Settings, provider_arn: str) -> list[dict]:
    """`credentialProviderConfigurations` of one A2A gateway target.

    The gateway exchanges the caller's token for one bound to the sub-agents'
    audience, through its own client. The token it RECEIVES is the access token the
    orchestrator exchanged for (`subject_token_type` access_token); the gateway's
    own authorizer admits nothing else, so there is no other subject type to name.
    """
    if not provider_arn:
        raise ValueError("an exchanging target needs the gateway's credential provider ARN")
    return [{"credentialProviderType": "OAUTH", "credentialProvider": {"oauthCredentialProvider": {
        "providerArn": provider_arn,
        "scopes": ["openid"],
        "grantType": "TOKEN_EXCHANGE",
        "customParameters": {"subject_token_type": _TOKEN_TYPE + "access_token",
                             "audience": s.aud_agents},
    }}}]


def target_mode(credential_configs: list[dict] | None) -> str:
    """`passthrough`, `exchange:access_token`, `exchange:id_token` or `other`, as read back.

    Only `EXCHANGING` (`exchange:access_token`) is a state this repository writes;
    the others are what a deployment older than token exchange can still be in, and
    setup-obo.py converts them.
    """
    for cfg in credential_configs or []:
        kind = cfg.get("credentialProviderType")
        if kind == "JWT_PASSTHROUGH":
            return "passthrough"
        if kind == "OAUTH":
            oauth = (cfg.get("credentialProvider") or {}).get("oauthCredentialProvider") or {}
            if oauth.get("grantType") == "TOKEN_EXCHANGE":
                subject = str((oauth.get("customParameters") or {}).get("subject_token_type") or "")
                return "exchange:" + subject.rsplit(":", 1)[-1]
    return "other"


def role_policy(region: str, account: str, workload_identity_arns: list[str],
                provider: str, secret_arn: str, for_gateway: bool = False) -> dict:
    """The inline policy that lets ONE role exchange through ONE provider.

    `workload_identity_arns` is every workload identity that runs under the role
    (the text and bundles runtimes share one role and have an identity each).

    Scoped to the role's own workload identities and its own credential provider, so a
    sub-agent cannot use the gateway's provider (and so cannot mint a token another
    sub-agent would accept), and the orchestrator cannot use either of the others.

    `secretsmanager:GetSecretValue` on the provider's secret is required of the
    CALLER: AgentCore Identity reads the exchange client's secret with the caller's
    permissions. `GetWorkloadAccessTokenForJWT` is what a gateway needs to turn the
    inbound token into a workload token; it is not in the documented gateway policy
    and the exchange fails with a bare 400 without it (measured 2026-12-17).
    """
    arn = f"arn:aws:bedrock-agentcore:{region}:{account}"
    actions = ["bedrock-agentcore:GetResourceOauth2Token"]
    if for_gateway:
        actions += ["bedrock-agentcore:GetWorkloadAccessToken",
                    "bedrock-agentcore:GetWorkloadAccessTokenForJWT"]
    return {"Version": "2012-10-17", "Statement": [
        {"Sid": "ExchangeThroughOwnProvider", "Effect": "Allow", "Action": actions,
         "Resource": [f"{arn}:workload-identity-directory/default",
                      *sorted(set(workload_identity_arns)),
                      f"{arn}:token-vault/default",
                      f"{arn}:token-vault/default/oauth2credentialprovider/{provider}"]},
        {"Sid": "ReadOwnExchangeClientSecret", "Effect": "Allow",
         "Action": "secretsmanager:GetSecretValue", "Resource": secret_arn},
    ]}
