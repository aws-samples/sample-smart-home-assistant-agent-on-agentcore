#!/usr/bin/env python3
"""Move per-user rows in `smarthome-skills` from an EMAIL key to the user's Cognito SUB.

    ./venv/bin/python scripts/migrate-user-keys-to-sub.py              # report only
    ./venv/bin/python scripts/migrate-user-keys-to-sub.py --verbose    # + every row
    ./venv/bin/python scripts/migrate-user-keys-to-sub.py --apply

Why
---
Several brands share one Cognito user pool, and a brand that federates its own IdP
can produce a user with the SAME email as another brand's user. Per-user rows keyed
by email would let those two people share skills, settings, prompts and sub-agent
grants. Every reader and writer now keys them by `sub` (immutable, unique in the
pool); this script moves the rows written before that change.

What it moves
-------------
    kind              source key                          target key
    skill             (<email>, <skill-name>)             (<sub>, <skill-name>)
    settings          (<email>, __settings__)             (<sub>, __settings__)
    skill_policy      (<email>, __skill_policy__)         (<sub>, __skill_policy__)
    a2a_permissions   (<email>, __a2a_permissions__)      (<sub>, __a2a_permissions__)
    prompt            (<email>, __prompt_<type>__)        (<sub>, __prompt_<type>__)
    optimization      (<email>, __opt_<kind>_<id>__)      (<sub>, __opt_<kind>_<id>__)
    tenant_env        (__global__, __tenant_env_<email>__) (__global__, __tenant_env_<sub>__)

Anything else found under an email key (e.g. a stray `__permissions__`, which Cedar
never matched because its `principal.id` is the sub) is REPORTED and left alone:
copying it would change effective access rather than preserve it.

Rules
-----
- The email resolves through Cognito `ListUsers` `email = "..."` on the platform pool
  (cdk-outputs.json `UserPoolId`). Exactly one user: their sub. None: reported as
  unresolved. Several (possible across brands): reported as ambiguous and NOT moved —
  the row cannot be attributed to either person, so an admin decides.
- Never overwrites. A target that already holds the same content only gets the
  source marked; a target with different content is a CONFLICT, reported and left.
- The source row is kept and marked `migratedTo=<sub>` (+ `migratedAt`); the copy
  carries `migratedFrom=<email>`. Deleting the originals is a later decision.
- Idempotent: a marked source is skipped, and a copy whose source mark failed is
  recognised next run as "target already holds it".

Order with the deploy
---------------------
Run `--apply` BEFORE deploying the sub-keyed code (the old code keeps reading the
email rows, untouched), deploy, then run again: any email row the old code rewrote
in between comes back as a conflict instead of being silently lost. Running it only
after the deploy leaves a window where per-user A2A narrowings are invisible to the
pre-token trigger — users would get the GLOBAL grants, i.e. more access.
"""

from __future__ import annotations

import argparse
import collections
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

GLOBAL_SCOPE = "__global__"
TENANT_ENV_PREFIX = "__tenant_env_"
MOVED_KINDS = ("skill", "settings", "skill_policy", "a2a_permissions", "prompt",
               "optimization", "tenant_env")
# Written by this script; never part of the content compared between rows.
BOOKKEEPING = ("userId", "skillName", "migratedTo", "migratedAt", "migratedFrom")


# ---------------------------------------------------------------------------
# Planning — pure, so it is tested without AWS
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Action:
    kind: str
    action: str                 # copy | mark | skip | conflict | unresolved | ambiguous | ignore
    source: tuple[str, str]
    email: str
    target: tuple[str, str] | None = None
    sub: str = ""
    detail: str = ""


@dataclass
class Plan:
    actions: list[Action] = field(default_factory=list)

    def by(self, action: str) -> list[Action]:
        return [a for a in self.actions if a.action == action]

    def counts(self) -> dict[str, collections.Counter]:
        out: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
        for a in self.actions:
            out[a.kind][a.action] += 1
        return out


def _tenant_env_id(sort_key: str) -> str:
    if sort_key.startswith(TENANT_ENV_PREFIX) and sort_key.endswith("__"):
        return sort_key[len(TENANT_ENV_PREFIX):-2]
    return ""


def kind_of(row: dict) -> str | None:
    """The row's kind, "other" for an email-keyed row this does not move, or None
    for a row that is not email-keyed at all (left out of the plan entirely)."""
    user_id, sk = str(row.get("userId", "")), str(row.get("skillName", ""))
    if user_id == GLOBAL_SCOPE:
        return "tenant_env" if "@" in _tenant_env_id(sk) else None
    if "@" not in user_id:
        return None
    if not sk.startswith("__"):
        return "skill"
    if sk == "__settings__":
        return "settings"
    if sk == "__skill_policy__":
        return "skill_policy"
    if sk == "__a2a_permissions__":
        return "a2a_permissions"
    if sk.startswith("__prompt_") and sk.endswith("__"):
        return "prompt"
    if sk.startswith("__opt_") and sk.endswith("__"):
        return "optimization"
    return "other"


