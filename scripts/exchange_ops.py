"""The AWS calls token exchange needs, shared by every script that makes them.

scripts/token_exchange.py says WHAT each resource should look like; this module
reads and writes it: the role grants, the gateways' audiences, and the A2A gateway
targets that exchange. Callers: setup-obo.py (the gateways and the migration),
restore-text-runtime-config.py (the orchestrator roles) and
a2a-agent-registry/deploy.py (a sub-agent's role and door).

`UpdateGateway` and `UpdateGatewayTarget` are full PUTs, like `UpdateAgentRuntime`:
every writer here passes back each field the Get returned that the Update accepts
(read from the SDK's service model) and changes only what it was asked to.
"""

from __future__ import annotations

import json
import time
from typing import Any

import runtime_inbound
import token_exchange

A2A_GATEWAY_NAME = "smarthome-a2a-gw"  # scripts/setup-a2a-gateway.py
_BUSY = ("CREATING", "UPDATING", "SYNCHRONIZING")


# ---------------------------------------------------------------------------
# IAM: a role may exchange through its own provider only
# ---------------------------------------------------------------------------

def workload_identity_arn(info: dict) -> str:
    """The workload identity AgentCore created for a runtime or a gateway."""
    return ((info.get("workloadIdentityDetails") or {}).get("workloadIdentityArn")) or ""


def provider(ac, name: str) -> dict:
    """{arn, secret_arn} of a credential provider. The secret is named, never read."""
    got = ac.get_oauth2_credential_provider(name=name)
    secret_arn = ((got.get("clientSecretArn") or {}).get("secretArn")) or ""
    if not secret_arn:
        raise RuntimeError(f"credential provider {name} has no client secret ARN")
    return {"arn": got["credentialProviderArn"], "secret_arn": secret_arn}


def grant(iam, ac, role_name: str, workload_arns: list[str], provider_name: str,
          for_gateway: bool = False) -> bool:
    """Put the role's token-exchange policy (token_exchange.role_policy).

    `workload_arns` must name EVERY workload identity that runs under the role: the
    policy is replaced, not merged. Returns False when it was already current.
    """
    workload_arns = [a for a in workload_arns if a]
    if not workload_arns:
        raise ValueError(f"{role_name}: no workload identity to scope the grant to")
    region, account = workload_arns[0].split(":")[3:5]
    want = token_exchange.role_policy(region, account, workload_arns, provider_name,
                                      provider(ac, provider_name)["secret_arn"], for_gateway)
    try:
        have = iam.get_role_policy(RoleName=role_name,
                                   PolicyName=token_exchange.ROLE_POLICY_NAME)["PolicyDocument"]
    except iam.exceptions.NoSuchEntityException:
        have = None
    if have == want:
        return False
    iam.put_role_policy(RoleName=role_name, PolicyName=token_exchange.ROLE_POLICY_NAME,
                        PolicyDocument=json.dumps(want))
    return True


def revoke(iam, role_name: str) -> bool:
    """Remove the grant (rollback). True if there was one."""
    try:
        iam.delete_role_policy(RoleName=role_name, PolicyName=token_exchange.ROLE_POLICY_NAME)
        return True
    except iam.exceptions.NoSuchEntityException:
        return False


# ---------------------------------------------------------------------------
# Gateways
# ---------------------------------------------------------------------------

def _wait_gateway(ac, gateway_id: str) -> dict:
    for _ in range(90):
        gw = ac.get_gateway(gatewayIdentifier=gateway_id)
        if gw.get("status") not in _BUSY:
            return gw
        time.sleep(2)
    raise TimeoutError(f"gateway {gateway_id} still {gw.get('status')}")


def a2a_gateway(ac) -> dict | None:
    """The gateway that fronts the sub-agents, or None if it was never provisioned."""
    for page in ac.get_paginator("list_gateways").paginate():
        for g in page.get("items", []):
            if g.get("name") == A2A_GATEWAY_NAME:
                return ac.get_gateway(gatewayIdentifier=g["gatewayId"])
    return None


def gateway_audience(ac, gateway_id: str, want: list[str], apply: bool) -> str:
    """Make a CUSTOM_JWT gateway accept exactly the audiences in `want`."""
    gw = _wait_gateway(ac, gateway_id)
    jwt = (gw.get("authorizerConfiguration") or {}).get("customJWTAuthorizer")
    if not jwt:
        return "not CUSTOM_JWT, skipped"
    have = list(jwt.get("allowedAudience") or [])
    if sorted(have) == sorted(want):
        return f"already {have}"
    if not apply:
        return (f"would add {sorted(set(want) - set(have))}"
                f" and remove {sorted(set(have) - set(want))}")
    fields = ac.meta.service_model.operation_model("UpdateGateway").input_shape.members
    kwargs = {f: gw[f] for f in fields if f in gw and f != "gatewayIdentifier"}
    kwargs["authorizerConfiguration"] = {"customJWTAuthorizer": {**jwt, "allowedAudience": want}}
    ac.update_gateway(gatewayIdentifier=gateway_id, **kwargs)
    got = ((_wait_gateway(ac, gateway_id).get("authorizerConfiguration") or {})
           .get("customJWTAuthorizer") or {}).get("allowedAudience") or []
    if sorted(got) != sorted(want):
        raise RuntimeError(f"gateway {gateway_id}: audience did not stick ({got})")
    return f"now {got}"


