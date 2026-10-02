#!/usr/bin/env python3
"""Move the live knowledge base onto a vector index that can hold its documents.

The first S3 Vectors index was created without a metadata configuration, so S3
Vectors counted the chunk text Bedrock stores in every vector as FILTERABLE
metadata, which is capped at 2 KB per vector. Every document with a longer chunk
failed to ingest: 2 of 3 in every ingestion job since 2026-04 ("Filterable metadata
must have at most 2048 bytes"). A metadata configuration is immutable, and so is a
knowledge base's storage, so this builds the replacement:

  1. creates `smarthome-kb-index-v2` with AMAZON_BEDROCK_TEXT and
     AMAZON_BEDROCK_METADATA non-filterable (setup-agentcore.py's
     KB_INDEX_METADATA_CONFIGURATION);
  2. deletes the old data source and knowledge base (their vectors are derived
     data: the documents stay in the docs bucket) and creates the knowledge base
     again under the SAME name on the new index, so setup-agentcore.py keeps
     finding it, with a data source over the same bucket;
  3. points everything that names the KB at the new ids: the `__kb_config__` row
     the kb-query Lambda reads, the admin Lambda's KB_ID / KB_DATA_SOURCE_ID
     (merged into its env, nothing else touched) and agentcore-state.json;
  4. runs one ingestion job and fails unless every document indexed.

The old index is left in place; delete it once the new one has answered queries.

    ./venv/bin/python scripts/rebuild-kb-index.py            # report
    ./venv/bin/python scripts/rebuild-kb-index.py --apply
"""

from __future__ import annotations

import importlib.util
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parent.parent
REGION = "us-west-2"
APPLY = "--apply" in sys.argv
KB_NAME = "SmartHomeEnterpriseKB"
NEW_INDEX = "smarthome-kb-index-v2"
ADMIN_FN = "smarthome-admin-api"


