"""Tool grants in three layers, and the Cedar policies that enforce them.

Who may call a gateway tool is decided by AgentCore Policy (Cedar) on the tool's
own gateway, compiled from rows in `smarthome-skills`:

    (__global__,     "__permissions__")  allowedTools                platform
    (__brand_<id>__, "__permissions__")  allowedTools, deniedTools   brand
    (<sub>,          "__permissions__")  allowedTools, deniedTools   user

into at most two policies per tool:

    ToolPolicy_<tool>  permit, id at ("__system__", "__tool_policy_<tool>__"), when
                         the platform allows it (any OAuthUser)
                         OR the caller's `brand` tag is a brand that allows it
                         OR the caller's sub is a user that allows it
    ToolBlock_<tool>   forbid, id at ("__system__", "__tool_block_<tool>__"), when
                         the caller's `brand` tag is a brand that denies it
                         OR the caller's sub is a user that denies it

Forbid wins in Cedar, so a denial beats every permit, the user's own grant
included: a brand that blocks a tool blocks it for all of its users. A tool no
layer allows gets no permit at all and default-deny applies; a tool nobody denies
gets no forbid. The platform has no deniedTools: nothing sits beneath it, so
denying there is just not allowing.

What the statements rest on, each measured on a live gateway:
  - Cedar exposes the idToken's custom `brand` claim as a tag (2026-10-02), and
    `getTag` is only safe behind `hasTag`.
  - `principal.id` is the token's sub. The same statement written with an email
    is ACTIVE and matches nobody, so an email-keyed row is not a user layer here.
  - Every attribute read sits behind a `principal is ...` test. Without it the
    policy fails to attach (`attribute 'id' on entity type
    'AgentCore::UnauthenticatedUser' not found`) while CreatePolicy returned 200.
  - CreatePolicy/UpdatePolicy answer before the policy attaches, and the attach
    can still fail. So every write is polled until it settles, and anything but
    ACTIVE comes back as a failure instead of a successful save.

The admin API (a permission save), scripts/setup-agentcore.py (a deploy's new-tool
back-fill) and scripts/migrate-tool-grants-to-layers.py all go through `rebuild`,
so the three cannot disagree about what a set of rows means in Cedar: a deploy
that rebuilt from user rows alone would silently drop every brand's permit.

Canonical copy; cdk/lambda/admin-api/tool_grants.py is byte-identical
(shared/tests/test_tool_grants_parity.py).
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import config_layers

PERMISSIONS_SK = "__permissions__"
SYSTEM_KEY = "__system__"

PERMIT = "permit"
BLOCK = "block"
KINDS = (PERMIT, BLOCK)

PLATFORM = "platform"
BRAND = "brand"
USER = "user"

# The status a write is recorded with when it raised before any policy settled.
ERROR = "ERROR"
_SETTLING = ("CREATING", "UPDATING", "DELETING")
_POLL_SECONDS = 2


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------

def policy_name(tool: str, kind: str) -> str:
    """`ToolPolicy_<tool>` / `ToolBlock_<tool>`. Policy names allow no hyphen."""
    prefix = "ToolPolicy_" if kind == PERMIT else "ToolBlock_"
    return prefix + tool.replace("-", "_")


def system_sk(tool: str, kind: str) -> str:
    """Where the policy's id is kept, under userId `__system__`."""
    return f"__tool_policy_{tool}__" if kind == PERMIT else f"__tool_block_{tool}__"


def _parse_system_sk(sk: str) -> tuple[str, str] | None:
    for kind, prefix in ((PERMIT, "__tool_policy_"), (BLOCK, "__tool_block_")):
        if sk.startswith(prefix) and sk.endswith("__") and len(sk) > len(prefix) + 2:
            return sk[len(prefix):-2], kind
    return None


# ---------------------------------------------------------------------------
# Reading the layers (pure)
# ---------------------------------------------------------------------------

