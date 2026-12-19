#!/usr/bin/env python3
"""Let the A2A sub-agents be invoked only through the A2A gateway. Report by default.

    ./venv/bin/python scripts/close-front-doors.py                    # report
    ./venv/bin/python scripts/close-front-doors.py --apply [--agent user-files]
    ./venv/bin/python scripts/close-front-doors.py --apply --open     # undo (rollback)

Every sub-agent's AgentCard points at the A2A gateway, where Cedar permits the
delegation and a Bedrock guardrail screens its text. Until 2026-10-03 the runtimes
behind it still accepted the same end-user idToken directly, so the gateway was a
front door with the back door open: scripts/probe-front-door.py got a 200 from the
user-files runtime around the gateway, guardrail and permit skipped.

The documented fix for a JWT runtime is `allowedWorkloadConfiguration` on its
`customJWTAuthorizer`: AgentCore then accepts a request only when its workload
identity chain includes the listed gateway. This script adds the A2A gateway's ARN
as the one allowed hosting environment, keeping every other authorizer field, and
passes back every other runtime field (UpdateAgentRuntime is a full PUT;
runtime_inbound.update_runtime). a2a-agent-registry/deploy.py rebuilds the
authorizer on every deploy and does NOT set it, so applying it would also need
deploy.py to declare it, once a target that can carry it exists.

`--open` removes it, which a rollback of the cards to direct runtime URLs
(scripts/cutover-a2a-cards.py --to runtime) needs first.

**Measured 2026-10-03: it does not work with JWT passthrough, so this refuses.**
With the restriction on the user-files runtime, the direct call AND the call
through the A2A gateway were both refused with "Transaction token required:
authorizer has AllowedWorkloadConfiguration configured"; a throwaway gateway with an
`agentcoreRuntime` target (rather than `passthrough`) was refused the same way. The
gateway mints the workload "transaction token" only when it authenticates to the
runtime itself (IAM, or an OAuth credential provider), and that replaces the end
user's idToken, which is what every sub-agent authorizes on (door group, skills,
per-user Gateway calls). So `--apply` is refused for any agent whose A2A target
uses JWT_PASSTHROUGH; the choices are in docs/architecture-and-design.md §9.13.5.

**Since 2026-12-17 the doors are closed another way, and this script is not what
closes them.** Under token exchange (scripts/token_exchange.py) each A2A target
exchanges the caller's token for an access token minted for the sub-agents'
audience through the gateway's own client, and `scripts/setup-obo.py --apply` (and
every a2a-agent-registry/deploy.py run) sets each runtime's authorizer to that
audience from that client only. The user's
idToken, and a token any other workload mints for the audience, are refused at the
door (measured). That restriction needs no transaction token and keeps the end
user in the token, which is exactly what this one could not do.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import runtime_inbound  # noqa: E402

DEPLOYED = ROOT / "a2a-agent-registry" / "deployed-state.json"
REGION = "us-west-2"
GATEWAY_PREFIX = "smarthome-a2a-gw"


def a2a_gateway_arn(ac) -> str:
    for g in ac.list_gateways().get("items", []):
        if g["name"].startswith(GATEWAY_PREFIX):
            return ac.get_gateway(gatewayIdentifier=g["gatewayId"])["gatewayArn"]
    raise SystemExit("no A2A gateway; run scripts/setup-a2a-gateway.py first")


def passthrough_targets(ac) -> set[str]:
    """Names of the A2A gateway's targets that forward the caller's token unchanged."""
    out = set()
    for g in ac.list_gateways().get("items", []):
        if not g["name"].startswith(GATEWAY_PREFIX):
            continue
        for t in ac.list_gateway_targets(gatewayIdentifier=g["gatewayId"]).get("items", []):
            full = ac.get_gateway_target(gatewayIdentifier=g["gatewayId"], targetId=t["targetId"])
            kinds = {c.get("credentialProviderType")
                     for c in full.get("credentialProviderConfigurations") or []}
            if "JWT_PASSTHROUGH" in kinds:
                out.add(full["name"])
    return out


def restricted(jwt: dict, gateway_arn: str, open_door: bool) -> dict:
    """The authorizer with the workload restriction set (or removed). Pure."""
    out = {k: v for k, v in (jwt or {}).items() if k != "allowedWorkloadConfiguration"}
    if not open_door:
        out["allowedWorkloadConfiguration"] = {"hostingEnvironments": [{"arn": gateway_arn}]}
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--open", action="store_true", help="remove the restriction")
    ap.add_argument("--agent", action="append")
    args = ap.parse_args()
    ac = boto3.client("bedrock-agentcore-control", region_name=REGION)
    gw = a2a_gateway_arn(ac)
    agents = json.loads(DEPLOYED.read_text())["agents"]
    if args.agent:
        agents = [a for a in agents if a["agent"] in args.agent]
    blocked = set() if args.open else passthrough_targets(ac)
    changed = 0
    for a in agents:
        if a["agent"] in blocked:
            print(f"  {a['agent']:24s} refused: its A2A target is JWT_PASSTHROUGH, and closing "
                  f"the door would refuse the gateway too (see this script's docstring)")
            continue
        info = ac.get_agent_runtime(agentRuntimeId=a["runtimeId"])
        jwt = (info.get("authorizerConfiguration") or {}).get("customJWTAuthorizer")
        if not jwt:
            print(f"  {a['agent']:24s} not a JWT runtime; skipped")
            continue
        want = restricted(jwt, gw, args.open)
        if want == jwt:
            print(f"  {a['agent']:24s} ok")
            continue
        state = "open" if args.open else "gateway only"
        print(f"  {a['agent']:24s} -> {state}")
        changed += 1
        if args.apply:
            # receives_bearer: a sub-agent's container reads the gateway's derived token.
            runtime_inbound.update_runtime(ac, a["runtimeId"], authorizer={"customJWTAuthorizer": want},
                                           info=info, receives_bearer=True)
    if changed and not args.apply:
        print("report only; rerun with --apply")
    elif changed:
        print(f"applied to {changed} runtime(s); each takes a few minutes to go READY (platform V2)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
