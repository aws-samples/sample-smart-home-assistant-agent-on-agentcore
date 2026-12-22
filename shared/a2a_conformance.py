"""Does a sub-agent's Runtime authorizer match the card it registered?

Registering an APPROVED AgentCard is enough to be DISCOVERED: the console lists it,
the orchestrator registers `a2a_*` tools for it, and the delegation prompt names it —
all derived from the Registry with no code change anywhere. It is NOT enough to be
callable. Authorization happens at the sub-agent's own Runtime, whose
`customJWTAuthorizer` has to be configured against this deployment's Cognito pool and
has to enumerate this card's grant groups. That configuration lives with whoever
deployed the runtime, and nothing checked it until this module existed.

Both ways of getting it wrong are silent, and they fail in OPPOSITE directions:

  - Too loose (`customClaims` absent) — every authenticated user of the pool can
    reach the agent. There is no error anywhere; authorization is simply not
    happening. This is the dangerous one.
  - Too tight (wrong pool, wrong audience, a group the card does not declare) —
    granted users are refused at the door with 401. The orchestrator still registers
    the tool, because the card is APPROVED, so the model calls it, gets
    `A2A agent call failed: ...` and apologises.

Neither shows up on the Integration Registry page, which reads Registry STATUS. A
record can read `Reachable / approved` while nobody can call the agent, or while
everybody can.

Pure on purpose: it takes a card and an authorizer config and returns findings, so
the rule is testable without AWS and the same rule can back the console route, a CLI
check and the generator that prints the correct config.
"""

from __future__ import annotations

import a2a_groups

CLAIM_NAME = "cognito:groups"
CLAIM_OPERATOR = "CONTAINS_ANY"
CLAIM_VALUE_TYPE = "STRING_ARRAY"

# A finding's severity says which DIRECTION it fails in, because the two need
# opposite responses and an operator reading one line has to be able to tell.
#
#   OPEN   - more access than intended. Someone can reach the agent who should not.
#   CLOSED - less access than intended. Granted users are refused.
#   INFO   - neither, but worth stating.
OPEN = "open"
CLOSED = "closed"
INFO = "info"


def _finding(code: str, severity: str, detail: str) -> dict:
    return {"code": code, "severity": severity, "detail": detail}


def grantable_groups(card: dict) -> tuple[list[str], list[dict]]:
    """The per-skill groups an admin can hand out, plus findings about the card.

    These are what the CONTAINER reads to decide which skills a caller holds. They
    are NOT what the authorizer matches — see `expected_groups`.

    A card whose name or skill id is not group-name-encodable cannot be granted at
    all: `wanted_groups` skips it with a warning and the user ends up "granted" in
    DynamoDB and refused at the door. Reported as CLOSED rather than raising, so one
    bad card does not stop a sweep over all of them.
    """
    findings: list[dict] = []
    name = card.get("name") or ""
    if not name:
        return [], [_finding("card-no-name", CLOSED,
                             "the card has no name, so no group name can be derived")]
    skills = [s.get("id") or "" for s in (card.get("skills") or [])]
    if not any(skills):
        return [], [_finding("card-no-skills", CLOSED,
                             "the card declares no skill ids, so nothing can be granted")]

    groups: list[str] = []
    for skill in skills:
        try:
            groups.append(a2a_groups.group_name(name, skill))
        except a2a_groups.GroupNameError as exc:
            findings.append(_finding(
                "card-unencodable", CLOSED,
                f"skill {skill!r} cannot be encoded as a group name ({exc}); a grant "
                "on it is silently skipped"))
    return sorted(groups), findings


def expected_groups(card: dict) -> tuple[list[str], list[dict]]:
    """The CONTAINS_ANY list this card's Runtime authorizer should carry.

    One entry — `a2a-<cardName>` — and that is the point: it never changes as the
    card gains skills, so a card edit is not also a runtime redeploy. The findings
    still come from walking the skills, because a card that cannot be granted at all
    is worth reporting even though the door list does not name its skills.

    Kept as the name `check` and `authorizer_for` both use, so "what we hand out" and
    "what we check" cannot drift. Use `grantable_groups` for the admin-facing list.
    """
    skill_groups, findings = grantable_groups(card)
    if not skill_groups:
        return [], findings
    try:
        return [a2a_groups.agent_group_name(card.get("name") or "")], findings
    except a2a_groups.GroupNameError as exc:
        findings.append(_finding(
            "card-unencodable", CLOSED,
            f"the card name cannot be encoded as a group name ({exc}), so no "
            "authorizer can be configured for it"))
        return [], findings


