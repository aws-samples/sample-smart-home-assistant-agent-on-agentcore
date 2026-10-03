"""Tests for the after-sales rules: ids, statuses, warranty, sentiment, escalation.

Every rule here gates something a user feels: whether their repair is free, whether
a person is called in, whether a ticket a human agent closed comes back to life. And
every failure is silent — a wrong warranty answer reads as a confident answer, an
escalation that never fires reads as a calm user. So each rule is pinned by name.
"""
import datetime as dt
import os
import sys
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import support_model as sm  # noqa: E402

NOW = "2026-10-02T07:30:00Z"
TODAY = dt.date(2026, 10, 2)


def _neg(score="0.9"):
    return {"sentiment": "NEGATIVE", "score": Decimal(score), "negative": Decimal(score)}


def _ticket(status=sm.STATUS_OPEN, notes=None):
    item = sm.build_ticket(user_id="sub-a", brand="aws-b",
                           ticket_id="TK-20261002-073000-AB12", device_id="living-fan-1",
                           category="fault", summary="the fan rattles", now=NOW)
    if notes is not None:
        item["notes"] = notes
    item["status"] = status
    return item


# ---------------------------------------------------------------------------
# Ticket ids and keys
# ---------------------------------------------------------------------------

def test_a_ticket_id_is_time_ordered_and_readable_aloud():
    tid = sm.new_ticket_id(dt.datetime(2026, 10, 2, 15, 30, 12,
                                       tzinfo=dt.timezone.utc), "7f3a")
    assert tid == "TK-20261002-153012-7F3A"
    later = sm.new_ticket_id(dt.datetime(2026, 10, 2, 15, 30, 13,
                                         tzinfo=dt.timezone.utc), "0000")
    assert sm.ticket_key(tid) < sm.ticket_key(later), "newest-first Query relies on it"


def test_a_ticket_id_is_stamped_in_utc_whatever_the_clock_says():
    shanghai = dt.timezone(dt.timedelta(hours=8))
    tid = sm.new_ticket_id(dt.datetime(2026, 10, 2, 23, 30, 0, tzinfo=shanghai), "abcd")
    assert tid == "TK-20261002-153000-ABCD"


def test_ticket_id_entropy_must_be_four_hex_digits():
    with pytest.raises(ValueError):
        sm.new_ticket_id(dt.datetime(2026, 10, 2), "xyz!")


def test_a_model_supplied_ticket_id_is_normalised_or_refused_with_the_shape():
    assert sm.normalise_ticket_id(" tk-20261002-153012-7f3a ") == "TK-20261002-153012-7F3A"
    for bad in ("", "12345", "TK-2026-1", "../../other", None):
        with pytest.raises(sm.SupportError, match="TK-20261002-153012-7F3A"):
            sm.normalise_ticket_id(bad)


def test_keys_round_trip():
    assert sm.ticket_key("TK-1") == "ticket#TK-1"
    assert sm.ticket_id_from_key("ticket#TK-1") == "TK-1"
    assert sm.ticket_id_from_key("purchase#living-fan-1") == ""
    assert sm.purchase_key("living-fan-1") == "purchase#living-fan-1"


# ---------------------------------------------------------------------------
# Status transitions
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("current,target", [
    ("open", "in_progress"), ("open", "awaiting_agent"), ("in_progress", "awaiting_agent"),
    ("awaiting_agent", "with_agent"), ("with_agent", "agent_closed"),
    ("with_agent", "resolved"), ("awaiting_agent", "in_progress"),
    ("awaiting_agent", "agent_closed"),
])
def test_the_documented_path_is_allowed(current, target):
    assert sm.can_transition(current, target)
    sm.check_transition(current, target)


@pytest.mark.parametrize("current,target", [
    ("open", "with_agent"),            # skipping the user's own "connect"
    ("in_progress", "agent_closed"),   # no chat ever existed
    ("agent_closed", "open"), ("resolved", "in_progress"),  # terminal
    ("open", "open"),                  # a no-op is a caller that lost track
])
def test_anything_else_is_refused(current, target):
    assert not sm.can_transition(current, target)
    with pytest.raises(sm.SupportError):
        sm.check_transition(current, target)


