"""The customer-service tools, against an in-memory table and a scripted Comprehend.

What these protect, in the order they would hurt:

  - Identity and the user's own words are closed over. No tool takes a user, a
    brand or an utterance, so neither the model nor an injection can act as someone
    else, calm a furious message down, or write the consent a hand-off needs.
  - A hand-off happens only on the user's own yes, and never touches Connect.
  - Devices are bounded by the caller's brand catalog, and the warranty answer by
    the caller's brand terms.
  - Sentiment never blocks a ticket: Comprehend failing is `unknown`, not an error.

Loaded under a unique module name because task-management's tests import their
own `tools` module and the orchestrator's tests import a `tools` package; one
pytest process may hold all three.
"""
import datetime as dt
import importlib.util
import json
import os
import sys
from decimal import Decimal

import pytest
from boto3.dynamodb.conditions import ConditionBase
from botocore.exceptions import ClientError

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT_DIR = os.path.dirname(HERE)
REPO = os.path.dirname(os.path.dirname(AGENT_DIR))
sys.path.insert(0, os.path.join(REPO, "shared"))

import device_catalog  # noqa: E402
import support_model as sm  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "customer_service_tools", os.path.join(AGENT_DIR, "tools.py"))
cs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cs)

SUB = "sub-alice"
AWS_B_ROW = {"userId": "__brand__", "skillName": "aws-b", "status": "active",
             "warrantyMonths": Decimal("36"),
             "deviceIds": ["living-fan-1", "living-purifier-1", "living-led-1"]}
AWS_A_ROW = {"userId": "__brand__", "skillName": "aws-a", "status": "active",
             "warrantyMonths": Decimal("24")}


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

def _conditional_failure():
    return ClientError({"Error": {"Code": "ConditionalCheckFailedException",
                                  "Message": "The conditional request failed"}},
                       "PutItem")


def _holds(condition, current: dict | None) -> bool:
    """Evaluate the few boto3 conditions the tools use against a stored row."""
    expr = condition.get_expression()
    op, values = expr["operator"], expr["values"]
    if op == "AND":
        return all(_holds(v, current) for v in values)
    if op == "attribute_not_exists":
        return current is None or values[0].name not in current
    if op == "=":
        return current is not None and current.get(values[0].name) == values[1]
    raise AssertionError(f"unexpected condition {expr}")


class FakeTable:
    def __init__(self, rows=None):
        self.rows = {(r["userId"], r["sk"]): dict(r) for r in rows or []}
        self.puts = []
        self.fail_next_puts = 0

    def get_item(self, Key):
        row = self.rows.get((Key["userId"], Key["sk"]))
        return {"Item": dict(row)} if row else {}

    def put_item(self, Item, ConditionExpression=None):
        key = (Item["userId"], Item["sk"])
        if self.fail_next_puts:
            self.fail_next_puts -= 1
            raise _conditional_failure()
        if ConditionExpression is not None:
            assert isinstance(ConditionExpression, ConditionBase)
            if not _holds(ConditionExpression, self.rows.get(key)):
                raise _conditional_failure()
        self.puts.append(dict(Item))
        self.rows[key] = dict(Item)

    def query(self, KeyConditionExpression, ScanIndexForward=True, Limit=None,
              IndexName=None):
        assert IndexName is None, "the agent reads only its caller's partition"
        expr = KeyConditionExpression.get_expression()
        pk_cond, sk_cond = expr["values"]
        user = pk_cond.get_expression()["values"][1]
        prefix = sk_cond.get_expression()["values"][1]
        items = sorted((dict(r) for (u, s), r in self.rows.items()
                        if u == user and s.startswith(prefix)),
                       key=lambda r: r["sk"], reverse=not ScanIndexForward)
        return {"Items": items[:Limit] if Limit else items}


class FakeSkills:
    def __init__(self, rows, broken=False):
        self.rows, self.broken = rows, broken

    def get_item(self, Key):
        if self.broken:
            raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "GetItem")
        row = self.rows.get(Key["skillName"]) if Key["userId"] == "__brand__" else None
        return {"Item": dict(row)} if row else {}


class FakeResource:
    def __init__(self, support, skills):
        self.support, self.skills = support, skills

    def Table(self, name):
        return self.support if name == "smarthome-support-test" else self.skills


class Caller:
    def __init__(self, sub=SUB, brand="aws-b", user_utterance=""):
        self.sub, self.brand, self.user_utterance = sub, brand, user_utterance


