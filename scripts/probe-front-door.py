#!/usr/bin/env python3
"""Does a token the browser holds open anything behind the entry points? It must not.

    FRONT_DOOR_PASSWORD=... ./venv/bin/python scripts/probe-front-door.py --user a@example.com
    ./venv/bin/python scripts/probe-front-door.py --token-file .e2e/token-<user>.json
    ... [--agent user-files]           # limit the per-agent doors

A signed-in user holds two tokens: the idToken and their own access token. Both open
the entry points (the orchestrator's Runtime edge, the A/B gateway) and are meant to
open NOTHING else. Everything behind takes a token exchanged for that user by an
agent or a gateway (shared/obo.py), so a user cannot call a tool, a specialist or
the A2A gateway themselves and skip the orchestrator, the Cedar permit on the hop
they skipped, or the guardrail on it.

This sends each of the user's own tokens straight to every such door:

    tools gateway        MCP tools/list
    web-search gateway   MCP tools/list
    A2A gateway          one A2A request per sub-agent target
    sub-agent runtimes   the same request, directly at /invocations

and requires 401/403 from every one. Exit 1 if any door answers, with the door
named. It is the regression gate for the idToken path that was removed in 2026-12;
run it after anything that writes an authorizer (setup-obo.py, deploy.py,
setup-brands.py, `agentcore deploy`).

A probe request names no real task, so a door that DID accept the token would
answer with a protocol error rather than act; the status is what is judged.

With `--token-file` (what the chatbot holds, `{"token": ...}`, saved from the
browser into the git-ignored .e2e/) only that one token is probed. No token is ever
printed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parent.parent
DEPLOYED = ROOT / "a2a-agent-registry" / "deployed-state.json"
STATE = ROOT / "agentcore-state.json"
REGION = "us-west-2"
GATEWAY_PREFIX = "smarthome-a2a-gw"

MCP_LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
A2A_PROBE = {"jsonrpc": "2.0", "id": "probe", "method": "tasks/get",
             "params": {"id": "front-door-probe-no-such-task"}}


def load_token(path: Path) -> str:
    raw = json.loads(path.read_text())
    raw = json.loads(raw) if isinstance(raw, str) else raw
    return raw["token"]


def sign_in(user: str, password: str) -> dict[str, str]:
    """The user's own idToken and access token, as a browser would hold them."""
    stack = next(iter(json.loads((ROOT / "cdk-outputs.json").read_text()).values()))
    result = boto3.client("cognito-idp", region_name=REGION).initiate_auth(
        ClientId=stack["UserPoolClientId"], AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": user, "PASSWORD": password})["AuthenticationResult"]
    return {"idToken": result["IdToken"], "accessToken": result["AccessToken"]}


def mcp_url(url: str) -> str:
    url = url.rstrip("/")
    return url if url.endswith("/mcp") else url + "/mcp"


def doors(agents: list[dict]) -> list[tuple[str, str, dict]]:
    """(label, url, body) for every door behind the entry points."""
    state = json.loads(STATE.read_text())
    ac = boto3.client("bedrock-agentcore-control", region_name=REGION)
    out = [("tools gateway", mcp_url(ac.get_gateway(
        gatewayIdentifier=state["gatewayId"])["gatewayUrl"]), MCP_LIST)]
    if state.get("websearchGatewayUrl"):
        out.append(("web-search gateway", mcp_url(state["websearchGatewayUrl"]), MCP_LIST))
    a2a_gw = ""
    for page in ac.get_paginator("list_gateways").paginate():
        for g in page.get("items", []):
            if g["name"].startswith(GATEWAY_PREFIX):
                a2a_gw = ac.get_gateway(gatewayIdentifier=g["gatewayId"])["gatewayUrl"].rstrip("/")
    if a2a_gw.endswith("/mcp"):
        a2a_gw = a2a_gw[:-4]
    for a in agents:
        if a2a_gw:
            out.append((f"A2A gateway /{a['agent']}", f"{a2a_gw}/{a['agent']}", A2A_PROBE))
        arn = urllib.parse.quote(a["runtimeArn"], safe="")
        out.append((f"sub-agent {a['agent']} direct",
                    f"https://bedrock-agentcore.{REGION}.amazonaws.com/runtimes/{arn}/invocations",
                    A2A_PROBE))
    return out


def send(url: str, token: str, body: dict) -> tuple[int, str]:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": f"front-door-probe-{uuid.uuid4()}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001 - a transport failure is not a refusal
        return 0, f"{type(e).__name__}: {e}"


def refused(status: int) -> bool:
    return status in (401, 403)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--user", help="sign in as this user (password in FRONT_DOOR_PASSWORD)")
    src.add_argument("--token-file", type=Path)
    ap.add_argument("--agent", action="append", help="default: every deployed agent")
    args = ap.parse_args()
    if args.user:
        password = os.environ.get("FRONT_DOOR_PASSWORD")
        if not password:
            sys.exit("set FRONT_DOOR_PASSWORD")
        tokens = sign_in(args.user, password)
    else:
        tokens = {"token": load_token(args.token_file)}
    agents = [a for a in json.loads(DEPLOYED.read_text())["agents"] if a.get("runtimeArn")]
    if args.agent:
        agents = [a for a in agents if a["agent"] in args.agent]

    names = list(tokens)
    print(f"  {'door':42s}" + "".join(f"{n:>14s}" for n in names))
    opened = []
    for label, url, body in doors(agents):
        cells = []
        for name in names:
            status, _ = send(url, tokens[name], body)
            cells.append(f"{'refused' if refused(status) else 'NOT REFUSED'} {status}")
            if not refused(status):
                opened.append(f"{label} with the user's {name} (HTTP {status})")
        print(f"  {label:42s}" + "".join(f"{c:>14s}" for c in cells))
    if opened:
        print("\n  FAIL: a token the browser holds was not refused at:")
        for line in opened:
            print(f"    - {line}")
        return 1
    print(f"\n  ok: {len(names)} browser-held token(s) refused at every door behind the entry points")
    return 0


if __name__ == "__main__":
    sys.exit(main())
