#!/usr/bin/env python3
"""Put the gateway's tools on each brand's layer without changing anyone's access.

    ./venv/bin/python scripts/migrate-tool-grants-to-layers.py             # report only
    ./venv/bin/python scripts/migrate-tool-grants-to-layers.py --verbose   # + every user
    ./venv/bin/python scripts/migrate-tool-grants-to-layers.py --apply

Why
---
Tool grants were per user only: `(<sub>, "__permissions__").allowedTools`, compiled
into one Cedar permit per tool listing subs, and self sign-up wrote every gateway
tool into each new user's row. Grants are now layered (platform, brand, user;
shared/tool_grants.py) and sign-up writes nothing: the brand's permit covers its
users. So each brand needs its layer row, and the bound users who held less than
the brand set must not gain anything from it.

What it writes
--------------
    (__brand_<id>__, __permissions__).allowedTools = the main gateway's tools
        for every brand in the registry whose row grants nothing yet. A brand
        whose row already grants is kept as it is, and so are its users: that
        layer is already the intended access.
    (<sub>, __permissions__).deniedTools += brand set - the user's allowedTools
        for every user BOUND to a brand written above. A user with no row gets a
        row denying the whole set. allowedTools is never touched, so the user
        permits stay exactly as they are. Marked `layersMigratedAt`.
    Users with no binding (staff) are left alone: no `brand` claim, so no brand
    permit can reach them.

Access is "allowed by any layer, minus denied by the brand or the user" (forbid
wins), and the planner computes it for every user before and after: `--apply`
refuses to run if any user's set would change.

Order with --apply
------------------
    1. user denials          3. brand rows
    2. ToolBlock forbids     4. ToolPolicy permits
       (rebuilt, ACTIVE,     5. every affected policy read back
        read back)              against the rows
The forbids land before the permits, so there is no moment when a brand permit is
live without the blocks that keep narrowed users narrowed. A forbid that fails
stops the run before any brand row exists, so no later admin save can compile a
brand permit over a missing block. Policies are written through
tool_grants.rebuild, the admin API's own code path.

Idempotent: a brand row that grants marks its brand done, a user row already
holding a denial is not denied twice, and a policy that already says what the rows
say is not rewritten. Re-running after a partial run finishes it.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "shared"))
import config_layers  # noqa: E402
import tool_grants  # noqa: E402

MARK = "layersMigratedAt"
BINDING_SK = "__brand__"


# ---------------------------------------------------------------------------
# Planning — pure, so it is tested without AWS
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BrandStep:
    brand: str
    action: str                 # write | keep
    tools: tuple[str, ...]
    members: int


@dataclass(frozen=True)
class UserStep:
    sub: str
    brand: str
    # deny | unchanged | kept-brand | unknown-brand | unbound
    action: str
    adds: tuple[str, ...] = ()      # the denials this run adds
    denied: tuple[str, ...] = ()    # the row's deniedTools afterwards
    new_row: bool = False


@dataclass
class Plan:
    brands: list[BrandStep] = field(default_factory=list)
    users: list[UserStep] = field(default_factory=list)
    rows_after: list[dict] = field(default_factory=list)
    # sub -> (tools before, tools after); must stay empty
    changed_access: dict[str, tuple[list[str], list[str]]] = field(default_factory=dict)

    def by(self, action: str) -> list[UserStep]:
        return [u for u in self.users if u.action == action]

    def brands_written(self) -> list[BrandStep]:
        return [b for b in self.brands if b.action == "write"]

    def tools_to_rebuild(self) -> list[str]:
        """Every tool a written brand grants or any row denies."""
        tools = {t for b in self.brands_written() for t in b.tools}
        for row in self.rows_after:
            if tool_grants.layer_of(str(row.get("userId", ""))):
                tools.update(tool_grants.tool_names(row.get("deniedTools")))
        return sorted(tools)


def _by_key(rows) -> dict[str, dict]:
    return {str(r["userId"]): r for r in rows
            if str(r.get("skillName", tool_grants.PERMISSIONS_SK)) == tool_grants.PERMISSIONS_SK}


def access(rows, bindings: dict[str, str], subs) -> dict[str, list[str]]:
    """What Cedar grants each sub, given every layer's rows and each sub's brand."""
    by_key = _by_key(rows)
    platform = by_key.get(config_layers.PLATFORM_SCOPE)
    out = {}
    for sub in subs:
        scope = config_layers.brand_scope(bindings.get(sub, ""))
        out[sub] = tool_grants.effective(platform, by_key.get(scope) if scope else None,
                                         by_key.get(sub))
    return out


def plan(rows, bindings: dict[str, str], brand_ids, brand_tools, now: str = "") -> Plan:
    """What to write, given every `__permissions__` row, each user's bound brand, the
    registry's brands and the tools a new brand layer grants."""
    by_key = _by_key(rows)
    after = {k: dict(v) for k, v in by_key.items()}
    out = Plan()

    brand_sets: dict[str, list[str]] = {}
    members: dict[str, int] = {}
    for sub, brand in bindings.items():
        members[brand] = members.get(brand, 0) + 1
    for brand in sorted(brand_ids):
        scope = config_layers.brand_scope(brand)
        if not scope:
            continue
        held = tool_grants.tool_names((by_key.get(scope) or {}).get("allowedTools"))
        if held:
            out.brands.append(BrandStep(brand, "keep", tuple(held), members.get(brand, 0)))
            continue
        tools = sorted(set(brand_tools))
        brand_sets[brand] = tools
        out.brands.append(BrandStep(brand, "write", tuple(tools), members.get(brand, 0)))
        row = dict(by_key.get(scope) or {"userId": scope, "skillName": tool_grants.PERMISSIONS_SK})
        row["allowedTools"] = tools
        if now:
            row[MARK] = now
        after[scope] = row

    users = {k for k in by_key if tool_grants.layer_of(k) == tool_grants.USER}
    users |= {s for s in bindings if tool_grants.layer_of(s) == tool_grants.USER}
    for sub in sorted(users):
        row = by_key.get(sub)
        brand = bindings.get(sub, "")
        if not brand:
            out.users.append(UserStep(sub, "", "unbound"))
            continue
        if brand not in brand_ids:
            out.users.append(UserStep(sub, brand, "unknown-brand"))
            continue
        if brand not in brand_sets:
            out.users.append(UserStep(sub, brand, "kept-brand"))
            continue
        allowed = set(tool_grants.tool_names((row or {}).get("allowedTools")))
        denied = set(tool_grants.tool_names((row or {}).get("deniedTools")))
        adds = sorted(set(brand_sets[brand]) - allowed - denied)
        if not adds:
            out.users.append(UserStep(sub, brand, "unchanged", denied=tuple(sorted(denied))))
            continue
        new_denied = sorted(denied | set(adds))
        out.users.append(UserStep(sub, brand, "deny", tuple(adds), tuple(new_denied),
                                  new_row=row is None))
        new = dict(row or {"userId": sub, "skillName": tool_grants.PERMISSIONS_SK})
        new["deniedTools"] = new_denied
        if now:
            new[MARK] = now
        after[sub] = new

    out.rows_after = list(after.values())
    before_access = access(by_key.values(), bindings, users)
    after_access = access(out.rows_after, bindings, users)
    out.changed_access = {s: (before_access[s], after_access[s]) for s in users
                          if before_access[s] != after_access[s]}
    return out


