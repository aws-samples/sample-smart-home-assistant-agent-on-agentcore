"""Mint, as an operator, the tokens the agents mint. For probes and smoke tests only.

Nothing behind the entry points accepts a user's idToken any more: the tools,
web-search and A2A gateways take tokens exchanged for their own audience, and a
sub-agent takes the token the A2A gateway derived for it. So a script that wants to
call one of those doors the way an agent does can no longer sign in and send what
it got. It has to do what the agent does:

    idToken --(AgentCore Identity, the orchestrator's provider)--> tools / a2a token
    a2a token --(the A2A gateway's provider)--> sub-agents' token

`derived(id_token, kind)` does that from this machine. It works because the
operator's AWS credentials may use the credential providers and read their client
secrets (`bedrock-agentcore:GetResourceOauth2Token`, `GetWorkloadAccessTokenForJWT`,
`secretsmanager:GetSecretValue`), through a workload identity of its own
(`smarthome-operator-probe`, created on first use). A user's browser has none of
that, which is the point: these tokens are obtainable with IAM rights on the
deployment, not with a sign-in. The client secret is read by AgentCore Identity and
never reaches this process.

Still a user's token in every way that matters downstream: `sub`, `brand` and
`cognito:groups` are the signed-in user's, so Cedar, the door claim and the skill
gate judge that user. A probe for "is the ungranted user refused" signs in as that
user and exchanges the same way.

Never prints a token. Pure helper: the callers decide what to send where.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import boto3

sys.path.insert(0, str(Path(__file__).resolve().parent))
import token_exchange  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
REGION = "us-west-2"
WORKLOAD = "smarthome-operator-probe"
_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:"

KINDS = ("tools", "a2a", "agents")


class ExchangeRefused(RuntimeError):
    """Cognito or AgentCore Identity would not mint the token (reason, never a token)."""


def _settings() -> token_exchange.Settings:
    stack = next(iter(json.loads((ROOT / "cdk-outputs.json").read_text()).values()))
    return token_exchange.settings(stack)


def _clients(region: str):
    return (boto3.client("bedrock-agentcore-control", region_name=region),
            boto3.client("bedrock-agentcore", region_name=region))


def _ensure_workload(ctl) -> None:
    try:
        ctl.get_workload_identity(name=WORKLOAD)
    except ctl.exceptions.ResourceNotFoundException:
        ctl.create_workload_identity(name=WORKLOAD)


def _exchange(dp, subject_token: str, provider: str, audience: str, subject: str) -> str:
    try:
        workload_token = dp.get_workload_access_token_for_jwt(
            workloadName=WORKLOAD, userToken=subject_token)["workloadAccessToken"]
        # forceAuthentication: Identity caches a derived token until it expires, and
        # a probe run after a grant change must not be judged on the old claims.
        resp = dp.get_resource_oauth2_token(
            workloadIdentityToken=workload_token, resourceCredentialProviderName=provider,
            oauth2Flow="ON_BEHALF_OF_TOKEN_EXCHANGE", scopes=["openid"], audiences=[audience],
            customParameters={"subject_token_type": _TOKEN_TYPE + subject},
            forceAuthentication=True)
    except Exception as exc:  # noqa: BLE001 - botocore error shapes vary; keep the reason
        raise ExchangeRefused(
            f"exchange through {provider} for {audience!r} refused: "
            f"{type(exc).__name__}: {str(exc)[:200]}") from exc
    token = resp.get("accessToken")
    if not token:
        raise ExchangeRefused(f"exchange through {provider} for {audience!r} returned no token")
    return token


def derived(id_token: str, kind: str, region: str = REGION) -> str:
    """The token an agent would hold for `kind`, for the user `id_token` names.

    `tools`   what the orchestrator sends the tools and web-search gateways
    `a2a`     what the orchestrator sends the A2A gateway
    `agents`  what the A2A gateway sends a sub-agent (two exchanges: the gateway's
              client is the only one a sub-agent's door accepts)

    Raises `ExchangeRefused` with the reason. A signed-out or disabled user is
    refused here, exactly as in the agent.
    """
    if kind not in KINDS:
        raise ValueError(f"unknown token kind {kind!r}; one of {KINDS}")
    s = _settings()
    ctl, dp = _clients(region)
    _ensure_workload(ctl)
    if kind == "tools":
        return _exchange(dp, id_token, token_exchange.AGENT_PROVIDER, s.aud_tools, "id_token")
    a2a = _exchange(dp, id_token, token_exchange.AGENT_PROVIDER, s.aud_a2a, "id_token")
    if kind == "a2a":
        return a2a
    return _exchange(dp, a2a, token_exchange.GATEWAY_PROVIDER, s.aud_agents, "access_token")


def drop_workload(region: str = REGION) -> bool:
    """Delete the probe's workload identity. True if there was one."""
    ctl, _ = _clients(region)
    try:
        ctl.delete_workload_identity(name=WORKLOAD)
        return True
    except ctl.exceptions.ResourceNotFoundException:
        return False
