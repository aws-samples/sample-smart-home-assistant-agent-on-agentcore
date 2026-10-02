"""Admin API — per-tenant entryEnvironment configuration.

DDB layout (existing smarthome-skills table):
    PK: __global__   SK: __tenant_env_{sub}__
    Fields: mode ("default" | "ab-bundles" | "ab-targets"),
            updatedAt, updatedBy.

Keyed by the user's Cognito SUB, like every per-user row — never the email, which
users of different brands can share (see user_keys.py). The admin routes accept any
identifier the console has (sub, username or email) and resolve it; the caller's own
route (`get_own_tenant_env`) takes the sub from the verified token and nothing else.
Rows written under an email before this change are moved by
scripts/migrate-user-keys-to-sub.py.

Missing row resolves to "default" (server-side and client-side).
"""
import datetime as _dt
import json
import logging
import os
from urllib.parse import unquote

from boto3.dynamodb.conditions import Key

import user_keys

logger = logging.getLogger(__name__)

VALID_MODES = ("default", "ab-bundles", "ab-targets")
SK_PREFIX = "__tenant_env_"
SK_SUFFIX = "__"

_table_resource = None
_cognito_client = None


def _table():
    global _table_resource
    if _table_resource is None:
        import boto3
        _table_resource = boto3.resource("dynamodb").Table(os.environ["SKILLS_TABLE_NAME"])
    return _table_resource


def _cognito():
    global _cognito_client
    if _cognito_client is None:
        import boto3
        _cognito_client = boto3.client(
            "cognito-idp", region_name=os.environ.get("AWS_REGION", "us-west-2"))
    return _cognito_client


def _pool_id() -> str:
    return os.environ.get("COGNITO_USER_POOL_ID", "")


def _user_key(identifier: str) -> str:
    """Any identifier (sub, username, email) -> the sub. Raises user_keys errors,
    which the admin API's handler answers with their own status (409 for an email
    several users share)."""
    return user_keys.resolve(_cognito(), _pool_id(), identifier).key


def _display(user_key: str) -> str:
    """An email to show for a row key; the key itself when none can be had."""
    if "@" in user_key:
        return user_key  # a legacy email-keyed row
    return user_keys.email_for_sub(_cognito(), _pool_id(), user_key) or user_key


def _resp(status: int, body: dict) -> dict:
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Headers": "Content-Type,Authorization",
            "Access-Control-Allow-Methods": "GET,POST,PUT,DELETE,OPTIONS",
        },
        "body": json.dumps(body),
    }


def _claims(event) -> dict:
    return ((event.get("requestContext") or {}).get("authorizer") or {}).get("claims") or {}


def _sk(user_key: str) -> str:
    return f"{SK_PREFIX}{user_key}{SK_SUFFIX}"


def _key_from_sk(sk: str) -> str | None:
    if sk.startswith(SK_PREFIX) and sk.endswith(SK_SUFFIX):
        return sk[len(SK_PREFIX):-len(SK_SUFFIX)]
    return None


def _mode_of(user_key: str) -> dict:
    item = _table().get_item(Key={"userId": "__global__", "skillName": _sk(user_key)}).get("Item")
    if not item:
        return {"mode": "default"}
    return {
        "mode": item.get("mode", "default"),
        "updatedAt": item.get("updatedAt"),
        "updatedBy": item.get("updatedBy"),
    }


def list_tenant_envs(event):
    """GET /skills?tenantEnv=1 — list all per-tenant overrides.

    `userId` is the row key (the sub); `email` is for display, looked up per row.
    Rows the key migration already copied to their sub (`migratedTo`) are left out:
    the copy is the one that is read.
    """
    items = _table().query(
        KeyConditionExpression=Key("userId").eq("__global__")
            & Key("skillName").begins_with(SK_PREFIX),
    ).get("Items", [])

    overrides = []
    for it in items:
        key = _key_from_sk(it.get("skillName", ""))
        if not key or it.get("migratedTo"):
            continue
        overrides.append({
            "userId": key,
            "email": _display(key),
            "mode": it.get("mode", "default"),
            "updatedAt": it.get("updatedAt"),
            "updatedBy": it.get("updatedBy"),
        })
    return _resp(200, {"overrides": overrides})


def get_tenant_env(event):
    """GET /skills?tenantEnv=1&userId={sub|email} — single tenant's mode (admin)."""
    qs = event.get("queryStringParameters") or {}
    identifier = unquote(qs.get("userId", "") or "")
    if not identifier:
        return _resp(400, {"error": "userId required"})
    return _resp(200, _mode_of(_user_key(identifier)))


def get_own_tenant_env(event):
    """GET /sessions?action=tenant-env — the CALLER's own mode, for the chatbot.

    Reached before the admin gate, because every chatbot user needs their own mode
    to know which runtime to call. The key is the verified `sub` claim; a `userId`
    in the query string is ignored, so this cannot be turned into "show me anyone's
    mode".
    """
    sub = _claims(event).get("sub") or ""
    if not sub:
        return _resp(401, {"error": "no verified identity on the request"})
    return _resp(200, _mode_of(sub))


def put_tenant_env(event):
    """PUT /skills/{userId}/__tenant_env__ body: {mode, acknowledgeMaskedOverride?}"""
    path = event.get("pathParameters") or {}
    identifier = unquote(path.get("userId", ""))
    if not identifier:
        return _resp(400, {"error": "userId path param required"})

    body = json.loads(event.get("body") or "{}")
    mode = body.get("mode")
    if mode not in VALID_MODES:
        return _resp(400, {"error": f"mode must be one of {VALID_MODES}"})

    user_key = _user_key(identifier)
    if mode == "ab-bundles" and not body.get("acknowledgeMaskedOverride"):
        existing_prompt = _table().get_item(
            Key={"userId": user_key, "skillName": "__prompt_text__"}
        ).get("Item")
        if existing_prompt and existing_prompt.get("promptBody"):
            return _resp(409, {
                "error": "PerUserPromptWillBeMasked",
                "message": (f"{identifier} has a per-user system prompt override. "
                            "ab-bundles mode replaces it via the hook. "
                            "Re-submit with acknowledgeMaskedOverride: true to confirm."),
            })

    now = _dt.datetime.utcnow().isoformat() + "Z"
    updated_by = _claims(event).get("email", "admin")
    _table().put_item(Item={
        "userId": "__global__",
        "skillName": _sk(user_key),
        "mode": mode,
        "updatedAt": now,
        "updatedBy": updated_by,
    })
    return _resp(200, {"email": identifier, "userId": user_key, "mode": mode,
                       "updatedAt": now, "updatedBy": updated_by})


def delete_tenant_env(event):
    """DELETE /skills/{userId}/__tenant_env__ — fall back to default."""
    path = event.get("pathParameters") or {}
    identifier = unquote(path.get("userId", ""))
    if not identifier:
        return _resp(400, {"error": "userId path param required"})
    user_key = _user_key(identifier)
    _table().delete_item(Key={"userId": "__global__", "skillName": _sk(user_key)})
    return _resp(200, {"email": identifier, "userId": user_key, "mode": "default"})
