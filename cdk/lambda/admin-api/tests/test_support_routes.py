"""After-sales routes: the user's hand-off to a human agent, and the console's ticket list.

Spec docs/superpowers/specs/2026-10-02-customer-service-agent-design.md §2.5. Driven
through `index.handler` against in-memory tables, a fake Connect and a fake Cognito,
so the status each refusal gets is part of what is pinned:

  - the self routes read the caller from the verified claims only, and a ticket id
    that is not the caller's is a 404 whatever else the request says;
  - the hand-off starts ONE chat: the ticket must still be awaiting the same
    escalation when it is marked `with_agent`, and a click that loses that race gets
    the contact the first one started rather than a second contact;
  - Connect not set up is a 503 that says so, before anything is called;
  - a brand admin lists their own brand's tickets and nobody else's.
"""
import copy
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError

import admin_roles
import support_model as sm
import support_tickets

from .test_brand_layer_routes import FakeCognito, FakeResource, FakeTable, REGISTRY


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

def _eval(cond, item) -> bool:
    op, vals = cond.expression_operator, cond._values
    if op == "AND":
        return _eval(vals[0], item) and _eval(vals[1], item)
    value = item.get(vals[0].name)
    if op == "=":
        return value == vals[1]
    if op == "begins_with":
        return isinstance(value, str) and value.startswith(vals[1])
    raise NotImplementedError(op)


def _path(item, path, names):
    node = item
    for part in path.split("."):
        node = (node or {}).get(names[part]) if isinstance(node, dict) else None
    return node


class SupportTable:
    """`smarthome-support`: (userId, sk), and the `brand-updatedAt` index."""

    def __init__(self, items=()):
        self.items = {(i["userId"], i["sk"]): copy.deepcopy(i) for i in items}
        self.updates = 0
        self.before_update = None   # a hook that runs between the read and the write

    def get_item(self, Key, **_kw):
        item = self.items.get((Key["userId"], Key["sk"]))
        return {"Item": copy.deepcopy(item)} if item else {}

    def query(self, KeyConditionExpression, IndexName=None, ScanIndexForward=True,
              Limit=None, FilterExpression=None, ExclusiveStartKey=None, **_kw):
        rows = list(self.items.values())
        if IndexName == sm.BRAND_INDEX:
            rows = [r for r in rows if "brand" in r and "updatedAt" in r]
            rows.sort(key=lambda r: r["updatedAt"], reverse=not ScanIndexForward)
        else:
            assert IndexName is None, IndexName
            rows.sort(key=lambda r: r["sk"])
        rows = [r for r in rows if _eval(KeyConditionExpression, r)]
        start = ExclusiveStartKey["offset"] if ExclusiveStartKey else 0
        page = rows[start:start + Limit] if Limit else rows[start:]
        out = {"Items": [copy.deepcopy(r) for r in page
                         if FilterExpression is None or _eval(FilterExpression, r)]}
        if Limit and start + Limit < len(rows):
            out["LastEvaluatedKey"] = {"offset": start + Limit}
        return out

    def update_item(self, Key, UpdateExpression, ConditionExpression,
                    ExpressionAttributeNames, ExpressionAttributeValues):
        if self.before_update:
            hook, self.before_update = self.before_update, None
            hook(self)
        key = (Key["userId"], Key["sk"])
        item = self.items.get(key)
        names, values = ExpressionAttributeNames, ExpressionAttributeValues
        for clause in ConditionExpression.split(" AND "):
            path, _, ref = (p.strip() for p in clause.partition("="))
            if item is None or _path(item, path, names) != values[ref]:
                raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}},
                                  "UpdateItem")
        assert UpdateExpression.startswith("SET ")
        for clause in UpdateExpression[4:].split(", "):
            name, ref = (p.strip() for p in clause.split(" = "))
            item[names[name]] = copy.deepcopy(values[ref])
        self.updates += 1
        return {}


