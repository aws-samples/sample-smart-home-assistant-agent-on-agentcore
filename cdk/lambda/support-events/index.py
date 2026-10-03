"""
Closes a support ticket when its Amazon Connect chat ends.

Invoked by the `smarthome-support-chat-disconnected` EventBridge rule
(SmartHomeContactCenterStack) with an "Amazon Connect Contact Event" whose
`detail.eventType` is DISCONNECTED and `detail.channel` is CHAT. The ticket is
found by `detail.contactId` on the `contactId` GSI of `smarthome-support`, which
the admin API's handoff route fills when it calls StartChatContact.

What it writes, on the ticket only:
  status                  agent_closed
  escalation.endedAt      the contact's disconnectTimestamp (else the event time)
  escalation.connectedAt  agentInfo.connectedToAgentTimestamp, only if not set yet
  updatedAt               now, in the type the row already uses

Idempotent: the update is conditional on the ticket still being in a handoff state
(`awaiting_agent` / `with_agent`) and still carrying this contactId, so a
redelivered event, or a stale GSI entry after a second handoff, changes nothing.
A contact with no ticket (one this deployment did not start) is a logged no-op.

The table's key names are read from DescribeTable rather than hard-coded, so the
sort key the main stack chose is the one used.
"""

import datetime as _dt
import json
import logging
import os
import time
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

TABLE_NAME = os.environ.get("SUPPORT_TABLE_NAME", "smarthome-support")
CONTACT_INDEX = os.environ.get("SUPPORT_CONTACT_INDEX", "contactId")

CLOSED = "agent_closed"
# The states a ticket is in while a Connect chat for it can exist. `awaiting_agent`
# too: the handoff route writes contactId and `with_agent` together, but a flow that
# fails at once (no queue) can disconnect before a slower writer gets there.
HANDOFF_STATES = ("awaiting_agent", "with_agent")

# The GSI is eventually consistent, and a chat whose flow fails disconnects within
# a second of StartChatContact, so the first query can miss a ticket written just
# before. A short bounded retry; a contact that is not ours costs ~3 s once.
LOOKUP_DELAYS = (1.0, 2.0)

_sleep = time.sleep
_table = None
_key_names = None


def _get_table():
    global _table
    if _table is None:
        _table = boto3.resource(
            "dynamodb", region_name=os.environ.get("AWS_REGION", "us-west-2")
        ).Table(TABLE_NAME)
    return _table


def _primary_key_names(table):
    """The table's (partition, sort) attribute names, read once per container."""
    global _key_names
    if _key_names is None:
        schema = table.meta.client.describe_table(TableName=TABLE_NAME)["Table"]["KeySchema"]
        _key_names = tuple(k["AttributeName"] for k in schema)
    return _key_names


def _now_iso():
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso(value):
    """Connect's `2021-08-04T17:18:37.000Z` -> `2021-08-04T17:18:37Z`; None if unparseable."""
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.timezone.utc)
    return parsed.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_event(event):
    """(contactId, endedAt, connectedAt) for a chat DISCONNECTED event, else None.

    The rule already filters on these, but the Lambda can be invoked by hand and a
    pattern can drift; anything else is ignored rather than acted on.
    """
    detail = (event or {}).get("detail") or {}
    if str(detail.get("eventType") or "").upper() != "DISCONNECTED":
        return None
    if str(detail.get("channel") or "").upper() != "CHAT":
        return None
    contact_id = detail.get("contactId")
    if not contact_id or not isinstance(contact_id, str):
        return None
    ended_at = (_iso(detail.get("disconnectTimestamp")) or _iso((event or {}).get("time"))
                or _now_iso())
    connected_at = _iso((detail.get("agentInfo") or {}).get("connectedToAgentTimestamp"))
    return contact_id, ended_at, connected_at


def updated_at_value(previous):
    """`updatedAt` in the type the row already uses (ISO string unless it is a number)."""
    if isinstance(previous, (int, float, Decimal)) and not isinstance(previous, bool):
        return int(time.time())
    return _now_iso()


