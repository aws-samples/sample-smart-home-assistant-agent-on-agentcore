#!/usr/bin/env python3
"""Converge the gateways and the sub-agents' doors on token exchange. Dry-run by default.

The agents exchange for short-lived, audience-bound tokens instead of holding the
user's idToken (shared/obo.py). The Cognito side is in the CDK stack; each runtime's
env, header allowlist and role are written by the script that deploys it
(restore-text-runtime-config.py, a2a-agent-registry/deploy.py). What is left is here:

  [1] the gateway role may exchange through the A2A gateway's provider
  [2] the gateways the agents call accept exchanged tokens ONLY (a user's idToken
      opens the Runtime edge and nothing behind it)
  [3] the A2A gateway targets exchange instead of passing the caller's token through
  [4] each sub-agent's door accepts only what its target sends: the sub-agents'
      audience, from the gateway's exchange client

    ./venv/bin/python scripts/setup-obo.py            # report, change nothing
    ./venv/bin/python scripts/setup-obo.py --apply    # converge everything
    ./venv/bin/python scripts/setup-obo.py --apply --agent user-files   # [3] [4] for one

One direction only. Whatever state a gateway, target or door is in (an install
that predates token exchange has passthrough targets and gateways that accept an
app client), a run moves it to the one above, and no flag moves anything back: there is no `--accept-idtoken`, no
`--unlock`, no `--targets passthrough`. They existed while a live deployment was
being moved over without refusing anyone (2026-12-17/18) and were removed with the
idToken path in the agents' code, because each was a one-line way to put the
browser's token back behind the entry points. Undoing token exchange now means
reverting that code and redeploying; this script will not help.

Order on a fresh install: CDK stack, setup-agentcore.py,
a2a-agent-registry/deploy.py, setup-a2a-gateway.py (it reads deploy.py's
deployed-state.json), cutover-a2a-cards.py. Each of those writes the exchanging
shape itself, so on a fresh install this script has nothing to change and a dry
run reads "already" throughout. It is the converge step for an install that
predates token exchange: there, until it has run, the targets pass the caller's
token through to doors that refuse it, so delegation fails closed.
"""

from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import boto3

sys.path.insert(0, str(Path(__file__).resolve().parent))
import exchange_ops  # noqa: E402
import runtime_inbound  # noqa: E402
import token_exchange  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
REGION = "us-west-2"


def log(msg: str) -> None:
    print(msg, flush=True)


def _load(path: Path) -> dict:
    if not path.exists():
        sys.exit(f"{path} not found; deploy first.")
    return json.loads(path.read_text())


def step_gateway_role(ac, iam, gateway: dict, apply: bool) -> None:
    log("[1] gateway role")
    role = gateway["roleArn"].split("/")[-1]
    if not apply:
        log(f"    {role}: would be granted {token_exchange.GATEWAY_PROVIDER} if not already")
        return
    changed = exchange_ops.grant(iam, ac, role, [exchange_ops.workload_identity_arn(gateway)],
                                 token_exchange.GATEWAY_PROVIDER, for_gateway=True)
    log(f"    {role}: {token_exchange.ROLE_POLICY_NAME} "
        f"{'written' if changed else 'already current'} ({token_exchange.GATEWAY_PROVIDER})")


def _declare_gateway_audience(state: dict, want: list[str], apply: bool) -> str:
    """Keep the CLI project's declaration of the tools gateway in step with the gateway.

    `agentcore deploy` builds the gateway from agentcore.json. Left declaring an app
    client, a deploy that touches the gateway would put idTokens back and take the
    exchange audience away, which refuses every agent. (setup-agentcore.py declares
    it this way from the start; this covers a project created before it did.)
    """
    cfg_file = Path(state.get("projectDir") or "") / "agentcore" / "agentcore.json"
    if not cfg_file.is_file():
        return "agentcore.json: not found, nothing to declare"
    cfg = json.loads(cfg_file.read_text())
    stale = []
    for gw in cfg.get("agentCoreGateways") or []:
        jwt = (gw.get("authorizerConfiguration") or {}).get("customJwtAuthorizer")
        if gw.get("authorizerType") == "CUSTOM_JWT" and jwt is not None \
                and sorted(jwt.get("allowedAudience") or []) != sorted(want):
            stale.append(jwt)
    if not stale:
        return f"agentcore.json: gateway declared with {want} already"
    if not apply:
        return f"agentcore.json: would declare the gateway with {want}"
    for jwt in stale:
        jwt["allowedAudience"] = list(want)
    cfg_file.write_text(json.dumps(cfg, indent=2) + "\n")
    return f"agentcore.json: gateway now declared with {want}"


def step_audiences(ac, state: dict, gateway: dict, s, apply: bool) -> None:
    log("[2] gateway audiences (exchanged tokens only)")
    tools = token_exchange.gateway_audiences(s, "tools")
    log(f"    tools {state['gatewayId']}: "
        f"{exchange_ops.gateway_audience(ac, state['gatewayId'], tools, apply)}")
    if state.get("websearchGatewayId"):
        ws = boto3.client("bedrock-agentcore-control",
                          region_name=state.get("websearchGatewayRegion", "us-east-1"))
        log(f"    web search {state['websearchGatewayId']}: "
            f"{exchange_ops.gateway_audience(ws, state['websearchGatewayId'], tools, apply)}")
    log(f"    {_declare_gateway_audience(state, tools, apply)}")
    a2a = token_exchange.gateway_audiences(s, "a2a")
    log(f"    a2a {gateway['gatewayId']}: "
        f"{exchange_ops.gateway_audience(ac, gateway['gatewayId'], a2a, apply)}")


