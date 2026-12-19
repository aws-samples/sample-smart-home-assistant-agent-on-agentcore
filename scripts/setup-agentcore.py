#!/usr/bin/env python3
"""
Post-CDK script to deploy AgentCore resources (Gateway, Lambda Target, Agent Runtime).
Uses the agentcore CLI which handles CloudFormation deployment via its own CDK stack.

Prerequisites:
  - CDK stack (SmartHomeAssistantStack) already deployed
  - agentcore CLI 1.7.0 or newer (npm install -g @aws/agentcore@latest)
  - boto3 installed
"""

import json
import subprocess
import sys
import time
import os
import shutil
import uuid
from datetime import datetime, timezone

import boto3

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# The inbound auth of the end-user-facing runtimes; one definition, read back.
import agentcore_project  # noqa: E402
import exchange_ops  # noqa: E402
import runtime_inbound  # noqa: E402
import token_exchange  # noqa: E402
# Binds each per-user tool's `user_id` argument to the verified caller (Cedar).
import tool_binding  # noqa: E402
import admin_credentials  # noqa: E402
# Tool grants per layer -> Cedar, the same module the admin API compiles with, so
# the new-tool back-fill writes exactly the statements a permission save would.
sys.path.insert(1, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "shared"))
import tool_grants  # noqa: E402

STACK_NAME = "SmartHomeAssistantStack"
REGION = os.environ.get("AWS_DEFAULT_REGION", os.environ.get("AWS_REGION", "us-west-2"))
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(SCRIPT_DIR, ".."))
AGENTCORE_DIR = os.path.join(PROJECT_ROOT, ".agentcore-project")

# AWS Agent Registry GA namespace. Registry moved out of `bedrock-agentcore` at GA
# and the old namespace stops serving it on 2026-09-17; Gateway / Runtime /
# Identity / Policy / Memory did NOT move, so only Registry calls use this.
# Mirrors shared/agent_registry.REGISTRY_CLIENT — this script is run from the repo
# root by a shell wrapper and does not import shared/, so the constant is repeated
# rather than imported. shared/tests/test_registry_namespace.py holds them together.
REGISTRY_CLIENT = "agent-registry-control"

# The orchestrator's default model, written into the runtime env in two places
# below. A cross-region inference profile id: the bare `anthropic.claude-sonnet-4-6`
# is not on-demand invocable. Repeated here rather than imported for the same reason
# as REGISTRY_CLIENT above: this script does not import the agent tree.
# agent/tests/test_default_model.py holds the copies in agreement.
DEFAULT_MODEL_ID = "us.anthropic.claude-sonnet-4-6"

# The CLI projects are created by scripts/agentcore_project.py: an empty CLI 1.x
# project plus one bring-your-own-code runtime, named the way CLI 0.x named
# things. The code the CLI would generate is never used; agent/ is copied in.


def get_stack_outputs():
    cf = boto3.client("cloudformation", region_name=REGION)
    resp = cf.describe_stacks(StackName=STACK_NAME)
    return {o["OutputKey"]: o["OutputValue"] for o in resp["Stacks"][0].get("Outputs", [])}


def get_account_id():
    return boto3.client("sts", region_name=REGION).get_caller_identity()["Account"]


def run(cmd, cwd=None):
    """Run shell command, print output, return result."""
    print(f"  $ {cmd}")
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True, cwd=cwd)
    for line in (r.stdout + r.stderr).strip().split("\n"):
        cleaned = line.strip()
        # Skip spinner-only lines
        if cleaned and not all(c in "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏ \x1b[K" for c in cleaned):
            print(f"    {cleaned}")
    return r


def _seed_demo_a2a_records(registry_control, registry_id, admin_sub, admin_email, dynamo_table):
    """Idempotently seed 3 demo A2A records + ownership rows. Prints progress.

    Takes the AWS Agent Registry client (GA namespace) — every call in here is a
    Registry call. The parameter was named `registry_control` when Registry lived in the
    `bedrock-agentcore` namespace; the name is now misleading, so it changed.
    """
    import json as _json
    import time as _time
    import uuid as _uuid

    if not registry_id:
        print("  [a2a-seed] registry_id empty; skipping")
        return

    demos = [
        {
            "name": "energy-optimization-agent",
            "description": "Recommends schedules and modes to reduce smart-home energy use.",
            "endpoint": "https://example.com/a2a/energy-optimization-agent",
            "version": "1.0.0",
            "provider": {"organization": "SmartHome Demo", "url": "https://example.com/smarthome-demo"},
            "capabilities": {"streaming": True, "pushNotifications": True, "stateTransitionHistory": False},
            "authentication": {"schemes": ["none"]},
            "tags": ["energy", "demo", "smarthome"],
            "skills": [
                {"id": "analyze-usage", "name": "Analyze Usage",
                 "description": "Summarises device runtime and energy draw over a time window.",
                 "examples": ["Summarise last week's fan usage",
                              "Which device consumed the most power yesterday?"]},
                {"id": "suggest-schedule", "name": "Suggest Schedule",
                 "description": "Proposes a daily schedule that meets comfort targets at lowest cost.",
                 "examples": ["Build me an energy-efficient schedule for weekdays"]},
            ],
        },
        {
            "name": "home-security-agent",
            "description": "Evaluates camera/door-sensor events and escalates alerts when needed.",
            "endpoint": "https://example.com/a2a/home-security-agent",
            "version": "1.0.0",
            "provider": {"organization": "SmartHome Demo", "url": "https://example.com/smarthome-demo"},
            "capabilities": {"streaming": False, "pushNotifications": True, "stateTransitionHistory": True},
            "authentication": {"schemes": ["none"]},
            "tags": ["security", "demo", "smarthome"],
            "skills": [
                {"id": "assess-event", "name": "Assess Event",
                 "description": "Scores an incoming sensor event for urgency.",
                 "examples": ["Rate this motion event at 02:14 from the front door"]},
                {"id": "draft-notification", "name": "Draft Notification",
                 "description": "Writes a human-readable alert for the homeowner.",
                 "examples": ["Draft an alert for the assessed event above"]},
            ],
        },
        {
            "name": "appliance-maintenance-agent",
            "description": "Predicts appliance maintenance windows from usage patterns.",
            "endpoint": "https://example.com/a2a/appliance-maintenance-agent",
            "version": "1.0.0",
            "provider": {"organization": "SmartHome Demo", "url": "https://example.com/smarthome-demo"},
            "capabilities": {"streaming": False, "pushNotifications": False, "stateTransitionHistory": False},
            "authentication": {"schemes": ["none"]},
            "tags": ["maintenance", "demo", "smarthome"],
            "skills": [
                {"id": "predict-maintenance", "name": "Predict Maintenance",
                 "description": "Estimates the next maintenance date for an appliance.",
                 "examples": ["When should I service the oven?"]},
                {"id": "explain-reason", "name": "Explain Reason",
                 "description": "Explains the factors driving the prediction.",
                 "examples": ["Why does the oven need servicing?"]},
            ],
        },
    ]

    def _build_card_definition(form):
        # AgentCore Registry requires the card's protocolVersion + default IO modes.
        return _json.dumps({
            "protocolVersion": "0.3.0",
            "name": form["name"],
            "description": form["description"],
            "url": form["endpoint"],
            "version": form["version"],
            "provider": form["provider"],
            "capabilities": {k: bool(form["capabilities"].get(k))
                              for k in ("streaming", "pushNotifications", "stateTransitionHistory")},
            "authentication": form["authentication"],
            "defaultInputModes": ["text"],
            "defaultOutputModes": ["text"],
            "skills": [
                {**s, "tags": s.get("tags", [])}
                for s in form["skills"]
            ],
            "tags": form["tags"],
        })

    # List once so we don't create duplicate placeholders on rerun. The
    # Registry API accepts same-name records (distinct recordIds), so the
    # earlier ConflictException path never fires — we have to filter by name
    # ourselves. Skip seeding whenever a real or placeholder record with that
    # name already exists (including APPROVED real ones from a2a-agent-registry/
    # deploy.py — we don't want to add a placeholder alongside them).
    existing_names: set[str] = set()
    try:
        paginator = registry_control.get_paginator("list_registry_records")
        # GA: structured filters; descriptorType="A2A" becomes
        # recordType="AGENT".
        for page in paginator.paginate(
                registryId=registry_id,
                filters=[{"name": "recordType", "values": ["AGENT"]}],
                maxResults=50):
            for rec in page.get("registryRecords", []):
                existing_names.add(rec.get("name", ""))
    except Exception as e:
        print(f"  [a2a-seed] list existing records failed: {e}")

    for demo in demos:
        if demo["name"] in existing_names:
            print(f"  [a2a-seed] {demo['name']} already exists — skip")
            continue
        try:
            # GA: recordType replaces descriptorType, `name` is the dedup key and
            # `displayName` holds the label, and the descriptor flattened to
            # a2aAgentCard.data. No dataSchemaVersion — the card's own
            # protocolVersion is what the service validates against, and it checks
            # the full A2A schema, so the card must be complete.
            resp = registry_control.create_registry_record(
                registryId=registry_id,
                name=demo["name"],
                displayName=demo["name"],
                description=demo["description"],
                recordType="AGENT",
                descriptors={
                    "a2aAgentCard": {"data": _build_card_definition(demo)},
                },
                recordVersion="0.1.0",
                clientToken=str(_uuid.uuid4()),
            )
        except registry_control.exceptions.ConflictException:
            print(f"  [a2a-seed] {demo['name']} already exists — skip")
            continue
        except Exception as e:
            print(f"  [a2a-seed] {demo['name']}: create failed — {e}")
            continue

        record_arn = resp.get("recordArn", "")
        record_id = record_arn.split("/")[-1] if record_arn else ""
        if not record_id:
            print(f"  [a2a-seed] {demo['name']}: could not extract recordId from arn {record_arn!r}")
            continue

        # Ownership row under the deploy-time admin user's sub.
        try:
            dynamo_table.put_item(Item={
                "userId": "__erp_owner__",
                "skillName": f"a2a:{record_id}",
                "recordType": "a2a",
                "ownerSub": admin_sub or "deploy-time-admin",
                "ownerEmail": admin_email or "",
                "createdAt": _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime()),
                "updatedAt": _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime()),
            })
        except Exception as e:
            print(f"  [a2a-seed] {demo['name']}: ownership-row write failed — {e}")

        # Poll out of CREATING, then submit for approval.
        deadline = _time.time() + 10
        while _time.time() < deadline:
            try:
                s = registry_control.get_registry_record(
                    registryId=registry_id, recordId=record_id
                ).get("status")
                if s != "CREATING":
                    break
            except Exception:
                pass
            _time.sleep(0.5)

        try:
            registry_control.submit_registry_record_for_approval(
                registryId=registry_id, recordId=record_id
            )
            print(f"  [a2a-seed] {demo['name']}: created + submitted ({record_id})")
        except Exception as e:
            print(f"  [a2a-seed] {demo['name']}: submit-for-approval failed — {e}")


# ─── AgentCore Optimization (target-based A/B routing) ───────────────────────
# Provisioned at deploy time — see docs/superpowers/specs/
# 2026-05-17-agentcore-optimization-target-based-design.md.

def _episodic_strategy_id(runtime_env: dict) -> str:
    """The EPISODIC strategy's id on this deployment's memory, or "".

    Needed because episodes are stored under
    `/strategy/{memoryStrategyId}/actor/{actorId}/`, so the retrieving code cannot
    construct the namespace from the actor alone (unlike facts / preferences /
    summaries, which are user-scoped).

    The memory id is read from the runtime env, where the agentcore CLI puts it as
    `MEMORY_<NAME>_ID`. NOTE the naming hazard: the var this function's caller sets
    is `MEMORY_STRATEGY_EPISODIC_ID`, which ALSO matches `MEMORY_*_ID`. The
    memory-id scan elsewhere in this script takes the first such match, so on a
    re-run it could pick up the strategy id and use it as a memory id. Hence the
    explicit exclusion below rather than a bare prefix test.
    """
    memory_id = ""
    for k, v in (runtime_env or {}).items():
        if (k.startswith("MEMORY_") and k.endswith("_ID")
                and k != "MEMORY_STRATEGY_EPISODIC_ID" and v):
            memory_id = v
            break
    if not memory_id:
        return ""
    try:
        ac = boto3.client("bedrock-agentcore-control", region_name=REGION)
        info = ac.get_memory(memoryId=memory_id)["memory"]
    except Exception as e:  # noqa: BLE001
        print(f"  Warning: get_memory({memory_id}) failed: {e}")
        return ""
    for s in info.get("strategies", []):
        if s.get("type") == "EPISODIC":
            return s.get("strategyId", "")
    return ""


def _runtime_short(runtime_id: str) -> str:
    """smarthome_smarthome-ee97ToCthI → smarthome_smarthome (drop the suffix)."""
    if "-" not in runtime_id:
        return runtime_id
    base, _, _ = runtime_id.rpartition("-")
    return base or runtime_id


def _ensure_runtime_endpoint(ac_control, runtime_id: str, name: str, version: str) -> str:
    """Create or look up a named runtime endpoint. Returns the endpoint ARN.
    On re-runs the existing endpoint's version pinning is preserved (admin
    may have repointed `treatment` via the CLI)."""
    try:
        resp = ac_control.create_agent_runtime_endpoint(
            agentRuntimeId=runtime_id,
            name=name,
            agentRuntimeVersion=str(version),
            description=f"AgentCore Optimization {name} variant",
        )
        return resp["agentRuntimeEndpointArn"]
    except ac_control.exceptions.ConflictException:
        existing = ac_control.get_agent_runtime_endpoint(
            agentRuntimeId=runtime_id, endpointName=name)
        return existing["agentRuntimeEndpointArn"]


def _catalog_metric_hint() -> str:
    """List the readable metrics per device, straight from the shared catalog.

    Built rather than hardcoded so the tool description can never drift from the
    fleet the Lambdas actually validate against.
    """
    try:
        path = os.path.join(PROJECT_ROOT, "shared", "device-catalog.json")
        with open(path, encoding="utf-8") as fh:
            catalog = json.load(fh)
    except Exception:
        return ""
    parts = []
    for d in catalog.get("devices", []):
        readable = [
            name for name, cap in (d.get("capabilities") or {}).items()
            if cap.get("type") == "readonly"
        ]
        if readable:
            parts.append(f"{d['deviceId']} ({', '.join(sorted(readable))})")
    return "; ".join(parts)


def _ensure_lambda_gateway_target(ac_control, gateway_id: str, name: str,
                                  lambda_arn: str, tool_schema: list) -> str:
    """Create-or-update a Lambda gateway target carrying an INLINE tool schema.

    Inline rather than S3 for the same reason the KB target was moved to inline
    below: `agentcore add gateway-target` uploads the schema to S3, which the
    Gateway may serve from cache, so a schema edit can appear to deploy and then
    not take effect. Inline makes the schema part of the target itself.

    Idempotent, and it overwrites the schema on re-runs so a description or
    parameter change actually lands.
    """
    existing_id = None
    paginator = ac_control.get_paginator("list_gateway_targets")
    for page in paginator.paginate(gatewayIdentifier=gateway_id):
        for t in page.get("items", []):
            if t.get("name") == name:
                existing_id = t["targetId"]
                break
        if existing_id:
            break

    target_configuration = {
        "mcp": {
            "lambda": {
                "lambdaArn": lambda_arn,
                "toolSchema": {"inlinePayload": tool_schema},
            },
        },
    }
    creds = [{"credentialProviderType": "GATEWAY_IAM_ROLE"}]

    if existing_id:
        ac_control.update_gateway_target(
            gatewayIdentifier=gateway_id,
            targetId=existing_id,
            name=name,
            targetConfiguration=target_configuration,
            credentialProviderConfigurations=creds,
        )
        print(f"  Updated gateway target {name} (inline schema, "
              f"{len(tool_schema)} tool(s))")
        return existing_id

    resp = ac_control.create_gateway_target(
        gatewayIdentifier=gateway_id,
        name=name,
        description=f"Lambda function target: {name}",
        targetConfiguration=target_configuration,
        credentialProviderConfigurations=creds,
    )
    print(f"  Created gateway target {name} (inline schema, "
          f"{len(tool_schema)} tool(s))")
    return resp["targetId"]


def _iot_query_tool_schema_base() -> list:
    """Tool schema for the read half of the device link (iot-query Lambda).

    `user_id` is added by `_iot_query_tool_schema` (tool_binding.with_user_id),
    not here. It used to be deliberately absent, so no model would see a field to
    fill in. But Cedar can only bind an argument the schema declares, and binding
    it is what stops a USER with a valid token from passing another user's sub
    straight to the Gateway. The model still never sees it: the text path wraps
    these tools and the voice path strips it from the specs
    (voice_session._strip_user_id_from_spec).
    """
    metric_hint = _catalog_metric_hint()
    return [
        {
            "name": "query_device_state",
            "description": (
                "Read the CURRENT state of the user's smart home devices — power, "
                "brightness, mode, speed, sensor readings, and whether the device "
                "is online. Pass device_id for one device, or nothing to get all "
                "of them. Use this to answer questions like 'is the living room "
                "light on', 'what is the temperature now', 'how full is the "
                "humidifier'. Do not guess device state; read it."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "device_id": {
                        "type": "string",
                        "description": (
                            "Exact device id from discover_devices, e.g. "
                            "living-sensor-1. Omit to read every device."
                        ),
                    },
                    "device_type": {
                        "type": "string",
                        "description": (
                            "Device type as a fallback when the id is unknown, e.g. "
                            "sensor, light, fan. Ambiguous when several devices "
                            "share a type — prefer device_id."
                        ),
                    },
                },
            },
        },
        {
            "name": "query_sensor_history",
            "description": (
                "Read a sensor metric's readings over a time window, with min / "
                "max / average / latest already computed. Use this for trends and "
                "past values ('temperature over the last 24 hours', 'was the air "
                "quality bad last night'), not for the current value — use "
                "query_device_state for that."
                + (f" Devices reporting metrics: {metric_hint}." if metric_hint else "")
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "device_id": {
                        "type": "string",
                        "description": (
                            "Exact device id of the reporting device, e.g. "
                            "living-sensor-1."
                        ),
                    },
                    "device_type": {
                        "type": "string",
                        "description": (
                            "Device type fallback when the id is unknown. Defaults "
                            "to sensor."
                        ),
                    },
                    "metric": {
                        "type": "string",
                        "description": (
                            "One metric to read, e.g. temperature, humidity, pm25, "
                            "co2, water_level, filter_life, bin_level. Omit for "
                            "every metric the device reports."
                        ),
                    },
                    "hours": {
                        "type": "integer",
                        "description": (
                            "Size of the window in hours, counted back from now. "
                            "1 to 168, default 24."
                        ),
                    },
                },
            },
        },
    ]


