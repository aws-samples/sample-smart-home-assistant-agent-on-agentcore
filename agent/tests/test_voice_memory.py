"""The voice runtime's memory: what it recalls at session start, how it writes turns.

Until 2026-10-03 voice neither read nor wrote memory on this deployment (its env
had no memory id and its role no memory action; see scripts/runtime_inbound.py),
and the code it would have written with produced events the text agent could not
restore (agent/memory/converter.py, point 3).
"""
import json

from .test_voice_scoped_tools import vs


class FakeMemory:
    def __init__(self, household=(), preferences=()):
        self.household = list(household)
        self.preferences = list(preferences)
        self.events = []

    def list_memory_records(self, *, memoryId, namespace, maxResults):
        assert namespace.endswith("/household")
        return {"memoryRecordSummaries": [{"content": {"text": t}, "createdAt": f"2026-10-0{i}"}
                                          for i, t in enumerate(self.household, 1)]}

    def retrieve_memory_records(self, *, memoryId, namespace, searchCriteria):
        texts = self.preferences if namespace.endswith("/preferences") else []
        return {"memoryRecordSummaries": [{"content": {"text": t}, "score": 0.4} for t in texts]}

    def create_event(self, **kw):
        self.events.append(kw)


def _wire(monkeypatch, fake):
    monkeypatch.setattr(vs, "_TEXT_MEMORY_ID", "mem-1")
    monkeypatch.setattr(vs, "_get_memory_client", lambda: fake)


def test_a_voice_session_starts_with_the_household_profile_in_its_prompt(monkeypatch):
    fake = FakeMemory(household=["用户把客厅灯带（living-strip-1）叫作彩虹"],
                      preferences=['{"context": "c", "preference": "看书时暖白光30%"}'])
    _wire(monkeypatch, fake)
    block = vs.recall_for_voice("aws-a_sub-1")
    assert block.startswith("\n\nMEMORY. ")
    assert "叫作彩虹" in block and "看书时暖白光30%" in block
    assert "Never say you have no memory" in block


def test_the_voice_block_is_capped_below_the_text_one(monkeypatch):
    fake = FakeMemory(household=[f"fact {i} " + "x" * 200 for i in range(12)])
    _wire(monkeypatch, fake)
    block = vs.recall_for_voice("aws-a_sub-1")
    assert len(block) <= vs._memory_recall.VOICE_BLOCK_CHARS + 80


def test_no_memory_id_or_no_actor_recalls_nothing(monkeypatch):
    fake = FakeMemory(household=["x"])
    _wire(monkeypatch, fake)
    assert vs.recall_for_voice("") == ""
    monkeypatch.setattr(vs, "_TEXT_MEMORY_ID", "")
    assert vs.recall_for_voice("aws-a_sub-1") == ""


def test_a_failing_recall_never_breaks_the_session(monkeypatch):
    class Broken(FakeMemory):
        def list_memory_records(self, **kw):
            raise RuntimeError("AccessDenied")

        def retrieve_memory_records(self, **kw):
            raise RuntimeError("AccessDenied")

    _wire(monkeypatch, Broken())
    assert vs.recall_for_voice("aws-a_sub-1") == ""


def test_a_voice_turn_is_written_in_the_envelope_the_text_restore_reads(monkeypatch):
    fake = FakeMemory()
    _wire(monkeypatch, fake)
    vs.persist_voice_transcript(actor_id="aws-a_sub-1", role="user", text=" 我晚上看书喜欢暖光 ")
    [ev] = fake.events
    conv = ev["payload"][0]["conversational"]
    assert conv["role"] == "USER"
    doc = json.loads(conv["content"]["text"])
    assert doc["message"] == {"role": "user", "content": [{"text": "我晚上看书喜欢暖光"}]}
    assert "\\u" not in conv["content"]["text"]

    from memory.converter import SmartHomeMemoryConverter
    [back] = SmartHomeMemoryConverter.events_to_messages([{"payload": ev["payload"]}])
    assert back.message == doc["message"]