def gateway_only(gateway_arn: str) -> dict:
    """`allowedWorkloadConfiguration` that admits only requests this gateway forwarded.

    The same shape `scripts/token_exchange.gateway_only` writes; a test holds the two
    together (`scripts/tests/test_token_exchange.py`).
    """
    return {"hostingEnvironments": [{"arn": gateway_arn}]}


def pinned_gateways(jwt: dict) -> tuple[list[str], list[str]]:
    """`(gateway ARNs, workload identity names)` a door's `allowedWorkloadConfiguration`
    lists. Both empty when the door has no such restriction."""
    awc = jwt.get("allowedWorkloadConfiguration") or {}
    arns = [str(e.get("arn") or "") for e in (awc.get("hostingEnvironments") or [])
            if isinstance(e, dict) and e.get("arn")]
    return arns, [str(n) for n in (awc.get("workloadIdentities") or []) if n]


def require_exchange(exchange, need_client: bool = False) -> dict:
    """`exchange` as `{"audience", "client"}`, or `ValueError` saying what is missing.

    It may also carry `gateway`, the A2A gateway's ARN. Optional everywhere: the
    gateway is created after the sub-agents on a fresh install, and a caller that
    cannot name it yet describes (or judges) the door without that part rather than
    with a wrong one.

    Token exchange is the only way a user's identity reaches a sub-agent, so there is
    no door to describe or judge without its audience. The client may be unknown to a
    caller that could not read it (`check` then skips the client rule rather than
    reporting a wrong one); a caller that PUBLISHES the door needs both.
    """
    if not isinstance(exchange, dict) or not exchange.get("audience"):
        raise ValueError(
            "token-exchange settings are required: the audience of the token the A2A "
            "gateway mints for sub-agents is unknown")
    if need_client and not exchange.get("client"):
        raise ValueError(
            "token-exchange settings are incomplete: the A2A gateway's exchange "
            "client is unknown, so the door cannot be pinned to it")
    return exchange


def _client_ids(app_client_id) -> list[str]:
    """One app client id, a comma-separated string, or a list — as a list.

    Several brands sign in through their own app clients of the one pool. None of
    them belongs in a sub-agent's audience; they are passed in so a door that still
    names one can be reported (`_exchange_door`).
    """
    if not app_client_id:
        return []
    raw = app_client_id if isinstance(app_client_id, (list, tuple)) else str(app_client_id).split(",")
    return [c.strip() for c in raw if c and str(c).strip()]


