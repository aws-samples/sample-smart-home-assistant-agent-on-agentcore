#!/usr/bin/env python3
"""Move each pre-brand user's long-term Memory to their brand-scoped actor.

The Memory actor used to be the user's email, and is now `{brand}_{sub}`
(shared/memory_actor.py). Two brands can hold the same email — an AWS-B user
federated from AWS-B's own IdP was shown the chat history of the AWS-A user with
that email — so the email actor cannot stay.

What moves: the long-term records (facts, preferences, the session summary and
episodes) of users bound by the brand migration (`__brand__` binding with source
`migration`), i.e. the users who existed before brands. Their email actor's
memory is theirs. A user bound later (signup, federated) never had an email-actor
memory of their own: anything under their email was written by the other brand's
user, so nothing is copied for them.

What does not move: short-term events (the raw transcript). The chat-history
panel and the agent's short-term context start empty under the new actor; the
summaries and extracted records carry what the user said forward.

    ./venv/bin/python scripts/migrate-memory-actors.py            # report
    ./venv/bin/python scripts/migrate-memory-actors.py --apply

Idempotent: a target namespace that already holds records is skipped. The source
records are left in place.
"""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shared"))
import brands  # noqa: E402
import memory_actor  # noqa: E402

REGION = "us-west-2"
APPLY = "--apply" in sys.argv
BATCH = 100
# BatchCreateMemoryRecords caps `content.text` here, but the EPISODIC strategy's own
# extraction writes longer episodes (3 of the admin's 41 were, measured 2026-10-02).
# They are truncated rather than dropped, and counted, since an episode reads front
# to back.
MAX_TEXT = 16000


def namespace_pairs(old: str, new: str, episodic_id: str) -> list[tuple[str, str]]:
    """(source namespace, target namespace) for one user, every strategy."""
    pairs = [
        (f"/users/{old}/facts", f"/users/{new}/facts"),
        (f"/users/{old}/preferences", f"/users/{new}/preferences"),
        (f"/summaries/{old}/{memory_actor.memory_session_id(old)}",
         f"/summaries/{new}/{memory_actor.memory_session_id(new)}"),
    ]
    if episodic_id:
        pairs.append((f"/strategy/{episodic_id}/actor/{old}/",
                      f"/strategy/{episodic_id}/actor/{new}/"))
    return pairs


def plan_users(users: list[dict], bindings: dict[str, dict]) -> list[tuple[str, str]]:
    """(legacy actor, new actor) for every user whose email memory is their own."""
    out = []
    for u in users:
        b = bindings.get(u["sub"])
        if not b or b.get("source") != "migration":
            continue
        old = memory_actor.legacy_actor_id(email=u.get("email", ""), sub=u["sub"])
        new = memory_actor.memory_actor_id(sub=u["sub"], brand=b["brand"])
        if old and new and old != new:
            out.append((old, new))
    return out


def _records(client, memory_id: str, namespace: str) -> list[dict]:
    out, token = [], None
    while True:
        kwargs = {"memoryId": memory_id, "namespace": namespace, "maxResults": 100}
        if token:
            kwargs["nextToken"] = token
        resp = client.list_memory_records(**kwargs)
        out.extend(resp.get("memoryRecordSummaries", []))
        token = resp.get("nextToken")
        if not token:
            return out


def main() -> int:
    cdk = json.loads((ROOT / "cdk-outputs.json").read_text())
    out = cdk[next(iter(cdk))]
    state = json.loads((ROOT / "agentcore-state.json").read_text())
    ac = boto3.client("bedrock-agentcore-control", region_name=REGION)
    env = ac.get_agent_runtime(agentRuntimeId=state["runtimeId"]).get("environmentVariables") or {}
    memory_id = next(v for k, v in env.items()
                     if k.startswith("MEMORY_") and k.endswith("_ID") and "STRATEGY" not in k)
    episodic_id = env.get("MEMORY_STRATEGY_EPISODIC_ID", "")

    table = boto3.resource("dynamodb", region_name=REGION).Table(
        out.get("SkillsTableName", "smarthome-skills"))
    idp = boto3.client("cognito-idp", region_name=REGION)
    users = []
    for page in idp.get_paginator("list_users").paginate(UserPoolId=out["UserPoolId"]):
        for u in page.get("Users", []):
            attrs = {a["Name"]: a["Value"] for a in u.get("Attributes", [])}
            if attrs.get("sub"):
                users.append({"sub": attrs["sub"], "email": attrs.get("email", "")})
    bindings = {}
    for u in users:
        item = table.get_item(Key={"userId": u["sub"], "skillName": brands.BINDING_SORT_KEY}).get("Item")
        if item:
            bindings[u["sub"]] = item

    mem = boto3.client("bedrock-agentcore", region_name=REGION)
    moved = skipped = empty = truncated = 0
    for old, new in plan_users(users, bindings):
        for src, dst in namespace_pairs(old, new, episodic_id):
            records = _records(mem, memory_id, src)
            if not records:
                empty += 1
                continue
            if _records(mem, memory_id, dst):
                skipped += 1
                continue
            print(f"  {src} -> {dst}: {len(records)} record(s)")
            truncated += sum(len((r.get("content") or {}).get("text") or "") > MAX_TEXT
                             for r in records)
            if APPLY:
                for i in range(0, len(records), BATCH):
                    batch = [{
                        "requestIdentifier": str(uuid.uuid4()),
                        "namespaces": [dst],
                        "content": {"text": r["content"]["text"][:MAX_TEXT]},
                        "timestamp": r["createdAt"],
                        "memoryStrategyId": r["memoryStrategyId"],
                    } for r in records[i:i + BATCH] if (r.get("content") or {}).get("text")]
                    resp = mem.batch_create_memory_records(memoryId=memory_id, records=batch)
                    failed = resp.get("failedRecords") or []
                    if failed:
                        raise RuntimeError(f"{dst}: {len(failed)} record(s) failed: {failed[:2]}")
            moved += len(records)
    print(f"{'moved' if APPLY else 'would move'} {moved} record(s); "
          f"{skipped} namespace(s) already migrated; {empty} empty; "
          f"{truncated} truncated to {MAX_TEXT} chars")
    if not APPLY:
        print("report only; re-run with --apply")
    return 0


if __name__ == "__main__":
    sys.exit(main())
