#!/usr/bin/env python3
"""Move knowledge-base documents from the email / `__shared__` layout to the three scopes.

    ./venv/bin/python scripts/migrate-kb-docs-to-scopes.py              # report only
    ./venv/bin/python scripts/migrate-kb-docs-to-scopes.py --verbose    # + every object
    ./venv/bin/python scripts/migrate-kb-docs-to-scopes.py --apply

Why
---
The knowledge base used to scope a user's documents by EMAIL: `<email>/<file>` with a
sidecar `scope=<email>`, and shared documents as `__shared__/<file>` with
`scope=__shared__`. Several brands now share one user pool, and two brands can each
have a user with the same email, so an email-scoped document would be retrievable by
both. Documents are now owned by sub and scoped platform / brand / user
(shared/kb_scopes.py), and the kb-query Lambda's filter matches only those sidecars:
until this runs, every legacy document is retrievable by nobody.

What it moves
-------------
    source                         target                    new sidecar
    __shared__/<path>              platform/<path>           scope=platform
    <email>/<path>                 users/<sub>/<path>        scope=user, owner=<sub>
    __shared__/, <email>/ markers  deleted once nothing is left under them

Attributes in an old sidecar other than scope/brand/owner are carried over. A
document already in the new layout whose sidecar is missing or names another scope
gets its sidecar rewritten (`fix-sidecar`), since access is decided by the sidecar.

Rules
-----
- The email resolves through Cognito `ListUsers` `email = "..."` on the platform pool
  (cdk-outputs.json `UserPoolId`). Exactly one user: their sub. None (`unresolved`)
  or several (`ambiguous`, possible across brands): REPORTED and left in place, since
  the document cannot be attributed to one person. An admin decides, in the console.
- Order per document: write the new sidecar, copy the object, verify the copy (size,
  and ETag when the source was not a multipart upload; the new sidecar exists), and
  only then delete the old object and its old sidecar. A failed verification keeps
  the source.
- Never overwrites a different document: a target that already holds the same
  object (same ETag) means an earlier run copied it, so only the source is removed
  (`finish`); a target with other content is a `conflict`, reported and left.
- Idempotent: a second run finds nothing in the legacy layout (`ok` only).
- Finally, in --apply when anything changed, starts ONE ingestion job on the KB's
  data source and waits for it, so the moved documents are retrievable under their
  new scopes and the old vectors are dropped.

Order with the deploy
---------------------
Run --apply right after deploying the kb-query Lambda that filters by the new
scopes. Before it, the old Lambda still matches the old sidecars and moving them
early would hide every document until the deploy.
"""

from __future__ import annotations

import argparse
import collections
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "shared"))

import kb_scopes  # noqa: E402

LEGACY_SHARED = "__shared__"
SCOPE_KEYS = ("scope", "brand", "owner")
ACTIONS = ("move", "finish", "fix-sidecar", "ok", "delete-marker", "keep-marker",
           "unresolved", "ambiguous", "conflict", "unrecognised", "orphan-sidecar")
NEEDS_A_HUMAN = ("unresolved", "ambiguous", "conflict", "unrecognised", "orphan-sidecar")


# ---------------------------------------------------------------------------
# Planning: pure, so it is tested without AWS
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Action:
    action: str
    source: str
    target: str = ""
    metadata: dict | None = None    # the new sidecar, for move / finish / fix-sidecar
    email: str = ""
    sub: str = ""
    detail: str = ""


@dataclass
class Plan:
    actions: list[Action] = field(default_factory=list)

    def by(self, action: str) -> list[Action]:
        return [a for a in self.actions if a.action == action]

    def counts(self) -> collections.Counter:
        return collections.Counter(a.action for a in self.actions)

    def changes(self) -> int:
        return sum(len(self.by(a)) for a in ("move", "finish", "fix-sidecar", "delete-marker"))


def _attrs(sidecar) -> dict:
    if isinstance(sidecar, dict) and isinstance(sidecar.get("metadataAttributes"), dict):
        return dict(sidecar["metadataAttributes"])
    return {}


def new_sidecar(scope: kb_scopes.Scope, old_sidecar) -> dict:
    """The scope's sidecar, keeping any attribute of the old one that is not a scope key."""
    extras = {k: v for k, v in _attrs(old_sidecar).items() if k not in SCOPE_KEYS}
    return {"metadataAttributes": {**extras, **scope.attributes()}}


def _is_marker(key: str) -> bool:
    return key.endswith("/")


def _is_sidecar(key: str) -> bool:
    return key.endswith(kb_scopes.METADATA_SUFFIX)


