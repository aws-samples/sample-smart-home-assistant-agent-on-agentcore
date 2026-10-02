"""Per-user DynamoDB rows are read by the caller's Cognito sub, never the email.

Several brands share one user pool, and a brand that federates its own IdP can
produce a user with the SAME email as another brand's user. Keyed by email, the two
would share skills, settings, prompts and sub-agent grants. So every per-user row
the agent reads is keyed by `Caller.user_key` (the sub) and only AgentCore Memory
is keyed by `{brand}_{sub}` (`Caller.actor_id`), never by the email.

These tests drive the real loaders and the real `invoke_agent` against an in-memory
table; only the model (`create_agent`) and Memory are stubbed.
"""
import importlib.util
import os
from unittest.mock import MagicMock

import pytest

import caller
import session_guard

_AGENT_PY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "agent.py")

SHARED_EMAIL = "same@example.com"


class _FakeTable:
    """`query` by partition and `get_item` by full key, over a dict of rows."""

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


def _rows():
    def skill(desc):
        return {"description": desc, "instructions": desc}

    return {
        ("__global__", "weather-lookup"): skill("global skill"),
        ("__global__", "__settings__"): {"modelId": "global-model"},
        ("__global__", "__prompt_text__"): {"promptBody": "GLOBAL PROMPT"},
        # Two users of different brands, one email, two subs.
        ("sub-a", "alpha-skill"): skill("only A has this"),
        ("sub-a", "__settings__"): {"modelId": "model-a"},
        ("sub-a", "__prompt_text__"): {"promptBody": "A's addendum"},
        ("sub-a", "__skill_policy__"): {"disabledSkills": ["weather-lookup"]},
        ("sub-b", "beta-skill"): skill("only B has this"),
        ("sub-b", "__settings__"): {"modelId": "model-b"},
        ("sub-b", "__prompt_text__"): {"promptBody": "B's addendum"},
        # A legacy email-keyed row. Nobody may read it any more: it is exactly the
        # row the two users above would have shared.
        (SHARED_EMAIL, "leaked-skill"): skill("shared by email"),
        (SHARED_EMAIL, "__settings__"): {"modelId": "model-leaked"},
        (SHARED_EMAIL, "__prompt_text__"): {"promptBody": "LEAKED"},
        (SHARED_EMAIL, "__skill_policy__"): {"disabledSkills": ["alpha-skill"]},
    }