@pytest.fixture
def env(monkeypatch):
    support = FakeTable()
    skills = FakeSkills({"aws-a": AWS_A_ROW, "aws-b": AWS_B_ROW})
    monkeypatch.setattr(cs, "_resource", FakeResource(support, skills))
    monkeypatch.setenv("SUPPORT_TABLE_NAME", "smarthome-support-test")
    monkeypatch.setenv("SKILLS_TABLE_NAME", "smarthome-skills-test")
    moods = []

    def fake_detect(text):
        moods.append(text)
        if any(w in text for w in ("气死", "furious", "又坏", "AGAIN")):
            return {"sentiment": "NEGATIVE", "score": Decimal("0.99"),
                    "negative": Decimal("0.99")}
        if "差" in text:
            return {"sentiment": "NEGATIVE", "score": Decimal("0.6"),
                    "negative": Decimal("0.6")}
        # A calm fault report, scored as the real service scores one
        # (scripts/measure-sentiment.py): NEGATIVE, near the top of the scale.
        if any(w in text for w in ("异响", "不行")):
            return {"sentiment": "NEGATIVE", "score": Decimal("0.97"),
                    "negative": Decimal("0.97")}
        return {"sentiment": "NEUTRAL", "score": Decimal("0.9"),
                "negative": Decimal("0.02")}

    monkeypatch.setattr(cs, "detect_sentiment", fake_detect)
    return {"support": support, "skills": skills, "moods": moods}


def _tools(caller=None):
    return {t.tool_name: t for t in cs.build_tools(caller or Caller())}


def _call(caller, name, **kwargs):
    return json.loads(_tools(caller)[name](**kwargs))


def _open(caller=None, device_id="living-fan-1", category="fault",
          summary="客厅风扇有异响"):
    return _call(caller or Caller(), "open_ticket", device_id=device_id,
                 category=category, summary=summary)


# ---------------------------------------------------------------------------
# Identity, and what the model can and cannot supply
# ---------------------------------------------------------------------------

def test_the_tool_set_is_the_specs(env):
    assert set(_tools()) == {
        "open_ticket", "list_my_tickets", "get_ticket", "add_ticket_note",
        "check_warranty", "register_purchase", "assess_sentiment",
        "escalate_to_human"}


def test_no_tool_lets_the_model_name_a_user_a_brand_or_the_users_words(env):
    forbidden = {"user_id", "sub", "email", "brand", "user_utterance", "utterance",
                 "userutterance", "sentiment", "confirmed", "consent"}
    for name, tool in _tools().items():
        props = set(tool.tool_spec["inputSchema"]["json"]["properties"])
        assert not {p.lower() for p in props} & forbidden, (name, props)


def test_no_verified_sub_builds_no_tools(env):
    assert cs.build_tools(Caller(sub="")) == []


def test_a_ticket_is_keyed_on_the_verified_sub_and_stamped_with_the_brand(env):
    out = _open(Caller(user_utterance="客厅风扇有异响"))
    tid = out["opened"]["ticketId"]
    row = env["support"].rows[(SUB, f"ticket#{tid}")]
    assert row["brand"] == "aws-b" and row["status"] == "open"
    assert row["recordType"] == "ticket" and row["deviceId"] == "living-fan-1"
    assert sm.TICKET_ID_RE.match(tid)


def test_another_users_ticket_is_indistinguishable_from_none(env):
    tid = _open()["opened"]["ticketId"]
    bob = Caller(sub="sub-bob")
    assert "error" in _call(bob, "get_ticket", ticket_id=tid)
    assert _call(bob, "list_my_tickets")["tickets"] == []
    assert "error" in _call(bob, "add_ticket_note", ticket_id=tid, note="mine now")


# ---------------------------------------------------------------------------
# Tickets
# ---------------------------------------------------------------------------

def test_a_device_outside_the_brand_catalog_is_refused_with_the_users_devices(env):
    out = _open(device_id="kitchen-oven-1")
    assert "unknown device" in out["error"]
    assert "living-fan-1" in out["error"] and "kitchen-oven-1" not in out["error"].split(
        "are:")[1]


def test_an_unknown_category_is_refused(env):
    assert "fault, complaint" in _open(category="refund")["error"]


def test_a_second_active_ticket_for_the_same_problem_points_at_the_first(env):
    tid = _open()["opened"]["ticketId"]
    out = _open(summary="the fan rattles (retry)")
    assert tid in out["error"] and "add_ticket_note" in out["error"]
    assert len(env["support"].puts) == 1
    assert "opened" in _open(category="return"), "a different problem is a new ticket"