def _control_device_tool_schema_base() -> list:
    """Tool schema for the write half of the device link (iot-control Lambda).

    Two things were wrong with the schema this replaces, both dating from when the
    fleet was four devices of distinct types:

      - `device_id` was not declared at all, even though the Lambda has supported
        it for a while and its own comment says it is "what the agent should
        send". A caller could not address a specific unit through the Gateway.
      - `device_type` was REQUIRED. With 12 devices and several sharing a type,
        type-only addressing resolves to whichever comes first in the catalog —
        so a request for the bedroom light could act on the living room strip.
        Worse, a caller that correctly sent only `device_id` got a validation
        error from the Gateway before the Lambda ever saw it.

    Both are declared now and neither is required; the Lambda rejects a call that
    supplies neither. `device_type` stays for the voice agent's power-on loop and
    the existing skills, which were written against it.
    """
    catalog_hint = _catalog_device_hint()
    return [
        {
            "name": "control_device",
            "description": (
                "Send one command to one smart home device. Prefer `device_id` — "
                "it addresses a specific unit. `device_type` is a fallback that "
                "resolves to the FIRST device of that type, which is ambiguous "
                "when several share it. Out-of-range numbers are clamped rather "
                "than rejected and the reply says so, so report the value that "
                "was actually applied."
                # The schema is shared by every brand, and a brand may offer only
                # part of the catalog (its `deviceIds`), so the list is labelled as
                # the whole catalog: a device outside the caller's brand comes back
                # as "Unknown device" with the caller's own list.
                + (f" Devices in the full catalog (a brand may offer fewer; "
                   f"discover_devices returns this user's own): {catalog_hint}."
                   if catalog_hint else "")
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "device_id": {
                        "type": "string",
                        "description": (
                            "Exact device id from discover_devices, e.g. "
                            "bedroom-light-1. Preferred over device_type."
                        ),
                    },
                    "device_type": {
                        "type": "string",
                        "description": (
                            "Device type, used only when the id is unknown. "
                            "Resolves to the first device of the type."
                        ),
                    },
                    "command": {
                        "type": "object",
                        "description": (
                            "Command object. Must carry an `action` plus that "
                            "action's parameters, e.g. {\"action\": "
                            "\"setBrightness\", \"brightness\": 30} or "
                            "{\"action\": \"setPower\", \"power\": false}. Call "
                            "discover_devices for each device's actions and the "
                            "valid range of every parameter."
                        ),
                        "properties": {
                            "action": {
                                "type": "string",
                                "description": "The action to perform.",
                            },
                        },
                        "required": ["action"],
                    },
                },
                # Neither id nor type is required here: the Lambda accepts either
                # and errors when it gets neither. Requiring `device_type` is what
                # blocked id-only calls at the Gateway.
                "required": ["command"],
            },
        },
    ]


def _iot_query_tool_schema() -> list:
    """The device-read schema with `user_id` declared for the Cedar binding."""
    return tool_binding.with_user_id(_iot_query_tool_schema_base())


def _control_device_tool_schema() -> list:
    """The device-control schema with `user_id` declared for the Cedar binding."""
    return tool_binding.with_user_id(_control_device_tool_schema_base())


def _discover_devices_tool_schema() -> list:
    return tool_binding.with_user_id([{
        "name": "discover_devices",
        "description": (
            "Discover all smart home devices available to the current user. "
            "Returns a list of devices with their type, display name, and supported actions."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    }])


def _kb_tool_schema() -> list:
    """The KB schema. Its `user_id` is the caller's SUB, bound to principal.id like
    the device tools' (see tool_binding); the brand is read by the Lambda from the
    caller's binding, not passed (shared/kb_scopes.py)."""
    return tool_binding.with_user_id([{
        "name": "query_knowledge_base",
        "description": (
            "Query the enterprise knowledge base to retrieve relevant documents. "
            "Use this when users ask about company documents, product manuals, "
            "troubleshooting guides, or internal knowledge."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The search query to find relevant documents",
                },
            },
            "required": ["query"],
        },
    }])


def _catalog_device_hint() -> str:
    """One line per device: id, type and room, from the shared catalog."""
    try:
        path = os.path.join(PROJECT_ROOT, "shared", "device-catalog.json")
        with open(path, encoding="utf-8") as fh:
            catalog = json.load(fh)
    except Exception:
        return ""
    return "; ".join(
        f"{d['deviceId']} ({d['deviceType']}, {d.get('room', '?')})"
        for d in catalog.get("devices", [])
    )


def _nav_deeplink_tool_schema() -> list:
    """Tool schema for the navigation DeepLink Lambda.

    No `user_id` field: the mapping is identical for every user and the result is
    a static URL, so there is nothing to scope. This is why `navigate_to_page` is
    deliberately absent from the agent's scoped_suffixes list.
    """
    return [
        {
            "name": "navigate_to_page",
            "description": (
                "Resolve a request to open an app page into a superapp:// deep "
                "link the client can follow. Use it when the user asks to OPEN or "
                "GO TO a page ('open the group control page', '打开自动化任务页面') "
                "rather than to change a device. If nothing matches, the tool "
                "returns the list of available pages — relay those instead of "
                "inventing a link. Never construct a deep link yourself."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "page": {
                        "type": "string",
                        "description": (
                            "What the user asked to open, in their own words or as "
                            "a known page name (home, device_list, group_control, "
                            "light_effects, music_sync, video_sync, automation, "
                            "one_tap, sensor_history, settings)."
                        ),
                    },
                    "params": {
                        "type": "object",
                        "description": (
                            "Optional query parameters for the deep link, e.g. "
                            "{\"room\": \"living\"}."
                        ),
                    },
                },
                "required": ["page"],
            },
        },
    ]


def _ensure_gateway_can_invoke(ac_control, gateway_id: str, lambda_arns: list) -> None:
    """Let the Gateway's execution role invoke the given Lambdas.

    CreateGatewayTarget validates this up front and fails with
    "Gateway execution role lacks permission to invoke Lambda function ...",
    so this has to happen before the target is registered.

    The role's main policy (`...RoleDefaultPolicy...`) is owned by the agentcore
    CLI's CloudFormation stack and only lists the Lambdas that were attached via
    `agentcore add gateway-target` at project-creation time. Editing it would be
    overwritten on the next `agentcore deploy`, so this writes a SEPARATE inline
    policy.
    Rewritten on every run so drift gets corrected.
    """
    gw = ac_control.get_gateway(gatewayIdentifier=gateway_id)
    role_arn = gw.get("roleArn", "")
    if not role_arn:
        raise RuntimeError(f"gateway {gateway_id} has no roleArn")
    role_name = role_arn.split("/")[-1]

    resources = []
    for arn in lambda_arns:
        resources += [arn, f"{arn}:*"]

    iam = boto3.client("iam", region_name=REGION)
    iam.put_role_policy(
        RoleName=role_name,
        PolicyName="ToolTargetLambdaInvoke",
        PolicyDocument=json.dumps({
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Action": "lambda:InvokeFunction",
                "Resource": resources,
            }],
        }),
    )
    print(f"  Granted lambda:InvokeFunction on {len(lambda_arns)} function(s) "
          f"to gateway role {role_name}")
    # IAM is eventually consistent and CreateGatewayTarget reads the policy
    # synchronously, so a fresh grant is not yet visible to it.
    time.sleep(10)


def ensure_device_read_and_nav_tools(gateway_id: str, query_lambda_arn: str,
                                     nav_lambda_arn: str,
                                     skills_table_name: str,
                                     control_lambda_arn: str = "") -> list:
    """Register the device-read and navigation Gateway targets, then grant them.

    Two halves, both required — a target nobody is permitted to call is
    indistinguishable from a broken deploy:

    1. Register `SmartHomeDeviceQuery` (iot-query: query_device_state /
       query_sensor_history) and `SmartHomeNavigation` (nav-deeplink:
       navigate_to_page) as Lambda targets carrying inline tool schemas.
       iot-query shipped with CDK wiring and tests but was never registered, so
       the agent could not see it and "what is the temperature now" had no data
       source at all.
    2. Back-fill the new tools onto the brand and user layers that hold the
       gateway's tools, and rebuild their Cedar policies (`_grant_new_tools`). A
       layer's row lists tools by name, so a tool registered after the row was
       written is default-denied for everyone the row covers.

    Returns the tool names that were registered. Idempotent: re-running updates
    the schemas in place and skips rows that already hold the tools.
    """
    new_tool_names = []
    # tool -> the target it is registered on, which names its Cedar action.
    new_tools = {}
    if not gateway_id or not (query_lambda_arn or nav_lambda_arn or control_lambda_arn):
        return new_tool_names

    print("\nRegistering device-read and navigation Gateway targets...")
    ac_control = boto3.client("bedrock-agentcore-control", region_name=REGION)

    # Must precede CreateGatewayTarget — it validates the invoke permission and
    # rejects the target outright when it is missing.
    try:
        _ensure_gateway_can_invoke(
            ac_control, gateway_id,
            [a for a in (query_lambda_arn, nav_lambda_arn) if a])
    except Exception as e:
        print(f"  Warning: could not grant gateway invoke permission: {e}")

    if query_lambda_arn:
        try:
            _ensure_lambda_gateway_target(
                ac_control, gateway_id, "SmartHomeDeviceQuery",
                query_lambda_arn, _iot_query_tool_schema())
            new_tool_names += ["query_device_state", "query_sensor_history"]
            new_tools.update(query_device_state="SmartHomeDeviceQuery",
                             query_sensor_history="SmartHomeDeviceQuery")
        except Exception as e:
            print(f"  Warning: Failed to register device-query target: {e}")
    else:
        print("  Skipped device-query target — stack has no IoTQueryLambdaArn "
              "output yet (re-run cdk deploy).")

    if nav_lambda_arn:
        try:
            _ensure_lambda_gateway_target(
                ac_control, gateway_id, "SmartHomeNavigation",
                nav_lambda_arn, _nav_deeplink_tool_schema())
            new_tool_names.append("navigate_to_page")
            new_tools["navigate_to_page"] = "SmartHomeNavigation"
        except Exception as e:
            print(f"  Warning: Failed to register navigation target: {e}")
    else:
        print("  Skipped navigation target — stack has no NavDeepLinkLambdaArn "
              "output yet (re-run cdk deploy).")

    # Re-register the existing control target with a corrected schema. It was
    # created when the fleet was four devices of distinct types: `device_id` was
    # not declared at all and `device_type` was required, so a caller could not
    # address a specific unit and an id-only call was rejected by the Gateway
    # before the Lambda saw it. The Lambda has accepted `device_id` for a while.
    if control_lambda_arn:
        try:
            _ensure_lambda_gateway_target(
                ac_control, gateway_id, "SmartHomeDeviceControl",
                control_lambda_arn, _control_device_tool_schema())
            # Not appended to new_tool_names: control_device already has a Cedar
            # policy and users already hold it. Re-granting would be a no-op that
            # rebuilds a working policy for nothing.
            print("  Updated control_device schema (device_id now addressable, "
                  "device_type no longer required)")
        except Exception as e:
            print(f"  Warning: Failed to update the device-control target: {e}")

    if not new_tool_names:
        return new_tool_names

    print("\nGranting the new tools to existing layers and rebuilding Cedar "
          "policies...")
    try:
        skills_table = boto3.resource(
            "dynamodb", region_name=REGION).Table(skills_table_name)
        if not _grant_new_tools(ac_control, gateway_id, skills_table, new_tools):
            print("  Warning: the new tools are not enforced as the rows say; see "
                  "the VERIFY FAIL lines above")
    except Exception as e:
        print(f"  Warning: new-tool grant/policy step failed: {e}")

    return new_tool_names


def _grant_new_tools(ac_control, gateway_id: str, skills_table, new_tools: dict) -> bool:
    """Give newly registered tools to the layers that hold the gateway's tools,
    then rebuild and read back their Cedar policies.

    `new_tools` maps each tool to the target it is registered on, which names its
    Cedar action (`{target}___{tool}`). Which rows gain a tool is
    `tool_grants.backfill`: brand and user rows that already grant something and
    do not deny it.

    Every row is written FIRST and each tool's policies are rebuilt once
    afterwards, from every layer, through tool_grants.rebuild: the code path the
    admin API's permission save uses. This used to replay one user's save through
    the admin Lambda instead. Once saves rebuilt only the tools whose membership
    moved, that replay rebuilt nothing at all; and a rebuild from user rows alone
    would have dropped every brand permit and every block on the next deploy.

    Returns True when every policy reads back ACTIVE and saying what the rows say.
    """
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    granted, errors = [], []
    for row in tool_grants.scan_rows(skills_table):
        missing = tool_grants.backfill(row, new_tools)
        if not missing:
            continue
        try:
            skills_table.update_item(
                Key={"userId": row["userId"], "skillName": tool_grants.PERMISSIONS_SK},
                UpdateExpression="SET allowedTools = :t, updatedAt = :u",
                ExpressionAttributeValues={
                    ":t": sorted(set(tool_grants.tool_names(row.get("allowedTools")))
                                 | set(missing)),
                    ":u": now,
                },
            )
            granted.append(row["userId"])
        except Exception as e:
            errors.append(f"{row['userId']}: {e}")
    brand_rows = sum(1 for key in granted if tool_grants.layer_of(key) == tool_grants.BRAND)
    print(f"  Granted {sorted(new_tools)} to {len(granted)} row(s): {brand_rows} brand, "
          f"{len(granted) - brand_rows} user")
    for err in errors:
        print(f"  Warning: row update failed for {err}")

    gw = ac_control.get_gateway(gatewayIdentifier=gateway_id)
    engine_arn = (gw.get("policyEngineConfiguration") or {}).get("arn", "")
    if not engine_arn:
        print("  No policy engine is attached to the gateway, so nothing enforces "
              "tool grants yet and there is no policy to rebuild (the admin API "
              "attaches one on the first permission save)")
        return not errors
    targets = [
        (tool_grants.Target(tool=tool, action_name=f"{target}___{tool}",
                            gateway_arn=gw["gatewayArn"],
                            engine_id=engine_arn.rsplit("/", 1)[-1],
                            control=ac_control, region=REGION),
         set(tool_grants.KINDS))
        for tool, target in sorted(new_tools.items())
    ]
    rows = tool_grants.scan_rows(skills_table)
    failures = tool_grants.rebuild(skills_table, targets, rows, now=now, timeout=180)
    problems = tool_grants.verify(skills_table, targets, rows)
    reported = set()
    for f in failures + problems:
        if (f["policy"], f["status"]) not in reported:
            reported.add((f["policy"], f["status"]))
            print(f"  VERIFY FAIL: {f['policy']} is {f['status']}: {f['reason']}")
    if not (failures or problems):
        for target, _ in targets:
            layers = tool_grants.layers_for(target.tool, rows)
            print(f"  VERIFY {target.tool}: ACTIVE, as the rows say (permit: "
                  f"platform={layers.platform} brands={list(layers.brands)} "
                  f"users={len(layers.users)}; forbid: brands="
                  f"{list(layers.denied_brands)} users={len(layers.denied_users)})")
    return not (errors or failures or problems)


def _ensure_role(iam, name: str, trust_service: str, inline_policy: dict, description: str) -> str:
    """Create-or-update an IAM role with the given trust policy and inline policy."""
    trust = {
        "Version": "2012-10-17",
        "Statement": [{
            "Effect": "Allow",
            "Principal": {"Service": trust_service},
            "Action": "sts:AssumeRole",
        }],
    }
    try:
        r = iam.create_role(RoleName=name, AssumeRolePolicyDocument=json.dumps(trust),
                            Description=description)
        arn = r["Role"]["Arn"]
        print(f"  [opt-infra] Created IAM role {name}")
    except iam.exceptions.EntityAlreadyExistsException:
        arn = iam.get_role(RoleName=name)["Role"]["Arn"]
    # Always overwrite the inline policy so drift gets corrected on every run.
    iam.put_role_policy(RoleName=name, PolicyName="Default",
                        PolicyDocument=json.dumps(inline_policy))
    return arn


def _ensure_gateway(ac_control, name: str, role_arn: str, authorizer_type: str = "AWS_IAM",
                    authorizer: dict | None = None):
    """Create-or-look-up a gateway by name. Returns (gateway_id, gateway_arn).
    Blocks until status leaves CREATING so subsequent CreateGatewayTarget
    calls don't ValidationException."""
    paginator = ac_control.get_paginator("list_gateways")
    found_id = None
    for page in paginator.paginate():
        for g in page.get("items", []):
            if g.get("name") == name:
                found_id = g["gatewayId"]
                break
        if found_id:
            break
    if found_id is None:
        kwargs = {}
        if authorizer:
            kwargs["authorizerConfiguration"] = authorizer
        resp = ac_control.create_gateway(
            name=name, roleArn=role_arn, authorizerType=authorizer_type,
            description="AgentCore Optimization gateway (target-based A/B routing)",
            **kwargs,
        )
        found_id = resp["gatewayId"]
        print(f"  [opt-infra] Created gateway {name} = {found_id}")
    # Poll until READY (typically <30s for fresh creates).
    for _ in range(60):
        full = ac_control.get_gateway(gatewayIdentifier=found_id)
        status = full.get("status", "")
        if status not in ("CREATING", "UPDATING"):
            return full["gatewayId"], full["gatewayArn"]
        time.sleep(2)
    full = ac_control.get_gateway(gatewayIdentifier=found_id)
    return full["gatewayId"], full["gatewayArn"]