def check(card: dict, authorizer: dict | None, discovery_url: str,
          app_client_id, exchange: dict) -> list[dict]:
    """Findings for one sub-agent. Empty list means conformant.

    `authorizer` is the Runtime's `authorizerConfiguration` as GetAgentRuntime
    returns it, or None when the runtime could not be read. `app_client_id` is
    every app client users sign in through (one id, comma-separated, or a list);
    none of them may open this door.

    `exchange` is `{"audience": ..., "client": ...}`: the audience of the token the
    A2A gateway mints for sub-agents, and the gateway's exchange client. The door is
    judged against THAT token (see `_exchange_door`), the only one a sub-agent is
    sent. Required (`require_exchange`); `client` may be "" when it could not be read.
    With `gateway` (the A2A gateway's ARN) the door is also checked for naming it.
    """
    require_exchange(exchange)
    findings: list[dict] = []
    wanted, card_findings = expected_groups(card)
    findings.extend(card_findings)

    if authorizer is None:
        findings.append(_finding(
            "runtime-unreadable", INFO,
            "the runtime behind this card could not be read, so its authorizer "
            "could not be checked"))
        return findings

    jwt = (authorizer or {}).get("customJWTAuthorizer")
    if not jwt:
        # No JWT authorizer at all. Either the runtime is IAM-authorized — in which
        # case the orchestrator's Bearer token cannot reach it — or it is open.
        findings.append(_finding(
            "no-jwt-authorizer", OPEN,
            "the runtime has no customJWTAuthorizer, so it does not validate this "
            "deployment's user tokens and cannot check grants"))
        return findings

    if (jwt.get("discoveryUrl") or "") != discovery_url:
        findings.append(_finding(
            "wrong-pool", CLOSED,
            f"discoveryUrl is {jwt.get('discoveryUrl')!r}, not this deployment's "
            f"{discovery_url!r} — every call is refused"))

    audience = list(jwt.get("allowedAudience") or [])
    findings.extend(_exchange_door(jwt, audience, _client_ids(app_client_id), exchange))

    claims = list(jwt.get("customClaims") or [])
    if not claims:
        findings.append(_finding(
            "no-claim-check", OPEN,
            "customClaims is empty, so ANY authenticated user of this pool can "
            "reach every skill on this agent — grants are not enforced"))
        return findings

    claim = claims[0]
    if (claim.get("inboundTokenClaimName") or "") != CLAIM_NAME:
        findings.append(_finding(
            "claim-wrong-name", OPEN,
            f"the claim checked is {claim.get('inboundTokenClaimName')!r}, not "
            f"{CLAIM_NAME!r}, so grant groups are not what gates this agent"))
        return findings
    if (claim.get("inboundTokenClaimValueType") or "") != CLAIM_VALUE_TYPE:
        findings.append(_finding(
            "claim-wrong-value-type", INFO,
            f"inboundTokenClaimValueType is "
            f"{claim.get('inboundTokenClaimValueType')!r}, expected "
            f"{CLAIM_VALUE_TYPE!r}"))

    match = (claim.get("authorizingClaimMatchValue") or {})
    operator = match.get("claimMatchOperator") or ""
    if operator != CLAIM_OPERATOR:
        findings.append(_finding(
            "claim-wrong-operator", INFO,
            f"claimMatchOperator is {operator!r}, expected {CLAIM_OPERATOR!r}"))

    configured = sorted(
        (match.get("claimMatchValue") or {}).get("matchValueStringList") or [])

    # Three buckets rather than a set difference, because "names a group this card
    # does not declare" splits into a harmless case and a dangerous one, and a plain
    # diff reports them identically.
    #
    #   wanted            the stable agent group — what this should name
    #   legacy            this card's own per-skill groups — works, but couples a
    #                     card edit to an UpdateAgentRuntime
    #   foreign           a group belonging to some OTHER agent — a real door for
    #                     someone this card never declared
    card_name = card.get("name") or ""
    legacy, foreign = [], []
    for g in configured:
        if g in wanted:
            continue
        owner = a2a_groups.agent_of_group(g)
        (legacy if owner and owner == card_name else foreign).append(g)

    missing = [g for g in wanted if g not in configured]
    if missing and not legacy:
        findings.append(_finding(
            "claim-missing-groups", CLOSED,
            f"the authorizer does not name {missing}, and names no group of this "
            "card's either — every caller is refused at the door"))
    elif missing and legacy:
        # CLOSED since the claim folds (manifest 2.0): a caller granted EVERY skill of
        # this card holds `a2a-<card>` and `a2a-<card>.*`, and no per-skill group, so
        # an authorizer that enumerates per-skill groups refuses exactly the callers
        # granted the most. It was INFO while every grantee held per-skill groups.
        # Partly granted callers still pass, which is why the detail says who.
        findings.append(_finding(
            "claim-skill-groups-only", CLOSED,
            f"the authorizer enumerates this card's per-skill groups ({len(legacy)}) "
            f"instead of the stable {missing[0]!r}. A caller granted EVERY skill of "
            "this card carries the folded `.*` group instead of per-skill groups and "
            "is refused at the door; adding a skill also refuses its grantees until "
            "this runtime is redeployed. Re-run scripts/a2a-authorizer-contract.py to "
            "name the door group; no grant changes are needed"))
    if foreign:
        findings.append(_finding(
            "claim-extra-groups", OPEN,
            f"the authorizer names {foreign}, which belong to a different agent than "
            f"{card_name!r} — holders of those groups reach this agent without ever "
            "being granted it"))
    return findings


def _exchange_door(jwt: dict, audience: list[str], app_clients: list[str],
                   exchange: dict) -> list[dict]:
    """The audience and client rules of a sub-agent's door.

    The A2A gateway exchanges the caller's token for an ACCESS token whose `aud` is
    the sub-agents' audience and whose `client_id` is the gateway's own exchange
    client, and that is the only token a sub-agent is sent.

      - The audience missing: every delegation is refused (CLOSED).
      - `allowedClients` set without the gateway's client: likewise (CLOSED).
      - `allowedClients` not set, or an app client still in the audience: the agent
        works, and can also be called AROUND the gateway, by a user with their own
        idToken or by any workload that can exchange for this audience (OPEN). It
        was INFO while a deployment could be mid-migration; the migration is over
        and nothing behind the entry points may accept a token the browser holds,
        so a door like this is too much access, not a state to pass through.
    """
    findings = []
    want_audience, want_client = exchange.get("audience") or "", exchange.get("client") or ""
    if want_audience not in audience:
        findings.append(_finding(
            "wrong-audience", CLOSED,
            f"allowedAudience {audience} does not include {want_audience!r}, the "
            "audience of the token the A2A gateway mints for sub-agents; every "
            "delegation is refused"))
    clients = list(jwt.get("allowedClients") or [])
    # An unknown gateway client (the caller could not read the credential provider)
    # is not evidence of a wrong one.
    if clients and want_client and want_client not in clients:
        findings.append(_finding(
            "wrong-client", CLOSED,
            f"allowedClients {clients} does not include the A2A gateway's exchange "
            f"client {want_client!r}; every delegation is refused"))
    still_open = []
    if not clients:
        still_open.append("allowedClients is not set, so a token for this audience "
                          "minted by ANY exchange client is accepted")
    idtoken_clients = [c for c in app_clients if c in audience]
    if idtoken_clients and not clients:
        still_open.append(f"allowedAudience still names the app client(s) "
                          f"{idtoken_clients}, so a user's own idToken is accepted")
    if still_open and want_audience in audience:
        findings.append(_finding(
            "front-door-open", OPEN,
            "this agent can be called around the A2A gateway: " + "; ".join(still_open)
            + f". Set allowedAudience to [{want_audience!r}] and allowedClients to "
            + (f"[{want_client!r}]" if want_client else "the A2A gateway's exchange client")
            + " to close it"))
    findings.extend(_gateway_pin(jwt, exchange.get("gateway") or ""))
    return findings


