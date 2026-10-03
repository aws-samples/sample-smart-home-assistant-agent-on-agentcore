#!/usr/bin/env python3
"""Wire the Amazon Connect contact center into the platform. Idempotent; report by default.

    ./venv/bin/python scripts/setup-contact-center.py                        # report
    ./venv/bin/python scripts/setup-contact-center.py --apply
    ./venv/bin/python scripts/setup-contact-center.py --apply --test-agents

Reads SmartHomeContactCenterStack's outputs from cdk-outputs.json (written by
`cdk deploy --all --outputs-file`, i.e. scripts/04-cdk-deploy.sh) and writes:

  1. config   the row ("__support__", "__connect__") in smarthome-skills:
                instanceId, instanceArn, chatFlowId, region, ccpUrl
              The admin API's hand-off route reads it to call StartChatContact;
              it is a table row and not a Lambda environment variable because the
              admin Lambda's environment is reset whenever CDK's declaration of it
              changes. Only these five fields are SET; anything else on the row is
              left alone.
  2. brands   `supportQueueArn` on each brand registry row ("__brand__", <id>),
              that field only. A brand the stack has a queue for but the registry
              has no row for is reported and skipped, never created: a bare row
              would register a brand. A registry brand with no queue in the stack
              is reported (add it to SUPPORT_BRANDS in cdk/lib/contact-center-stack.ts).
  3. agents   with --test-agents: one Connect user per brand, `agent-<brandId>`,
              with the instance's default "Agent" security profile and that brand's
              routing profile. Each password is generated here and written ONLY to
              .e2e/users.json under `connect:agent-<brandId>` (throwaway E2E
              credentials, in the repo but git-ignored, mode 0600; not /tmp, which
              a reboot wipes, and with it every stored password); it is never
              printed. Connect has no
              API that sets an existing user's password, so a user that exists
              without a stored password is deleted and created again.

Report mode makes read-only calls only (DescribeInstance, GetItem/Query, and with
--test-agents ListSecurityProfiles/ListUsers/DescribeUser).
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import string
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CDK_OUTPUTS = ROOT / "cdk-outputs.json"
MAIN_STACK = "SmartHomeAssistantStack"
CC_STACK = "SmartHomeContactCenterStack"

CONFIG_KEY = {"userId": "__support__", "skillName": "__connect__"}
CONFIG_FIELDS = ("instanceId", "instanceArn", "chatFlowId", "region", "ccpUrl")
BRAND_REGISTRY_USER_ID = "__brand__"  # shared/brands.py REGISTRY_USER_ID
QUEUE_FIELD = "supportQueueArn"

CREDENTIALS_PATH = ROOT / ".e2e" / "users.json"
AGENT_SECURITY_PROFILE = "Agent"

# CreateUser's Password constraint, from the Connect service model.
PASSWORD_PATTERN = r"^(?=.*[a-z])(?=.*[A-Z])(?=.*\d)[a-zA-Z\d\S]{8,64}$"


def log(msg: str) -> None:
    print(msg, flush=True)


# ---------------------------------------------------------------------------
# Pure planning (unit-tested in scripts/tests/test_setup_contact_center.py)
# ---------------------------------------------------------------------------

def stack_outputs(outputs: dict) -> tuple[dict, dict]:
    """(main stack outputs, contact-center stack outputs) from cdk-outputs.json.

    By stack NAME: the file holds one key per stack, and which is first depends
    on deploy order.
    """
    if CC_STACK not in outputs:
        raise ValueError(
            f"{CC_STACK} is not in cdk-outputs.json; deploy it with "
            f"scripts/04-cdk-deploy.sh (cdk deploy --all --outputs-file ...)")
    return outputs.get(MAIN_STACK) or {}, outputs[CC_STACK]


def region_from_arn(arn: str) -> str:
    parts = (arn or "").split(":")
    if len(parts) < 6 or parts[0] != "arn" or not parts[3]:
        raise ValueError(f"not an ARN with a region: {arn!r}")
    return parts[3]


def id_from_arn(arn: str) -> str:
    """The trailing id of a Connect ARN (`.../routing-profile/<id>` -> `<id>`)."""
    tail = (arn or "").rsplit("/", 1)[-1]
    if not tail or tail == arn:
        raise ValueError(f"not a Connect resource ARN: {arn!r}")
    return tail


def contact_center_config(cc: dict) -> dict:
    """The contact-center stack's outputs, checked and parsed.

    Returns {instanceId, instanceArn, chatFlowId, region, brands}, where brands is
    {brandId: {queueArn, routingProfileArn}}.
    """
    missing = [k for k in ("ConnectInstanceId", "ConnectInstanceArn", "ChatFlowId",
                           "BrandSupport") if not cc.get(k)]
    if missing:
        raise ValueError(f"{CC_STACK} outputs lack {missing}; redeploy the stack")
    instance_id, instance_arn = cc["ConnectInstanceId"], cc["ConnectInstanceArn"]
    if not instance_arn.endswith(f":instance/{instance_id}"):
        raise ValueError(f"instance id {instance_id} does not match {instance_arn}")
    region = region_from_arn(instance_arn)
    if cc.get("ConnectRegion") and cc["ConnectRegion"] != region:
        raise ValueError(f"ConnectRegion {cc['ConnectRegion']} != instance region {region}")
    brands = json.loads(cc["BrandSupport"])
    for brand_id, entry in brands.items():
        for field in ("queueArn", "routingProfileArn"):
            arn = (entry or {}).get(field, "")
            if not arn.startswith(instance_arn + "/"):
                raise ValueError(f"{brand_id}.{field} {arn!r} is not in instance {instance_arn}")
    return {"instanceId": instance_id, "instanceArn": instance_arn,
            "chatFlowId": cc["ChatFlowId"], "region": region, "brands": brands}


def ccp_url(instance_access_url: str) -> str:
    """DescribeInstance's InstanceAccessUrl -> the agent's Contact Control Panel."""
    if not (instance_access_url or "").startswith("https://"):
        raise ValueError(f"unexpected InstanceAccessUrl {instance_access_url!r}")
    return instance_access_url.rstrip("/") + "/ccp-v2/"


def connect_config_row(cfg: dict, ccp: str) -> dict:
    """The fields of ("__support__", "__connect__"), exactly CONFIG_FIELDS."""
    row = {"instanceId": cfg["instanceId"], "instanceArn": cfg["instanceArn"],
           "chatFlowId": cfg["chatFlowId"], "region": cfg["region"], "ccpUrl": ccp}
    assert tuple(row) == CONFIG_FIELDS
    return row


def set_fields_update(fields: dict) -> dict:
    """UpdateItem arguments (all but Key) that SET exactly `fields`."""
    names, values, sets = {}, {}, []
    for i, (name, value) in enumerate(fields.items()):
        names[f"#f{i}"] = name
        values[f":v{i}"] = value
        sets.append(f"#f{i} = :v{i}")
    return {"UpdateExpression": "SET " + ", ".join(sets),
            "ExpressionAttributeNames": names, "ExpressionAttributeValues": values}


def field_changes(planned: dict, live: dict | None) -> dict:
    """{field: (live value, planned value)} for every planned field that differs."""
    live = live or {}
    return {k: (live.get(k), v) for k, v in planned.items() if live.get(k) != v}


def brand_queue_update(queue_arn: str) -> dict:
    """UpdateItem arguments that set only `supportQueueArn`, and only on a row that
    already exists (a brand row is the registry; this script must not mint one)."""
    return {"UpdateExpression": "SET #q = :q",
            "ConditionExpression": "attribute_exists(userId)",
            "ExpressionAttributeNames": {"#q": QUEUE_FIELD},
            "ExpressionAttributeValues": {":q": queue_arn}}


def brand_queue_plan(brand_support: dict, registry_rows: dict) -> list[dict]:
    """What step 2 does per brand.

    `registry_rows` is {brandId: live registry row}. Actions:
      set               the row exists and its supportQueueArn differs
      unchanged         already the stack's queue
      no-registry-row   the stack has a queue but the registry has no such brand
      no-queue          the registry has a brand the stack has no queue for
    """
    plan = []
    for brand_id in sorted(brand_support):
        want = brand_support[brand_id]["queueArn"]
        row = registry_rows.get(brand_id)
        if row is None:
            plan.append({"brand": brand_id, "action": "no-registry-row", "to": want})
        elif row.get(QUEUE_FIELD) == want:
            plan.append({"brand": brand_id, "action": "unchanged", "to": want})
        else:
            plan.append({"brand": brand_id, "action": "set",
                         "from": row.get(QUEUE_FIELD), "to": want})
    for brand_id in sorted(set(registry_rows) - set(brand_support)):
        plan.append({"brand": brand_id, "action": "no-queue",
                     "from": registry_rows[brand_id].get(QUEUE_FIELD)})
    return plan


def agent_username(brand_id: str) -> str:
    return f"agent-{brand_id}"


def credential_key(username: str) -> str:
    return f"connect:{username}"


def plan_test_agent(user: dict | None, has_password: bool,
                    routing_profile_id: str, security_profile_id: str) -> list[str]:
    """Actions that bring one test agent to the wanted state, in order.

    `user` is DescribeUser's `User` (or None). [] means nothing to do.
      create                  no such user
      recreate                the user exists but no password is on file for it;
                              Connect cannot set an existing user's password
      set-routing-profile     wrong routing profile
      set-security-profiles   not exactly the Agent security profile
    """
    if user is None:
        return ["create"]
    if not has_password:
        return ["recreate"]
    actions = []
    if user.get("RoutingProfileId") != routing_profile_id:
        actions.append("set-routing-profile")
    if list(user.get("SecurityProfileIds") or []) != [security_profile_id]:
        actions.append("set-security-profiles")
    return actions


def generate_password(length: int = 24) -> str:
    """A throwaway password meeting CreateUser's constraint (PASSWORD_PATTERN)."""
    alphabet = string.ascii_letters + string.digits
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(length))
        if (any(c.islower() for c in pw) and any(c.isupper() for c in pw)
                and any(c.isdigit() for c in pw)):
            return pw