def test_a_closed_ticket_says_to_open_a_new_one():
    with pytest.raises(sm.SupportError, match="open a new ticket"):
        sm.check_transition("agent_closed", "in_progress")


def test_an_unknown_status_names_the_vocabulary():
    with pytest.raises(sm.SupportError, match="awaiting_agent"):
        sm.check_transition("open", "escalated")


def test_every_status_has_a_transition_entry():
    assert set(sm.TRANSITIONS) == set(sm.STATUSES)
    assert sm.CLOSED_STATUSES | sm.ACTIVE_STATUSES == set(sm.STATUSES)


# ---------------------------------------------------------------------------
# Building and changing tickets
# ---------------------------------------------------------------------------

def test_a_new_ticket_is_open_and_its_summary_is_its_first_note():
    item = sm.build_ticket(user_id="sub-a", brand="aws-b", ticket_id="TK-X",
                           device_id="living-fan-1", category="Fault",
                           summary="  the fan\n rattles ", now=NOW, sentiment=_neg())
    assert item["status"] == "open" and item["category"] == "fault"
    assert item["summary"] == "the fan rattles"
    assert item["notes"] == [{"at": NOW, "text": "the fan rattles",
                              "sentiment": "NEGATIVE", "score": Decimal("0.9")}]
    assert item["sk"] == "ticket#TK-X" and item["recordType"] == "ticket"
    assert item["createdAt"] == item["updatedAt"] == NOW


def test_a_caller_with_no_brand_gets_no_brand_attribute_rather_than_an_empty_one():
    """DynamoDB rejects "" as an index key, so the write itself would fail."""
    item = sm.build_ticket(user_id="sub-a", brand="", ticket_id="TK-X",
                           device_id="d", category="fault", summary="s", now=NOW)
    assert "brand" not in item
    assert "contactId" not in item, "absent until a hand-off starts"


def test_a_ticket_needs_an_owner():
    with pytest.raises(sm.SupportError):
        sm.build_ticket(user_id="", brand="aws-a", ticket_id="TK-X", device_id="d",
                        category="fault", summary="s", now=NOW)


def test_an_unknown_category_names_the_four():
    with pytest.raises(sm.SupportError, match="fault, complaint, consultation, return"):
        sm.check_category("refund")


def test_summary_and_note_limits_refuse_rather_than_truncate():
    with pytest.raises(sm.SupportError, match="under 500"):
        sm.build_ticket(user_id="u", brand="", ticket_id="T", device_id="d",
                        category="fault", summary="x" * 501, now=NOW)
    sm.build_ticket(user_id="u", brand="", ticket_id="T", device_id="d",
                    category="fault", summary="风" * 500, now=NOW)
    with pytest.raises(sm.SupportError, match="under 1000"):
        sm.append_note(_ticket(), "y" * 1001, NOW)
    with pytest.raises(sm.SupportError, match="empty"):
        sm.append_note(_ticket(), "   ", NOW)


def test_a_note_moves_an_open_ticket_to_in_progress_and_records_the_mood():
    later = "2026-10-02T08:00:00Z"
    updated = sm.append_note(_ticket(), "still rattling", later, _neg("0.8"))
    assert updated["status"] == "in_progress" and updated["updatedAt"] == later
    assert updated["notes"][-1] == {"at": later, "text": "still rattling",
                                    "sentiment": "NEGATIVE", "score": Decimal("0.8")}
    assert len(updated["notes"]) == 2


def test_a_note_without_a_sentiment_is_recorded_as_unknown():
    updated = sm.append_note(_ticket(), "more detail", NOW, None)
    assert updated["notes"][-1]["sentiment"] == "unknown"
    assert updated["notes"][-1]["score"] is None


def test_a_closed_ticket_takes_no_notes():
    for status in ("agent_closed", "resolved"):
        with pytest.raises(sm.SupportError, match="open a new ticket"):
            sm.append_note(_ticket(status=status), "hello?", NOW)


def test_a_waiting_ticket_still_takes_notes_and_keeps_its_status():
    updated = sm.append_note(_ticket(status="awaiting_agent"), "any news?", NOW)
    assert updated["status"] == "awaiting_agent"


def test_a_ticket_cannot_grow_without_bound():
    full = _ticket(notes=[{"sentiment": "NEUTRAL"}] * sm.MAX_NOTES)
    with pytest.raises(sm.SupportError, match="human agent"):
        sm.append_note(full, "one more", NOW)


