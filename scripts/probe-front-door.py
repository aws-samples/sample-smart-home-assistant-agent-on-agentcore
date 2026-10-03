#!/usr/bin/env python3
"""Can a sub-agent be reached around its front door? Direct vs through the A2A gateway.

    ./venv/bin/python scripts/probe-front-door.py --token-file .e2e/token-<user>.json \\
        [--agent user-files] [--message "..."] [--direct-only]

Every A2A sub-agent sits behind the A2A gateway, where Cedar permits the delegation
and a Bedrock guardrail screens its text (scripts/setup-a2a-gateway.py,
scripts/apply-guardrails.py). That only governs anything if the runtime cannot be
called directly. This sends the same A2A `message/send`, with the same end-user
idToken, to both:

    direct    https://bedrock-agentcore.<region>.amazonaws.com/runtimes/<arn>/invocations
    gateway   https://<a2a gateway>/<target>

and prints the status of each. A 200 on `direct` means the gateway can be skipped by
anyone holding a valid token with the agent's door group; the fix is
`allowedWorkloadConfiguration` on the runtime's JWT authorizer
(scripts/close-front-doors.py).

The token file is what the chatbot holds for a signed-in user (`{"token": ...}`,
saved from the browser into the git-ignored .e2e/). The token is never printed.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parent.parent
DEPLOYED = ROOT / "a2a-agent-registry" / "deployed-state.json"
REGION = "us-west-2"
GATEWAY_PREFIX = "smarthome-a2a-gw"


def load_token(path: Path) -> str:
    raw = json.loads(path.read_text())
    raw = json.loads(raw) if isinstance(raw, str) else raw
    return raw["token"]


def a2a_gateway_url() -> str:
    ac = boto3.client("bedrock-agentcore-control", region_name=REGION)
    for g in ac.list_gateways().get("items", []):
        if g["name"].startswith(GATEWAY_PREFIX):
            return ac.get_gateway(gatewayIdentifier=g["gatewayId"])["gatewayUrl"]
    raise SystemExit("no A2A gateway")


def send(url: str, token: str, text: str) -> tuple[int, float, str]:
    body = json.dumps({"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "message/send",
                       "params": {"message": {"role": "user", "messageId": str(uuid.uuid4()),
                                              "parts": [{"kind": "text", "text": text}]}}}).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json",
        "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": f"front-door-probe-{uuid.uuid4()}"})
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            out = resp.read().decode("utf-8", "replace")
            return resp.status, time.perf_counter() - t0, out
    except urllib.error.HTTPError as e:
        return e.code, time.perf_counter() - t0, e.read().decode("utf-8", "replace")


def summary(text: str) -> str:
    try:
        doc = json.loads(text)
    except ValueError:
        return text.strip().replace("\n", " ")[:120]
    if "error" in doc:
        return f"error: {str(doc['error'])[:120]}"
    parts = (((doc.get("result") or {}).get("parts")) or
             [p for a in (doc.get("result") or {}).get("artifacts", []) for p in a.get("parts", [])])
    texts = [p.get("text", "") for p in parts if isinstance(p, dict)]
    return ("answered: " + " ".join(texts).replace("\n", " ")[:100]) if texts else str(doc)[:120]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--token-file", required=True, type=Path)
    ap.add_argument("--agent", action="append", help="default: every deployed agent")
    ap.add_argument("--message", default="用一句话说明你能做什么。")
    ap.add_argument("--direct-only", action="store_true")
    args = ap.parse_args()
    token = load_token(args.token_file)
    agents = json.loads(DEPLOYED.read_text())["agents"]
    if args.agent:
        agents = [a for a in agents if a["agent"] in args.agent]
    gw = None if args.direct_only else a2a_gateway_url().rstrip("/")
    print(f"  {'agent':24s} {'path':8s} {'status':>6s} {'secs':>6s}  result")
    bypass = []
    for a in agents:
        arn = urllib.parse.quote(a["runtimeArn"], safe="")
        direct = f"https://bedrock-agentcore.{REGION}.amazonaws.com/runtimes/{arn}/invocations"
        paths = [("direct", direct)] + ([] if gw is None else [("gateway", f"{gw}/{a['agent']}")])
        for name, url in paths:
            status, secs, text = send(url, token, args.message)
            print(f"  {a['agent']:24s} {name:8s} {status:6d} {secs:6.1f}  {summary(text)}")
            if name == "direct" and status == 200:
                bypass.append(a["agent"])
    print(f"\n  reachable around the gateway: {bypass or 'none'}")
    return 1 if bypass else 0


if __name__ == "__main__":
    sys.exit(main())
