"""Customer-service tools, built per request from the verified caller.

Like task-management, these do NOT go through the tools Gateway: a ticket is this
agent's own data, not a device command, so there is nothing for Cedar to authorise
about writing one. The partition key is therefore handled here, carefully:

  - `user_id` is closed over from `caller.sub`, verified from the token the A2A
    gateway derived for this user, and appears in NO model-facing signature. A parameter the model can
    fill is one a prompt injection can fill, and this one would read another
    user's tickets.
  - `brand` is closed over from the token's brand claim. It decides which devices a
    ticket may name and whose warranty terms apply, so a model must not choose it.
  - The user's own words (`caller.user_utterance`, A2A metadata the orchestrator
    copied from the user's message — shared/a2a_session.py) are closed over too.
    They are what sentiment is judged on and where a hand-off's "yes" must come
    from. The model sees only the orchestrator's restatement, and if it could pass
    the words in, it could calm a furious message down or write the consent it
    needs.

What the runtime may touch is bounded by its IAM grant (a2a-agent-registry/deploy.py):
read/write on `smarthome-support` and its indexes, GetItem on `smarthome-skills`
(the brand row, which it already reads for prompt governance), and
`comprehend:DetectSentiment`. It never calls Amazon Connect: `escalate_to_human`
only marks the ticket `awaiting_agent`, and the user starts the chat from the app,
so a participant token never passes through a model.

The rules — ids, statuses, warranty arithmetic, the three escalation rules, the
consent check, text limits — are in shared/support_model.py, shared with the admin
API and the Connect event Lambda.
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import secrets

logger = logging.getLogger(__name__)

TABLE_ENV = "SUPPORT_TABLE_NAME"
DEFAULT_TABLE = "smarthome-support"
# Read for the brand registry row only: which devices this brand sells and its
# `warrantyMonths`. The runtime's grant on this table is GetItem, which it already
# holds for prompt governance.
SKILLS_TABLE_ENV = "SKILLS_TABLE_NAME"

# How many of a user's tickets one list returns, newest first. A context bound: a
# user with more than this asks about a specific one, by id.
LIST_LIMIT = 20
# How far back the duplicate check looks. An active ticket older than the newest
# fifty is not the one a retry just created.
DUPLICATE_SCAN = 50

_resource = None
_comprehend = None


def _dynamodb():
    global _resource
    if _resource is None:
        import boto3

        _resource = boto3.resource(
            "dynamodb", region_name=os.environ.get("AWS_REGION", "us-west-2"))
    return _resource


def _table():
    return _dynamodb().Table(os.environ.get(TABLE_ENV, DEFAULT_TABLE))


def _brand_row(brand: str):
    """The registry row scoping this caller's devices and terms; None for no brand.

    One GetItem on `("__brand__", <brand>)`, judged by the same rule as the IoT
    Lambdas and task-management: no brand is the whole catalog; a brand with no
    ACTIVE row raises BrandScopeError.
    """
    import device_catalog

    if not brand:
        return None
    name = os.environ.get(SKILLS_TABLE_ENV, "")
    if not name:
        raise device_catalog.BrandScopeError("no skills table configured")
    item = _dynamodb().Table(name).get_item(
        Key={"userId": "__brand__", "skillName": brand}).get("Item") or {}
    # brands.registry's rule: a row with no status is active.
    active = bool(item) and (item.get("status") or "active") == "active"
    return device_catalog.brand_row_for(brand, {brand: item} if active else {})


def _comprehend_client():
    """Comprehend with tight timeouts: a slow sentiment call must not stall a ticket.

    Two attempts, two-second connect, three-second read. Every caller treats a
    failure as `unknown`, so the cost of giving up early is one missing mood on one
    note, and the cost of waiting is the user staring at a spinner.
    """
    global _comprehend
    if _comprehend is None:
        import boto3
        from botocore.config import Config

        _comprehend = boto3.client(
            "comprehend", region_name=os.environ.get("AWS_REGION", "us-west-2"),
            config=Config(connect_timeout=2, read_timeout=3,
                          retries={"total_max_attempts": 2, "mode": "standard"}))
    return _comprehend


def detect_sentiment(text: str) -> dict:
    """Comprehend's view of `text`, or `unknown`. Never raises.

    A ticket is never refused for want of a sentiment (shared/support_model.py):
    an empty text is not sent at all (Comprehend rejects it), a long one is cut to
    5000 bytes, and any failure — throttling, a missing IAM grant, a timeout — is
    logged by type and returned as `unknown`.
    """
    import support_model as sm

    payload = sm.comprehend_text(text)
    if not payload:
        return sm.unknown_sentiment()
    try:
        response = _comprehend_client().detect_sentiment(
            Text=payload, LanguageCode=sm.sentiment_language(payload))
    except Exception as exc:  # noqa: BLE001
        logger.warning("sentiment unavailable (%s); recording unknown",
                       type(exc).__name__)
        return sm.unknown_sentiment()
    return sm.sentiment_from_comprehend(response)


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _plain(value):
    """DynamoDB hands back Decimal, which json.dumps refuses."""
    from decimal import Decimal

    if isinstance(value, Decimal):
        return int(value) if value % 1 == 0 else float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _ok(payload: dict) -> str:
    return json.dumps(_plain(payload), ensure_ascii=False)


def _err(message: str) -> str:
    """An error the model can act on, returned rather than raised (a raised error
    reaches the model as a stack trace; a sentence naming what would work gets the
    next call right)."""
    return json.dumps({"error": message}, ensure_ascii=False)


def _is_conditional_failure(exc: Exception) -> bool:
    response = getattr(exc, "response", None) or {}
    return (response.get("Error") or {}).get("Code") == "ConditionalCheckFailedException"


def _public_sentiment(mood: dict) -> dict:
    return {"sentiment": mood.get("sentiment"), "score": mood.get("score"),
            "negativeScore": mood.get("negative")}


def _ticket_view(item: dict) -> dict:
    """A ticket as the model may see it: everything but the keys."""
    return {k: v for k, v in item.items() if k not in ("userId", "sk")}


def build_tools(caller) -> list:
    """Return this request's tools, scoped to `caller`."""
    import sys
    from pathlib import Path

    # shared/ is copied next to the agent code by deploy.py's render step.
    shared = Path(__file__).resolve().parent.parent / "shared"
    if shared.is_dir() and str(shared) not in sys.path:
        sys.path.insert(0, str(shared))

    try:
        import device_catalog
        import support_model as sm
    except ImportError as exc:  # pragma: no cover - packaging failure
        logger.error("support model unavailable: %s", exc)
        return []

    if not caller.sub:
        # Every row below is keyed on this value. Without it there is no scope to
        # act in, and defaulting to anything shared would mix users' tickets.
        logger.error("no verified user identity — refusing to build support tools")
        return []

    user_id = caller.sub  # closed over; never a tool parameter
    brand = caller.brand or ""
    utterance = getattr(caller, "user_utterance", "") or ""
    table = _table()

    # The brand row bounds which devices a ticket may name and supplies the
    # warranty terms. Read once; a failure refuses the device tools (as the IoT
    # Lambdas refuse) but leaves the user's existing tickets readable, because
    # "what happened to my ticket" does not depend on the catalog.
    try:
        brand_row = _brand_row(brand)
        scope_error = ""
    except Exception as exc:  # noqa: BLE001
        logger.error("cannot scope support to brand %r (%s)", brand,
                     type(exc).__name__)
        brand_row, scope_error = None, device_catalog.BRAND_SCOPE_UNAVAILABLE

    # One Comprehend call per request at most, however many tools ask: the words
    # do not change within a request.
    mood_cache: dict = {}

    def _mood() -> dict:
        if "value" not in mood_cache:
            mood_cache["value"] = (detect_sentiment(utterance) if utterance
                                   else sm.unknown_sentiment())
        return mood_cache["value"]

    def _device(device_id: str):
        """(device, error). Outside the brand's catalog is the same as unknown."""
        if scope_error:
            return None, scope_error
        device = device_catalog.device_by_id((device_id or "").strip(), brand_row)
        if device is None:
            known = ", ".join(device_catalog.device_ids(brand_row)) or "none"
            return None, (f"unknown device {device_id!r}. This user's devices are: "
                          f"{known}")
        return device, ""

    def _today() -> _dt.date:
        return sm.service_today(_dt.datetime.now(_dt.timezone.utc))

    def _my_tickets(limit: int) -> list:
        from boto3.dynamodb.conditions import Key

        resp = table.query(
            KeyConditionExpression=Key("userId").eq(user_id)
            & Key("sk").begins_with(sm.TICKET_PREFIX),
            ScanIndexForward=False,  # newest first: ids are time-ordered
            Limit=limit)
        # Defence in depth: a user's brand binding never changes, so another
        # brand's row under this sub should not exist — and is not shown if it does.
        return [i for i in resp.get("Items", []) if (i.get("brand") or "") == brand]

    def _load(ticket_id: str):
        """(ticket, error) for one of THIS user's tickets."""
        try:
            tid = sm.normalise_ticket_id(ticket_id)
        except sm.SupportError as exc:
            return None, str(exc)
        item = table.get_item(Key={"userId": user_id,
                                   "sk": sm.ticket_key(tid)}).get("Item") or {}
        if not item or (item.get("brand") or "") != brand:
            return None, (f"no ticket {tid} for this user — call list_my_tickets to "
                          "see their ticket ids")
        return item, ""

    def _replace(updated: dict, previous: dict) -> None:
        """Write `updated` only if nobody changed the ticket since it was read.

        The hand-off route and the Connect event Lambda write tickets too. A plain
        put would let a note added here silently undo `with_agent` written there a
        moment earlier; conditioning on `status` and `updatedAt` makes that a
        refusal the model can relay instead.
        """
        from boto3.dynamodb.conditions import Attr

        table.put_item(
            Item=updated,
            ConditionExpression=Attr("status").eq(previous.get("status"))
            & Attr("updatedAt").eq(previous.get("updatedAt")))

    from strands import tool as strands_tool

    @strands_tool
    def open_ticket(device_id: str, category: str, summary: str) -> str:
        """Open an after-sales ticket for one of the user's devices.

        category is one of: fault (it does not work), complaint (about the product
        or the service), consultation (a question), return (they want to send it
        back). summary is one or two sentences, in the user's language, of what is
        wrong — under 500 characters.

        The user's mood is read from their own words this turn, not from your
        summary, and comes back as `sentiment` with `escalation` advice. If the
        user already has an active ticket for the same device and category, this
        refuses and names it: add a note to that ticket instead.
        """
        device, problem = _device(device_id)
        if problem:
            return _err(problem)
        try:
            category_value = sm.check_category(category)
            existing = sm.active_duplicate(_my_tickets(DUPLICATE_SCAN),
                                           device["deviceId"], category_value)
        except sm.SupportError as exc:
            return _err(str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception("could not read tickets")
            return _err(f"the user's tickets could not be read, so nothing was "
                        f"opened: {type(exc).__name__}")
        if existing:
            return _err(
                f"the user already has ticket {existing.get('ticketId')} "
                f"({existing.get('status')}) for this device and category. Add a note "
                "to it with add_ticket_note rather than opening a second one")

        mood = _mood()
        now = _now()
        for _attempt in range(2):
            ticket_id = sm.new_ticket_id(_dt.datetime.now(_dt.timezone.utc),
                                         secrets.token_hex(2))
            try:
                item = sm.build_ticket(
                    user_id=user_id, brand=brand, ticket_id=ticket_id,
                    device_id=device["deviceId"], category=category_value,
                    summary=summary, now=now, sentiment=mood,
                    said=sm.utterance_digest(utterance))
            except sm.SupportError as exc:
                return _err(str(exc))
            try:
                from boto3.dynamodb.conditions import Attr

                table.put_item(Item=item, ConditionExpression=Attr("sk").not_exists())
                break
            except Exception as exc:  # noqa: BLE001
                if _is_conditional_failure(exc):
                    continue  # the same id in the same second: draw again
                logger.exception("could not store ticket")
                return _err(f"the ticket could not be saved: {type(exc).__name__}")
        else:
            return _err("the ticket could not be saved (id collision); try once more")

        return _ok({
            "opened": sm.summarise_ticket(item),
            "device": device_catalog.label(device),
            "sentiment": _public_sentiment(mood),
            "escalation": sm.escalation_advice(mood, item["notes"], utterance),
            "note": "Saved. Give the user the ticket id. If escalation.suggested is "
                    "true, OFFER a human agent and wait for their answer.",
        })

    @strands_tool
    def list_my_tickets() -> str:
        """List this user's tickets, newest first: id, status, device, summary.

        Use it to answer "what happened to my ticket", and to find the real ticket
        id before reading or adding to one.
        """
        try:
            items = _my_tickets(LIST_LIMIT)
        except Exception as exc:  # noqa: BLE001
            logger.exception("could not list tickets")
            return _err(f"the ticket list could not be read: {type(exc).__name__}")
        return _ok({"tickets": [sm.summarise_ticket(i) for i in items],
                    "count": len(items)})

    @strands_tool
    def get_ticket(ticket_id: str) -> str:
        """Read one of this user's tickets in full: status, every description with
        the user's mood at the time, and any hand-off to a human agent."""
        try:
            item, problem = _load(ticket_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("could not read ticket")
            return _err(f"the ticket could not be read: {type(exc).__name__}")
        if problem:
            return _err(problem)
        return _ok({"ticket": _ticket_view(item)})

    @strands_tool
    def add_ticket_note(ticket_id: str, note: str) -> str:
        """Add what the user just told you to one of their tickets.

        note is one or two sentences, in the user's language, under 1000
        characters. The user's mood is recorded from their own words this turn,
        and `escalation` says whether to offer a human agent: that advice also
        looks at the ticket's previous description, so a second unhappy message
        can suggest it where one alone would not. A closed ticket takes no notes.
        """
        try:
            item, problem = _load(ticket_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("could not read ticket")
            return _err(f"the ticket could not be read: {type(exc).__name__}")
        if problem:
            return _err(problem)
        mood = _mood()
        now = _now()
        said = sm.utterance_digest(utterance)
        if sm.already_noted(item, said, now):
            # This message already reached the ticket through another skill a
            # moment ago; a second note would read as a second complaint.
            return _ok({
                "updated": sm.summarise_ticket(item),
                "unchanged": True,
                "note": "this message of the user's is already on the ticket; "
                        "nothing was added",
                "sentiment": _public_sentiment(mood),
                "escalation": sm.escalation_advice(mood, item.get("notes"), utterance),
            })
        try:
            updated = sm.append_note(item, note, now, mood, said)
        except sm.SupportError as exc:
            return _err(str(exc))
        try:
            _replace(updated, item)
        except Exception as exc:  # noqa: BLE001
            if _is_conditional_failure(exc):
                return _err("the ticket changed while this note was being added "
                            "(a human agent may have picked it up); read it again "
                            "with get_ticket and tell the user its new status")
            logger.exception("could not store note")
            return _err(f"the note could not be saved: {type(exc).__name__}")
        return _ok({
            "updated": sm.summarise_ticket(updated),
            "sentiment": _public_sentiment(mood),
            "escalation": sm.escalation_advice(mood, updated["notes"], utterance),
        })

    @strands_tool
    def check_warranty(device_id: str) -> str:
        """Is this device still under warranty? From the brand's warranty terms and
        the purchase date the user registered.

        status is in_warranty (with remainingDays and coverageEnds), expired (with
        daysSinceExpiry) or needs_purchase_date — then ask the user when they bought
        it and call register_purchase. Never guess a date.
        """
        device, problem = _device(device_id)
        if problem:
            return _err(problem)
        months = sm.warranty_months_of(brand_row)
        if months is None:
            return _err("this account's brand publishes no warranty terms, so "
                        "coverage cannot be worked out here; offer a human agent")
        try:
            row = table.get_item(Key={"userId": user_id,
                                      "sk": sm.purchase_key(device["deviceId"])}
                                 ).get("Item") or {}
        except Exception as exc:  # noqa: BLE001
            logger.exception("could not read purchase")
            return _err(f"the purchase record could not be read: {type(exc).__name__}")
        bought = None
        if row.get("purchaseDate"):
            try:
                bought = _dt.date.fromisoformat(str(row["purchaseDate"]))
            except ValueError:
                logger.warning("stored purchase date is malformed; treating as absent")
        return _ok({"deviceId": device["deviceId"],
                    "device": device_catalog.label(device),
                    **sm.warranty_status(months, bought, _today())})

    @strands_tool
    def register_purchase(device_id: str, purchase_date: str) -> str:
        """Record when the user bought a device, so its warranty can be worked out.

        purchase_date is YYYY-MM-DD: convert the user's words yourself ("last March
        15th" -> a full date; ask if the year is unclear). It may not be after today
        or more than 10 years ago. A date already on record is NOT changed here —
        changing one is for a human agent — so this refuses and returns the date
        on record. Returns the warranty status straight away.
        """
        device, problem = _device(device_id)
        if problem:
            return _err(problem)
        today = _today()
        try:
            bought = sm.parse_purchase_date(purchase_date, today)
        except sm.SupportError as exc:
            return _err(str(exc))
        item = sm.build_purchase(user_id=user_id, brand=brand,
                                 device_id=device["deviceId"], purchase_date=bought,
                                 now=_now())
        try:
            from boto3.dynamodb.conditions import Attr

            # Conditional: a user who could re-register a later date could extend
            # their own warranty indefinitely.
            table.put_item(Item=item, ConditionExpression=Attr("sk").not_exists())
        except Exception as exc:  # noqa: BLE001
            if _is_conditional_failure(exc):
                try:
                    on_record = (table.get_item(
                        Key={"userId": user_id, "sk": item["sk"]}).get("Item")
                        or {}).get("purchaseDate")
                except Exception:  # noqa: BLE001 - the refusal stands either way
                    on_record = "unreadable"
                return _err(f"a purchase date is already on record for this device "
                            f"({on_record}); it is not changed here. If the user says "
                            "it is wrong, offer a human agent")
            logger.exception("could not store purchase")
            return _err(f"the purchase date could not be saved: {type(exc).__name__}")
        months = sm.warranty_months_of(brand_row)
        return _ok({
            "registered": {"deviceId": device["deviceId"],
                           "purchaseDate": bought.isoformat()},
            "warranty": (sm.warranty_status(months, bought, today) if months
                         else {"status": "no_terms",
                               "note": "this brand publishes no warranty terms"}),
        })

    @strands_tool
    def assess_sentiment() -> str:
        """How the user feels, from their OWN words this turn — not your summary.

        Returns the sentiment, its score, and `suggestEscalation` with the rules
        that fired (a strongly negative message in words of frustration, or an
        explicit request for a person). A calm fault report scores negative too and
        does NOT suggest a human: the product is broken, the user is not upset.
        Suggesting is not escalating: OFFER a human agent and let the user decide.
        """
        if not utterance:
            return _ok({"sentiment": sm.UNKNOWN, "suggestEscalation": False,
                        "rules": [],
                        "note": "the user's own words did not reach this request, "
                                "so there is nothing to assess"})
        mood = _mood()
        advice = sm.escalation_advice(mood, None, utterance)
        return _ok({**_public_sentiment(mood),
                    "language": sm.sentiment_language(utterance),
                    "suggestEscalation": advice["suggested"],
                    "rules": advice["rules"]})

    @strands_tool
    def escalate_to_human(ticket_id: str, reason: str) -> str:
        """Queue one of the user's tickets for a human agent of their brand.

        ONLY after the user has said yes to a human agent, or asked for one, in
        their own words. That is checked here against what the user actually wrote
        this turn, and refused otherwise — so ask first ("需要我为您转接人工客服吗？")
        and call this on the turn they agree. reason is one short sentence for the
        human agent (under 300 characters).

        This does NOT connect anyone. It marks the ticket as waiting; the user then
        sees a "connect to a human agent" button in the chat and starts the chat
        themselves. Say exactly that, never that an agent has joined.
        """
        if not utterance:
            return _err("the user's own words did not reach this request, so their "
                        "agreement cannot be confirmed and nothing was changed. Ask "
                        "the user to confirm again")
        if not sm.confirms_handoff(utterance):
            return _err("the user has not agreed to a human agent in their own words "
                        "this turn, so nothing was changed. Ask them plainly, e.g. "
                        "\"需要我为您转接人工客服吗？\" / \"Shall I put you through "
                        "to a human agent?\", and call this again once they say yes")
        try:
            item, problem = _load(ticket_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("could not read ticket")
            return _err(f"the ticket could not be read: {type(exc).__name__}")
        if problem:
            return _err(problem)
        if item.get("status") in (sm.STATUS_AWAITING_AGENT, sm.STATUS_WITH_AGENT):
            return _ok({"escalated": sm.summarise_ticket(item), "unchanged": True,
                        "note": "already queued for a human agent; the user starts "
                                "the chat from the button in the app"})
        mood = _mood()
        try:
            updated = sm.request_escalation(
                item, reason, _now(),
                sentiment=mood if mood.get("sentiment") == sm.NEGATIVE else None)
        except sm.SupportError as exc:
            return _err(str(exc))
        try:
            _replace(updated, item)
        except Exception as exc:  # noqa: BLE001
            if _is_conditional_failure(exc):
                return _err("the ticket changed while it was being queued; read it "
                            "again with get_ticket")
            logger.exception("could not queue ticket")
            return _err(f"the ticket could not be queued: {type(exc).__name__}")
        return _ok({
            "escalated": sm.summarise_ticket(updated),
            "note": "Queued for a human agent. Tell the user a 'connect to a human "
                    "agent' button will appear in the chat and they start the chat "
                    "there. Nobody has been connected yet.",
        })

    return [open_ticket, list_my_tickets, get_ticket, add_ticket_note,
            check_warranty, register_purchase, assess_sentiment, escalate_to_human]
