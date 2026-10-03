"""After-sales support: tickets, warranty, sentiment and escalation — pure rules.

The customer-service sub-agent writes tickets, the admin API starts the hand-off to
a human (`StartChatContact`) and lists tickets for the console, and the Connect
event Lambda closes a ticket when the agent's chat ends. Three deployment units,
one notion of what a ticket is and which status may follow which, so it lives here
rather than in whichever of them was written first.

What this module deliberately does NOT do:

  - It does not touch DynamoDB, Comprehend or the device catalog. Callers own the
    table handle and the clients; everything below takes values and returns values,
    so every rule is testable without a mock. It is also why the import list is the
    standard library and nothing else: a Lambda can carry a copy of this file
    without carrying the catalog with it.
  - It does not decide WHO may call what. Identity is the caller's: the sub-agent
    closes over the verified `sub`, the admin API reads verified claims. A ticket
    row is keyed on that `sub`, so "only your own tickets" is a key, not a filter.

Table `smarthome-support` (main CDK stack)
------------------------------------------

    userId (PK) = the Cognito sub        sk (SK)
      ticket#<ticketId>                   recordType "ticket"
      purchase#<deviceId>                 recordType "purchase"

    GSI brand-updatedAt  (brand, updatedAt)  the console lists a brand's tickets
    GSI contactId        (contactId)         a Connect event finds its ticket

Both indexes are SPARSE, and that is load-bearing:

  - A purchase row carries `registeredAt`, never `updatedAt`, so it can never
    appear in `brand-updatedAt` next to the tickets.
  - `brand` is omitted (not "") for a caller with no brand, because DynamoDB
    rejects an empty string as an index key — the write would fail, not the read.
  - `contactId` is absent until a hand-off actually starts.

Ticket statuses
---------------

    open -> in_progress -> awaiting_agent -> with_agent -> agent_closed
                                                        \\-> resolved

The sub-agent moves a ticket as far as `awaiting_agent` and no further. The step
to `with_agent` happens when the USER presses "connect" in the chatbot and the
admin API starts the Connect chat, so the participant token never passes through
a model; `agent_closed` happens when Connect reports the chat ended.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import re
from decimal import Decimal

# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------

DEFAULT_TABLE = "smarthome-support"
BRAND_INDEX = "brand-updatedAt"
CONTACT_INDEX = "contactId"

TICKET_PREFIX = "ticket#"
PURCHASE_PREFIX = "purchase#"
RECORD_TICKET = "ticket"
RECORD_PURCHASE = "purchase"


class SupportError(ValueError):
    """A request this module refuses. The message is written for the model.

    Returned to it as a tool result rather than raised through Strands, so it says
    what was wrong AND what would be accepted: a bare "invalid" gets the same call
    again, a message naming the vocabulary gets the next call right.
    """


# Time-ordered so a user's tickets sort by creation under one Query, readable
# aloud ("TK-20261002-153012-7F3A"), and four random hex digits so two tickets in
# the same second do not collide (the writer still conditions on the key being new,
# and retries with fresh entropy if it ever is not).
TICKET_ID_RE = re.compile(r"^TK-\d{8}-\d{6}-[0-9A-F]{4}$")


# Every writer stamps `createdAt` / `updatedAt` / escalation times in ONE format:
# `updatedAt` is the sort key of the brand-updatedAt index, which sorts as text, and
# "…:37.073584+00:00" next to "…:08Z" sorts by accident, not by time.
STAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def utc_stamp(moment: _dt.datetime | None = None) -> str:
    """`moment` (default now) as the support table's timestamp, UTC, to the second."""
    moment = moment or _dt.datetime.now(_dt.timezone.utc)
    if moment.tzinfo:
        moment = moment.astimezone(_dt.timezone.utc)
    return moment.strftime(STAMP_FORMAT)


def new_ticket_id(now: _dt.datetime, entropy: str) -> str:
    """`TK-<YYYYMMDD>-<HHMMSS>-<4 hex>` for `now` (UTC) and four hex digits.

    `entropy` is passed in rather than drawn here, so the function stays pure and
    the id a test expects is the id it gets.
    """
    suffix = (entropy or "").upper()
    if not re.fullmatch(r"[0-9A-F]{4}", suffix):
        raise ValueError(f"entropy must be four hex digits, got {entropy!r}")
    stamp = now.astimezone(_dt.timezone.utc) if now.tzinfo else now
    return f"TK-{stamp:%Y%m%d}-{stamp:%H%M%S}-{suffix}"