def test_append_note_does_not_mutate_the_ticket_it_was_given():
    ticket = _ticket()
    sm.append_note(ticket, "x", NOW)
    assert len(ticket["notes"]) == 1 and ticket["status"] == "open"


def test_escalation_records_reason_time_and_the_mood_that_made_the_offer():
    """The "yes" is usually neutral; the human agent needs the mood behind it."""
    ticket = _ticket(status="in_progress", notes=[
        {"sentiment": "NEGATIVE", "score": Decimal("0.97")},
        {"sentiment": "unknown", "score": None}])
    later = "2026-10-02T09:00:00Z"
    updated = sm.request_escalation(ticket, "fan failed twice", later)
    assert updated["status"] == "awaiting_agent" and updated["updatedAt"] == later
    assert updated["escalation"] == {"reason": "fan failed twice", "requestedAt": later,
                                     "sentiment": "NEGATIVE", "score": Decimal("0.97")}


def test_escalation_prefers_this_turns_mood_when_it_is_known():
    updated = sm.request_escalation(_ticket(), "angry", NOW, sentiment=_neg("0.99"))
    assert updated["escalation"]["score"] == Decimal("0.99")


def test_escalation_needs_a_reason_and_an_escalatable_status():
    with pytest.raises(sm.SupportError, match="reason is empty"):
        sm.request_escalation(_ticket(), "", NOW)
    with pytest.raises(sm.SupportError, match="under 300"):
        sm.request_escalation(_ticket(), "r" * 301, NOW)
    with pytest.raises(sm.SupportError):
        sm.request_escalation(_ticket(status="with_agent"), "again", NOW)


def test_the_handoff_sets_the_top_level_contact_id_the_index_is_keyed_on():
    waiting = sm.request_escalation(_ticket(), "please", NOW)
    started = sm.start_handoff(waiting, "contact-123", "2026-10-02T09:01:00Z")
    assert started["status"] == "with_agent"
    assert started["contactId"] == "contact-123"
    assert started["escalation"]["contactId"] == "contact-123"
    assert started["escalation"]["connectedAt"] == "2026-10-02T09:01:00Z"
    assert started["escalation"]["reason"] == "please", "earlier fields survive"
    with pytest.raises(sm.SupportError):
        sm.start_handoff(_ticket(), "contact-123", NOW)  # never offered
    with pytest.raises(sm.SupportError):
        sm.start_handoff(waiting, "", NOW)


def test_a_finished_chat_closes_the_ticket_and_keeps_the_history():
    started = sm.start_handoff(sm.request_escalation(_ticket(), "r", NOW), "c-1", NOW)
    closed = sm.close_by_agent(started, "2026-10-02T09:30:00Z")
    assert closed["status"] == "agent_closed"
    assert closed["escalation"]["endedAt"] == "2026-10-02T09:30:00Z"
    assert closed["escalation"]["contactId"] == "c-1"
    with pytest.raises(sm.SupportError):
        sm.close_by_agent(closed, NOW)


def test_a_duplicate_is_an_active_ticket_for_the_same_device_and_category():
    active = _ticket(status="in_progress")
    assert sm.active_duplicate([active], "living-fan-1", "fault") is active
    assert sm.active_duplicate([active], "living-fan-1", "return") is None
    assert sm.active_duplicate([active], "living-led-1", "fault") is None
    assert sm.active_duplicate([_ticket(status="resolved")], "living-fan-1", "fault") is None


def test_a_summary_is_enough_to_pick_a_ticket_without_its_history():
    summary = sm.summarise_ticket(sm.request_escalation(_ticket(), "r", NOW))
    assert summary["ticketId"] == "TK-20261002-073000-AB12"
    assert summary["noteCount"] == 1 and summary["status"] == "awaiting_agent"
    assert "notes" not in summary and summary["escalation"]["reason"] == "r"


# ---------------------------------------------------------------------------
# Warranty
# ---------------------------------------------------------------------------

def test_bought_today_is_in_warranty_for_the_whole_term():
    out = sm.warranty_status(24, TODAY, TODAY)
    assert out["status"] == "in_warranty"
    assert out["coverageEnds"] == "2028-10-02"
    assert out["remainingDays"] == (dt.date(2028, 10, 2) - TODAY).days