def tool_names(value: Any) -> list[str]:
    """A stored allowedTools / deniedTools (list, DynamoDB set, or absent), sorted."""
    if isinstance(value, (list, tuple, set, frozenset)):
        return sorted({str(t) for t in value if t})
    return []


def layer_of(key: str) -> str:
    """"platform", "brand" or "user" for a `__permissions__` row's userId, else "".

    An email is not a user here: `principal.id` is the sub, and a row keyed by
    email is a leftover from before rows were keyed by sub (user_keys.py).
    """
    key = key or ""
    if key == config_layers.PLATFORM_SCOPE:
        return PLATFORM
    if config_layers.is_brand_scope(key):
        return BRAND
    # A quote or backslash would end the Cedar string literal it is quoted into;
    # no sub the pool issues contains either.
    if config_layers.is_user_key(key) and not any(c in key for c in '@"\\'):
        return USER
    return ""


@dataclass(frozen=True)
class ToolLayers:
    """Who holds one tool, layer by layer. Brands are ids, users are subs."""

    platform: bool = False
    brands: tuple[str, ...] = ()
    users: tuple[str, ...] = ()
    denied_brands: tuple[str, ...] = ()
    denied_users: tuple[str, ...] = ()


def layers_for(tool: str, rows) -> ToolLayers:
    """The layers of every `__permissions__` row that name `tool`.

    Rows of any other key (`__system__`, `default`, an email, a malformed brand)
    are skipped, so a scan of the whole sort key can be passed in as it comes.
    """
    platform = False
    brands, users, denied_brands, denied_users = set(), set(), set(), set()
    for row in rows or ():
        if str(row.get("skillName", PERMISSIONS_SK)) != PERMISSIONS_SK:
            continue
        key = str(row.get("userId", ""))
        layer = layer_of(key)
        allowed = tool in tool_names(row.get("allowedTools"))
        denied = tool in tool_names(row.get("deniedTools"))
        if layer == PLATFORM:
            platform = platform or allowed
        elif layer == BRAND:
            brand = config_layers.brand_of_scope(key)
            if allowed:
                brands.add(brand)
            if denied:
                denied_brands.add(brand)
        elif layer == USER:
            if allowed:
                users.add(key)
            if denied:
                denied_users.add(key)
    return ToolLayers(platform, tuple(sorted(brands)), tuple(sorted(users)),
                      tuple(sorted(denied_brands)), tuple(sorted(denied_users)))


def tools_named(rows) -> list[str]:
    """Every tool any layer allows or denies."""
    out: set[str] = set()
    for row in rows or ():
        if str(row.get("skillName", PERMISSIONS_SK)) == PERMISSIONS_SK and \
                layer_of(str(row.get("userId", ""))):
            out.update(tool_names(row.get("allowedTools")))
            out.update(tool_names(row.get("deniedTools")))
    return sorted(out)


def effective(platform: dict | None = None, brand: dict | None = None,
              user: dict | None = None) -> list[str]:
    """The tools a caller with these layer rows ends up with, as Cedar decides it.

    Allowed by any layer, minus denied by the brand or the user. Assumes the
    caller's token carries the brand whose row is passed, which is what the
    pre-token trigger writes from the user's binding.
    """
    allowed: set[str] = set()
    for row in (platform, brand, user):
        allowed.update(tool_names((row or {}).get("allowedTools")))
    denied: set[str] = set()
    for row in (brand, user):
        denied.update(tool_names((row or {}).get("deniedTools")))
    return sorted(allowed - denied)


def changes(old: dict | None, new: dict | None) -> dict[str, set[str]]:
    """{tool: {"permit", "block"}} for every tool whose membership at one scope moved.

    Only these need a rebuild. A tool in both the old and the new list cannot need
    a new policy: the policy is derived from every layer's rows, and this scope's
    part of it did not change.
    """
    out: dict[str, set[str]] = {}
    for field, kind in (("allowedTools", PERMIT), ("deniedTools", BLOCK)):
        before = set(tool_names((old or {}).get(field)))
        after = set(tool_names((new or {}).get(field)))
        for tool in before ^ after:
            out.setdefault(tool, set()).add(kind)
    return out