def _setup_module():
    spec = importlib.util.spec_from_file_location(
        "setup_agentcore", ROOT / "scripts" / "setup-agentcore.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _wait(fn, done, what, tries=60, delay=3):
    for _ in range(tries):
        value = fn()
        if done(value):
            return value
        time.sleep(delay)
    raise RuntimeError(f"timed out waiting for {what}")


def main() -> int:
    cdk = json.loads((ROOT / "cdk-outputs.json").read_text())
    out = cdk[next(iter(cdk))]
    account = boto3.client("sts").get_caller_identity()["Account"]
    vector_bucket = f"smarthome-kb-vectors-{account}"
    docs_bucket = out["KBDocsBucketName"] if "KBDocsBucketName" in out else f"smarthome-kb-docs-{account}"
    meta_config = _setup_module().KB_INDEX_METADATA_CONFIGURATION

    agent = boto3.client("bedrock-agent", region_name=REGION)
    s3v = boto3.client("s3vectors", region_name=REGION)
    old = next((k for k in agent.list_knowledge_bases(maxResults=100)["knowledgeBaseSummaries"]
                if k["name"] == KB_NAME), None)
    if not old:
        sys.exit(f"no knowledge base named {KB_NAME}")
    detail = agent.get_knowledge_base(knowledgeBaseId=old["knowledgeBaseId"])["knowledgeBase"]
    old_index = detail["storageConfiguration"]["s3VectorsConfiguration"]["indexArn"]
    new_index_arn = f"arn:aws:s3vectors:{REGION}:{account}:bucket/{vector_bucket}/index/{NEW_INDEX}"
    print(f"  knowledge base {old['knowledgeBaseId']} on {old_index.rsplit('/', 1)[-1]}")
    if old_index == new_index_arn:
        print("  already on the new index; nothing to do")
        return 0
    print(f"  will move it to {NEW_INDEX} (non-filterable: {meta_config['nonFilterableMetadataKeys']})")
    if not APPLY:
        print("report only; re-run with --apply")
        return 0

    # 1. The index.
    try:
        s3v.create_index(vectorBucketName=vector_bucket, indexName=NEW_INDEX,
                         dataType="float32", dimension=1024, distanceMetric="cosine",
                         metadataConfiguration=meta_config)
        print(f"  created index {NEW_INDEX}")
    except s3v.exceptions.ConflictException:
        print(f"  index {NEW_INDEX} already exists")
    got = s3v.get_index(indexArn=new_index_arn)["index"].get("metadataConfiguration") or {}
    if sorted(got.get("nonFilterableMetadataKeys") or []) != sorted(meta_config["nonFilterableMetadataKeys"]):
        sys.exit(f"index {NEW_INDEX} exists without the required metadata configuration: {got}")

    # 2. The knowledge base, same name, new storage.
    kb_id = old["knowledgeBaseId"]
    for ds in agent.list_data_sources(knowledgeBaseId=kb_id, maxResults=10)["dataSourceSummaries"]:
        agent.delete_data_source(knowledgeBaseId=kb_id, dataSourceId=ds["dataSourceId"])
        _wait(lambda: agent.list_data_sources(knowledgeBaseId=kb_id)["dataSourceSummaries"],
              lambda v: not any(d["dataSourceId"] == ds["dataSourceId"] for d in v),
              "the old data source to go")
    agent.delete_knowledge_base(knowledgeBaseId=kb_id)

    def _gone():
        try:
            agent.get_knowledge_base(knowledgeBaseId=kb_id)
            return False
        except agent.exceptions.ResourceNotFoundException:
            return True
    _wait(_gone, bool, "the old knowledge base to go")
    print(f"  deleted knowledge base {kb_id} and its data source")

    new = agent.create_knowledge_base(
        name=KB_NAME, description=detail.get("description") or "Enterprise knowledge base",
        roleArn=detail["roleArn"],
        knowledgeBaseConfiguration=detail["knowledgeBaseConfiguration"],
        storageConfiguration={"type": "S3_VECTORS",
                              "s3VectorsConfiguration": {"indexArn": new_index_arn}},
    )["knowledgeBase"]
    new_id = new["knowledgeBaseId"]
    _wait(lambda: agent.get_knowledge_base(knowledgeBaseId=new_id)["knowledgeBase"]["status"],
          lambda s: s == "ACTIVE", "the new knowledge base")
    ds_id = agent.create_data_source(
        knowledgeBaseId=new_id, name="SmartHomeKBDocuments",
        dataSourceConfiguration={"type": "S3",
                                 "s3Configuration": {"bucketArn": f"arn:aws:s3:::{docs_bucket}"}},
    )["dataSource"]["dataSourceId"]
    print(f"  created knowledge base {new_id} with data source {ds_id}")

    # 3. Everything that names it.
    now = datetime.now(timezone.utc).isoformat()
    table = boto3.resource("dynamodb", region_name=REGION).Table(
        out.get("SkillsTableName", "smarthome-skills"))
    table.update_item(Key={"userId": "__kb_config__", "skillName": "__default__"},
                      UpdateExpression="SET knowledgeBaseId = :k, dataSourceId = :d, updatedAt = :t",
                      ExpressionAttributeValues={":k": new_id, ":d": ds_id, ":t": now})
    lam = boto3.client("lambda", region_name=REGION)
    env = lam.get_function_configuration(FunctionName=ADMIN_FN)["Environment"]["Variables"]
    env.update({"KB_ID": new_id, "KB_DATA_SOURCE_ID": ds_id})
    lam.update_function_configuration(FunctionName=ADMIN_FN, Environment={"Variables": env})
    state_path = ROOT / "agentcore-state.json"
    state = json.loads(state_path.read_text())
    state.update({"knowledgeBaseId": new_id, "dataSourceId": ds_id})
    state_path.write_text(json.dumps(state, indent=2) + "\n")
    print("  updated __kb_config__, the admin Lambda's KB_ID / KB_DATA_SOURCE_ID and "
          "agentcore-state.json")

    # 4. Ingest and prove it.
    job = agent.start_ingestion_job(knowledgeBaseId=new_id, dataSourceId=ds_id)["ingestionJob"]
    job = _wait(lambda: agent.get_ingestion_job(knowledgeBaseId=new_id, dataSourceId=ds_id,
                                                ingestionJobId=job["ingestionJobId"])["ingestionJob"],
                lambda j: j["status"] in ("COMPLETE", "FAILED", "STOPPED"), "ingestion", tries=100)
    stats = job.get("statistics") or {}
    print(f"  ingestion {job['ingestionJobId']}: {job['status']} {json.dumps(stats)}")
    if job["status"] != "COMPLETE" or stats.get("numberOfDocumentsFailed"):
        print(f"  failures: {json.dumps(job.get('failureReasons') or [])[:600]}")
        return 1
    print(f"  done. The old index {old_index.rsplit('/', 1)[-1]} is left in place.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