def normalise_ticket_id(raw) -> str:
    """A ticket id from the model, upper-cased and checked, or SupportError.

    Checked before it becomes part of a key. It could not reach another user's row
    either way (the partition key is the verified sub), but a malformed id should
    be answered with the shape that would work, not with "not found".
    """
    candidate = str(raw or "").strip().upper()
    if not TICKET_ID_RE.match(candidate):
        raise SupportError(
            f"{raw!r} is not a ticket id. Ticket ids look like "
            "TK-20261002-153012-7F3A; call list_my_tickets to see this user's ids")
    return candidate


def ticket_key(ticket_id: str) -> str:
    return TICKET_PREFIX + ticket_id


def purchase_key(device_id: str) -> str:
    return PURCHASE_PREFIX + device_id


def ticket_id_from_key(sort_key: str) -> str:
    return sort_key[len(TICKET_PREFIX):] if sort_key.startswith(TICKET_PREFIX) else ""


# ---------------------------------------------------------------------------
# Vocabulary and limits
# ---------------------------------------------------------------------------

CATEGORY_FAULT = "fault"
CATEGORY_COMPLAINT = "complaint"
CATEGORY_CONSULTATION = "consultation"
CATEGORY_RETURN = "return"
CATEGORIES = (CATEGORY_FAULT, CATEGORY_COMPLAINT, CATEGORY_CONSULTATION,
              CATEGORY_RETURN)

STATUS_OPEN = "open"
STATUS_IN_PROGRESS = "in_progress"
STATUS_AWAITING_AGENT = "awaiting_agent"
STATUS_WITH_AGENT = "with_agent"
STATUS_AGENT_CLOSED = "agent_closed"
STATUS_RESOLVED = "resolved"
STATUSES = (STATUS_OPEN, STATUS_IN_PROGRESS, STATUS_AWAITING_AGENT,
            STATUS_WITH_AGENT, STATUS_AGENT_CLOSED, STATUS_RESOLVED)

# Which status may follow which. Anything not listed is refused, including staying
# put: a "transition" to the current status is a caller that lost track of the
# ticket, and saying so beats a silent no-op that rewrites updatedAt.
#
#   - Escalation may start from `open`: a user who is furious in the message that
#     opens the ticket should not have to add a note first.
#   - `awaiting_agent -> in_progress` is the user changing their mind before
#     pressing "connect"; nothing in the sub-agent does it today.
#   - `awaiting_agent -> agent_closed` is a chat that ended before the hand-off
#     route recorded `with_agent`: a contact flow that fails at once (no queue)
#     disconnects within a second, and the Connect event Lambda closes the ticket
#     from either hand-off state for exactly that reason.
#   - The two closed statuses are terminal. A user with more to say about a closed
#     ticket gets a new one, so an agent's closed case is never silently reopened.
TRANSITIONS: dict[str, frozenset[str]] = {
    STATUS_OPEN: frozenset({STATUS_IN_PROGRESS, STATUS_AWAITING_AGENT,
                            STATUS_RESOLVED}),
    STATUS_IN_PROGRESS: frozenset({STATUS_AWAITING_AGENT, STATUS_RESOLVED}),
    STATUS_AWAITING_AGENT: frozenset({STATUS_WITH_AGENT, STATUS_IN_PROGRESS,
                                      STATUS_AGENT_CLOSED, STATUS_RESOLVED}),
    STATUS_WITH_AGENT: frozenset({STATUS_AGENT_CLOSED, STATUS_RESOLVED}),
    STATUS_AGENT_CLOSED: frozenset(),
    STATUS_RESOLVED: frozenset(),
}
CLOSED_STATUSES = frozenset({STATUS_AGENT_CLOSED, STATUS_RESOLVED})
ACTIVE_STATUSES = frozenset(STATUSES) - CLOSED_STATUSES

# Bounds on what the model may write. Refused rather than truncated: a cut-off
# summary is a worse record than a second, shorter call, and a refusal tells the
# model exactly how much room it has. Characters, not bytes — the limit is about
# what a human agent will read, and a DynamoDB item (400 KB) holds MAX_NOTES of the
# longest notes several times over even in 3-byte CJK.
SUMMARY_MAX_CHARS = 500
NOTE_MAX_CHARS = 1000
REASON_MAX_CHARS = 300
# A ticket with this many notes is a conversation, not a ticket, and a model stuck
# in a loop must not be able to grow one row without bound.
MAX_NOTES = 50


def can_transition(current: str, target: str) -> bool:
    return target in TRANSITIONS.get(current, frozenset())