def _in_layout(key: str) -> bool:
    return key.startswith((kb_scopes.PLATFORM_PREFIX, kb_scopes.BRANDS_PREFIX,
                           kb_scopes.USERS_PREFIX))


def legacy_email(key: str) -> str:
    """The email a legacy `<email>/<path>` key is under, else ""."""
    head, sep, rest = key.partition("/")
    return head if sep and rest and "@" in head else ""


def plan(objects: list[dict], sidecars: dict, subs_by_email: dict[str, list[str]]) -> Plan:
    """What to do with every object in the documents bucket.

    `objects` is the WHOLE listing ({Key, Size, ETag}), because whether a target
    already exists, and with what, is part of the decision. `sidecars` maps a sidecar
    key to its parsed JSON (None if unreadable). `subs_by_email` maps each legacy
    email to the subs Cognito has for it.
    """
    by_key = {o["Key"]: o for o in objects}
    out = Plan()
    claimed: dict[str, str] = {}
    leaving: set[str] = set()   # keys this plan removes (moved documents and their sidecars)

    for key in sorted(by_key):
        if _is_marker(key) or _is_sidecar(key):
            continue
        side_key = kb_scopes.sidecar_key(key)
        old = sidecars.get(side_key)

        found = kb_scopes.of_key(key)
        if found:
            scope = found[0]
            expected = new_sidecar(scope, old)
            have = {k: v for k, v in _attrs(old).items() if k in SCOPE_KEYS}
            if side_key in by_key and have == scope.attributes():
                out.actions.append(Action("ok", key))
            else:
                why = "no sidecar" if side_key not in by_key else f"sidecar says {have}"
                out.actions.append(Action("fix-sidecar", key, side_key, expected,
                                          detail=why))
            continue

        email = legacy_email(key)
        head, _, rest = key.partition("/")
        if head == LEGACY_SHARED and rest:
            scope, sub = kb_scopes.Scope(kb_scopes.PLATFORM), ""
        elif email:
            subs = sorted(set(subs_by_email.get(email) or []))
            if not subs:
                out.actions.append(Action("unresolved", key, email=email,
                                          detail="no Cognito user has this email"))
                continue
            if len(subs) > 1:
                out.actions.append(Action("ambiguous", key, email=email,
                                          detail="users sharing this email: " + ", ".join(subs)))
                continue
            sub = subs[0]
            try:
                scope = kb_scopes.Scope(kb_scopes.USER, owner=sub)
            except ValueError:
                out.actions.append(Action("unresolved", key, email=email, sub=sub,
                                          detail=f"the sub {sub!r} is not a valid owner"))
                continue
        else:
            out.actions.append(Action("unrecognised", key,
                                      detail="not in the scope layout and not a legacy prefix"))
            continue

        target = scope.key(rest)
        metadata = new_sidecar(scope, old)
        existing = by_key.get(target)
        if target in claimed:
            out.actions.append(Action("conflict", key, target, email=email, sub=sub,
                                      detail=f"{claimed[target]} maps here too"))
            continue
        claimed[target] = key
        if existing is None:
            out.actions.append(Action("move", key, target, metadata, email, sub))
        elif existing.get("ETag") and existing.get("ETag") == by_key[key].get("ETag"):
            out.actions.append(Action("finish", key, target, metadata, email, sub,
                                      detail="target already holds this object"))
        else:
            out.actions.append(Action("conflict", key, target, email=email, sub=sub,
                                      detail="target exists with different content"))
            continue
        leaving.add(key)
        leaving.add(side_key)

    documents = {k for k in by_key if not _is_marker(k) and not _is_sidecar(k)}
    for key in sorted(by_key):
        if not _is_sidecar(key):
            continue
        doc = key[:-len(kb_scopes.METADATA_SUFFIX)]
        if doc not in documents:
            out.actions.append(Action("orphan-sidecar", key,
                                      detail="its document is missing; left in place"))

    for key in sorted(by_key):
        if not _is_marker(key) or _in_layout(key):
            continue
        left = [k for k in by_key if k.startswith(key) and k != key
                and not _is_marker(k) and k not in leaving]
        if left:
            out.actions.append(Action("keep-marker", key,
                                      detail=f"{len(left)} object(s) stay under it"))
        else:
            out.actions.append(Action("delete-marker", key,
                                      detail="nothing is left under it"))
    return out


# ---------------------------------------------------------------------------
# AWS
# ---------------------------------------------------------------------------

def _deployment(region: str | None) -> dict:
    outputs = json.loads((REPO / "cdk-outputs.json").read_text())
    stack = next(iter(outputs.values()))
    pool_id = stack["UserPoolId"]
    return {
        "poolId": pool_id,
        "bucket": stack["KBDocsBucketName"],
        "table": stack.get("SkillsTableName") or "smarthome-skills",
        # A pool id is `<region>_<id>`.
        "region": region or pool_id.split("_", 1)[0],
    }