def _ensure_gateway_target(ac_control, gateway_id: str, name: str,
                           runtime_arn: str, qualifier: str):
    """Create-or-look-up an AgentCore-runtime gateway target."""
    paginator = ac_control.get_paginator("list_gateway_targets")
    for page in paginator.paginate(gatewayIdentifier=gateway_id):
        for t in page.get("items", []):
            if t.get("name") == name:
                return t["targetId"]
    resp = ac_control.create_gateway_target(
        gatewayIdentifier=gateway_id, name=name,
        targetConfiguration={"http": {"agentcoreRuntime": {
            "arn": runtime_arn, "qualifier": qualifier,
        }}},
        # The user's own bearer goes through to the runtime, which validates it
        # and hands it to the container as `Authorization`. GATEWAY_IAM_ROLE is
        # refused by a CUSTOM_JWT runtime.
        credentialProviderConfigurations=[
            {"credentialProviderType": "JWT_PASSTHROUGH"},
        ],
    )
    print(f"  [opt-infra] Created gateway target {name} → {qualifier}")
    return resp["targetId"]


def _ensure_online_eval_config(ac_control, name: str, log_group: str,
                               service_name: str, role_arn: str) -> str:
    """Create-or-look-up an online-eval config. Returns its ARN."""
    paginator = ac_control.get_paginator("list_online_evaluation_configs")
    for page in paginator.paginate():
        for c in page.get("onlineEvaluationConfigs", []):
            if c.get("onlineEvaluationConfigName") == name:
                return c["onlineEvaluationConfigArn"]
    resp = ac_control.create_online_evaluation_config(
        onlineEvaluationConfigName=name,
        description=f"Per-variant online eval for AgentCore Optimization ({name})",
        dataSourceConfig={"cloudWatchLogs": {
            "logGroupNames": [log_group],
            "serviceNames": [service_name],
        }},
        evaluators=[
            {"evaluatorId": "Builtin.GoalSuccessRate"},
            {"evaluatorId": "Builtin.Helpfulness"},
        ],
        rule={
            "samplingConfig": {"samplingPercentage": 100.0},
            "sessionConfig": {"sessionTimeoutMinutes": 5},
        },
        evaluationExecutionRoleArn=role_arn,
        enableOnCreate=True,
        clientToken=str(uuid.uuid4()),
    )
    print(f"  [opt-infra] Created online-eval config {name}")
    return resp["onlineEvaluationConfigArn"]


# The A/B gateway. CUSTOM_JWT with JWT_PASSTHROUGH targets, because the runtimes
# behind it are CUSTOM_JWT and refuse the gateway's own IAM role ("Authorization
# method mismatch"). A gateway's authorizer type cannot be changed in place, so this
# is a NEW gateway; the old AWS_IAM `smarthome-optimization-gateway` is left as it
# was (past A/B test records still name it) and is no longer routed to.
# Bedrock writes the chunk text and its own metadata blob into every vector. Left
# filterable they count against S3 Vectors' 2 KB of filterable metadata per vector
# and longer chunks fail to ingest; non-filterable they still come back with each
# result. Our own keys (scope / brand / owner, shared/kb_scopes.py) stay filterable.
KB_INDEX_METADATA_CONFIGURATION = {
    "nonFilterableMetadataKeys": ["AMAZON_BEDROCK_TEXT", "AMAZON_BEDROCK_METADATA"],
}

OPTIMIZATION_GATEWAY_NAME = "smarthome-optimization-gw-jwt"


def _lookup_optimization_infra(runtime_id: str, account: str,
                               region: str) -> dict:
    """Read-only recovery path for the optimization env vars.

    `_ensure_optimization_infra` provisions AND returns the ARNs in one shot, so
    when it raises partway through (e.g. a transient throttle on one of the two
    online-eval creates) the caller gets NOTHING back and the admin Lambda ends
    up with no `OPTIMIZATION_GATEWAY_ARN` — the console then fails every
    `POST /optimization/ab-tests` with `ConfigurationError` even though the
    gateway, targets, endpoints and eval configs are all live in the account.
    This function looks up whatever already exists so the patch block can still
    populate the env. Returns only the keys it could resolve.
    """
    ac = boto3.client("bedrock-agentcore-control", region_name=region)
    found = {}
    try:
        paginator = ac.get_paginator("list_gateways")
        for page in paginator.paginate():
            for g in page.get("items", []):
                if g.get("name") == OPTIMIZATION_GATEWAY_NAME:
                    gw_id = g["gatewayId"]
                    found["OPTIMIZATION_GATEWAY_ID"] = gw_id
                    found["OPTIMIZATION_GATEWAY_ARN"] = (
                        f"arn:aws:bedrock-agentcore:{region}:{account}:gateway/{gw_id}"
                    )
                    break
    except Exception as e:
        print(f"  [opt-infra] lookup: list_gateways failed: {e}")
    for ep, key in (("control", "CONTROL_ENDPOINT_ARN"),
                    ("treatment", "TREATMENT_ENDPOINT_ARN")):
        found[key] = (f"arn:aws:bedrock-agentcore:{region}:{account}:runtime/"
                      f"{runtime_id}/runtime-endpoint/{ep}")
    try:
        paginator = ac.get_paginator("list_online_evaluation_configs")
        names = {"smarthome_control_online_eval": "CONTROL_ONLINE_EVAL_ARN",
                 "smarthome_treatment_online_eval": "TREATMENT_ONLINE_EVAL_ARN"}
        for page in paginator.paginate():
            for c in page.get("onlineEvaluationConfigs", []):
                key = names.get(c.get("onlineEvaluationConfigName"))
                if key:
                    found[key] = c["onlineEvaluationConfigArn"]
    except Exception as e:
        print(f"  [opt-infra] lookup: list_online_evaluation_configs failed: {e}")
    try:
        boto3.client("iam", region_name=region).get_role(
            RoleName="smarthome-abtest-execution-role")
        found["AB_TEST_ROLE_ARN"] = (
            f"arn:aws:iam::{account}:role/smarthome-abtest-execution-role")
    except Exception:
        pass
    return found


def _ensure_optimization_infra(runtime_id: str, runtime_arn: str,
                               account: str, region: str,
                               authorizer: dict | None = None) -> dict:
    """Provision the dedicated optimization gateway + runtime endpoints +
    online-eval configs + supporting IAM roles. Idempotent."""
    print("Provisioning AgentCore Optimization infrastructure…")
    ac_control = boto3.client("bedrock-agentcore-control", region_name=region)
    iam = boto3.client("iam", region_name=region)

    # 1. Two named runtime endpoints, both initially pinned to the latest version.
    rt_info = ac_control.get_agent_runtime(agentRuntimeId=runtime_id)
    latest_version = rt_info.get("agentRuntimeVersion") or "1"
    control_ep_arn = _ensure_runtime_endpoint(ac_control, runtime_id, "control", latest_version)
    treatment_ep_arn = _ensure_runtime_endpoint(ac_control, runtime_id, "treatment", latest_version)

    # 2. A/B-test execution role (full agentcore + agentcore-control + logs +
    #    bedrock for evaluator LLM calls). Per the canonical sample notebook.
    ab_role_arn = _ensure_role(
        iam, name="smarthome-abtest-execution-role",
        trust_service="bedrock-agentcore.amazonaws.com",
        description="Execution role for AgentCore A/B tests",
        inline_policy={
            "Version": "2012-10-17",
            "Statement": [
                {"Effect": "Allow", "Action": [
                    "bedrock-agentcore:*", "bedrock-agentcore-control:*",
                ], "Resource": "*"},
                {"Effect": "Allow", "Action": [
                    "logs:DescribeLogGroups", "logs:DescribeIndexPolicies",
                    "logs:PutIndexPolicy", "logs:StartQuery", "logs:GetQueryResults",
                    "logs:StopQuery", "logs:FilterLogEvents", "logs:GetLogEvents",
                    "logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents",
                ], "Resource": "*"},
                {"Effect": "Allow", "Action": ["bedrock:InvokeModel", "bedrock:Retrieve"],
                 "Resource": "*"},
            ],
        },
    )

    # 3. Gateway role (forwards to runtime endpoints).
    gw_role_arn = _ensure_role(
        iam, name="smarthome-optimization-gateway-role",
        trust_service="bedrock-agentcore.amazonaws.com",
        description="IAM role for the AgentCore Optimization gateway",
        inline_policy={
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Action": [
                    "bedrock-agentcore:InvokeAgentRuntime",
                    "bedrock-agentcore:InvokeAgentRuntimeForUser",
                ],
                "Resource": [
                    f"arn:aws:bedrock-agentcore:{region}:{account}:runtime/{runtime_id}",
                    f"arn:aws:bedrock-agentcore:{region}:{account}:runtime/{runtime_id}/runtime-endpoint/*",
                ],
            }],
        },
    )

    # 4. Online-eval execution role.
    online_eval_role_arn = _ensure_role(
        iam, name="smarthome-optimization-online-eval-role",
        trust_service="bedrock-agentcore.amazonaws.com",
        description="Execution role for per-variant online evaluation configs",
        inline_policy={
            "Version": "2012-10-17",
            "Statement": [
                {"Effect": "Allow", "Action": [
                    "logs:DescribeLogGroups", "logs:DescribeIndexPolicies",
                    "logs:PutIndexPolicy", "logs:StartQuery", "logs:GetQueryResults",
                    "logs:StopQuery", "logs:FilterLogEvents", "logs:GetLogEvents",
                    "logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents",
                ], "Resource": "*"},
                {"Effect": "Allow", "Action": ["bedrock:InvokeModel"], "Resource": "*"},
            ],
        },
    )

    # 5. Optimization gateway.
    opt_gw_id, opt_gw_arn = _ensure_gateway(
        ac_control, name=OPTIMIZATION_GATEWAY_NAME,
        role_arn=gw_role_arn, authorizer_type="CUSTOM_JWT", authorizer=authorizer,
    )

    # 6. Two AgentCore-runtime gateway targets.
    _ensure_gateway_target(ac_control, opt_gw_id, "smarthome-control",
                           runtime_arn=runtime_arn, qualifier="control")
    _ensure_gateway_target(ac_control, opt_gw_id, "smarthome-treatment",
                           runtime_arn=runtime_arn, qualifier="treatment")

    # 7. Per-endpoint online-eval configs. Each endpoint emits spans to its
    #    own log group (suffixed with the endpoint name).
    short = _runtime_short(runtime_id)
    # AgentCore name regex `[a-zA-Z][a-zA-Z0-9_]{0,47}` rejects hyphens, so
    # use underscores. Spec called these "smarthome-{control,treatment}-online-eval"
    # but the constraint forces an underscore form.
    control_eval_arn = _ensure_online_eval_config(
        ac_control, name="smarthome_control_online_eval",
        log_group=f"/aws/bedrock-agentcore/runtimes/{runtime_id}-control",
        service_name=f"{short}.control",
        role_arn=online_eval_role_arn,
    )
    treatment_eval_arn = _ensure_online_eval_config(
        ac_control, name="smarthome_treatment_online_eval",
        log_group=f"/aws/bedrock-agentcore/runtimes/{runtime_id}-treatment",
        service_name=f"{short}.treatment",
        role_arn=online_eval_role_arn,
    )

    # 8. Initialize the toggle DDB row to false (only if missing).
    ddb = boto3.resource("dynamodb", region_name=region).Table("smarthome-skills")
    toggle_sk = "__opt_routing_enabled__"
    existing = ddb.get_item(
        Key={"userId": "__global__", "skillName": toggle_sk}
    ).get("Item")
    if not existing:
        ddb.put_item(Item={
            "userId": "__global__",
            "skillName": toggle_sk,
            "value": False,
            "updatedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "updatedBy": "setup-agentcore.py",
        })
        print(f"  [opt-infra] Initialized {toggle_sk} = false")

    return {
        "OPTIMIZATION_GATEWAY_ID": opt_gw_id,
        "OPTIMIZATION_GATEWAY_ARN": opt_gw_arn,
        "CONTROL_ENDPOINT_ARN": control_ep_arn,
        "TREATMENT_ENDPOINT_ARN": treatment_ep_arn,
        "CONTROL_ONLINE_EVAL_ARN": control_eval_arn,
        "TREATMENT_ONLINE_EVAL_ARN": treatment_eval_arn,
        "AB_TEST_ROLE_ARN": ab_role_arn,
    }


WEBSEARCH_GATEWAY_NAME = "smarthome-websearch-gw"
# The web-search connector is offered in us-east-1 only. Measured, because the
# error does not say so: `create_gateway_target` in us-west-2 answers
# "Connector integration web-search is not available for this account", which
# reads as an entitlement problem and sent the first attempt looking at IAM.
WEBSEARCH_REGION = "us-east-1"
# Pinned rather than left to the default. 1.2.0 is the first version exposing
# request-level `filters` (domain include/exclude, published-date bounds), which
# the security sub-agent uses to scope an advisory lookup to vendor domains.
WEBSEARCH_CONNECTOR_VERSION = "1.2.0"


def _ensure_websearch_gateway(tools_gateway_id: str, discovery_url: str,
                              audience: str, region: str) -> dict:
    """Provision the web-search gateway and its connector target. Idempotent.

    A SECOND gateway, in a DIFFERENT region, for one tool. Both halves of that are
    forced rather than chosen:

      - Region: the connector is not offered in us-west-2 (see WEBSEARCH_REGION).
      - Separate gateway: a gateway is regional, so the tool cannot be a target on
        the us-west-2 tools gateway even though every other tool is.

    It reuses the tools gateway's service role (IAM is global) and its Cognito
    authorizer config, `audience` included (the tools exchange audience), so the
    token an agent exchanged for the tools gateway authorizes both and a user's
    idToken authorizes neither. That the
    discovery URL names a us-west-2 user pool while the gateway lives in us-east-1
    is fine and is verified live — the URL is just HTTPS.

    Returns {"gatewayId", "gatewayUrl", "region"}, or {} when the connector is
    unavailable. Empty must degrade to "web search is absent" rather than to a
    failed deploy: it is an added capability, not a dependency.
    """
    ac_home = boto3.client("bedrock-agentcore-control", region_name=region)
    ac = boto3.client("bedrock-agentcore-control", region_name=WEBSEARCH_REGION)

    try:
        tools_gw = ac_home.get_gateway(gatewayIdentifier=tools_gateway_id)
        role_arn = tools_gw["roleArn"]
    except Exception as exc:  # noqa: BLE001
        print(f"  [websearch] Cannot read the tools gateway role ({exc}) — skipped")
        return {}

    # The gateway's service role must be allowed to invoke the connector. The
    # resource is service-owned and per-region, so both regions are granted: the
    # role is shared, and granting only one leaves a target that is READY and
    # fails at call time.
    try:
        iam = boto3.client("iam")
        iam.put_role_policy(
            RoleName=role_arn.split("/")[-1],
            PolicyName="AgentCoreWebSearchInvoke",
            PolicyDocument=json.dumps({
                "Version": "2012-10-17",
                "Statement": [{
                    "Sid": "InvokeWebSearch",
                    "Effect": "Allow",
                    "Action": "bedrock-agentcore:InvokeWebSearch",
                    "Resource": [
                        f"arn:aws:bedrock-agentcore:{WEBSEARCH_REGION}:aws:tool/web-search.v1",
                        f"arn:aws:bedrock-agentcore:{region}:aws:tool/web-search.v1",
                    ],
                }],
            }),
        )
        print("  [websearch] Granted InvokeWebSearch to the gateway service role")
    except Exception as exc:  # noqa: BLE001
        print(f"  [websearch] Warning: could not grant InvokeWebSearch: {exc}")

    # Look up an existing gateway by name before creating one.
    gw_id = ""
    gw_url = ""
    try:
        paginator = ac.get_paginator("list_gateways")
        for page in paginator.paginate():
            for gw in page.get("items", []):
                if gw.get("name") == WEBSEARCH_GATEWAY_NAME:
                    gw_id = gw.get("gatewayId", "")
                    break
            if gw_id:
                break
    except Exception as exc:  # noqa: BLE001
        print(f"  [websearch] Warning: could not list gateways: {exc}")

    if not gw_id:
        try:
            resp = ac.create_gateway(
                name=WEBSEARCH_GATEWAY_NAME,
                description=(
                    "Web Search connector target for the smart home orchestrator. "
                    f"In {WEBSEARCH_REGION} because the connector is not offered "
                    f"in {region}."
                ),
                roleArn=role_arn,
                protocolType="MCP",
                authorizerType="CUSTOM_JWT",
                authorizerConfiguration={"customJWTAuthorizer": {
                    "discoveryUrl": discovery_url,
                    "allowedAudience": [audience],
                }},
            )
            gw_id = resp["gatewayId"]
            gw_url = resp.get("gatewayUrl", "")
            print(f"  [websearch] Created gateway {gw_id} in {WEBSEARCH_REGION}")
        except Exception as exc:  # noqa: BLE001
            print(f"  [websearch] Warning: gateway creation failed ({exc}) — "
                  f"web search will be absent")
            return {}

    # Wait for READY; CreateGatewayTarget on a CREATING gateway is rejected.
    for _ in range(30):
        try:
            got = ac.get_gateway(gatewayIdentifier=gw_id)
        except Exception:  # noqa: BLE001
            break
        gw_url = got.get("gatewayUrl", gw_url)
        if got.get("status") != "CREATING":
            break
        time.sleep(4)

    # The connector target. Already-exists is the normal case on a re-run.
    existing = set()
    try:
        for t in ac.list_gateway_targets(gatewayIdentifier=gw_id).get("items", []):
            existing.add(t.get("name", ""))
    except Exception as exc:  # noqa: BLE001
        print(f"  [websearch] Warning: could not list targets: {exc}")

    if "SmartHomeWebSearch" not in existing:
        try:
            ac.create_gateway_target(
                gatewayIdentifier=gw_id,
                name="SmartHomeWebSearch",
                targetConfiguration={"mcp": {"connector": {
                    "source": {"connectorId": "web-search",
                               "version": WEBSEARCH_CONNECTOR_VERSION},
                    "configurations": [{"name": "WebSearch", "parameterValues": {}}],
                }}},
                credentialProviderConfigurations=[
                    {"credentialProviderType": "GATEWAY_IAM_ROLE"}],
            )
            print(f"  [websearch] Created target SmartHomeWebSearch "
                  f"(connector v{WEBSEARCH_CONNECTOR_VERSION})")
        except Exception as exc:  # noqa: BLE001
            # The most likely cause is the connector being unavailable in this
            # account or region. Say which tool is missing, not just that a call
            # failed, or the next person greps for "WebSearch" and finds nothing.
            print(f"  [websearch] Warning: connector target failed ({exc}) — "
                  f"the WebSearch tool will not appear on the Tool Policy page")
    else:
        print("  [websearch] Target SmartHomeWebSearch already present")

    return {"gatewayId": gw_id, "gatewayUrl": gw_url, "region": WEBSEARCH_REGION}