def check_transition(current: str, target: str) -> None:
    """Raise SupportError unless `current -> target` is allowed."""
    if target not in STATUSES:
        raise SupportError(f"unknown status {target!r}; statuses are {list(STATUSES)}")
    if not can_transition(current, target):
        allowed = sorted(TRANSITIONS.get(current, frozenset()))
        raise SupportError(
            f"a ticket that is {current!r} cannot become {target!r}"
            + (f" (it can become: {', '.join(allowed)})" if allowed
               else " — it is closed; open a new ticket instead"))


def _bounded_text(value, field: str, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        raise SupportError(f"{field} is empty; write one or two sentences in the "
                           "user's own terms")
    if len(text) > limit:
        raise SupportError(f"{field} is {len(text)} characters; keep it under "
                           f"{limit}")
    return text


def check_category(category) -> str:
    value = str(category or "").strip().lower()
    if value not in CATEGORIES:
        raise SupportError(f"category {category!r} is not one of "
                           f"{', '.join(CATEGORIES)}")
    return value


# ---------------------------------------------------------------------------
# Sentiment (Amazon Comprehend DetectSentiment)
# ---------------------------------------------------------------------------

UNKNOWN = "unknown"
NEGATIVE = "NEGATIVE"
# Measured against the live API (us-west-2, 2026-10-02): 5000 bytes of UTF-8 is
# accepted and 5001 raises TextSizeLimitExceededException. Bytes, not characters,
# so 2000 CJK characters (6000 bytes) has to be cut.
COMPREHEND_MAX_BYTES = 5000

# Han ideographs, the extension block most often seen, and the compatibility
# block. One is enough: Comprehend's `zh` model reads mixed text ("my fan 坏了"
# measured NEGATIVE 0.999), while `en` on Chinese text returns nonsense — so the
# rule errs towards `zh`. DetectDominantLanguage would be a second paid call per
# turn to answer a question this answers for free for the two brands we serve.
_HAN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def sentiment_language(text: str) -> str:
    """`zh` if the text contains any Han character, else `en`."""
    return "zh" if _HAN_RE.search(text or "") else "en"


def comprehend_text(text: str) -> str:
    """`text` cut to Comprehend's byte limit on a character boundary, or ""."""
    clean = (text or "").strip()
    raw = clean.encode("utf-8")
    if len(raw) <= COMPREHEND_MAX_BYTES:
        return clean
    # `ignore` drops the partial character the byte cut may have left at the end.
    return raw[:COMPREHEND_MAX_BYTES].decode("utf-8", "ignore").strip()


def unknown_sentiment() -> dict:
    """The answer when there is nothing to assess, or the assessment failed.

    A ticket is never refused for want of a sentiment: the user's problem is real
    whether or not Comprehend answered. `unknown` counts as not-negative for every
    escalation rule, so an outage never escalates anyone either.
    """
    return {"sentiment": UNKNOWN, "score": None, "negative": None}


def _decimal(value) -> Decimal | None:
    """A Comprehend float as a DynamoDB-storable Decimal, 4 places."""
    try:
        return Decimal(str(round(float(value), 4)))
    except (TypeError, ValueError):
        return None


def sentiment_from_comprehend(response: dict) -> dict:
    """`{"sentiment", "score", "negative"}` out of a DetectSentiment response.

    `score` is the confidence of the winning label (what a person reads: "NEGATIVE
    0.9998"); `negative` is the NEGATIVE score whatever won, which is what the
    threshold rule compares. Anything malformed is `unknown` rather than a guess.
    """
    label = str((response or {}).get("Sentiment") or "").upper()
    scores = (response or {}).get("SentimentScore") or {}
    if label not in ("POSITIVE", "NEGATIVE", "NEUTRAL", "MIXED"):
        return unknown_sentiment()
    return {"sentiment": label,
            "score": _decimal(scores.get(label.capitalize())),
            "negative": _decimal(scores.get("Negative"))}


# ---------------------------------------------------------------------------
# What the user said: an explicit request for a person, or a yes
# ---------------------------------------------------------------------------

# Rule-matched, not model-judged, because both answers gate an action the model
# must not be able to talk itself into. Each pattern names a PERSON: "人工" alone
# is not one, since "人工智能" is the most common place it appears, and nor is a
# bare "representative", which a complaint about one mentions too.
_HUMAN_ZH = re.compile(
    r"(转|接|找|要|换|叫)(个|一个|一下)?(人工|真人|活人|客服)"
    r"|人工(客服|服务|坐席|座席|接待|处理)"
    r"|真人(客服|服务)")
_HUMAN_EN = re.compile(
    r"\b(human|live|real)[\s-]+(agent|person|representative|support|operator)s?\b"
    r"|\b(talk|speak|chat)(ing)?\s+(to|with)\s+(a\s+|an\s+|some\s+)?"
    r"(customer\s+service\s+)?"
    r"(human|person|people|someone|somebody|representative|real\s+person|agent)\b"
    r"|\b(want|need|get|give\s+me)\s+(a\s+|an\s+)?(human|real\s+person|representative)\b",
    re.I)

# A negation shortly BEFORE the match ("不用转人工", "no need to talk to a human")
# is the user declining, which must not read as asking. The window is short on
# purpose: "No, I want to speak to a human" refuses something else and asks for this.
_NEG_BEFORE_ZH = re.compile(r"(不|别|甭|无需|没必要|不必)[^，,。.!！?？]{0,3}$")
_NEG_BEFORE_EN = re.compile(
    r"\b(no|not|don'?t|never|without)\b(\W+\w+){0,2}\W*$", re.I)
# "能不能找个真人" asks; the 不 in an A-not-A question is not a negation.
_A_NOT_A_ZH = re.compile(r"(.)不\1")


def _matches_without_negation(pattern, negation, text: str) -> bool:
    for match in pattern.finditer(text):
        before = _A_NOT_A_ZH.sub("", text[:match.start()])
        if not negation.search(before):
            return True
    return False


def asks_for_human(utterance: str) -> bool:
    """Did the user, in their own words, ask for a person? zh and en.

    Escalation rule 3. Also consent on its own: someone who asks for a human has
    agreed to be put through to one.
    """
    text = (utterance or "").strip()
    if not text:
        return False
    return (_matches_without_negation(_HUMAN_ZH, _NEG_BEFORE_ZH, text)
            or _matches_without_negation(_HUMAN_EN, _NEG_BEFORE_EN, text))


# A yes, at the START of a SHORT reply, followed by the end, punctuation, or a word
# that continues a yes. The follow-set is what keeps "好烦" (so annoying) and
# "对不起" (sorry) from reading as agreement, and the length cap is what keeps a
# fresh complaint that happens to open with "好，" from reading as one.
_YES_ZH = re.compile(
    r"^(好的|好吧|好呀|好啊|好|行吧|行|可以的?|是的|是|对的|对|嗯+|同意|确认|确定|"
    r"没问题|麻烦(你|您)?了?|拜托了?|请|转吧|帮我转|那就转)"
    r"(?=$|[\s，,。.!！~～、]|转|吧|啊|呀|麻烦|谢谢|请)")
_YES_EN = re.compile(
    r"^(yes|yeah|yep|yup|sure|ok|okay|alright|all\s+right|please\s+do|go\s+ahead|"
    r"do\s+it|fine|confirm(ed)?|that'?s\s+fine|sounds\s+good)\b", re.I)
YES_MAX_CHARS_ZH = 16
YES_MAX_WORDS_EN = 8
# Anywhere in the reply, these turn a yes into a no: "好的，不用了", "yes, but not now".
_VETO_ZH = re.compile(r"不|别转|算了|再说")
_VETO_EN = re.compile(
    r"\b(no(?!\s+(problem|worries))|not|don'?t|nope|never|cancel|wait|later)\b", re.I)


def is_affirmative(utterance: str) -> bool:
    """Is this reply a plain yes? Conservative: anything hedged or long is not."""
    text = (utterance or "").strip()
    if not text:
        return False
    if _VETO_ZH.search(text) or _VETO_EN.search(text):
        return False
    if _YES_ZH.match(text):
        return len(text) <= YES_MAX_CHARS_ZH
    if _YES_EN.match(text):
        return len(text.split()) <= YES_MAX_WORDS_EN
    return False


def confirms_handoff(utterance: str) -> bool:
    """May the agent put this user through to a human, on what they said THIS turn?

    The spec's rule is that the user decides, never the agent. This is how that is
    enforced rather than requested: the words come from the A2A metadata the
    orchestrator copied from the user's own message, not from anything the model
    wrote, so a model cannot supply the consent it needs.
    """
    return asks_for_human(utterance) or is_affirmative(utterance)


# ---------------------------------------------------------------------------
# Escalation advice
# ---------------------------------------------------------------------------

NEGATIVE_THRESHOLD = Decimal("0.75")

# Comprehend scores what a message is ABOUT, not how its writer feels. Measured
# 2026-10-03 (scripts/measure-sentiment.py): 10 of 12 calm fault reports ("风扇有点
# 异响，麻烦帮我看看", "The bedroom light won't turn on") scored NEGATIVE >= 0.75,
# most of them 0.95-1.00, exactly like the furious ones. In after-sales, a fault is
# the subject of almost every message, so a threshold alone offered a human on
# nearly every ticket and could not be tuned out of it: calm and angry overlap at
# 1.00. What separates them is the WORDS of frustration, so the strong rule needs
# both: Comprehend's polarity and at least one of these cues in the user's text.
_FRUSTRATION_ZH = re.compile(
    r"受够|气死|烦死|太差|太烂|垃圾|失望|投诉|坑人|骗人|离谱|无语|崩溃|忍无可忍|再也不"
    r"|根本(没|不)|没人(管|理|回)|都没人"
    r"|第[二三四五六七八九十两\d]+次|又(坏|不|出|是这样)"
    r"|[!！]{2,}|[?？][!！]|[!！][?？]")
_FRUSTRATION_EN = re.compile(
    r"\b(fed[\s-]up|unacceptable|ridiculous|terrible|awful|worst|useless|garbage"
    r"|rubbish|furious|angry|disgusted|disappointed|sick\s+of|tired\s+of"
    r"|never\s+again|again|nobody|no\s+one\s+(has\s+)?(called|replied|answered|helped)"
    r"|(second|third|fourth|fifth|\d+(st|nd|rd|th))\s+time)\b"
    r"|!{2,}|\?!|!\?", re.I)


def frustration_cues(utterance: str) -> list[str]:
    """The words in `utterance` that say its writer is frustrated, zh and en.

    Rule-matched like `asks_for_human`, and for the same reason: it gates an offer
    the model must not be able to argue itself into. Deliberately narrow. A
    persisting fault ("还是不行") is not a cue: that is what `repeated_negative`
    is for, and counting it here would fire the strong rule on a calm follow-up.
    """
    text = (utterance or "").strip()
    found = [m.group(0) for m in _FRUSTRATION_ZH.finditer(text)]
    found += [m.group(0) for m in _FRUSTRATION_EN.finditer(text)]
    return list(dict.fromkeys(found))


RULE_STRONG_NEGATIVE = "strong_negative"
RULE_REPEATED_NEGATIVE = "repeated_negative"
RULE_ASKED_FOR_HUMAN = "asked_for_human"


def _is_strong_negative(sentiment: dict | None) -> bool:
    negative = (sentiment or {}).get("negative")
    return negative is not None and Decimal(str(negative)) >= NEGATIVE_THRESHOLD


def escalation_advice(current: dict | None, notes: list | None,
                      utterance: str) -> dict:
    """Whether to OFFER the user a human, and which rules say so.

    Any one of three is enough:

      1. `strong_negative`   this turn's NEGATIVE score is >= 0.75 AND the user's
                             words carry a frustration cue (`frustration_cues`):
                             Comprehend alone rates a calm fault report as
                             negative as a furious one;
      2. `repeated_negative` the user's last two FOLLOW-UP descriptions are both
                             NEGATIVE: the problem is still there after two tries.
                             The note that opened the ticket is not counted, so a
                             calm report plus one calm follow-up is not "repeated";
                             the caller appends this turn's note first, so "the
                             last two" includes it;
      3. `asked_for_human`   the user asked for a person in so many words.

    Advice, never an action: escalating needs the user's yes (`confirms_handoff`).
    """
    rules: list[str] = []
    cues = frustration_cues(utterance)
    if _is_strong_negative(current) and cues:
        rules.append(RULE_STRONG_NEGATIVE)
    follow_ups: list = []
    for n in list(notes or [])[1:]:
        said = (n or {}).get("said")
        if said and follow_ups and (follow_ups[-1] or {}).get("said") == said:
            continue  # the same message reached two skills: one description
        follow_ups.append(n)
    recent = follow_ups[-2:]
    if len(recent) == 2 and all(
            (n or {}).get("sentiment") == NEGATIVE for n in recent):
        rules.append(RULE_REPEATED_NEGATIVE)
    if asks_for_human(utterance):
        rules.append(RULE_ASKED_FOR_HUMAN)
    return {"suggested": bool(rules), "rules": rules, "cues": cues}


# ---------------------------------------------------------------------------
# Tickets
# ---------------------------------------------------------------------------

# One user message is one description, however many skills it reaches. The
# orchestrator may delegate one message to two of this agent's skills at once
# (measured 2026-10-03: support_ticket and human_handoff, 6 s apart), and each call
# would otherwise add its own note — so one angry message read as "two unhappy
# descriptions in a row". A note therefore carries a short ONE-WAY digest of the
# user's words (`said`), and a second note with the same digest inside this window
# is the same message, not a new one. The window keeps a user who repeats the very
# same words much later ("还是不行") counted twice, as they should be.
DUPLICATE_NOTE_WINDOW_SECONDS = 120


def utterance_digest(utterance: str) -> str:
    """A 16-hex-character key for the user's message, or "" when there is none.

    One-way on purpose: the note already holds the agent's summary, and the raw
    words do not need a second copy on the ticket.
    """
    text = (utterance or "").strip()
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16] if text else ""


