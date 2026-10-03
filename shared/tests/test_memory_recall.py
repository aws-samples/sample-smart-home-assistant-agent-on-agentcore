"""shared/memory_recall.py: which records reach a model, and how they read.

The numbers these tests pin (rank cut, floor, caps) come from
scripts/measure-memory-recall.py; see the module docstring for what was measured.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import memory_recall as mr  # noqa: E402


def rec(text, score=None, created="2026-10-03T00:00:00Z"):
    r = {"content": {"text": text}, "createdAt": created}
    if score is not None:
        r["score"] = score
    return r


# --- namespaces -------------------------------------------------------------

def test_namespaces_cover_every_strategy_and_skip_episodes_without_an_id():
    ns = mr.namespaces("aws-a_s1", "mem-aws-a_s1")
    assert ns == {
        "preferences": "/users/aws-a_s1/preferences",
        "facts": "/users/aws-a_s1/facts",
        "summary": "/summaries/aws-a_s1/mem-aws-a_s1",
        "household": "/users/aws-a_s1/household",
    }
    with_ep = mr.namespaces("a", "s", episodic_strategy_id="Ep-1")
    assert with_ep["episodes"] == "/strategy/Ep-1/actor/a/"


def test_every_kind_has_a_spec_and_only_the_household_is_listed():
    assert set(mr.KIND_BY_KEY) == {"household", "preferences", "facts", "episodes", "summary"}
    assert [k.key for k in mr.KINDS if k.listed] == ["household"]


# --- record_text ------------------------------------------------------------

def test_a_preference_record_renders_as_its_preference_only():
    raw = json.dumps({"context": "用户说晚上看书喜欢暖光", "preference": "看书时暖白光 30%",
                      "categories": ["灯光"]}, ensure_ascii=False)
    assert mr.record_text("preferences", raw) == "看书时暖白光 30%"


def test_an_episode_renders_as_its_situation_and_outcome_not_its_turn_log():
    raw = json.dumps({"situation": "The user asked when to replace the filter.",
                      "assessment": "No", "turns": [{"action": "x" * 5000}]})
    out = mr.record_text("episodes", raw)
    assert out == "The user asked when to replace the filter. (it did not work)"


def test_a_reflection_record_renders_as_its_title():
    raw = json.dumps({"title": "Graceful fallback when a service is down", "use_cases": "..."})
    assert mr.record_text("episodes", raw) == "Graceful fallback when a service is down"


def test_summary_topics_collapse_to_name_and_text():
    raw = ('<topic name="控制客厅风扇">\n用户请求打开客厅风扇并调至2档。\n</topic>\n'
           '<topic name="自我介绍">\n助手自我介绍为小A。\n</topic>')
    assert mr.record_text("summary", raw) == "控制客厅风扇: 用户请求打开客厅风扇并调至2档。; 自我介绍: 助手自我介绍为小A。"


def test_records_are_one_line_and_capped():
    out = mr.record_text("facts", "a\n\n b " + "x" * 1000)
    assert "\n" not in out
    assert len(out) == mr.RECORD_CHARS and out.endswith("…")


def test_malformed_json_falls_back_to_the_text():
    assert mr.record_text("preferences", "{not json") == "{not json"


# --- select -----------------------------------------------------------------

def test_searched_kinds_keep_the_top_k_by_rank_above_the_floor():
    records = [rec("low", 0.29), rec("third", 0.36), rec("first", 0.48),
               rec("second", 0.41), rec("fourth", 0.35)]
    assert mr.select("facts", records) == ["first", "second", "third"]


def test_the_cli_template_floor_would_have_dropped_what_was_needed():
    """The 2026-10-02 incident: the fact scored 0.47 and the 0.5 floor dropped it."""
    assert mr.select("facts", [rec("用户把风扇调到2档", 0.47)]) == ["用户把风扇调到2档"]


def test_the_listed_kind_ignores_scores_and_keeps_the_newest():
    records = [rec(f"r{i}", created=f"2026-10-0{i}T00:00:00Z") for i in range(1, 10)]
    records += [rec(f"s{i}", created=f"2026-09-1{i}T00:00:00Z") for i in range(0, 9)]
    got = mr.select("household", records)
    assert len(got) == mr.KIND_BY_KEY["household"].top_k
    assert got[:3] == ["r9", "r8", "r7"]


def test_duplicates_are_shown_once():
    assert mr.select("facts", [rec("same", 0.5), rec("same", 0.45), rec("other", 0.4)]) == ["same", "other"]


# --- render -----------------------------------------------------------------

def test_render_puts_the_header_first_and_sections_in_kind_order():
    out = mr.render({"facts": ["f1"], "household": ["h1"], "summary": ["s1"]})
    lines = out.split("\n")
    assert lines[0] == mr.HEADER
    assert lines[1:] == ["Household profile:", "- h1", "Facts:", "- f1",
                         "Earlier in this conversation:", "- s1"]


def test_the_header_says_who_wrote_it_and_that_device_state_is_stale():
    """What fixed "I have no memory" (scripts/measure-memory-use.py): the block
    explains itself, so it works even under a prompt override without the rule."""
    assert "the user did not write it" in mr.HEADER
    assert "device state in it is out of date" in mr.HEADER


def test_nothing_to_show_renders_nothing():
    assert mr.render({}) == ""
    assert mr.render({"facts": []}) == ""


def test_render_stays_under_the_limit_and_drops_the_least_specific_first():
    by_kind = {"household": ["h" * 100] * 3, "summary": ["s" * 100] * 3}
    out = mr.render(by_kind, limit=len(mr.HEADER) + 380)
    assert len(out) <= len(mr.HEADER) + 380
    assert out.count("- h") == 3
    assert "Earlier in this conversation" not in out or out.count("- s") < 3


# --- recall -----------------------------------------------------------------

class FakeClient:
    def __init__(self, by_namespace, fail=()):
        self.by_namespace = by_namespace
        self.fail = set(fail)
        self.calls = []

    def _hits(self, namespace):
        if namespace in self.fail:
            raise RuntimeError("AccessDenied")
        return {"memoryRecordSummaries": self.by_namespace.get(namespace, [])}

    def list_memory_records(self, *, memoryId, namespace, maxResults):
        self.calls.append(("list", namespace))
        return self._hits(namespace)

    def retrieve_memory_records(self, *, memoryId, namespace, searchCriteria):
        self.calls.append(("retrieve", namespace, searchCriteria["searchQuery"], searchCriteria["topK"]))
        return self._hits(namespace)


def test_recall_lists_the_profile_and_searches_the_rest_with_topk_10():
    ns = mr.namespaces("a", "s")
    client = FakeClient({ns["household"]: [rec("用户把客厅灯带叫作彩虹")],
                         ns["facts"]: [rec("fact", 0.4)]})
    out = mr.recall(client, "mem", ns, "把彩虹打开")
    assert out["household"] == ["用户把客厅灯带叫作彩虹"]
    assert out["facts"] == ["fact"]
    assert ("list", ns["household"]) in client.calls
    assert ("retrieve", ns["facts"], "把彩虹打开", 10) in client.calls


def test_one_failing_namespace_does_not_cost_the_others():
    ns = mr.namespaces("a", "s")
    client = FakeClient({ns["household"]: [rec("h")]}, fail=[ns["facts"]])
    out = mr.recall(client, "mem", ns, "q")
    assert out["facts"] == [] and out["household"] == ["h"]


def test_kinds_restricts_what_is_fetched():
    ns = mr.namespaces("a", "s")
    client = FakeClient({})
    mr.recall(client, "mem", ns, "q", kinds=("household", "preferences"))
    assert {c[1] for c in client.calls} == {ns["household"], ns["preferences"]}


def test_an_empty_query_still_lists_the_profile_but_searches_nothing():
    ns = mr.namespaces("a", "s")
    client = FakeClient({ns["household"]: [rec("h")]})
    out = mr.recall(client, "mem", ns, "  ")
    assert out["household"] == ["h"]
    assert [c for c in client.calls if c[0] == "retrieve"] == []
