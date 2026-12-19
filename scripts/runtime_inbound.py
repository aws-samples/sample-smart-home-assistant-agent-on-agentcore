"""The inbound auth of the end-user-facing runtimes, defined and applied in one place.

The text, bundles and voice runtimes accept the end user's Cognito idToken directly
(CUSTOM_JWT), so AgentCore Identity validates every caller at the edge. That is
where the idToken stops: `Authorization` is NOT on these runtimes' header allowlist,
so the container never receives it and exchanges the workload access token for
audience-bound tokens instead (agent/obo.py, scripts/token_exchange.py). They used
to be AWS_IAM, with the browser signing through an Identity Pool and the token
riding in a custom header that nothing at the edge checked; see
docs/architecture-and-design.md §9.7.

Three writers patch these runtimes (setup-agentcore.py for text, bundles and voice;
restore-text-runtime-config.py after a bare `agentcore deploy`). Each used to list
its own fields, and `UpdateAgentRuntime` is a full PUT: a field left out is CLEARED.
That is how a runtime lost its header allowlist and its /mnt/workspace mount in
changes that had nothing to do with either. So `update_runtime` passes back every
field `GetAgentRuntime` returned that `UpdateAgentRuntime` accepts (read from the
SDK's service model, as scripts/set-platform-version.py does), applies only the
overrides it was given, and `verify_inbound` reads the result back. A runtime that
silently reverted to AWS_IAM is a deploy failure, not a quiet change of who is
trusted.

There is no switch here that forwards the idToken. The read-back treats an
allowlisted `Authorization` on one of these runtimes as the failure it is (the
agent's code ignores the token, but it should not be handed it), and every writer
removes it. The one runtime kind that does allowlist `Authorization` is a sub-agent:
its bearer is the token the A2A gateway derived for it, not a user's
(`receives_bearer`).
"""

from __future__ import annotations

import re
import time
from typing import Any

# The headers that have carried a bearer into a container. On an orchestrator
# runtime that bearer would be the user's idToken, so neither is allowlisted; on a
# sub-agent it is the A2A gateway's derived token, which the container verifies.
_BEARER_HEADER = "Authorization"
_LEGACY_TOKEN_HEADER = "x-amzn-bedrock-agentcore-runtime-custom-authtoken"


def header_allowlist(existing: list[str] | None, receives_bearer: bool = False) -> list[str]:
    """The request header allowlist for a JWT runtime: `existing` without the
    AWS_IAM-era token header, and with `Authorization` exactly when
    `receives_bearer`, which is true of a sub-agent runtime and of nothing else."""
    rest = [h for h in (existing or [])
            if h.lower() not in (_LEGACY_TOKEN_HEADER, _BEARER_HEADER.lower())]
    return list(dict.fromkeys(([_BEARER_HEADER] if receives_bearer else []) + rest))

# Variables an earlier version of the writers set and nothing reads any more: the
# app-client list the in-container idToken verifier checked `aud` against. Dropped
# on every update, since the env block is capped and a stale list of "accepted
# clients" on a runtime that accepts no idToken only misleads.
OBSOLETE_ENV = ("COGNITO_APP_CLIENT_ID", "COGNITO_APP_CLIENT_IDS")

# Get-only (or must-not-echo) fields that UpdateAgentRuntime also accepts.
NOT_PASSED_THROUGH = {"agentRuntimeId", "platformVersion", "clientToken"}

POLL_SECONDS = 10
READY_TIMEOUT_SECONDS = 20 * 60


def discovery_url(region: str, pool_id: str) -> str:
    return (f"https://cognito-idp.{region}.amazonaws.com/{pool_id}"
            f"/.well-known/openid-configuration")


def jwt_authorizer(region: str, pool_id: str, client_ids: list[str]) -> dict:
    """CUSTOM_JWT for Cognito idTokens issued to any of `client_ids`.

    `allowedAudience`, not `allowedClients`: an idToken names its app client in
    `aud` and carries no `client_id`, and setting both makes every token fail
    because all configured rules must pass.
    """
    clients = [c for c in client_ids if c]
    if not pool_id or not clients:
        raise ValueError("a JWT authorizer needs the pool id and at least one client")
    return {"customJWTAuthorizer": {
        "discoveryUrl": discovery_url(region, pool_id),
        "allowedAudience": clients,
    }}


