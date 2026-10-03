"""Tests for the Connect chat-disconnect -> ticket agent_closed Lambda.

The fake table below evaluates the Lambda's real UpdateExpression and
ConditionExpression (the subset of the grammar they use), including DynamoDB's
refusal to SET a nested path under a missing map, so the tests check what the
write would do rather than which arguments were passed.
"""

import copy
import logging
import re
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

SUB = "sub-123"
TICKET = "ticket#20261002T101500Z-ab12"
CID = "11111111-2222-3333-4444-555555555555"


def _client_error(code):
    return ClientError({"Error": {"Code": code, "Message": code}}, "UpdateItem")


def _split_top(expr, sep):
    parts, depth, start, i = [], 0, 0, 0
    while i < len(expr):
        ch = expr[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and expr.startswith(sep, i):
            parts.append(expr[start:i])
            i += len(sep)
            start = i
            continue
        i += 1
    parts.append(expr[start:])
    return parts


class FakeTable:
    """smarthome-support with PK userId, SK recordKey and a lagging contactId GSI."""

    def __init__(self, items=(), gsi_lag=0):
        self.items = {(i["userId"], i["recordKey"]): copy.deepcopy(i) for i in items}
        self.gsi_lag = gsi_lag  # number of queries that see nothing yet
        self.queries = 0
        self.updates = []
        self.before_update = None  # hook: simulate a concurrent writer
        self.meta = MagicMock()
        self.meta.client.describe_table.return_value = {"Table": {"KeySchema": [
            {"AttributeName": "userId", "KeyType": "HASH"},
            {"AttributeName": "recordKey", "KeyType": "RANGE"},
        ]}}

    def query(self, IndexName, KeyConditionExpression, **_):
        assert IndexName == "contactId"
        self.queries += 1
        if self.queries <= self.gsi_lag:
            return {"Items": []}
        cid = KeyConditionExpression.get_expression()["values"][1]
        # A KEYS_ONLY projection: table keys + index key.
        return {"Items": [{"userId": i["userId"], "recordKey": i["recordKey"],
                           "contactId": i["contactId"]}
                          for i in self.items.values() if i.get("contactId") == cid]}

    def get_item(self, Key, ConsistentRead=False):
        item = self.items.get((Key["userId"], Key["recordKey"]))
        return {"Item": copy.deepcopy(item)} if item else {}

    def _resolve(self, path, item, names):
        cur = item
        for part in path.split("."):
            if not isinstance(cur, dict):
                return None
            cur = cur.get(names.get(part, part))
        return cur

    def _cond(self, expr, item, names, values):
        expr = expr.strip()
        for sep, combine in ((" AND ", all), (" OR ", any)):
            parts = _split_top(expr, sep)
            if len(parts) > 1:
                return combine(self._cond(p, item, names, values) for p in parts)
        if expr.startswith("(") and expr.endswith(")"):
            return self._cond(expr[1:-1], item, names, values)
        left, right = (s.strip() for s in expr.split(" = "))
        return self._resolve(left, item, names) == values[right]

    def update_item(self, Key, UpdateExpression, ConditionExpression,
                    ExpressionAttributeNames, ExpressionAttributeValues):
        if self.before_update:
            self.before_update(self)
        names, values = ExpressionAttributeNames, ExpressionAttributeValues
        k = (Key["userId"], Key["recordKey"])
        item = copy.deepcopy(self.items[k])
        if not self._cond(ConditionExpression, item, names, values):
            raise _client_error("ConditionalCheckFailedException")
        assert UpdateExpression.startswith("SET ")
        for clause in UpdateExpression[4:].split(", "):
            path, val = (s.strip() for s in clause.split(" = "))
            parts = [names.get(p, p) for p in path.split(".")]
            target = item
            for p in parts[:-1]:
                if not isinstance(target.get(p), dict):
                    raise _client_error("ValidationException")
                target = target[p]
            target[parts[-1]] = copy.deepcopy(values[val])
        self.items[k] = item
        self.updates.append(Key)
        return {}

    def get(self):
        return self.items[(SUB, TICKET)]


def _ticket(**over):
    t = {
        "userId": SUB, "recordKey": TICKET, "brand": "aws-b", "status": "with_agent",
        "contactId": CID, "updatedAt": "2026-10-02T10:20:00Z",
        "escalation": {"reason": "user asked for a human", "requestedAt": "2026-10-02T10:18:00Z",
                       "sentiment": "NEGATIVE", "contactId": CID},
    }
    t.update(over)
    return t


def _event(**detail_over):
    detail = {
        "eventType": "DISCONNECTED", "contactId": CID, "channel": "CHAT",
        "instanceArn": "arn:aws:connect:us-west-2:111122223333:instance/i-1",
        "initiationMethod": "API",
        "disconnectTimestamp": "2026-10-02T10:31:07.123Z",
        "agentInfo": {"agentArn": "arn:aws:connect:us-west-2:111122223333:instance/i-1/agent/a-1",
                      "connectedToAgentTimestamp": "2026-10-02T10:22:41.000Z"},
    }
    detail.update(detail_over)
    return {"version": "0", "id": "e-1", "detail-type": "Amazon Connect Contact Event",
            "source": "aws.connect", "time": "2026-10-02T10:31:08Z", "detail": detail}


@pytest.fixture
def mod(lambda_module):
    with patch("boto3.resource") as res:
        res.return_value = MagicMock()
        module = lambda_module("support_events_index")
    module._sleep = MagicMock()
    return module


def _use(mod, table):
    mod._get_table = lambda: table
    mod._key_names = None
    return table


# --- event parsing ------------------------------------------------------------

def test_only_chat_disconnects_are_acted_on(mod):
    assert mod.parse_event(_event(eventType="CONNECTED_TO_AGENT")) is None
    assert mod.parse_event(_event(channel="VOICE")) is None
    assert mod.parse_event(_event(contactId="")) is None
    assert mod.parse_event({"detail": None}) is None
    assert mod.parse_event(None) is None


def test_channel_and_event_type_match_case_insensitively(mod):
    """One doc sample spells the channel "Voice"; the rule matches ignoring case too."""
    assert mod.parse_event(_event(channel="Chat"))[0] == CID


def test_timestamps_are_normalised_and_fall_back_to_the_event_time(mod):
    cid, ended, connected = mod.parse_event(_event())
    assert (cid, ended, connected) == (CID, "2026-10-02T10:31:07Z", "2026-10-02T10:22:41Z")
    _, ended, connected = mod.parse_event(_event(disconnectTimestamp=None, agentInfo=None))
    assert ended == "2026-10-02T10:31:08Z" and connected is None


# --- closing ------------------------------------------------------------------

def test_a_with_agent_ticket_is_closed_and_the_escalation_is_kept(mod):
    table = _use(mod, FakeTable([_ticket()]))
    out = mod.handler(_event(), None)
    assert out["result"] == "closed"
    t = table.get()
    assert t["status"] == "agent_closed"
    assert t["escalation"]["endedAt"] == "2026-10-02T10:31:07Z"
    assert t["escalation"]["connectedAt"] == "2026-10-02T10:22:41Z"
    # Fields the handoff wrote survive: the update is nested, not a map overwrite.
    assert t["escalation"]["reason"] == "user asked for a human"
    assert t["escalation"]["requestedAt"] == "2026-10-02T10:18:00Z"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", t["updatedAt"])
    assert t["updatedAt"] != "2026-10-02T10:20:00Z"


def test_the_key_comes_from_the_table_schema(mod):
    table = _use(mod, FakeTable([_ticket()]))
    mod.handler(_event(), None)
    assert table.updates == [{"userId": SUB, "recordKey": TICKET}]
    table.meta.client.describe_table.assert_called_once()


def test_an_awaiting_agent_ticket_is_closed_too(mod):
    """A flow that fails at once can disconnect before the status reaches with_agent."""
    table = _use(mod, FakeTable([_ticket(status="awaiting_agent")]))
    assert mod.handler(_event(), None)["result"] == "closed"
    assert table.get()["status"] == "agent_closed"


def test_connected_at_is_not_overwritten(mod):
    t = _ticket()
    t["escalation"]["connectedAt"] = "2026-10-02T10:22:00Z"
    table = _use(mod, FakeTable([t]))
    mod.handler(_event(), None)
    assert table.get()["escalation"]["connectedAt"] == "2026-10-02T10:22:00Z"


def test_redelivery_changes_nothing(mod):
    table = _use(mod, FakeTable([_ticket()]))
    mod.handler(_event(), None)
    first = copy.deepcopy(table.get())
    out = mod.handler(_event(disconnectTimestamp="2026-10-02T11:00:00.000Z"), None)
    assert out["result"] == "already-closed"
    assert table.get() == first
    assert len(table.updates) == 1


def test_a_missing_escalation_map_is_written_whole(mod):
    """A nested SET under a missing map is a ValidationException in DynamoDB."""
    t = _ticket()
    del t["escalation"]
    table = _use(mod, FakeTable([t]))
    assert mod.handler(_event(), None)["result"] == "closed"
    assert table.get()["escalation"] == {
        "contactId": CID, "endedAt": "2026-10-02T10:31:07Z", "connectedAt": "2026-10-02T10:22:41Z"}


def test_a_numeric_updated_at_stays_numeric(mod):
    """The brand-updatedAt GSI rejects a write whose key attribute changes type."""
    table = _use(mod, FakeTable([_ticket(updatedAt=Decimal(1759400400))]))
    mod.handler(_event(), None)
    assert isinstance(table.get()["updatedAt"], int)


# --- no-ops -------------------------------------------------------------------

def test_an_unknown_contact_is_a_logged_no_op(mod, caplog):
    table = _use(mod, FakeTable([_ticket(contactId="someone-else")]))
    with caplog.at_level(logging.INFO):
        out = mod.handler(_event(), None)
    assert out == {"result": "unknown-contact", "contactId": CID}
    assert table.updates == []
    assert f"no ticket for contact {CID}" in caplog.text
    # Bounded: the first query plus one per LOOKUP_DELAYS entry.
    assert table.queries == 1 + len(mod.LOOKUP_DELAYS)
    assert mod._sleep.call_count == len(mod.LOOKUP_DELAYS)


def test_a_ticket_that_lags_in_the_gsi_is_still_found(mod):
    table = _use(mod, FakeTable([_ticket()], gsi_lag=1))
    assert mod.handler(_event(), None)["result"] == "closed"
    assert mod._sleep.call_count == 1


def test_a_resolved_ticket_is_not_reopened_as_agent_closed(mod):
    table = _use(mod, FakeTable([_ticket(status="resolved")]))
    out = mod.handler(_event(), None)
    assert out["result"].startswith("not-in-handoff")
    assert table.get()["status"] == "resolved" and table.updates == []


def test_a_stale_gsi_entry_does_not_close_the_next_handoff(mod):
    """The GSI still lists the old contact; the row has moved on to a new one."""
    table = _use(mod, FakeTable([_ticket()]))
    table.query = lambda **kw: {"Items": [{"userId": SUB, "recordKey": TICKET, "contactId": CID}]}
    table.items[(SUB, TICKET)]["contactId"] = "new-contact"
    out = mod.handler(_event(), None)
    assert out["result"].startswith("contact-moved")
    assert table.get()["status"] == "with_agent"


def test_a_concurrent_change_wins_over_the_close(mod):
    table = _use(mod, FakeTable([_ticket()]))

    def resolve_first(t):
        t.items[(SUB, TICKET)]["status"] = "resolved"
    table.before_update = resolve_first
    assert mod.handler(_event(), None)["result"] == "changed-concurrently"
    assert table.get()["status"] == "resolved"


def test_an_unexpected_dynamodb_error_propagates_for_a_retry(mod):
    table = _use(mod, FakeTable([_ticket()]))

    def throttle(_t):
        raise _client_error("ProvisionedThroughputExceededException")
    table.before_update = throttle
    with pytest.raises(ClientError):
        mod.handler(_event(), None)


def test_handoff_states_match_the_shared_ticket_model(mod):
    """The states this Lambda closes from are exactly those shared/support_model.py
    allows to move to agent_closed; the two must not drift apart."""
    import importlib.util
    import os
    path = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..",
                        "shared", "support_model.py")
    spec = importlib.util.spec_from_file_location("support_model_for_events", path)
    sm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sm)
    allowed = {s for s, nxt in sm.TRANSITIONS.items() if sm.STATUS_AGENT_CLOSED in nxt}
    assert set(mod.HANDOFF_STATES) == allowed
    assert mod.CLOSED == sm.STATUS_AGENT_CLOSED
    assert mod.CONTACT_INDEX == sm.CONTACT_INDEX


def test_ignored_events_never_touch_the_table(mod):
    table = _use(mod, FakeTable([_ticket()]))
    assert mod.handler(_event(eventType="QUEUED"), None) == {"result": "ignored"}
    assert table.queries == 0
