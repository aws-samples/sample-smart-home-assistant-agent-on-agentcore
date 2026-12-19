#!/usr/bin/env python3
"""Publish each built-in A2A agent's current AgentCard, pointed at the A2A gateway.

    ./venv/bin/python scripts/cutover-a2a-cards.py --to gateway --dry-run
    ./venv/bin/python scripts/cutover-a2a-cards.py --to gateway
    ./venv/bin/python scripts/cutover-a2a-cards.py --to gateway --agent task-management

The orchestrator routes on `card.url` and nothing else (`tools/a2a.py` uses the URL
it was GRANTED, never one a sub-agent reports about itself). So that one field is
the whole cutover, and it is where this script started.

It publishes the WHOLE card now, re-rendered from `a2a-agent-registry/<agent>/card.json`
with the gateway URL (`common/card.render_card_for_registry`, the function deploy.py
uses). A record is updated when any part of its card differs from that: the URL, a
skill's description or examples, or the `securitySchemes` block, which changes for
every agent whenever the credential does (it said `endUserIdToken` until token
exchange became the only door). Editing only the URL in place kept everything else
as it was last published, which is how ten records went on advertising a credential
no door admitted.

`--to runtime` was the rollback, and it is refused now. A sub-agent's door takes
only the token the A2A gateway derives for it (scripts/token_exchange.py): a card
pointing straight at a runtime would send the orchestrator's A2A-gateway token to a
door that does not accept it, and every delegation would fail. Making a runtime
directly callable again would mean reopening its door to tokens other than the
gateway's, which is the thing that was removed. What this script still does is
repair a record whose card drifted back to a runtime URL (deploy.py's registry
step does that, see `--skip registry`).

The outage window, stated plainly
---------------------------------
`UpdateRegistryRecord` on an APPROVED record resets it to DRAFT, and the
orchestrator registers `a2a_*` tools only for APPROVED records. So each agent stops
being delegable between its update and its re-approval. This script re-approves
immediately, making that seconds rather than however long a human takes — but it is
not zero, and a run that dies halfway leaves the records it already touched in
DRAFT. Re-running is safe and finishes the job.

Grants are NOT affected, because §2's revocation sweep gives an in-flight record a
re-approval window (`A2A_GRANT_GRACE_SECONDS`, default 1h) before it pulls groups.
Without that window this script would revoke every user's grants on every run.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import boto3

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "shared"))
# `common.card` renders the card; it imports nothing heavier than `common.a2a_groups`.
sys.path.insert(0, str(REPO / "a2a-agent-registry"))

import agent_registry as registry_ns  # noqa: E402
from common.card import load_card_json, render_card_for_registry  # noqa: E402

REGION = "us-west-2"
GATEWAY_NAME = "smarthome-a2a-gw"
DEPLOYED_STATE = REPO / "a2a-agent-registry" / "deployed-state.json"


def log(msg: str) -> None:
    print(f"  [cutover] {msg}", flush=True)


def gateway_url() -> str:
    ac = boto3.client("bedrock-agentcore-control", region_name=REGION)
    for page in ac.get_paginator("list_gateways").paginate():
        for g in page.get("items", []):
            if g.get("name") == GATEWAY_NAME:
                return ac.get_gateway(
                    gatewayIdentifier=g["gatewayId"])["gatewayUrl"].rstrip("/")
    sys.exit(f"gateway {GATEWAY_NAME} not found — run scripts/setup-a2a-gateway.py")


def discovery_url() -> str:
    """This deployment's issuer, which the card's security scheme names."""
    outputs = json.loads((REPO / "cdk-outputs.json").read_text())
    pool = next(iter(outputs.values()))["UserPoolId"]
    return (f"https://cognito-idp.{REGION}.amazonaws.com/{pool}"
            "/.well-known/openid-configuration")


def rendered_card(agent: str, url: str, issuer: str) -> dict:
    """The card this repository would publish for `agent` at `url`."""
    card_json = load_card_json(str(REPO / "a2a-agent-registry" / agent / "card.json"))
    return render_card_for_registry(card_json, runtime_url=url, discovery_url=issuer)


def differing_fields(live: dict, wanted: dict) -> list[str]:
    """Top-level card fields whose published value is not the rendered one."""
    return sorted(k for k in set(live) | set(wanted) if live.get(k) != wanted.get(k))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--to", choices=("gateway", "runtime"), required=True)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--agent", action="append", default=[],
                    help="limit to these agents (repeatable)")
    args = ap.parse_args(argv)
    if args.to == "runtime":
        sys.exit("--to runtime is no longer supported: a sub-agent's door accepts only "
                 "the token the A2A gateway derives for it, so a card pointing at the "
                 "runtime would have every delegation refused. See this script's "
                 "docstring.")

    state = json.loads(DEPLOYED_STATE.read_text())
    agents = state.get("agents") or []
    if args.agent:
        agents = [a for a in agents if a["agent"] in args.agent]
    if not agents:
        sys.exit("no matching agents in deployed-state.json")

    registry_id = json.loads((REPO / "agentcore-state.json").read_text())["registryId"]
    client = registry_ns.registry_client(REGION)
    gw = gateway_url()
    issuer = discovery_url()

    # Records are looked up by CARD NAME, not by the recordId in deployed-state.json.
    # That file's ids go stale whenever a record is recreated — which is exactly what
    # happens when one gets deprecated, since DEPRECATED is terminal and the record
    # then disappears. The registry is the source of truth for which record is live.
    live = {}
    token = None
    while True:
        kwargs = {"registryId": registry_id, "maxResults": 50,
                  "filters": [{"name": "recordType",
                               "values": [registry_ns.RECORD_TYPE_AGENT]}]}
        if token:
            kwargs["nextToken"] = token
        resp = client.list_registry_records(**kwargs)
        for r in resp.get("registryRecords", []):
            live[r.get("name", "")] = r
        token = resp.get("nextToken")
        if not token:
            break

    changed, skipped, failed = [], [], []
    for entry in agents:
        agent = entry["agent"]
        target = f"{gw}/{agent}"

        record = None
        for name, r in live.items():
            detail = client.get_registry_record(
                registryId=registry_id, recordId=r["recordId"])
            raw = registry_ns.read_agent_card(detail)
            if not raw:
                continue
            card = json.loads(raw)
            # The card's own `name` is the agent's long name; match on the slug the
            # deployed state carries so this works regardless of naming style.
            if agent.replace("-", "") in card.get("name", "").replace("-", ""):
                record = (r, card, detail)
                break
        if record is None:
            log(f"{agent}: no live record found — skipped")
            skipped.append(agent)
            continue

        r, card, detail = record
        wanted = rendered_card(agent, target, issuer)
        differs = differing_fields(card, wanted)
        if not differs:
            log(f"{agent}: already current (gateway URL, card text, security scheme)")
            skipped.append(agent)
            continue

        log(f"{agent}: {r.get('status')}, differs in {differs}"
            + (f"; url {card.get('url', '')[:48]}… -> {target[:60]}"
               if "url" in differs else ""))
        if args.dry_run:
            changed.append(agent)
            continue

        card = wanted
        try:
            # `as_update_descriptors`, not a hand-rolled `{"optionalValue": ...}`.
            # Update wraps EVERY level — the union, each descriptor AND each field —
            # and wrapping only the outer one is a mistake that looks right and fails
            # client-side parameter validation.
            client.update_registry_record(
                registryId=registry_id, recordId=r["recordId"],
                descriptors=registry_ns.as_update_descriptors(
                    registry_ns.agent_record_descriptors(card)),
                # The record's own description, which the console lists; update
                # leaves it stale unless it is passed.
                description={"optionalValue": card.get("description", "")})
            status = registry_ns.approve_record(
                client, registry_id, r["recordId"],
                reason="AgentCard republished: " + ", ".join(differs))
            log(f"{agent}: {status}")
            changed.append(agent)
        except Exception as exc:  # noqa: BLE001
            log(f"{agent}: FAILED — {exc}")
            failed.append(agent)

    print()
    print(f"changed: {changed}")
    print(f"skipped: {skipped}")
    if failed:
        print(f"FAILED : {failed}")
        print("Re-run to finish; anything left in DRAFT is not delegable until it is")
        print("APPROVED, and its grants survive for the re-approval window only.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
