"""Every turn is attributed to its brand: on the session row, and on the request span.

The dashboard totals tokens per brand by joining the spans' `session.id` to the
sessions table, so a session row without `brand` is a turn the brand's budget never
sees. The span attributes make the same facts readable on a trace directly.
"""
import importlib.util
import os
from unittest.mock import MagicMock

import pytest

from .test_voice_scoped_tools import vs

_AGENT_PY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "agent.py")


class _Table:
    def __init__(self):
        self.updates = []

    def update_item(self, **kwargs):
        self.updates.append(kwargs)
        return {}


def _written(update):
    """The attributes one update_item SETs, by name."""
    names = update["ExpressionAttributeNames"]
    values = update["ExpressionAttributeValues"]
    sets = update["UpdateExpression"].split("SET ", 1)[1]
    out = {}
    for clause in sets.split(", "):
        attr, _, expr = clause.partition(" = ")
        attr = names.get(attr, attr)
        out[attr] = values.get(expr.strip(), expr.strip())
    return out


@pytest.fixture
def agent_mod(monkeypatch):
    spec = importlib.util.spec_from_file_location("agent_script_attribution", _AGENT_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    table = _Table()
    resource = MagicMock()
    resource.Table.return_value = table
    monkeypatch.setattr(mod, "_get_dynamodb", lambda: resource)
    monkeypatch.setattr(mod, "RUNTIME_SESSIONS_TABLE_NAME", "smarthome-runtime-sessions")
    mod._test_table = table
    return mod


@pytest.fixture
def tagged(monkeypatch):
    import usage_span
    calls = []
    monkeypatch.setattr(usage_span, "tag_current_span",
                        lambda **kw: calls.append(kw) or True)
    return calls


def test_the_text_session_row_records_the_brand(agent_mod, tagged):
    agent_mod._record_session("sub-1", "s" * 40, email="u@x", brand="aws-b")
    row = _written(agent_mod._test_table.updates[0])
    assert agent_mod._test_table.updates[0]["Key"] == {
        "userId": "sub-1", "sessionKey": "text#" + "s" * 40}
    assert row["brand"] == "aws-b"
    assert row["email"] == "u@x"
    assert row["kind"] == "text"


def test_a_caller_with_no_brand_writes_no_empty_brand(agent_mod, tagged):
    """"" would read as a brand; absent sends the dashboard to the binding."""
    agent_mod._record_session("sub-1", "s" * 40, email="u@x", brand="")
    assert "brand" not in _written(agent_mod._test_table.updates[0])


def test_the_text_request_span_is_tagged_with_sub_and_brand(agent_mod, tagged):
    agent_mod._record_session("sub-1", "s" * 40, email="u@x", brand="aws-a")
    assert tagged == [{"sub": "sub-1", "brand": "aws-a"}]


def test_the_span_is_tagged_even_without_a_sessions_table(agent_mod, tagged, monkeypatch):
    monkeypatch.setattr(agent_mod, "RUNTIME_SESSIONS_TABLE_NAME", "")
    agent_mod._record_session("sub-1", "s" * 40, brand="aws-a")
    assert tagged and not agent_mod._test_table.updates


def test_a_failing_span_tag_still_records_the_session(agent_mod, monkeypatch):
    import usage_span

    def boom(**_kw):
        raise RuntimeError("otel broke")

    monkeypatch.setattr(usage_span, "tag_current_span", boom)
    agent_mod._record_session("sub-1", "s" * 40, brand="aws-a")
    assert _written(agent_mod._test_table.updates[0])["brand"] == "aws-a"


def test_a_turn_passes_the_verified_brand_to_the_session_row(agent_mod, monkeypatch):
    """The brand is the token's claim (conftest: aws-a), never the body's."""
    recorded = {}
    monkeypatch.setattr(agent_mod, "create_agent", lambda **kw: (lambda p: "ok"))
    monkeypatch.setattr(agent_mod, "get_memory_session_manager", lambda *a: None)
    monkeypatch.setattr(agent_mod, "SKILLS_TABLE_NAME", "")
    monkeypatch.setattr(agent_mod, "GATEWAY_URL", "")
    monkeypatch.setattr(agent_mod, "_record_session",
                        lambda key, sid, email="", brand="": recorded.update(
                            key=key, brand=brand))
    ctx = MagicMock()
    ctx.session_id = "s" * 40
    ctx.request_headers = {}
    out = agent_mod.handle_invocation({"prompt": "hi", "brand": "aws-b"}, ctx)
    assert out["status"] == "success", out
    assert recorded == {"key": "sub-test", "brand": "aws-a"}


def test_the_voice_session_row_records_the_brand(monkeypatch, tagged):
    table = _Table()
    resource = MagicMock()
    resource.Table.return_value = table
    monkeypatch.setattr(vs, "_get_dynamodb", lambda: resource)
    monkeypatch.setattr(vs, "RUNTIME_SESSIONS_TABLE_NAME", "smarthome-runtime-sessions")
    vs._record_voice_session("sub-1", "v" * 40, email="u@x", brand="aws-b")
    row = _written(table.updates[0])
    assert table.updates[0]["Key"]["sessionKey"] == "voice#" + "v" * 40
    assert row["brand"] == "aws-b" and row["kind"] == "voice"
    assert tagged == [{"sub": "sub-1", "brand": "aws-b"}]


def test_a_voice_caller_with_no_brand_writes_no_empty_brand(monkeypatch, tagged):
    table = _Table()
    resource = MagicMock()
    resource.Table.return_value = table
    monkeypatch.setattr(vs, "_get_dynamodb", lambda: resource)
    monkeypatch.setattr(vs, "RUNTIME_SESSIONS_TABLE_NAME", "smarthome-runtime-sessions")
    vs._record_voice_session("sub-1", "v" * 40, email="u@x")
    assert "brand" not in _written(table.updates[0])