def backfill(row: dict, new_tools) -> list[str]:
    """The newly registered tools a deploy adds to one row (scripts/setup-agentcore.py).

    A brand or user row that already grants something gains the tools it neither
    holds nor denies: those are the layers that had the gateway's tools before the
    new one existed. Never the platform row, because a platform grant reaches every
    signed-in user, including the ones deliberately kept ungranted; never a row
    that only denies, which is a user who holds nothing of their own.
    """
    if layer_of(str(row.get("userId", ""))) not in (BRAND, USER):
        return []
    allowed = set(tool_names(row.get("allowedTools")))
    if not allowed:
        return []
    denied = set(tool_names(row.get("deniedTools")))
    return sorted(set(new_tools) - allowed - denied)


# ---------------------------------------------------------------------------
# Statements (pure)
# ---------------------------------------------------------------------------

_OAUTH_USER = "(principal is AgentCore::OAuthUser)"


def _head(effect: str, principal: str, action_name: str, gateway_arn: str) -> str:
    return (
        f'{effect}(\n'
        f'  {principal},\n'
        f'  action == AgentCore::Action::"{action_name}",\n'
        f'  resource == AgentCore::Gateway::"{gateway_arn}"\n'
        f') when {{\n'
    )


def _brand_match(brands) -> str:
    alternatives = " || ".join(f'principal.getTag("brand") == "{b}"' for b in brands)
    return f'principal.hasTag("brand") && ({alternatives})'


def _user_match(subs) -> str:
    return " || ".join(f'(principal.id) == "{s}"' for s in subs)


def permit_statement(layers: ToolLayers, action_name: str, gateway_arn: str) -> str:
    """The tool's permit, or "" when no layer allows it (default-deny applies).

    The user clause keeps the IamEntity alternative the per-user permit has always
    had; the platform and brand clauses are for signed-in users only.
    """
    clauses = []
    if layers.platform:
        clauses.append(_OAUTH_USER)
    if layers.brands:
        clauses.append(f"({_OAUTH_USER} && {_brand_match(layers.brands)})")
    if layers.users:
        clauses.append(
            f"(({_OAUTH_USER} || (principal is AgentCore::IamEntity)) &&\n"
            f"   ({_user_match(layers.users)}))")
    if not clauses:
        return ""
    body = " ||\n  ".join(clauses)
    return _head("permit", "principal", action_name, gateway_arn) + f"  {body}\n}};"


def forbid_statement(layers: ToolLayers, action_name: str, gateway_arn: str) -> str:
    """The tool's forbid, or "" when no brand or user denies it."""
    clauses = []
    if layers.denied_brands:
        clauses.append(f"({_brand_match(layers.denied_brands)})")
    if layers.denied_users:
        clauses.append(f"({_user_match(layers.denied_users)})")
    if not clauses:
        return ""
    body = " ||\n  ".join(clauses)
    return (_head("forbid", "principal is AgentCore::OAuthUser", action_name, gateway_arn)
            + f"  {body}\n}};")


def statement(kind: str, layers: ToolLayers, action_name: str, gateway_arn: str) -> str:
    build = permit_statement if kind == PERMIT else forbid_statement
    return build(layers, action_name, gateway_arn)


def plan(wanted: str, existing_policy_id: str) -> str:
    """create | update | delete | none, for one policy."""
    if wanted:
        return "update" if existing_policy_id else "create"
    return "delete" if existing_policy_id else "none"


# ---------------------------------------------------------------------------
# DynamoDB reads
# ---------------------------------------------------------------------------

def scan_rows(table) -> list[dict]:
    """Every `__permissions__` row, every layer.

    Consistent, because the admin API rebuilds straight after writing a row and
    an eventually consistent scan can return the row as it was before the save.
    """
    kwargs: dict[str, Any] = {
        "FilterExpression": "skillName = :sk",
        "ExpressionAttributeValues": {":sk": PERMISSIONS_SK},
        "ConsistentRead": True,
    }
    rows: list[dict] = []
    while True:
        resp = table.scan(**kwargs)
        rows.extend(resp.get("Items") or [])
        token = resp.get("LastEvaluatedKey")
        if not isinstance(token, dict) or not token:
            return rows
        kwargs["ExclusiveStartKey"] = token


