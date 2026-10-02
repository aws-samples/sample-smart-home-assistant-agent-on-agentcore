"""Pre-authentication trigger: an account signs in only through its own brand's app.

Every brand signs in through its own app client of the one platform user pool, and
a user's brand is fixed by a server-side binding (brands.py). Nothing in Cognito
stops a password user of brand X from presenting their credentials to brand Y's
app client — the pool is shared. This trigger does: when the app client belongs to
a brand and the user is bound to a DIFFERENT brand, the sign-in is refused.

Fails OPEN on its own errors, deliberately. The brand claim is taken from the
binding, never from the client (pre-token), so a sign-in let through here during a
DynamoDB outage still carries the user's own brand — or no brand, which downstream
is least privilege. Refusing everyone because a table was briefly unreadable would
trade no security for an outage.

Users with no binding (platform staff, brand administrators) pass: they are not a
brand's end users. Federated users never reach this trigger (Cognito does not run
pre-authentication for IdP sign-ins); their binding is written from the IdP on
their first token.
"""

from __future__ import annotations

import logging
import os

import boto3

import brands

logger = logging.getLogger()
logger.setLevel(logging.INFO)

SKILLS_TABLE_NAME = os.environ.get("SKILLS_TABLE_NAME", "")
_table = None


class BrandMismatch(Exception):
    pass


def _skills_table():
    global _table
    if _table is None:
        _table = boto3.resource(
            "dynamodb", region_name=os.environ.get("AWS_REGION", "us-west-2")
        ).Table(SKILLS_TABLE_NAME)
    return _table


def check(event) -> None:
    """Raise BrandMismatch if this client's brand is not the user's brand."""
    client_id = ((event.get("callerContext") or {}).get("clientId") or "").strip()
    sub = (((event.get("request") or {}).get("userAttributes") or {}).get("sub") or "").strip()
    if not client_id or not sub:
        return
    table = _skills_table()
    bound = brands.binding(table, sub)
    if not bound:
        return
    client_brand = brands.brand_for_client(brands.registry(table), client_id)
    if client_brand and client_brand != bound:
        raise BrandMismatch(f"user {sub[:8]}... is bound to {bound}, client is {client_brand}")


def handler(event, _context=None):
    try:
        check(event)
    except BrandMismatch as exc:
        logger.warning("refusing cross-brand sign-in: %s", exc)
        # The message is what the app shows; it names no other brand or account.
        raise Exception("This account cannot sign in to this app.") from None
    except Exception as exc:  # noqa: BLE001
        logger.exception("pre-authentication brand check failed open (%s)", exc)
    return event