def test_the_last_day_of_the_term_is_still_covered():
    """PRC Civil Code art. 202: the same-numbered day of the final month is the
    period's LAST day, not the first day after it."""
    out = sm.warranty_status(24, dt.date(2024, 10, 2), TODAY)
    assert out["status"] == "in_warranty" and out["remainingDays"] == 0


def test_the_day_after_the_term_is_expired():
    out = sm.warranty_status(24, dt.date(2024, 10, 1), TODAY)
    assert out["status"] == "expired" and out["daysSinceExpiry"] == 1
    assert out["coverageEnds"] == "2026-10-01"


def test_no_purchase_record_asks_for_the_date_rather_than_guessing():
    assert sm.warranty_status(36, None, TODAY) == {
        "status": "needs_purchase_date", "warrantyMonths": 36}


def test_the_brands_term_decides_the_answer():
    bought = dt.date(2024, 3, 15)
    assert sm.warranty_status(24, bought, TODAY)["status"] == "expired"
    assert sm.warranty_status(36, bought, TODAY)["status"] == "in_warranty"


def test_a_month_without_the_purchase_day_ends_on_its_last_day():
    assert sm.add_months(dt.date(2024, 8, 31), 6) == dt.date(2025, 2, 28)
    assert sm.add_months(dt.date(2023, 8, 31), 6) == dt.date(2024, 2, 29)
    assert sm.add_months(dt.date(2024, 2, 29), 12) == dt.date(2025, 2, 28)
    assert sm.add_months(dt.date(2024, 12, 15), 1) == dt.date(2025, 1, 15)
    assert sm.add_months(dt.date(2026, 10, 2), -120) == dt.date(2016, 10, 2)


def test_warranty_months_is_read_from_the_brand_row_as_dynamodb_returns_it():
    assert sm.warranty_months_of({"warrantyMonths": Decimal("24")}) == 24
    assert sm.warranty_months_of({"warrantyMonths": 36}) == 36
    for absent in (None, {}, {"warrantyMonths": None}, {"warrantyMonths": Decimal("1.5")},
                   {"warrantyMonths": 0}, {"warrantyMonths": -12},
                   {"warrantyMonths": 999}, {"warrantyMonths": "abc"},
                   {"warrantyMonths": True}):
        assert sm.warranty_months_of(absent) is None, absent


def test_a_purchase_date_is_iso_and_neither_future_nor_ancient():
    assert sm.parse_purchase_date("2025-03-15", TODAY) == dt.date(2025, 3, 15)
    assert sm.parse_purchase_date(" 2026-10-02 ", TODAY) == TODAY, "today is fine"
    assert sm.parse_purchase_date("2016-10-02", TODAY) == dt.date(2016, 10, 2)
    with pytest.raises(sm.SupportError, match="future"):
        sm.parse_purchase_date("2026-10-03", TODAY)
    with pytest.raises(sm.SupportError, match="10 years"):
        sm.parse_purchase_date("2016-10-01", TODAY)
    for bad in ("15/03/2025", "March 15", "2025-3-15", "", None, "20250315"):
        with pytest.raises(sm.SupportError, match="YYYY-MM-DD"):
            sm.parse_purchase_date(bad, TODAY)


def test_today_is_the_date_in_china_not_in_utc():
    """At 07:00 in Shanghai it is still yesterday in UTC; a purchase made that
    morning must not be refused as "in the future"."""
    utc_evening = dt.datetime(2026, 10, 2, 23, 30, tzinfo=dt.timezone.utc)
    assert sm.service_today(utc_evening) == dt.date(2026, 10, 3)
    assert sm.service_today(dt.datetime(2026, 10, 2, 15, 0)) == dt.date(2026, 10, 2)


def test_a_purchase_row_never_enters_the_brand_ticket_index():
    """`brand-updatedAt` needs both attributes; a purchase has no `updatedAt`."""
    row = sm.build_purchase(user_id="u", brand="aws-b", device_id="living-fan-1",
                            purchase_date=dt.date(2025, 3, 15), now=NOW)
    assert "updatedAt" not in row and row["registeredAt"] == NOW
    assert row["sk"] == "purchase#living-fan-1" and row["purchaseDate"] == "2025-03-15"
    assert "brand" not in sm.build_purchase(user_id="u", brand="", device_id="d",
                                            purchase_date=TODAY, now=NOW)