def tool_summary(rows, tools) -> list[str]:
    """One line per tool: who its permit and its forbid name, after the plan."""
    lines = []
    for tool in tools:
        lay = tool_grants.layers_for(tool, rows)
        lines.append(
            f"  {tool:22s} permit: platform={'yes' if lay.platform else 'no':3s} "
            f"brands={','.join(lay.brands) or '-':12s} users={len(lay.users):<3d} "
            f"forbid: brands={','.join(lay.denied_brands) or '-':8s} "
            f"users={len(lay.denied_users)}")
    return lines


# ---------------------------------------------------------------------------
# AWS
# ---------------------------------------------------------------------------

def _deployment(region: str | None) -> dict:
    outputs = json.loads((REPO / "cdk-outputs.json").read_text())
    stack = next(iter(outputs.values()))
    state = json.loads((REPO / "agentcore-state.json").read_text())
    pool_id = stack["UserPoolId"]
    return {
        "table": stack.get("SkillsTableName") or "smarthome-skills",
        # A pool id is `<region>_<id>`; the admin API, its table and the tools
        # gateway all live there.
        "region": region or pool_id.split("_", 1)[0],
        "gatewayId": state.get("gatewayId", ""),
        "websearchGatewayId": state.get("websearchGatewayId", ""),
        "websearchRegion": state.get("websearchGatewayRegion", "us-east-1"),
    }