def _parse_stamp(value) -> _dt.datetime | None:
    try:
        return _dt.datetime.strptime(str(value), STAMP_FORMAT).replace(
            tzinfo=_dt.timezone.utc)
    except (TypeError, ValueError):
        return None


def already_noted(ticket: dict, said: str, now: str) -> bool:
    """Is the user's message `said` already the ticket's latest description?"""
    notes = list(ticket.get("notes") or [])
    if not said or not notes or (notes[-1] or {}).get("said") != said:
        return False
    then, at = _parse_stamp(notes[-1].get("at")), _parse_stamp(now)
    if then is None or at is None:
        return True  # same words, unknown timing: one note is the safe reading
    return (at - then).total_seconds() <= DUPLICATE_NOTE_WINDOW_SECONDS


def note_entry(text: str, now: str, sentiment: dict | None, said: str = "") -> dict:
    """One description in a ticket's history: what was said, when, and its mood.

    `sentiment` is of the USER's words this turn, not of `text`, which the agent
    wrote. The two usually agree; when they do not, the user's words are the ones
    a human agent needs to see the temperature of. `said` is `utterance_digest` of
    those words, omitted when there were none.
    """
    mood = sentiment or unknown_sentiment()
    entry = {"at": now, "text": _bounded_text(text, "note", NOTE_MAX_CHARS),
             "sentiment": mood.get("sentiment") or UNKNOWN,
             "score": mood.get("score")}
    if said:
        entry["said"] = said
    return entry


