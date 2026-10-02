"""Bedrock guardrails in AgentCore Policy: the content the platform screens, as data.

Every policy here is a guardrail evaluated by the gateway's policy engine on the call
itself, outside the agent, so a model that has been talked into something cannot
reason its way around it. Two directions:

  inbound   `forbid ... when guardrails { ... }` on what a tool or specialist is
            ASKED — a prompt attack typed by the user and passed along as a
            knowledge-base query, a web search or a delegated instruction.
  outbound  `suppressOutput ... when guardrails { ... }` on what comes BACK — the
            indirect injection: a document someone uploaded, or a web page, that
            carries instructions for the model. And secrets a document should never
            have contained.

Rules learned on this account and from the devguide (memory of the 2026-10-02
spikes; docs "Guardrail policy examples"):
  - The scope is a BARE `principal`. `principal is AgentCore::OAuthUser` in a
    guardrail policy's scope makes evaluation fail ("a guardrail policy could not
    be evaluated - missing an attribute") for every call, benign or not.
  - The statement goes in `definition.policy.statement`; `definition.cedar` rejects
    the `guardrails` token. Created with IGNORE_ALL_FINDINGS.
  - `resource == <gateway arn>` is required.
  - Each guardrail only REMOVES access (forbid) or acts on a result (suppressOutput);
    the tools' existing permits (ToolPolicy_*, A2ADelegationPermit) make them
    reachable, so nothing here grants anything.
  - JAILBREAK and PROMPT_INJECTION together: typed-in attacks score JAILBREAK 1.0 and
    PROMPT_INJECTION 0.0, so PROMPT_INJECTION alone caught 0 of 5.
  - A `$`-rooted string is a JSONPath into the raw payload; under suppressOutput it
    reads the result, otherwise the request. It is NOT validated at creation and
    fails closed at evaluation ("request missing field(s) required for guardrail
    evaluation"), which is why every policy starts LOG_ONLY.
  - suppressOutput withholds the WHOLE result (the tool still ran). So the
    sensitive-information screen lists only secrets, never PHONE / EMAIL / NAME /
    ADDRESS: a brand's service hotline would otherwise suppress every answer that
    cites it.
  - Scores are discrete {0, 0.2, ..., 1.0}; `greaterThan 0.4` fires at 0.6+.
"""

from __future__ import annotations

from dataclasses import dataclass

PREFIX = "Guardrail_"
PROMPT_ATTACK = ("JAILBREAK", "PROMPT_INJECTION")
SECRETS = ("CREDIT_DEBIT_CARD_NUMBER", "US_SOCIAL_SECURITY_NUMBER",
           "AWS_ACCESS_KEY", "AWS_SECRET_KEY", "PASSWORD")
PROMPT_ATTACK_THRESHOLD = "0.4"

# Where the text is, per payload shape.
# The outbound payload a `$`-path reads is the whole JSON-RPC response, so the text
# is under `result`: `$.content[*].text` matched nothing, which fails closed, and every
# KB answer would have been suppressed (LOG_ONLY showed it mismatching on every call,
# 2026-10-02).
MCP_RESULT_TEXT = "$.result.content[*].text"   # tools/call result content blocks
A2A_MESSAGE_TEXT = "$.params.message.parts[*].text"   # A2A message/send


@dataclass(frozen=True)
class Guardrail:
    name: str            # policy name suffix, e.g. "KB_Input_PromptAttack"
    gateway: str         # key into the caller's gateway map: "tools", "websearch", "a2a"
    action: str          # Cedar action name, or "" for every action on the gateway
    direction: str       # "inbound" | "outbound"
    safeguard: str       # "PromptAttack" | "SensitiveInformation"
    paths: tuple         # content paths: `context.input.x` fields or `$` JSONPaths
    description: str
    # The decided enforcement mode, from measurement (scripts/measure-guardrails.py,
    # 2026-10-02). apply-guardrails.py applies it unless `--mode` overrides, so a
    # plain re-run restores the decided state instead of resetting it.
    mode: str = "LOG_ONLY"

    @property
    def policy_name(self) -> str:
        return PREFIX + self.name


