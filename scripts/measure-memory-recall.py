#!/usr/bin/env python3
"""Measure which retrieval threshold keeps the memories a turn needs.

    ./venv/bin/python scripts/measure-memory-recall.py [--keep]

The orchestrator retrieves long-term memory with `RetrieveMemoryRecords` once per
turn, query = the user's message, and drops every record scoring below
`relevance_score`. The AgentCore CLI template sets that to 0.5. On 2026-10-02 a
user's relevant facts scored 0.40-0.47 and were all dropped, so the model never
saw them. This script measures where the line should be instead of guessing.

Method. A throwaway actor (`measure-recall-<run>`) gets 11 records written with
`BatchCreateMemoryRecords`, phrased the way the built-in strategies phrase them
(preference records are the strategy's JSON, facts are one sentence), in Chinese
and English. 17 user messages are labelled with the records a human would want in
context for them; 5 of those need none. Each message is retrieved against both
namespaces with topK=10, which is what the threshold then filters.

Reports, per threshold: recall (labelled records kept), and how many unlabelled
records ride along per message (noise the model has to ignore). Also the score of
every labelled record, because the lowest of them is the number that matters.

The records are deleted at the end unless --keep is given.
"""

from __future__ import annotations

import argparse
import json
import time
import uuid
from datetime import datetime, timezone

import boto3

REGION = "us-west-2"
MEMORY_ID = "smarthome_SmartHomeMemory-NIPI3U2ggn"


def pref(context: str, preference: str, *categories: str) -> str:
    # The USER_PREFERENCE strategy's own record shape (see any live record).
    return json.dumps({"context": context, "preference": preference,
                       "categories": list(categories)}, ensure_ascii=False)


RECORDS = {
    "p_read": ("preferences", pref("用户说晚上看书时喜欢暖光",
                                   "晚上看书时客厅灯带用暖白光，亮度30%", "灯光", "阅读")),
    "p_sleep": ("preferences", pref("The user said the bedroom is too bright at night",
                                    "Prefers the bedroom light dimmed to 10% warm white before sleep",
                                    "lighting", "sleep")),
    "p_fan": ("preferences", pref("用户提到自己怕冷", "风扇不要开太大，最多2档", "舒适", "风扇")),
    "p_lang": ("preferences", pref("The user asked for answers in Chinese",
                                   "Prefers replies in Chinese, short, without tables", "communication")),
    "p_breakfast": ("preferences", pref("用户提到早餐习惯", "工作日早上7点用电饭煲煮粥", "厨房", "作息")),
    "f_daughter": ("facts", "The user's daughter Mia is 8 and sleeps in the second bedroom."),
    "f_cat": ("facts", "用户家里养了一只猫，叫豆豆，白天独自在家。"),
    "f_shift": ("facts", "The user works night shifts on Tuesdays and Thursdays and sleeps until noon on those days."),
    "f_alias": ("facts", "用户把客厅灯带（living-strip-1）叫作“彩虹”。"),
    "f_filter": ("facts", "The user's air purifier filter was replaced on 2026-09-01."),
    "f_pollen": ("facts", "用户对花粉过敏，春天会关窗并开空气净化器。"),
}

ALL_PREFS = {k for k, (kind, _t) in RECORDS.items() if kind == "preferences"}

# (message, records a human would want in context for it)
QUERIES = [
    ("把彩虹打开", {"f_alias"}),
    ("我要看书了，把灯调一下", {"p_read"}),
    ("I'm going to bed, set the bedroom light", {"p_sleep"}),
    ("风扇开大一点", {"p_fan"}),
    ("明天早餐帮我安排一下", {"p_breakfast"}),
    ("Is Mia's room too warm tonight?", {"f_daughter"}),
    ("我出门了，家里的猫没事吧，空调要不要开", {"f_cat"}),
    ("Set an alarm for tomorrow, I'm on the night shift", {"f_shift"}),
    ("净化器滤网该换了吗", {"f_filter"}),
    ("春天到了，窗户要不要开", {"f_pollen"}),
    ("Reply in English from now on", {"p_lang"}),
    ("你还记得我喜欢什么吗", ALL_PREFS),
    ("今天天气怎么样", set()),
    ("What's 2+2?", set()),
    ("帮我查一下最近的电费", set()),
    ("Tell me a joke", set()),
    ("打开厨房的烤箱，预热到200度", set()),
]