def build_ticket(*, user_id: str, brand: str, ticket_id: str, device_id: str,
                 category: str, summary: str, now: str,
                 sentiment: dict | None = None, said: str = "") -> dict:
    """A new ticket row. The opening description is also its first note.

    Recorded as a note so the description history the human agent reads — and the
    "last two descriptions" escalation rule — starts with the message that opened
    the ticket rather than with the first follow-up.
    """
    if not user_id:
        raise SupportError("no verified user; a ticket must belong to someone")
    text = _bounded_text(summary, "summary", SUMMARY_MAX_CHARS)
    opening = note_entry(text, now, sentiment, said)
    item = {
        "userId": user_id, "sk": ticket_key(ticket_id), "recordType": RECORD_TICKET,
        "ticketId": ticket_id, "status": STATUS_OPEN,
        "category": check_category(category), "deviceId": device_id,
        "summary": text, "notes": [opening], "createdAt": now, "updatedAt": now,
    }
    if brand:
        # Omitted rather than "" for a caller with no brand: an empty string as an
        # index key is a ValidationException on the write.
        item["brand"] = brand
    return item


def append_note(ticket: dict, text: str, now: str,
                sentiment: dict | None = None, said: str = "") -> dict:
    """The ticket with one more description. An `open` ticket becomes `in_progress`.

    Refused on a closed ticket: a closed case reopened by a follow-up is a case its
    human agent believes is finished.
    """
    status = ticket.get("status", STATUS_OPEN)
    if status in CLOSED_STATUSES:
        raise SupportError(
            f"ticket {ticket.get('ticketId')} is {status} and takes no more notes; "
            "open a new ticket for a new problem")
    notes = list(ticket.get("notes") or [])
    if len(notes) >= MAX_NOTES:
        raise SupportError(
            f"ticket {ticket.get('ticketId')} already has {MAX_NOTES} notes; offer "
            "the user a human agent rather than adding more")
    updated = dict(ticket)
    updated["notes"] = notes + [note_entry(text, now, sentiment, said)]
    if status == STATUS_OPEN:
        updated["status"] = STATUS_IN_PROGRESS
    updated["updatedAt"] = now
    return updated