def _gateway_catalog(dep: dict):
    """The admin API's own gateway_catalog, so a tool resolves to the same Cedar
    action and gateway here as it does on a permission save."""
    path = REPO / "cdk" / "lambda" / "admin-api" / "gateway_catalog.py"
    spec = importlib.util.spec_from_file_location("admin_gateway_catalog", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.REGION = dep["region"]
    module.GATEWAY_ID = dep["gatewayId"]
    module.WEBSEARCH_GATEWAY_ID = dep["websearchGatewayId"]
    module.WEBSEARCH_GATEWAY_REGION = dep["websearchRegion"]
    return module


def load_bindings(table) -> dict[str, str]:
    """{sub: brand} from every `(<sub>, "__brand__")` binding row."""
    kwargs = {"FilterExpression": "skillName = :sk",
              "ExpressionAttributeValues": {":sk": BINDING_SK}, "ConsistentRead": True}
    out = {}
    while True:
        resp = table.scan(**kwargs)
        for item in resp.get("Items") or []:
            sub = str(item.get("userId", ""))
            if tool_grants.layer_of(sub) == tool_grants.USER and item.get("brand"):
                out[sub] = str(item["brand"])
        token = resp.get("LastEvaluatedKey")
        if not token:
            return out
        kwargs["ExclusiveStartKey"] = token


def resolve_targets(catalog_module, s3_client, table, tools, home_region) -> list:
    """A tool_grants.Target per tool: its action and gateway from the catalog, and the
    policy engine attached to that gateway. Refuses an engine that is not the one
    the admin API has recorded for the region, since the two would then write to
    different engines."""
    catalog, errors = catalog_module.catalog(s3_client, refresh=True)
    by_name = {e["name"]: e for e in catalog}
    missing = [t for t in tools if t not in by_name]
    if missing:
        raise RuntimeError(f"no gateway exposes {missing}; catalog errors: {errors}")
    targets = []
    for tool in tools:
        entry = by_name[tool]
        control = catalog_module.control(entry["region"])
        gw = control.get_gateway(gatewayIdentifier=entry["gatewayId"])
        engine_arn = (gw.get("policyEngineConfiguration") or {}).get("arn", "")
        if not engine_arn:
            raise RuntimeError(f"gateway {entry['gatewayId']} has no policy engine "
                               f"attached; nothing enforces {tool} yet")
        engine_id = engine_arn.rsplit("/", 1)[-1]
        sk = "__policy_engine__" if entry["region"] == home_region \
            else f"__policy_engine_{entry['region']}__"
        recorded = (table.get_item(Key={"userId": tool_grants.SYSTEM_KEY, "skillName": sk})
                    .get("Item") or {}).get("policyEngineId")
        if recorded and recorded != engine_id:
            raise RuntimeError(f"gateway {entry['gatewayId']} enforces engine {engine_id} "
                               f"but the admin API records {recorded} for {entry['region']}")
        targets.append(tool_grants.Target(
            tool=tool, action_name=entry["actionName"],
            gateway_arn=gw.get("gatewayArn") or catalog_module.gateway_arn(
                entry["gatewayId"], entry["region"]),
            engine_id=engine_id, control=control, region=entry["region"]))
    return targets


def _conditional_failed(exc: Exception) -> bool:
    return "ConditionalCheckFailed" in type(exc).__name__ or "ConditionalCheckFailed" in str(exc)


def write_user_denials(table, the_plan: Plan, now: str) -> tuple[int, list[str]]:
    written, errors = 0, []
    for u in the_plan.by("deny"):
        try:
            table.update_item(
                Key={"userId": u.sub, "skillName": tool_grants.PERMISSIONS_SK},
                UpdateExpression=f"SET deniedTools = :d, {MARK} = :t, updatedAt = :t",
                ExpressionAttributeValues={":d": list(u.denied), ":t": now})
            written += 1
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{u.sub}: {exc}")
    return written, errors


def write_brand_rows(table, the_plan: Plan, now: str) -> tuple[int, list[str]]:
    """Conditional: a brand row an admin filled meanwhile is not overwritten."""
    written, errors = 0, []
    for b in the_plan.brands_written():
        try:
            table.update_item(
                Key={"userId": config_layers.brand_scope(b.brand),
                     "skillName": tool_grants.PERMISSIONS_SK},
                UpdateExpression=f"SET allowedTools = :a, {MARK} = :t, updatedAt = :t",
                ConditionExpression="attribute_not_exists(allowedTools) OR size(allowedTools) = :zero",
                ExpressionAttributeValues={":a": list(b.tools), ":t": now, ":zero": 0})
            written += 1
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{b.brand}: {'written meanwhile, left as it is' if _conditional_failed(exc) else exc}")
    return written, errors


def _print_problems(title: str, problems: list[dict]) -> None:
    if problems:
        print(f"\n  {title}: {len(problems)}")
        for p in problems:
            print(f"    {p['policy']}: {p['status']}: {p['reason']}")


def apply(table, the_plan: Plan, targets, now: str, timeout: float = 180.0) -> int:
    """Steps 1-5 of the module docstring. Returns the exit code."""
    written, errors = write_user_denials(table, the_plan, now)
    print(f"\n  1. user denials written: {written}")
    if errors:
        _print_problems("user rows that failed", [
            {"policy": e.split(":", 1)[0], "status": "ERROR", "reason": e} for e in errors])
        return 1

    blocks = [(t, {tool_grants.BLOCK}) for t in targets]
    rows = tool_grants.scan_rows(table)
    failures = tool_grants.rebuild(table, blocks, rows, now=now, timeout=timeout)
    failures += tool_grants.verify(table, blocks, rows)
    print(f"  2. forbids rebuilt for {len(blocks)} tool(s)")
    if failures:
        _print_problems("forbids not ACTIVE as the rows say (stopping before the brand rows)",
                        failures)
        return 1

    written, errors = write_brand_rows(table, the_plan, now)
    print(f"  3. brand rows written: {written}")
    for e in errors:
        print(f"    {e}")

    permits = [(t, {tool_grants.PERMIT}) for t in targets]
    rows = tool_grants.scan_rows(table)
    failures = tool_grants.rebuild(table, permits, rows, now=now, timeout=timeout)
    print(f"  4. permits rebuilt for {len(permits)} tool(s)")

    everything = [(t, set(tool_grants.KINDS)) for t in targets]
    problems = tool_grants.verify(table, everything, tool_grants.scan_rows(table))
    _print_problems("permits that failed", failures)
    _print_problems("policies that do not read back as the rows say", problems)
    if not (failures or problems):
        print("  5. every affected policy is ACTIVE and says what the rows say")
    return 1 if (failures or problems or errors) else 0


def report(the_plan: Plan, verbose: bool) -> None:
    print("\n  brand layers")
    for b in the_plan.brands:
        verb = "WRITE" if b.action == "write" else "keep "
        print(f"    {verb} __brand_{b.brand}__  {b.members:>3d} bound user(s)  "
              f"tools={','.join(b.tools)}")
    if not the_plan.brands:
        print("    (no brand in the registry)")

    counts: dict[str, int] = {}
    for u in the_plan.users:
        counts[u.action] = counts.get(u.action, 0) + 1
    print("\n  users  " + "  ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    deny = the_plan.by("deny")
    print(f"  {len(deny)} user(s) keep exactly their current tools because of a block "
          f"this run writes ({sum(1 for u in deny if u.new_row)} of them have no row yet)")
    if verbose:
        for u in the_plan.users:
            extra = f" deny+={','.join(u.adds)}" if u.adds else ""
            print(f"    {u.action:13s} {u.brand or '-':8s} {u.sub}{extra}")

    print("\n  per tool, after the migration")
    for line in tool_summary(the_plan.rows_after, the_plan.tools_to_rebuild()):
        print(line)

    if the_plan.changed_access:
        print(f"\n  ACCESS WOULD CHANGE for {len(the_plan.changed_access)} user(s); "
              f"refusing to apply:")
        for sub, (before, after) in sorted(the_plan.changed_access.items()):
            print(f"    {sub}: {before} -> {after}")
    else:
        print("\n  every user's effective tools are unchanged by this plan")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true",
                        help="write the rows and rebuild the policies (default: report only)")
    parser.add_argument("--verbose", action="store_true", help="list every user")
    parser.add_argument("--region", help="override the region derived from the pool id")
    args = parser.parse_args(argv)

    import boto3
    import brands

    dep = _deployment(args.region)
    print(f"  table {dep['table']}  region {dep['region']}  gateway {dep['gatewayId']}  "
          f"mode {'APPLY' if args.apply else 'report only'}")
    table = boto3.resource("dynamodb", region_name=dep["region"]).Table(dep["table"])
    s3_client = boto3.client("s3", region_name=dep["region"])
    catalog_module = _gateway_catalog(dep)

    catalog, errors = catalog_module.catalog(s3_client)
    brand_tools = sorted(e["name"] for e in catalog if e["gatewayId"] == dep["gatewayId"])
    if not brand_tools:
        print(f"  ERROR: no tools read from the main gateway ({errors})")
        return 1
    print(f"  main gateway tools: {', '.join(brand_tools)}")

    rows = tool_grants.scan_rows(table)
    bindings = load_bindings(table)
    brand_ids = sorted(brands.registry(table))
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    the_plan = plan(rows, bindings, brand_ids, brand_tools, now)
    print(f"  {len(rows)} permission row(s), {len(bindings)} binding(s), "
          f"brands {brand_ids}")
    report(the_plan, args.verbose)

    if the_plan.changed_access:
        return 1
    if not args.apply:
        print(f"\n  report only: {len(the_plan.by('deny'))} user row(s) and "
              f"{len(the_plan.brands_written())} brand row(s) would be written, then "
              f"{len(the_plan.tools_to_rebuild())} tool(s) rebuilt. Re-run with --apply.")
        return 0
    targets = resolve_targets(catalog_module, s3_client, table,
                              the_plan.tools_to_rebuild(), dep["region"])
    return apply(table, the_plan, targets, now)


if __name__ == "__main__":
    sys.exit(main())