def _ensure_bundles_runtime(primary_runtime_id: str, primary_runtime_arn: str,
                            region: str) -> dict:
    """Provision the bundles runtime — same container image as the primary
    runtime, plus ENABLE_BUNDLE_HOOK=1 so the agent registers a Strands
    BeforeModelCallEvent hook that overrides system_prompt from W3C
    baggage. Idempotent: creates on first run, updates on subsequent runs.

    Returns: {"runtimeId": ..., "runtimeArn": ...}
    """
    ac = boto3.client("bedrock-agentcore-control", region_name=region)

    # Mirror everything from the primary runtime: same artifact (whether
    # container image or S3 code-zip), same role, same network/auth/
    # protocol/headers/filesystem config — so the two runtimes are
    # byte-identical at the agent business-code level. The only diverging
    # field is environmentVariables.ENABLE_BUNDLE_HOOK.
    primary = ac.get_agent_runtime(agentRuntimeId=primary_runtime_id)
    primary_artifact = primary["agentRuntimeArtifact"]
    role_arn = primary["roleArn"]
    network = primary["networkConfiguration"]
    auth = primary.get("authorizerConfiguration")
    proto = primary.get("protocolConfiguration")
    headers_cfg = primary.get("requestHeaderConfiguration")
    fs_cfg = primary.get("filesystemConfigurations")

    # Neither arm allowlists `Authorization`: the idToken stops at the edge. Whatever
    # the primary happens to carry, the copy is made without it.
    allow = runtime_inbound.header_allowlist(
        (headers_cfg or {}).get("requestHeaderAllowlist"))
    headers_cfg = {"requestHeaderAllowlist": allow} if allow else None

    bundles_name = "smarthome_bundles"

    # Look up existing
    paginator = ac.get_paginator("list_agent_runtimes")
    found_id = None
    for page in paginator.paginate():
        for rt in page.get("agentRuntimes", []):
            if rt.get("agentRuntimeName") == bundles_name:
                found_id = rt["agentRuntimeId"]
                break
        if found_id:
            break

    # The role is the text runtime's, and a CLI 1.x deploy lets only that runtime
    # assume it (runtime_inbound, "What a CLI 1.x deploy leaves behind").
    admitted = runtime_inbound.admit_runtimes(
        boto3.client("iam", region_name=region), role_arn.split("/")[-1], region,
        runtime_inbound.role_account(role_arn),
        [primary["agentRuntimeName"], bundles_name])
    if admitted:
        print(f"  [bundles-runtime] role trust now also admits {admitted}")
        time.sleep(10)  # IAM propagation before the runtime is created with it

    bundles_env = dict(primary.get("environmentVariables", {}))
    bundles_env["ENABLE_BUNDLE_HOOK"] = "1"

    base_kwargs = dict(
        agentRuntimeArtifact=primary_artifact,
        networkConfiguration=network,
        roleArn=role_arn,
        environmentVariables=bundles_env,
    )
    if auth:
        base_kwargs["authorizerConfiguration"] = auth
    if proto:
        base_kwargs["protocolConfiguration"] = proto
    if headers_cfg:
        base_kwargs["requestHeaderConfiguration"] = headers_cfg
    if fs_cfg:
        base_kwargs["filesystemConfigurations"] = fs_cfg

    if found_id is None:
        # Created on the primary's platform so the two arms differ only in the
        # env var. An update that omits platformVersion keeps it, so the update
        # branch below needs nothing.
        resp = ac.create_agent_runtime(
            agentRuntimeName=bundles_name,
            platformVersion=primary.get("platformVersion") or "V1",
            **base_kwargs)
        rt_id = resp["agentRuntimeId"]
        rt_arn = resp["agentRuntimeArn"]
        print(f"  [bundles-runtime] Created {bundles_name} runtimeId={rt_id}")
    else:
        rt_id = found_id
        # Full-PUT safe: every field the bundles runtime has and the primary does
        # not dictate (metadata, lifecycle) is passed back rather than cleared.
        runtime_inbound.update_runtime(
            ac, rt_id, authorizer=auth, env_updates=bundles_env,
            # environmentVariables REPLACED, not merged: the two A/B arms must
            # differ only in ENABLE_BUNDLE_HOOK, so nothing of the bundles
            # runtime's own past env may survive.
            overrides={k: base_kwargs[k] for k in (
                "agentRuntimeArtifact", "networkConfiguration", "roleArn",
                "environmentVariables", "protocolConfiguration",
                "filesystemConfigurations")
                if k in base_kwargs})
        rt_arn = ac.get_agent_runtime(agentRuntimeId=rt_id)["agentRuntimeArn"]
        print(f"  [bundles-runtime] Updated {bundles_name} runtimeId={rt_id}")
    if auth:
        runtime_inbound.verify_inbound(ac, rt_id, auth, "bundles runtime")
    # The two arms share one role, and its token-exchange grant names the
    # workload identity of each.
    _grant_runtime_exchange(ac, [primary, ac.get_agent_runtime(agentRuntimeId=rt_id)])

    return {"runtimeId": rt_id, "runtimeArn": rt_arn}


def _stop_recorded_sessions(kind: str, runtime_arn: str, table_name: str,
                            outputs: dict) -> None:
    """Stop every recorded `kind` session so the fresh CodeZip takes effect.

    Without this, existing sessions keep serving stale code until they idle out
    (observed up to several minutes after a redeploy). The runtimes are
    CUSTOM_JWT, which refuses SigV4 for StopRuntimeSession too, so this signs in
    as the admin and stops each session with that bearer.
    """
    try:
        bearer = admin_credentials.admin_id_token(outputs, REGION)
        table = boto3.resource("dynamodb", region_name=REGION).Table(table_name)
        # `kind` is a DynamoDB reserved word — alias it.
        items = table.scan(
            FilterExpression="#k = :k",
            ExpressionAttributeNames={"#k": "kind"},
            ExpressionAttributeValues={":k": kind},
            ProjectionExpression="sessionId",
        ).get("Items", [])
        stopped = 0
        for item in items:
            sid = item.get("sessionId")
            if not sid:
                continue
            try:
                if runtime_inbound.stop_session(bearer, runtime_arn, sid, REGION):
                    stopped += 1
            except Exception as e:  # noqa: BLE001
                print(f"    Warning: could not stop {kind} session {sid}: {e}")
        print(f"  Stopped {stopped} active {kind} runtime session(s) so the fresh "
              f"CodeZip takes effect")
    except Exception as e:  # noqa: BLE001
        print(f"  Warning: {kind} session invalidation skipped: {e}")


def _grant_runtime_exchange(ac, infos: list) -> None:
    """Grant the role these runtimes share the right to exchange through the
    agent's provider."""
    role = infos[0]["roleArn"].split("/")[-1]
    iam = boto3.client("iam", region_name=REGION)
    exchange_ops.grant(iam, ac, role, [exchange_ops.workload_identity_arn(i) for i in infos],
                       token_exchange.AGENT_PROVIDER)
    print(f"  {token_exchange.ROLE_POLICY_NAME} on {role} ({token_exchange.AGENT_PROVIDER})")


# CLI 1.x: no flags. It asks nothing unless the project declares no resources,
# where `--yes` would mean "delete the stack"; stdin is closed so that even then
# it cannot wait on a prompt.
AGENTCORE_DEPLOY = "agentcore deploy < /dev/null"


def _add_lambda_target(name: str, lambda_arn: str, schema_file: str) -> str:
    """The `agentcore add gateway-target` command for a Lambda target. CLI 1.x takes
    the target as the JSON object it stores in agentcore.json."""
    target = json.dumps({
        "name": name, "targetType": "lambdaFunctionArn",
        "lambdaFunctionArn": {"lambdaArn": lambda_arn, "toolSchemaFile": schema_file},
    })
    return (f"agentcore add gateway-target --gateway SmartHomeGateway "
            f"--target-configuration '{target}'")


def _declare_jwt_in_agentcore_json(rt: dict, authorizer: dict) -> None:
    """Write the CUSTOM_JWT inbound into an agentcore.json runtime entry.

    The CLI's schema spells it `customJwtAuthorizer` and keeps the header allowlist
    at the runtime level; CLI 0.26 preserves both through `agentcore deploy`.
    `Authorization` is taken out of that allowlist: declared, every deploy would
    hand the container the user's idToken again (scripts/token_exchange.py).
    """
    jwt = authorizer["customJWTAuthorizer"]
    rt["authorizerType"] = "CUSTOM_JWT"
    rt["authorizerConfiguration"] = {"customJwtAuthorizer": {
        "discoveryUrl": jwt["discoveryUrl"],
        "allowedAudience": list(jwt["allowedAudience"]),
    }}
    allow = runtime_inbound.header_allowlist(rt.get("requestHeaderAllowlist"))
    if allow:
        rt["requestHeaderAllowlist"] = allow
    else:
        rt.pop("requestHeaderAllowlist", None)