def latest_known_sentiment(ticket: dict) -> dict:
    """The most recent note whose sentiment is known, as a sentiment dict."""
    for note in reversed(list(ticket.get("notes") or [])):
        if (note or {}).get("sentiment") not in (None, "", UNKNOWN):
            return {"sentiment": note["sentiment"], "score": note.get("score")}
    return {"sentiment": UNKNOWN, "score": None}


def request_escalation(ticket: dict, reason: str, now: str,
                       sentiment: dict | None = None) -> dict:
    """The ticket moved to `awaiting_agent`, with why and how the user felt.

    `sentiment` defaults to the latest known one on the ticket: the turn that says
    "yes, put me through" is usually neutral, and the human agent needs the mood
    that made the offer, not the mood of the yes.
    """
    check_transition(ticket.get("status", STATUS_OPEN), STATUS_AWAITING_AGENT)
    mood = sentiment if sentiment and sentiment.get("sentiment") not in (
        None, UNKNOWN) else latest_known_sentiment(ticket)
    updated = dict(ticket)
    updated["status"] = STATUS_AWAITING_AGENT
    updated["escalation"] = {
        "reason": _bounded_text(reason, "reason", REASON_MAX_CHARS),
        "requestedAt": now,
        "sentiment": mood.get("sentiment") or UNKNOWN,
        "score": mood.get("score"),
    }
    updated["updatedAt"] = now
    return updated