def _gateway_pin(jwt: dict, gateway_arn: str) -> list[dict]:
    """Whether the door admits only requests the A2A gateway forwarded.

    `allowedClients` says who MINTED the token, not who presents it. A principal
    with IAM rights on the gateway's credential provider can mint the same token and
    call the runtime directly; `allowedWorkloadConfiguration` naming the gateway is
    what refuses that call.

      - Names other gateways and not this one: the A2A gateway's own requests are
        refused, so every delegation is (CLOSED).
      - Absent: the agent works and the direct call above is possible (INFO). Not
        OPEN: unlike a missing `allowedClients`, no token a user or another agent
        can obtain gets in, only one from a principal already trusted with the
        gateway's own credentials.

    Nothing is reported when the gateway's ARN is unknown to the caller.
    """
    if not gateway_arn:
        return []
    arns, names = pinned_gateways(jwt)
    gateway_id = gateway_arn.rsplit("/", 1)[-1]
    # A gateway's workload identity is named after its id, so a door that lists it
    # by name instead of by ARN is pinned just the same.
    if gateway_arn in arns or gateway_id in names:
        return []
    if arns or names:
        return [_finding(
            "wrong-gateway", CLOSED,
            f"allowedWorkloadConfiguration lists {arns + names} and not the A2A gateway "
            f"{gateway_arn!r}; the runtime refuses the gateway's requests, so every "
            "delegation is refused")]
    return [_finding(
        "gateway-not-pinned", INFO,
        "allowedWorkloadConfiguration is not set, so a token minted through the A2A "
        "gateway's exchange client is accepted on a DIRECT call too, past the "
        "gateway's policies, guardrail and audit trail. Only a principal with IAM "
        "rights on the gateway's credential provider can mint one. Set "
        f"allowedWorkloadConfiguration.hostingEnvironments to [{{'arn': {gateway_arn!r}}}] "
        "so the runtime answers only what the gateway forwarded")]


def worst_severity(findings: list[dict]) -> str:
    """`open`, `closed`, `info` or `""`. OPEN outranks CLOSED: too much access is
    worse than too little, and a list sorted the other way buries it."""
    for level in (OPEN, CLOSED, INFO):
        if any(f["severity"] == level for f in findings):
            return level
    return ""


def authorizer_for(card: dict, discovery_url: str, exchange: dict) -> dict:
    """The `customJWTAuthorizer` a card SHOULD be deployed with.

    The other half of this module: `check` says what is wrong, this says what right
    looks like, and both derive the group list from the same place. Used by
    scripts/a2a-authorizer-contract.py so an agent's author can copy it rather than
    infer it from a failure. It is the closed door: the sub-agents' audience, from
    the A2A gateway's exchange client only (`exchange`, as in `check`, with the
    client required because a door without it is the open one), and, when the
    gateway's ARN is known, only on a request that gateway forwarded.
    """
    require_exchange(exchange, need_client=True)
    groups, _ = expected_groups(card)
    gateway = ({"allowedWorkloadConfiguration": gateway_only(exchange["gateway"])}
               if exchange.get("gateway") else {})
    return {
        "discoveryUrl": discovery_url,
        "allowedAudience": [exchange["audience"]],
        "allowedClients": [exchange["client"]],
        **gateway,
        "customClaims": [{
            "inboundTokenClaimName": CLAIM_NAME,
            "inboundTokenClaimValueType": CLAIM_VALUE_TYPE,
            "authorizingClaimMatchValue": {
                "claimMatchValue": {"matchValueStringList": groups},
                "claimMatchOperator": CLAIM_OPERATOR,
            },
        }],
    }