def list_objects(s3, bucket: str) -> list[dict]:
    objects, kwargs = [], {"Bucket": bucket}
    while True:
        resp = s3.list_objects_v2(**kwargs)
        objects.extend({"Key": o["Key"], "Size": o["Size"], "ETag": o.get("ETag", "")}
                       for o in resp.get("Contents", []))
        if not resp.get("IsTruncated"):
            return objects
        kwargs["ContinuationToken"] = resp["NextContinuationToken"]


def read_sidecars(s3, bucket: str, objects: list[dict]) -> dict:
    out = {}
    for o in objects:
        if not _is_sidecar(o["Key"]):
            continue
        try:
            body = s3.get_object(Bucket=bucket, Key=o["Key"])["Body"].read()
            out[o["Key"]] = json.loads(body)
        except Exception as exc:  # noqa: BLE001
            print(f"  warning: unreadable sidecar {o['Key']}: {exc}")
            out[o["Key"]] = None
    return out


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


def _put_sidecar(s3, bucket: str, key: str, metadata: dict) -> None:
    s3.put_object(Bucket=bucket, Key=kb_scopes.sidecar_key(key),
                  Body=json.dumps(metadata).encode(), ContentType="application/json")


def _verified(s3, bucket: str, source: dict, target: str) -> str:
    """"" when the copy at `target` is the source object and has its sidecar; else why not."""
    try:
        head = s3.head_object(Bucket=bucket, Key=target)
    except Exception as exc:  # noqa: BLE001
        return f"target unreadable: {exc}"
    if head.get("ContentLength") != source["Size"]:
        return f"size {head.get('ContentLength')} != {source['Size']}"
    etag = source.get("ETag", "")
    # A multipart source's ETag is not an MD5, and a copy is not multipart.
    if etag and "-" not in etag and head.get("ETag") != etag:
        return f"ETag {head.get('ETag')} != {etag}"
    try:
        s3.head_object(Bucket=bucket, Key=kb_scopes.sidecar_key(target))
    except Exception as exc:  # noqa: BLE001
        return f"new sidecar missing: {exc}"
    return ""


def apply(s3, bucket: str, objects: list[dict], the_plan: Plan) -> collections.Counter:
    by_key = {o["Key"]: o for o in objects}
    done: collections.Counter = collections.Counter()
    failed_prefixes: set[str] = set()
    for a in the_plan.actions:
        if a.action == "fix-sidecar":
            _put_sidecar(s3, bucket, a.source, a.metadata)
            done["sidecar-fixed"] += 1
            continue
        if a.action not in ("move", "finish"):
            continue
        source = by_key[a.source]
        _put_sidecar(s3, bucket, a.target, a.metadata)
        if a.action == "move":
            s3.copy_object(Bucket=bucket, Key=a.target, MetadataDirective="COPY",
                           CopySource={"Bucket": bucket, "Key": a.source})
        why_not = _verified(s3, bucket, source, a.target)
        if why_not:
            print(f"  NOT VERIFIED, source kept: {a.source} -> {a.target}: {why_not}")
            done["unverified"] += 1
            failed_prefixes.add(a.source.split("/", 1)[0] + "/")
            continue
        old = [{"Key": a.source}]
        if kb_scopes.sidecar_key(a.source) in by_key:
            old.append({"Key": kb_scopes.sidecar_key(a.source)})
        s3.delete_objects(Bucket=bucket, Delete={"Objects": old})
        done["moved" if a.action == "move" else "finished"] += 1
    for a in the_plan.by("delete-marker"):
        # Re-checked against the bucket, not the plan: a document that failed to
        # move, or one uploaded meanwhile, keeps its folder.
        if any(a.source.startswith(p) for p in failed_prefixes):
            done["marker-kept"] += 1
            continue
        resp = s3.list_objects_v2(Bucket=bucket, Prefix=a.source)
        left = [o["Key"] for o in resp.get("Contents", [])
                if o["Key"] != a.source and not _is_marker(o["Key"])]
        if left:
            done["marker-kept"] += 1
            continue
        s3.delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": a.source}]})
        done["marker-deleted"] += 1
    return done


def kb_config(ddb, table_name: str) -> tuple[str, str]:
    item = ddb.Table(table_name).get_item(
        Key={"userId": "__kb_config__", "skillName": "__default__"}).get("Item") or {}
    return item.get("knowledgeBaseId", ""), item.get("dataSourceId", "")


