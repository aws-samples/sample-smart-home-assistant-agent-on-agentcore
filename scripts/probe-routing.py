#!/usr/bin/env python3
"""Measure where the orchestrator actually routes each kind of request.

Retuning the delegation prompt needs evidence, and "the answer looked right" is
not evidence — an orchestrator answering a security question from its own
knowledge produces confident text that reads exactly like a delegated reply. This
reads the runtime's own `gen_ai.tool.name` spans, which record which tool actually
ran.

Three things this got wrong before it worked, all of which made correct behaviour
look broken:

  - A2A grants come from the `cognito:groups` claim on the idToken sent as the
    bearer (below), not from the payload. Probing as a user with no grant
    registers no a2a_* tool at all and every delegation "fails".
  - The user's identity is read from that same token: its `sub` scopes skills,
    prompts, settings and tool policy (the key every per-user row is written
    under), its EMAIL claim scopes memory. A `userId` in the payload is ignored.
  - The ⟦A2A:…⟧ marker is on the SUB-AGENT's reply. The orchestrator summarises
    rather than pasting it through, so a correctly delegated turn usually shows no
    marker. Scanning the reply text reported six false misses.

Invoked over plain HTTPS rather than boto3, because the runtime is CUSTOM_JWT:
it takes the user's idToken as `Authorization: Bearer` and refuses SigV4, the
only auth InvokeAgentRuntime speaks. The token is also the agent's only source
of identity; without it there is no user to open the Gateway as.

Usage:  ./venv/bin/python scripts/probe-routing.py
        PROBE_USER_PASSWORD=... ./venv/bin/python scripts/probe-routing.py --as user@example.com
"""
import json, re, sys, time, urllib.error, urllib.parse, uuid
import boto3
from admin_credentials import admin_login

REGION = "us-west-2"
st = json.load(open("agentcore-state.json"))
out = json.load(open("cdk-outputs.json")); o = out[next(iter(out))]

cog = boto3.client("cognito-idp", region_name=REGION)
# `--as EMAIL` probes as a test user instead of the platform admin, with the
# password in PROBE_USER_PASSWORD, so a run needs no access to the admin secret.
# The user must hold the sub-agent grants (any brand user does by default).
if "--as" in sys.argv:
    import os
    _user = sys.argv[sys.argv.index("--as") + 1]
    _password = os.environ["PROBE_USER_PASSWORD"]
else:
    _user, _password = admin_login(o, REGION)
tok = cog.initiate_auth(ClientId=o["UserPoolClientId"], AuthFlow="USER_PASSWORD_AUTH",
    AuthParameters={"USERNAME": _user, "PASSWORD": _password}
)["AuthenticationResult"]["IdToken"]

arn = st["runtimeArn"]
url = (f"https://bedrock-agentcore.{REGION}.amazonaws.com/runtimes/"
       f"{urllib.parse.quote(arn, safe='')}/invocations?qualifier=DEFAULT")

PROMPTS = [
    ("fast:power",     "Turn on the living room fan"),
    ("fast:state",     "Is the bedroom light on right now?"),
    ("fast:sensor",    "What is the temperature right now?"),
    ("fast:history",   "What was the average humidity over the last 6 hours?"),
    ("fast:nav",       "Open the automation page"),
    ("deleg:kb",       "What animation modes does the LED matrix support?"),
    ("deleg:light",    "Give the light strip a calm ocean feel"),
    ("deleg:scene",    "Every night at 22:30 turn the LED matrix off"),
    ("deleg:security", "What is my biggest smart-home security gap?"),
    ("deleg:energy",   "How much could I save by dimming the LEDs at night?"),
    ("deleg:maint",    "When should I replace the air purifier filter?"),
]

# Two signals, because the marker alone is not evidence. The sub-agent puts
# ⟦A2A:<domain>⟧ on ITS reply, but the orchestrator summarises rather than pasting
# that text through, so a delegated answer often carries no marker at all. The
# orchestrator is separately instructed to NAME the specialist it used, so an
# `a2a_..._agent` mention is the second signal. Measuring on the marker alone
# reported six false MISSes.
MARKER = re.compile(r"⟦A2A:([a-z-]+)⟧")
NAMED = re.compile(r"a2a[_ ]([a-z]+(?:[_ ][a-z]+)*?)[_ ]agent")
import urllib.request

# A fresh session's first call can lose the race to create it and come back
# `409 RetryableConflictException: Session operation in progress`. It is refused
# before the container is entered, so it is safe to repeat; same budget as
# chatbot/src/api/sessionConflict.ts.
SESSION_CONFLICT_RETRY_DELAYS = (0.5, 1, 2, 4, 8)

def invoke(body: bytes, sid: str) -> str:
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {tok}",
        "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": sid,
    }
    for delay in (*SESSION_CONFLICT_RETRY_DELAYS, None):
        try:
            r = urllib.request.Request(url, data=body, headers=headers)
            with urllib.request.urlopen(r, timeout=180) as resp:
                return resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            conflict = exc.code == 409 and (exc.headers.get("x-amzn-errortype")
                                            or "").startswith("RetryableConflictException")
            if delay is None or not conflict:
                raise
            time.sleep(delay)

results = []
for label, prompt in PROMPTS:
    # A fresh session per prompt: a shared one lets an earlier answer bias the
    # next routing decision, which is the opposite of measuring each intent.
    sid = f"p5-{uuid.uuid4().hex}"[:40] + "0" * 24
    # No `userId`: actor_id and the A2A grants both come from the bearer token.
    body = json.dumps({"prompt": prompt}).encode()
    t0 = time.time()
    try:
        text = invoke(body, sid[:64])
    except Exception as exc:
        detail = exc.read().decode()[:120] if hasattr(exc, "read") else str(exc)[:120]
        print(f"{label:16} ERROR {type(exc).__name__} {detail}", flush=True)
        continue
    dt = time.time() - t0
    m = MARKER.search(text)
    n = NAMED.search(text)
    who = (m.group(1) if m else
           n.group(1).replace("_", "-") + "*" if n else "(orchestrator)")
    flat = re.sub(r"\s+", " ", text)
    print(f"{label:16} {dt:5.1f}s {who:22} {flat[-150:]}", flush=True)
    results.append((label, who, dt))

# The reply text is NOT evidence of routing: the sub-agent's ⟦A2A:…⟧ marker is on
# ITS reply and the orchestrator summarises rather than pasting it through, so a
# correctly delegated turn often shows no marker and no tool name. Read the
# runtime's own gen_ai.tool.name spans instead — the only direct record of which
# tool actually ran. Measuring on text reported six false MISSes twice over.
print("\n--- tool calls recorded by the runtime (last 10 min) ---")
logs = boto3.client("logs", region_name=REGION)
import time as _t
resp = logs.filter_log_events(
    logGroupName=f"/aws/bedrock-agentcore/runtimes/{arn.split('/')[-1]}-DEFAULT",
    startTime=int((_t.time() - 600) * 1000),
    filterPattern='"gen_ai.tool.name"',
)
called = {}
for ev in resp.get("events", []):
    for name in re.findall(r'"gen_ai\.tool\.name":"([^"]+)"', ev["message"]):
        called[name] = called.get(name, 0) + 1
for name, n in sorted(called.items(), key=lambda kv: -kv[1]):
    kind = "A2A " if name.startswith("a2a_") else "tool"
    print(f"  {kind} {n:3}  {name}")

delegated = sorted(n for n in called if n.startswith("a2a_"))
print(f"\n  {len(delegated)} specialist skill(s) invoked: {delegated}")