def unsettled(table) -> dict[str, set[str]]:
    """{tool: kinds} whose last recorded write did not end ACTIVE.

    A save that failed in Cedar leaves its row saved; re-sending the same body
    then changes nothing, so without this it would rebuild nothing and answer 200
    over a policy that is still broken. Rows written before statuses were
    recorded carry none and count as settled.
    """
    from boto3.dynamodb.conditions import Key

    kwargs: dict[str, Any] = {
        "KeyConditionExpression": Key("userId").eq(SYSTEM_KEY)
        & Key("skillName").begins_with("__tool_"),
        "ConsistentRead": True,
    }
    out: dict[str, set[str]] = {}
    while True:
        resp = table.query(**kwargs)
        for item in resp.get("Items") or []:
            status = str(item.get("status") or "")
            parsed = _parse_system_sk(str(item.get("skillName", "")))
            if parsed and status and status != "ACTIVE":
                out.setdefault(parsed[0], set()).add(parsed[1])
        token = resp.get("LastEvaluatedKey")
        if not isinstance(token, dict) or not token:
            return out
        kwargs["ExclusiveStartKey"] = token


# ---------------------------------------------------------------------------
# Writing (clients injected, so the same path runs in the Lambda and in scripts)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Target:
    """Where one tool's policies live.

    `action_name` is `{targetName}___{tool}` and `gateway_arn` the tool's own
    gateway; `control` is a bedrock-agentcore-control client in that gateway's
    region and `engine_id` the policy engine attached to it. A policy written to
    another region's engine is ACTIVE and inert.
    """

    tool: str
    action_name: str
    gateway_arn: str
    engine_id: str
    control: Any
    region: str = ""


@dataclass(frozen=True)
class _Pending:
    target: Target
    kind: str
    policy_id: str
    action: str


def _failure(tool: str, kind: str, status: str, reason: str) -> dict:
    return {"tool": tool, "policy": policy_name(tool, kind), "status": status,
            "reason": reason}


def _error_code(exc: Exception) -> str:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        return str((response.get("Error") or {}).get("Code") or "")
    return type(exc).__name__


def _cedar_text(policy: dict) -> str:
    return str(((policy.get("definition") or {}).get("cedar") or {}).get("statement") or "")


def _record(table, target: Target, kind: str, policy_id: str, status: str,
            reasons, now: str) -> None:
    item = {
        "userId": SYSTEM_KEY,
        "skillName": system_sk(target.tool, kind),
        "policyName": policy_name(target.tool, kind),
        # Which engine holds it, so a later delete does not have to re-derive the
        # region from a catalog that may have changed under it.
        "region": target.region,
        "status": status,
        "updatedAt": now,
    }
    if policy_id:
        item["policyId"] = policy_id
    reasons = [str(r) for r in reasons or [] if r]
    if reasons:
        item["statusReasons"] = reasons
    table.put_item(Item=item)


def _find_by_name(target: Target, name: str) -> str:
    """A policy of this name already on the engine (its id row was lost), or ""."""
    kwargs: dict[str, Any] = {"policyEngineId": target.engine_id}
    while True:
        page = target.control.list_policies(**kwargs)
        for p in page.get("policies") or []:
            if p.get("name") == name:
                return str(p.get("policyId") or "")
        token = page.get("nextToken")
        if not isinstance(token, str) or not token:
            return ""
        kwargs["nextToken"] = token


