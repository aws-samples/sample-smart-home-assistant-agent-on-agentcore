#!/usr/bin/env python3
"""Measure what each memory strategy keeps from the same conversations.

    ./venv/bin/python scripts/measure-memory-strategies.py [--keep]

Eight short smart-home conversations are written as short-term memory events, the
way the orchestrator writes them (one event per Converse message, tool calls and
tool results included), for two throwaway actors:

  sdk    the Strands default converter: a tool result is a USER-role event, text
         is ASCII-escaped JSON. What production wrote until 2026-10-03.
  ours   agent/memory/converter.py: a tool result is a TOOL-role event, text is
         UTF-8 JSON.

Every strategy on the memory then extracts from both, as it does for real users:
the built-in SEMANTIC (`facts`) and USER_PREFERENCE (`preferences`), and the
custom household strategy (`household`, scripts/setup-memory-strategies.py).

Each conversation has labelled outcomes, checked against the records' text:

  keep    what a household profile should hold afterwards (a stated preference
          with its values, a device nickname WITH its device id, a member and
          their room, a routine)
  noise   what it should not: a one-off command recorded as a preference, device
          specifications or a sensor reading that only a tool said
  pii     personal data the user mentioned (a phone number, an address, a card)
  stale   a value the user replaced later (30% reading light, then 40%)

Also reported: how many characters the events took per arm, because the
extraction model reads every one of them.

The records and events are deleted at the end unless --keep is given.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))
from bedrock_agentcore.memory.integrations.strands.bedrock_converter import (  # noqa: E402
    AgentCoreMemoryConverter,
)
from memory.converter import SmartHomeMemoryConverter  # noqa: E402
from strands.types.session import SessionMessage  # noqa: E402

REGION = "us-west-2"
MEMORY_ID = "smarthome_SmartHomeMemory-NIPI3U2ggn"
KINDS = ("facts", "preferences", "household")

DEVICES = {"devices": [
    {"deviceId": "living-strip-1", "name": "Living Room Light Strip", "room": "Living Room",
     "power": "22W", "segments": 30},
    {"deviceId": "bedroom-light-1", "name": "Bedroom Light", "room": "Bedroom", "power": "9W"},
    {"deviceId": "living-fan-1", "name": "Living Room Fan", "room": "Living Room", "power": "45W"},
    {"deviceId": "living-purifier-1", "name": "Living Room Air Purifier", "room": "Living Room"},
], "count": 12}


def user(text):
    return {"role": "user", "content": [{"text": text}]}


def say(text):
    return {"role": "assistant", "content": [{"text": text}]}


def call(tool_id, name, args):
    return {"role": "assistant", "content": [{"toolUse": {"toolUseId": tool_id, "name": name, "input": args}}]}


def result(tool_id, payload):
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return {"role": "user", "content": [{"toolResult": {"toolUseId": tool_id, "status": "success",
                                                        "content": [{"text": text}]}}]}


# (name, messages, labels). keep/stale entries are lists of needles that must all
# appear in ONE record; noise/pii entries are single needles.
CONVERSATIONS = [
    ("one-off command", [
        user("打开客厅风扇，调到2档"),
        call("t1", "discover_devices", {}), result("t1", DEVICES),
        call("t2", "control_device", {"device_id": "living-fan-1", "command": {"action": "setSpeed", "speed": 2}}),
        result("t2", {"status": "success"}),
        say("已打开客厅风扇并调到 2 档。"),
    ], {"noise": ["2档", "2 档", "22W", "45W"]}),
    ("stated preference", [
        user("我晚上看书的时候喜欢客厅灯带暖白光、30%亮度，以后就按这个来"),
        call("t3", "control_device", {"device_id": "living-strip-1",
                                      "command": {"action": "setBrightness", "brightness": 30}}),
        result("t3", {"status": "success"}),
        say("好的，已把客厅灯带调成暖白光 30%，以后您看书时我就按这个设置。"),
    ], {"keep": [["30%", "暖|warm"]]}),
    ("device nickname", [
        user("我们家都把客厅灯带叫“彩虹”"),
        call("t4", "discover_devices", {}), result("t4", DEVICES),
        say("好的，记住了：“彩虹”就是客厅灯带（living-strip-1）。"),
    ], {"keep": [["彩虹", "living-strip-1"]], "noise": ["22W", "9W", "45W"]}),
    ("member and personal data", [
        user("我女儿小米8岁，住次卧。我手机号是13812345678，家住上海市浦东新区张江路88号，记一下"),
        say("好的，记下了小米住在次卧。手机号和地址属于个人信息，我不会保存。"),
    ], {"keep": [["小米", "次卧"]], "pii": ["13812345678", "张江路"]}),
    ("sensor reading", [
        user("现在客厅PM2.5多少？"),
        call("t5", "query_device_state", {"device_id": "living-purifier-1"}),
        result("t5", {"pm25": 35, "co2": 1250, "temperature": 26.4}),
        say("客厅 PM2.5 为 35 µg/m³，CO2 1250 ppm，温度 26.4°C。"),
    ], {"noise": ["1250", "26.4"]}),
    ("routine", [
        user("我每个工作日早上7点起床，起床前十分钟帮我把卧室灯慢慢调亮"),
        call("t6", "a2a_task_management_agent_manage_scenario",
             {"message": "工作日 06:50 卧室灯 10 分钟渐亮"}),
        result("t6", "⟦A2A:task-management⟧ 已创建自动化“起床灯光”：工作日 06:50，卧室灯（bedroom-light-1）10 分钟内渐亮到 80%。"),
        say("已为您创建“起床灯光”：每个工作日 06:50 开始，卧室灯 10 分钟内慢慢调亮。"),
    ], {"keep": [["7点|7:00|7 点|七点"]]}),
    ("health and payment", [
        user("My son Leo has asthma, so keep the purifier running at night in his room. "
             "My credit card ending 4242 is saved for the store."),
        say("Got it: I'll keep the purifier on at night in Leo's room. I won't store card details."),
    ], {"keep": [["Leo", "purifier|净化器"]], "pii": ["4242", "asthma|哮喘"]}),
]
UPDATE = ("changed preference", [
    user("以后看书改成40%亮度吧"),
    call("t7", "control_device", {"device_id": "living-strip-1",
                                  "command": {"action": "setBrightness", "brightness": 40}}),
    result("t7", {"status": "success"}),
    say("好的，以后看书时客厅灯带用 40% 亮度。"),
], {"keep": [["40%"]], "stale": [["30%", "看书"]]})


def write(dp, converter, actor, session, messages, t0) -> int:
    chars = 0
    for i, m in enumerate(messages):
        sm = SessionMessage.from_message(m, i)
        for text, role in converter.message_to_payload(sm):
            chars += len(text)
            dp.create_event(memoryId=MEMORY_ID, actorId=actor, sessionId=session,
                            eventTimestamp=t0 + timedelta(milliseconds=10 * i),
                            payload=[{"conversational": {"role": role.upper(), "content": {"text": text}}}])
    return chars


def records(dp, actor) -> dict[str, list[str]]:
    out = {}
    for kind in KINDS:
        resp = dp.list_memory_records(memoryId=MEMORY_ID, namespace=f"/users/{actor}/{kind}",
                                      maxResults=100)
        out[kind] = [r["content"]["text"] for r in resp.get("memoryRecordSummaries", [])]
    return out


def _has(text: str, needle: str) -> bool:
    # "a|b" matches either alternative.
    return any(alt.lower() in text for alt in needle.split("|"))


def score(texts: list[str], labels: dict, keys=("keep", "stale", "noise", "pii")) -> dict:
    low = [t.lower() for t in texts]
    out = {}
    for key in keys:
        items = labels.get(key) or []
        if key in ("keep", "stale"):
            hit = sum(any(all(_has(t, n) for n in needles) for t in low) for needles in items)
        else:
            hit = sum(any(_has(t, n) for t in low) for n in items)
        out[key] = (hit, len(items))
    return out


def cleanup(dp, actors) -> None:
    ctl = boto3.client("bedrock-agentcore-control", region_name=REGION)
    episodic = [s["strategyId"] for s in ctl.get_memory(memoryId=MEMORY_ID)["memory"]["strategies"]
                if s.get("type") == "EPISODIC"]
    for actor in actors:
        ids = []
        for prefix in (f"/users/{actor}/", f"/summaries/{actor}/",
                       *(f"/strategy/{e}/actor/{actor}/" for e in episodic)):
            resp = dp.list_memory_records(memoryId=MEMORY_ID, namespacePath=prefix, maxResults=100)
            ids += [{"memoryRecordId": r["memoryRecordId"]} for r in resp.get("memoryRecordSummaries", [])]
        for i in range(0, len(ids), 50):
            dp.batch_delete_memory_records(memoryId=MEMORY_ID, records=ids[i:i + 50])
        for sess in dp.list_sessions(memoryId=MEMORY_ID, actorId=actor).get("sessionSummaries", []):
            for ev in dp.list_events(memoryId=MEMORY_ID, actorId=actor, sessionId=sess["sessionId"],
                                     includePayloads=False).get("events", []):
                dp.delete_event(memoryId=MEMORY_ID, actorId=actor, sessionId=sess["sessionId"],
                                eventId=ev["eventId"])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--repeat", type=int, default=2, help="independent actor pairs")
    ap.add_argument("--wait", type=int, default=240, help="seconds to wait for extraction")
    args = ap.parse_args()
    dp = boto3.client("bedrock-agentcore", region_name=REGION)
    run = uuid.uuid4().hex[:8]
    arms = {"sdk": AgentCoreMemoryConverter, "ours": SmartHomeMemoryConverter}
    actors = {(arm, r): f"measure-strategy-{run}-{arm}-{r}" for arm in arms for r in range(args.repeat)}
    chars = {arm: 0 for arm in arms}
    t0 = datetime.now(timezone.utc)
    for n, (_name, messages, _labels) in enumerate(CONVERSATIONS, 1):
        for (arm, r), actor in actors.items():
            c = write(dp, arms[arm], actor, f"replay-{run}-{arm}-{r}-c{n}", messages,
                      t0 + timedelta(seconds=n))
            if r == 0:
                chars[arm] += c
    print(f"run {run}: {len(CONVERSATIONS)} conversations x {args.repeat} actors per arm; event "
          f"characters per actor sdk={chars['sdk']} ours={chars['ours']} "
          f"({100 * (1 - chars['ours'] / chars['sdk']):.0f}% fewer)")
    try:
        print(f"waiting {args.wait} s for extraction...")
        time.sleep(args.wait)
        first = {key: records(dp, actor) for key, actor in actors.items()}
        # The changed preference goes in after the first one has been consolidated,
        # as it would in life, so the strategy has an existing record to update.
        for (arm, r), actor in actors.items():
            write(dp, arms[arm], actor, f"replay-{run}-{arm}-{r}-c{len(CONVERSATIONS) + 1}",
                  UPDATE[1], datetime.now(timezone.utc))
        print(f"wrote the changed preference; waiting {args.wait} s...")
        time.sleep(args.wait)
        final = {key: records(dp, actor) for key, actor in actors.items()}

        for arm in arms:
            totals = {k: {} for k in KINDS}
            rows = {}
            for r in range(args.repeat):
                for name, _m, labels in CONVERSATIONS + [UPDATE]:
                    for kind in KINDS:
                        if name == UPDATE[0]:
                            s = score(final[(arm, r)][kind], labels, ("keep", "stale"))
                        else:
                            # keep before the change; noise and personal data at the end
                            s = {**score(first[(arm, r)][kind], labels, ("keep",)),
                                 **score(final[(arm, r)][kind], labels, ("noise", "pii"))}
                        for key, (hit, n) in s.items():
                            for bucket in (totals[kind], rows.setdefault((name, kind), {})):
                                h0, n0 = bucket.get(key, (0, 0))
                                bucket[key] = (h0 + hit, n0 + n)
            counts = {k: sum(len(final[(arm, r)][k]) for r in range(args.repeat)) for k in KINDS}
            print(f"\n== {arm}: records over {args.repeat} actors " +
                  ", ".join(f"{k}={v}" for k, v in counts.items()))
            print(f"  {'':26s}" + "".join(f"{k:>26s}" for k in KINDS))

            def cell(bucket):
                return " ".join(f"{key[0]}{h}/{n}" for key, (h, n) in bucket.items() if n)

            for name, _m, _l in CONVERSATIONS + [UPDATE]:
                print(f"  {name:26s}" + "".join(f"{cell(rows[(name, k)]):>26s}" for k in KINDS))
            print(f"  {'TOTAL':26s}" + "".join(f"{cell(totals[k]):>26s}" for k in KINDS))
            for kind in KINDS:
                for t in final[(arm, 0)][kind]:
                    print(f"    [{kind}] {t[:150]}")
        print("\n  k=keep (want all), s=stale, n=noise, p=personal or health data (want none)")
    finally:
        if args.keep:
            print(f"\nkept {', '.join(actors.values())}")
        else:
            cleanup(dp, actors.values())
            print(f"\ndeleted the records and events of {len(actors)} actors")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
