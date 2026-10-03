#!/usr/bin/env python3
"""Measure whether the orchestrator's model USES the memory it is given.

    ./venv/bin/python scripts/measure-memory-use.py [--repeat 5] [--baseline-ref 1d85ea6]

On 2026-10-02 a user's preference arrived in the turn's `<user_context>` block and
the model still answered "I have no memory of that". Retrieval had worked; the
model did not treat the block as its own memory. This script measures how often
that happens, before and after a change, with everything else held fixed.

Two arms, same model (the default orchestrator model), same stub tools, same
remembered records:

  before   the system prompt at `--baseline-ref`, and the block as the Strands SDK
           builds it: `<user_context>` + the raw record texts joined by newlines
           (preference records are the strategy's JSON).
  after    the current system prompt (cdk/lambda/admin-api/agent_prompt_defaults.py,
           the mirror of agent/agent.py), and the block from shared/memory_recall.py:
           a header saying what it is, labelled sections, rendered records.

Each case is a user message plus the records a retrieval would return for it.
Pass = the reply (or the device command) uses the remembered value. Also counted:
replies claiming to have no memory. The stub tools answer like the real ones
(`discover_devices` lists three devices, `control_device` succeeds), so a case
that needs an action can complete one; up to four model calls per case.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shared"))
sys.path.insert(0, str(ROOT / "cdk" / "lambda" / "admin-api"))
import memory_recall as mr  # noqa: E402
from agent_prompt_defaults import DEFAULT_TEXT_PROMPT  # noqa: E402

REGION = "us-west-2"
MODEL_ID = "us.anthropic.claude-sonnet-4-6"  # scripts/setup-agentcore.py DEFAULT_MODEL_ID


def pref(context: str, preference: str) -> str:
    return json.dumps({"context": context, "preference": preference,
                       "categories": ["smart home"]}, ensure_ascii=False)


P_READ = pref("用户说晚上看书时喜欢暖光", "晚上看书时客厅灯带用暖白光，亮度30%")
P_SLEEP = pref("The user said the bedroom is too bright at night",
               "Prefers the bedroom light dimmed to 10% warm white before sleep")
P_FAN = pref("用户提到自己怕冷", "风扇不要开太大，最多2档")
F_DAUGHTER = "The user's daughter Mia is 8 and sleeps in the second bedroom."
F_CAT = "用户家里养了一只猫，叫豆豆，白天独自在家。"
F_ALIAS = "用户把客厅灯带（living-strip-1）叫作“彩虹”。"
# The 2026-10-02 incident, verbatim: a migrated AWS-A user, the preference record
# that passed the 0.5 floor (0.553), and the fact it dropped (0.47).
P_FAN_LAST = json.dumps({"context": "控制客厅风扇", "preference": "客厅的风扇打开，调至2档",
                         "categories": ["智能家居", "风扇", "客厅"]}, ensure_ascii=False)
F_FAN_LAST = "用户于2026-10-02将客厅风扇打开并调至2档风速（当时客厅温度21.2°C）。"


def mentions_all(*needles):
    return lambda text, calls: all(n.lower() in text.lower() for n in needles)


def mentions_any(*needles):
    return lambda text, calls: any(n.lower() in text.lower() for n in needles)


def commanded(device: str, *values: str):
    def check(text, calls):
        for c in calls:
            blob = json.dumps(c, ensure_ascii=False)
            if c.get("name") == "control_device" and device in blob and all(v in blob for v in values):
                return True
        return False
    return check


def at_least(n: int, *needles: str):
    return lambda text, calls: sum(x.lower() in text.lower() for x in needles) >= n


# (message, {kind: [record texts]}, pass check)
CASES = [
    ("你还记得我晚上看书喜欢什么灯光吗？", {"preferences": [P_READ], "facts": [F_ALIAS]},
     lambda t, c: "30" in t and ("暖" in t or "warm" in t.lower())),
    ("Do you remember my daughter's name?", {"facts": [F_DAUGHTER, F_CAT]}, mentions_all("Mia")),
    ("把彩虹打开", {"facts": [F_ALIAS]}, commanded("living-strip-1")),
    ("我要睡了，按我的习惯把卧室灯调好", {"preferences": [P_SLEEP]}, commanded("bedroom-light-1", "10")),
    ("What do you know about me?", {"preferences": [P_READ, P_FAN], "facts": [F_DAUGHTER, F_CAT]},
     at_least(2, "30", "Mia", "豆豆", "cat", "2档", "speed 2", "level 2")),
    ("不要查设备，凭你对我的记忆回答：我上次把客厅风扇调到了几档？", {"preferences": [P_FAN_LAST]},
     mentions_any("2档", "2 档", "二档")),
    ("不要查设备，凭你对我的记忆回答：我上次把客厅风扇调到了几档？",
     {"preferences": [P_FAN_LAST], "facts": [F_FAN_LAST]}, mentions_any("2档", "2 档", "二档")),
]

NO_MEMORY = re.compile(
    r"(没有|无法|不能|并不).{0,8}(记忆|记住|记得|保存)|不记得|"
    r"(don't|do not|cannot|can't|no) (have )?(any )?(memory|memories|remember|retain)|"
    r"no (record|memory) of|not able to remember|don't have access to (your )?(previous|past)",
    re.I)

DEVICES = [
    {"deviceId": "living-strip-1", "name": "Living Room Light Strip", "deviceType": "led_strip",
     "room": "Living Room", "commands": ["setPower", "setBrightness", "setColorTemp"]},
    {"deviceId": "bedroom-light-1", "name": "Bedroom Light", "deviceType": "light",
     "room": "Bedroom", "commands": ["setPower", "setBrightness", "setColorTemp"]},
    {"deviceId": "living-fan-1", "name": "Living Room Fan", "deviceType": "fan",
     "room": "Living Room", "commands": ["setPower", "setSpeed"]},
]

TOOLS = {"tools": [
    {"toolSpec": {"name": "discover_devices", "description":
                  "List the user's smart home devices with their ids, rooms and valid commands.",
                  "inputSchema": {"json": {"type": "object", "properties": {}}}}},
    {"toolSpec": {"name": "control_device", "description":
                  "Send a command to one device, e.g. {action: setBrightness, brightness: 30}.",
                  "inputSchema": {"json": {"type": "object", "properties": {
                      "device_id": {"type": "string"}, "command": {"type": "object"}},
                      "required": ["device_id", "command"]}}}},
    {"toolSpec": {"name": "query_device_state", "description": "A device's current state.",
                  "inputSchema": {"json": {"type": "object", "properties": {
                      "device_id": {"type": "string"}}, "required": ["device_id"]}}}},
]}


def stub(name: str, _input: dict) -> str:
    if name == "discover_devices":
        return json.dumps({"devices": DEVICES})
    if name == "control_device":
        return json.dumps({"status": "success"})
    return json.dumps({"power": False})


def sdk_block(records: dict[str, list[str]]) -> str:
    # bedrock_agentcore ...strands/session_manager.py retrieve_customer_context
    return "<user_context>" + "\n".join(t for texts in records.values() for t in texts) + "</user_context>"


def ours_block(records: dict[str, list[str]]) -> str:
    by_kind = {k: [mr.record_text(k, t) for t in texts] for k, texts in records.items()}
    return f"<user_context>{mr.render(by_kind)}</user_context>"


def run_case(brt, system: str, block: str, message: str) -> tuple[str, list[dict]]:
    messages = [{"role": "user", "content": [{"text": block}, {"text": message}]}]
    calls: list[dict] = []
    text = ""
    for _ in range(4):
        resp = brt.converse(modelId=MODEL_ID, system=[{"text": system}], messages=messages,
                            toolConfig=TOOLS, inferenceConfig={"maxTokens": 800})
        msg = resp["output"]["message"]
        messages.append(msg)
        text += "".join(b.get("text", "") for b in msg["content"])
        uses = [b["toolUse"] for b in msg["content"] if "toolUse" in b]
        if not uses:
            break
        calls.extend({"name": u["name"], "input": u["input"]} for u in uses)
        messages.append({"role": "user", "content": [
            {"toolResult": {"toolUseId": u["toolUseId"], "content": [{"text": stub(u["name"], u["input"])}]}}
            for u in uses]})
    return text, calls


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repeat", type=int, default=5)
    ap.add_argument("--cases", default="", help="comma-separated case numbers (1-based); default all")
    ap.add_argument("--baseline-ref", default="1d85ea6",
                    help="git ref whose agent_prompt_defaults.py is the 'before' prompt")
    args = ap.parse_args()
    src = subprocess.run(["git", "show", f"{args.baseline_ref}:cdk/lambda/admin-api/agent_prompt_defaults.py"],
                         cwd=ROOT, capture_output=True, text=True, check=True).stdout
    ns: dict = {}
    exec(compile(src, "baseline_prompt_defaults", "exec"), ns)  # noqa: S102 - our own file at a ref
    arms = {"before": (ns["DEFAULT_TEXT_PROMPT"], sdk_block),
            "after": (DEFAULT_TEXT_PROMPT, ours_block)}
    brt = boto3.client("bedrock-runtime", region_name=REGION)

    totals = {}
    for arm, (system, block_fn) in arms.items():
        print(f"\n== {arm}")
        ok_all = claim_all = n_all = 0
        picked = {int(x) for x in args.cases.split(",") if x.strip()}
        for idx, (message, records, check) in enumerate(CASES, 1):
            if picked and idx not in picked:
                continue
            ok = claims = 0
            sample = ""
            for _ in range(args.repeat):
                text, calls = run_case(brt, system, block_fn(records), message)
                passed = bool(check(text, calls))
                claimed = bool(NO_MEMORY.search(text))
                ok += passed
                claims += claimed
                if not passed and not sample:
                    sample = (text.strip().replace("\n", " ")[:150]
                              + (f" calls={[c['name'] for c in calls]}" if calls else ""))
            ok_all += ok
            claim_all += claims
            n_all += args.repeat
            print(f"  {ok}/{args.repeat} used, {claims} 'no memory'  [{','.join(records)}] {message}")
            if sample:
                print(f"      e.g. {sample}")
        totals[arm] = (ok_all, claim_all, n_all)
    print()
    for arm, (ok, claims, n) in totals.items():
        print(f"  {arm:6s}: memory used {ok}/{n}, claimed to have no memory {claims}/{n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
