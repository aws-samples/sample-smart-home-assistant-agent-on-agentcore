"""Bind every per-user tool's `user_id` argument to the verified caller, in Cedar.

The device and knowledge-base Lambdas partition on a `user_id` argument. The agents
inject it from the verified token and keep it out of every model-facing signature,
which stops the MODEL (and so prompt injection) from naming another user. It did
not stop a USER: anyone in the pool with a valid idToken and a tool permit could
call the Gateway's MCP endpoint directly with someone else's `sub`, and the Lambda
would believe it. Cedar's permit names the tool, not the argument.

So each such tool gets one forbid, evaluated by the Gateway on every `tools/call`:

    forbid(principal is AgentCore::OAuthUser, action == <tool>, resource == <gw>)
    unless { context.input has user_id && context.input.user_id == principal.id };

Forbid wins over any permit, so it composes with the per-user, per-brand and
global permits without touching them. Measured on a throwaway gateway (2026-10-02):
own sub allowed; another user's sub, a missing `user_id`, a non-string, a
case/whitespace variant all denied.

Two facts this depends on, both found the hard way:
  - `user_id` MUST be declared in the tool's inputSchema. Undeclared, Cedar never
    sees it: the policy is ACTIVE and denies every call, the caller's own included,
    while the Lambda still receives the argument. So `with_user_id` adds it to each
    scoped schema, described as platform-set. The model still never sees it: the
    text path wraps these tools, the voice path strips it from the specs, and the
    sub-agents' tools.py signatures are AST-checked to have none.
  - The `has` guard is mandatory, or CreatePolicy fails ("unable to guarantee
    safety of access to optional attribute").

Every scoped tool, the knowledge base included, binds to the SUB. The knowledge
base used to partition by email and compared against the token's `email` tag; an
email is not unique across brands (two brands can each have a user with the same
one), so its documents are now owned by sub (shared/kb_scopes.py) and its binding
is the same as the device tools'. Nothing binds to the email any more, so there is
no email form of the statement to fall back to.
"""

from __future__ import annotations

# Tool name suffix -> which verified identity its `user_id` must equal.
SCOPED_TOOLS: dict[str, str] = {
    "control_device": "sub",
    "discover_devices": "sub",
    "query_device_state": "sub",
    "query_sensor_history": "sub",
    "query_knowledge_base": "sub",
}

USER_ID_PROPERTY = {
    "type": "string",
    "description": (
        "Set by the platform from the caller's verified identity. Never chosen "
        "by a model; a value that is not the caller's own is refused."
    ),
}

POLICY_PREFIX = "UserIdBinding_"


def is_scoped(tool_name: str) -> str | None:
    """The scoped suffix a (possibly target-prefixed) tool name ends in, or None."""
    for suffix in SCOPED_TOOLS:
        if tool_name == suffix or tool_name.endswith("___" + suffix):
            return suffix
    return None


def with_user_id(tools: list[dict]) -> list[dict]:
    """Declare `user_id` on every scoped tool in a Gateway tool schema list."""
    out = []
    for tool in tools:
        tool = dict(tool)
        if is_scoped(tool.get("name", "")):
            schema = dict(tool.get("inputSchema") or {"type": "object"})
            props = dict(schema.get("properties") or {})
            props["user_id"] = dict(USER_ID_PROPERTY)
            schema["properties"] = props
            tool["inputSchema"] = schema
        out.append(tool)
    return out


def binding_statement(action_name: str, gateway_arn: str, identity: str) -> str:
    """The forbid for one tool. `identity` is "sub", the only one there is."""
    if identity != "sub":
        raise ValueError(f"unknown identity {identity!r}")
    match = 'context.input has user_id && context.input.user_id == principal.id'
    return (
        f'forbid(\n'
        f'  principal is AgentCore::OAuthUser,\n'
        f'  action == AgentCore::Action::"{action_name}",\n'
        f'  resource == AgentCore::Gateway::"{gateway_arn}"\n'
        f') unless {{\n'
        f'  {match}\n'
        f'}};'
    )


def policy_name(suffix: str) -> str:
    return POLICY_PREFIX + suffix


def ensure_binding_policies(control, engine_id: str, gateway_arn: str,
                            action_names: dict[str, str], mode: str,
                            wait=None) -> list[str]:
    """Create or update one forbid per scoped tool. Returns status lines.

    `action_names` maps scoped suffix -> full Cedar action name, e.g.
    "control_device" -> "SmartHomeDeviceControl___control_device".
    `mode` is the per-policy enforcementMode: "LOG_ONLY" to observe first,
    "ACTIVE" to enforce. `wait(engine_id, policy_id) -> status` polls until the
    policy settles; a policy that ends *_FAILED raises, because a 200 from
    CreatePolicy says nothing about whether it attached.
    """
    if mode not in ("LOG_ONLY", "ACTIVE"):
        raise ValueError("mode is LOG_ONLY or ACTIVE")
    existing = {}
    token = None
    while True:
        kwargs = {"policyEngineId": engine_id}
        if token:
            kwargs["nextToken"] = token
        page = control.list_policies(**kwargs)
        for p in page.get("policies", []):
            existing[p.get("name")] = p.get("policyId")
        token = page.get("nextToken")
        if not token:
            break

    lines = []
    for suffix, action in sorted(action_names.items()):
        identity = SCOPED_TOOLS[suffix]
        statement = binding_statement(action, gateway_arn, identity)
        name = policy_name(suffix)
        if name in existing:
            pid = existing[name]
            if wait:
                wait(engine_id, pid)
            control.update_policy(
                policyEngineId=engine_id, policyId=pid,
                definition={"cedar": {"statement": statement}},
                validationMode="IGNORE_ALL_FINDINGS", enforcementMode=mode)
            verb = "updated"
        else:
            pid = control.create_policy(
                policyEngineId=engine_id, name=name,
                definition={"cedar": {"statement": statement}},
                description=f"Binds {suffix}.user_id to the caller's verified {identity}",
                validationMode="IGNORE_ALL_FINDINGS", enforcementMode=mode,
            )["policyId"]
            verb = "created"
        status = wait(engine_id, pid) if wait else "?"
        if str(status).endswith("FAILED"):
            reasons = control.get_policy(policyEngineId=engine_id, policyId=pid).get(
                "statusReasons")
            raise RuntimeError(f"{name} is {status}: {reasons}")
        lines.append(f"{name}: {verb}, {mode}, {status}")
    return lines