@pytest.fixture
def agent_mod(monkeypatch):
    spec = importlib.util.spec_from_file_location("agent_script_user_key", _AGENT_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    table = _FakeTable(_rows())
    resource = MagicMock()
    resource.Table.return_value = table
    monkeypatch.setattr(mod, "_get_dynamodb", lambda: resource)
    monkeypatch.setattr(mod, "SKILLS_TABLE_NAME", "smarthome-skills-test")
    monkeypatch.setattr(mod, "GATEWAY_URL", "")
    monkeypatch.delenv("ENABLE_BUNDLE_HOOK", raising=False)
    mod._test_table = table
    return mod


def _as(monkeypatch, sub, email=SHARED_EMAIL, brand="aws-a"):
    monkeypatch.setattr(caller, "verified_caller", lambda headers: caller.Caller(
        sub=sub, email=email, claims={"sub": sub, "email": email, "brand": brand},
        token="tok"))
    # Each "user" here is a separate login; the one-session-one-owner guard is
    # tested on its own in test_session_guard.py.
    monkeypatch.setattr(session_guard, "claim", lambda s: True)


def _skill_names(built):
    # Reserved `__x__` rows share the partition; only real skill names matter here.
    return {s.name for s in built["skills"] if not s.name.startswith("__")}


def _ctx():
    ctx = MagicMock()
    ctx.session_id = "s" * 40
    ctx.request_headers = {}
    return ctx


def _turn(agent_mod, monkeypatch):
    """Run one real `handle_invocation` -> `invoke_agent` turn; return what the
    agent would have been built with, the Memory actor, and the sessions-row key."""
    built, memory, recorded = {}, {}, {}

    def _fake_create_agent(**kwargs):
        built.update(kwargs)
        return lambda prompt: "ok"

    monkeypatch.setattr(agent_mod, "create_agent", _fake_create_agent)
    monkeypatch.setattr(agent_mod, "get_memory_session_manager",
                        lambda sid, actor: memory.update(actor=actor))
    monkeypatch.setattr(agent_mod, "_record_session",
                        lambda key, sid, email="", brand="": recorded.update(
                            key=key, email=email, brand=brand))
    out = agent_mod.handle_invocation({"prompt": "hi"}, _ctx())
    assert out["status"] == "success", out
    return built, memory, recorded


def test_caller_user_key_is_the_sub_even_with_an_email():
    who = caller.Caller(sub="sub-a", email=SHARED_EMAIL, claims={"brand": "aws-a"}, token="t")
    assert who.user_key == "sub-a"
    # Memory is brand-scoped and keyed by sub too, never by the shared email.
    assert who.actor_id == "aws-a_sub-a"


def test_the_agent_reads_per_user_rows_by_sub_even_when_email_is_present(
        agent_mod, monkeypatch):
    _as(monkeypatch, "sub-a")
    built, memory, recorded = _turn(agent_mod, monkeypatch)

    names = _skill_names(built)
    assert "alpha-skill" in names
    assert "leaked-skill" not in names
    # A's own `__skill_policy__` applies; the email-keyed one would have removed
    # alpha-skill instead.
    assert "weather-lookup" not in names
    assert built["model_id"] == "model-a"
    assert built["system_prompt"] == "GLOBAL PROMPT\n\nA's addendum"

    assert SHARED_EMAIL not in agent_mod._test_table.read_keys, (
        "a per-user row was read by email")
    # The Memory actor is brand-scoped by sub, never the shared email; the
    # sessions row is the sub.
    assert memory["actor"] == "aws-a_sub-a"
    # The brand is the verified claim, so the dashboard can total tokens per brand.
    assert recorded == {"key": "sub-a", "email": SHARED_EMAIL, "brand": "aws-a"}


def test_two_users_with_the_same_email_get_different_rows(agent_mod, monkeypatch):
    _as(monkeypatch, "sub-a")
    built_a, _, _ = _turn(agent_mod, monkeypatch)
    _as(monkeypatch, "sub-b")
    built_b, _, _ = _turn(agent_mod, monkeypatch)

    names_a = _skill_names(built_a)
    names_b = _skill_names(built_b)
    assert "alpha-skill" in names_a and "alpha-skill" not in names_b
    assert "beta-skill" in names_b and "beta-skill" not in names_a
    assert (built_a["model_id"], built_b["model_id"]) == ("model-a", "model-b")
    assert built_a["system_prompt"].endswith("A's addendum")
    assert built_b["system_prompt"].endswith("B's addendum")
    # B has no skill policy of its own, so the global skill stays for B.
    assert "weather-lookup" in names_b


def test_invoke_agent_without_user_key_never_falls_back_to_the_email(
        agent_mod, monkeypatch):
    """A direct caller that omits `user_key` gets the token's sub, or nothing."""
    built = {}
    monkeypatch.setattr(agent_mod, "create_agent",
                        lambda **kw: built.update(kw) or (lambda p: "ok"))
    monkeypatch.setattr(agent_mod, "get_memory_session_manager", lambda *a: None)

    agent_mod.invoke_agent("hi", actor_id=SHARED_EMAIL, auth_header=None)
    assert _skill_names(built) == {"weather-lookup"}          # global only
    assert built["model_id"] == "global-model"
    assert SHARED_EMAIL not in agent_mod._test_table.read_keys


def test_the_vision_branch_reads_settings_by_sub(agent_mod, monkeypatch):
    _as(monkeypatch, "sub-b")
    import vision
    monkeypatch.setattr(vision, "caption_images",
                        lambda images, prompt, model_id=None: ("a cat", ""))
    monkeypatch.setattr(agent_mod, "_record_session", lambda *a, **kw: None)
    monkeypatch.setattr(agent_mod, "_persist_vision_turn", lambda *a, **kw: None)
    out = agent_mod.handle_invocation(
        {"prompt": "what is this",
         "images": [{"mediaType": "image/png", "data": "aGk="}]}, _ctx())
    assert out["status"] == "success"
    assert "sub-b" in agent_mod._test_table.read_keys
    assert SHARED_EMAIL not in agent_mod._test_table.read_keys