# ---------------------------------------------------------------------------
# Sentiment plumbing
# ---------------------------------------------------------------------------

def test_any_han_character_chooses_chinese():
    assert sm.sentiment_language("风扇坏了") == "zh"
    assert sm.sentiment_language("my fan 坏了") == "zh"   # measured NEGATIVE 0.999
    assert sm.sentiment_language("The fan broke") == "en"
    assert sm.sentiment_language("") == "en"


def test_comprehend_text_is_cut_to_5000_bytes_on_a_character_boundary():
    """Measured: 5000 bytes accepted, 5001 refused (TextSizeLimitExceededException)."""
    cut = sm.comprehend_text("风" * 2000)          # 6000 bytes
    assert len(cut.encode("utf-8")) <= 5000 and cut == "风" * 1666
    assert sm.comprehend_text("a" * 5000) == "a" * 5000
    assert sm.comprehend_text("   ") == ""


def test_a_comprehend_response_becomes_label_score_and_negative_score():
    mood = sm.sentiment_from_comprehend({
        "Sentiment": "NEGATIVE",
        "SentimentScore": {"Positive": 0.0001, "Negative": 0.999779999256134,
                           "Neutral": 0.00004, "Mixed": 0.000005}})
    assert mood == {"sentiment": "NEGATIVE", "score": Decimal("0.9998"),
                    "negative": Decimal("0.9998")}
    pos = sm.sentiment_from_comprehend({
        "Sentiment": "POSITIVE",
        "SentimentScore": {"Positive": 0.73, "Negative": 0.0027}})
    assert pos["score"] == Decimal("0.73") and pos["negative"] == Decimal("0.0027")


def test_a_malformed_response_is_unknown_rather_than_a_guess():
    for response in (None, {}, {"Sentiment": "ANGRY"}, {"Sentiment": 3}):
        assert sm.sentiment_from_comprehend(response)["sentiment"] == "unknown"


# ---------------------------------------------------------------------------
# The three escalation rules
# ---------------------------------------------------------------------------

def test_rule_1_a_strongly_negative_message_suggests_a_human():
    advice = sm.escalation_advice(_neg("0.75"), None, "the fan broke again")
    assert advice == {"suggested": True, "rules": ["strong_negative"], "cues": ["again"]}


@pytest.mark.parametrize("calm", [
    "风扇有点异响，麻烦帮我看看怎么处理", "插座好像没电了，麻烦看一下", "LED 灯带有一段不亮",
    "The bedroom light won't turn on", "The plug seems to have no power, can you check?",
])
def test_rule_1_a_calm_fault_report_does_not_however_negative_its_score(calm):
    """Measured: Comprehend scores these NEGATIVE 0.93-1.00, like the furious ones.
    The subject is negative; the writer is not, and is not offered a person."""
    assert sm.frustration_cues(calm) == []
    assert not sm.escalation_advice(_neg("1.0"), None, calm)["suggested"]


@pytest.mark.parametrize("said, cue", [
    ("风扇又坏了，这已经是第三次了", "又坏"), ("我真的受够了", "受够"), ("气死我了", "气死"),
    ("你们客服根本没人管", "根本没"), ("太失望了", "失望"), ("怎么回事？！", "？！"),
    ("I am so fed up", "fed up"), ("Unacceptable", "Unacceptable"),
    ("third time this year", "third time"), ("broke again", "again"), ("why!!", "!!"),
])
def test_frustration_is_recognised_in_both_languages(said, cue):
    assert cue in sm.frustration_cues(said)


@pytest.mark.parametrize("said", [
    "还是不行", "it still does not work", "Thanks!", "风扇坏了！", "我买了 HEPA 滤网",
])
def test_a_persisting_fault_or_a_single_exclamation_is_not_a_cue(said):
    """`还是不行` is repeated_negative's to catch; one "!" is ordinary emphasis."""
    assert sm.frustration_cues(said) == []


def test_rule_1_just_under_the_threshold_does_not():
    assert not sm.escalation_advice(_neg("0.7499"), None, "meh")["suggested"]