def test_an_id_collision_draws_a_fresh_id_rather_than_failing(env):
    env["support"].fail_next_puts = 1
    assert "opened" in _open()


def test_the_list_is_newest_first_and_only_this_brand(env):
    first = _open()["opened"]["ticketId"]
    second = _open(device_id="living-led-1")["opened"]["ticketId"]
    stray = {"userId": SUB, "sk": "ticket#TK-29991231-235959-FFFF", "brand": "aws-a",
             "ticketId": "TK-29991231-235959-FFFF", "status": "open"}
    env["support"].rows[(SUB, stray["sk"])] = stray
    ids = [t["ticketId"] for t in _call(Caller(), "list_my_tickets")["tickets"]]
    assert ids == sorted([first, second], reverse=True)


def test_a_ticket_opened_in_anger_carries_the_mood_and_the_advice(env):
    out = _open(Caller(user_utterance="风扇又坏了，气死我了！"))
    assert out["sentiment"]["sentiment"] == "NEGATIVE"
    assert out["escalation"] == {"suggested": True, "rules": ["strong_negative"],
                                 "cues": ["又坏", "气死"]}
    row = env["support"].rows[(SUB, f"ticket#{out['opened']['ticketId']}")]
    assert row["notes"][0]["sentiment"] == "NEGATIVE"


def test_the_mood_is_judged_on_the_users_words_not_the_models_summary(env):
    """The summary is calm; the user was not."""
    out = _open(Caller(user_utterance="It broke AGAIN!!"),
                summary="user reports a recurring fan fault")
    assert out["sentiment"]["sentiment"] == "NEGATIVE"
    assert env["moods"] == ["It broke AGAIN!!"]


def test_two_unhappy_follow_ups_in_a_row_suggest_a_human(env):
    """Not the opening report plus one follow-up: Comprehend reads every fault
    report as NEGATIVE, so that would be every ticket's first follow-up."""
    tid = _open(Caller(user_utterance="风扇有异响"))["opened"]["ticketId"]
    first = _call(Caller(user_utterance="还是有异响"), "add_ticket_note",
                  ticket_id=tid, note="仍有异响")
    assert first["updated"]["status"] == "in_progress"
    assert first["escalation"]["rules"] == []
    out = _call(Caller(user_utterance="重启了也还是不行"), "add_ticket_note",
                ticket_id=tid, note="重启后仍有异响")
    assert out["escalation"]["rules"] == ["repeated_negative"]
    assert out["updated"]["noteCount"] == 3


def test_a_note_that_lost_a_race_with_the_handoff_is_refused_not_overwritten(env):
    tid = _open()["opened"]["ticketId"]
    key = (SUB, f"ticket#{tid}")
    tools = _tools(Caller(user_utterance="any news?"))
    original_get = env["support"].get_item

    def get_then_handoff(Key):
        got = original_get(Key)
        # The admin API starts the chat between our read and our write.
        env["support"].rows[key] = {**env["support"].rows[key], "status": "with_agent",
                                    "updatedAt": "2099-01-01T00:00:00Z"}
        return got

    env["support"].get_item = get_then_handoff
    out = json.loads(tools["add_ticket_note"](ticket_id=tid, note="any news?"))
    assert "changed while" in out["error"]
    assert env["support"].rows[key]["status"] == "with_agent"


def test_a_malformed_ticket_id_gets_the_shape_back(env):
    assert "TK-20261002-153012-7F3A" in _call(Caller(), "get_ticket",
                                              ticket_id="my fan ticket")["error"]


# ---------------------------------------------------------------------------
# Warranty
# ---------------------------------------------------------------------------

def _pin_today(monkeypatch, day):
    monkeypatch.setattr(sm, "service_today", lambda now: day)


def test_without_a_purchase_date_the_answer_is_ask_for_one(env):
    out = _call(Caller(), "check_warranty", device_id="living-fan-1")
    assert out["status"] == "needs_purchase_date" and out["warrantyMonths"] == 36


def test_registering_a_date_answers_with_the_brands_term(env, monkeypatch):
    _pin_today(monkeypatch, dt.date(2026, 10, 2))
    b = _call(Caller(), "register_purchase", device_id="living-fan-1",
              purchase_date="2024-03-15")
    assert b["warranty"]["status"] == "in_warranty"          # 36 months: to 2027-03-15
    assert b["warranty"]["coverageEnds"] == "2027-03-15"
    a = _call(Caller(sub="sub-carol", brand="aws-a"), "register_purchase",
              device_id="living-fan-1", purchase_date="2024-03-15")
    assert a["warranty"]["status"] == "expired"               # 24 months: to 2026-03-15
    again = _call(Caller(), "check_warranty", device_id="living-fan-1")
    assert again["status"] == "in_warranty" and again["purchaseDate"] == "2024-03-15"


