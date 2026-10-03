"""How deploy.py wires the customer-service agent, and only that agent.

The grant is the security boundary for an agent that writes, so its shape is pinned
here rather than left to a reading of deploy.py: which table, which actions, and
that no other agent receives it by being added to the roster.
"""
import importlib.util
import json
import os

from common import agents

REGISTRY_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _deploy():
    spec = importlib.util.spec_from_file_location(
        "a2a_deploy_under_test", os.path.join(REGISTRY_DIR, "deploy.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_support_agent_is_on_the_roster_and_owns_its_own_table():
    assert agents.SUPPORT_AGENT == "customer-service"
    assert agents.AGENT_LONG_NAMES["customer-service"] == "customer-service-agent"
    assert agents.SUPPORT_AGENT != agents.SCENARIO_AGENT


def test_the_support_grant_is_three_actions_on_one_table_and_its_indexes():
    doc = _deploy().support_access_policy("us-west-2", "123456789012")
    table, comprehend = doc["Statement"]
    arn = "arn:aws:dynamodb:us-west-2:123456789012:table/smarthome-support"
    assert table["Resource"] == [arn, f"{arn}/index/*"], (
        "a Query on an index is denied by a policy naming only the table")
    assert sorted(table["Action"]) == ["dynamodb:GetItem", "dynamodb:PutItem",
                                       "dynamodb:Query"]
    assert comprehend["Action"] == ["comprehend:DetectSentiment"]
    flat = json.dumps(doc)
    for absent in ("DeleteItem", "Scan", "smarthome-skills", "connect:",
                   "DetectDominantLanguage"):
        assert absent not in flat, absent


def test_only_the_support_agent_is_told_the_table_and_granted_it():
    src = open(os.path.join(REGISTRY_DIR, "deploy.py"), encoding="utf-8").read()
    assert 'agent == SUPPORT_AGENT:\n        env["SUPPORT_TABLE_NAME"] = SUPPORT_TABLE' in src
    assert "if agent == SUPPORT_AGENT:\n        _grant_support_access(" in src
    assert src.count("_grant_support_access(agent, rt_info") == 1


def test_the_tools_read_the_env_var_deploy_sets():
    deploy_src = open(os.path.join(REGISTRY_DIR, "deploy.py"), encoding="utf-8").read()
    tools_src = open(os.path.join(REGISTRY_DIR, "customer-service", "tools.py"),
                     encoding="utf-8").read()
    assert 'TABLE_ENV = "SUPPORT_TABLE_NAME"' in tools_src
    assert '"SUPPORT_TABLE_NAME"' in deploy_src
    assert 'DEFAULT_TABLE = "smarthome-support"' in tools_src
    assert 'SUPPORT_TABLE = "smarthome-support"' in deploy_src


def test_the_smoke_test_reads_rather_than_writes():
    """A smoke test that opened tickets would fill the console with fake ones, and
    one that escalated would queue a chat for a human agent nobody is coming to."""
    src = open(os.path.join(REGISTRY_DIR, "smoke_test.py"), encoding="utf-8").read()
    block = src[src.index('"customer-service-agent": ('):]
    prompt = block.split("\n")[1].strip().strip('",')
    assert "⟦A2A:customer-service⟧" in block[:300]
    for verb in ("open", "report", "escalate", "transfer", "转人工"):
        assert verb not in prompt.lower(), prompt


def test_only_the_support_card_asks_for_the_users_words():
    """The user's own words go only to an agent whose approved card declares the
    extension (shared/a2a_session.py). Pinned here so a copy-pasted card.json cannot
    quietly widen who receives them."""
    from common import a2a_session
    from common.card import render_card_for_registry

    asking = []
    for name in sorted(os.listdir(REGISTRY_DIR)):
        path = os.path.join(REGISTRY_DIR, name, "card.json")
        if not os.path.isfile(path):
            continue
        card_json = json.load(open(path, encoding="utf-8"))
        rendered = render_card_for_registry(card_json, "https://runtime/x/invocations/",
                                            discovery_url="https://issuer/.well-known")
        if a2a_session.card_requests_user_utterance(rendered):
            asking.append(name)
        else:
            assert "extensions" not in rendered["capabilities"], (
                f"{name}: a card that declares nothing renders as before")
    assert asking == [agents.SUPPORT_AGENT]
