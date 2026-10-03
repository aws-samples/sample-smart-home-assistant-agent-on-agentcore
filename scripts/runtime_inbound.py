"""The inbound auth of the end-user-facing runtimes, defined and applied in one place.

The text, bundles and voice runtimes accept the end user's Cognito idToken directly
(CUSTOM_JWT), so AgentCore Identity validates every caller at the edge and the
container receives that verified token as `Authorization`. They used to be AWS_IAM,
with the browser signing through an Identity Pool and the token riding in a custom
header that nothing at the edge checked; see docs/architecture-and-design.md §9.7.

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
"""

from __future__ import annotations

import time
from typing import Any

# Authorization is the verified token the container reads (agent/caller.py). Under
# CUSTOM_JWT the edge consumes it unless it is allowlisted, and then the container
# sees a request with no identity at all.
HEADER_ALLOWLIST = ["Authorization"]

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
                   info: dict | None = None) -> dict:
    """Full-PUT update that keeps every field it was not asked to change.

    `authorizer` is the CUSTOM_JWT block to apply (None leaves whatever the runtime
    has). The header allowlist always keeps `Authorization` under JWT. Returns the
    kwargs sent, for logging.
    """
    info = info or wait_ready(ac, runtime_id)
    kwargs = {f: info[f] for f in _pass_through_fields(ac) if f in info}
    _drop_read_only_network_fields(kwargs)
    env = dict(info.get("environmentVariables") or {})
    env.update(env_updates or {})
    kwargs["environmentVariables"] = env
    kwargs.update(overrides or {})
    if authorizer is not None:
        kwargs["authorizerConfiguration"] = authorizer
        existing = list(((kwargs.get("requestHeaderConfiguration") or {})
                         .get("requestHeaderAllowlist")) or [])
        merged = list(dict.fromkeys(HEADER_ALLOWLIST + [
            h for h in existing
            # The AWS_IAM-era header carried an unverified token; nothing reads it
            # under JWT, and keeping it would suggest otherwise.
            if h.lower() != "x-amzn-bedrock-agentcore-runtime-custom-authtoken"]))
        kwargs["requestHeaderConfiguration"] = {"requestHeaderAllowlist": merged}
    ac.update_agent_runtime(agentRuntimeId=runtime_id, **kwargs)
    return kwargs


def inbound_problems(info: dict, authorizer: dict) -> list[str]:
    """What is wrong with a runtime's inbound config, as read back. Empty if fine."""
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
    if "Authorization" not in allow:
        problems.append("Authorization is not allowlisted; the container would see "
                        "no identity")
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