def _current(target: Target, policy_id: str, deadline: float, sleep, clock) -> dict | None:
    """The policy once it has stopped CREATING/UPDATING, or None when it is gone.

    UpdatePolicy and DeletePolicy reject with ConflictException while a previous
    edit is still settling, which used to leave the row permitting a tool that
    Cedar denied.
    """
    while True:
        try:
            policy = target.control.get_policy(
                policyEngineId=target.engine_id, policyId=policy_id)
        except Exception as exc:  # noqa: BLE001
            if _error_code(exc) == "ResourceNotFoundException":
                return None
            raise
        if str(policy.get("status") or "") not in _SETTLING or clock() >= deadline:
            return policy
        sleep(_POLL_SECONDS)


def _write(table, target: Target, kind: str, layers: ToolLayers, now: str,
           deadline: float, sleep, clock):
    """Issue one policy's create/update/delete. Returns a _Pending, a failure, or None."""
    sk = system_sk(target.tool, kind)
    name = policy_name(target.tool, kind)
    wanted = statement(kind, layers, target.action_name, target.gateway_arn)
    record = table.get_item(Key={"userId": SYSTEM_KEY, "skillName": sk}).get("Item") or {}
    policy_id = str(record.get("policyId") or "")
    try:
        if not policy_id and wanted:
            policy_id = _find_by_name(target, name)
        current = _current(target, policy_id, deadline, sleep, clock) if policy_id else None
        if current is None:
            policy_id = ""
        action = plan(wanted, policy_id)
        if action == "none":
            if record:
                table.delete_item(Key={"userId": SYSTEM_KEY, "skillName": sk})
            return None
        if action == "update" and current.get("status") == "ACTIVE" \
                and _cedar_text(current) == wanted:
            if record.get("policyId") != policy_id or \
                    record.get("status") not in (None, "", "ACTIVE"):
                _record(table, target, kind, policy_id, "ACTIVE", [], now)
            return None
        definition = {"cedar": {"statement": wanted}}
        if action == "create":
            description = (f"Controls access to the {target.tool} tool" if kind == PERMIT
                           else f"Blocks the {target.tool} tool for the brands and "
                                f"users that deny it")
            policy_id = str(target.control.create_policy(
                policyEngineId=target.engine_id, name=name, definition=definition,
                description=description, validationMode="IGNORE_ALL_FINDINGS",
            )["policyId"])
        elif action == "update":
            target.control.update_policy(
                policyEngineId=target.engine_id, policyId=policy_id,
                definition=definition, validationMode="IGNORE_ALL_FINDINGS")
        else:
            target.control.delete_policy(
                policyEngineId=target.engine_id, policyId=policy_id)
    except Exception as exc:  # noqa: BLE001
        reason = f"{_error_code(exc) or type(exc).__name__}: {exc}"
        _record(table, target, kind, policy_id, ERROR, [reason], now)
        return _failure(target.tool, kind, ERROR, reason)
    _record(table, target, kind, policy_id,
            {"create": "CREATING", "update": "UPDATING"}.get(action, "DELETING"), [], now)
    return _Pending(target, kind, policy_id, action)


def _settle(table, pending: list[_Pending], now: str, deadline: float, sleep,
            clock) -> list[dict]:
    """Poll every written policy, together, until each is ACTIVE, gone, or failed."""
    failures: list[dict] = []
    waiting = list(pending)
    while waiting:
        still: list[tuple[_Pending, str]] = []
        for p in waiting:
            tool, sk = p.target.tool, system_sk(p.target.tool, p.kind)
            try:
                policy = p.target.control.get_policy(
                    policyEngineId=p.target.engine_id, policyId=p.policy_id)
            except Exception as exc:  # noqa: BLE001
                if p.action == "delete" and _error_code(exc) == "ResourceNotFoundException":
                    table.delete_item(Key={"userId": SYSTEM_KEY, "skillName": sk})
                    continue
                reason = f"could not read the policy back: {exc}"
                _record(table, p.target, p.kind, p.policy_id, ERROR, [reason], now)
                failures.append(_failure(tool, p.kind, ERROR, reason))
                continue
            status = str(policy.get("status") or "")
            # A deleted policy is done when it is gone; until then it is settling.
            if status in _SETTLING or (p.action == "delete" and not status.endswith("FAILED")):
                still.append((p, status))
                continue
            if status == "ACTIVE":
                _record(table, p.target, p.kind, p.policy_id, status, [], now)
                continue
            reasons = [str(r) for r in policy.get("statusReasons") or []]
            _record(table, p.target, p.kind, p.policy_id, status, reasons, now)
            failures.append(_failure(tool, p.kind, status,
                                     "; ".join(reasons) or f"{status} after {p.action}"))
        waiting = [p for p, _ in still]
        if waiting and clock() >= deadline:
            for p, status in still:
                failures.append(_failure(
                    p.target.tool, p.kind, status,
                    f"still {status} when the wait ran out; it may yet settle, so "
                    f"read it back before relying on it"))
            break
        if waiting:
            sleep(_POLL_SECONDS)
    return failures