def read_credentials(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def write_credentials(path: Path, updates: dict) -> None:
    """Merge `updates` into the credentials file: re-read, atomic replace, mode 0600.

    Re-read immediately before writing so a key another E2E script added since
    this one started is kept.
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    merged = {**read_credentials(path), **updates}
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".users.", suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(merged, f, indent=2, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


# ---------------------------------------------------------------------------
# AWS steps
# ---------------------------------------------------------------------------

def _registry_rows(table) -> dict:
    from boto3.dynamodb.conditions import Key
    rows, kwargs = {}, {"KeyConditionExpression": Key("userId").eq(BRAND_REGISTRY_USER_ID)}
    while True:
        resp = table.query(**kwargs)
        for item in resp.get("Items", []):
            if item.get("skillName"):
                rows[item["skillName"]] = item
        if "LastEvaluatedKey" not in resp:
            return rows
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def step_config(table, row: dict, apply: bool) -> None:
    log('[1] Connect config ("__support__", "__connect__")')
    live = table.get_item(Key=CONFIG_KEY).get("Item")
    changes = field_changes(row, live)
    for field in CONFIG_FIELDS:
        mark = "~" if field in changes else "="
        log(f"    {mark} {field}: {row[field]}")
    if not changes:
        log("    already current")
        return
    if not apply:
        log(f"    would set {sorted(changes)} ({'new row' if live is None else 'existing row'})")
        return
    got = table.update_item(Key=CONFIG_KEY, ReturnValues="ALL_NEW",
                            **set_fields_update(row))["Attributes"]
    bad = field_changes(row, got)
    if bad:
        raise RuntimeError(f"config row did not take {sorted(bad)}")
    log(f"    set {sorted(changes)}")


def step_brands(table, brand_support: dict, apply: bool) -> None:
    log(f"[2] brand registry {QUEUE_FIELD}")
    for item in brand_queue_plan(brand_support, _registry_rows(table)):
        brand, action = item["brand"], item["action"]
        if action == "unchanged":
            log(f"    {brand}: already {item['to']}")
        elif action == "no-registry-row":
            log(f"    {brand}: WARNING no registry row; run scripts/setup-brands.py --apply "
                f"first, then this script (queue {item['to']})")
        elif action == "no-queue":
            log(f"    {brand}: WARNING registry brand with no queue in {CC_STACK} "
                f"(add it to SUPPORT_BRANDS); {QUEUE_FIELD} left as {item.get('from')!r}")
        elif not apply:
            log(f"    {brand}: would set {item.get('from')!r} -> {item['to']}")
        else:
            key = {"userId": BRAND_REGISTRY_USER_ID, "skillName": brand}
            got = table.update_item(Key=key, ReturnValues="ALL_NEW",
                                    **brand_queue_update(item["to"]))["Attributes"]
            if got.get(QUEUE_FIELD) != item["to"]:
                raise RuntimeError(f"{brand}: {QUEUE_FIELD} did not take")
            log(f"    {brand}: set {item['to']}")


def _security_profile_id(connect, instance_id: str, name: str) -> str:
    for page in connect.get_paginator("list_security_profiles").paginate(InstanceId=instance_id):
        for sp in page.get("SecurityProfileSummaryList", []):
            if sp.get("Name") == name:
                return sp["Id"]
    raise RuntimeError(f'instance {instance_id} has no "{name}" security profile')


def _find_user(connect, instance_id: str, username: str) -> dict | None:
    for page in connect.get_paginator("list_users").paginate(InstanceId=instance_id):
        for u in page.get("UserSummaryList", []):
            if (u.get("Username") or "").lower() == username.lower():
                return connect.describe_user(InstanceId=instance_id, UserId=u["Id"])["User"]
    return None


def _create_agent(connect, instance_id: str, brand_id: str, username: str,
                  routing_profile_id: str, security_profile_id: str) -> None:
    password = generate_password()
    # Stored BEFORE the user exists: a crash after CreateUser would otherwise leave
    # a user whose password nobody has. An unused stored password is harmless.
    write_credentials(CREDENTIALS_PATH, {credential_key(username): password})
    connect.create_user(
        InstanceId=instance_id, Username=username, Password=password,
        IdentityInfo={"FirstName": f"{brand_id.upper()} Support", "LastName": "Test Agent"},
        PhoneConfig={"PhoneType": "SOFT_PHONE"},
        SecurityProfileIds=[security_profile_id], RoutingProfileId=routing_profile_id,
        Tags={"purpose": "e2e-test-agent", "brand": brand_id},
    )


def step_agents(connect, cfg: dict, apply: bool) -> None:
    log(f"[3] test agents (passwords only in {CREDENTIALS_PATH})")
    instance_id = cfg["instanceId"]
    security_profile_id = _security_profile_id(connect, instance_id, AGENT_SECURITY_PROFILE)
    for brand_id in sorted(cfg["brands"]):
        username = agent_username(brand_id)
        routing_profile_id = id_from_arn(cfg["brands"][brand_id]["routingProfileArn"])
        user = _find_user(connect, instance_id, username)
        has_password = credential_key(username) in read_credentials(CREDENTIALS_PATH)
        actions = plan_test_agent(user, has_password, routing_profile_id, security_profile_id)
        if not actions:
            log(f"    {username}: current (routing profile {routing_profile_id})")
            continue
        if not apply:
            log(f"    {username}: would {', '.join(actions)}")
            continue
        if "recreate" in actions:
            log(f"    {username}: no stored password; deleting and recreating")
            connect.delete_user(InstanceId=instance_id, UserId=user["Id"])
        if actions[0] in ("create", "recreate"):
            _create_agent(connect, instance_id, brand_id, username,
                          routing_profile_id, security_profile_id)
            log(f"    {username}: created; password stored under "
                f"{credential_key(username)} in {CREDENTIALS_PATH}")
            continue
        if "set-routing-profile" in actions:
            connect.update_user_routing_profile(
                InstanceId=instance_id, UserId=user["Id"], RoutingProfileId=routing_profile_id)
        if "set-security-profiles" in actions:
            connect.update_user_security_profiles(
                InstanceId=instance_id, UserId=user["Id"], SecurityProfileIds=[security_profile_id])
        log(f"    {username}: {', '.join(actions)}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true", help="write (default: report only)")
    ap.add_argument("--test-agents", action="store_true",
                    help=f"also ensure one E2E Connect agent per brand ({CREDENTIALS_PATH})")
    args = ap.parse_args(argv)

    import boto3

    try:
        main_out, cc_out = stack_outputs(json.loads(CDK_OUTPUTS.read_text()))
        cfg = contact_center_config(cc_out)
    except (OSError, ValueError) as e:
        log(f"ERROR: {e}")
        return 1
    log(f"{'APPLY' if args.apply else 'REPORT (use --apply to write)'}: "
        f"instance {cfg['instanceId']} in {cfg['region']}")

    connect = boto3.client("connect", region_name=cfg["region"])
    instance = connect.describe_instance(InstanceId=cfg["instanceId"])["Instance"]
    if instance.get("InstanceStatus") != "ACTIVE":
        log(f"ERROR: instance is {instance.get('InstanceStatus')}, not ACTIVE")
        return 1
    table = boto3.resource("dynamodb", region_name=cfg["region"]).Table(
        main_out.get("SkillsTableName") or "smarthome-skills")

    step_config(table, connect_config_row(cfg, ccp_url(instance["InstanceAccessUrl"])), args.apply)
    step_brands(table, cfg["brands"], args.apply)
    if args.test_agents:
        step_agents(connect, cfg, args.apply)
    return 0


if __name__ == "__main__":
    sys.exit(main())