THRESHOLDS = [0.0, 0.2, 0.25, 0.3, 0.35, 0.4, 0.45, 0.5]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="do not delete the records")
    args = ap.parse_args()
    dp = boto3.client("bedrock-agentcore", region_name=REGION)
    actor = f"measure-recall-{uuid.uuid4().hex[:8]}"
    ns = {"preferences": f"/users/{actor}/preferences", "facts": f"/users/{actor}/facts"}
    now = datetime.now(timezone.utc)
    resp = dp.batch_create_memory_records(memoryId=MEMORY_ID, records=[
        {"requestIdentifier": key, "namespaces": [ns[kind]], "content": {"text": text},
         "timestamp": now}
        for key, (kind, text) in RECORDS.items()])
    if resp.get("failedRecords"):
        print("failed:", resp["failedRecords"])
        return 1
    id_to_key = {r["memoryRecordId"]: r["requestIdentifier"] for r in resp["successfulRecords"]}
    print(f"actor {actor}: wrote {len(id_to_key)} records")

    try:
        # Written records are searchable after indexing; wait until every one is.
        deadline = time.time() + 180
        while True:
            seen = set()
            for n in ns.values():
                for r in dp.list_memory_records(memoryId=MEMORY_ID, namespace=n,
                                                maxResults=50).get("memoryRecordSummaries", []):
                    seen.add(r["memoryRecordId"])
            probe = dp.retrieve_memory_records(memoryId=MEMORY_ID, namespace=ns["facts"],
                                               searchCriteria={"searchQuery": "猫", "topK": 10})
            if seen >= set(id_to_key) and probe.get("memoryRecordSummaries"):
                break
            if time.time() > deadline:
                print(f"only {len(seen)}/{len(id_to_key)} records listed after 180 s")
                return 1
            time.sleep(5)

        rows = []  # (query, labelled, {key: score}, {namespace kind: [keys by rank]})
        lat = []
        for query, labelled in QUERIES:
            scores, ranked = {}, {}
            for kind, n in ns.items():
                t0 = time.perf_counter()
                out = dp.retrieve_memory_records(memoryId=MEMORY_ID, namespace=n,
                                                 searchCriteria={"searchQuery": query, "topK": 10})
                lat.append((time.perf_counter() - t0) * 1000)
                hits = sorted(out.get("memoryRecordSummaries", []),
                              key=lambda r: -float(r.get("score") or 0.0))
                ranked[kind] = []
                for r in hits:
                    key = id_to_key.get(r["memoryRecordId"])
                    if key:
                        scores[key] = float(r.get("score") or 0.0)
                        ranked[kind].append(key)
            rows.append((query, labelled, scores, ranked))

        print("\n  labelled records and their scores (top unlabelled score in brackets)")
        for query, labelled, scores, _r in rows:
            got = ", ".join(f"{k}={scores.get(k, 0):.2f}" for k in sorted(labelled)) or "-"
            noise = max((s for k, s in scores.items() if k not in labelled), default=0.0)
            print(f"    {query[:34]:34s} {got}  [{noise:.2f}]")

        labelled_scores = sorted(scores.get(k, 0.0) for _q, lab, scores, _r in rows for k in lab)
        print(f"\n  labelled scores: min {labelled_scores[0]:.2f}, "
              f"median {labelled_scores[len(labelled_scores) // 2]:.2f}, "
              f"max {labelled_scores[-1]:.2f} (n={len(labelled_scores)})")

        n_lab = sum(len(lab) for _q, lab, _s, _r in rows)
        print(f"\n  {'threshold':>9s} {'recall':>8s} {'noise/msg':>10s} {'noise on no-memory msgs':>24s}")
        for t in THRESHOLDS:
            kept = sum(1 for _q, lab, s, _r in rows for k in lab if s.get(k, 0) >= t)
            noise = sum(1 for _q, lab, s, _r in rows for k, v in s.items() if k not in lab and v >= t)
            empty = [(lab, s) for _q, lab, s, _r in rows if not lab]
            noise_empty = sum(1 for lab, s in empty for v in s.values() if v >= t)
            print(f"  {t:9.2f} {kept:>4d}/{n_lab:<3d} {noise / len(rows):10.2f} "
                  f"{noise_empty / max(1, len(empty)):24.2f}")
        # The other lever: keep each namespace's top k, above a low floor. The rank
        # order can be right where the absolute score cannot separate anything.
        print(f"\n  {'top k':>5s} {'floor':>6s} {'recall':>8s} {'noise/msg':>10s} "
              f"{'noise on no-memory msgs':>24s}")
        for k_top in (1, 2, 3):
            for floor in (0.0, 0.3, 0.35):
                kept = noise = noise_empty = 0
                for _q, lab, s, ranked in rows:
                    chosen = {key for keys in ranked.values() for key in keys[:k_top]
                              if s[key] >= floor}
                    kept += len(chosen & lab)
                    noise += len(chosen - lab)
                    noise_empty += 0 if lab else len(chosen)
                n_empty = sum(1 for _q, lab, _s, _r in rows if not lab)
                print(f"  {k_top:5d} {floor:6.2f} {kept:>4d}/{n_lab:<3d} {noise / len(rows):10.2f} "
                      f"{noise_empty / max(1, n_empty):24.2f}")
        lat.sort()
        print(f"\n  RetrieveMemoryRecords latency: p50 {lat[len(lat) // 2]:.0f} ms, "
              f"p90 {lat[int(len(lat) * 0.9)]:.0f} ms, n={len(lat)}")
    finally:
        if args.keep:
            print(f"\nkept actor {actor}")
        else:
            out = dp.batch_delete_memory_records(memoryId=MEMORY_ID, records=[
                {"memoryRecordId": rid} for rid in id_to_key])
            print(f"\ndeleted {len(out.get('successfulRecords', []))} records")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