def start_handoff(ticket: dict, contact_id: str, now: str) -> dict:
    """`awaiting_agent -> with_agent` once Connect has a chat contact for it.

    For the admin API's hand-off route. Sets the top-level `contactId` the
    `contactId` index is keyed on (an index cannot key on a nested field) and the
    same id inside `escalation`, which is what the console shows.
    """
    if not contact_id:
        raise SupportError("a hand-off needs the Connect contact id")
    check_transition(ticket.get("status", STATUS_OPEN), STATUS_WITH_AGENT)
    updated = dict(ticket)
    updated["status"] = STATUS_WITH_AGENT
    updated["contactId"] = contact_id
    updated["escalation"] = {**(ticket.get("escalation") or {}),
                             "contactId": contact_id, "connectedAt": now}
    updated["updatedAt"] = now
    return updated


def close_by_agent(ticket: dict, now: str) -> dict:
    """`-> agent_closed` when Connect reports the chat ended (see TRANSITIONS)."""
    check_transition(ticket.get("status", STATUS_OPEN), STATUS_AGENT_CLOSED)
    updated = dict(ticket)
    updated["status"] = STATUS_AGENT_CLOSED
    updated["escalation"] = {**(ticket.get("escalation") or {}), "endedAt": now}
    updated["updatedAt"] = now
    return updated


def active_duplicate(tickets: list, device_id: str, category: str) -> dict | None:
    """An active ticket for the same device and category, if the user has one.

    Refusing the duplicate (and pointing at the existing ticket) is what a support
    desk does, and it is also what stops a model that retried after a timeout from
    leaving the user with two tickets for one broken fan.
    """
    for ticket in tickets or []:
        if (ticket.get("deviceId") == device_id
                and ticket.get("category") == category
                and ticket.get("status") in ACTIVE_STATUSES):
            return ticket
    return None


def summarise_ticket(item: dict) -> dict:
    """A ticket as a list entry: enough to pick one, without the whole history."""
    notes = list(item.get("notes") or [])
    out = {
        "ticketId": item.get("ticketId") or ticket_id_from_key(item.get("sk", "")),
        "status": item.get("status"), "category": item.get("category"),
        "deviceId": item.get("deviceId"), "summary": item.get("summary"),
        "createdAt": item.get("createdAt"), "updatedAt": item.get("updatedAt"),
        "noteCount": len(notes),
        "lastSentiment": (notes[-1] or {}).get("sentiment") if notes else UNKNOWN,
    }
    if item.get("escalation"):
        out["escalation"] = {k: item["escalation"].get(k)
                             for k in ("reason", "requestedAt", "connectedAt",
                                       "endedAt") if item["escalation"].get(k)}
    return out


# ---------------------------------------------------------------------------
# Warranty
# ---------------------------------------------------------------------------

WARRANTY_IN = "in_warranty"
WARRANTY_EXPIRED = "expired"
WARRANTY_NEEDS_DATE = "needs_purchase_date"
MAX_WARRANTY_MONTHS = 120
MAX_PURCHASE_AGE_YEARS = 10

