#!/usr/bin/env python3
"""Set up the demo brands on a live deployment. Idempotent; report by default.

    ./venv/bin/python scripts/setup-brands.py            # report what would change
    ./venv/bin/python scripts/setup-brands.py --apply

Four steps, in the order that keeps every existing user signed in:

  1. registry   write the brand rows (brands.py): AWS-A on the platform app
                client with platform accounts, AWS-B on its own app client with
                its federated IdP. AWS-B sells a subset of the device catalog
                (`deviceIds`, seeded once; see AWS_B_DEVICE_IDS); AWS-A has the
                whole catalog. Each brand's warranty term (`warrantyMonths`, seeded
                once; see WARRANTY_MONTHS). An UPDATE, not a put: the row also
                carries fields the admin console owns (deviceIds and warrantyMonths
                after seeding, quota, tokenBudgetMonthly), and a re-run must not
                reset them.
  2. audiences  add every brand's app client to `allowedAudience` on every
                authorizer that checks a user's idToken — the three gateways in
                this region, the web-search gateway in us-east-1, the A/B gateway
                and every A2A sub-agent runtime in deployed-state.json (plus
                their in-container COGNITO_APP_CLIENT_IDS). An idToken names the client that issued it
                in `aud`, so a brand missing here has every user refused. Done
                BEFORE any AWS-B user can sign in, so the first one is not turned
                away. (The text/bundles/voice runtimes get theirs from
                restore-text-runtime-config.py, which reads the same outputs.)
  3. bindings   bind every existing user to a brand: federated users to their
                IdP's brand, everyone else to the default brand AWS-A. Bindings
                are conditional writes, so a user already bound keeps their brand.
                Members of `brand-admin-*` groups are platform staff and get none.
  4. config     publish the brand list into the chatbot's and the device
                simulator's config.js, so each app knows which client and login
                method `?brand=` selects, and the simulator which devices to
                render: each brand's `deviceIds` as the IoT Lambdas will serve
                them, read from the live row (omitted = the whole catalog).

`UpdateGateway` and `UpdateAgentRuntime` are full PUTs, so every field the Get
returned that the Update accepts is passed back (from the SDK service model), and
each result is read back.
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "shared"))
import brands  # noqa: E402
import device_catalog  # noqa: E402
import runtime_inbound  # noqa: E402

REGION = "us-west-2"
APPLY = "--apply" in sys.argv

# The demo's second brand sells no kitchen appliances and no TV backlight. Checked
# against the catalog on import, so a renamed device fails here rather than being
# seeded as an id that silently never appears.
AWS_B_DEVICE_IDS = device_catalog.normalise_device_ids([
    "living-strip-1", "bedroom-light-1", "living-fan-1", "living-plug-1",
    "living-sensor-1", "living-led-1", "bedroom-humidifier-1", "living-purifier-1",
])

# Each brand's warranty, in whole months from the purchase date, which the
# customer-service agent's check_warranty reads (shared/support_model.py). The two
# demo brands differ on purpose: a warranty answer that came out the same for both
# would not show it was read from the brand at all.
WARRANTY_MONTHS = {"aws-a": 24, "aws-b": 36}

# Fields this script owns and overwrites on every run, vs fields it only seeds
# when the row has none: once seeded, the admin console owns them. A brand's
# warranty term is a commercial decision, so a re-run of a setup script must not
# quietly put an edited one back.
_OWNED_FIELDS = ("displayName", "appClientIds", "login", "idpName", "color", "status")
_SEEDED_FIELDS = ("deviceIds", "warrantyMonths")


def log(msg: str) -> None:
    print(msg, flush=True)


def _outputs() -> dict:
    cdk = json.loads((ROOT / "cdk-outputs.json").read_text())
    return cdk[next(iter(cdk))]


def brand_rows(out: dict) -> dict[str, dict]:
    return {
        "aws-a": {
            "displayName": "AWS-A", "appClientIds": [out["UserPoolClientId"]],
            "login": "password", "color": "#FF9900", "status": "active",
            "warrantyMonths": WARRANTY_MONTHS["aws-a"],
        },
        "aws-b": {
            "displayName": "AWS-B", "appClientIds": [out["BrandAppClientIdAwsB"]],
            "login": "oidc", "idpName": "AWS-B", "color": "#2563EB", "status": "active",
            "deviceIds": AWS_B_DEVICE_IDS,
            "warrantyMonths": WARRANTY_MONTHS["aws-b"],
        },
    }


def registry_update(row: dict) -> dict:
    """UpdateItem arguments (all but Key) that write a planned brand row.

    Owned fields are SET; seeded fields are set only if the row has none
    (`if_not_exists`). Every other attribute on the live row is left alone.
    """
    sets: list[str] = []
    names: dict[str, str] = {}
    values: dict[str, object] = {}
    fields = [f for f in _OWNED_FIELDS + _SEEDED_FIELDS if f in row]
    for i, field in enumerate(fields):
        names[f"#f{i}"] = field
        values[f":v{i}"] = row[field]
        sets.append(f"#f{i} = if_not_exists(#f{i}, :v{i})" if field in _SEEDED_FIELDS
                    else f"#f{i} = :v{i}")
    return {"UpdateExpression": "SET " + ", ".join(sets),
            "ExpressionAttributeNames": names, "ExpressionAttributeValues": values}


def effective_row(planned: dict, live: dict | None) -> dict:
    """The row as it stands once `registry_update(planned)` has been applied to `live`."""
    out = dict(live or {})
    for field in _OWNED_FIELDS:
        if field in planned:
            out[field] = planned[field]
    for field in _SEEDED_FIELDS:
        if field in planned and field not in out:
            out[field] = planned[field]
    return out


def _describe_devices(planned: dict, live: dict | None) -> str:
    live = live or {}
    if "deviceIds" in live:
        ids = device_catalog.device_ids(live)
        note = "" if "deviceIds" not in planned or ids == planned["deviceIds"] else (
            f"; differs from the demo seed ({len(planned['deviceIds'])}), kept")
        return f"deviceIds: {len(ids)} device(s), live value kept{note}"
    if "deviceIds" in planned:
        verb = "seeded" if APPLY else "would seed"
        return f"deviceIds: {verb} {len(planned['deviceIds'])}: {', '.join(planned['deviceIds'])}"
    return "deviceIds: none (the whole catalog)"


def _describe_warranty(planned: dict, live: dict | None) -> str:
    live = live or {}
    if "warrantyMonths" in live:
        note = "" if live["warrantyMonths"] == planned.get("warrantyMonths") else (
            f"; differs from the demo seed ({planned.get('warrantyMonths')}), kept")
        return f"warrantyMonths: {live['warrantyMonths']}, live value kept{note}"
    if "warrantyMonths" in planned:
        verb = "seeded" if APPLY else "would seed"
        return f"warrantyMonths: {verb} {planned['warrantyMonths']}"
    return "warrantyMonths: none (no warranty terms)"


def step_registry(table, out: dict) -> dict[str, dict]:
    """Write the brand rows. Returns {brandId: row as it stands after this run}."""
    log("[1] brand registry")
    effective: dict[str, dict] = {}
    for brand_id, row in brand_rows(out).items():
        key = {"userId": brands.REGISTRY_USER_ID, "skillName": brand_id}
        live = table.get_item(Key=key).get("Item")
        log(f"    {brand_id}: {row['displayName']} clients={row['appClientIds']} "
            f"login={row['login']} ({'new row' if live is None else 'existing row'})")
        log(f"      {_describe_devices(row, live)}")
        log(f"      {_describe_warranty(row, live)}")
        if APPLY:
            got = table.update_item(Key=key, ReturnValues="ALL_NEW",
                                    **registry_update(row))["Attributes"]
            effective[brand_id] = got
        else:
            effective[brand_id] = {**key, **effective_row(row, live)}
    return effective


def _update_gateway_audience(ac, gateway_id: str, client_ids: list[str]) -> str:
    gw = ac.get_gateway(gatewayIdentifier=gateway_id)
    jwt = (gw.get("authorizerConfiguration") or {}).get("customJWTAuthorizer")
    if not jwt:
        return "not CUSTOM_JWT, skipped"
    have = list(jwt.get("allowedAudience") or [])
    want = list(dict.fromkeys(have + client_ids))
    if want == have:
        return "already current"
    if not APPLY:
        return f"would add {sorted(set(want) - set(have))}"
    fields = ac.meta.service_model.operation_model("UpdateGateway").input_shape.members
    kwargs = {f: gw[f] for f in fields if f in gw and f != "gatewayIdentifier"}
    kwargs["authorizerConfiguration"] = {"customJWTAuthorizer": {**jwt, "allowedAudience": want}}
    ac.update_gateway(gatewayIdentifier=gateway_id, **kwargs)
    for _ in range(60):
        g = ac.get_gateway(gatewayIdentifier=gateway_id)
        if g.get("status") not in ("UPDATING", "CREATING"):
            break
        time.sleep(3)
    got = g["authorizerConfiguration"]["customJWTAuthorizer"].get("allowedAudience") or []
    if sorted(got) != sorted(want):
        raise RuntimeError(f"gateway {gateway_id}: audience did not stick ({got})")
    return f"audience now {got} ({g.get('status')})"


def step_audiences(out: dict) -> None:
    log("[2] authorizer audiences")
    client_ids = runtime_inbound.client_ids_from_outputs(out)
    state = json.loads((ROOT / "agentcore-state.json").read_text())
    ac = boto3.client("bedrock-agentcore-control", region_name=REGION)
    gateways = [g["gatewayId"] for p in ac.get_paginator("list_gateways").paginate()
                for g in p.get("items", []) if g.get("name", "").startswith("smarthome")]
    for gw_id in gateways:
        log(f"    gateway {gw_id}: {_update_gateway_audience(ac, gw_id, client_ids)}")
    if state.get("websearchGatewayId"):
        ws = boto3.client("bedrock-agentcore-control",
                          region_name=state.get("websearchGatewayRegion", "us-east-1"))
        log(f"    gateway {state['websearchGatewayId']} (web search): "
            f"{_update_gateway_audience(ws, state['websearchGatewayId'], client_ids)}")

    a2a = json.loads((ROOT / "a2a-agent-registry" / "deployed-state.json").read_text())
    agents = [a for a in a2a.get("agents", []) if a.get("runtimeId")]
    # In parallel: a platform-V2 runtime update takes minutes, and nine in a row
    # would hold the AWS-B rollout for most of an hour.
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as pool:
        for line in pool.map(lambda a: _sub_agent_audience(ac, a, client_ids), agents):
            log(line)


def _sub_agent_audience(ac, agent: dict, client_ids: list[str]) -> str:
    rt_id = agent["runtimeId"]
    info = runtime_inbound.wait_ready(ac, rt_id)
    jwt = (info.get("authorizerConfiguration") or {}).get("customJWTAuthorizer") or {}
    have = list(jwt.get("allowedAudience") or [])
    want = list(dict.fromkeys(have + client_ids))
    env = info.get("environmentVariables") or {}
    env_ok = env.get("COGNITO_APP_CLIENT_IDS") == ",".join(want)
    if want == have and env_ok:
        return f"    sub-agent {agent['agent']}: already current"
    if not APPLY:
        return f"    sub-agent {agent['agent']}: would set audience {want}"
    authorizer = {"customJWTAuthorizer": {**jwt, "allowedAudience": want}}
    runtime_inbound.update_runtime(ac, rt_id, authorizer=authorizer, info=info,
                                   env_updates={"COGNITO_APP_CLIENT_IDS": ",".join(want)})
    got = runtime_inbound.wait_ready(ac, rt_id)
    aud = ((got.get("authorizerConfiguration") or {}).get("customJWTAuthorizer") or {}).get(
        "allowedAudience") or []
    if sorted(aud) != sorted(want) or got.get("status") != "READY":
        raise RuntimeError(f"sub-agent {agent['agent']}: audience did not stick ({aud})")
    return f"    sub-agent {agent['agent']}: audience now {aud}"


def step_bindings(table, out: dict) -> None:
    log("[3] user bindings")
    idp = boto3.client("cognito-idp", region_name=REGION)
    pool = out["UserPoolId"]
    staff = set()
    for page in idp.get_paginator("list_groups").paginate(UserPoolId=pool):
        for g in page.get("Groups", []):
            if g["GroupName"].startswith("brand-admin-"):
                for up in idp.get_paginator("list_users_in_group").paginate(
                        UserPoolId=pool, GroupName=g["GroupName"]):
                    staff.update(u["Username"] for u in up.get("Users", []))
    registry = brand_rows(out)
    counts: dict[str, int] = {}
    for page in idp.get_paginator("list_users").paginate(UserPoolId=pool):
        for u in page.get("Users", []):
            attrs = {a["Name"]: a["Value"] for a in u.get("Attributes", [])}
            sub = attrs.get("sub", "")
            if not sub or u["Username"] in staff:
                continue
            provider = brands.federated_provider(attrs)
            brand = (brands.brand_for_provider(registry, provider) if provider
                     else brands.DEFAULT_BRAND)
            if not brand:
                continue
            if APPLY:
                brand = brands.bind(table, sub, brand, "migration")
            counts[brand] = counts.get(brand, 0) + 1
    log(f"    {'bound' if APPLY else 'would bind'}: {counts} (staff skipped: {len(staff)})")


def patch_config_text(body: str, extra: dict) -> str:
    """Set top-level keys of a `window.__CONFIG__ = {...};` file, adding or replacing.

    Each key is written as JSON on its own line, which is what both apps parse.
    """
    start = body.index("{")
    end = body.rindex("}")
    head, inner, tail = body[:start + 1], body[start + 1:end], body[end:]
    lines = [ln for ln in inner.split("\n")]
    kept = []
    skipping = None
    for ln in lines:
        stripped = ln.strip()
        key = stripped.split(":", 1)[0].strip().strip('"') if ":" in stripped else ""
        if skipping is not None:
            # A multi-line value written by an earlier run ends on its own line.
            if stripped.endswith("],") or stripped.endswith("]"):
                skipping = None
            continue
        if key in extra:
            if stripped.endswith("[") or (stripped.count("[") > stripped.count("]")):
                skipping = key
            continue
        kept.append(ln)
    body_lines = [ln for ln in kept if ln.strip()]
    if body_lines and not body_lines[-1].rstrip().endswith(","):
        body_lines[-1] = body_lines[-1].rstrip() + ","
    for key, value in extra.items():
        body_lines.append(f"  {key}: {json.dumps(value)},")
    body_lines[-1] = body_lines[-1].rstrip().rstrip(",")
    return head + "\n" + "\n".join(body_lines) + "\n" + tail


def _patch_config(s3, bucket: str, extra: dict) -> str:
    body = s3.get_object(Bucket=bucket, Key="config.js")["Body"].read().decode()
    new = patch_config_text(body, extra)
    if new == body:
        return "already current"
    if APPLY:
        s3.put_object(Bucket=bucket, Key="config.js", Body=new.encode(),
                      ContentType="application/javascript",
                      # Re-read on every load: a cached copy kept a browser on
                      # the previous brand list after this changed (2026-10-02).
                      CacheControl="no-cache, max-age=0")
    return "updated" if APPLY else "would update"


def published_brand(brand_id: str, row: dict) -> dict:
    """One brand as config.js lists it.

    `deviceIds` is what the device Lambdas will SERVE for this row (catalog ids
    only, catalog order), not the raw attribute, so the simulator renders exactly
    the devices the agent can see and command. Omitted when the row has none, which
    is the whole catalog on both sides.
    """
    entry = {"id": brand_id, "displayName": row["displayName"],
             "clientId": row["appClientIds"][0], "login": row["login"],
             **({"idpName": row["idpName"]} if row.get("idpName") else {}),
             "color": row["color"]}
    if device_catalog.brand_device_ids(row) is not None:
        entry["deviceIds"] = device_catalog.device_ids(row)
    return entry


def step_config(out: dict, rows: dict[str, dict]) -> None:
    """Publish the brand list. `rows` is step_registry's: the rows as they now stand,
    so a device list an admin edited in the console is what gets published."""
    log("[4] app config.js")
    brand_list = [published_brand(k, v) for k, v in rows.items()]
    s3 = boto3.client("s3", region_name=REGION)
    cf = boto3.client("cloudfront")
    for bucket_key, dist_key in (("ChatbotBucketName", "ChatbotDistributionId"),
                                 ("DeviceSimBucketName", "DeviceSimDistributionId")):
        result = _patch_config(s3, out[bucket_key], {"brands": brand_list,
                                                     "cognitoDomain": out["CognitoDomain"]})
        log(f"    {out[bucket_key]}: {result}")
        if result == "updated" and out.get(dist_key):
            cf.create_invalidation(DistributionId=out[dist_key], InvalidationBatch={
                "Paths": {"Quantity": 1, "Items": ["/config.js"]},
                "CallerReference": f"brands-{int(time.time())}"})


def main() -> int:
    out = _outputs()
    if not out.get("BrandAppClientIdAwsB"):
        sys.exit("no BrandAppClientIdAwsB output — deploy the CDK stack first")
    table = boto3.resource("dynamodb", region_name=REGION).Table(
        out.get("SkillsTableName", "smarthome-skills"))
    rows = step_registry(table, out)
    step_audiences(out)
    step_bindings(table, out)
    step_config(out, rows)
    if not APPLY:
        log("report only; re-run with --apply")
    return 0


if __name__ == "__main__":
    sys.exit(main())