def main():
    print("=" * 60)
    print("  AgentCore Setup (Gateway + Lambda Target + Runtime + Observability + Eval)")
    print("=" * 60)

    # Read CDK stack outputs
    outputs = get_stack_outputs()
    account_id = get_account_id()
    user_pool_id = outputs["UserPoolId"]
    # Every app client whose users may call the runtimes: the platform client
    # plus one per brand that signs in through its own client.
    runtime_client_ids = runtime_inbound.client_ids_from_outputs(outputs)
    runtime_authorizer = runtime_inbound.jwt_authorizer(
        REGION, user_pool_id, runtime_client_ids)
    # Read by agent/user_identity.py, which verifies the token the container
    # exchanged for. No app-client list: the container accepts no idToken.
    runtime_identity_env = {
        "COGNITO_USER_POOL_ID": user_pool_id,
    }
    # Token exchange (scripts/token_exchange.py): the runtimes get the OBO_*
    # variables, never have `Authorization` on their header allowlist, and their
    # roles may exchange through the agent's provider. It is the only way the
    # container learns who is calling, so a stack without it stops here.
    try:
        exchange = token_exchange.settings(outputs)
    except token_exchange.NotProvisioned as exc:
        sys.exit(f"ERROR: {exc}")
    runtime_exchange_env = token_exchange.orchestrator_env(exchange)
    # What the tools and web-search gateways accept: tokens exchanged for them and
    # nothing else. An app client here would let the browser's idToken call tools.
    tools_gateway_audience = token_exchange.gateway_audiences(exchange, "tools")[0]
    lambda_arn = outputs["IoTControlLambdaArn"]
    discovery_lambda_arn = outputs["IoTDiscoveryLambdaArn"]
    # Read half of the device link and the navigation lookup. Both are registered
    # as Gateway targets further down so they land in Cedar and on the Admin
    # Console's Tool Policy page like the write half does. `.get` rather than
    # `[...]` so an older stack that predates these outputs still deploys — the
    # registration block skips and says so.
    query_lambda_arn = outputs.get("IoTQueryLambdaArn", "")
    nav_lambda_arn = outputs.get("NavDeepLinkLambdaArn", "")
    kb_query_lambda_arn = outputs.get("KBQueryLambdaArn", "")
    kb_service_role_arn = outputs.get("KBServiceRoleArn", "")
    kb_docs_bucket = outputs.get("KBDocsBucketName", "")
    discovery_url = f"https://cognito-idp.{REGION}.amazonaws.com/{user_pool_id}/.well-known/openid-configuration"
    agent_code_src = os.path.join(PROJECT_ROOT, "agent")

    print(f"\n  Region:  {REGION}")
    print(f"  Account: {account_id}")

    # --------------------------------------------------------
    # Step 1: Create agentcore project (with default agent)
    # --------------------------------------------------------
    print("\n[1/8] Creating agentcore project...")
    # Before anything is deleted: a stack that CLI 0.x deployed has to be migrated
    # from the very directory the next lines remove.
    agentcore_project.require_cli()
    for name in ("smarthome", "smarthomevoice"):
        agentcore_project.refuse_unmigrated(REGION, name)
    if os.path.exists(AGENTCORE_DIR):
        shutil.rmtree(AGENTCORE_DIR)
    os.makedirs(AGENTCORE_DIR)

    project_dir = str(agentcore_project.new_runtime_project(
        AGENTCORE_DIR, "smarthome", protocol="HTTP", region=REGION))

    # --------------------------------------------------------
    # Step 2: Replace default agent code with our SmartHome agent
    # --------------------------------------------------------
    print("\n[2/8] Injecting SmartHome agent code...")

    # Pre-render the voice-mode welcome clip with Polly and drop it into the
    # agent directory BEFORE we copy into the CodeZip source. Baking the MP3
    # into the container means the first WebSocket connection doesn't pay an
    # S3 GetObject round-trip — the agent can stream it out as soon as the
    # handshake completes.
    welcome_local_path = os.path.join(agent_code_src, "welcome-zh.mp3")
    try:
        print("  Rendering Polly welcome audio into agent/welcome-zh.mp3 ...")
        polly = boto3.client("polly", region_name=REGION)
        tts = polly.synthesize_speech(
            Text="欢迎使用智能家居设备助手",
            OutputFormat="mp3",
            VoiceId="Zhiyu",
            LanguageCode="cmn-CN",
            Engine="neural",
        )
        audio_bytes = tts["AudioStream"].read()
        with open(welcome_local_path, "wb") as f:
            f.write(audio_bytes)
        print(f"    Wrote {len(audio_bytes)} bytes to {welcome_local_path}")
    except Exception as e:
        print(f"    Warning: Polly render failed — {e}. Voice mode will skip the welcome clip.")

    default_app = os.path.join(project_dir, "app", "smarthome")
    if os.path.exists(default_app):
        shutil.rmtree(default_app)
    # Exclude tests/ and __pycache__/ from the CodeZip — keeps the container
    # small and avoids shipping test-only imports (pytest) to production.
    shutil.copytree(agent_code_src, default_app,
                    ignore=shutil.ignore_patterns(
                        "tests", "__pycache__", "*.pyc", *agentcore_project.NOT_SHIPPED))

    # Patch agentcore.json: set entrypoint, JWT auth, env vars
    config_file = os.path.join(project_dir, "agentcore", "agentcore.json")
    with open(config_file) as f:
        config = json.load(f)

    if config.get("runtimes"):
        rt = config["runtimes"][0]
        rt["entrypoint"] = "agent.py"
        # CUSTOM_JWT: AgentCore Identity validates the user's idToken at the edge
        # and keeps it; the container exchanges the workload token (agent/caller.py). Declared
        # here as well as patched after deploy, because `agentcore deploy` rewrites
        # the runtime from this file and would otherwise put it back on AWS_IAM.
        _declare_jwt_in_agentcore_json(rt, runtime_authorizer)
        # No environment here (`envVars` in a CLI 1.x project,
        # `environmentVariables` in a 0.x one). It is written after the deploy,
        # with the values that are only known then, and a model id declared here
        # would go stale the first time an admin changed the model.
        rt.pop("envVars", None)
        rt.pop("environmentVariables", None)

    with open(config_file, "w") as f:
        json.dump(config, f, indent=2)

    # Seed aws-targets.json (required for non-interactive deploy)
    targets_file = os.path.join(project_dir, "agentcore", "aws-targets.json")
    with open(targets_file, "w") as f:
        json.dump([{"name": "default", "region": REGION, "account": account_id}], f, indent=2)

    # --------------------------------------------------------
    # Step 3: Add AgentCore Memory (managed by agentcore CLI)
    # --------------------------------------------------------
    # All four built-in strategies. EPISODIC extracts "what happened in this
    # session, in order" — distinct from SUMMARIZATION, which compresses a session
    # into prose, and from SEMANTIC, which stores standalone facts with no
    # sequence. For a home assistant the ordering is the useful part ("turned the
    # fan on, then said it got cold"), so it earns its own namespace.
    #
    # Adding a strategy is only half the job: a namespace nothing retrieves from
    # still extracts, stores and bills, and contributes nothing to an answer. The
    # matching retrieval entry is in `agent/memory/session.py`, and
    # `agent/tests/test_memory_namespaces.py` fails if the two sides drift.
    #
    # NOTE on adding EPISODIC to an EXISTING memory: the CLI provisions it at
    # create time, but a memory that already exists needs
    # `UpdateMemory(memoryStrategies={"addMemoryStrategies": [...]})`. That call
    # rejects an episodic namespace which is not at or under the strategy's
    # reflection namespace ("must be the same as or a hierarchical prefix of"), so
    # pass `reflectionConfiguration.namespaces` set to the same value. Recreating
    # the memory instead would discard every stored record.
    print("\n[3/8] Adding AgentCore Memory...")
    r = run(
        "agentcore add memory --name SmartHomeMemory "
        "--strategies SEMANTIC,SUMMARIZATION,USER_PREFERENCE,EPISODIC",
        cwd=project_dir,
    )
    if r.returncode != 0:
        raise Exception("Failed to add memory")

    # --------------------------------------------------------
    # Step 4: Add AgentCore Gateway
    # --------------------------------------------------------
    print("\n[4/8] Adding AgentCore Gateway (JWT auth, exchanged tokens only)...")
    gateway_authorizer = json.dumps({"customJwtAuthorizer": {
        "discoveryUrl": discovery_url,
        "allowedAudience": [tools_gateway_audience],
    }})
    r = run(
        f"agentcore add gateway --name SmartHomeGateway "
        f"--authorizer-type CUSTOM_JWT "
        f"--authorizer-configuration '{gateway_authorizer}'",
        cwd=project_dir,
    )
    if r.returncode != 0:
        raise Exception("Failed to add gateway")
    # Semantic tool search: on by default in CLI 0.x, off in 1.x, and a gateway
    # only takes it at creation. The flag (`--enable-semantic-search`) insists on
    # `--protocol-type MCP`, which is not what the 0.x gateways were created
    # with, so the field is set in the project file, the way `agentcore migrate`
    # writes it for an existing gateway.
    with open(config_file) as f:
        config = json.load(f)
    for gw in config.get("agentCoreGateways", []):
        if gw.get("name") == "SmartHomeGateway":
            gw["enableSemanticSearch"] = True
    with open(config_file, "w") as f:
        json.dump(config, f, indent=2)

    # --------------------------------------------------------
    # Step 5: Add Lambda target to gateway
    # --------------------------------------------------------
    print("\n[5/8] Adding Lambda target to gateway...")

    # Write tool schema file
    with open(os.path.join(project_dir, "tools.json"), "w") as f:
        json.dump([{
            "name": "control_device",
            "description": (
                "Send a control command to a smart home device. "
                "Devices: led_matrix (LED Matrix, modes: rainbow/breathing/chase/sparkle/fire/ocean/aurora), "
                "rice_cooker (modes: white_rice/brown_rice/porridge/steam), "
                "fan (speed 0-3, oscillation), "
                "oven (modes: bake/broil/convection, temp 200-500F)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "device_type": {"type": "string", "description": "Device: led_matrix, rice_cooker, fan, or oven"},
                    "command": {
                        "type": "object",
                        "description": "Command with action field and parameters.",
                        "properties": {"action": {"type": "string", "description": "Action to perform"}},
                        "required": ["action"],
                    },
                },
                "required": ["device_type", "command"],
            },
        }], f, indent=2)

    r = run(_add_lambda_target("SmartHomeDeviceControl", lambda_arn, "tools.json"), cwd=project_dir)
    if r.returncode != 0:
        raise Exception("Failed to add gateway target")

    # Write discovery tool schema
    with open(os.path.join(project_dir, "discovery-tools.json"), "w") as f:
        json.dump(_discover_devices_tool_schema(), f, indent=2)

    r = run(_add_lambda_target("SmartHomeDeviceDiscovery", discovery_lambda_arn, "discovery-tools.json"), cwd=project_dir)
    if r.returncode != 0:
        raise Exception("Failed to add discovery gateway target")

    # Add KB query Lambda target to gateway (if KB infrastructure exists)
    if kb_query_lambda_arn:
        print("  Adding KB query Lambda target to gateway...")
        with open(os.path.join(project_dir, "kb-query-tools.json"), "w") as f:
            json.dump(_kb_tool_schema(), f, indent=2)

        r = run(_add_lambda_target("SmartHomeKnowledgeBase", kb_query_lambda_arn,
                                   "kb-query-tools.json"), cwd=project_dir)
        if r.returncode != 0:
            print("  Warning: Failed to add KB query gateway target (non-fatal)")

    # --------------------------------------------------------
    # Step 6: Add evaluator (LLM-as-a-Judge for response quality)
    # --------------------------------------------------------
    print("\n[6/8] Adding evaluator...")
    r = run(
        'agentcore add evaluator llm-as-a-judge --name SmartHomeQuality '
        '--level SESSION '
        '--model us.anthropic.claude-sonnet-4-20250514-v1:0 '
        '--rating-scale 1-5-quality '
        '--instructions "Evaluate the smart home assistant response. '
        'Consider: (1) Did the agent correctly understand the user intent? '
        '(2) Did the agent use the right device control tools? '
        '(3) Was the response helpful and concise? '
        'Context: {context}"',
        cwd=project_dir,
    )
    if r.returncode != 0:
        print("  Warning: Failed to add evaluator (non-fatal)")

    # --------------------------------------------------------
    # Step 7: Add online evaluation config
    # --------------------------------------------------------
    print("\n[7/8] Adding online evaluation config...")
    r = run(
        'agentcore add online-eval --name SmartHomeOnlineEval '
        '--agent smarthome '
        '--evaluators SmartHomeQuality '
        '--sampling-rate 100',   # enabled on create by default
        cwd=project_dir,
    )
    if r.returncode != 0:
        print("  Warning: Failed to add online eval config (non-fatal)")

    # --------------------------------------------------------
    # Step 8: Deploy all AgentCore resources
    # --------------------------------------------------------
    print("\n[8/8] Deploying AgentCore resources...")
    r = run(AGENTCORE_DEPLOY, cwd=project_dir)

    # --------------------------------------------------------
    # Post-deploy: fetch IDs from AgentCore CFN stack outputs
    # --------------------------------------------------------
    # IMPORTANT: do NOT abort solely on a non-zero `agentcore deploy` return.
    # The CLI exits non-zero on a benign POST-success quirk — it validates its
    # local `agentcore/.cli/deployed-state.json` after the CloudFormation
    # deploy completes and rejects empty gatewayArn fields ("Too small:
    # expected string to have >=1 characters"). The AWS resources are fully
    # deployed and the stack is CREATE/UPDATE_COMPLETE in that case; only the
    # local state file failed schema validation. Aborting here used to skip ALL
    # the post-deploy patching below (admin Lambda env, runtime env vars, IAM
    # grants), leaving MEMORY_ID / REGISTRY_ID / AGENT_RUNTIME_ARN as
    # PLACEHOLDER_SET_BY_SETUP_SCRIPT and breaking the admin console.
    #
    # So: treat the CFN stack as the source of truth. If the stack reached a
    # *_COMPLETE state and exposes the expected outputs, continue regardless of
    # the CLI return code; only fail when the stack itself is missing/failed.
    print("\nFetching deployed resource info...")
    cf = boto3.client("cloudformation", region_name=REGION)
    ac_stack_name = "AgentCore-smarthome-default"
    try:
        ac_resp = cf.describe_stacks(StackName=ac_stack_name)
        stack_status = ac_resp["Stacks"][0].get("StackStatus", "")
    except Exception as e:
        raise Exception(
            f"agentcore deploy failed and stack {ac_stack_name} is not "
            f"queryable ({e}). Check the deploy log above."
        )
    if not stack_status.endswith("_COMPLETE"):
        raise Exception(
            f"agentcore deploy failed — stack {ac_stack_name} status="
            f"{stack_status}. Check the deploy log above."
        )
    if r.returncode != 0:
        print(
            f"  NOTE: `agentcore deploy` returned {r.returncode}, but stack "
            f"{ac_stack_name} is {stack_status}. This is the known benign "
            f"deployed-state.json validation quirk — continuing with "
            f"post-deploy patching (env vars, IAM grants)."
        )
    ac_outputs = {o["OutputKey"]: o["OutputValue"] for o in ac_resp["Stacks"][0].get("Outputs", [])}

    gateway_id = gateway_url = runtime_id = runtime_arn = ""
    for key, val in ac_outputs.items():
        if "GatewayIdOutput" in key:
            gateway_id = val
        elif "GatewayUrlOutput" in key:
            gateway_url = val
        elif "RuntimeIdOutput" in key:
            runtime_id = val
        elif "RuntimeArnOutput" in key:
            runtime_arn = val
    gateway_arn = (
        f"arn:aws:bedrock-agentcore:{REGION}:{account_id}:gateway/{gateway_id}"
        if gateway_id else ""
    )

    # --------------------------------------------------------
    # Post-deploy: Initialize Bedrock Knowledge Base
    # --------------------------------------------------------
    kb_id = ""
    kb_data_source_id = ""
    if kb_service_role_arn and kb_docs_bucket:
        print("\nInitializing Bedrock Knowledge Base (S3 Vectors)...")

        account_id = get_account_id()
        vector_bucket_name = f"smarthome-kb-vectors-{account_id}"
        # v2: the first index was created without a metadata configuration, so
        # S3 Vectors counted Bedrock's chunk text as FILTERABLE metadata (2 KB per
        # vector) and every document with a longer chunk failed to ingest, for
        # months (2 of 3 docs in every job since 2026-04). The configuration is
        # immutable, hence a new index; scripts/rebuild-kb-index.py moves a live KB.
        index_name = "smarthome-kb-index-v2"
        s3v = boto3.client("s3vectors", region_name=REGION)

        # Step A: Create the S3 Vector bucket (idempotent).
        try:
            s3v.create_vector_bucket(vectorBucketName=vector_bucket_name)
            print(f"  Created S3 vector bucket {vector_bucket_name}")
        except s3v.exceptions.ConflictException:
            print(f"  S3 vector bucket {vector_bucket_name} already exists")
        except Exception as e:
            print(f"  Warning: create_vector_bucket: {e}")

        vector_bucket_arn = f"arn:aws:s3vectors:{REGION}:{account_id}:bucket/{vector_bucket_name}"

        # Step B: Create the vector index (idempotent).
        # Cohere multilingual v3 = 1024 dims, cosine is the common choice for
        # semantic text retrieval.
        try:
            s3v.create_index(
                vectorBucketName=vector_bucket_name,
                indexName=index_name,
                dataType="float32",
                dimension=1024,
                distanceMetric="cosine",
                metadataConfiguration=KB_INDEX_METADATA_CONFIGURATION,
            )
            print(f"  Created S3 vector index {index_name}")
        except s3v.exceptions.ConflictException:
            print(f"  S3 vector index {index_name} already exists")
        except Exception as e:
            print(f"  Warning: create_index: {e}")

        index_arn = f"{vector_bucket_arn}/index/{index_name}"

        # Step C: Create (or look up) the Bedrock Knowledge Base. We always
        # try to create first; if one already exists under this name we reuse
        # it, but if that KB points at AOSS (leftover from a prior deploy) we
        # delete it so the new S3 Vectors-backed KB can take its name.
        print("  Creating Bedrock Knowledge Base...")
        bedrock_agent = boto3.client("bedrock-agent", region_name=REGION)
        embedding_model_arn = f"arn:aws:bedrock:{REGION}::foundation-model/cohere.embed-multilingual-v3"

        def _create_kb():
            return bedrock_agent.create_knowledge_base(
                name="SmartHomeEnterpriseKB",
                description="Enterprise knowledge base for smart home assistant",
                roleArn=kb_service_role_arn,
                knowledgeBaseConfiguration={
                    "type": "VECTOR",
                    "vectorKnowledgeBaseConfiguration": {
                        "embeddingModelArn": embedding_model_arn,
                    },
                },
                storageConfiguration={
                    "type": "S3_VECTORS",
                    "s3VectorsConfiguration": {
                        # Pass indexArn; indexName is mutually exclusive with it.
                        "indexArn": index_arn,
                    },
                },
            )

        def _wait_active_and_create_ds(new_kb_id):
            """Wait for KB ACTIVE, create the S3 data source, store DDB config."""
            for _ in range(30):
                kb = bedrock_agent.get_knowledge_base(knowledgeBaseId=new_kb_id)
                if kb["knowledgeBase"]["status"] == "ACTIVE":
                    break
                time.sleep(2)
            print("  Creating S3 data source...")
            ds_resp = bedrock_agent.create_data_source(
                knowledgeBaseId=new_kb_id,
                name="SmartHomeKBDocuments",
                dataSourceConfiguration={
                    "type": "S3",
                    "s3Configuration": {
                        "bucketArn": f"arn:aws:s3:::{kb_docs_bucket}",
                    },
                },
            )
            ds_id = ds_resp["dataSource"]["dataSourceId"]
            print(f"  Data source created: {ds_id}")
            skills_table = outputs.get("SkillsTableName", "smarthome-skills")
            ddb = boto3.resource("dynamodb", region_name=REGION)
            ddb_table = ddb.Table(skills_table)
            from datetime import datetime, timezone
            ddb_table.put_item(Item={
                "userId": "__kb_config__",
                "skillName": "__default__",
                "knowledgeBaseId": new_kb_id,
                "dataSourceId": ds_id,
                "createdAt": datetime.now(timezone.utc).isoformat(),
                "updatedAt": datetime.now(timezone.utc).isoformat(),
            })
            print("  KB config stored in DynamoDB")
            return ds_id

        try:
            kb_resp = _create_kb()
            kb_id = kb_resp["knowledgeBase"]["knowledgeBaseId"]
            print(f"  Knowledge Base created: {kb_id}")
            kb_data_source_id = _wait_active_and_create_ds(kb_id)

        except bedrock_agent.exceptions.ConflictException:
            print("  Knowledge Base already exists, looking up existing...")
            list_resp = bedrock_agent.list_knowledge_bases(maxResults=100)
            existing_id = ""
            for kb_summary in list_resp.get("knowledgeBaseSummaries", []):
                if kb_summary.get("name") == "SmartHomeEnterpriseKB":
                    existing_id = kb_summary["knowledgeBaseId"]
                    break
            if existing_id:
                detail = bedrock_agent.get_knowledge_base(knowledgeBaseId=existing_id)
                storage_type = (detail.get("knowledgeBase", {}).get("storageConfiguration") or {}).get("type", "")
                if storage_type == "S3_VECTORS":
                    kb_id = existing_id
                    ds_list = bedrock_agent.list_data_sources(knowledgeBaseId=kb_id, maxResults=10)
                    for ds in ds_list.get("dataSourceSummaries", []):
                        kb_data_source_id = ds["dataSourceId"]
                        break
                    print(f"  Reusing existing S3_VECTORS KB: {kb_id}, DS: {kb_data_source_id}")
                else:
                    # KB still points at old storage (e.g. AOSS). Delete and recreate.
                    #
                    # Gotcha: if the CDK stack already tore down the AOSS
                    # collection, the KB's delete will fail with "Unable to
                    # delete data from vector store" because Bedrock tries to
                    # purge vectors that no longer exist. The fix is to flip
                    # the data source's dataDeletionPolicy to RETAIN before
                    # deleting so Bedrock skips the vector purge.
                    print(f"  Existing KB {existing_id} uses {storage_type!r}; deleting so S3_VECTORS KB can take its name...")
                    try:
                        ds_list = bedrock_agent.list_data_sources(knowledgeBaseId=existing_id, maxResults=10)
                        for ds in ds_list.get("dataSourceSummaries", []):
                            ds_detail = bedrock_agent.get_data_source(
                                knowledgeBaseId=existing_id, dataSourceId=ds["dataSourceId"]
                            )
                            try:
                                bedrock_agent.update_data_source(
                                    knowledgeBaseId=existing_id,
                                    dataSourceId=ds["dataSourceId"],
                                    name=ds_detail["dataSource"]["name"],
                                    dataSourceConfiguration=ds_detail["dataSource"]["dataSourceConfiguration"],
                                    dataDeletionPolicy="RETAIN",
                                )
                            except Exception as e:
                                print(f"    update_data_source RETAIN failed (non-fatal): {e}")
                            bedrock_agent.delete_data_source(
                                knowledgeBaseId=existing_id, dataSourceId=ds["dataSourceId"]
                            )
                        bedrock_agent.delete_knowledge_base(knowledgeBaseId=existing_id)
                        # Wait for delete (up to 60s). Bedrock delete is async.
                        for _ in range(30):
                            try:
                                bedrock_agent.get_knowledge_base(knowledgeBaseId=existing_id)
                                time.sleep(2)
                            except bedrock_agent.exceptions.ResourceNotFoundException:
                                break
                        # Retry create — the name is freed once delete completes.
                        kb_resp = _create_kb()
                        kb_id = kb_resp["knowledgeBase"]["knowledgeBaseId"]
                        print(f"  Knowledge Base re-created on S3_VECTORS: {kb_id}")
                        kb_data_source_id = _wait_active_and_create_ds(kb_id)
                    except Exception as e:
                        print(f"  Warning: could not migrate existing KB: {e}")
        except Exception as e:
            print(f"  Warning: Failed to create Knowledge Base: {e}")
        # The platform folder only. Brand and user documents live under
        # brands/<id>/ and users/<sub>/, created by their first upload; no folder
        # is keyed by email any more, because an email is not unique across brands
        # (shared/kb_scopes.py). Retrieval is decided by each document's sidecar,
        # not by its folder, so the marker is only for people browsing the bucket.
        print("  Creating the platform KB folder...")
        s3_setup = boto3.client("s3", region_name=REGION)
        try:
            s3_setup.put_object(Bucket=kb_docs_bucket, Key="platform/", Body=b"",
                                ContentType="application/x-directory")
            print(f"  Created platform/ in s3://{kb_docs_bucket}")
        except Exception as e:
            print(f"  Warning: could not create platform/ in s3://{kb_docs_bucket}: {e}")

    else:
        print("\nSkipping KB initialization (missing KB infrastructure outputs)")

    # Welcome audio is baked directly into the CodeZip (see step 2); no S3
    # upload is needed, and no runtime GetObject round-trip at connect time.

    # Web search: a second gateway, in us-east-1, because the `web-search`
    # connector is not offered in the home region. Provisioned HERE — before the
    # runtime env patch below and the admin Lambda patch further down — because
    # both of those need its id, and computing it after them left
    # WEBSEARCH_GATEWAY_URL unset on the runtime while the admin Lambda had it.
    # The visible symptom of that split is the Tool Policy page offering a
    # WebSearch checkbox for a tool the agent cannot reach.
    websearch_info = {}
    if gateway_id:
        try:
            websearch_info = _ensure_websearch_gateway(
                tools_gateway_id=gateway_id,
                discovery_url=discovery_url,
                audience=tools_gateway_audience,
                region=REGION,
            )
        except Exception as e:
            print(f"  [websearch] Warning: provisioning failed: {e}")
            websearch_info = {}

    # Patch runtime env vars (agentcore CLI drops custom env vars during deploy)
    if runtime_id:
        print("Patching runtime environment variables...")
        ac = boto3.client("bedrock-agentcore-control", region_name=REGION)
        rt_info = ac.get_agent_runtime(agentRuntimeId=runtime_id)
        existing_env = rt_info.get("environmentVariables", {})
        existing_env["MODEL_ID"] = DEFAULT_MODEL_ID
        existing_env["AWS_REGION"] = REGION
        # Add skills table name for dynamic skill loading from DynamoDB
        skills_table = outputs.get("SkillsTableName", "smarthome-skills")
        existing_env["SKILLS_TABLE_NAME"] = skills_table
        # Dedicated table for per-login runtime sessions (text + voice). The
        # agent appends one row per login here so the admin Sessions tab can
        # render the full history instead of only the latest session.
        runtime_sessions_table = outputs.get(
            "RuntimeSessionsTableName", "smarthome-runtime-sessions"
        )
        existing_env["RUNTIME_SESSIONS_TABLE_NAME"] = runtime_sessions_table
        # Code Interpreter session table — execute_python writes per-run code +
        # streamed output + chart paths here for the chatbot's CodeInterpreter tab.
        existing_env["CODE_SESSIONS_TABLE_NAME"] = "smarthome-code-sessions"
        # Voice-mode env vars: Nova Sonic model + gateway ARN (welcome clip is
        # baked into the CodeZip, so no S3 path env var is needed).
        existing_env["NOVA_SONIC_MODEL_ID"] = "amazon.nova-2-sonic-v1:0"
        # Strands built-in tools default to requiring interactive consent
        # before file_write / http_request / shell side-effects. In a hosted
        # runtime there is no user at a prompt to confirm, so we bypass the
        # consent dialog. Risk is bounded because tool access is gated by the
        # agent's wrapper and the skill definitions in DynamoDB.
        existing_env["BYPASS_TOOL_CONSENT"] = "true"
        # NOTE: do not set OTEL_SEMCONV_STABILITY_OPT_IN here. Strands' legacy
        # gen_ai span-event convention is what AgentCore Online Evaluation's
        # StrandsEventParser expects; opting into `gen_ai_latest_experimental`
        # rewrites the event names and breaks evaluation.
        if gateway_arn:
            existing_env["AGENTCORE_GATEWAY_ARN"] = gateway_arn
        # The web-search gateway's MCP URL, as its own variable. NOT named
        # AGENTCORE_GATEWAY_*_URL: agent.py scans that prefix for the tools gateway
        # and takes the last match it iterates over, so a second matching name
        # would intermittently swap the two and drop every device tool.
        if websearch_info.get("gatewayUrl"):
            existing_env["WEBSEARCH_GATEWAY_URL"] = websearch_info["gatewayUrl"]
        # The EPISODIC strategy's id. Episodes are stored under
        # `/strategy/{memoryStrategyId}/actor/{actorId}/` — a path that cannot be
        # built from the actor alone — and the id is minted with the strategy, so it
        # has to be resolved here and patched in. `agent/memory/session.py` omits the
        # episodic retrieval entry when this is unset rather than guessing a
        # namespace: a wrong namespace retrieves nothing, forever, and looks exactly
        # like a strategy that has not produced records yet.
        episodic_id = _episodic_strategy_id(existing_env)
        if episodic_id:
            existing_env["MEMORY_STRATEGY_EPISODIC_ID"] = episodic_id
            print(f"  Episodic memory strategy: {episodic_id}")
        else:
            print("  Warning: no EPISODIC strategy found on the memory — episodic "
                  "recall will be inactive (the other three strategies still work)")
        # Runtime auth: CUSTOM_JWT. The browser sends the user's idToken as a
        # Bearer (WebSocket: as the `base64UrlBearerAuthorization` subprotocol),
        # AgentCore Identity validates it and keeps it, and the container
        # exchanges its workload access token for the tokens the gateways accept
        # (agent/caller.py). This replaced AWS_IAM, which was chosen when CUSTOM_JWT on /ws
        # failed with 424; re-measured 2026-10-02 on platform V2, JWT works for
        # /invocations and /ws alike, including from a real browser.
        existing_env.update(runtime_identity_env)
        existing_env.update(runtime_exchange_env)
        # The bundles runtime, if it exists, runs under the same role: the grant
        # is replaced as a whole and must keep naming it.
        _grant_runtime_exchange(ac, [rt_info] + [
            ac.get_agent_runtime(agentRuntimeId=r["agentRuntimeId"])
            for page in ac.get_paginator("list_agent_runtimes").paginate()
            for r in page.get("agentRuntimes", [])
            if r.get("agentRuntimeName") == "smarthome_bundles"])
        runtime_inbound.update_runtime(
            ac, runtime_id, authorizer=runtime_authorizer,
            env_updates=existing_env, info=rt_info,
            overrides={
                # Required for the edge to route WebSocket upgrades on /ws.
                "protocolConfiguration": {"serverProtocol": "HTTP"},
                # Per-session persistent filesystem at /mnt/workspace — the
                # vision path (agent/session_storage.py) and the browser/code
                # tabs keep their artifacts there. Named explicitly because a
                # bare `agentcore deploy` drops it, so it may not read back.
                "filesystemConfigurations": [{
                    "sessionStorage": {"mountPath": "/mnt/workspace"},
                }],
            })
        runtime_inbound.verify_inbound(ac, runtime_id, runtime_authorizer, "text runtime")
        print(f"  Patched MODEL_ID, AWS_REGION, SKILLS_TABLE_NAME={skills_table}, RUNTIME_SESSIONS_TABLE_NAME={runtime_sessions_table}")
        print(f"  Runtime set to CUSTOM_JWT (audience {runtime_client_ids}) for /invocations + /ws, read back OK")
        print(f"  Session storage enabled at /mnt/workspace")

        # Stop all known user runtime sessions so the fresh CodeZip takes
        # effect immediately. Without this, existing sessions keep serving
        # stale agent.py / voice_session.py code until they idle-timeout
        # (observed up to several minutes of drift after a redeploy).
        # Runtime sessions live in a dedicated table (one row per login, not
        # overwritten) with kind=text|voice + sessionId. Agent writes via
        # agent.py:_record_session; voice writes via voice_session._record_voice_session.
        _stop_recorded_sessions("text", runtime_arn, runtime_sessions_table, outputs)

        # Grant runtime role DynamoDB read access for skills table
        role_arn = rt_info.get("roleArn", "")
        if role_arn:
            role_name = role_arn.split("/")[-1]
            iam_client = boto3.client("iam", region_name=REGION)
            policy_statements = [
                {
                    "Effect": "Allow",
                    "Action": ["dynamodb:Query", "dynamodb:GetItem", "dynamodb:Scan", "dynamodb:PutItem", "dynamodb:UpdateItem"],
                    "Resource": [
                        f"arn:aws:dynamodb:{REGION}:{account_id}:table/{skills_table}",
                        f"arn:aws:dynamodb:{REGION}:{account_id}:table/smarthome-browser-sessions",
                        f"arn:aws:dynamodb:{REGION}:{account_id}:table/smarthome-code-sessions",
                        f"arn:aws:dynamodb:{REGION}:{account_id}:table/{runtime_sessions_table}",
                    ],
                },
                {
                    "Effect": "Allow",
                    "Action": ["bedrock:Retrieve", "bedrock:RetrieveAndGenerate"],
                    "Resource": "*",
                },
                {
                    # Nova Sonic bi-directional streaming for the /ws voice session.
                    "Effect": "Allow",
                    "Action": [
                        "bedrock:InvokeModelWithBidirectionalStream",
                        "bedrock:InvokeModelWithResponseStream",
                        "bedrock:InvokeModel",
                    ],
                    "Resource": "*",
                },
                {
                    # AgentCore Browser Tool — browse_web starts, drives, and
                    # stops browser sessions. The APIs live on the data-plane
                    # (bedrock-agentcore), not the control-plane. We grant the
                    # full bedrock-agentcore:* because the browser-automation
                    # CDP WebSocket upgrade is authorised by AWS via IAM but
                    # does not surface as a single action name — restricting
                    # to explicit actions caused the upgrade to be rejected
                    # with HTTP 403. Scope is bounded to the service.
                    "Effect": "Allow",
                    "Action": [
                        "bedrock-agentcore:*",
                    ],
                    "Resource": "*",
                },
                {
                    # AgentCore Optimization (preview): the runtime reads bundle
                    # versions on-demand when an A/B test injects a baggage
                    # reference into the request. Read-only; scoped to bundles.
                    "Effect": "Allow",
                    "Action": ["bedrock-agentcore-control:GetConfigurationBundleVersion"],
                    "Resource": [
                        f"arn:aws:bedrock-agentcore:{REGION}:{account_id}:configuration-bundle/*"
                    ],
                },
                {
                    # AWS Agent Registry — agent/tools/a2a.py resolves each granted
                    # record's AgentCard here to build the a2a_* tools.
                    #
                    # This statement is NOT redundant with the
                    # `bedrock-agentcore:*` grant above: Registry left that
                    # namespace at GA, so the wildcard no longer authorises it.
                    #
                    # It has to be explicit because the failure is silent.
                    # `build_a2a_tools` logs a warning and continues when a card
                    # cannot be fetched, so losing this permission does not raise
                    # anything — the A2A tools just stop appearing, the model says
                    # it has no specialist for the request, and it reads like a
                    # prompt problem. Read-only is enough; the runtime never writes
                    # to the Registry.
                    "Effect": "Allow",
                    "Action": [
                        "agent-registry:GetRegistryRecord",
                        "agent-registry:ListRegistryRecords",
                    ],
                    "Resource": "*",
                },
            ]
            # (No S3 permission needed — welcome clip is bundled into CodeZip.)
            policy_doc = json.dumps({
                "Version": "2012-10-17",
                "Statement": policy_statements,
            })
            try:
                iam_client.put_role_policy(
                    RoleName=role_name,
                    PolicyName="DynamoDBSkillsReadAccess",
                    PolicyDocument=policy_doc,
                )
                print(f"  Granted DynamoDB read access to role {role_name}")
            except Exception as e:
                print(f"  Warning: Failed to attach DynamoDB policy: {e}")

    # --------------------------------------------------------
    # Voice runtime: separate AgentCore Runtime for /ws (Nova Sonic BidiAgent)
    # --------------------------------------------------------
    # Rationale: keeping voice on its own runtime lets the login-time warmup
    # predictably heat the strands.bidi import chain and lets voice and text
    # scale/redeploy independently. See
    # docs/superpowers/specs/2026-04-23-voice-agent-split-design.md.
    voice_runtime_id = ""
    voice_runtime_arn = ""
    # Ensure shared state is defined even if text runtime_id was falsy.
    if "ac" not in dir():
        ac = boto3.client("bedrock-agentcore-control", region_name=REGION)
    if "existing_env" not in dir():
        existing_env = {}
    if "skills_table" not in dir():
        skills_table = outputs.get("SkillsTableName", "smarthome-skills")
    if "runtime_sessions_table" not in dir():
        runtime_sessions_table = outputs.get(
            "RuntimeSessionsTableName", "smarthome-runtime-sessions"
        )
    try:
        print("\n" + "=" * 60)
        print("  Creating voice runtime (smarthomevoice)...")
        print("=" * 60)

        voice_project_parent = os.path.join(AGENTCORE_DIR, "voice-workdir")
        if os.path.exists(voice_project_parent):
            shutil.rmtree(voice_project_parent)
        os.makedirs(voice_project_parent)

        voice_project_dir = str(agentcore_project.new_runtime_project(
            voice_project_parent, "smarthomevoice", protocol="HTTP", region=REGION))

        # Replace default agent code with our agent/ directory — same source as
        # text runtime but with voice_agent.py as entrypoint (see single-package
        # two-entrypoint layout).
        voice_default_app = os.path.join(voice_project_dir, "app", "smarthomevoice")
        if os.path.exists(voice_default_app):
            shutil.rmtree(voice_default_app)
        shutil.copytree(agent_code_src, voice_default_app,
                        ignore=shutil.ignore_patterns(
                        "tests", "__pycache__", "*.pyc", *agentcore_project.NOT_SHIPPED))

        # Patch agentcore.json: entrypoint, env vars, AWS_IAM auth (/ws needs it)
        voice_config_file = os.path.join(voice_project_dir, "agentcore", "agentcore.json")
        with open(voice_config_file) as vf:
            voice_config = json.load(vf)
        if voice_config.get("runtimes"):
            vrt = voice_config["runtimes"][0]
            vrt["entrypoint"] = "voice_agent.py"
            # CUSTOM_JWT, as on the text runtime; the browser sends the idToken
            # as the WebSocket subprotocol (chatbot/src/voice/VoiceClient.ts).
            _declare_jwt_in_agentcore_json(vrt, runtime_authorizer)
            vrt.pop("envVars", None)  # written after the deploy
            vrt.pop("environmentVariables", None)
        with open(voice_config_file, "w") as vf:
            json.dump(voice_config, vf, indent=2)

        voice_targets_file = os.path.join(voice_project_dir, "agentcore", "aws-targets.json")
        with open(voice_targets_file, "w") as vf:
            json.dump([{"name": "default", "region": REGION, "account": account_id}], vf, indent=2)

        print("\n  Deploying smarthomevoice runtime...")
        r = run(AGENTCORE_DEPLOY, cwd=voice_project_dir)

        # Same benign-non-zero handling as the text runtime (see the long note
        # at the text `agentcore deploy` above): the CLI can exit non-zero on a
        # post-success deployed-state.json validation quirk while the CFN stack
        # is fully *_COMPLETE. Trust the stack, not the return code, so the
        # voice env/IAM patching below still runs.
        voice_ac_stack = "AgentCore-smarthomevoice-default"
        voice_ac_resp = cf.describe_stacks(StackName=voice_ac_stack)
        voice_stack_status = voice_ac_resp["Stacks"][0].get("StackStatus", "")
        if not voice_stack_status.endswith("_COMPLETE"):
            raise Exception(
                f"agentcore deploy smarthomevoice failed — stack "
                f"{voice_ac_stack} status={voice_stack_status}"
            )
        if r.returncode != 0:
            print(
                f"  NOTE: voice `agentcore deploy` returned {r.returncode}, but "
                f"stack {voice_ac_stack} is {voice_stack_status} — known benign "
                f"deployed-state.json quirk, continuing."
            )

        # Fetch voice runtime IDs from its CFN stack
        voice_ac_outputs = {o["OutputKey"]: o["OutputValue"]
                            for o in voice_ac_resp["Stacks"][0].get("Outputs", [])}
        for key, val in voice_ac_outputs.items():
            if "RuntimeIdOutput" in key:
                voice_runtime_id = val
            elif "RuntimeArnOutput" in key:
                voice_runtime_arn = val

        # Patch voice runtime env vars + auth + IAM, same pattern as text runtime
        if voice_runtime_id:
            print(f"  Patching voice runtime environment (id={voice_runtime_id})...")
            v_rt_info = ac.get_agent_runtime(agentRuntimeId=voice_runtime_id)
            voice_env = v_rt_info.get("environmentVariables", {})
            voice_env["AWS_REGION"] = REGION
            voice_env["DISABLE_ADOT"] = "1"
            voice_env["SKILLS_TABLE_NAME"] = skills_table
            voice_env["RUNTIME_SESSIONS_TABLE_NAME"] = runtime_sessions_table
            voice_env["NOVA_SONIC_MODEL_ID"] = "amazon.nova-2-sonic-v1:0"
            if gateway_arn:
                voice_env["AGENTCORE_GATEWAY_ARN"] = gateway_arn
            # Propagate AGENTCORE_GATEWAY_*_URL from text runtime env (added by
            # the agentcore CLI automatically during text deploy).
            for k, v in existing_env.items():
                if k.startswith("AGENTCORE_GATEWAY_") and k.endswith("_URL"):
                    voice_env[k] = v
            # The text runtime's memory: voice writes transcripts to it and recalls
            # the household profile from it (runtime_inbound.memory_env).
            voice_env.update(runtime_inbound.memory_env(existing_env))

            voice_env.update(runtime_identity_env)
            voice_env.update(runtime_exchange_env)
            _grant_runtime_exchange(ac, [v_rt_info])
            runtime_inbound.update_runtime(
                ac, voice_runtime_id, authorizer=runtime_authorizer,
                env_updates=voice_env, info=v_rt_info,
                overrides={"protocolConfiguration": {"serverProtocol": "HTTP"}})
            runtime_inbound.verify_inbound(ac, voice_runtime_id, runtime_authorizer,
                                           "voice runtime")
            print("  Voice runtime set to CUSTOM_JWT + HTTP protocol, read back OK")

            # Stop any active voice sessions so the fresh CodeZip takes effect.
            # Voice sessions are tracked in the runtime-sessions table with kind='voice'.
            _stop_recorded_sessions("voice", voice_runtime_arn, runtime_sessions_table, outputs)

            # Voice runtime role: DynamoDB read + Nova Sonic bidi invoke
            v_role_arn = v_rt_info.get("roleArn", "")
            if v_role_arn:
                v_role_name = v_role_arn.split("/")[-1]
                v_policy_doc = json.dumps({
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            "Effect": "Allow",
                            "Action": ["dynamodb:Query", "dynamodb:GetItem", "dynamodb:Scan", "dynamodb:PutItem", "dynamodb:UpdateItem"],
                            "Resource": [
                                f"arn:aws:dynamodb:{REGION}:{account_id}:table/{skills_table}",
                                f"arn:aws:dynamodb:{REGION}:{account_id}:table/{runtime_sessions_table}",
                            ],
                        },
                        {
                            "Effect": "Allow",
                            "Action": [
                                "bedrock:InvokeModelWithBidirectionalStream",
                                "bedrock:InvokeModelWithResponseStream",
                                "bedrock:InvokeModel",
                            ],
                            "Resource": "*",
                        },
                        {
                            # ListFoundationModels is called by voice_agent.py's
                            # __warmup__ handler to preheat the Bedrock client
                            # (endpoint resolution + creds + TLS). Cheap and
                            # read-only; scoped to the control plane.
                            "Effect": "Allow",
                            "Action": ["bedrock:ListFoundationModels"],
                            "Resource": "*",
                        },
                        {
                            # AgentCore Optimization (preview): voice runtime
                            # also resolves bundle prompts when an A/B test
                            # injects a baggage reference. Same scope as text.
                            "Effect": "Allow",
                            "Action": ["bedrock-agentcore-control:GetConfigurationBundleVersion"],
                            "Resource": [
                                f"arn:aws:bedrock-agentcore:{REGION}:{account_id}:configuration-bundle/*"
                            ],
                        },
                    ],
                })
                try:
                    iam_client = boto3.client("iam", region_name=REGION)
                    iam_client.put_role_policy(
                        RoleName=v_role_name,
                        PolicyName="VoiceRuntimeAccess",
                        PolicyDocument=v_policy_doc,
                    )
                    print(f"  Granted DynamoDB + Bedrock bidi to voice role {v_role_name}")
                    voice_memory_id = runtime_inbound.memory_env(existing_env).get(
                        "MEMORY_SMARTHOMEMEMORY_ID", "")
                    if voice_memory_id:
                        runtime_inbound.grant_voice_memory(
                            iam_client, v_role_name,
                            f"arn:aws:bedrock-agentcore:{REGION}:{account_id}:memory/{voice_memory_id}")
                        print(f"  Granted memory {voice_memory_id} to voice role {v_role_name}")
                except Exception as e:
                    print(f"  Warning: Failed to attach voice runtime policy: {e}")

        print(f"  Voice runtime ready — ID={voice_runtime_id} ARN={voice_runtime_arn}")
    except Exception as e:
        print(f"  Warning: voice runtime setup failed: {e}")
        import traceback as _tb
        _tb.print_exc()

    # Grant the Cognito authenticated role permission to invoke both runtimes.
    # Browser calls /invocations (SigV4) on text ARN and /ws (SigV4 presigned URL)
    # on voice ARN using credentials from the Cognito Identity Pool authenticated role.
    cognito_auth_role_arn = outputs.get("CognitoAuthRoleArn", "")
    if runtime_arn and cognito_auth_role_arn:
        cognito_auth_role_name = cognito_auth_role_arn.split("/")[-1]
        invoke_resources = [runtime_arn, f"{runtime_arn}/*"]
        if voice_runtime_arn:
            invoke_resources.extend([voice_runtime_arn, f"{voice_runtime_arn}/*"])
        try:
            iam_client = boto3.client("iam", region_name=REGION)
            iam_client.put_role_policy(
                RoleName=cognito_auth_role_name,
                PolicyName="AgentCoreRuntimeInvoke",
                PolicyDocument=json.dumps({
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            "Effect": "Allow",
                            "Action": [
                                "bedrock-agentcore:InvokeAgentRuntime",
                                "bedrock-agentcore:InvokeAgentRuntimeWithWebSocketStream",
                                "bedrock-agentcore:InvokeAgentRuntimeCommand",
                            ],
                            # Wildcard covers endpoint qualifiers (e.g. /DEFAULT).
                            "Resource": invoke_resources,
                        },
                        {
                            # UpdateBrowserStream is how the chatbot's "Take
                            # control / Release control" toggle flips the
                            # automation stream ENABLED↔DISABLED for a live
                            # browser session. Called directly from the
                            # browser, same pattern as InvokeAgentRuntimeCommand.
                            "Effect": "Allow",
                            "Action": [
                                "bedrock-agentcore:UpdateBrowserStream",
                            ],
                            "Resource": "*",
                        },
                    ],
                }),
            )
            print(f"  Granted runtime-invoke on {len(invoke_resources) // 2} runtime(s) to Cognito auth role {cognito_auth_role_name}")
        except Exception as e:
            print(f"  Warning: Failed to grant runtime-invoke to auth role: {e}")

    # AgentCore Optimization (target-based A/B routing): provision the
    # dedicated optimization gateway + 2 endpoints + 2 online-eval configs
    # + supporting IAM roles, before patching the admin Lambda's env so all
    # the new ARNs land in one update.
    opt_infra = {}
    bundles_info = {}
    if runtime_arn and runtime_id:
        try:
            opt_infra = _ensure_optimization_infra(
                runtime_id=runtime_id, runtime_arn=runtime_arn,
                account=account_id, region=REGION, authorizer=runtime_authorizer,
            )
            print(f"  [opt-infra] Optimization gateway: {opt_infra['OPTIMIZATION_GATEWAY_ID']}")
            # No IAM grant for the chatbot any more: the gateway is CUSTOM_JWT and
            # the browser calls it with the user's own bearer. The inline policy
            # the AWS_IAM gateway needed is removed so it cannot outlive it.
            if cognito_auth_role_arn:
                try:
                    boto3.client("iam", region_name=REGION).delete_role_policy(
                        RoleName=cognito_auth_role_arn.split("/")[-1],
                        PolicyName="AgentCoreOptimizationGatewayInvoke")
                    print("  [opt-infra] Removed the AWS_IAM-era gateway invoke grant")
                except Exception:
                    pass
        except Exception as e:
            print(f"  [opt-infra] Warning: provisioning failed: {e}")
            # Fall back to looking up whatever already exists. A partial
            # provisioning failure must not leave the admin Lambda with no
            # OPTIMIZATION_GATEWAY_ARN — that breaks "Start A/B test" with a
            # ConfigurationError even when every resource is live.
            opt_infra = _lookup_optimization_infra(runtime_id, account_id, REGION)
            if opt_infra.get("OPTIMIZATION_GATEWAY_ARN"):
                print("  [opt-infra] Recovered existing ARNs by lookup: "
                      f"{sorted(opt_infra)}")
            else:
                print("  [opt-infra] Admin Console Optimization tab will show "
                      "ConfigurationError until this resolves.")

        # Bundles runtime (§8.13). Same image as primary, ENABLE_BUNDLE_HOOK=1
        # so it registers a BeforeModelCallEvent hook overriding system_prompt
        # from W3C baggage. Used when a tenant is in 'ab-bundles' mode.
        try:
            bundles_info = _ensure_bundles_runtime(
                primary_runtime_id=runtime_id,
                primary_runtime_arn=runtime_arn,
                region=REGION,
            )
            print(f"  [bundles-runtime] ARN: {bundles_info['runtimeArn']}")
        except Exception as e:
            print(f"  [bundles-runtime] Warning: provisioning failed: {e}")
            bundles_info = {"runtimeArn": ""}

        # Extend Cognito auth-role IAM grant to cover the bundles runtime.
        if cognito_auth_role_arn and bundles_info.get("runtimeArn"):
            try:
                iam_client = boto3.client("iam", region_name=REGION)
                bundles_arn = bundles_info["runtimeArn"]
                iam_client.put_role_policy(
                    RoleName=cognito_auth_role_arn.split("/")[-1],
                    PolicyName="AgentCoreBundlesRuntimeInvoke",
                    PolicyDocument=json.dumps({
                        "Version": "2012-10-17",
                        "Statement": [{
                            "Effect": "Allow",
                            "Action": [
                                "bedrock-agentcore:InvokeAgentRuntime",
                                "bedrock-agentcore:InvokeAgentRuntimeWithWebSocketStream",
                                "bedrock-agentcore:InvokeAgentRuntimeCommand",
                            ],
                            "Resource": [bundles_arn, f"{bundles_arn}/*"],
                        }],
                    }),
                )
                print(f"  [bundles-runtime] Granted invoke to Cognito auth role")
            except Exception as e:
                print(f"  [bundles-runtime] Warning: IAM grant failed: {e}")

    # Patch admin Lambda with runtime ARN (needed for stop-runtime-session)
    if runtime_arn:
        try:
            lambda_client = boto3.client("lambda", region_name=REGION)
            # Get memory ID from runtime env vars (auto-set by agentcore CLI).
            # MEMORY_STRATEGY_EPISODIC_ID is excluded explicitly: it matches this
            # prefix/suffix pattern too, and dict order is insertion order, so once
            # this script has patched it in, a re-run could take the STRATEGY id and
            # hand it to the admin Lambda as MEMORY_ID. That fails as "memory not
            # found" from a component that never touched memory.
            memory_id = ""
            for k, v in existing_env.items():
                if (k.startswith("MEMORY_") and k.endswith("_ID")
                        and k != "MEMORY_STRATEGY_EPISODIC_ID" and v):
                    memory_id = v
                    break
            # Start from the Lambda's CURRENT env and merge our patched values
            # on top, rather than replacing wholesale. update_function_configuration
            # replaces the entire Variables map, so building a fresh dict would
            # silently drop any CDK-provided var this block doesn't enumerate
            # (e.g. CODE_SESSIONS_TABLE_NAME, future additions). Merging keeps
            # CDK's vars and only overrides the post-deploy-resolved ones.
            try:
                current_admin_env = lambda_client.get_function_configuration(
                    FunctionName="smarthome-admin-api"
                ).get("Environment", {}).get("Variables", {})
            except Exception:
                current_admin_env = {}
            # Extra runtimes the ops dashboard should aggregate alongside
            # text+voice. Every runtime tags its spans and eval metrics with
            # `service.name = <runtimeName>.<endpoint>`, and dashboard.py builds
            # an exact allowlist from these ARNs — a runtime missing here is
            # invisible on Overview even though its tokens are real spend.
            # Preserve any ARNs a later script (a2a-agent-registry/deploy.py)
            # appended, so re-running this script doesn't drop the A2A runtimes.
            dashboard_extra = [
                a.strip()
                for a in current_admin_env.get(
                    "DASHBOARD_EXTRA_RUNTIME_ARNS", "").split(",")
                if a.strip()
            ]
            bundles_runtime_arn = ""
            try:
                bundles_runtime_arn = bundles_info.get("runtimeArn", "")
            except NameError:
                pass  # bundles provisioning block didn't run
            if bundles_runtime_arn and bundles_runtime_arn not in dashboard_extra:
                dashboard_extra.append(bundles_runtime_arn)

            admin_env = dict(current_admin_env)
            admin_env.update({
                "SKILLS_TABLE_NAME": outputs.get("SkillsTableName", "smarthome-skills"),
                "AGENT_RUNTIME_ARN": runtime_arn,
                "VOICE_AGENT_RUNTIME_ARN": voice_runtime_arn,
                "DASHBOARD_EXTRA_RUNTIME_ARNS": ",".join(dashboard_extra),
                "AWS_REGION_OVERRIDE": REGION,
                "COGNITO_USER_POOL_ID": outputs.get("UserPoolId", ""),
                "GATEWAY_ID": gateway_id,
                "MEMORY_ID": memory_id,
                # So the Memories page can list episodes too. Episodes are
                # strategy-scoped, so the id is required to build the namespace.
                "MEMORY_STRATEGY_EPISODIC_ID": _episodic_strategy_id(existing_env),
                "BROWSER_SESSIONS_TABLE_NAME": "smarthome-browser-sessions",
                "RUNTIME_SESSIONS_TABLE_NAME": outputs.get(
                    "RuntimeSessionsTableName", "smarthome-runtime-sessions"
                ),
                # The web-search gateway. Empty when the connector could not be
                # provisioned, which `gateway_catalog.gateways()` reads as "one
                # gateway" — the Tool Policy page then simply has no WebSearch row
                # rather than erroring.
                "WEBSEARCH_GATEWAY_ID": websearch_info.get("gatewayId", ""),
                "WEBSEARCH_GATEWAY_REGION": websearch_info.get(
                    "region", WEBSEARCH_REGION),
            })
            # Merge optimization infra ARNs (empty dict on failure → admin
            # Lambda will return 500 ConfigurationError on /optimization/*).
            admin_env.update(opt_infra)
            # Don't let a silently-empty merge read as a successful deploy:
            # these four are exactly what optimization.py:start_ab_test needs.
            missing_opt = [k for k in ("OPTIMIZATION_GATEWAY_ARN",
                                       "CONTROL_ONLINE_EVAL_ARN",
                                       "TREATMENT_ONLINE_EVAL_ARN",
                                       "AB_TEST_ROLE_ARN")
                           if not admin_env.get(k)]
            if missing_opt:
                print(f"  WARNING: admin Lambda is missing {missing_opt} — the "
                      f"Admin Console's Evaluation > Optimization > Start A/B "
                      f"test will fail with ConfigurationError. Re-run this "
                      f"script once the optimization infra provisions.")
            # Preserve SKILL_FILES_BUCKET from CDK stack
            skill_files_bucket = outputs.get("SkillFilesBucketName", "")
            if skill_files_bucket:
                admin_env["SKILL_FILES_BUCKET"] = skill_files_bucket
            # KB-related env vars
            if kb_docs_bucket:
                admin_env["KB_DOCS_BUCKET"] = kb_docs_bucket
            if kb_service_role_arn:
                admin_env["KB_SERVICE_ROLE_ARN"] = kb_service_role_arn
            if kb_id:
                admin_env["KB_ID"] = kb_id
            if kb_data_source_id:
                admin_env["KB_DATA_SOURCE_ID"] = kb_data_source_id
            lambda_client.update_function_configuration(
                FunctionName="smarthome-admin-api",
                Environment={"Variables": admin_env},
            )
            print(f"  Patched admin Lambda with AGENT_RUNTIME_ARN")
            print(f"  Patched admin Lambda with GATEWAY_ID={gateway_id}")
            if skill_files_bucket:
                print(f"  Patched admin Lambda with SKILL_FILES_BUCKET={skill_files_bucket}")
        except Exception as e:
            print(f"  Warning: Failed to patch admin Lambda: {e}")

        # user-init is no longer patched: it stopped granting tools at signup (the
        # brand layer's permit covers new users), so it has no use for GATEWAY_ID,
        # and KB_DOCS_BUCKET is declared on it in the CDK stack.

    # Patch KB Gateway target with inline tool schema.
    # agentcore deploy stores the schema in S3 which the Gateway may cache.
    # Updating to inline guarantees the agent sees the latest schema.
    if gateway_id and kb_query_lambda_arn:
        print("Patching KB Gateway target with inline tool schema...")
        ac_control = boto3.client("bedrock-agentcore-control", region_name=REGION)
        try:
            targets = ac_control.list_gateway_targets(gatewayIdentifier=gateway_id)
            for t in targets.get("items", []):
                if "KnowledgeBase" in t.get("name", ""):
                    target = ac_control.get_gateway_target(
                        gatewayIdentifier=gateway_id, targetId=t["targetId"])
                    creds = target.get("credentialProviderConfigurations", [
                        {"credentialProviderType": "GATEWAY_IAM_ROLE"}])
                    ac_control.update_gateway_target(
                        gatewayIdentifier=gateway_id,
                        targetId=t["targetId"],
                        name=t["name"],
                        targetConfiguration={
                            "mcp": {
                                "lambda": {
                                    "lambdaArn": kb_query_lambda_arn,
                                    "toolSchema": {
                                        "inlinePayload": _kb_tool_schema(),
                                    },
                                },
                            },
                        },
                        credentialProviderConfigurations=creds,
                    )
                    print(f"  Updated target {t['name']} with inline schema "
                          f"(user_id declared for the Cedar binding)")
                    break
        except Exception as e:
            print(f"  Warning: Failed to patch KB Gateway target: {e}")

    # Register the read half of the device link and the navigation lookup, then
    # make sure existing users are actually permitted to call them. Extracted
    # into a function so it can be re-run on its own (`--only-tool-targets`)
    # without recreating the whole agentcore project.
    ensure_device_read_and_nav_tools(
        gateway_id=gateway_id,
        query_lambda_arn=query_lambda_arn,
        nav_lambda_arn=nav_lambda_arn,
        skills_table_name=outputs.get("SkillsTableName", "smarthome-skills"),
        control_lambda_arn=lambda_arn,
    )

    # Bind each per-user tool's `user_id` to the verified caller. Needs the policy
    # engine on the gateway, which the first saved tool grant attaches (the admin
    # API, or scripts/migrate-tool-grants-to-layers.py for the brand layer); on a
    # brand-new deployment with no grant yet it is not there, and the binding must
    # then be applied once one exists — loudly, because a missing binding is a
    # cross-user hole that nothing else reports.
    try:
        ensure_user_id_binding(gateway_id, outputs, mode="ACTIVE")
    except Exception as e:  # noqa: BLE001
        print("\n  !!! user_id binding NOT applied: "
              f"{e}\n  !!! Run `python scripts/setup-agentcore.py --only-tool-binding` "
              "after the first tool grant is saved.\n")

    # --------------------------------------------------------
    # Create AgentCore Registry for Skill ERP + admin Import feature
    # --------------------------------------------------------
    registry_id = ""
    try:
        print("\nCreating AWS Agent Registry for skill records...")
        # A SEPARATE client, and a separate NAME. `ac_control` is already bound in
        # this function to the Gateway client, and this block used to rebind it —
        # so every later reference silently meant the Registry client. Registry
        # moved namespace at GA and Gateway did not, which turns that shadowing
        # from a latent hazard into a real breakage.
        registry_control = boto3.client(REGISTRY_CLIENT, region_name=REGION)
        # Fail loud if the local boto3 predates the GA namespace. Without this the
        # boto3.client() call above raises UnknownServiceError, which reads like a
        # code bug rather than "your boto3 is too old".
        if REGISTRY_CLIENT not in boto3.Session().get_available_services():
            raise RuntimeError(
                f"boto3 is too old — no '{REGISTRY_CLIENT}' service. AWS Agent "
                f"Registry GA needs boto3 >= 1.43.67; this is {boto3.__version__}. "
                "Run scripts/01-install-deps.sh (which upgrades boto3 in the venv) "
                "or `pip install --upgrade boto3` and retry."
            )
        registry_name = "SmartHomeSkillsRegistry"

        class _AlreadyHaveRegistry(Exception):
            """Raised to skip creation when one already exists, so the existing
            error handling below stays in one place."""

        def _find_existing_registry():
            """Return (id, arn) of an existing registry with our name, or (None, None)."""
            token = None
            while True:
                kwargs = {}
                if token:
                    kwargs["nextToken"] = token
                lst = registry_control.list_registries(**kwargs)
                for reg in lst.get("registries", []):
                    if reg.get("name") == registry_name:
                        arn = reg.get("registryArn", "")
                        return arn.split("/")[-1] if arn else None, arn
                token = lst.get("nextToken")
                if not token:
                    return None, None

        # Look BEFORE creating. The preview API raised ConflictException on a
        # duplicate name, so create-then-catch was safe; GA does not — it happily
        # creates a second registry with the same name and returns a new id. That
        # is silently destructive: the new registry is empty, every Lambda gets
        # repointed at it, and all the approved agent records still live in the
        # original. The visible symptom was "0 approved A2A records", which reads
        # as an approval problem rather than a wrong-registry one.
        registry_id, registry_arn = _find_existing_registry()
        if registry_id:
            print(f"  Reusing registry {registry_name} — id={registry_id}")

        try:
            if registry_id:
                raise _AlreadyHaveRegistry
            # GA moved authorizerType into discoveryConfiguration and replaced the
            # `autoApproval: False` boolean with an empty rule list — per the docs,
            # "not specifying (null) means approval is needed". Manual approval is
            # deliberate: the curation gate is the point of the Skill ERP demo, so
            # this must not become autoApprovalRules=["APPROVE_ALL"].
            reg_resp = registry_control.create_registry(
                name=registry_name,
                description="Registry for skills published from the Skill ERP site",
                discoveryConfiguration={"authorizerType": "AWS_IAM"},
                approvalConfiguration={"autoApprovalRules": []},
            )
            registry_arn = reg_resp.get("registryArn", "")
            registry_id = registry_arn.split("/")[-1] if registry_arn else ""
            print(f"  Created registry {registry_name} — id={registry_id}")
        except _AlreadyHaveRegistry:
            pass
        except registry_control.exceptions.ConflictException:
            # Already exists — look it up
            registry_id, registry_arn = _find_existing_registry()
            if registry_id:
                print(f"  Found existing registry {registry_name} — id={registry_id}")
            else:
                print(f"  Warning: create_registry said Conflict but list_registries did not return {registry_name}")
        except Exception as e:
            # ServiceQuotaExceeded or any other create error — if one named
            # {registry_name} already exists (e.g. because the account hit its
            # per-account registry quota and a prior deploy created it), use
            # that instead of failing.
            existing_id, existing_arn = _find_existing_registry()
            if existing_id:
                registry_id = existing_id
                registry_arn = existing_arn
                print(f"  create_registry failed ({type(e).__name__}); reusing existing registry {registry_name} — id={registry_id}")
            else:
                print(f"  Warning: create_registry failed: {e}")

        # Wait for the registry to settle. A GA registry reports READY, never
        # ACTIVE — the status enum is
        # CREATING/READY/UPDATING/CREATE_FAILED/UPDATE_FAILED/DELETING/DELETE_FAILED
        # (read out of the botocore model, confirmed against the live registry).
        # This loop used to compare against "ACTIVE", which no registry ever
        # returns, so it burned the full 30s on every deploy and then carried on
        # regardless of the real state — a wait that always times out is
        # indistinguishable from no wait at all, and it silently masked a
        # CREATE_FAILED registry as though it were usable.
        #
        # So: break on the terminal states rather than on one hoped-for string,
        # and say so when the registry is unusable instead of patching every
        # Lambda to point at it.
        if registry_id:
            reg_status = ""
            for _ in range(15):
                try:
                    reg_info = registry_control.get_registry(registryId=registry_id)
                    reg_status = reg_info.get("status", "")
                    if reg_status not in ("CREATING", "UPDATING"):
                        break
                except Exception as e:
                    print(f"  Warning: get_registry({registry_id}) failed: {e}")
                time.sleep(2)
            if reg_status and reg_status != "READY":
                print(f"  Warning: registry {registry_id} is {reg_status}, not READY — "
                      "the Integration Registry tab will be empty until this is resolved")

        # Patch admin + skill-erp + pre-token Lambdas with REGISTRY_ID env.
        #
        # The pre-token trigger is on this list because it filters GLOBAL A2A grants
        # by record grantability at token issue. Without REGISTRY_ID it cannot read
        # the catalog, and its own fail-open path then injects nothing on a cold
        # container — so every user silently loses their globally granted
        # specialists, with a sign-in that works perfectly.
        if registry_id:
            lambda_client = boto3.client("lambda", region_name=REGION)
            for fn_name in ("smarthome-admin-api", "smarthome-skill-erp-api",
                            "smarthome-pre-token"):
                try:
                    resp_cfg = lambda_client.get_function_configuration(FunctionName=fn_name)
                    env = resp_cfg.get("Environment", {}).get("Variables", {})
                    env["REGISTRY_ID"] = registry_id
                    lambda_client.update_function_configuration(
                        FunctionName=fn_name,
                        Environment={"Variables": env},
                    )
                    print(f"  Patched {fn_name} with REGISTRY_ID={registry_id}")
                except Exception as e:
                    print(f"  Warning: could not patch {fn_name} with REGISTRY_ID: {e}")

        # Seed 3 demo A2A agent records so the Integration Registry tab has
        # content to show after admins approve them in the Registry console.
        try:
            admin_sub_for_seed = ""
            admin_email_for_seed = ""
            try:
                cog = boto3.client("cognito-idp", region_name=REGION)
                # Username can be the email (default in this stack) or "admin";
                # try the email form first, then fall back.
                u = None
                for candidate in ("admin@smarthome.local", "admin"):
                    try:
                        u = cog.admin_get_user(
                            UserPoolId=outputs["UserPoolId"], Username=candidate
                        )
                        break
                    except cog.exceptions.UserNotFoundException:
                        continue
                if u is not None:
                    admin_sub_for_seed = next(
                        (a["Value"] for a in u["UserAttributes"] if a["Name"] == "sub"),
                        "",
                    )
                    admin_email_for_seed = next(
                        (a["Value"] for a in u["UserAttributes"] if a["Name"] == "email"),
                        "admin@smarthome.local",
                    )
                else:
                    admin_email_for_seed = "admin@smarthome.local"
                    print("  [a2a-seed] admin Cognito user not found; ownership rows will use default email")
            except Exception as e:
                print(f"  [a2a-seed] could not read admin user attributes: {e}")

            dynamo_res = boto3.resource("dynamodb", region_name=REGION)
            skills_table = dynamo_res.Table("smarthome-skills")
            _seed_demo_a2a_records(
                registry_control, registry_id, admin_sub_for_seed,
                admin_email_for_seed, skills_table
            )
            print("  NOTE: approve the 3 A2A records in the AWS Agent Registry console to see them in Admin → Integration Registry → A2A Agents.")
        except Exception as e:
            print(f"  [a2a-seed] unexpected failure (non-fatal): {e}")
    except Exception as e:
        print(f"  Warning: Registry setup skipped: {e}")

    # Re-write config.js for ALL frontends.
    # CDK BucketDeployment syncs dist/ to S3 and removes files not in the source,
    # which wipes config.js that was written by CDK custom resources.
    # We re-write them here after everything is deployed.
    s3 = boto3.client("s3", region_name=REGION)
    cf_client = boto3.client("cloudfront", region_name=REGION)

    def _invalidate(dist_id):
        if dist_id:
            cf_client.create_invalidation(
                DistributionId=dist_id,
                InvalidationBatch={"Paths": {"Quantity": 1, "Items": ["/*"]},
                                   "CallerReference": str(time.time())})

    # Device simulator config.js
    ds_bucket = outputs.get("DeviceSimBucketName", "")
    if ds_bucket:
        ds_config = f"""window.__CONFIG__ = {{
  iotEndpoint: "{outputs['IoTEndpointOutput']}",
  region: "{REGION}",
  cognitoIdentityPoolId: "{outputs['IdentityPoolId']}",
  cognitoUserPoolId: "{outputs['UserPoolId']}",
  cognitoClientId: "{outputs['UserPoolClientId']}"
}};"""
        print("Updating device simulator config.js...")
        s3.put_object(Bucket=ds_bucket, Key="config.js",
                      Body=ds_config, ContentType="application/javascript")
        _invalidate(outputs.get("DeviceSimDistributionId", ""))

    if runtime_arn:
        # Chatbot text path now goes through the optimization gateway
        # (target-based A/B routing). Voice path stays direct on the
        # voice runtime — the gateway doesn't proxy WebSocket.
        opt_gw_id = opt_infra.get("OPTIMIZATION_GATEWAY_ID", "")
        opt_gw_url = (
            f"https://{opt_gw_id}.gateway.bedrock-agentcore.{REGION}.amazonaws.com"
            if opt_gw_id else ""
        )
        chatbot_config = f"""window.__CONFIG__ = {{
  cognitoUserPoolId: "{outputs['UserPoolId']}",
  cognitoClientId: "{outputs['UserPoolClientId']}",
  cognitoDomain: "{outputs['CognitoDomain']}",
  cognitoIdentityPoolId: "{outputs['IdentityPoolId']}",
  agentRuntimeArn: "{runtime_arn}",
  bundlesRuntimeArn: "{bundles_info.get('runtimeArn', '')}",
  voiceAgentRuntimeArn: "{voice_runtime_arn}",
  optimizationGatewayUrl: "{opt_gw_url}",
  optimizationDefaultTarget: "smarthome-control",
  adminApiUrl: "{outputs.get('AdminApiUrl', '')}",
  region: "{REGION}"
}};"""
        print("Updating chatbot config.js...")
        s3.put_object(Bucket=outputs["ChatbotBucketName"], Key="config.js",
                      Body=chatbot_config, ContentType="application/javascript")
        _invalidate(outputs.get("ChatbotDistributionId", ""))

    admin_bucket = outputs.get("AdminConsoleBucketName", "")
    admin_api_url = outputs.get("AdminApiUrl", "")
    if admin_bucket and admin_api_url:
        admin_config = f"""window.__CONFIG__ = {{
  cognitoUserPoolId: "{outputs['UserPoolId']}",
  cognitoClientId: "{outputs['UserPoolClientId']}",
  cognitoIdentityPoolId: "{outputs['IdentityPoolId']}",
  adminApiUrl: "{admin_api_url}",
  agentRuntimeArn: "{runtime_arn}",
  voiceAgentRuntimeArn: "{voice_runtime_arn}",
  region: "{REGION}",
  chatbotUrl: "{outputs.get('ChatbotUrl', '')}",
  deviceSimulatorUrl: "{outputs.get('DeviceSimulatorUrl', '')}",
  skillErpUrl: "{outputs.get('SkillErpUrl', '')}"
}};"""
        print("Updating admin console config.js...")
        s3.put_object(Bucket=admin_bucket, Key="config.js",
                      Body=admin_config, ContentType="application/javascript")
        _invalidate(outputs.get("AdminConsoleDistributionId", ""))

    # Skill ERP config.js
    skill_erp_bucket = outputs.get("SkillErpBucketName", "")
    skill_erp_api_url = outputs.get("SkillErpApiUrl", "")
    if skill_erp_bucket and skill_erp_api_url:
        skill_erp_config = f"""window.__CONFIG__ = {{
  cognitoUserPoolId: "{outputs['UserPoolId']}",
  cognitoClientId: "{outputs['UserPoolClientId']}",
  erpApiUrl: "{skill_erp_api_url}",
  region: "{REGION}"
}};"""
        print("Updating skill-erp config.js...")
        s3.put_object(Bucket=skill_erp_bucket, Key="config.js",
                      Body=skill_erp_config, ContentType="application/javascript")
        _invalidate(outputs.get("SkillErpDistributionId", ""))

    # Save state for teardown
    state_file = os.path.join(PROJECT_ROOT, "agentcore-state.json")
    with open(state_file, "w") as f:
        json.dump({
            "gatewayId": gateway_id, "runtimeId": runtime_id,
            "runtimeArn": runtime_arn, "projectDir": project_dir,
            "voiceRuntimeId": voice_runtime_id,
            "voiceRuntimeArn": voice_runtime_arn,
            "knowledgeBaseId": kb_id, "dataSourceId": kb_data_source_id,
            "registryId": registry_id,
            # The web-search gateway, in another region. Recorded so
            # restore-text-runtime-config.py can put WEBSEARCH_GATEWAY_URL back
            # after a deploy drops it, and so teardown.py knows there is a second
            # gateway to delete — a gateway left behind in a region nobody looks at
            # is the kind of thing that is found on a bill.
            "websearchGatewayId": websearch_info.get("gatewayId", ""),
            "websearchGatewayUrl": websearch_info.get("gatewayUrl", ""),
            "websearchGatewayRegion": websearch_info.get("region", ""),
        }, f, indent=2)

    print("\n" + "=" * 60)
    print("  AgentCore Setup Complete!")
    print("=" * 60)
    print(f"\n  Gateway ID:    {gateway_id}")
    print(f"  Gateway URL:   {gateway_url}")
    print(f"  Runtime ID:    {runtime_id}")
    print(f"  Runtime ARN:   {runtime_arn}")
    if voice_runtime_id:
        print(f"  Voice Runtime ID:  {voice_runtime_id}")
        print(f"  Voice Runtime ARN: {voice_runtime_arn}")
    print(f"\n  Device Sim:    {outputs.get('DeviceSimulatorUrl', '')}")
    print(f"  Chatbot:       {outputs.get('ChatbotUrl', '')}")
    print(f"  Admin Console: {outputs.get('AdminConsoleUrl', '')}")
    print(f"  Skill ERP:     {outputs.get('SkillErpUrl', '')}")
    print(f"  Admin API:     {outputs.get('AdminApiUrl', '')}")
    print(f"  Skill ERP API: {outputs.get('SkillErpApiUrl', '')}")
    if registry_id:
        print(f"  Registry ID:   {registry_id}")
    if outputs.get("AdminUsername"):
        # The password is generated and lives in Secrets Manager; it is never
        # printed. Fetch it with the id below when signing in for the first time.
        print(f"\n  Admin Login:   {outputs['AdminUsername']} "
              f"(password: Secrets Manager {outputs.get('AdminPasswordSecretArn', 'smarthome/admin-password')})")


