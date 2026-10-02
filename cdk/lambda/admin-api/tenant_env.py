"""Admin API — per-tenant entryEnvironment configuration.

DDB layout (existing smarthome-skills table):
    user    PK: __global__         SK: __tenant_env_{sub}__
    brand   PK: __brand_{id}__     SK: __tenant_env__
    Fields: mode ("default" | "ab-bundles" | "ab-targets"),
            updatedAt, updatedBy.

A user's row is keyed by their Cognito SUB, like every per-user row — never the
email, which users of different brands can share (see user_keys.py). The admin
routes accept any identifier the console has (sub, username or email) and resolve
it; the caller's own route (`get_own_tenant_env`) takes the sub from the verified
token and nothing else. Rows written under an email before this change are moved by
scripts/migrate-user-keys-to-sub.py.

A brand's row lives in the brand's own partition, like every other brand-layer
object (config_layers.py). Not as `__tenant_env___brand_<id>____` under
`__global__`: that is the user-row shape, and the dashboard counts those rows as
per-user canaries, so a brand written there would be miscounted as a user.

Resolution, for the chatbot: the user's row, else their brand's (the `brand` claim
on the verified token), else "default". A row that says "default" is a choice and
wins over the brand's, so one user can be held back from a brand-wide A/B.
"""
import datetime as _dt
import json
import logging
import os
from urllib.parse import unquote

from boto3.dynamodb.conditions import Key

import config_layers
import user_keys

logger = logging.getLogger(__name__)

VALID_MODES = ("default", "ab-bundles", "ab-targets")
SK_PREFIX = "__tenant_env_"
SK_SUFFIX = "__"
BRAND_SK = "__tenant_env__"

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
    """Any identifier (sub, username, email, brand scope) -> the row key. Raises
    user_keys errors, which the admin API's handler answers with their own status
    (409 for an email several users share, 400 for an unknown brand or for
    `__global__`, which has no entry environment of its own: "default" IS it)."""
    key = user_keys.resolve(_cognito(), _pool_id(), identifier, table=_table()).key
    if key == config_layers.PLATFORM_SCOPE:
        raise user_keys.NotAUser(
            "the platform has no entry-environment row: an unset user or brand is "
            "'default'")
    return key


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


def _row_key(key: str) -> dict:
    """Where one scope's row lives: the brand's partition, or the user's SK."""
    if config_layers.is_brand_scope(key):
        return {"userId": key, "skillName": BRAND_SK}
    return {"userId": "__global__", "skillName": _sk(key)}


def _row(key: str) -> dict | None:
    return _table().get_item(Key=_row_key(key)).get("Item")


def _mode_fields(item: dict | None) -> dict:
    if not item:
        return {"mode": "default"}
    return {
        "mode": item.get("mode", "default"),
        "updatedAt": item.get("updatedAt"),
        "updatedBy": item.get("updatedBy"),
    }


def _mode_of(key: str) -> dict:
    return _mode_fields(_row(key))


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
        # Only real users: a key shaped like a scope is not a person, and before
        # brand rows had a partition of their own one could be written here.
        if not key or it.get("migratedTo") or not config_layers.is_user_key(key):
            continue
        overrides.append({
            "userId": key,
            "email": _display(key),
            "mode": it.get("mode", "default"),
            "updatedAt": it.get("updatedAt"),
            "updatedBy": it.get("updatedBy"),
        })
    return _resp(200, {"overrides": overrides, "brands": _brand_modes()})


def _brand_modes() -> list[dict]:
    """Every active brand with the mode its users get when they have no row.

    All of them, "default" included, so the console can show each brand's setting
    rather than only the ones somebody changed. A registry failure leaves the list
    empty and logged; the per-user overrides are still worth returning.
    """
    import brands

    try:
        registry = brands.registry(_table())
    except Exception as exc:  # noqa: BLE001
        logger.warning("brand registry unreadable; brand entry modes omitted: %s", exc)
        return []
    out = []
    for brand_id in sorted(registry):
        scope = config_layers.brand_scope(brand_id)
        if not scope:
            continue
        item = _row(scope)
        out.append({
            "brand": brand_id,
            "userId": scope,
            "displayName": registry[brand_id].get("displayName") or brand_id,
            "isOverride": bool(item),
            **_mode_fields(item),
        })
    return out


def get_tenant_env(event):
    """GET /skills?tenantEnv=1&userId={sub|email|__brand_<id>__} — the mode saved at
    that one scope (admin); "default" when it has no row."""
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
    mode". The brand is the verified `brand` claim, never a parameter, for the same
    reason.

    The user's row wins, else their brand's, else "default"; `layer` says which
    ("user", "brand" or "default").
    """
    claims = _claims(event)
    sub = claims.get("sub") or ""
    if not sub:
        return _resp(401, {"error": "no verified identity on the request"})
    item = _row(sub)
    if item:
        return _resp(200, {**_mode_fields(item), "layer": "user"})
    scope = config_layers.brand_scope(str(claims.get("brand") or ""))
    item = _row(scope) if scope else None
    if item:
        return _resp(200, {**_mode_fields(item), "layer": "brand"})
    return _resp(200, {"mode": "default", "layer": "default"})


def put_tenant_env(event):
    """PUT /skills/{userId}/__tenant_env__ body: {mode, acknowledgeMaskedOverride?}

    `userId` is a user identifier or a brand scope. Either can carry a text prompt
    of its own (a user's addendum, a brand's persona), and ab-bundles masks both:
    that runtime takes its whole prompt from the bundle. So the same 409 asks for
    an acknowledgement in both cases.
    """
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
                "message": (f"{identifier} has its own system prompt override. "
                            "ab-bundles mode replaces it via the hook. "
                            "Re-submit with acknowledgeMaskedOverride: true to confirm."),
            })

    now = _dt.datetime.utcnow().isoformat() + "Z"
    updated_by = _claims(event).get("email", "admin")
    _table().put_item(Item={
        **_row_key(user_key),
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
    _table().delete_item(Key=_row_key(user_key))
    return _resp(200, {"email": identifier, "userId": user_key, "mode": "default"})
