"""After-sales support routes: the user's hand-off to a human, and the console's ticket list.

Spec docs/superpowers/specs/2026-10-02-customer-service-agent-design.md §2.4-§2.5.

    GET  /sessions?action=support-handoffs        the caller's tickets in awaiting_agent
    POST /sessions?action=support-handoff-start   {ticketId} -> StartChatContact
    GET  /support/tickets?brand=&status=&limit=   the console's list (admins only)

The first two are self routes, served before the admin gate to every signed-in user,
and they read identity from the VERIFIED claims only: the ticket row is keyed on the
caller's `sub`, so "only your own ticket" is the key of the read, not a filter after
it, and the queue is the caller's `brand` claim, never a request field.

The participant token goes from Connect straight to the caller's browser and is never
stored, logged or shown to a model. That is the point of the two-step hand-off: the
sub-agent only marks the ticket `awaiting_agent`; the user presses "connect" and the
browser asks for its own token here (spec §2.4, "令牌不经过模型").

Every function takes its clients and returns `(status, body)`, so index.py stays the
only place that knows about boto3 and the tests drive the rules with fakes.
"""

from __future__ import annotations

import logging
from typing import Callable

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

import config_layers
# Byte-identical copy of shared/support_model.py (shared/tests/test_support_model_parity.py):
# the statuses, the ticket key and the `awaiting_agent -> with_agent` step are the
# sub-agent's and the Connect event Lambda's too, so they are not restated here.
import support_model as sm

logger = logging.getLogger()

# The ticket table's sort key (support_model.build_ticket writes it).
SORT_KEY = "sk"

# Written by scripts/setup-contact-center.py into the skills table. Read per request
# rather than passed as Lambda environment: a CDK-declared environment change resets
# this Lambda's script-patched variables (spec §2.4).
CONNECT_CONFIG_KEY = {"userId": "__support__", "skillName": "__connect__"}
QUEUE_FIELD = "supportQueueArn"

# Connect limits, per the API reference (read 2026-10-02):
#   StartChatContact Attributes   keys [A-Za-z0-9_-]; values <= 32,767 chars; at most
#                                 32,768 UTF-8 bytes across all pairs of a contact
#   ChatMessage.Content           1..16,384 bytes (chat, customer -> agent: 16,384 bytes)
#   ParticipantDetails.DisplayName 1..256 characters
#   ClientToken                   <= 500 characters
# The summary is cut well inside these: an attribute is for routing and a glance, the
# first message carries the text the agent reads.
SUMMARY_ATTRIBUTE_MAX_CHARS = 1000
INITIAL_MESSAGE_MAX_BYTES = 4000
DISPLAY_NAME_MAX_CHARS = 64
CLIENT_TOKEN_MAX_CHARS = 500
SUPPORTED_CONTENT_TYPES = ["text/plain", "text/markdown"]

HANDOFF_SUMMARY_MAX_CHARS = 200
DEFAULT_LIST_LIMIT = 50
MAX_LIST_LIMIT = 200
# Pages read per brand before giving up on filling `limit` (a status filter applies
# after DynamoDB's page limit, so a rare status can need several pages).
MAX_PAGES_PER_BRAND = 10
# Distinct users whose email the listing looks up (one Cognito read each).
MAX_EMAIL_LOOKUPS = 50

ALL_BRANDS = "all"


def _err(http_status: int, error: str, message: str, **extra) -> tuple[int, dict]:
    return http_status, {"error": error, "message": message, **extra}


def _text(value) -> str:
    return " ".join(str(value or "").split())