def test_rule_2_two_negative_follow_ups_in_a_row_suggest_a_human():
    opening = {"sentiment": "NEUTRAL"}
    notes = [opening, {"sentiment": "NEGATIVE"}, {"sentiment": "NEGATIVE"}]
    advice = sm.escalation_advice(_neg("0.6"), notes, "still broken")
    assert advice["rules"] == ["repeated_negative"]


def test_rule_2_does_not_count_the_note_that_opened_the_ticket():
    """A fault report is NEGATIVE to Comprehend, so counting it made a calm report
    plus one calm follow-up look like a user who had complained twice."""
    notes = [{"sentiment": "NEGATIVE"}, {"sentiment": "NEGATIVE"}]
    assert not sm.escalation_advice(_neg("0.6"), notes, "still broken")["suggested"]


def test_rule_2_needs_the_LAST_two_and_two_of_them():
    opening = {"sentiment": "NEGATIVE"}
    assert not sm.escalation_advice(None, [opening, {"sentiment": "NEGATIVE"}], "")["suggested"]
    mixed = [opening, {"sentiment": "NEGATIVE"}, {"sentiment": "NEGATIVE"},
             {"sentiment": "NEUTRAL"}]
    assert not sm.escalation_advice(None, mixed, "")["suggested"]
    unknown = [opening, {"sentiment": "NEGATIVE"}, {"sentiment": "unknown"}]
    assert not sm.escalation_advice(None, unknown, "")["suggested"]


def test_rule_3_asking_for_a_person_suggests_one_whatever_the_mood():
    calm = {"sentiment": "NEUTRAL", "score": Decimal("0.9"), "negative": Decimal("0.01")}
    assert sm.escalation_advice(calm, None, "请帮我转人工")["rules"] == ["asked_for_human"]


def test_all_three_can_fire_together():
    notes = [{"sentiment": "NEGATIVE"}, {"sentiment": "NEGATIVE"}, {"sentiment": "NEGATIVE"}]
    assert sm.escalation_advice(_neg("0.99"), notes, "受够了，我要找真人！")["rules"] == [
        "strong_negative", "repeated_negative", "asked_for_human"]


def test_an_unknown_sentiment_never_escalates():
    """A Comprehend outage must not page a human for every user."""
    assert sm.escalation_advice(sm.unknown_sentiment(), None, "hello") == {
        "suggested": False, "rules": [], "cues": []}
    # nor does an unknown mood with every frustration cue in the book
    assert not sm.escalation_advice(sm.unknown_sentiment(), None, "受够了！！")["suggested"]


# ---------------------------------------------------------------------------
# An explicit request for a person, and a yes
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("said", [
    "转人工", "我要人工客服", "帮我转接人工", "找个真人", "能不能找个真人",
    "我不想等了，转人工", "人工服务", "要客服", "真人客服在吗",
    "I want to talk to a human", "Can I speak to a customer service representative?",
    "live agent please", "give me a real person", "No, I want to speak to a human",
    "Let me chat with someone", "human agent",
])
def test_an_explicit_request_for_a_person_is_recognised(said):
    assert sm.asks_for_human(said)


@pytest.mark.parametrize("said", [
    "人工智能太差了", "不用转人工", "别给我转人工", "无需人工客服", "风扇坏了",
    "I don't want to talk to a human", "your representative said it was fine",
    "I am a human being", "", "the fan is broken",
])
def test_a_mention_or_a_refusal_is_not_a_request(said):
    assert not sm.asks_for_human(said)


@pytest.mark.parametrize("said", [
    "好的", "好", "好的，转吧", "可以", "行", "嗯", "是的，麻烦了", "同意", "没问题",
    "请转人工", "yes", "Yes please", "ok", "sure, go ahead", "yes, no problem",
])
def test_a_plain_yes_is_recognised(said):
    assert sm.is_affirmative(said)


@pytest.mark.parametrize("said", [
    "好烦", "对不起", "好的，不用了", "可以吗", "请问风扇怎么修",
    "好，我的风扇还是转不起来", "yes but not now", "please fix my fan", "no",
    "okay connect me now thanks a lot really appreciated it", "", "算了",
])
def test_anything_hedged_long_or_negative_is_not_a_yes(said):
    assert not sm.is_affirmative(said)