def step_targets(ac, gateway: dict, s, agents: list[str], apply: bool) -> None:
    log("[3] A2A gateway targets")
    want = token_exchange.EXCHANGING
    gateway_id = gateway["gatewayId"]
    live = exchange_ops.targets(ac, gateway_id)
    modes = {n: token_exchange.target_mode(t.get("credentialProviderConfigurations"))
             for n, t in live.items()}
    credentials = None
    changed = []
    for name in sorted(live):
        if name not in agents:
            log(f"    {name}: {modes[name]} (not selected)")
        elif modes[name] == want:
            log(f"    {name}: already {want}")
        elif not apply:
            log(f"    {name}: {modes[name]} -> would become {want}")
        else:
            if credentials is None:
                credentials = token_exchange.a2a_target_credentials(
                    s, exchange_ops.provider(ac, token_exchange.GATEWAY_PROVIDER)["arn"])
            exchange_ops.set_target_credentials(ac, gateway_id, live[name], credentials)
            changed.append(name)
    if changed:
        states = exchange_ops.wait_targets(ac, gateway_id, changed)
        after = exchange_ops.targets(ac, gateway_id)
        for name in changed:
            mode = token_exchange.target_mode(
                after[name].get("credentialProviderConfigurations"))
            log(f"    {name}: now {mode} ({states.get(name)})")
            if mode != want or states.get(name) != "READY":
                raise RuntimeError(f"target {name} did not take {want}")


def _door(ac, entry: dict, s, apply: bool) -> str:
    agent, rt_id = entry["agent"], entry["runtimeId"]
    info = runtime_inbound.wait_ready(ac, rt_id)
    jwt = (info.get("authorizerConfiguration") or {}).get("customJWTAuthorizer") or {}
    want = token_exchange.sub_agent_authorizer(jwt, s)
    if want == jwt:
        return f"    {agent}: already locked"
    if not apply:
        return (f"    {agent}: audience {jwt.get('allowedAudience')} clients "
                f"{jwt.get('allowedClients') or '-'} -> would be locked")
    # receives_bearer: a sub-agent's container reads the gateway's derived token.
    runtime_inbound.update_runtime(ac, rt_id, authorizer={"customJWTAuthorizer": want},
                                   info=info, receives_bearer=True)
    got = runtime_inbound.wait_ready(ac, rt_id)
    got_jwt = (got.get("authorizerConfiguration") or {}).get("customJWTAuthorizer") or {}
    if got.get("status") != "READY" or got_jwt != want:
        raise RuntimeError(f"{agent}: door did not stick ({got.get('status')}, {got_jwt})")
    return f"    {agent}: now locked (audience {want['allowedAudience']})"


def step_doors(ac, entries: list[dict], s, apply: bool) -> None:
    log("[4] sub-agent doors")
    # In parallel: a platform-V2 runtime update takes minutes.
    with ThreadPoolExecutor(max_workers=8) as pool:
        for line in pool.map(lambda e: _door(ac, e, s, apply), entries):
            log(line)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--agent", action="append", default=[],
                    help="limit steps [3] and [4] to these agents")
    args = ap.parse_args(argv)

    cdk = _load(ROOT / "cdk-outputs.json")
    cdk_out = cdk[next(iter(cdk))]
    state = _load(ROOT / "agentcore-state.json")
    try:
        s = token_exchange.settings(cdk_out)
    except token_exchange.NotProvisioned as exc:
        sys.exit(str(exc))
    entries = [a for a in _load(ROOT / "a2a-agent-registry" / "deployed-state.json")["agents"]
               if a.get("runtimeId")]
    wanted = [x for raw in args.agent for x in raw.split(",") if x] or [e["agent"] for e in entries]
    unknown = sorted(set(wanted) - {e["agent"] for e in entries})
    if unknown:
        sys.exit(f"unknown --agent {unknown}")
    entries = [e for e in entries if e["agent"] in wanted]

    ac = boto3.client("bedrock-agentcore-control", region_name=REGION)
    gateway = exchange_ops.a2a_gateway(ac)
    if not gateway:
        sys.exit(f"no {exchange_ops.A2A_GATEWAY_NAME} gateway; run setup-a2a-gateway.py first")
    log(f"token exchange: audiences {s.aud_tools} / {s.aud_a2a} / {s.aud_agents}"
        f"{'' if args.apply else '   (dry run; --apply to change anything)'}")
    step_gateway_role(ac, boto3.client("iam", region_name=REGION), gateway, args.apply)
    step_audiences(ac, state, gateway, s, args.apply)
    step_targets(ac, gateway, s, wanted, args.apply)
    step_doors(ac, entries, s, args.apply)
    return 0


if __name__ == "__main__":
    sys.exit(main())
