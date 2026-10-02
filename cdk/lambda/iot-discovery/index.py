"""
Lambda function to discover available smart home devices.
Called as an AgentCore Gateway Lambda target.

Returns the shared device catalog (copied in next to this file at build time by
scripts/01-install-deps.sh) so the agent sees one definition of the fleet rather
than a second hardcoded list that drifts from the simulator's.

The response includes each device's `capabilities` — ranges, enums and units —
so the agent can pick valid parameters instead of guessing and being rejected.
`deviceType` and `powerOn`/`powerOff` are preserved because
agent/voice_session.py's turn_on_all_devices replays exactly those fields.

The list is the caller's BRAND's devices: each brand sells a subset of the one
catalog (`deviceIds` on its registry row, shared/device_catalog.py). The brand is
read server side from the binding of the Cedar-bound `user_id` (the caller's sub),
the same source the token's `brand` claim is written from, never from anything the
model or the browser sends. The `sub` is echoed back so the chatbot / voice agent
can confirm which simulator session it is addressing.
"""

import base64
import json
import logging
import os

import brands
import device_catalog

logger = logging.getLogger()
logger.setLevel(logging.INFO)

def _decode_jwt_sub(token):
    try:
        raw = (token or "").replace("Bearer ", "").split(".")
        if len(raw) < 2:
            return None
        payload = raw[1] + "=" * (-len(raw[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        return claims.get("sub")
    except Exception:
        return None


def _extract_user_sub(event, context):
    # Primary path: agent-wrapped call injected the runtime-validated sub.
    uid = event.get("user_id")
    if uid:
        return uid
    if hasattr(context, "client_context") and context.client_context:
        custom = getattr(context.client_context, "custom", None)
        if isinstance(custom, str):
            try:
                custom = json.loads(custom)
            except (json.JSONDecodeError, TypeError):
                custom = None
        if isinstance(custom, dict):
            for f in ("sub", "principalId", "bedrockAgentCorePrincipalId"):
                if custom.get(f):
                    return custom[f]
            token = custom.get("token") or custom.get("jwt") or custom.get("idToken")
            if token:
                sub = _decode_jwt_sub(token)
                if sub:
                    return sub
    for field in ("callerIdentity", "identity", "userIdentity"):
        identity = event.get(field)
        if isinstance(identity, dict):
            sub = identity.get("sub") or identity.get("principalId")
            if sub:
                return sub
    return None


SKILLS_TABLE_NAME = os.environ.get("SKILLS_TABLE_NAME", "")
_skills = None


def _skills_table():
    global _skills
    if _skills is None:
        import boto3

        _skills = boto3.resource(
            "dynamodb", region_name=os.environ.get("AWS_REGION", "us-west-2"),
        ).Table(SKILLS_TABLE_NAME)
    return _skills


def _brand_row(user_sub):
    """The caller's brand registry row, or None (unbound: the whole catalog).

    Raises when it cannot be decided, and the handler then refuses: fail closed, for
    the reason at device_catalog.BRAND_SCOPE_UNAVAILABLE. iot-control and iot-query
    carry the same function.
    """
    if not SKILLS_TABLE_NAME:
        raise device_catalog.BrandScopeError("SKILLS_TABLE_NAME is not configured")
    table = _skills_table()
    bound = brands.binding(table, user_sub)
    return device_catalog.brand_row_for(bound, brands.registry(table) if bound else {})


def handler(event, context):
    logger.info(f"Received event: {json.dumps(event, default=str)}")

    user_sub = _extract_user_sub(event, context)
    if not user_sub:
        return {"error": "caller identity missing — cannot list devices for unknown user"}

    try:
        brand_row = _brand_row(user_sub)
    except Exception as exc:  # noqa: BLE001 - any failure to decide the scope refuses
        logger.error("brand catalog unavailable for %s: %s", user_sub, exc)
        return {"error": device_catalog.BRAND_SCOPE_UNAVAILABLE}

    devices = device_catalog.discovery_payload(brand_row)
    return {
        "userId": user_sub,
        "devices": devices,
        "count": len(devices),
        "rooms": device_catalog.rooms(brand_row),
    }