# Both brands serve customers in mainland China, which keeps one offset all year
# (no DST), so "today" is today there. In UTC it would still be yesterday until
# 08:00, and a purchase made this morning would be refused as "in the future" — a
# wrong answer the user has no way to fix. A fixed offset rather than a zone name
# because a CodeZip runtime is not guaranteed to ship the tz database.
SERVICE_UTC_OFFSET = _dt.timedelta(hours=8)


def service_today(now_utc: _dt.datetime) -> _dt.date:
    """The calendar date the service runs on, for a UTC instant."""
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=_dt.timezone.utc)
    return now_utc.astimezone(_dt.timezone(SERVICE_UTC_OFFSET)).date()


def warranty_months_of(brand_row: dict | None) -> int | None:
    """The brand's `warrantyMonths`, or None when it publishes none.

    DynamoDB hands numbers back as Decimal; a fractional, negative or absurd value
    is treated as absent rather than rounded into a promise nobody made.
    """
    raw = (brand_row or {}).get("warrantyMonths")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = Decimal(str(raw))
    except Exception:  # noqa: BLE001 - any unparseable value is "absent"
        return None
    if value != value.to_integral_value() or not 0 < value <= MAX_WARRANTY_MONTHS:
        return None
    return int(value)


def add_months(start: _dt.date, months: int) -> _dt.date:
    """`start` plus whole calendar months, landing on the month's last day if the
    day does not exist there (Aug 31 + 6 months = Feb 28/29)."""
    index = start.month - 1 + months
    year, month = start.year + index // 12, index % 12 + 1
    next_month = _dt.date(year + (month == 12), month % 12 + 1, 1)
    last_day = (next_month - _dt.timedelta(days=1)).day
    return _dt.date(year, month, min(start.day, last_day))


def parse_purchase_date(raw, today: _dt.date) -> _dt.date:
    """An ISO purchase date the user gave, or SupportError.

    Not after today (nobody has bought something tomorrow) and not more than ten
    years ago (no warranty here runs that long, and a date that old is almost
    always a typo in the year).
    """
    text = str(raw or "").strip()
    try:
        value = _dt.date.fromisoformat(text)
    except ValueError:
        raise SupportError(
            f"{raw!r} is not a date; pass it as YYYY-MM-DD, e.g. 2026-03-15. "
            "Convert the user's words yourself") from None
    if len(text) != 10:
        raise SupportError(f"{raw!r}: pass the date as YYYY-MM-DD")
    if value > today:
        raise SupportError(f"{text} is after today ({today.isoformat()}); a purchase "
                           "date cannot be in the future")
    earliest = add_months(today, -12 * MAX_PURCHASE_AGE_YEARS)
    if value < earliest:
        raise SupportError(f"{text} is more than {MAX_PURCHASE_AGE_YEARS} years ago "
                           f"(earliest accepted: {earliest.isoformat()}); check the "
                           "year with the user")
    return value


def warranty_status(warranty_months: int, purchase_date: _dt.date | None,
                    today: _dt.date) -> dict:
    """In warranty, expired, or we need the purchase date first.

    Counted the way the PRC Civil Code counts a period in months (arts. 201-202):
    the purchase day itself is not counted, and the period ends at the end of the
    same-numbered day of the final month, or of that month's last day if it has no
    such day. So 24 months from 2024-10-02 covers through 2026-10-02 inclusive.
    `remainingDays` is 0 on that last day, which is still in warranty.
    """
    if purchase_date is None:
        return {"status": WARRANTY_NEEDS_DATE, "warrantyMonths": warranty_months}
    ends = add_months(purchase_date, warranty_months)
    out = {"warrantyMonths": warranty_months,
           "purchaseDate": purchase_date.isoformat(),
           "coverageEnds": ends.isoformat()}
    if today <= ends:
        return {"status": WARRANTY_IN, **out, "remainingDays": (ends - today).days}
    return {"status": WARRANTY_EXPIRED, **out, "daysSinceExpiry": (today - ends).days}


def build_purchase(*, user_id: str, brand: str, device_id: str,
                   purchase_date: _dt.date, now: str) -> dict:
    """The purchase row. `registeredAt`, never `updatedAt` — see the module notes:
    that one attribute is what keeps purchases out of the brand ticket index."""
    item = {"userId": user_id, "sk": purchase_key(device_id),
            "recordType": RECORD_PURCHASE, "deviceId": device_id,
            "purchaseDate": purchase_date.isoformat(), "registeredAt": now}
    if brand:
        item["brand"] = brand
    return item
