"""Brands: which brand a user belongs to, and how a sign-in maps to a brand.

Several brands share one platform: one Cognito user pool, one agent, one gateway.
Each brand signs its users in through its own app client — with platform accounts
(AWS-A) or through its own IdP federated into the pool (AWS-B) — and every
downstream decision that differs by brand (config layer, knowledge base scope,
memory namespace, Cedar permits) reads the `brand` claim on the user's verified
idToken. This module decides what goes into that claim.

The rule that matters: a user's brand comes from a BINDING written once, server
side, when the user first appears — never from the client the user happens to
sign in through, and never from anything the browser sends.

  storage (table `smarthome-skills`, key userId / skillName)
    registry  ("__brand__", <brandId>)  displayName, appClientIds[], login,
                                        idpName, color, defaultModelId, status,
                                        deviceIds[], quota, tokenBudgetMonthly
    binding   (<sub>, "__brand__")      brand, source, boundAt

  registry fields that scope what a brand's users get (each absent = no limit)
    deviceIds[]          the catalog subset its users have; [] is none at all
                         (device_catalog.brand_device_ids). Applied by the IoT
                         Lambdas, which read the brand from the caller's binding.
    quota                {requestsPerMinute, perUserRequestsPerMinute}, applied
                         as Gateway rate limits (brand_quotas.py)
    tokenBudgetMonthly   int, tokens per calendar month (dashboard budget card)

  who writes a binding, and from what
    PostConfirmation (self sign-up)    the app client's brand   (user-init)
    first federated token issue        the IdP's brand          (pre-token)
    admin creates a user               the admin's chosen brand (admin API)
    migration of pre-brand users       the default brand        (script)

A binding is written with `attribute_not_exists`, so whichever writer runs first
wins and none can move a user to another brand afterwards.

Canonical copy. The Lambdas that need it carry byte-identical copies below the
body anchor, held identical by shared/tests/test_brands_parity.py.

Body anchor: every line from here on must match the canonical file.
"""

from __future__ import annotations

import time
from typing import Any

REGISTRY_USER_ID = "__brand__"
BINDING_SORT_KEY = "__brand__"
CLAIM = "brand"
DEFAULT_BRAND = "aws-a"

_REGISTRY_TTL_SECONDS = 60
_cache: dict[str, Any] = {"at": 0.0, "brands": None}


def registry(table, *, refresh: bool = False) -> dict[str, dict]:
    """{brandId: registry row} for every ACTIVE brand. Cached for a minute.

    Raises on a read failure: "no brands" and "could not read the brands" must not
    be the same answer, because the callers treat "no brand" as least privilege.
    """
    now = time.time()
    if not refresh and _cache["brands"] is not None and now - _cache["at"] < _REGISTRY_TTL_SECONDS:
        return _cache["brands"]
    from boto3.dynamodb.conditions import Key

    items: list[dict] = []
    kwargs: dict[str, Any] = {"KeyConditionExpression": Key("userId").eq(REGISTRY_USER_ID)}
    while True:
        resp = table.query(**kwargs)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    brands = {i["skillName"]: i for i in items
              if i.get("skillName") and (i.get("status") or "active") == "active"}
    _cache.update(at=now, brands=brands)
    return brands


def brand_for_client(brands: dict[str, dict], client_id: str) -> str | None:
    """The brand whose app client this is, or None."""
    for brand_id, row in brands.items():
        if client_id and client_id in (row.get("appClientIds") or []):
            return brand_id
    return None


def brand_for_provider(brands: dict[str, dict], provider_name: str) -> str | None:
    """The brand that federates through this IdP (Cognito provider name), or None."""
    for brand_id, row in brands.items():
        if provider_name and provider_name == row.get("idpName"):
            return brand_id
    return None


def federated_provider(user_attributes: dict) -> str | None:
    """The IdP name of a federated user, from Cognito's `identities` attribute."""
    import json

    raw = (user_attributes or {}).get("identities")
    if not raw:
        return None
    try:
        identities = json.loads(raw)
    except ValueError:
        return None
    for ident in identities if isinstance(identities, list) else []:
        name = (ident or {}).get("providerName")
        if name:
            return str(name)
    return None


def binding(table, sub: str) -> str | None:
    """The brand this user is bound to, or None if they have no binding."""
    if not sub:
        return None
    item = table.get_item(Key={"userId": sub, "skillName": BINDING_SORT_KEY}).get("Item")
    return (item or {}).get("brand") or None


def bind(table, sub: str, brand: str, source: str) -> str:
    """Bind `sub` to `brand` unless already bound. Returns the brand in effect.

    Never moves a user: an existing binding wins and is returned.
    """
    if not sub or not brand:
        raise ValueError("bind needs a sub and a brand")
    from botocore.exceptions import ClientError

    try:
        table.put_item(
            Item={"userId": sub, "skillName": BINDING_SORT_KEY, "brand": brand,
                  "source": source, "boundAt": int(time.time())},
            ConditionExpression="attribute_not_exists(userId)",
        )
        return brand
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        return binding(table, sub) or brand


def _reset_cache_for_tests() -> None:
    _cache.update(at=0.0, brands=None)