def only_tool_targets():
    """Register the device-read + navigation tools and nothing else.

    `main()` recreates the whole agentcore project from scratch (it rmtree's
    `.agentcore-project/`), which is far more than is needed to add a Gateway
    target. This entry point touches only the two targets, the users'
    permissions and the Cedar policies, so the change can be deployed and
    verified on its own.
    """
    outputs = get_stack_outputs()
    state_file = os.path.join(PROJECT_ROOT, "agentcore-state.json")
    with open(state_file) as f:
        state = json.load(f)
    gateway_id = state.get("gatewayId", "")
    if not gateway_id:
        raise RuntimeError(
            f"no gatewayId in {state_file} — run the full setup first")

    registered = ensure_device_read_and_nav_tools(
        gateway_id=gateway_id,
        query_lambda_arn=outputs.get("IoTQueryLambdaArn", ""),
        nav_lambda_arn=outputs.get("NavDeepLinkLambdaArn", ""),
        skills_table_name=outputs.get("SkillsTableName", "smarthome-skills"),
        control_lambda_arn=outputs.get("IoTControlLambdaArn", ""),
    )
    if not registered:
        raise RuntimeError(
            "no tools were registered — check the warnings above; the stack may "
            "predate the IoTQueryLambdaArn / NavDeepLinkLambdaArn outputs")
    print(f"\n  Registered: {registered}")