def test_a_purchase_date_on_record_is_not_changed_by_the_agent(env, monkeypatch):
    """Re-registering a later date would extend the user's own warranty."""
    _pin_today(monkeypatch, dt.date(2026, 10, 2))
    _call(Caller(), "register_purchase", device_id="living-fan-1",
          purchase_date="2023-01-10")
    out = _call(Caller(), "register_purchase", device_id="living-fan-1",
                purchase_date="2026-09-30")
    assert "2023-01-10" in out["error"]
    row = env["support"].rows[(SUB, "purchase#living-fan-1")]
    assert row["purchaseDate"] == "2023-01-10" and "updatedAt" not in row


def test_a_future_or_malformed_purchase_date_is_refused(env, monkeypatch):
    _pin_today(monkeypatch, dt.date(2026, 10, 2))
    assert "future" in _call(Caller(), "register_purchase", device_id="living-fan-1",
                             purchase_date="2026-10-03")["error"]
    assert "YYYY-MM-DD" in _call(Caller(), "register_purchase",
                                 device_id="living-fan-1",
                                 purchase_date="last March")["error"]
    assert env["support"].puts == []


def test_a_caller_without_brand_terms_is_told_so_rather_than_given_a_guess(env):
    out = _call(Caller(brand=""), "check_warranty", device_id="living-fan-1")
    assert "no warranty terms" in out["error"]


def test_an_unreadable_brand_row_refuses_device_tools_but_not_the_ticket_list(env):
    env["skills"].broken = True
    caller = Caller()
    assert _call(caller, "open_ticket", device_id="living-fan-1", category="fault",
                 summary="x")["error"] == device_catalog.BRAND_SCOPE_UNAVAILABLE
    assert _call(caller, "check_warranty", device_id="living-fan-1")["error"] == \
        device_catalog.BRAND_SCOPE_UNAVAILABLE
    assert _call(caller, "list_my_tickets") == {"tickets": [], "count": 0}


def test_a_retired_brand_is_refused_like_the_iot_lambdas_refuse_it(env):
    env["skills"].rows["aws-b"] = {**AWS_B_ROW, "status": "retired"}
    assert "error" in _open()


# ---------------------------------------------------------------------------
# Sentiment and the hand-off
# ---------------------------------------------------------------------------

def test_assess_sentiment_reads_the_users_words_and_calls_comprehend_once(env):
    tools = _tools(Caller(user_utterance="我要转人工，气死了"))
    first = json.loads(tools["assess_sentiment"]())
    json.loads(tools["assess_sentiment"]())
    assert first["sentiment"] == "NEGATIVE" and first["language"] == "zh"
    assert first["suggestEscalation"] is True
    assert first["rules"] == ["strong_negative", "asked_for_human"]
    assert env["moods"] == ["我要转人工，气死了"], "one call per request"


def test_without_the_users_words_there_is_nothing_to_assess(env):
    out = _call(Caller(user_utterance=""), "assess_sentiment")
    assert out["sentiment"] == "unknown" and out["suggestEscalation"] is False
    assert env["moods"] == []


def test_escalation_is_refused_without_the_users_own_yes(env):
    tid = _open(Caller(user_utterance="气死了"))["opened"]["ticketId"]
    for said in ("", "风扇还在响", "好烦", "the user agreed to a transfer"):
        out = _call(Caller(user_utterance=said), "escalate_to_human",
                    ticket_id=tid, reason="angry")
        assert "error" in out, said
    assert env["support"].rows[(SUB, f"ticket#{tid}")]["status"] == "open"


@pytest.mark.parametrize("said", ["好的", "可以，转吧", "请帮我转人工", "yes please"])
def test_the_users_yes_queues_the_ticket_and_connects_nobody(env, said):
    tid = _open(Caller(user_utterance="风扇又坏了，气死了"))["opened"]["ticketId"]
    out = _call(Caller(user_utterance=said), "escalate_to_human", ticket_id=tid,
                reason="风扇两次故障，用户很生气")
    assert out["escalated"]["status"] == "awaiting_agent"
    assert "Nobody has been connected" in out["note"]
    row = env["support"].rows[(SUB, f"ticket#{tid}")]
    assert row["escalation"]["reason"] == "风扇两次故障，用户很生气"
    # The yes was calm; the mood recorded is the one that made the offer.
    assert row["escalation"]["sentiment"] == "NEGATIVE"
    assert "contactId" not in row, "only the hand-off route sets it"