class Connect:
    def __init__(self, error=None):
        self.calls = []
        self.error = error
        self.n = 0
        self.on_start = None

    def start_chat_contact(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise ClientError({"Error": {"Code": self.error, "Message": "nope"}},
                              "StartChatContact")
        if self.on_start:
            self.on_start()
        # Idempotent on ClientToken, as Connect is.
        token = kwargs["ClientToken"]
        n = next((i for i, c in enumerate(self.calls) if c["ClientToken"] == token), 0) + 1
        return {"ContactId": f"contact-{n}", "ParticipantId": f"participant-{n}",
                "ParticipantToken": f"ptoken-{n}"}


NOW = "2026-10-02T10:00:00Z"  # support_model.STAMP_FORMAT
CONFIG = {"userId": "__support__", "skillName": "__connect__", "instanceId": "inst-1",
          "instanceArn": "arn:aws:connect:us-west-2:123456789012:instance/inst-1",
          "chatFlowId": "flow-1", "region": "us-west-2", "ccpUrl": "https://x/ccp-v2"}
QUEUES = {"aws-a": "arn:aws:connect:us-west-2:123456789012:instance/inst-1/queue/qa",
          "aws-b": "arn:aws:connect:us-west-2:123456789012:instance/inst-1/queue/qb"}

ALICE = {"sub": "sub-alice", "email": "alice@x.com", "brand": "aws-a"}
BOB = {"sub": "sub-bob", "email": "bob.b@x.com", "brand": "aws-b"}
PLATFORM = {"sub": "admin-sub", "email": "admin@x.com", "cognito:groups": "admin"}
BRAND_A = {"sub": "sub-ba", "email": "ba@x.com", "cognito:groups": "brand-admin-aws-a"}
BRAND_B = {"sub": "sub-bb", "email": "bb@x.com", "cognito:groups": "brand-admin-aws-b"}


def ticket(user, brand, tid, *, at="2026-10-02T09:00:00+00:00", escalate=False,
           summary="the fan makes a grinding noise", status=None):
    item = sm.build_ticket(user_id=user, brand=brand, ticket_id=tid, device_id="fan-1",
                           category="fault", summary=summary, now=at,
                           sentiment={"sentiment": "NEGATIVE", "score": Decimal("0.97"),
                                      "negative": Decimal("0.97")})
    if escalate:
        item = sm.request_escalation(item, "user is angry and asked for a person", at)
    if status:
        item["status"] = status
    return item


T_A1 = "TK-20261002-090000-AAA1"
T_A2 = "TK-20261002-091500-AAA2"
T_B1 = "TK-20261002-093000-BBB1"


@pytest.fixture
def env():
    import brands
    import index

    brands._reset_cache_for_tests()
    registry = [dict(r, supportQueueArn=QUEUES.get(r["skillName"])) if r["skillName"] in QUEUES
                else r for r in REGISTRY]
    skills = FakeTable(registry + [CONFIG])
    support = SupportTable([
        ticket("sub-alice", "aws-a", T_A1, escalate=True),
        ticket("sub-alice", "aws-a", T_A2, at="2026-10-02T09:15:00+00:00", escalate=True),
        ticket("sub-alice", "aws-a", "TK-20261002-080000-AAA0", at="2026-10-02T08:00:00+00:00"),
        ticket("sub-bob", "aws-b", T_B1, at="2026-10-02T09:30:00+00:00", escalate=True),
        {"userId": "sub-alice", "sk": "purchase#fan-1", "recordType": "purchase",
         "deviceId": "fan-1", "purchaseDate": "2025-01-01", "registeredAt": NOW,
         "brand": "aws-a"},
    ])
    connect = Connect()
    cognito = FakeCognito([("alice", "sub-alice", "alice@x.com"),
                           ("AWSB-IdP_bob", "sub-bob", "bob.b@x.com")])
    with patch.multiple(index, table=skills, dynamodb=FakeResource(skills, index.TABLE_NAME),
                        cognito_client=cognito, COGNITO_USER_POOL_ID="pool",
                        _support_table=lambda: support,
                        _connect_client=lambda region: connect,
                        now_iso=lambda: NOW), \
            patch.object(index.support_tickets.sm, "utc_stamp", lambda *a: NOW):
        yield SimpleNamespace(index=index, skills=skills, support=support, connect=connect)
    brands._reset_cache_for_tests()


def call(env, method, resource, claims, query=None, body=None):
    ev = {"httpMethod": method, "resource": resource, "pathParameters": {},
          "queryStringParameters": query, "body": json.dumps(body) if body is not None else None,
          "requestContext": {"authorizer": {"claims": dict(claims)}}}
    resp = env.index.handler(ev, None)
    return resp["statusCode"], json.loads(resp["body"])


def handoffs(env, claims, **query):
    return call(env, "GET", "/sessions", claims, {"action": "support-handoffs", **query})


def start(env, claims, ticket_id, **query):
    return call(env, "POST", "/sessions", claims, {"action": "support-handoff-start", **query},
                {"ticketId": ticket_id})


def row(env, user, tid):
    return env.support.items[(user, sm.ticket_key(tid))]


# ---------------------------------------------------------------------------
# GET /sessions?action=support-handoffs
# ---------------------------------------------------------------------------

def test_the_handoffs_are_the_callers_awaiting_tickets_newest_first(env):
    status, body = handoffs(env, ALICE)
    assert status == 200
    assert [h["ticketId"] for h in body["handoffs"]] == [T_A2, T_A1]
    assert set(body["handoffs"][0]) == {"ticketId", "category", "deviceId", "summary",
                                         "requestedAt"}
    assert body["handoffs"][0]["requestedAt"] == "2026-10-02T09:15:00+00:00"


def test_the_handoffs_ignore_a_user_named_in_the_request(env):
    _, body = handoffs(env, ALICE, userId="sub-bob")
    assert T_B1 not in [h["ticketId"] for h in body["handoffs"]]
    _, body = handoffs(env, BOB)
    assert [h["ticketId"] for h in body["handoffs"]] == [T_B1]


def test_the_handoffs_need_a_verified_identity(env):
    status, _ = handoffs(env, {"email": "alice@x.com"})
    assert status == 401


def test_a_ticket_no_longer_waiting_drops_out_of_the_handoffs(env):
    row(env, "sub-alice", T_A2)["status"] = sm.STATUS_WITH_AGENT
    _, body = handoffs(env, ALICE)
    assert [h["ticketId"] for h in body["handoffs"]] == [T_A1]


# ---------------------------------------------------------------------------
# POST /sessions?action=support-handoff-start
# ---------------------------------------------------------------------------

def test_starting_a_handoff_starts_one_chat_and_marks_the_ticket(env):
    status, body = start(env, ALICE, T_A1)
    assert status == 200
    assert body == {"ticketId": T_A1, "contactId": "contact-1",
                    "participantId": "participant-1", "participantToken": "ptoken-1",
                    "region": "us-west-2"}
    (req,) = env.connect.calls
    assert req["InstanceId"] == "inst-1" and req["ContactFlowId"] == "flow-1"
    assert req["ParticipantDetails"] == {"DisplayName": "alice"}
    assert req["Attributes"] == {"brand": "aws-a", "ticketId": T_A1,
                                 "queueArn": QUEUES["aws-a"], "sentiment": "NEGATIVE",
                                 "summary": "the fan makes a grinding noise"}
    assert req["InitialMessage"] == {"ContentType": "text/plain",
                                     "Content": "the fan makes a grinding noise"}
    assert req["SupportedMessagingContentTypes"] == ["text/plain", "text/markdown"]
    assert "ChatDurationInMinutes" not in req
    item = row(env, "sub-alice", T_A1)
    assert item["status"] == sm.STATUS_WITH_AGENT
    # Top level for the contactId index (S1's event Lambda), nested for the console.
    assert item["contactId"] == "contact-1"
    assert item["escalation"]["contactId"] == "contact-1"
    assert item["escalation"]["connectedAt"] == NOW
    assert item["escalation"]["reason"] == "user is angry and asked for a person"
    assert item["updatedAt"] == NOW


def test_the_participant_token_is_never_written_to_the_ticket(env):
    start(env, ALICE, T_A1)
    assert "ptoken" not in json.dumps(row(env, "sub-alice", T_A1), default=str)


def test_another_users_ticket_is_not_found_and_nothing_is_started(env):
    status, body = start(env, ALICE, T_B1)
    assert status == 404 and body["error"] == "TicketNotFound"
    status, _ = start(env, ALICE, T_B1, userId="sub-bob")
    assert status == 404
    assert env.connect.calls == [] and row(env, "sub-bob", T_B1)["status"] == "awaiting_agent"


@pytest.mark.parametrize("bad", ["", "ticket#TK-20261002-090000-AAA1", "../x", None, 7])
def test_a_malformed_ticket_id_is_a_400(env, bad):
    status, body = start(env, ALICE, bad)
    assert status == 400 and body["error"] == "InvalidTicketId"
    assert env.connect.calls == []


def test_a_lowercase_ticket_id_is_the_same_ticket(env):
    status, body = start(env, ALICE, T_A1.lower())
    assert status == 200 and body["ticketId"] == T_A1


@pytest.mark.parametrize("current", ["open", "in_progress", "with_agent", "agent_closed",
                                     "resolved"])
def test_only_an_awaiting_ticket_can_be_handed_off(env, current):
    row(env, "sub-alice", T_A1)["status"] = current
    status, body = start(env, ALICE, T_A1)
    assert status == 409 and body["error"] == "TicketNotAwaitingAgent"
    assert body["status"] == current and env.connect.calls == []


def test_a_second_click_after_the_first_landed_is_a_409_not_a_second_chat(env):
    assert start(env, ALICE, T_A1)[0] == 200
    status, body = start(env, ALICE, T_A1)
    assert status == 409 and body["status"] == "with_agent"
    assert len(env.connect.calls) == 1


def test_a_concurrent_click_that_loses_the_race_gets_the_same_contact(env):
    """Both clicks passed the read; Connect returned the same contact for the same
    ClientToken; the first write won. The second answers that contact, not a 409."""
    def first_click_lands(table):
        item = table.items[("sub-alice", sm.ticket_key(T_A1))]
        table.items[("sub-alice", sm.ticket_key(T_A1))] = sm.start_handoff(
            item, "contact-1", NOW)
    env.support.before_update = first_click_lands
    status, body = start(env, ALICE, T_A1)
    assert status == 200 and body["contactId"] == "contact-1"
    assert env.support.updates == 0


def test_a_race_lost_to_a_different_contact_is_a_409(env):
    def other_contact(table):
        item = table.items[("sub-alice", sm.ticket_key(T_A1))]
        table.items[("sub-alice", sm.ticket_key(T_A1))] = sm.start_handoff(
            item, "contact-other", NOW)
    env.support.before_update = other_contact
    status, body = start(env, ALICE, T_A1)
    assert status == 409 and body["status"] == "with_agent"


def test_a_re_escalation_between_read_and_write_is_not_overwritten(env):
    def re_escalated(table):
        table.items[("sub-alice", sm.ticket_key(T_A1))]["escalation"]["requestedAt"] = "later"
    env.support.before_update = re_escalated
    status, _ = start(env, ALICE, T_A1)
    assert status == 409
    assert row(env, "sub-alice", T_A1)["status"] == "awaiting_agent"


def test_the_client_token_is_the_ticket_and_its_escalation(env):
    req = support_tickets.chat_request(config=CONFIG, queue_arn="q",
                                       ticket=row(env, "sub-alice", T_A1), brand="aws-a",
                                       claims=ALICE)
    assert req["ClientToken"] == f"handoff#{T_A1}#2026-10-02T09:00:00+00:00"


def test_a_sign_in_without_a_brand_has_no_queue(env):
    status, body = start(env, {"sub": "sub-alice", "email": "alice@x.com"}, T_A1)
    assert status == 409 and body["error"] == "NoBrand"
    assert env.connect.calls == []


def test_a_ticket_of_another_brand_is_refused(env):
    status, body = start(env, {**ALICE, "brand": "aws-b"}, T_A1)
    assert status == 409 and body["error"] == "BrandMismatch"
    assert env.connect.calls == []


def test_connect_not_set_up_is_a_503_that_says_so(env):
    del env.skills.items[("__support__", "__connect__")]
    status, body = start(env, ALICE, T_A1)
    assert status == 503 and body["error"] == "ContactCenterNotConfigured"
    assert "setup-contact-center.py" in body["message"]
    assert env.connect.calls == [] and row(env, "sub-alice", T_A1)["status"] == "awaiting_agent"


def test_a_config_row_without_a_flow_is_not_set_up(env):
    env.skills.items[("__support__", "__connect__")].pop("chatFlowId")
    status, body = start(env, ALICE, T_A1)
    assert status == 503 and body["error"] == "ContactCenterNotConfigured"


def test_a_brand_without_a_queue_is_a_503(env):
    env.skills.items[("__brand__", "aws-a")].pop("supportQueueArn")
    status, body = start(env, ALICE, T_A1)
    assert status == 503 and body["error"] == "SupportQueueNotConfigured"
    assert env.connect.calls == []


@pytest.mark.parametrize("code,status", [("LimitExceededException", 429),
                                         ("ThrottlingException", 429),
                                         ("ResourceNotFoundException", 503),
                                         ("AccessDeniedException", 503)])
def test_a_connect_refusal_leaves_the_ticket_waiting(env, code, status):
    env.connect.error = code
    got, body = start(env, ALICE, T_A1)
    assert got == status and body["error"] == code
    assert row(env, "sub-alice", T_A1)["status"] == "awaiting_agent"


def test_the_queue_is_the_callers_brands(env):
    start(env, BOB, T_B1)
    (req,) = env.connect.calls
    assert req["Attributes"]["queueArn"] == QUEUES["aws-b"]
    assert req["Attributes"]["brand"] == "aws-b"
    assert req["ParticipantDetails"]["DisplayName"] == "bob.b"


@pytest.mark.parametrize("claims,name", [({"email": "alice@x.com"}, "alice"),
                                         ({"email": ""}, "Customer"), ({}, "Customer"),
                                         ({"email": "not-an-email"}, "Customer"),
                                         ({"email": "x" * 300 + "@y.com"}, "x" * 63 + "…")])
def test_the_display_name_is_the_email_local_part(claims, name):
    assert support_tickets.display_name(claims) == name


def test_a_long_summary_fits_connects_limits(env):
    long = "风扇" * 3000
    item = ticket("sub-alice", "aws-a", T_A1, escalate=True, summary="x")
    item["summary"] = long
    req = support_tickets.chat_request(config=CONFIG, queue_arn="q", ticket=item,
                                       brand="aws-a", claims=ALICE)
    assert len(req["Attributes"]["summary"]) <= support_tickets.SUMMARY_ATTRIBUTE_MAX_CHARS
    assert len(req["InitialMessage"]["Content"].encode("utf-8")) <= 16384
    attrs = req["Attributes"]
    assert all(isinstance(v, str) for v in attrs.values())
    assert sum(len(k.encode()) + len(v.encode()) for k, v in attrs.items()) <= 32768
    assert all(k.replace("-", "").replace("_", "").isalnum() for k in attrs)


def test_the_sentiment_falls_back_to_the_latest_note(env):
    item = row(env, "sub-alice", T_A1)
    item["escalation"]["sentiment"] = "unknown"
    req = support_tickets.chat_request(config=CONFIG, queue_arn="q", ticket=item,
                                       brand="aws-a", claims=ALICE)
    assert req["Attributes"]["sentiment"] == "NEGATIVE"


# ---------------------------------------------------------------------------
# GET /support/tickets
# ---------------------------------------------------------------------------

def tickets(env, claims, **query):
    return call(env, "GET", "/support/tickets", claims, query or None)


def test_a_platform_admin_lists_every_brand_newest_first(env):
    status, body = tickets(env, PLATFORM)
    assert status == 200
    assert [t["ticketId"] for t in body["tickets"]] == [
        T_B1, T_A2, T_A1, "TK-20261002-080000-AAA0"]
    assert body["brand"] is None and body["brands"] == ["aws-a", "aws-b"]
    first = body["tickets"][0]
    assert first["userId"] == "sub-bob" and first["email"] == "bob.b@x.com"
    assert first["brand"] == "aws-b" and first["category"] == "fault"
    assert first["notes"][0]["sentiment"] == "NEGATIVE"
    assert first["escalation"]["reason"] == "user is angry and asked for a person"
    assert "sk" not in first


def test_purchases_never_appear_as_tickets(env):
    _, body = tickets(env, PLATFORM, brand="aws-a")
    assert all(t["ticketId"].startswith("TK-") for t in body["tickets"])


def test_one_brand_and_one_status(env):
    _, body = tickets(env, PLATFORM, brand="aws-a", status="awaiting_agent")
    assert [t["ticketId"] for t in body["tickets"]] == [T_A2, T_A1]
    assert body["brand"] == "aws-a" and body["status"] == "awaiting_agent"


def test_the_limit_pages_through_a_filtered_index(env):
    _, body = tickets(env, PLATFORM, brand="aws-a", status="open", limit="1")
    assert [t["ticketId"] for t in body["tickets"]] == ["TK-20261002-080000-AAA0"]
    _, body = tickets(env, PLATFORM, limit="2")
    assert len(body["tickets"]) == 2 and body["truncated"] is True


def test_a_handed_off_ticket_shows_its_contact(env):
    start(env, ALICE, T_A1)
    _, body = tickets(env, PLATFORM, brand="aws-a", status="with_agent")
    (t,) = body["tickets"]
    assert t["contactId"] == "contact-1" and t["escalation"]["connectedAt"] == NOW


@pytest.mark.parametrize("query,error", [({"status": "bogus"}, "InvalidStatus"),
                                         ({"brand": "AWS_A"}, "InvalidBrand"),
                                         ({"limit": "lots"}, "InvalidLimit")])
def test_bad_filters_are_400(env, query, error):
    status, body = tickets(env, PLATFORM, **query)
    assert status == 400 and body["error"] == error


def test_a_brand_admin_sees_only_their_brand(env):
    status, body = tickets(env, BRAND_A)
    assert status == 200 and body["brand"] == "aws-a"
    assert {t["brand"] for t in body["tickets"]} == {"aws-a"}
    _, body = tickets(env, BRAND_B)
    assert [t["ticketId"] for t in body["tickets"]] == [T_B1]


@pytest.mark.parametrize("asked", ["aws-b", "all", "retired"])
def test_a_brand_admin_asking_for_another_brand_is_refused(env, asked):
    status, body = tickets(env, BRAND_A, brand=asked)
    assert status == 403 and body["role"] == "brand-admin" and body["brands"] == ["aws-a"]


def test_the_brand_admin_listing_drops_a_foreign_ticket_even_if_served(env):
    body = {"tickets": [{"brand": "aws-a"}, {"brand": "aws-b"}, {}],
            "brands": ["aws-a", "aws-b"]}
    out = admin_roles._tickets_of_brands(body, admin_roles.Role("brand", ("aws-a",)), None)
    assert out == {"tickets": [{"brand": "aws-a"}], "brands": ["aws-a"]}


def test_an_ordinary_user_cannot_list_tickets(env):
    status, body = tickets(env, ALICE)
    assert status == 403 and body == {"error": "Forbidden: admin group required"}