def client_ids_from_outputs(cdk_out: dict) -> list[str]:
    """Every app client whose users may call the agent, from the stack outputs.

    The platform client (AWS-A, the Admin Console and the scripts) plus one per
    brand that signs in through its own client.
    """
    ids = [cdk_out.get("UserPoolClientId", "")]
    ids += [v for k, v in sorted(cdk_out.items())
            if k.startswith("BrandAppClientId") and v]
    return [i for i in dict.fromkeys(ids) if i]


def wait_ready(ac, runtime_id: str) -> dict:
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    while True:
        info = ac.get_agent_runtime(agentRuntimeId=runtime_id)
        status = info.get("status", "")
        if status == "READY" or status.endswith("FAILED"):
            return info
        if time.monotonic() > deadline:
            raise TimeoutError(f"{runtime_id} still {status}")
        time.sleep(POLL_SECONDS)


def _pass_through_fields(ac) -> list[str]:
    members = ac.meta.service_model.operation_model(
        "UpdateAgentRuntime").input_shape.members
    return [m for m in members if m not in NOT_PASSED_THROUGH]


def _drop_read_only_network_fields(kwargs: dict) -> None:
    """GetAgentRuntime returns `networkModeConfig.requireServiceS3Endpoint` on a VPC
    runtime, and echoing it back is refused for any runtime created after
    2026-06-11 ("cannot modify requireServiceS3Endpoint"), even unchanged. Omitted,
    the runtime keeps its value. Measured 2026-10-03 on the user-files runtime."""
    cfg = (kwargs.get("networkConfiguration") or {}).get("networkModeConfig")
    if isinstance(cfg, dict) and "requireServiceS3Endpoint" in cfg:
        kwargs["networkConfiguration"] = {
            **kwargs["networkConfiguration"],
            "networkModeConfig": {k: v for k, v in cfg.items() if k != "requireServiceS3Endpoint"}}


def update_runtime(ac, runtime_id: str, *, authorizer: dict | None,
                   env_updates: dict[str, str] | None = None,
                   overrides: dict[str, Any] | None = None,
                   info: dict | None = None,
                   receives_bearer: bool = False) -> dict:
    """Full-PUT update that keeps every field it was not asked to change.

    `authorizer` is the CUSTOM_JWT block to apply (None leaves whatever the runtime
    has, header allowlist included). With an authorizer, `Authorization` is taken
    OFF the header allowlist, so an orchestrator runtime's container never sees the
    idToken the edge validated. `receives_bearer=True` keeps it, and is for a
    sub-agent runtime only: what arrives there is the A2A gateway's derived token.
    Returns the kwargs sent, for logging.
    """
    info = info or wait_ready(ac, runtime_id)
    kwargs = {f: info[f] for f in _pass_through_fields(ac) if f in info}
    _drop_read_only_network_fields(kwargs)
    env = dict(info.get("environmentVariables") or {})
    env.update(env_updates or {})
    kwargs["environmentVariables"] = env
    kwargs.update(overrides or {})
    # Every writer of a runtime's environment goes through here, so this is where
    # what a CLI deploy left is put in the form the repo reads (see the end of
    # this file).
    kwargs["environmentVariables"] = canonical_cli_env({
        k: v for k, v in (kwargs.get("environmentVariables") or {}).items()
        if k not in OBSOLETE_ENV})
    if authorizer is not None:
        kwargs["authorizerConfiguration"] = authorizer
        allow = header_allowlist(((kwargs.get("requestHeaderConfiguration") or {})
                                  .get("requestHeaderAllowlist")), receives_bearer)
        if allow:
            kwargs["requestHeaderConfiguration"] = {"requestHeaderAllowlist": allow}
        else:
            # Left out, the full PUT clears it; an empty list is not a valid value.
            kwargs.pop("requestHeaderConfiguration", None)
    ac.update_agent_runtime(agentRuntimeId=runtime_id, **kwargs)
    return kwargs


