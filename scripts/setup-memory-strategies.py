#!/usr/bin/env python3
"""Converge the custom memory strategy on the SmartHome memory. Idempotent; report by default.

    ./venv/bin/python scripts/setup-memory-strategies.py            # report
    ./venv/bin/python scripts/setup-memory-strategies.py --apply

The memory is created by the agentcore CLI with the four built-in strategies
(scripts/setup-agentcore.py step 3). The CLI's config has no field for a built-in
strategy WITH OVERRIDES, nor for the execution role one needs, so this script owns
both:

  1. role      sets `memoryExecutionRoleArn` to `MemoryExtractionRoleArn` from
               cdk-outputs.json (cdk/lib/smarthome-stack.ts). An override strategy
               runs our prompt on a model in this account, as that role.
  2. household adds `SmartHomeMemory_Household`, a semantic strategy with our
               extraction and consolidation prompts (scripts/memory-strategies/*.md)
               on Claude Haiku 4.5, namespace `/users/{actorId}/household`; or, when
               it exists, updates its prompts and model if they differ.

Why a custom strategy at all, measured on this deployment
(scripts/measure-memory-strategies.py): the built-in extraction keeps tool output
and one-off commands. Tool results are stored as USER-role events by the Strands
session manager, so device inventories, wattage and sensor readings became "facts
about the user", and "turn the fan to speed 2" became a preference. The household
prompt keeps only what is still true next week, keeps device ids next to the names
the user gives devices, lets the newer statement win, and drops personal data.

The strategy only extracts from events written AFTER it exists; nothing is
backfilled. A memory holds at most six strategies (not adjustable); this is the
fifth.

Report mode makes read-only calls only (ListMemories, GetMemory).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parent.parent
CDK_OUTPUTS = ROOT / "cdk-outputs.json"
MAIN_STACK = "SmartHomeAssistantStack"
PROMPTS = ROOT / "scripts" / "memory-strategies"
REGION = "us-west-2"

MEMORY_NAME = "smarthome_SmartHomeMemory"  # agentcore CLI: <project>_<memory name>
STRATEGY_NAME = "SmartHomeMemory_Household"
NAMESPACE = "/users/{actorId}/household"  # shared/memory_recall.py namespaces()
MODEL_ID = "us.anthropic.claude-haiku-4-5-20251001-v1:0"  # MemoryExtractionRole grants this
DESCRIPTION = ("Household profile: members and rooms, device nicknames with ids, standing "
               "preferences and routines; no device state, no personal data")


def prompts() -> tuple[str, str]:
    return ((PROMPTS / "household-extraction.md").read_text().strip(),
            (PROMPTS / "household-consolidation.md").read_text().strip())


def role_arn() -> str:
    outputs = json.loads(CDK_OUTPUTS.read_text())
    arn = (outputs.get(MAIN_STACK) or {}).get("MemoryExtractionRoleArn")
    if not arn:
        raise SystemExit(f"MemoryExtractionRoleArn is not in {CDK_OUTPUTS.name}; "
                         "run scripts/04-cdk-deploy.sh first")
    return arn


def find_memory(ctl, memory_id: str | None) -> dict:
    if not memory_id:
        ids = [m["id"] for m in ctl.list_memories().get("memories", [])
               if m["id"].startswith(MEMORY_NAME + "-")]
        if len(ids) != 1:
            raise SystemExit(f"expected one memory named {MEMORY_NAME}, found {ids}; pass --memory-id")
        memory_id = ids[0]
    return ctl.get_memory(memoryId=memory_id)["memory"]


def strategy_config(extraction: str, consolidation: str) -> dict:
    return {"semanticOverride": {
        "extraction": {"appendToPrompt": extraction, "modelId": MODEL_ID},
        "consolidation": {"appendToPrompt": consolidation, "modelId": MODEL_ID}}}


def live_prompts(strategy: dict) -> tuple[str, str, str, str]:
    """(extraction prompt, extraction model, consolidation prompt, consolidation model)."""
    cfg = strategy.get("configuration") or {}

    def pick(step: str) -> dict:
        block = (cfg.get(step) or {}).get(f"custom{step.capitalize()}Configuration") or {}
        return block.get(f"semantic{step.capitalize()}Override") or {}

    ex, co = pick("extraction"), pick("consolidation")
    return (ex.get("appendToPrompt", ""), ex.get("modelId", ""),
            co.get("appendToPrompt", ""), co.get("modelId", ""))


def wait_active(ctl, memory_id: str) -> dict:
    for _ in range(60):
        mem = ctl.get_memory(memoryId=memory_id)["memory"]
        states = {s["name"]: s.get("status") for s in mem.get("strategies", [])}
        if mem.get("status") == "ACTIVE" and all(v in (None, "ACTIVE") for v in states.values()):
            return mem
        time.sleep(5)
    raise SystemExit(f"memory {memory_id} not ACTIVE after 5 minutes: {states}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="write (default: report only)")
    ap.add_argument("--memory-id", help="default: the one memory named " + MEMORY_NAME)
    args = ap.parse_args(argv)

    ctl = boto3.client("bedrock-agentcore-control", region_name=REGION)
    mem = find_memory(ctl, args.memory_id)
    memory_id = mem["id"]
    want_role = role_arn()
    extraction, consolidation = prompts()
    existing = {s["name"]: s for s in mem.get("strategies", [])}
    print(f"memory {memory_id}: {len(existing)} strategies: {sorted(existing)}")

    changes: dict = {}
    if mem.get("memoryExecutionRoleArn") != want_role:
        print(f"  role: {mem.get('memoryExecutionRoleArn')} -> {want_role}")
        changes["memoryExecutionRoleArn"] = want_role
    else:
        print("  role: ok")

    household = existing.get(STRATEGY_NAME)
    if household is None:
        print(f"  {STRATEGY_NAME}: missing -> add ({MODEL_ID}, {NAMESPACE})")
        changes["memoryStrategies"] = {"addMemoryStrategies": [{"customMemoryStrategy": {
            "name": STRATEGY_NAME, "description": DESCRIPTION,
            "namespaceTemplates": [NAMESPACE],
            "configuration": strategy_config(extraction, consolidation)}}]}
    else:
        live = live_prompts(household)
        if live != (extraction, MODEL_ID, consolidation, MODEL_ID):
            print(f"  {STRATEGY_NAME}: prompts or model differ -> update")
            changes["memoryStrategies"] = {"modifyMemoryStrategies": [{
                "memoryStrategyId": household["strategyId"],
                "configuration": {
                    "extraction": {"customExtractionConfiguration": {"semanticExtractionOverride": {
                        "appendToPrompt": extraction, "modelId": MODEL_ID}}},
                    "consolidation": {"customConsolidationConfiguration": {
                        "semanticConsolidationOverride": {
                            "appendToPrompt": consolidation, "modelId": MODEL_ID}}}}}]}
        else:
            print(f"  {STRATEGY_NAME}: ok ({household['strategyId']})")

    if not changes:
        print("nothing to do")
        return 0
    if not args.apply:
        print("report only; rerun with --apply")
        return 0
    ctl.update_memory(memoryId=memory_id, **changes)
    mem = wait_active(ctl, memory_id)
    got = {s["name"]: s["strategyId"] for s in mem.get("strategies", [])}
    print(f"applied; {STRATEGY_NAME} = {got.get(STRATEGY_NAME)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