def email_of(row: dict, kind: str) -> str:
    if kind == "tenant_env":
        return _tenant_env_id(str(row["skillName"]))
    return str(row["userId"])


def target_of(row: dict, kind: str, sub: str) -> tuple[str, str]:
    if kind == "tenant_env":
        return (GLOBAL_SCOPE, f"{TENANT_ENV_PREFIX}{sub}__")
    return (sub, str(row["skillName"]))


def content(item: dict) -> dict:
    return {k: v for k, v in item.items() if k not in BOOKKEEPING}


def plan(rows: list[dict], subs_by_email: dict[str, list[str]]) -> Plan:
    """What to do with every email-keyed row, given each email's Cognito subs.

    `rows` is the WHOLE table, because whether a target already exists — and with
    what — is part of the decision.
    """
    by_key = {(str(r["userId"]), str(r["skillName"])): r for r in rows}
    claimed: dict[tuple[str, str], tuple[str, str]] = {}
    out = Plan()
    for key in sorted(by_key):
        row = by_key[key]
        kind = kind_of(row)
        if kind is None:
            continue
        email = email_of(row, kind)
        if kind == "other":
            out.actions.append(Action(kind, "ignore", key, email,
                                      detail="not a per-user kind this migration moves"))
            continue
        if row.get("migratedTo"):
            out.actions.append(Action(kind, "skip", key, email, sub=str(row["migratedTo"]),
                                      detail="already migrated"))
            continue
        subs = sorted(set(subs_by_email.get(email) or []))
        if not subs:
            out.actions.append(Action(kind, "unresolved", key, email,
                                      detail="no Cognito user has this email"))
            continue
        if len(subs) > 1:
            out.actions.append(Action(kind, "ambiguous", key, email,
                                      detail="users sharing this email: " + ", ".join(subs)))
            continue
        sub = subs[0]
        target = target_of(row, kind, sub)
        existing = by_key.get(target)
        if target in claimed:
            out.actions.append(Action(kind, "conflict", key, email, target, sub,
                                      detail=f"another source ({claimed[target]}) maps here too"))
        elif existing is None:
            claimed[target] = key
            out.actions.append(Action(kind, "copy", key, email, target, sub))
        elif content(existing) == content(row):
            claimed[target] = key
            out.actions.append(Action(kind, "mark", key, email, target, sub,
                                      detail="target already holds this content"))
        else:
            out.actions.append(Action(kind, "conflict", key, email, target, sub,
                                      detail="target exists with different content"))
    return out


def copy_item(row: dict, action: Action) -> dict:
    """The row as it is written under its sub."""
    item = content(row)
    item["userId"], item["skillName"] = action.target
    item["migratedFrom"] = action.email
    return item


# ---------------------------------------------------------------------------
# AWS
# ---------------------------------------------------------------------------

def _deployment(region: str | None) -> dict:
    outputs = json.loads((REPO / "cdk-outputs.json").read_text())
    stack = next(iter(outputs.values()))
    pool_id = stack["UserPoolId"]
    return {
        "poolId": pool_id,
        "table": stack.get("SkillsTableName") or "smarthome-skills",
        # A pool id is `<region>_<id>`.
        "region": region or pool_id.split("_", 1)[0],
    }


def scan_all(table) -> list[dict]:
    rows, kwargs = [], {"ConsistentRead": True}
    while True:
        resp = table.scan(**kwargs)
        rows.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            return rows
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def subs_for_email(cognito, pool_id: str, email: str) -> list[str]:
    """Every sub whose user has exactly this email (ListUsers, paginated)."""
    if '"' in email or "\\" in email:
        return []
    subs, kwargs = [], {"UserPoolId": pool_id, "Filter": f'email = "{email}"', "Limit": 60}
    while True:
        resp = cognito.list_users(**kwargs)
        for user in resp.get("Users", []):
            sub = next((a["Value"] for a in user.get("Attributes", [])
                        if a["Name"] == "sub"), "")
            if sub:
                subs.append(sub)
        token = resp.get("PaginationToken")
        if not token:
            return subs
        kwargs["PaginationToken"] = token


