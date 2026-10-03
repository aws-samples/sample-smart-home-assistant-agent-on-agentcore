"""agent/memory/converter.py and the session manager's recall hook.

The converter decides what Memory's extraction reads and what the next turn's
restore can parse; both failures it fixes were silent (see its module docstring).
"""
import json

from bedrock_agentcore.memory.integrations.strands.bedrock_converter import (
    AgentCoreMemoryConverter,
)
from strands.types.session import SessionMessage

from memory import session as session_mod
from memory.converter import SmartHomeMemoryConverter, payload_role

C = SmartHomeMemoryConverter


def sm(message):
    return SessionMessage.from_message(message, 0)


def conv_event(text, role):
    return {"payload": [{"conversational": {"content": {"text": text}, "role": role}}]}


TOOL_RESULT = {"role": "user", "content": [{"toolResult": {
    "toolUseId": "t1", "status": "success",
    "content": [{"text": '{"devices": [{"deviceId": "living-strip-1", "power": "22W"}]}'}]}}]}


def test_a_tool_result_is_written_as_the_tool_not_the_user():
    """The SDK keeps Converse's user role, and Memory's extraction then stored
    device inventories as facts about the user."""
    [(text, role)] = C.message_to_payload(sm(TOOL_RESULT))
    assert role == "tool"
    [(_t, sdk_role)] = AgentCoreMemoryConverter.message_to_payload(sm(TOOL_RESULT))
    assert sdk_role == "user"


def test_user_and_assistant_text_keep_their_roles():
    assert payload_role({"role": "user", "content": [{"text": "hi"}]}) == "user"
    assert payload_role({"role": "assistant", "content": [{"toolUse": {"toolUseId": "t", "name": "x", "input": {}}}]}) == "assistant"


def test_chinese_is_stored_as_utf8_and_reads_back_identically():
    msg = {"role": "user", "content": [{"text": "把客厅灯带调成暖白光30%"}]}
    [(text, _r)] = C.message_to_payload(sm(msg))
    assert "暖白光" in text and "\\u" not in text
    [(sdk_text, _r)] = AgentCoreMemoryConverter.message_to_payload(sm(msg))
    assert len(text) < len(sdk_text)
    [back] = C.events_to_messages([conv_event(text, "USER")])
    assert back.message == msg


def test_a_tool_role_event_restores_as_the_tool_result_it_was():
    [(text, role)] = C.message_to_payload(sm(TOOL_RESULT))
    [back] = C.events_to_messages([conv_event(text, role.upper())])
    assert back.message == TOOL_RESULT


def test_a_bare_string_event_no_longer_empties_the_history():
    """Voice used to write plain strings. The SDK's restore json.loads every event,
    so one of them raised and the user's whole text history came back empty."""
    old = [conv_event(json.dumps({"message": {"role": "user", "content": [{"text": "打开风扇"}]},
                                  "message_id": 0}), "USER"),
           conv_event("我晚上看书喜欢暖光", "USER"),
           conv_event("好的，记住了", "ASSISTANT")]
    events = list(reversed(old))  # list_events is newest first
    try:
        AgentCoreMemoryConverter.events_to_messages(events)
        raised = False
    except ValueError:
        raised = True
    assert raised, "the SDK converter is expected to choke on a bare string"
    got = C.events_to_messages(events)
    assert [m.message for m in got] == [
        {"role": "user", "content": [{"text": "打开风扇"}]},
        {"role": "user", "content": [{"text": "我晚上看书喜欢暖光"}]},
        {"role": "assistant", "content": [{"text": "好的，记住了"}]},
    ]


def test_empty_events_and_blobs_follow_the_base_rules():
    blob = {"payload": [{"blob": json.dumps({"agent_id": "default", "state": {}})}]}
    assert C.events_to_messages([conv_event("   ", "USER"), blob]) == []


# --- the recall hook ----------------------------------------------------------

class _Event:
    def __init__(self, messages):
        self.agent = type("A", (), {"messages": messages})()


def _manager(monkeypatch, by_kind):
    calls = []

    def fake_recall(client, memory_id, ns, query, **kw):
        calls.append(query)
        return by_kind

    monkeypatch.setattr(session_mod._memory_recall, "recall", fake_recall)
    mgr = session_mod.SmartHomeMemorySessionManager.__new__(session_mod.SmartHomeMemorySessionManager)
    mgr.memory_client = type("M", (), {"gmdp_client": object()})()
    mgr.config = type("Cfg", (), {"memory_id": "mem", "context_tag": "user_context"})()
    mgr._namespaces = {"household": "/users/a/household"}
    return mgr, calls


def test_the_block_is_prepended_to_the_user_turn_so_the_words_stay_last(monkeypatch):
    mgr, calls = _manager(monkeypatch, {"household": ["用户把客厅灯带叫作彩虹"]})
    messages = [{"role": "user", "content": [{"text": "把彩虹打开"}]}]
    mgr.retrieve_customer_context(_Event(messages))
    assert calls == ["把彩虹打开"]
    first, last = messages[0]["content"]
    assert first["text"].startswith("<user_context>") and "彩虹" in first["text"]
    assert last == {"text": "把彩虹打开"}


def test_a_tool_result_turn_recalls_nothing(monkeypatch):
    mgr, calls = _manager(monkeypatch, {"household": ["x"]})
    messages = [dict(TOOL_RESULT, content=list(TOOL_RESULT["content"]))]
    mgr.retrieve_customer_context(_Event(messages))
    assert calls == [] and len(messages[0]["content"]) == 1


def test_nothing_remembered_adds_no_block(monkeypatch):
    mgr, _calls = _manager(monkeypatch, {})
    messages = [{"role": "user", "content": [{"text": "hi"}]}]
    mgr.retrieve_customer_context(_Event(messages))
    assert messages[0]["content"] == [{"text": "hi"}]


def test_the_manager_writes_with_our_converter(monkeypatch):
    seen = {}

    def fake_base_init(self, config, region, **kw):  # the SDK's init calls AWS
        seen.update(kw, config=config)

    monkeypatch.setattr(session_mod.AgentCoreMemorySessionManager, "__init__", fake_base_init)
    monkeypatch.setattr(session_mod, "MEMORY_ID", "mem-1")
    mgr = session_mod.get_memory_session_manager("user-session-x-1", "aws-a_sub-1")
    assert isinstance(mgr, session_mod.SmartHomeMemorySessionManager)
    assert seen["converter"] is SmartHomeMemoryConverter
    assert seen["config"].retrieval_config == {}
    assert mgr._namespaces["household"] == "/users/aws-a_sub-1/household"