def rebuild(table, targets, rows, *, now: str, timeout: float = 20.0,
            sleep=time.sleep, clock=time.monotonic) -> list[dict]:
    """Rewrite each tool's permit and/or forbid from `rows`, then wait for them.

    `targets` is [(Target, kinds)], kinds a subset of KINDS. Every write is issued
    first and the policies are then polled together, so the wait is the slowest
    policy's rather than the sum: the admin API sits behind API Gateway's 29 s.
    A policy whose statement is already what the rows say is left alone.

    Returns failures as [{tool, policy, status, reason}]; [] means every policy
    written is ACTIVE (or deleted). Each outcome is recorded on the policy's
    `__system__` row, which is what `unsettled` reads.
    """
    deadline = clock() + timeout
    pending: list[_Pending] = []
    failures: list[dict] = []
    for target, kinds in targets:
        layers = layers_for(target.tool, rows)
        for kind in KINDS:
            if kind not in kinds:
                continue
            outcome = _write(table, target, kind, layers, now, deadline, sleep, clock)
            if isinstance(outcome, _Pending):
                pending.append(outcome)
            elif outcome:
                failures.append(outcome)
    failures.extend(_settle(table, pending, now, deadline, sleep, clock))
    return failures


def verify(table, targets, rows) -> list[dict]:
    """Read each tool's policies back and compare them with what `rows` say.

    A 200 from the control plane proves nothing (see the module docstring), so a
    script that writes policies ends by checking: the policy exists exactly when a
    statement is wanted, is ACTIVE and enforcing, and says what the rows say.
    Returns problems in the same shape as `rebuild`'s failures.
    """
    problems: list[dict] = []
    for target, kinds in targets:
        layers = layers_for(target.tool, rows)
        for kind in KINDS:
            if kind not in kinds:
                continue
            wanted = statement(kind, layers, target.action_name, target.gateway_arn)
            record = table.get_item(Key={
                "userId": SYSTEM_KEY, "skillName": system_sk(target.tool, kind),
            }).get("Item") or {}
            policy_id = str(record.get("policyId") or "")
            if not policy_id:
                if wanted:
                    problems.append(_failure(target.tool, kind, "MISSING",
                                             "no policy is recorded for it"))
                continue
            try:
                policy = target.control.get_policy(
                    policyEngineId=target.engine_id, policyId=policy_id)
            except Exception as exc:  # noqa: BLE001
                problems.append(_failure(target.tool, kind, ERROR, str(exc)))
                continue
            status = str(policy.get("status") or "")
            mode = str(policy.get("enforcementMode") or "ACTIVE")
            if not wanted:
                problems.append(_failure(target.tool, kind, status,
                                         "exists although no layer asks for it"))
            elif status != "ACTIVE" or mode != "ACTIVE":
                problems.append(_failure(
                    target.tool, kind, status,
                    f"enforcementMode={mode}; "
                    f"{'; '.join(str(r) for r in policy.get('statusReasons') or [])}"))
            elif _cedar_text(policy) != wanted:
                problems.append(_failure(target.tool, kind, status,
                                         "its statement differs from what the rows say"))
    return problems