def _cut_chars(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _cut_bytes(text: str, limit: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    # `ignore` drops a character the byte cut split in two.
    return raw[:limit - 3].decode("utf-8", "ignore") + "…"


def _query_all(table, **kwargs) -> list[dict]:
    items: list[dict] = []
    while True:
        resp = table.query(**kwargs)
        items.extend(resp.get("Items", []))
        if not resp.get("LastEvaluatedKey"):
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def _is_ticket(item: dict) -> bool:
    return str(item.get(SORT_KEY) or "").startswith(sm.TICKET_PREFIX)


def _ticket_id(item: dict) -> str:
    return str(item.get("ticketId") or sm.ticket_id_from_key(str(item.get(SORT_KEY) or "")))


def _claims_identity(claims: dict) -> tuple[str, str]:
    sub = str((claims or {}).get("sub") or "")
    brand = str((claims or {}).get("brand") or "")
    return sub, brand if config_layers.valid_brand_id(brand) else ""


# ---------------------------------------------------------------------------
# GET /sessions?action=support-handoffs
# ---------------------------------------------------------------------------

def own_handoffs(support_table, claims: dict) -> tuple[int, dict]:
    """The caller's tickets waiting for a human, newest request first.

    Minimal fields: the chatbot polls this after every turn and shows a banner, so
    nothing here is more than the banner and the hand-off call need. ConsistentRead,
    because the turn that just escalated wrote the row a moment ago.
    """
    sub, _brand = _claims_identity(claims)
    if not sub:
        return _err(401, "Unauthenticated", "no verified identity on the request")
    items = _query_all(
        support_table,
        KeyConditionExpression=Key("userId").eq(sub) & Key(SORT_KEY).begins_with(sm.TICKET_PREFIX),
        ConsistentRead=True,
    )
    waiting = [i for i in items if i.get("status") == sm.STATUS_AWAITING_AGENT]

    def requested(item):
        return str((item.get("escalation") or {}).get("requestedAt") or item.get("updatedAt") or "")

    waiting.sort(key=requested, reverse=True)
    return 200, {"handoffs": [{
        "ticketId": _ticket_id(i),
        "category": i.get("category"),
        "deviceId": i.get("deviceId"),
        "summary": _cut_chars(_text(i.get("summary")), HANDOFF_SUMMARY_MAX_CHARS),
        "requestedAt": requested(i),
    } for i in waiting]}


# ---------------------------------------------------------------------------
# POST /sessions?action=support-handoff-start
# ---------------------------------------------------------------------------

def _sentiment_label(ticket: dict) -> str:
    """The mood the escalation recorded, else the latest known note's."""
    esc = ticket.get("escalation") or {}
    label = esc.get("sentiment")
    if isinstance(label, dict):  # tolerate {sentiment, score}
        label = label.get("sentiment")
    if label and label != sm.UNKNOWN:
        return str(label)
    return str(sm.latest_known_sentiment(ticket).get("sentiment") or sm.UNKNOWN)


def display_name(claims: dict) -> str:
    """The name the agent sees: the email's local part, else "Customer".

    Never the full address: the agent workspace shows it to whoever takes the chat,
    and the local part is enough to greet someone by.
    """
    email = str((claims or {}).get("email") or "").strip()
    local = email.split("@", 1)[0].strip() if "@" in email else ""
    return _cut_chars(local, DISPLAY_NAME_MAX_CHARS) if local else "Customer"


def chat_request(*, config: dict, queue_arn: str, ticket: dict, brand: str,
                 claims: dict) -> dict:
    """The StartChatContact arguments for one ticket. Pure, for the tests.

    `ClientToken` is the ticket and the moment it was escalated, so a double click or
    a retry repeats the SAME contact (Connect answers a repeated token with the
    original contact) instead of queueing a second chat for one problem, while a
    ticket escalated again later gets a new one.
    """
    ticket_id = _ticket_id(ticket)
    summary = _text(ticket.get("summary")) or ticket_id
    esc = ticket.get("escalation") or {}
    token = f"handoff#{ticket_id}#{esc.get('requestedAt') or ticket.get('updatedAt') or ''}"
    return {
        "InstanceId": str(config["instanceId"]),
        "ContactFlowId": str(config["chatFlowId"]),
        "ParticipantDetails": {"DisplayName": display_name(claims)},
        # Contact attributes: string to string. The flow routes on `queueArn`
        # (UpdateContactTargetQueue); the rest is for the agent and the event Lambda.
        "Attributes": {
            "brand": brand,
            "ticketId": ticket_id,
            "queueArn": queue_arn,
            "sentiment": _sentiment_label(ticket),
            "summary": _cut_chars(summary, SUMMARY_ATTRIBUTE_MAX_CHARS),
        },
        "InitialMessage": {"ContentType": "text/plain",
                           "Content": _cut_bytes(summary, INITIAL_MESSAGE_MAX_BYTES)},
        "SupportedMessagingContentTypes": list(SUPPORTED_CONTENT_TYPES),
        "ClientToken": token[:CLIENT_TOKEN_MAX_CHARS],
        # ChatDurationInMinutes left out: Connect's default (25 hours).
    }


def read_connect_config(config_table) -> dict | None:
    """The Connect config row, when it names an instance and a chat flow."""
    item = (config_table.get_item(Key=CONNECT_CONFIG_KEY) or {}).get("Item") or {}
    if not item.get("instanceId") or not item.get("chatFlowId"):
        return None
    return item


def _connect_error(exc: ClientError) -> tuple[int, dict]:
    err = exc.response.get("Error", {})
    code = err.get("Code", "ClientError")
    message = err.get("Message", str(exc))
    if code in ("LimitExceededException", "ThrottlingException", "TooManyRequestsException"):
        return _err(429, code, f"Amazon Connect is busy; try again shortly ({message})")
    return _err(503, code, f"Amazon Connect refused the chat: {message}")


def start_handoff(*, support_table, config_table, registry: Callable[[], dict],
                  connect_for: Callable[[str], object], claims: dict, body: dict,
                  now: str, default_region: str) -> tuple[int, dict]:
    """Start the Connect chat for one of the caller's `awaiting_agent` tickets.

    Order: every check that needs nothing but our own tables, then StartChatContact,
    then the write, conditional on the ticket still awaiting the same escalation. A
    second click that loses that race gets the same contact back (the ClientToken
    made Connect return it) rather than a 409 for a chat that is in fact open.
    """
    sub, brand = _claims_identity(claims)
    if not sub:
        return _err(401, "Unauthenticated", "no verified identity on the request")
    try:
        ticket_id = sm.normalise_ticket_id((body or {}).get("ticketId"))
    except sm.SupportError as exc:
        return _err(400, "InvalidTicketId", str(exc))
    if not brand:
        return _err(409, "NoBrand", "this sign-in carries no brand, so there is no "
                    "support queue to put the chat in")

    key = {"userId": sub, SORT_KEY: sm.ticket_key(ticket_id)}
    ticket = (support_table.get_item(Key=key, ConsistentRead=True) or {}).get("Item")
    if not ticket:
        # Also the answer for another user's ticket id: the key is the caller's sub.
        return _err(404, "TicketNotFound", f"you have no ticket {ticket_id}")
    status = ticket.get("status")
    if status != sm.STATUS_AWAITING_AGENT:
        return _err(409, "TicketNotAwaitingAgent",
                    f"ticket {ticket_id} is {status}, not waiting for a human agent",
                    status=status)
    if ticket.get("brand") and ticket.get("brand") != brand:
        return _err(409, "BrandMismatch",
                    f"ticket {ticket_id} belongs to brand {ticket.get('brand')}, "
                    f"this sign-in to {brand}")

    config = read_connect_config(config_table)
    if not config:
        return _err(503, "ContactCenterNotConfigured",
                    "Amazon Connect is not set up for this platform yet "
                    "(scripts/setup-contact-center.py writes its configuration)")
    try:
        queue_arn = str((registry().get(brand) or {}).get(QUEUE_FIELD) or "")
    except Exception as exc:  # noqa: BLE001 - an unreadable registry is not "no queue"
        logger.warning("brand registry unreadable for the hand-off: %s", exc)
        return _err(503, "BrandRegistryUnavailable", str(exc))
    if not queue_arn:
        return _err(503, "SupportQueueNotConfigured",
                    f"brand {brand} has no support queue in Amazon Connect yet "
                    "(scripts/setup-contact-center.py sets supportQueueArn)")

    region = str(config.get("region") or default_region)
    request = chat_request(config=config, queue_arn=queue_arn, ticket=ticket,
                           brand=brand, claims=claims)
    try:
        started = connect_for(region).start_chat_contact(**request)
    except ClientError as exc:
        logger.warning("StartChatContact failed for ticket %s: %s", ticket_id,
                       exc.response.get("Error", {}).get("Code"))
        return _connect_error(exc)
    contact_id = started.get("ContactId") or ""
    out = {"ticketId": ticket_id, "contactId": contact_id,
           "participantId": started.get("ParticipantId") or "",
           "participantToken": started.get("ParticipantToken") or "",
           "region": region}
    if not contact_id or not out["participantToken"]:
        return _err(502, "ContactCenterBadResponse",
                    "Amazon Connect started no chat participant")

    updated = sm.start_handoff(ticket, contact_id, now)
    names = {"#s": "status", "#c": "contactId", "#e": "escalation", "#u": "updatedAt"}
    values = {":with": updated["status"], ":cid": contact_id,
              ":esc": updated["escalation"], ":now": now,
              ":awaiting": sm.STATUS_AWAITING_AGENT}
    condition = "#s = :awaiting"
    requested_at = (ticket.get("escalation") or {}).get("requestedAt")
    if requested_at:
        # The same escalation we read, not a newer one written in between.
        names["#r"] = "requestedAt"
        values[":req"] = requested_at
        condition += " AND #e.#r = :req"
    try:
        support_table.update_item(
            Key=key,
            UpdateExpression="SET #s = :with, #c = :cid, #e = :esc, #u = :now",
            ConditionExpression=condition,
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        current = (support_table.get_item(Key=key, ConsistentRead=True) or {}).get("Item") or {}
        if current.get("status") == sm.STATUS_WITH_AGENT and current.get("contactId") == contact_id:
            logger.info("hand-off for ticket %s already recorded on contact %s",
                        ticket_id, contact_id)
            return 200, out
        logger.warning("hand-off for ticket %s lost the race: now %s on %s, ours %s",
                       ticket_id, current.get("status"), current.get("contactId"), contact_id)
        return _err(409, "TicketNotAwaitingAgent",
                    f"ticket {ticket_id} changed while the chat was starting",
                    status=current.get("status"))
    logger.info("hand-off started: ticket %s brand %s contact %s", ticket_id, brand, contact_id)
    return 200, out


# ---------------------------------------------------------------------------
# GET /support/tickets?brand=&status=&limit=
# ---------------------------------------------------------------------------

def _brand_tickets(support_table, brand: str, status: str, limit: int) -> tuple[list, bool]:
    """Up to `limit` of a brand's tickets, newest first; and whether more were left."""
    kwargs = {"IndexName": sm.BRAND_INDEX,
              "KeyConditionExpression": Key("brand").eq(brand),
              "ScanIndexForward": False, "Limit": limit}
    if status:
        kwargs["FilterExpression"] = Attr("status").eq(status)
    items: list[dict] = []
    for _page in range(MAX_PAGES_PER_BRAND):
        resp = support_table.query(**kwargs)
        items.extend(i for i in resp.get("Items", []) if _is_ticket(i))
        last = resp.get("LastEvaluatedKey")
        if len(items) >= limit or not last:
            return items[:limit], bool(last) or len(items) > limit
        kwargs["ExclusiveStartKey"] = last
    return items[:limit], True


def _note_view(note: dict) -> dict:
    return {"at": note.get("at"), "text": note.get("text"),
            "sentiment": note.get("sentiment") or sm.UNKNOWN, "score": note.get("score")}


def ticket_view(item: dict, email: str = "") -> dict:
    """A ticket row as the console shows it: everything but the table's own keys."""
    notes = [_note_view(n) for n in (item.get("notes") or []) if isinstance(n, dict)]
    esc = item.get("escalation") or {}
    return {
        "ticketId": _ticket_id(item),
        "userId": item.get("userId"),
        "email": email,
        "brand": item.get("brand") or "",
        "status": item.get("status"),
        "category": item.get("category"),
        "deviceId": item.get("deviceId"),
        "summary": item.get("summary"),
        "notes": notes,
        "escalation": {k: esc.get(k) for k in ("reason", "requestedAt", "sentiment", "score",
                                               "contactId", "connectedAt", "endedAt")
                       if esc.get(k) is not None} or None,
        "contactId": item.get("contactId") or esc.get("contactId"),
        "createdAt": item.get("createdAt"),
        "updatedAt": item.get("updatedAt"),
    }


def list_tickets(*, support_table, registry: Callable[[], dict],
                 email_for: Callable[[str], str], params: dict) -> tuple[int, dict]:
    """The console's ticket list: one brand, or every active brand ("" or `all`).

    A brand admin reaches this only through admin_roles, which has already forced
    `brand` to one of theirs; the listing filter there drops anything else again.
    """
    params = params or {}
    asked = str(params.get("brand") or "").strip()
    status = str(params.get("status") or "").strip()
    if status and status not in sm.STATUSES:
        return _err(400, "InvalidStatus", f"status must be one of {list(sm.STATUSES)}")
    try:
        limit = int(params.get("limit") or DEFAULT_LIST_LIMIT)
    except (TypeError, ValueError):
        return _err(400, "InvalidLimit", "limit must be a whole number")
    limit = max(1, min(limit, MAX_LIST_LIMIT))

    if asked in ("", ALL_BRANDS):
        try:
            brands = sorted(registry())
        except Exception as exc:  # noqa: BLE001
            logger.warning("brand registry unreadable for the ticket list: %s", exc)
            return _err(503, "BrandRegistryUnavailable", str(exc))
    elif config_layers.valid_brand_id(asked):
        brands = [asked]
    else:
        return _err(400, "InvalidBrand", f"{asked!r} is not a brand id")

    rows: list[dict] = []
    more = False
    for brand in brands:
        got, left = _brand_tickets(support_table, brand, status, limit)
        rows.extend(got)
        more = more or left
    rows.sort(key=lambda i: str(i.get("updatedAt") or ""), reverse=True)
    more = more or len(rows) > limit
    rows = rows[:limit]

    emails: dict[str, str] = {}
    for sub in dict.fromkeys(str(r.get("userId") or "") for r in rows):
        if sub and len(emails) < MAX_EMAIL_LOOKUPS:
            emails[sub] = email_for(sub) or ""
    return 200, {
        "tickets": [ticket_view(r, emails.get(str(r.get("userId") or ""), "")) for r in rows],
        "brand": None if asked in ("", ALL_BRANDS) else asked,
        "brands": brands,
        "status": status or None,
        "limit": limit,
        "truncated": more,
    }
