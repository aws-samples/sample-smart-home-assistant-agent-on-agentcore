"""The guardrail statements (scripts/guardrail_policies.py)."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import guardrail_policies as gp  # noqa: E402

GW = "arn:aws:bedrock-agentcore:us-west-2:111122223333:gateway/gw-x"


def _by(name, rails):
    return next(g for g in rails if g.name == name)


def test_scope_is_a_bare_principal_never_a_type_test():
    """`principal is ...` in a guardrail policy breaks its evaluation for every call."""
    for g in gp.default_guardrails(["knowledge-qa___POST:/"]):
        st = gp.statement(g, GW)
        assert "  principal,\n" in st
        assert "principal is" not in st
        assert f'resource == AgentCore::Gateway::"{GW}"' in st


def test_inbound_is_a_forbid_and_outbound_suppresses():
    rails = gp.default_guardrails([])
    assert gp.statement(_by("KB_Input_PromptAttack", rails), GW).startswith("forbid(")
    assert gp.statement(_by("KB_Output_PromptAttack", rails), GW).startswith("suppressOutput(")


def test_prompt_attack_reads_both_categories_at_0_4():
    st = gp.statement(_by("KB_Input_PromptAttack", gp.default_guardrails([])), GW)
    assert 'PromptAttack(["JAILBREAK", "PROMPT_INJECTION"], [context.input.query])' in st
    assert 'maxConfidenceScore().greaterThan(decimal("0.4"))' in st


def test_a_jsonpath_is_a_quoted_string_and_a_field_is_not():
    rails = gp.default_guardrails(["knowledge-qa___POST:/"])
    out = gp.statement(_by("KB_Output_PromptAttack", rails), GW)
    # The outbound payload is the JSON-RPC response, so the text is under `result`.
    assert '["$.result.content[*].text"]' in out
    a2a = gp.statement(_by("A2A_In_knowledge_qa", rails), GW)
    assert '["$.params.message.parts[*].text"]' in a2a
    assert 'action == AgentCore::Action::"knowledge-qa___POST:/"' in a2a


def test_the_secrets_screen_never_lists_contact_details():
    """suppressOutput withholds the whole result: a brand's hotline would suppress
    every answer that cites it."""
    st = gp.statement(_by("KB_Output_Secrets", gp.default_guardrails([])), GW)
    assert ".count() > 0" in st
    for contact in ("PHONE", "EMAIL", "NAME", "ADDRESS"):
        assert f'"{contact}"' not in st


def test_a_direction_cannot_read_the_other_side():
    bad = gp.Guardrail("X", "tools", "A___b", "inbound", "PromptAttack",
                       ("context.output.text",), "x")
    with pytest.raises(ValueError):
        gp.statement(bad, GW)


def test_names_carry_the_prefix():
    assert all(g.policy_name.startswith("Guardrail_") for g in gp.default_guardrails(["a___POST:/"]))


def test_every_policy_name_fits_the_48_character_limit():
    cards = ["appliance-maintenance", "energy-optimization", "task-management", "knowledge-qa"]
    for g in gp.default_guardrails([f"{c}___POST:/" for c in cards]):
        assert len(g.policy_name) <= 48, g.policy_name


def test_the_decided_modes_are_recorded_with_the_guardrails():
    """A plain re-run of apply-guardrails.py restores these instead of resetting
    every policy to LOG_ONLY (measured 2026-10-02; WebSearch is not measured)."""
    modes = {g.name: g.mode for g in gp.default_guardrails(["knowledge-qa___POST:/"])}
    assert modes["KB_Input_PromptAttack"] == "ACTIVE"
    assert modes["KB_Output_PromptAttack"] == "ACTIVE"
    assert modes["KB_Output_Secrets"] == "ACTIVE"
    assert modes["A2A_In_knowledge_qa"] == "ACTIVE"
    assert modes["WebSearch_Input_PromptAttack"] == "LOG_ONLY"
    assert modes["WebSearch_Output_PromptAttack"] == "LOG_ONLY"