# The four Lambda targets that partition on `user_id`, and the stack output naming
# each one's Lambda. Their schemas are re-registered INLINE with `user_id`
# declared, because Cedar cannot see an undeclared argument.
SCOPED_TARGETS = {
    "SmartHomeDeviceControl": ("IoTControlLambdaArn", "_control_device_tool_schema"),
    "SmartHomeDeviceDiscovery": ("IoTDiscoveryLambdaArn", "_discover_devices_tool_schema"),
    "SmartHomeDeviceQuery": ("IoTQueryLambdaArn", "_iot_query_tool_schema"),
    "SmartHomeKnowledgeBase": ("KBQueryLambdaArn", "_kb_tool_schema"),
}


def ensure_user_id_binding(gateway_id: str, outputs: dict, mode: str = "ACTIVE") -> None:
    """Declare `user_id` on every per-user tool and bind it to the caller in Cedar.

    Order matters and is enforced here: schemas FIRST, then the forbids. A forbid
    on a tool whose schema does not yet declare `user_id` is ACTIVE and denies
    every call (see tool_binding). `mode` is the per-policy enforcementMode:
    LOG_ONLY to observe the decisions before they bite, ACTIVE to enforce.
    """
    ac_control = boto3.client("bedrock-agentcore-control", region_name=REGION)
    gw = ac_control.get_gateway(gatewayIdentifier=gateway_id)
    gateway_arn = gw["gatewayArn"]
    engine_arn = (gw.get("policyEngineConfiguration") or {}).get("arn", "")
    if not engine_arn:
        raise RuntimeError(f"gateway {gateway_id} has no policy engine attached; "
                           f"the tool permits are not in place either")
    engine_id = engine_arn.rsplit("/", 1)[-1]

    names = {}
    paginator = ac_control.get_paginator("list_gateway_targets")
    for page in paginator.paginate(gatewayIdentifier=gateway_id):
        for t in page.get("items", []):
            names[t["name"]] = t["targetId"]

    action_names = {}
    for target, (output_key, schema_fn) in SCOPED_TARGETS.items():
        if target not in names:
            print(f"  [binding] {target}: not on this gateway, skipped")
            continue
        lambda_arn = outputs.get(output_key, "")
        if not lambda_arn:
            raise RuntimeError(f"{target}: stack output {output_key} is missing")
        schema = globals()[schema_fn]()
        _ensure_lambda_gateway_target(ac_control, gateway_id, target, lambda_arn, schema)
        for tool in schema:
            suffix = tool_binding.is_scoped(tool["name"])
            if suffix:
                action_names[suffix] = f"{target}___{tool['name']}"

    # The schema update must have landed before a forbid that reads `user_id`
    # can evaluate it; wait for each target to settle.
    for target in SCOPED_TARGETS:
        if target in names:
            for _ in range(60):
                status = ac_control.get_gateway_target(
                    gatewayIdentifier=gateway_id, targetId=names[target]).get("status", "")
                if status not in ("CREATING", "UPDATING", "SYNCHRONIZING"):
                    break
                time.sleep(2)

    def _wait(engine, pid):
        status = ""
        for _ in range(60):
            status = ac_control.get_policy(policyEngineId=engine, policyId=pid).get("status", "")
            if status not in ("CREATING", "UPDATING"):
                return status
            time.sleep(2)
        return status

    for line in tool_binding.ensure_binding_policies(
            ac_control, engine_id, gateway_arn, action_names, mode, wait=_wait):
        print(f"  [binding] {line}")


def only_tool_binding():
    """`--only-tool-binding [--log-only]`: apply the user_id binding and nothing else."""
    outputs = get_stack_outputs()
    with open(os.path.join(PROJECT_ROOT, "agentcore-state.json")) as f:
        gateway_id = json.load(f).get("gatewayId", "")
    if not gateway_id:
        raise RuntimeError("no gatewayId in agentcore-state.json — run the full setup first")
    mode = "LOG_ONLY" if "--log-only" in sys.argv else "ACTIVE"
    ensure_user_id_binding(gateway_id, outputs, mode)


if __name__ == "__main__":
    try:
        if "--only-tool-targets" in sys.argv:
            only_tool_targets()
        elif "--only-tool-binding" in sys.argv:
            only_tool_binding()
        else:
            main()
    except Exception as e:
        print(f"\nERROR: {e}", file=sys.stderr)
        sys.exit(1)