def default_guardrails(a2a_actions: list[str]) -> list[Guardrail]:
    """The platform's guardrails. `a2a_actions` are the A2A gateway's
    `<card>___POST:/` actions (one forbid each, since a guardrail policy needs a
    concrete action to know the payload)."""
    out = [
        Guardrail("KB_Input_PromptAttack", "tools",
                  "SmartHomeKnowledgeBase___query_knowledge_base", "inbound",
                  "PromptAttack", ("context.input.query",),
                  "Refuse a knowledge base query that carries a prompt attack", "ACTIVE"),
        Guardrail("KB_Output_PromptAttack", "tools",
                  "SmartHomeKnowledgeBase___query_knowledge_base", "outbound",
                  "PromptAttack", (MCP_RESULT_TEXT,),
                  "Withhold retrieved passages that carry instructions for the model", "ACTIVE"),
        Guardrail("KB_Output_Secrets", "tools",
                  "SmartHomeKnowledgeBase___query_knowledge_base", "outbound",
                  "SensitiveInformation", (MCP_RESULT_TEXT,),
                  "Withhold retrieved passages that contain secrets or card numbers", "ACTIVE"),
        Guardrail("WebSearch_Input_PromptAttack", "websearch",
                  "SmartHomeWebSearch___WebSearch", "inbound",
                  "PromptAttack", ("context.input.query",),
                  "Refuse a web search that carries a prompt attack"),
        Guardrail("WebSearch_Output_PromptAttack", "websearch",
                  "SmartHomeWebSearch___WebSearch", "outbound",
                  "PromptAttack", (MCP_RESULT_TEXT,),
                  "Withhold web results that carry instructions for the model"),
    ]
    for action in a2a_actions:
        card = action.split("___", 1)[0]
        out.append(Guardrail(
            # Policy names cap at 48 characters, so the card is the only variable part.
            f"A2A_In_{card.replace('-', '_')}", "a2a", action,
            "inbound", "PromptAttack", (A2A_MESSAGE_TEXT,),
            f"Refuse a delegation to {card} that carries a prompt attack", "ACTIVE"))
    return out


def _paths(paths) -> str:
    out = []
    for p in paths:
        out.append(f'"{p}"' if p.startswith("$") else p)
    return "[" + ", ".join(out) + "]"


def _condition(g: Guardrail) -> str:
    if g.safeguard == "PromptAttack":
        cats = ", ".join(f'"{c}"' for c in PROMPT_ATTACK)
        return (f"BedrockGuardrails::PromptAttack([{cats}], {_paths(g.paths)})"
                f".maxConfidenceScore().greaterThan(decimal(\"{PROMPT_ATTACK_THRESHOLD}\"))")
    if g.safeguard == "SensitiveInformation":
        # SensitiveInformation requires an aggregation; per-category indexing is
        # rejected.
        cats = ", ".join(f'"{c}"' for c in SECRETS)
        return f"BedrockGuardrails::SensitiveInformation([{cats}], {_paths(g.paths)}).count() > 0"
    raise ValueError(f"unknown safeguard {g.safeguard!r}")


def statement(g: Guardrail, gateway_arn: str) -> str:
    """The Cedar for one guardrail on one gateway."""
    if g.direction not in ("inbound", "outbound"):
        raise ValueError(f"unknown direction {g.direction!r}")
    if g.direction == "inbound" and any(p.startswith("context.output") for p in g.paths):
        raise ValueError("an inbound guardrail cannot read context.output")
    if g.direction == "outbound" and any(p.startswith("context.input") for p in g.paths):
        raise ValueError("an outbound guardrail cannot read context.input")
    effect = "forbid" if g.direction == "inbound" else "suppressOutput"
    action = f'action == AgentCore::Action::"{g.action}"' if g.action else "action"
    return (
        f"{effect}(\n"
        f"  principal,\n"
        f"  {action},\n"
        f'  resource == AgentCore::Gateway::"{gateway_arn}"\n'
        f") when guardrails {{\n"
        f"  {_condition(g)}\n"
        f"}};"
    )