# ---------------------------------------------------------------------------
# A2A gateway targets
# ---------------------------------------------------------------------------

def targets(ac, gateway_id: str) -> dict[str, dict]:
    """{target name: GetGatewayTarget} for every target of the gateway."""
    out = {}
    for page in ac.get_paginator("list_gateway_targets").paginate(gatewayIdentifier=gateway_id):
        for t in page.get("items", []):
            out[t["name"]] = ac.get_gateway_target(gatewayIdentifier=gateway_id,
                                                   targetId=t["targetId"])
    return out


def target_mode_of(ac, agent: str, gateway: dict | None = None) -> str:
    """How the A2A gateway target in front of `agent` authenticates to it:
    `passthrough`, `exchange:<subject type>`, `other`, or `none` (no such target).

    The target is named after the agent (setup-a2a-gateway.target_name).
    """
    gateway = gateway or a2a_gateway(ac)
    if not gateway:
        return "none"
    for page in ac.get_paginator("list_gateway_targets").paginate(
            gatewayIdentifier=gateway["gatewayId"]):
        for t in page.get("items", []):
            if t.get("name") == agent:
                full = ac.get_gateway_target(gatewayIdentifier=gateway["gatewayId"],
                                             targetId=t["targetId"])
                return token_exchange.target_mode(full.get("credentialProviderConfigurations"))
    return "none"


def set_target_credentials(ac, gateway_id: str, target: dict, credentials: list[dict]) -> None:
    """Replace one target's outbound credentials, keeping everything else."""
    fields = ac.meta.service_model.operation_model("UpdateGatewayTarget").input_shape.members
    kwargs: dict[str, Any] = {f: target[f] for f in fields
                              if f in target and f not in ("gatewayIdentifier", "targetId")}
    kwargs["credentialProviderConfigurations"] = credentials
    ac.update_gateway_target(gatewayIdentifier=gateway_id, targetId=target["targetId"], **kwargs)


def wait_targets(ac, gateway_id: str, names: list[str]) -> dict[str, str]:
    """Wait until none of the named targets is mid-update. Returns {name: status}."""
    for _ in range(120):
        states = {n: t.get("status", "") for n, t in targets(ac, gateway_id).items() if n in names}
        if not any(s in _BUSY for s in states.values()):
            return states
        time.sleep(2)
    return states


# ---------------------------------------------------------------------------
# Sub-agent doors
# ---------------------------------------------------------------------------

def lock_door(ac, entry: dict, s: token_exchange.Settings, gateway_arn: str, apply: bool) -> str:
    """Put one sub-agent runtime's authorizer in the closed shape. Returns a log line.

    `entry` is a deployed-state.json agent (`agent`, `runtimeId`). The shape is
    `token_exchange.sub_agent_authorizer`: the sub-agents' audience, from the A2A
    gateway's exchange client, on a request that gateway forwarded. Used by
    setup-obo.py (converging an older install) and by setup-a2a-gateway.py (a fresh
    install deploys the sub-agents before the gateway exists, so their doors cannot
    name it until now).
    """
    agent, rt_id = entry["agent"], entry["runtimeId"]
    info = runtime_inbound.wait_ready(ac, rt_id)
    jwt = (info.get("authorizerConfiguration") or {}).get("customJWTAuthorizer") or {}
    want = token_exchange.sub_agent_authorizer(jwt, s, gateway_arn)
    if want == jwt:
        return f"    {agent}: already locked ({token_exchange.door_summary(jwt)})"
    if not apply:
        return (f"    {agent}: {token_exchange.door_summary(jwt)} -> would be locked "
                f"({token_exchange.door_summary(want)})")
    # receives_bearer: a sub-agent's container reads the gateway's derived token.
    # Without it the updater takes `Authorization` off the allowlist and the agent
    # answers every delegation with "no skill grant".
    runtime_inbound.update_runtime(ac, rt_id, authorizer={"customJWTAuthorizer": want},
                                   info=info, receives_bearer=True)
    got = runtime_inbound.wait_ready(ac, rt_id)
    got_jwt = (got.get("authorizerConfiguration") or {}).get("customJWTAuthorizer") or {}
    allow = ((got.get("requestHeaderConfiguration") or {}).get("requestHeaderAllowlist")) or []
    if got.get("status") != "READY" or got_jwt != want:
        raise RuntimeError(f"{agent}: door did not stick ({got.get('status')}, {got_jwt})")
    if "Authorization" not in allow:
        raise RuntimeError(f"{agent}: `Authorization` is off the header allowlist ({allow}); "
                           "the container cannot read the caller and refuses every delegation")
    return f"    {agent}: now locked ({token_exchange.door_summary(want)})"
