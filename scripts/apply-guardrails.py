#!/usr/bin/env python3
"""Apply the platform's guardrail policies (scripts/guardrail_policies.py).

    ./venv/bin/python scripts/apply-guardrails.py                    # report
    ./venv/bin/python scripts/apply-guardrails.py --apply            # each guardrail's decided mode
    ./venv/bin/python scripts/apply-guardrails.py --apply --mode LOG_ONLY [--only KB_Input_PromptAttack,...]
    ./venv/bin/python scripts/apply-guardrails.py --apply --remove   # delete them all

Each guardrail carries its decided mode (guardrail_policies.Guardrail.mode); `--mode`
overrides it for the selected ones. A NEW guardrail starts LOG_ONLY: its content path
is not validated when the policy is created and fails closed when it is evaluated,
so a wrong path would refuse every call to the tool. LOG_ONLY evaluates and logs
without enforcing; measure, then record the decided mode in guardrail_policies.py.

Three gateways, each with its own policy engine: the tool gateway, the web-search
gateway (us-east-1) and the A2A gateway. They share one execution role, which gets a
SEPARATE inline policy for `bedrock:InvokeGuardrailChecks` (the policy data plane
calls Guardrails with that role's FAS credentials); the CLI owns the role's main
policy and would overwrite an edit there.

Idempotent: a policy whose statement and mode already match is left alone.

`--logs` also turns on each gateway's APPLICATION_LOGS delivery to CloudWatch
(`/aws/vendedlogs/bedrock-agentcore/gateway/APPLICATION_LOGS/<gateway id>`, 30 days),
which is where a LOG_ONLY guardrail's decision and scores are written. None of the
smarthome gateways had it before (2026-10-02), so a LOG_ONLY policy was invisible.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import guardrail_policies as gp  # noqa: E402

REGION = "us-west-2"
ROLE_POLICY = "GuardrailChecks"
A2A_GATEWAY_NAME = "smarthome-a2a-gw"


def _gateways(state: dict) -> dict:
    """gateway key -> (region, gateway id)."""
    out = {"tools": (REGION, state["gatewayId"])}
    if state.get("websearchGatewayId"):
        out["websearch"] = (state.get("websearchGatewayRegion", "us-east-1"),
                            state["websearchGatewayId"])
    ac = boto3.client("bedrock-agentcore-control", region_name=REGION)
    for page in ac.get_paginator("list_gateways").paginate():
        for g in page.get("items", []):
            if g.get("name") == A2A_GATEWAY_NAME:
                out["a2a"] = (REGION, g["gatewayId"])
    return out


def _policies(ac, engine_id: str) -> dict:
    out, token = {}, None
    while True:
        kw = {"policyEngineId": engine_id}
        if token:
            kw["nextToken"] = token
        page = ac.list_policies(**kw)
        for p in page.get("policies", []):
            out[p["name"]] = p["policyId"]
        token = page.get("nextToken")
        if not token:
            return out


def _wait(ac, engine_id: str, policy_id: str) -> dict:
    for _ in range(60):
        p = ac.get_policy(policyEngineId=engine_id, policyId=policy_id)
        if not str(p.get("status", "")).endswith("ING"):
            return p
        time.sleep(3)
    return p


def _a2a_actions(ac, engine_id: str) -> list[str]:
    """The `<card>___POST:/` actions the A2A delegation permit names."""
    ids = _policies(ac, engine_id)
    pid = ids.get("A2ADelegationPermit")
    if not pid:
        return []
    st = ac.get_policy(policyEngineId=engine_id, policyId=pid)["definition"]
    text = (st.get("cedar") or st.get("policy") or {}).get("statement", "")
    return sorted(set(re.findall(r'Action::"([^"]+___POST:/)"', text)))


def _ensure_logs(region: str, gateway_id: str, gateway_arn: str, apply: bool) -> str:
    logs = boto3.client("logs", region_name=region)
    group = f"/aws/vendedlogs/bedrock-agentcore/gateway/APPLICATION_LOGS/{gateway_id}"
    source = f"{gateway_id}-logs"
    have = {d.get("deliverySourceName") for page in
            logs.get_paginator("describe_deliveries").paginate() for d in page.get("deliveries", [])}
    if source in have:
        return f"already delivering to {group}"
    if not apply:
        return f"would deliver to {group}"
    try:
        logs.create_log_group(logGroupName=group)
    except logs.exceptions.ResourceAlreadyExistsException:
        pass
    logs.put_retention_policy(logGroupName=group, retentionInDays=30)
    group_arn = logs.describe_log_groups(logGroupNamePrefix=group)["logGroups"][0]["arn"].rstrip(":*")
    logs.put_delivery_source(name=source, resourceArn=gateway_arn, logType="APPLICATION_LOGS")
    dest = logs.put_delivery_destination(
        name=f"{gateway_id}-logs-dest",
        deliveryDestinationConfiguration={"destinationResourceArn": group_arn},
    )["deliveryDestination"]["arn"]
    logs.create_delivery(deliverySourceName=source, deliveryDestinationArn=dest)
    return f"delivering to {group}"


def _grant_role(role_name: str, apply: bool) -> str:
    iam = boto3.client("iam")
    doc = {"Version": "2012-10-17", "Statement": [{
        "Sid": "PolicyGuardrailChecks", "Effect": "Allow",
        "Action": "bedrock:InvokeGuardrailChecks", "Resource": "*"}]}
    try:
        have = iam.get_role_policy(RoleName=role_name, PolicyName=ROLE_POLICY)["PolicyDocument"]
        if have == doc:
            return "already granted"
    except iam.exceptions.NoSuchEntityException:
        pass
    if apply:
        iam.put_role_policy(RoleName=role_name, PolicyName=ROLE_POLICY,
                            PolicyDocument=json.dumps(doc))
        return "granted"
    return "would grant"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--mode", choices=("LOG_ONLY", "ACTIVE"), default=None,
                    help="override each guardrail's decided mode")
    ap.add_argument("--only", default="", help="comma-separated guardrail names")
    ap.add_argument("--remove", action="store_true")
    ap.add_argument("--logs", action="store_true",
                    help="also turn on each gateway's APPLICATION_LOGS delivery")
    args = ap.parse_args()
    only = {x.strip() for x in args.only.split(",") if x.strip()}

    state = json.loads((ROOT / "agentcore-state.json").read_text())
    gws = _gateways(state)
    info = {}
    for key, (region, gw_id) in gws.items():
        ac = boto3.client("bedrock-agentcore-control", region_name=region)
        g = ac.get_gateway(gatewayIdentifier=gw_id)
        engine = (g.get("policyEngineConfiguration") or {}).get("arn", "").split("/")[-1]
        info[key] = {"ac": ac, "arn": g["gatewayArn"], "engine": engine,
                     "role": g.get("roleArn", "").split("/")[-1]}
        print(f"  gateway {key}: {gw_id} ({region}) engine={engine or '-'} role={info[key]['role']}")
        if args.logs:
            print(f"    logs: {_ensure_logs(region, gw_id, g['gatewayArn'], args.apply)}")

    a2a_actions = _a2a_actions(info["a2a"]["ac"], info["a2a"]["engine"]) if "a2a" in info else []
    rails = [g for g in gp.default_guardrails(a2a_actions)
             if g.gateway in info and (not only or g.name in only)]

    for role in sorted({v["role"] for v in info.values() if v["role"]}):
        print(f"  role {role}: {_grant_role(role, args.apply and not args.remove)}")

    failed = []
    for g in rails:
        gw = info[g.gateway]
        if not gw["engine"]:
            print(f"  {g.policy_name}: gateway {g.gateway} has no policy engine, skipped")
            continue
        ac, engine = gw["ac"], gw["engine"]
        existing = _policies(ac, engine)
        pid = existing.get(g.policy_name)
        if args.remove:
            if pid:
                print(f"  {g.policy_name}: {'deleting' if args.apply else 'would delete'}")
                if args.apply:
                    ac.delete_policy(policyEngineId=engine, policyId=pid)
            continue
        st = gp.statement(g, gw["arn"])
        mode = args.mode or g.mode
        if pid:
            cur = ac.get_policy(policyEngineId=engine, policyId=pid)
            same = ((cur["definition"].get("policy") or {}).get("statement") == st
                    and cur.get("enforcementMode") == mode)
            if same:
                print(f"  {g.policy_name}: current ({cur.get('status')}, {mode})")
                continue
        verb = "update" if pid else "create"
        if not args.apply:
            print(f"  {g.policy_name}: would {verb} ({mode})")
            continue
        if pid:
            _wait(ac, engine, pid)
            ac.update_policy(policyEngineId=engine, policyId=pid,
                             definition={"policy": {"statement": st}},
                             # UpdatePolicy wraps the description; CreatePolicy does not.
                             description={"optionalValue": g.description},
                             validationMode="IGNORE_ALL_FINDINGS",
                             enforcementMode=mode)
        else:
            pid = ac.create_policy(policyEngineId=engine, name=g.policy_name,
                                   definition={"policy": {"statement": st}},
                                   description=g.description,
                                   validationMode="IGNORE_ALL_FINDINGS",
                                   enforcementMode=mode)["policyId"]
        got = _wait(ac, engine, pid)
        status = got.get("status")
        print(f"  {g.policy_name}: {verb}d -> {status} ({got.get('enforcementMode')})")
        if status != "ACTIVE":
            failed.append((g.policy_name, status, got.get("statusReasons")))
    if failed:
        for name, status, why in failed:
            print(f"  FAILED {name}: {status} {why}")
        return 1
    if not args.apply:
        print("report only; re-run with --apply")
    return 0


if __name__ == "__main__":
    sys.exit(main())
