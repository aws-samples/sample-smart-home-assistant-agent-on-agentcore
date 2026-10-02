"""The orchestrator reads prompts, skills, skill policy and the model in three
layers: platform (`__global__`), brand (`__brand_<id>__`), user (the sub).

Driven through the real loaders in agent.py against an in-memory table; only the
model is stubbed.
"""
import importlib.util
import os
from unittest.mock import MagicMock

import pytest

import caller
import session_guard

_AGENT_PY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "agent.py")


class _FakeTable:
    def __init__(self, rows):
        self.rows = rows  # {(userId, skillName): item}
        self.read_keys = []

    def query(self, KeyConditionExpression=None, **_kw):  # noqa: N803
        wanted = KeyConditionExpression._values[1]
        self.read_keys.append(wanted)
        return {"Items": [dict(v, userId=u, skillName=s)
                          for (u, s), v in self.rows.items() if u == wanted]}

    def get_item(self, Key=None, **_kw):  # noqa: N803
        self.read_keys.append(Key["userId"])
        item = self.rows.get((Key["userId"], Key["skillName"]))
        return {"Item": dict(item, **Key)} if item else {}


def _skill(desc):
    return {"description": desc, "instructions": desc}


def _load(monkeypatch, rows):
    spec = importlib.util.spec_from_file_location("agent_script_brand_layers", _AGENT_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    table = _FakeTable(rows)
    resource = MagicMock()
    resource.Table.return_value = table
    monkeypatch.setattr(mod, "_get_dynamodb", lambda: resource)
    monkeypatch.setattr(mod, "SKILLS_TABLE_NAME", "smarthome-skills-test")
    monkeypatch.delenv("ENABLE_BUNDLE_HOOK", raising=False)
    mod._test_table = table
    return mod


def _names(skills):
    return {s.name for s in skills}


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

def test_the_brand_persona_is_appended_between_platform_and_user(monkeypatch):
    mod = _load(monkeypatch, {
        ("__global__", "__prompt_text__"): {"promptBody": "PLATFORM"},
        ("__brand_aws-a__", "__prompt_text__"): {"promptBody": "You are AWS-A's butler."},
        ("__brand_aws-b__", "__prompt_text__"): {"promptBody": "You are AWS-B's Bee."},
        ("sub-1", "__prompt_text__"): {"promptBody": "Call me Sam."},
    })
    assert mod.load_system_prompt("sub-1", "text", brand="aws-a") == \
        "PLATFORM\n\nYou are AWS-A's butler.\n\nCall me Sam."
    assert "__brand_aws-b__" not in mod._test_table.read_keys


def test_an_addendum_alone_never_replaces_the_factory_prompt(monkeypatch):
    """The bug the brand layer would have made routine.

    A user (or now brand) row with no platform row used to come back on its own,
    so the agent ran with a one-line addendum as its whole system prompt and lost
    every scope and routing rule.
    """
    mod = _load(monkeypatch, {
        ("__brand_aws-b__", "__prompt_text__"): {"promptBody": "You are AWS-B's Bee."},
        ("sub-2", "__prompt_text__"): {"promptBody": "Call me Kim."},
    })
    out = mod.load_system_prompt("sub-2", "text", brand="aws-b")
    assert out.startswith(mod.SYSTEM_PROMPT)
    assert out.endswith("You are AWS-B's Bee.\n\nCall me Kim.")


def test_voice_layers_on_its_own_factory_prompt(monkeypatch):
    mod = _load(monkeypatch, {
        ("__brand_aws-b__", "__prompt_voice__"): {"promptBody": "Speak as Bee."},
    })
    assert mod.load_system_prompt("sub-2", "voice", brand="aws-b",
                                  factory="VOICE FACTORY") == "VOICE FACTORY\n\nSpeak as Bee."


def test_no_row_in_any_layer_keeps_the_callers_default(monkeypatch):
    mod = _load(monkeypatch, {})
    assert mod.load_system_prompt("sub-1", "text", brand="aws-a") is None


def test_no_brand_claim_reads_no_brand_prompt(monkeypatch):
    mod = _load(monkeypatch, {
        ("__brand_aws-a__", "__prompt_text__"): {"promptBody": "AWS-A persona"},
    })
    assert mod.load_system_prompt("sub-1", "text", brand="") is None
    assert not any(k.startswith("__brand_") for k in mod._test_table.read_keys)


# ---------------------------------------------------------------------------
# Skills and skill policy
# ---------------------------------------------------------------------------

def _skill_rows():
    return {
        ("__global__", "weather-lookup"): _skill("platform weather"),
        ("__global__", "browser-use"): _skill("platform browser"),
        ("__global__", "__settings__"): {"modelId": "platform-model"},
        ("__brand_aws-a__", "aftersales"): _skill("AWS-A after-sales"),
        ("__brand_aws-a__", "weather-lookup"): _skill("AWS-A weather"),
        ("__brand_aws-b__", "bee-tips"): _skill("AWS-B tips"),
        ("__brand_aws-b__", "__skill_policy__"): {"disabledSkills": ["browser-use"]},
        ("sub-b", "__skill_policy__"): {"disabledSkills": ["weather-lookup"]},
    }


def test_a_user_gets_platform_and_their_own_brands_skills_only(monkeypatch):
    mod = _load(monkeypatch, _skill_rows())
    a = mod.load_skills_from_dynamodb("sub-a", brand="aws-a")
    assert _names(a) == {"weather-lookup", "browser-use", "aftersales"}
    # The brand's same-named skill replaces the platform one.
    assert {s.name: s.description for s in a}["weather-lookup"] == "AWS-A weather"


def test_reserved_rows_are_not_skills(monkeypatch):
    mod = _load(monkeypatch, _skill_rows())
    names = _names(mod.load_skills_from_dynamodb("sub-a", brand="aws-a"))
    assert not any(n.startswith("__") for n in names)


def test_a_brand_disables_a_platform_skill_for_all_its_users(monkeypatch):
    mod = _load(monkeypatch, _skill_rows())
    b = _names(mod.load_skills_from_dynamodb("sub-b", brand="aws-b"))
    # browser-use by the brand, weather-lookup by the user's own row.
    assert b == {"bee-tips"}
    other = _names(mod.load_skills_from_dynamodb("sub-c", brand="aws-b"))
    assert other == {"weather-lookup", "bee-tips"}
    # The other brand keeps it.
    assert "browser-use" in _names(mod.load_skills_from_dynamodb("sub-a", brand="aws-a"))


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------

def test_the_model_is_the_most_specific_layer_that_sets_one(monkeypatch):
    rows = {
        ("__global__", "__settings__"): {"modelId": "platform-model"},
        ("__brand_aws-a__", "__settings__"): {"modelId": "aws-a-model"},
        ("sub-x", "__settings__"): {"modelId": "user-model"},
    }
    mod = _load(monkeypatch, rows)
    assert mod.load_user_settings("sub-x", brand="aws-a")["modelId"] == "user-model"
    assert mod.load_user_settings("sub-y", brand="aws-a")["modelId"] == "aws-a-model"
    assert mod.load_user_settings("sub-y", brand="aws-b")["modelId"] == "platform-model"


# ---------------------------------------------------------------------------
# One real turn: the brand comes from the verified token
# ---------------------------------------------------------------------------

def test_a_turn_builds_the_agent_from_the_tokens_brand(monkeypatch):
    rows = dict(_skill_rows())
    rows[("__brand_aws-b__", "__prompt_text__")] = {"promptBody": "You are AWS-B's Bee."}
    rows[("__brand_aws-b__", "__settings__")] = {"modelId": "aws-b-model"}
    mod = _load(monkeypatch, rows)
    monkeypatch.setattr(mod, "GATEWAY_URL", "")
    monkeypatch.setattr(caller, "verified_caller", lambda headers: caller.Caller(
        sub="sub-c", email="c@example.com",
        claims={"sub": "sub-c", "email": "c@example.com", "brand": "aws-b"}, token="tok"))
    monkeypatch.setattr(session_guard, "claim", lambda s: True)
    built = {}
    monkeypatch.setattr(mod, "create_agent", lambda **kw: built.update(kw) or (lambda p: "ok"))
    monkeypatch.setattr(mod, "get_memory_session_manager", lambda sid, actor: None)
    monkeypatch.setattr(mod, "_record_session", lambda *a, **kw: None)
    ctx = MagicMock()
    ctx.session_id = "s" * 40
    ctx.request_headers = {}
    # The body names another brand; only the token counts.
    out = mod.handle_invocation({"prompt": "hi", "brand": "aws-a"}, ctx)
    assert out["status"] == "success", out
    assert built["model_id"] == "aws-b-model"
    assert built["system_prompt"].endswith("You are AWS-B's Bee.")
    assert "aftersales" not in {s.name for s in built["skills"]}


def test_the_vision_model_resolves_on_its_own(monkeypatch):
    """A row that sets only `visionModelId` is honoured, and the text and vision
    choices can come from different layers."""
    rows = {
        ("__global__", "__settings__"): {"modelId": "platform-model",
                                         "visionModelId": "platform-vision"},
        ("sub-v", "__settings__"): {"visionModelId": "user-vision"},
    }
    mod = _load(monkeypatch, rows)
    got = mod.load_user_settings("sub-v", brand="aws-a")
    assert got["modelId"] == "platform-model"
    assert got["visionModelId"] == "user-vision"
    assert mod.load_user_settings("sub-w", brand="aws-a")["visionModelId"] == "platform-vision"