def apply(table, rows: list[dict], the_plan: Plan, now: str) -> collections.Counter:
    """Execute the copy/mark actions. Conditional writes only: never overwrites."""
    by_key = {(str(r["userId"]), str(r["skillName"])): r for r in rows}
    done: collections.Counter = collections.Counter()
    for a in the_plan.actions:
        if a.action not in ("copy", "mark"):
            continue
        if a.action == "copy":
            try:
                table.put_item(Item=copy_item(by_key[a.source], a),
                               ConditionExpression="attribute_not_exists(userId)")
            except Exception as exc:  # noqa: BLE001
                if "ConditionalCheckFailed" in type(exc).__name__ or \
                        "ConditionalCheckFailed" in str(exc):
                    print(f"  CONFLICT (written meanwhile) {a.target} <- {a.source}")
                    done["conflict"] += 1
                    continue
                raise
            done["copied"] += 1
        try:
            table.update_item(
                Key={"userId": a.source[0], "skillName": a.source[1]},
                UpdateExpression="SET migratedTo = :s, migratedAt = :t",
                ConditionExpression="attribute_exists(userId) AND attribute_not_exists(migratedTo)",
                ExpressionAttributeValues={":s": a.sub, ":t": now})
            done["marked"] += 1
        except Exception as exc:  # noqa: BLE001
            if "ConditionalCheckFailed" in type(exc).__name__ or \
                    "ConditionalCheckFailed" in str(exc):
                done["already-marked"] += 1
                continue
            raise
    return done


def report(the_plan: Plan, verbose: bool) -> None:
    counts = the_plan.counts()
    actions = ("copy", "mark", "skip", "conflict", "unresolved", "ambiguous", "ignore")
    print(f"\n  {'kind':16s} " + " ".join(f"{a:>10s}" for a in actions))
    for kind in list(MOVED_KINDS) + ["other"]:
        if kind in counts:
            print(f"  {kind:16s} " + " ".join(f"{counts[kind][a]:>10d}" for a in actions))
    if not counts:
        print("  (no email-keyed rows)")

    def _emails(action: str) -> dict[str, str]:
        return {a.email: a.detail for a in the_plan.by(action)}

    for action, title in (("unresolved", "Unresolved emails"),
                          ("ambiguous", "Ambiguous emails (NOT moved — an admin decides)")):
        emails = _emails(action)
        if emails:
            print(f"\n  {title}: {len(emails)}")
            for email, detail in sorted(emails.items()):
                print(f"    {email}  {detail}")
    if the_plan.by("conflict"):
        print(f"\n  Conflicts (left alone): {len(the_plan.by('conflict'))}")
        for a in the_plan.by("conflict"):
            print(f"    {a.source} -> {a.target}: {a.detail}")
    if the_plan.by("ignore"):
        print(f"\n  Email-keyed rows of kinds this does not move: {len(the_plan.by('ignore'))}")
        for a in the_plan.by("ignore"):
            print(f"    {a.source}")
    if verbose:
        for a in the_plan.by("copy") + the_plan.by("mark"):
            print(f"    {a.action:5s} {a.source} -> {a.target}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true",
                        help="write the copies and mark the sources (default: report only)")
    parser.add_argument("--verbose", action="store_true", help="list every copy")
    parser.add_argument("--region", help="override the region derived from the pool id")
    args = parser.parse_args(argv)

    import boto3

    dep = _deployment(args.region)
    print(f"  table {dep['table']}  pool {dep['poolId']}  region {dep['region']}  "
          f"mode {'APPLY' if args.apply else 'report only'}")
    table = boto3.resource("dynamodb", region_name=dep["region"]).Table(dep["table"])
    cognito = boto3.client("cognito-idp", region_name=dep["region"])

    rows = scan_all(table)
    emails = sorted({email_of(r, k) for r in rows
                     if (k := kind_of(r)) in MOVED_KINDS and not r.get("migratedTo")})
    subs_by_email = {e: subs_for_email(cognito, dep["poolId"], e) for e in emails}
    the_plan = plan(rows, subs_by_email)
    print(f"  scanned {len(rows)} row(s); {len(emails)} email(s) to resolve")
    report(the_plan, args.verbose)

    if not args.apply:
        pending = len(the_plan.by("copy")) + len(the_plan.by("mark"))
        print(f"\n  report only — {pending} row(s) would be moved. Re-run with --apply.")
        return 0
    done = apply(table, rows, the_plan, datetime.now(timezone.utc).isoformat())
    print(f"\n  applied: {dict(done)}")
    # Non-zero while anything still needs a human: a conflict or an ambiguous email.
    needs_attention = (done.get("conflict") or the_plan.by("conflict")
                       or the_plan.by("ambiguous"))
    return 1 if needs_attention else 0


if __name__ == "__main__":
    sys.exit(main())
