#!/usr/bin/env python3
"""Put back what `agentcore deploy` strips off the orchestrator runtime.

`agentcore deploy` rewrites the runtime from `agentcore.json`, and that file
carries only what the CLI knows about. Everything else this deployment needs is
applied AFTER the deploy by `setup-agentcore.py` — so a deploy run on its own
leaves the runtime looking healthy and quietly broken:

  - the A2A_* vars go, so no `a2a_*` tool is ever registered and every delegation
    silently becomes the orchestrator answering from its own knowledge
  - REGISTRY_ID goes, so the A2A feature gate stays half-armed
  - MEMORY_STRATEGY_EPISODIC_ID goes, so episodic recall silently stops being
    retrieved (episodes are stored under `/strategy/{id}/...`, so without the id
    the namespace cannot be built and the entry is skipped)
  - SKILLS_TABLE_NAME goes, so per-user prompts, models and grants stop being read
  - the CUSTOM_JWT authorizer can go if agentcore.json no longer declares it, and
    the runtime is back on AWS_IAM: every chatbot request is refused (the
    container verifies the token itself, so it fails closed rather than open)
  - the requestHeaderAllowlist goes, so the Runtime edge DROPS the user's
    `Authorization` and the container sees a request with no identity
  - filesystemConfigurations goes, so /mnt/workspace is unmounted and the code
    interpreter's artifacts have nowhere to land
  - protocolConfiguration goes

None of those fail loudly. This script exists so the fix is one command rather
than a hand-assembled boto3 call each time, and so the list cannot be
half-remembered.

> **Run `scripts/sync-agent-code.py` BEFORE the deploy, not just this after it.**
> `.agentcore-project/smarthome/app/smarthome/` is a COPY of `agent/` that only
> `setup-agentcore.py` refreshes, and `agentcore deploy` packages whatever is
> there. A deploy on its own therefore ships the code from the last full
> provision and reports success. Two features were "deployed" this way on
> 2026-08-11 and were simply absent from the running container.

So the whole sequence for an orchestrator change is:

    ./venv/bin/python scripts/sync-agent-code.py --voice
    cd .agentcore-project/smarthome && agentcore deploy -y && cd -
    ./venv/bin/python scripts/restore-text-runtime-config.py
    ./venv/bin/python scripts/restore-text-runtime-config.py --bundles

and for the voice runtime:

    ./venv/bin/python scripts/restore-text-runtime-config.py --voice

The voice runtime runs the TEXT runtime's CodeZip with `voice_agent.py` as the
entrypoint — it is the same agent/ package with the same pinned dependencies
(strands-agents[bidi]). `--voice` points it at the artifact the last text deploy
built. It used to be deployed from its own CLI project, but that copy was never
refreshed (sync-agent-code.py named a directory that does not exist) and the CLI
later rewrote that project's runtime into a `harnesses` entry, so a deploy there
would no longer update the runtime and could remove it.

`--bundles` re-mirrors the A/B bundles runtime from the primary (same artifact,
same inbound auth, env identical but for ENABLE_BUNDLE_HOOK), so the two arms
cannot drift after a text deploy. `--voice` restores the voice runtime's env and
inbound auth. Every mode reads the inbound auth back and fails if it did not stick.

Values come from the live deployment (cdk-outputs.json, agentcore-state.json, the
A2A deployed-state.json) rather than being hardcoded, and are MERGED onto whatever
env survived — the CLI does legitimately set the gateway URL and memory id itself.

    ./venv/bin/python scripts/restore-text-runtime-config.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import boto3

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runtime_inbound  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
CDK_OUTPUTS = ROOT / "cdk-outputs.json"
AGENTCORE_STATE = ROOT / "agentcore-state.json"
A2A_STATE = ROOT / "a2a-agent-registry" / "deployed-state.json"


def _load(path: Path) -> dict:
    if not path.exists():
        sys.exit(f"{path} not found — deploy first.")
    return json.loads(path.read_text())


BUNDLES_RUNTIME_NAME = "smarthome_bundles"


def _authorizer(region: str, cdk_out: dict) -> tuple[dict, dict]:
    """(CUSTOM_JWT block, the env the container needs to verify tokens itself)."""
    client_ids = runtime_inbound.client_ids_from_outputs(cdk_out)
    authorizer = runtime_inbound.jwt_authorizer(region, cdk_out["UserPoolId"], client_ids)
    return authorizer, {"COGNITO_USER_POOL_ID": cdk_out["UserPoolId"],
                        "COGNITO_APP_CLIENT_IDS": ",".join(client_ids)}


def restore_voice(ac_state: dict, cdk_out: dict, region: str) -> int:
    runtime_id = ac_state.get("voiceRuntimeId", "")
    if not runtime_id:
        sys.exit("no voiceRuntimeId in agentcore-state.json")
    ac = boto3.client("bedrock-agentcore-control", region_name=region)
    authorizer, identity_env = _authorizer(region, cdk_out)
    text = ac.get_agent_runtime(agentRuntimeId=ac_state["runtimeId"])
    env = {
        "AWS_REGION": region, "DISABLE_ADOT": "1",
        "SKILLS_TABLE_NAME": cdk_out.get("SkillsTableName", "smarthome-skills"),
        "RUNTIME_SESSIONS_TABLE_NAME": cdk_out.get(
            "RuntimeSessionsTableName", "smarthome-runtime-sessions"),
        "NOVA_SONIC_MODEL_ID": "amazon.nova-2-sonic-v1:0",
        **identity_env,
    }
    # The gateway the voice tools come from is the text runtime's.
    for k, v in (text.get("environmentVariables") or {}).items():
        if k.startswith("AGENTCORE_GATEWAY_") and (k.endswith("_URL") or k.endswith("_ARN")):
            env[k] = v
    # And so is the memory it writes transcripts to and recalls from.
    mem_env = runtime_inbound.memory_env(text.get("environmentVariables"))
    env.update(mem_env)
    rt = runtime_inbound.wait_ready(ac, runtime_id)
    code = dict((text.get("agentRuntimeArtifact") or {}).get("codeConfiguration") or {})
    if not code:
        sys.exit("the text runtime has no codeConfiguration to share with voice")
    code["entryPoint"] = ["opentelemetry-instrument", "voice_agent.py"]
    runtime_inbound.update_runtime(
        ac, runtime_id, authorizer=authorizer, env_updates=env, info=rt,
        overrides={"protocolConfiguration": {"serverProtocol": "HTTP"},
                   "agentRuntimeArtifact": {"codeConfiguration": code}})
    print(f"voice runtime {runtime_id}: text CodeZip {code['code']['s3']['prefix'][:12]}... "
          f"with voice_agent.py, CUSTOM_JWT + env restored; waiting for READY...")
    runtime_inbound.verify_inbound(ac, runtime_id, authorizer, "voice runtime")
    print("  inbound auth read back: CUSTOM_JWT + Authorization allowlisted")
    memory_id = mem_env.get("MEMORY_SMARTHOMEMEMORY_ID", "")
    if memory_id:
        account = boto3.client("sts", region_name=region).get_caller_identity()["Account"]
        runtime_inbound.grant_voice_memory(
            boto3.client("iam", region_name=region), rt["roleArn"].split("/")[-1],
            f"arn:aws:bedrock-agentcore:{region}:{account}:memory/{memory_id}")
        print(f"  memory {memory_id}: env + {runtime_inbound.VOICE_MEMORY_POLICY} on the voice role")
    else:
        print("  Warning: the text runtime has no MEMORY_SMARTHOMEMEMORY_ID; voice has no memory")
    return 0


def restore_bundles(ac_state: dict, cdk_out: dict, region: str) -> int:
    """Mirror the primary onto the bundles runtime (run after restoring the primary)."""
    ac = boto3.client("bedrock-agentcore-control", region_name=region)
    bundles_id = ""
    for page in ac.get_paginator("list_agent_runtimes").paginate():
        for rt in page.get("agentRuntimes", []):
            if rt.get("agentRuntimeName") == BUNDLES_RUNTIME_NAME:
                bundles_id = rt["agentRuntimeId"]
    if not bundles_id:
        print(f"no {BUNDLES_RUNTIME_NAME} runtime; nothing to mirror")
        return 0
    primary = runtime_inbound.wait_ready(ac, ac_state["runtimeId"])
    authorizer, _ = _authorizer(region, cdk_out)
    if runtime_inbound.inbound_problems(primary, authorizer):
        sys.exit("restore the primary first: its inbound auth is not CUSTOM_JWT yet")
    env = dict(primary.get("environmentVariables") or {})
    env["ENABLE_BUNDLE_HOOK"] = "1"
    overrides = {k: primary[k] for k in (
        "agentRuntimeArtifact", "roleArn", "networkConfiguration",
        "protocolConfiguration", "filesystemConfigurations") if k in primary}
    # Replaced, not merged: the arms differ only in ENABLE_BUNDLE_HOOK.
    overrides["environmentVariables"] = env
    runtime_inbound.update_runtime(ac, bundles_id, authorizer=authorizer,
                                   overrides=overrides)
    print(f"bundles runtime {bundles_id}: mirrored from the primary; waiting for READY...")
    runtime_inbound.verify_inbound(ac, bundles_id, authorizer, "bundles runtime")
    print("  inbound auth read back: CUSTOM_JWT + Authorization allowlisted")
    return 0


def main() -> int:
    ac_state = _load(AGENTCORE_STATE)
    cdk = _load(CDK_OUTPUTS)
    cdk_out = cdk[next(iter(cdk))]
    region_arg = ac_state.get("region") or os.environ.get("AWS_REGION", "us-west-2")
    if "--voice" in sys.argv:
        return restore_voice(ac_state, cdk_out, region_arg)
    if "--bundles" in sys.argv:
        return restore_bundles(ac_state, cdk_out, region_arg)

    region = ac_state.get("region") or os.environ.get("AWS_REGION", "us-west-2")
    runtime_id = ac_state.get("runtimeId", "")
    if not runtime_id:
        sys.exit("no runtimeId in agentcore-state.json")

    env_wanted = {
        "AWS_REGION": region,
        # Held in agreement with agent.MODEL_ID and setup-agentcore.DEFAULT_MODEL_ID
        # by agent/tests/test_default_model.py — a restore that wrote a stale default
        # would silently downgrade the model on every deploy, which is exactly the
        # class of failure this script exists to prevent.
        "MODEL_ID": ac_state.get("modelId") or "us.anthropic.claude-sonnet-4-6",
        "NOVA_SONIC_MODEL_ID": "amazon.nova-sonic-v1:0",
        "BYPASS_TOOL_CONSENT": "true",
        "SKILLS_TABLE_NAME": cdk_out.get("SkillsTableName", "smarthome-skills"),
        "RUNTIME_SESSIONS_TABLE_NAME": cdk_out.get(
            "RuntimeSessionsTableName", "smarthome-runtime-sessions"),
        "CODE_SESSIONS_TABLE_NAME": cdk_out.get(
            "CodeSessionsTableName", "smarthome-code-sessions"),
    }
    if ac_state.get("registryId"):
        env_wanted["REGISTRY_ID"] = ac_state["registryId"]
    # The web-search gateway's MCP URL. A second gateway in us-east-1, because the
    # connector is not offered in us-west-2. Restored here for the same reason as
    # everything else in this dict: a deploy drops it, and the symptom is the model
    # simply never searching the web, with no error anywhere.
    if ac_state.get("websearchGatewayUrl"):
        env_wanted["WEBSEARCH_GATEWAY_URL"] = ac_state["websearchGatewayUrl"]

    # The EPISODIC strategy id, resolved from the live memory rather than stored,
    # because `agentcore.json` does not carry it and the id is minted with the
    # strategy. Without it `agent/memory/session.py` skips episodic retrieval
    # entirely — which is the quiet failure this whole script exists to prevent, and
    # it happened once: a deploy + restore left the var off and episodic recall was
    # simply inactive while everything reported success.
    memory_id = ""
    try:
        ac_probe = boto3.client("bedrock-agentcore-control", region_name=region)
        rt_probe = ac_probe.get_agent_runtime(agentRuntimeId=runtime_id)
        for k, v in (rt_probe.get("environmentVariables") or {}).items():
            if (k.startswith("MEMORY_") and k.endswith("_ID")
                    and k != "MEMORY_STRATEGY_EPISODIC_ID" and v):
                memory_id = v
                break
        if memory_id:
            info = ac_probe.get_memory(memoryId=memory_id)["memory"]
            for s in info.get("strategies", []):
                if s.get("type") == "EPISODIC":
                    env_wanted["MEMORY_STRATEGY_EPISODIC_ID"] = s.get("strategyId", "")
                    break
    except Exception as e:  # noqa: BLE001
        print(f"  Warning: could not resolve the EPISODIC strategy id: {e}")
    if not env_wanted.get("MEMORY_STRATEGY_EPISODIC_ID"):
        print("  Warning: MEMORY_STRATEGY_EPISODIC_ID unresolved — episodic recall "
              "will be inactive (the other three memory strategies still work)")
    # Composed from the gateway ID, because that is what the state file records —
    # there is no gatewayArn in it. Composing beats omitting: the A2A sub-agents
    # read this var off the main runtime to find the Gateway, so a missing value
    # leaves them with no device tools.
    account = boto3.client("sts").get_caller_identity()["Account"]
    if ac_state.get("gatewayId"):
        env_wanted["AGENTCORE_GATEWAY_ARN"] = (
            f"arn:aws:bedrock-agentcore:{region}:{account}:"
            f"gateway/{ac_state['gatewayId']}")

    # A2A needs no env wiring any more. Authorization is a `cognito:groups` claim on
    # the caller's own token, checked by each sub-agent's Runtime authorizer, so the
    # orchestrator mints no service token and reads no secret. The three A2A_COGNITO_*
    # / A2A_M2M_* vars this used to restore are gone with `agent/tools/a2a_auth.py`.
    #
    # REGISTRY_ID above is now the only A2A-related var, and it is still the gate: no
    # REGISTRY_ID means no AgentCards resolve and no `a2a_*` tool is registered.

    # The inbound auth, and the two vars the container needs to verify the token
    # a second time (agent/user_identity.py).
    authorizer, identity_env = _authorizer(region, cdk_out)
    client_ids = authorizer["customJWTAuthorizer"]["allowedAudience"]
    env_wanted.update(identity_env)

    ac = boto3.client("bedrock-agentcore-control", region_name=region)
    rt = runtime_inbound.wait_ready(ac, runtime_id)
    before = set(rt.get("environmentVariables") or {})

    sent = runtime_inbound.update_runtime(
        ac, runtime_id, authorizer=authorizer, env_updates=env_wanted, info=rt,
        overrides={
            "protocolConfiguration": {"serverProtocol": "HTTP"},
            "filesystemConfigurations": [
                {"sessionStorage": {"mountPath": "/mnt/workspace"}}],
        })
    env = sent["environmentVariables"]

    restored = sorted(set(env) - before)
    print(f"runtime {runtime_id}")
    print(f"  env: {len(env)} vars ({len(restored)} restored: {restored})")
    print(f"  CUSTOM_JWT (audience {client_ids}), Authorization allowlisted, "
          f"protocol=HTTP, /mnt/workspace: applied")
    # platformVersion is not passed, so the runtime keeps whichever it is on.
    print(f"  platform {rt.get('platformVersion') or 'V1'} kept")
    print("  waiting for READY to read the inbound config back "
          "(~1 minute on V1, several on V2 while the snapshot is prepared)...")
    runtime_inbound.verify_inbound(ac, runtime_id, authorizer, "text runtime")
    print("  inbound auth read back: CUSTOM_JWT + Authorization allowlisted")
    return 0


if __name__ == "__main__":
    sys.exit(main())