def close_update(item, contact_id, ended_at, connected_at):
    """UpdateItem arguments (all but Key) that close `item` for `contact_id`.

    `escalation` is normally there (escalate_to_human writes it). If it is not, a
    nested `SET escalation.endedAt` would be a ValidationException, so the whole
    map is written instead.
    """
    names = {"#s": "status", "#cid": "contactId", "#u": "updatedAt", "#e": "escalation"}
    values = {
        ":closed": CLOSED,
        ":cid": contact_id,
        ":u": updated_at_value(item.get("updatedAt")),
    }
    for i, state in enumerate(HANDOFF_STATES):
        values[f":h{i}"] = state
    sets = ["#s = :closed", "#u = :u"]
    escalation = item.get("escalation")
    if isinstance(escalation, dict):
        names["#end"] = "endedAt"
        values[":end"] = ended_at
        sets.append("#e.#end = :end")
        if connected_at and not escalation.get("connectedAt"):
            names["#conn"] = "connectedAt"
            values[":conn"] = connected_at
            sets.append("#e.#conn = :conn")
    else:
        full = {"contactId": contact_id, "endedAt": ended_at}
        if connected_at:
            full["connectedAt"] = connected_at
        values[":esc"] = full
        sets.append("#e = :esc")
    in_handoff = " OR ".join(f"#s = :h{i}" for i in range(len(HANDOFF_STATES)))
    return {
        "UpdateExpression": "SET " + ", ".join(sets),
        "ConditionExpression": f"#cid = :cid AND ({in_handoff})",
        "ExpressionAttributeNames": names,
        "ExpressionAttributeValues": values,
    }


def _find_ticket_keys(table, contact_id):
    """Primary keys of the tickets indexed under `contact_id` (normally one)."""
    key_names = _primary_key_names(table)
    for delay in (0.0,) + LOOKUP_DELAYS:
        if delay:
            _sleep(delay)
        kwargs = {"IndexName": CONTACT_INDEX,
                  "KeyConditionExpression": Key("contactId").eq(contact_id)}
        found = []
        while True:
            resp = table.query(**kwargs)
            for item in resp.get("Items", []):
                if all(k in item for k in key_names):
                    found.append({k: item[k] for k in key_names})
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        if found:
            return found
    return []


def _close(table, key, contact_id, ended_at, connected_at):
    """Close one ticket. Returns 'closed' or why it was left alone."""
    item = table.get_item(Key=key, ConsistentRead=True).get("Item")
    if not item:
        return "gone"
    status = item.get("status")
    if item.get("contactId") != contact_id:
        return f"contact-moved (ticket now on {item.get('contactId')!r})"
    if status == CLOSED:
        return "already-closed"
    if status not in HANDOFF_STATES:
        return f"not-in-handoff (status {status!r})"
    try:
        table.update_item(Key=key, **close_update(item, contact_id, ended_at, connected_at))
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            # Changed between the read and the write; whatever changed it wins.
            return "changed-concurrently"
        raise
    return "closed"


def handler(event, context):
    parsed = parse_event(event)
    if parsed is None:
        detail = (event or {}).get("detail") or {}
        logger.info("ignored event: %s", json.dumps(
            {k: detail.get(k) for k in ("eventType", "channel", "contactId")}, default=str))
        return {"result": "ignored"}
    contact_id, ended_at, connected_at = parsed

    table = _get_table()
    keys = _find_ticket_keys(table, contact_id)
    if not keys:
        logger.info("no ticket for contact %s; nothing to close", contact_id)
        return {"result": "unknown-contact", "contactId": contact_id}

    outcomes = []
    for key in keys:
        outcome = _close(table, key, contact_id, ended_at, connected_at)
        logger.info("contact %s ticket %s: %s", contact_id, json.dumps(key, default=str), outcome)
        outcomes.append(outcome)
    return {"result": "closed" if "closed" in outcomes else outcomes[0],
            "contactId": contact_id, "tickets": len(keys), "outcomes": outcomes}