def sync_and_wait(bedrock_agent, kb_id: str, ds_id: str, timeout_s: int = 1800) -> str:
    """Start one ingestion job and wait for it. Returns its final status."""
    job = None
    for _ in range(30):
        try:
            job = bedrock_agent.start_ingestion_job(
                knowledgeBaseId=kb_id, dataSourceId=ds_id,
                description="migrate-kb-docs-to-scopes")["ingestionJob"]
            break
        except bedrock_agent.exceptions.ConflictException:
            print("  an ingestion job is already running; waiting to start ours...")
            time.sleep(10)
    if job is None:
        raise RuntimeError("could not start an ingestion job (one kept running)")
    job_id = job["ingestionJobId"]
    print(f"  ingestion job {job_id} started")
    deadline = time.time() + timeout_s
    status = job.get("status", "")
    while status not in ("COMPLETE", "FAILED", "STOPPED") and time.time() < deadline:
        time.sleep(10)
        job = bedrock_agent.get_ingestion_job(
            knowledgeBaseId=kb_id, dataSourceId=ds_id, ingestionJobId=job_id)["ingestionJob"]
        status = job.get("status", "")
        print(f"  ... {status}")
    print(f"  ingestion job {job_id}: {status} {json.dumps(job.get('statistics') or {})}")
    for reason in job.get("failureReasons") or []:
        print(f"    failure: {reason}")
    return status


def report(the_plan: Plan, verbose: bool) -> None:
    counts = the_plan.counts()
    print("\n  " + "  ".join(f"{a}={counts[a]}" for a in ACTIONS if counts[a]))
    if not the_plan.actions:
        print("  (the bucket is empty)")
    shown = ACTIONS if verbose else tuple(a for a in ACTIONS if a != "ok")
    for action in shown:
        rows = the_plan.by(action)
        if not rows:
            continue
        print(f"\n  {action}: {len(rows)}")
        for a in rows:
            arrow = f" -> {a.target}" if a.target and action != "fix-sidecar" else ""
            meta = (f"  sidecar {json.dumps(a.metadata['metadataAttributes'])}"
                    if a.metadata else "")
            who = f"  [{a.email} -> {a.sub}]" if a.email and a.sub else (
                f"  [{a.email}]" if a.email else "")
            detail = f"  ({a.detail})" if a.detail else ""
            print(f"    {a.source}{arrow}{who}{meta}{detail}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true",
                        help="move the documents and sync the KB (default: report only)")
    parser.add_argument("--verbose", action="store_true", help="also list documents already in place")
    parser.add_argument("--region", help="override the region derived from the pool id")
    args = parser.parse_args(argv)

    import boto3

    dep = _deployment(args.region)
    print(f"  bucket {dep['bucket']}  pool {dep['poolId']}  region {dep['region']}  "
          f"mode {'APPLY' if args.apply else 'report only'}")
    s3 = boto3.client("s3", region_name=dep["region"])
    cognito = boto3.client("cognito-idp", region_name=dep["region"])

    objects = list_objects(s3, dep["bucket"])
    sidecars = read_sidecars(s3, dep["bucket"], objects)
    emails = sorted({e for o in objects if (e := legacy_email(o["Key"]))
                     and not _is_marker(o["Key"]) and not _is_sidecar(o["Key"])})
    subs_by_email = {e: subs_for_email(cognito, dep["poolId"], e) for e in emails}
    the_plan = plan(objects, sidecars, subs_by_email)
    print(f"  listed {len(objects)} object(s); {len(emails)} email(s) to resolve")
    report(the_plan, args.verbose)

    if not args.apply:
        print(f"\n  report only: {the_plan.changes()} change(s) would be made, then one "
              f"ingestion job. Re-run with --apply.")
        return 0

    done = apply(s3, dep["bucket"], objects, the_plan)
    print(f"\n  applied: {dict(done)}")
    if sum(done[k] for k in ("moved", "finished", "sidecar-fixed", "marker-deleted")):
        kb_id, ds_id = kb_config(boto3.resource("dynamodb", region_name=dep["region"]),
                                 dep["table"])
        if not kb_id or not ds_id:
            print("  no __kb_config__ row: the knowledge base is not set up, nothing to sync")
            return 1
        status = sync_and_wait(boto3.client("bedrock-agent", region_name=dep["region"]),
                               kb_id, ds_id)
        if status != "COMPLETE":
            return 1
    else:
        print("  nothing changed; no ingestion job started")
    # Non-zero while anything still needs a human.
    return 1 if done.get("unverified") or any(the_plan.by(a) for a in NEEDS_A_HUMAN) else 0


if __name__ == "__main__":
    sys.exit(main())