def inbound_problems(info: dict, authorizer: dict) -> list[str]:
    """What is wrong with an ORCHESTRATOR runtime's inbound config, as read back.
    Empty if fine. Not for a sub-agent, whose door has other rules
    (token_exchange.sub_agent_authorizer)."""
    problems = []
    want = authorizer.get("customJWTAuthorizer") or {}
    got = (info.get("authorizerConfiguration") or {}).get("customJWTAuthorizer")
    if not got:
        problems.append("no CUSTOM_JWT authorizer (the runtime is AWS_IAM)")
    else:
        if got.get("discoveryUrl") != want.get("discoveryUrl"):
            problems.append(f"discoveryUrl is {got.get('discoveryUrl')!r}")
        if sorted(got.get("allowedAudience") or []) != sorted(want.get("allowedAudience") or []):
            problems.append(f"allowedAudience is {got.get('allowedAudience')!r}")
        if got.get("allowedClients"):
            problems.append("allowedClients is set; idTokens carry no client_id, so "
                            "every token fails")
    allow = ((info.get("requestHeaderConfiguration") or {})
             .get("requestHeaderAllowlist")) or []
    arriving = [h for h in allow
                if h.lower() in (_BEARER_HEADER.lower(), _LEGACY_TOKEN_HEADER)]
    if arriving:
        problems.append(f"{', '.join(arriving)} is allowlisted; the container would "
                        f"be handed the user's idToken")
    return problems


def verify_inbound(ac, runtime_id: str, authorizer: dict, label: str = "") -> None:
    """Wait for READY and fail loudly unless the inbound config is what we set."""
    info = wait_ready(ac, runtime_id)
    if info.get("status") != "READY":
        raise RuntimeError(f"{label or runtime_id}: status {info.get('status')} "
                           f"{info.get('failureReason', '')}")
    problems = inbound_problems(info, authorizer)
    if problems:
        raise RuntimeError(f"{label or runtime_id}: inbound auth did not stick: "
                           + "; ".join(problems))


def stop_session(bearer: str, runtime_arn: str, session_id: str, region: str,
                 timeout: float = 10.0) -> bool:
    """StopRuntimeSession as a user. True if stopped, False if already gone.

    A CUSTOM_JWT runtime refuses SigV4 on every operation, so the deploy-time
    session invalidation signs in as the admin and uses that bearer (any valid
    pool token may stop any session of the runtime; measured 2026-10-02).
    """
    import urllib.error
    import urllib.parse
    import urllib.request
    url = (f"https://bedrock-agentcore.{region}.amazonaws.com/runtimes/"
           f"{urllib.parse.quote(runtime_arn, safe='')}/stopruntimesession")
    req = urllib.request.Request(url, data=b"{}", method="POST", headers={
        "Authorization": bearer if bearer.lower().startswith("bearer ") else f"Bearer {bearer}",
        "Content-Type": "application/json",
        "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": session_id,
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            return True
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        raise RuntimeError(f"stop {session_id}: HTTP {e.code} "
                           f"{e.read().decode('utf-8', 'replace')[:200]}") from e


# ---------------------------------------------------------------------------
# The voice runtime's memory
# ---------------------------------------------------------------------------
# The voice runtime writes each finalized transcript turn to the text runtime's
# memory and, since 2026-10-03, recalls the user's household profile and
# preferences into its system prompt (agent/voice_session.py). Both need the memory
# id in its environment and the memory actions on its role. Neither was there: the
# voice env was rebuilt from a fixed list that had no MEMORY_* key, so
# persist_voice_transcript returned early on every turn, and its role had no
# memory action, so it would have been denied anyway. Nothing failed loudly; voice
# simply never wrote or read a memory. Both writers of the voice runtime
# (setup-agentcore.py and restore-text-runtime-config.py --voice) call these.

VOICE_MEMORY_POLICY = "VoiceMemoryAccess"
VOICE_MEMORY_ACTIONS = [
    "bedrock-agentcore:CreateEvent",
    "bedrock-agentcore:ListMemoryRecords",
    "bedrock-agentcore:RetrieveMemoryRecords",
]


def memory_env(text_env: dict) -> dict:
    """The MEMORY_* variables the voice runtime copies from the text runtime."""
    return {k: v for k, v in (text_env or {}).items() if k.startswith("MEMORY_") and v}


def grant_voice_memory(iam, role_name: str, memory_arn: str) -> None:
    """Put the voice role's memory policy: three actions on the one memory."""
    import json
    iam.put_role_policy(RoleName=role_name, PolicyName=VOICE_MEMORY_POLICY,
                        PolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": [{
                            "Effect": "Allow", "Action": VOICE_MEMORY_ACTIONS,
                            "Resource": memory_arn}]}))


