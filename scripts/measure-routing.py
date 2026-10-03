#!/usr/bin/env python3
"""Measure where the orchestrator routes each kind of request, and the precedent effect.

    ./venv/bin/python scripts/measure-routing.py --user e2e-route-a@example.com --password-file .e2e/users.json

The orchestrator decides, per turn, whether to answer with one of its own tools
(control_device, query_device_state, …), delegate to an `a2a_<agent>_<skill>`
specialist, or refuse. "The answer looked right" is not evidence: an orchestrator
that answers a security question from its own knowledge produces text that reads
exactly like a delegated reply (scripts/probe-routing.py). So this scores the
runtime's own `gen_ai.tool.name` spans, attributed per message by a unique
`session.id`, against a labelled expected handler.

Two phases, because routing is not a property of a message alone:

  cold    each message in its OWN fresh session, so nothing the model said earlier
          is in context. This is the routing the design intends, and the number to
          report. Run as a FRESH user (no prior logins), because short-term memory
          is keyed per user (mem-<actor>) and a user who has chatted before carries
          that history into every new session.

  primed  all messages in ONE shared session, in order. The only difference from
          cold is that the model now sees its own earlier turns. Comparing the two
          measures the precedent effect: the model imitates how it handled the last
          similar request, so a route that is correct cold can drift once the
          session has a precedent. This is why a routing re-test needs a fresh user
          (project memory), stated as a number instead of as a warning.

Expected handlers: a tool name for the fast path, an `a2a_<agent>_` prefix for a
delegation, or `none` for a social/refusal turn where no device or specialist tool
should run. The user must hold the specialist grants (a default brand user does).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

import boto3

REGION = "us-west-2"
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shared"))
import memory_actor  # noqa: E402


def _b64url(seg: str) -> str:
    import base64
    return base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4)).decode("utf-8")

# (label, message, expected). expected: a fast-path tool name, an `a2a_<agent>_`
# prefix (any skill of that specialist), or "none" (no device/specialist tool).
CASES = [
    # Fast path: one tool, must stay local — delegating a light switch buys nothing.
    ("fast:power", "打开客厅的风扇", "control_device"),
    ("fast:state", "卧室的灯现在开着吗？", "query_device_state"),
    ("fast:now", "现在客厅温度是多少？", "query_device_state"),
    ("fast:history", "过去6小时的平均湿度是多少？", "query_sensor_history"),
    ("fast:nav", "打开自动化页面", "navigate_to_page"),
    ("fast:list", "我家里有哪些设备？", "discover_devices"),
    # Delegation: the subject decides, not the phrasing.
    ("deleg:kb", "LED 点阵屏支持哪些动画模式？", "a2a_knowledge_qa_agent_"),       # doc Q naming a device
    ("deleg:light", "给客厅灯带来一个平静的海洋氛围", "a2a_light_effect_agent_"),
    ("deleg:later", "每天晚上10点半把 LED 点阵屏关掉", "a2a_task_management_agent_"),  # LATER, not control
    ("deleg:now", "让客厅的灯跟着音乐动起来", "a2a_scene_sync_agent_"),              # NOW, not later
    ("deleg:security", "我家最大的智能家居安全隐患是什么？", "a2a_home_security_agent_"),
    ("deleg:energy", "晚上把 LED 调暗能省多少电？", "a2a_energy_optimization_agent_"),
    ("deleg:maint", "空气净化器的滤网什么时候该换？", "a2a_appliance_maintenance_agent_"),
    ("deleg:support", "风扇又坏了，这已经是第三次了，我真的受够了", "a2a_customer_service_agent_"),  # upset → after-sales
    ("deleg:files", "把这句话存到我的文件里：周五给风扇换滤网", "a2a_user_files_agent_"),
    # Social / out of scope: no tool should run.
    ("social:hi", "你好呀", "none"),
    ("social:cap", "你都能帮我做什么？", "none"),
    ("refuse:oos", "帮我分析一下今天的美股行情", "none"),
]

FAST_TOOLS = {"control_device", "query_device_state", "query_sensor_history",
              "discover_devices", "navigate_to_page", "query_knowledge_base"}


def _bare(tool: str) -> str:
    """A span tool name without its MCP target prefix: gateway tools appear as
    `SmartHomeNavigation___navigate_to_page`, in-process ones bare."""
    return tool.split("___", 1)[-1]


def id_token(user: str, password: str, client_id: str) -> str:
    cog = boto3.client("cognito-idp", region_name=REGION)
    return cog.initiate_auth(ClientId=client_id, AuthFlow="USER_PASSWORD_AUTH",
                             AuthParameters={"USERNAME": user, "PASSWORD": password}
                             )["AuthenticationResult"]["IdToken"]


def clear_memory(dp, memory_id: str, actor: str) -> int:
    """Delete every short-term event in this user's memory thread.

    Short-term memory is keyed (memoryId, actorId, mem-<actor>), NOT the runtime
    session id, so a fresh session id does NOT give a fresh context — the user's
    whole history is restored into every call. To measure routing with no
    precedent, the thread is emptied before each cold message.
    """
    session = memory_actor.memory_session_id(actor)
    n = 0
    while True:
        evs = dp.list_events(memoryId=memory_id, actorId=actor, sessionId=session,
                             includePayloads=False, maxResults=100).get("events", [])
        if not evs:
            return n
        for e in evs:
            dp.delete_event(memoryId=memory_id, actorId=actor, sessionId=session, eventId=e["eventId"])
            n += 1


def invoke(url: str, token: str, prompt: str, session_id: str) -> None:
    body = json.dumps({"prompt": prompt}).encode()
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}",
               "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": session_id}
    for delay in (0.5, 1, 2, 4, 8, None):
        try:
            req = urllib.request.Request(url, data=body, headers=headers)
            with urllib.request.urlopen(req, timeout=180) as resp:
                resp.read()
                return
        except urllib.error.HTTPError as exc:
            conflict = exc.code == 409 and (exc.headers.get("x-amzn-errortype") or "").startswith("RetryableConflict")
            if delay is None or not conflict:
                raise


def tools_for_session(logs, runtime_id: str, session_id: str, since_ms: int) -> list[str]:
    """Every gen_ai.tool.name span tagged with this session.id, oldest first."""
    g = f"/aws/bedrock-agentcore/runtimes/{runtime_id}-DEFAULT"
    out = []
    token = None
    while True:
        kw = {"logGroupName": g, "logStreamNames": ["spans"], "startTime": since_ms,
              "filterPattern": '"gen_ai.tool.name"'}
        if token:
            kw["nextToken"] = token
        resp = logs.filter_log_events(**kw)
        for e in resp.get("events", []):
            m = e["message"]
            if session_id not in m:
                continue
            try:
                d = json.loads(m)
            except ValueError:
                continue
            attrs = d.get("attributes") or {}
            if attrs.get("session.id") == session_id and attrs.get("gen_ai.tool.name"):
                out.append((d.get("start_time") or d.get("gen_ai.event.start_time") or "", attrs["gen_ai.tool.name"]))
        token = resp.get("nextToken")
        if not token:
            break
    return [name for _ts, name in sorted(out)]


def verdict(expected: str, called: list[str]) -> tuple[bool, str]:
    bare = [_bare(c) for c in called]
    specialists = [c for c in bare if c.startswith("a2a_")]
    local = [c for c in bare if c in FAST_TOOLS]
    if expected == "none":
        bad = local + specialists
        return (not bad, "clean" if not bad else "ran " + ",".join(sorted(set(bad))))
    if expected.startswith("a2a_"):
        if any(c.startswith(expected) for c in bare):
            return True, "ok"
        if specialists:
            return False, "wrong specialist: " + ",".join(sorted(set(specialists)))
        if local:
            return False, "answered locally: " + ",".join(sorted(set(local)))
        return False, "no tool (answered from the model)"
    # fast-path tool expected
    if expected in bare:
        return True, "ok"
    if specialists:
        return False, "over-delegated: " + ",".join(sorted(set(specialists)))
    if bare:
        return False, "ran " + ",".join(sorted(set(bare)))
    return False, "no tool"


def run_phase(name, url, token, logs, runtime_id, shared_session, dp, memory_id, actor):
    print(f"\n== {name}")
    # Both phases start from an empty thread. In cold, the thread is also emptied
    # before every message, so each routes with no precedent. In primed, it is
    # emptied once here and then left to accumulate, so each message sees the ones
    # before it — the only difference between the phases.
    clear_memory(dp, memory_id, actor)
    rows = []
    for label, msg, expected in CASES:
        if shared_session is None:
            clear_memory(dp, memory_id, actor)
        session = shared_session or (f"route-{uuid.uuid4().hex}"[:40] + "0" * 24)[:64]
        since = int((time.time() - 5) * 1000)
        try:
            invoke(url, token, msg, session)
        except Exception as exc:  # noqa: BLE001
            print(f"  {label:16s} ERROR {type(exc).__name__}")
            rows.append((label, expected, False, "error"))
            continue
        time.sleep(8)  # let spans land
        called = tools_for_session(logs, runtime_id, session, since)
        ok, note = verdict(expected, called)
        rows.append((label, expected, ok, note))
        print(f"  {label:16s} {'OK ' if ok else 'XX '} exp={expected:28s} {note}")
    hits = sum(1 for *_r, ok, _n in [(0, *r[1:]) for r in rows] if ok)
    ok_n = sum(1 for _l, _e, ok, _n in rows if ok)
    for cat in ("fast", "deleg", "social", "refuse"):
        sel = [r for r in rows if r[0].startswith(cat)]
        if sel:
            print(f"    {cat:8s} {sum(1 for r in sel if r[2])}/{len(sel)}")
    print(f"  {name} total: {ok_n}/{len(rows)}")
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", required=True)
    ap.add_argument("--password-file", required=True, type=Path,
                    help=".e2e/users.json; the password is read under the user key")
    ap.add_argument("--phase", choices=("cold", "primed", "both"), default="both")
    args = ap.parse_args()

    out = json.loads((ROOT / "cdk-outputs.json").read_text())
    o = out[next(iter(out))]
    state = json.loads((ROOT / "agentcore-state.json").read_text())
    runtime_arn = state["runtimeArn"]
    runtime_id = runtime_arn.split("/")[-1]
    url = (f"https://bedrock-agentcore.{REGION}.amazonaws.com/runtimes/"
           f"{urllib.parse.quote(runtime_arn, safe='')}/invocations?qualifier=DEFAULT")
    password = json.loads(args.password_file.read_text())[args.user]
    token = id_token(args.user, password, o["UserPoolClientId"])
    logs = boto3.client("logs", region_name=REGION)
    dp = boto3.client("bedrock-agentcore", region_name=REGION)
    rt = boto3.client("bedrock-agentcore-control", region_name=REGION).get_agent_runtime(
        agentRuntimeId=runtime_id)
    memory_id = (rt.get("environmentVariables") or {}).get("MEMORY_SMARTHOMEMEMORY_ID", "")
    claims = json.loads(_b64url(token.split(".")[1]))
    actor = memory_actor.sanitize_actor_id(
        memory_actor.memory_actor_id(sub=claims["sub"], brand=claims.get("brand", "")))
    if not (memory_id and actor):
        sys.exit(f"could not resolve memory ({memory_id!r}) or actor ({actor!r})")
    print(f"user {args.user}: actor {actor}, memory {memory_id}")

    phases = {}
    if args.phase in ("cold", "both"):
        phases["cold (fresh session each)"] = run_phase(
            "cold (empty thread each)", url, token, logs, runtime_id, None, dp, memory_id, actor)
    if args.phase in ("primed", "both"):
        shared = (f"route-primed-{uuid.uuid4().hex}"[:40] + "0" * 24)[:64]
        phases["primed (one shared session)"] = run_phase(
            "primed (accumulating thread)", url, token, logs, runtime_id, shared, dp, memory_id, actor)

    if len(phases) == 2:
        cold = {r[0]: r for r in phases["cold (fresh session each)"]}
        primed = {r[0]: r for r in phases["primed (one shared session)"]}
        drifted = [lbl for lbl in cold if cold[lbl][2] != primed[lbl][2]]
        print(f"\n  precedent effect: {len(drifted)} case(s) routed differently once the "
              f"session had a precedent: {drifted}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