def test_escalating_twice_is_harmless(env):
    tid = _open()["opened"]["ticketId"]
    _call(Caller(user_utterance="转人工"), "escalate_to_human", ticket_id=tid, reason="r")
    puts = len(env["support"].puts)
    out = _call(Caller(user_utterance="转人工"), "escalate_to_human", ticket_id=tid,
                reason="r")
    assert out["unchanged"] is True and len(env["support"].puts) == puts


def test_the_agent_never_reaches_amazon_connect():
    """The participant token must never pass through a model, so the code that
    could mint one is not here at all."""
    src = open(os.path.join(AGENT_DIR, "tools.py"), encoding="utf-8").read()
    assert "StartChatContact" not in src and "start_chat_contact" not in src
    assert '"connect"' not in src and "'connect'" not in src


# ---------------------------------------------------------------------------
# detect_sentiment itself
# ---------------------------------------------------------------------------

class _Comprehend:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def detect_sentiment(self, Text, LanguageCode):
        self.calls.append((Text, LanguageCode))
        if self.fail:
            raise ClientError({"Error": {"Code": "ThrottlingException"}},
                              "DetectSentiment")
        return {"Sentiment": "NEGATIVE",
                "SentimentScore": {"Positive": 0.0, "Negative": 0.97,
                                   "Neutral": 0.03, "Mixed": 0.0}}


def test_empty_words_are_never_sent(monkeypatch):
    client = _Comprehend()
    monkeypatch.setattr(cs, "_comprehend_client", lambda: client)
    assert cs.detect_sentiment("   ")["sentiment"] == "unknown"
    assert client.calls == []


def test_long_chinese_is_cut_to_the_byte_limit_and_sent_as_zh(monkeypatch):
    client = _Comprehend()
    monkeypatch.setattr(cs, "_comprehend_client", lambda: client)
    mood = cs.detect_sentiment("怒" * 2000)
    text, lang = client.calls[0]
    assert lang == "zh" and len(text.encode("utf-8")) <= 5000
    assert mood["sentiment"] == "NEGATIVE" and mood["negative"] == Decimal("0.97")


def test_a_comprehend_failure_is_unknown_and_never_raises(monkeypatch):
    monkeypatch.setattr(cs, "_comprehend_client", lambda: _Comprehend(fail=True))
    assert cs.detect_sentiment("the fan broke") == sm.unknown_sentiment()


def test_a_ticket_still_opens_when_comprehend_is_down(monkeypatch):
    support = FakeTable()
    monkeypatch.setattr(cs, "_resource", FakeResource(
        support, FakeSkills({"aws-b": AWS_B_ROW})))
    monkeypatch.setenv("SUPPORT_TABLE_NAME", "smarthome-support-test")
    monkeypatch.setenv("SKILLS_TABLE_NAME", "smarthome-skills-test")
    monkeypatch.setattr(cs, "_comprehend_client", lambda: _Comprehend(fail=True))
    out = _open(Caller(user_utterance="气死了"))
    assert "opened" in out and out["sentiment"]["sentiment"] == "unknown"
    assert out["escalation"]["suggested"] is False


def test_one_message_reaching_two_skills_adds_one_note_not_two(env):
    """Reproduces 2026-10-03: the orchestrator delegated one angry message to
    support_ticket and human_handoff in parallel, and both added a note."""
    tid = _open(Caller(user_utterance="客厅风扇有异响"))["opened"]["ticketId"]
    angry = Caller(user_utterance="按你说的都试过了，风扇又坏了，受够了！")
    first = _call(angry, "add_ticket_note", ticket_id=tid, note="排查无效，第三次故障")
    second = _call(angry, "add_ticket_note", ticket_id=tid, note="用户已排查，仍有异响")
    assert first["updated"]["noteCount"] == 2
    assert second["unchanged"] is True and second["updated"]["noteCount"] == 2
    assert "repeated_negative" not in second["escalation"]["rules"]
    row = env["support"].rows[(SUB, f"ticket#{tid}")]
    assert len(row["notes"]) == 2 and row["notes"][1]["said"] == sm.utterance_digest(
        "按你说的都试过了，风扇又坏了，受够了！")