# --- What a CLI 1.x deploy leaves behind --------------------------------------
#
# `agentcore deploy` from a CLI 1.x project differs from 0.x in three ways that
# matter after the deploy. All were read off the synthesized templates and then
# measured on the reference deployment; none of them is reported by the CLI.
#
#   1. AGENTCORE_GATEWAY_<NAME>_URL is the BARE gateway URL for a gateway declared
#      with `protocolType: None` (this repo's tools gateway). CLI 0.x appended
#      `/mcp`. An MCP client pointed at the bare URL gets no tools.
#   2. It adds AGENTCORE_GATEWAY_<NAME>_ARN and MEMORY_<NAME>_ARN. Nothing reads
#      them (AGENTCORE_GATEWAY_ARN is composed by the restore), and a CodeZip
#      runtime's environment is capped at about 1.5 KB on platform V2.
#   3. The execution role's trust policy gains a condition: only the stack's own
#      runtime (`aws:SourceArn` like `runtime/<its name>*`) may assume the role.
#      The bundles runtime shares the text runtime's role and has another name,
#      so it can no longer start a session.

_CLI_ARN_VAR = re.compile(r"^(AGENTCORE_GATEWAY|MEMORY)_.+_ARN$")
_CLI_GATEWAY_URL_VAR = re.compile(r"^AGENTCORE_GATEWAY_.+_URL$")


def mcp_endpoint(url: str) -> str:
    """A gateway's MCP endpoint, from its URL with or without the `/mcp` path."""
    url = (url or "").rstrip("/")
    return url if not url or url.endswith("/mcp") else url + "/mcp"


def canonical_cli_env(env: dict) -> dict:
    """A runtime's environment in the form the rest of the repo reads (1 and 2 above)."""
    out = {}
    for key, value in (env or {}).items():
        if _CLI_ARN_VAR.match(key):
            continue
        out[key] = mcp_endpoint(value) if _CLI_GATEWAY_URL_VAR.match(key) else value
    return out


def role_account(role_arn: str) -> str:
    return role_arn.split(":")[4]


def trust_admitting(policy: dict, runtime_arn_patterns: list[str]) -> dict | None:
    """`policy` changed so that each pattern's runtimes may assume the role, or None
    when it already lets them (which includes a trust with no condition at all)."""
    import copy
    from fnmatch import fnmatchcase
    out = copy.deepcopy(policy)
    changed = False
    for stmt in out.get("Statement") or []:
        cond = (stmt.get("Condition") or {}).get("ArnLike") or {}
        key = next((k for k in cond if k.lower() == "aws:sourcearn"), None)
        if stmt.get("Effect") != "Allow" or key is None:
            continue
        services = (stmt.get("Principal") or {}).get("Service") or []
        if "bedrock-agentcore.amazonaws.com" not in (
                [services] if isinstance(services, str) else services):
            continue
        have = cond[key] if isinstance(cond[key], list) else [cond[key]]
        missing = [p for p in runtime_arn_patterns
                   if not any(fnmatchcase(p.rstrip("*") + "-", h) or p == h for h in have)]
        if missing:
            cond[key] = have + missing
            changed = True
    return out if changed else None


