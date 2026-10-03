"""GET /memories/{actorId}: every user-scoped strategy's records are listed.

The household profile is the custom strategy (scripts/setup-memory-strategies.py).
A namespace this route forgets is invisible in the console while the agents keep
reading it, which is the opposite of what an administrator reviewing a user's
memory needs.
"""
import json
from unittest.mock import patch

import index


class FakeAgentCore:
    def __init__(self, by_namespace):
        self.by_namespace = by_namespace
        self.asked = []

    def list_memory_records(self, *, memoryId, namespace, maxResults, nextToken=None):
        self.asked.append(namespace)
        return {"memoryRecordSummaries": [
            {"memoryRecordId": f"r-{i}", "content": {"text": t}, "memoryStrategyId": "s",
             "createdAt": f"2026-10-03T0{i}:00:00Z"}
            for i, t in enumerate(self.by_namespace.get(namespace, []))]}


def test_the_household_profile_is_listed_with_the_built_in_kinds():
    fake = FakeAgentCore({"/users/aws-a_s1/household": ["用户把客厅灯带叫作彩虹"],
                          "/users/aws-a_s1/facts": ["fact"]})
    with patch.object(index, "MEMORY_ID", "mem-1"), patch.object(index, "agentcore_client", fake), \
            patch.object(index, "EPISODIC_STRATEGY_ID", ""):
        resp = index.get_memory_records({"pathParameters": {"actorId": "aws-a_s1"}})
    body = json.loads(resp["body"])
    assert {r["type"] for r in body["records"]} == {"household", "facts"}
    assert "/users/aws-a_s1/household" in fake.asked
    assert "/users/aws-a_s1/preferences" in fake.asked