def test_consent_is_a_yes_or_an_explicit_request_and_nothing_else():
    assert sm.confirms_handoff("好的")
    assert sm.confirms_handoff("I need a human")
    assert not sm.confirms_handoff("the user agreed to be transferred")  # model-speak
    assert not sm.confirms_handoff("")


def test_the_module_needs_nothing_but_the_standard_library():
    """It is copied into Lambdas that carry neither boto3 conveniences nor the
    device catalog; an import of either would fail there at cold start."""
    import ast

    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "support_model.py")
    tree = ast.parse(open(path, encoding="utf-8").read())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported <= {"__future__", "datetime", "hashlib", "re", "decimal"}, imported


def test_every_writer_stamps_time_in_one_format():
    """`updatedAt` sorts the brand index as text, so the formats must agree."""
    import datetime as dt
    import re
    stamp = sm.utc_stamp(dt.datetime(2026, 10, 3, 2, 39, 37, 73584, tzinfo=dt.timezone.utc))
    assert stamp == "2026-10-03T02:39:37Z"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", sm.utc_stamp())
    repo = __import__("pathlib").Path(__file__).resolve().parents[2]
    for writer in ("a2a-agent-registry/customer-service/tools.py",
                   "cdk/lambda/support-events/index.py"):
        assert sm.STAMP_FORMAT in (repo / writer).read_text(), writer
    assert "now=support_tickets.sm.utc_stamp()" in (
        repo / "cdk/lambda/admin-api/index.py").read_text()


# ---------------------------------------------------------------------------
# One user message is one description (measured: two skills, one message, 6 s)
# ---------------------------------------------------------------------------

def _ticket_with(*notes):
    return {"ticketId": "TK-20261003-043507-CDA2", "status": "in_progress",
            "notes": list(notes)}


def test_the_digest_is_short_one_way_and_empty_for_no_words():
    d = sm.utterance_digest("  受够了！ ")
    assert len(d) == 16 and d == sm.utterance_digest("受够了！") and "受" not in d
    assert sm.utterance_digest("") == "" and sm.utterance_digest(None) == ""


def test_the_same_message_moments_later_is_already_noted():
    said = sm.utterance_digest("受够了！")
    t = _ticket_with({"at": "2026-10-03T04:35:49Z", "sentiment": "NEGATIVE", "said": said})
    assert sm.already_noted(t, said, "2026-10-03T04:35:55Z")


def test_the_same_words_much_later_or_other_words_are_a_new_description():
    said = sm.utterance_digest("还是不行")
    t = _ticket_with({"at": "2026-10-03T04:00:00Z", "sentiment": "NEGATIVE", "said": said})
    assert not sm.already_noted(t, said, "2026-10-03T04:10:00Z")
    assert not sm.already_noted(t, sm.utterance_digest("又坏了"), "2026-10-03T04:00:05Z")
    assert not sm.already_noted(t, "", "2026-10-03T04:00:05Z")


def test_rule_2_counts_one_message_once_even_on_an_old_duplicated_ticket():
    """The ticket the duplicate was found on: opening + the same angry message twice."""
    said = sm.utterance_digest("按你说的都试过了，风扇还是响！受够了")
    notes = [{"sentiment": "NEGATIVE"},
             {"sentiment": "NEGATIVE", "said": said},
             {"sentiment": "NEGATIVE", "said": said}]
    assert "repeated_negative" not in sm.escalation_advice(None, notes, "")["rules"]
    notes.append({"sentiment": "NEGATIVE", "said": sm.utterance_digest("还是不行")})
    assert "repeated_negative" in sm.escalation_advice(None, notes, "")["rules"]


def test_notes_carry_the_digest_from_the_opening_one_on():
    said = sm.utterance_digest("风扇有异响")
    t = sm.build_ticket(user_id="sub", brand="aws-b", ticket_id="TK-20261003-043507-CDA2",
                        device_id="living-fan-1", category="fault", summary="风扇有异响",
                        now="2026-10-03T04:35:07Z", said=said)
    assert t["notes"][0]["said"] == said
    t2 = sm.append_note(t, "仍有异响", "2026-10-03T04:40:00Z", None, said="")
    assert "said" not in t2["notes"][-1]