def admit_runtimes(iam, role_name: str, region: str, account: str,
                   runtime_names: list[str]) -> list[str]:
    """Let every named runtime assume `role_name` (3 above). Returns the patterns
    added; empty when the role's trust already admits them."""
    import json
    patterns = [f"arn:aws:bedrock-agentcore:{region}:{account}:runtime/{name}*"
                for name in runtime_names if name]
    policy = iam.get_role(RoleName=role_name)["Role"]["AssumeRolePolicyDocument"]
    wanted = trust_admitting(policy, patterns)
    if wanted is None:
        return []
    iam.update_assume_role_policy(RoleName=role_name, PolicyDocument=json.dumps(wanted))
    before = json.dumps(policy)
    return [p for p in patterns if p not in before]


# --- The tools gateway's Cedar policy engine -----------------------------------
#
# The engine is attached to the gateway through the API (the admin API does it on
# the first permission save), so the CLI project does not declare it. That holds
# only while CloudFormation leaves the Gateway resource alone. When a deploy
# changes a Gateway property (its authorizer audience, on 2026-12-18),
# CloudFormation calls UpdateGateway with the template's properties, the request
# carries no `policyEngineConfiguration`, and the engine is detached. Nothing
# fails: every tool call a valid token makes is simply allowed, grants or not.
# CloudTrail shows it as an UpdateGateway invoked by cloudformation.amazonaws.com.

# The name the admin API creates the tool-grant engine under
# (cdk/lambda/admin-api/index.py, `ensure_policy_engine`).
TOOL_POLICY_ENGINE = "SmartHomeUserPermissions"


def attach_policy_engine(ac, gateway_id: str, engine_arn: str, mode: str) -> dict:
    """Attach a policy engine to a gateway and read it back. UpdateGateway is a
    full PUT, so everything GetGateway returned goes back with it. Returns the
    gateway; raises if the attachment did not stick."""
    gw = ac.get_gateway(gatewayIdentifier=gateway_id)
    fields = ac.meta.service_model.operation_model("UpdateGateway").input_shape.members
    kwargs = {f: gw[f] for f in fields if f in gw and f != "gatewayIdentifier"}
    kwargs["policyEngineConfiguration"] = {"arn": engine_arn, "mode": mode}
    ac.update_gateway(gatewayIdentifier=gateway_id, **kwargs)
    for _ in range(90):
        gw = ac.get_gateway(gatewayIdentifier=gateway_id)
        if gw.get("status") not in ("CREATING", "UPDATING"):
            break
        time.sleep(2)
    got = gw.get("policyEngineConfiguration") or {}
    if got.get("arn") != engine_arn or got.get("mode") != mode:
        raise RuntimeError(
            f"gateway {gateway_id}: policy engine did not attach "
            f"(status {gw.get('status')}, read back {got or 'nothing'})")
    return gw


def ensure_policy_engine(ac, gateway_id: str, engine_name: str = TOOL_POLICY_ENGINE,
                         mode: str = "ENFORCE") -> str:
    """Attach `engine_name` to the gateway again if nothing is attached.

    Returns a line for the log. An attached engine is left as it is, whatever
    its name and mode. With no engine of that name in the gateway's region there
    is nothing to attach (a fresh install before the first permission save).
    Raises if the attachment does not read back.
    """
    gw = ac.get_gateway(gatewayIdentifier=gateway_id)
    attached = gw.get("policyEngineConfiguration") or {}
    if attached.get("arn"):
        return (f"attached ({attached['arn'].rsplit('/', 1)[-1]}, "
                f"{attached.get('mode')})")
    engine = None
    for page in ac.get_paginator("list_policy_engines").paginate():
        for item in page.get("policyEngines", []):
            if item.get("name") == engine_name:
                engine = item
    if engine is None:
        return f"none attached, and no engine named {engine_name} exists yet"
    gw = attach_policy_engine(ac, gateway_id, engine["policyEngineArn"], mode)
    return (f"WAS DETACHED, attached again ({engine['policyEngineId']}, {mode}); "
            f"gateway {gw.get('status')}")
