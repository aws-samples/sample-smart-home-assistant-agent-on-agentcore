"""The machine-readable contract a third party needs to plug an A2A agent in here.

One document answering "what do I have to know about your deployment", so nobody has
to hand-copy a pool id out of a chat message. Served at
`GET /registry/records?action=a2a-manifest` and shown in Admin Console ->
Integration Registry -> A2A Agents -> "Platform manifest".

Generated, never written by hand
--------------------------------
Every rule in here is READ OUT of the module that enforces it:

  - group shapes and the name pattern      `a2a_groups`
  - the brand claim name                   `brands`
  - claim name / value type / operator     `a2a_conformance` (the same constants
                                           `check` compares against)
  - the authorizer template                `a2a_conformance.authorizer_for`, on a
                                           placeholder card
  - the session-propagation channel        `a2a_session`

That indirection is the whole point. A manifest retyped from the docs is a second
definition of an authorization boundary, and it drifts silently — the failure is a
third party configuring exactly what we published and still being refused. If it is
generated, "what we publish" and "what we check" cannot disagree.

Deployment-specific identifiers (pool, app client, region, registry, gateway) are
PASSED IN by the caller, which reads them from its own environment. This module does
no I/O, so the rule is testable without AWS.

Not a secret
------------
Everything here is public: the discovery URL, the app client id and the group naming
are all visible in the browser apps' own bundles and in any issued token. The route
is still behind admin auth, because "who is integrating with us" is not public even
when the values are.
"""

from __future__ import annotations

import a2a_conformance as conf
import a2a_groups
import a2a_session
import agent_registry as registry_ns
import brands

# Bumped when a consumer would have to change. Additive fields do not bump it; a
# renamed or removed field, or a changed rule, does. A third party's CI can pin it and
# fail loudly rather than silently reading a field that stopped meaning what it meant.
#
# 2.0 (2026-10-02): a caller granted EVERY skill of a card may carry
# `a2a-<card>.*` instead of the per-skill groups (`groups.wildcardSkillGroup`). A
# container that reads only per-skill groups refuses exactly those callers, so this
# is a changed rule, not an added field. `shared/a2a_preflight.UNDERSTOOD_MAJOR`
# moves with it.
#
# 3.0 (2026-12-17): token exchange. Where the deployment uses it, the bearer a
# sub-agent receives is no longer the end user's idToken but an ACCESS token the A2A
# gateway obtained on that user's behalf (`authorizer.tokenUse`), and the door also
# pins who minted it (`authorizer.allowedClients`). A container that insists on
# `token_use == "id"` refuses every delegation, so this is a changed rule.
#
# 4.0 (2026-12-18): token exchange is the only shape. 3.0 published either an idToken
# door or an exchange door, depending on what the deployment's gateway targets were
# doing; nothing behind the entry points accepts a browser-held token any more, so
# `authorizer.tokenUse` is always `access`, `authorizer.allowedClients` is always
# present, and the scheme a card declares was renamed from `endUserIdToken` to
# `SECURITY_SCHEME_NAME`: a card copied from a 3.0 manifest now declares a
# credential no door admits.
MANIFEST_VERSION = "4.0"

# The placeholder a template's `{cardName}` / `{skillId}` stand in for. Chosen to be
# obviously fake AND group-name safe, so it survives `authorizer_for` unharmed.
_PLACEHOLDER_CARD = "YOUR-AGENT-NAME"
_PLACEHOLDER_SKILL = "YOUR_SKILL_ID"

DOCS = {
    "onboarding": "docs/a2a-agent-onboarding.md",
    "runbook": "docs/agentcore-deploy-runbook.md",
    "contractGenerator": "scripts/a2a-authorizer-contract.py",
    # Offline, and the only one of these an agent team can run without access to this
    # account: it takes THIS DOCUMENT plus their card and answers before anything is
    # deployed. `shared/tests/test_manifest_docs_paths_exist.py` exists because this key
    # once pointed at a script that had not been written, and a dangling path in the
    # contract is worse than an absent entry — the reader cannot tell "not built yet"
    # from "you gave me the wrong path".
    "preflight": "scripts/a2a-preflight.py",
    "smokeTest": "scripts/a2a-delegation-smoke.py",
}


def _templated(value: str) -> str:
    """Swap the safe placeholders back out for `{cardName}` / `{skillId}`."""
    return (value.replace(_PLACEHOLDER_CARD, "{cardName}")
                 .replace(_PLACEHOLDER_SKILL, "{skillId}"))


# The key an AgentCard's `securitySchemes` map uses for this deployment's credential.
# Named for what it IS rather than for the protocol it rides on. `oauth2` was the first
# key and described a client_credentials flow; `endUserIdToken` was the second and
# described the user's sign-in token being forwarded. Neither exists here any more,
# and a name that keeps saying so is the confusion this one avoids.
SECURITY_SCHEME_NAME = "exchangedUserAccessToken"


def card_security(*, discovery_url: str, door_group: str) -> tuple[dict, list]:
    """`(securitySchemes, security)` an AgentCard here should declare.

    This is the ONE part of the platform contract that belongs in each agent's own
    card rather than only in this document, because `securitySchemes` is an A2A
    protocol field: a caller reads it from the card to decide what credential to send.
    Published here as a template so nobody has to invent it, and so a card that
    declares something else is detectable (`a2a_preflight` reports it).

    `openIdConnect` rather than `http`/`bearer`, though both would be true. The OIDC
    form names the ISSUER, which is the thing a caller actually has to get right —
    it is the same discovery URL the Runtime authorizer validates against, so a token
    from anywhere else is refused at the door.

    The description says what KIND of token, because the issuer alone no longer
    settles it: the same pool issues the idToken and access token a browser holds,
    and both are refused. What is admitted is an access token the deployment obtained
    for the user by token exchange, which no sign-in returns.

    `security` carries an EMPTY scope list on purpose. Authorization here is not a
    scope: it is the `cognito:groups` claim, and A2A has no field for "the caller must
    hold group X". Putting the group in a scopes array would make it look like
    something an OAuth server would issue on request, which is the opposite of the
    truth — an administrator grants it. So the requirement is stated in the
    description, and the machine-readable rule stays in `groups.doorGroup`.
    """
    return (
        {SECURITY_SCHEME_NAME: {
            "type": "openIdConnect",
            "openIdConnectUrl": discovery_url,
            "description": (
                "Send, as `Authorization: Bearer <token>`, an OAuth 2.0 access token "
                "this deployment issued ON BEHALF OF the end user by token exchange "
                "(RFC 8693). It names that user in `sub` and carries the user's "
                f"`{conf.CLAIM_NAME}` claim. Authorization is that claim: the user "
                f"must hold `{door_group}`, which a platform administrator grants. "
                "The token a sign-in returns (the user's own id token or access "
                "token) is refused, and so is a token from any other issuer or for "
                "any other audience. Only this deployment's orchestrator and A2A "
                "gateway can obtain such a token; there is no machine-to-machine "
                "credential and no second header."),
        }},
        [{SECURITY_SCHEME_NAME: []}],
    )


def build(*, region: str, registry_id: str, user_pool_id: str,
          discovery_url: str, exchange: dict, gateway_url: str = "",
          grant_grace_seconds: int = registry_ns.DEFAULT_GRANT_GRACE_SECONDS) -> dict:
    """The manifest, as a JSON-serialisable dict.

    `exchange` is `{"audience": ..., "client": ...}` (as `a2a_conformance.check`
    takes it): the audience of the token the A2A gateway mints for sub-agents and the
    gateway's exchange client. Both are REQUIRED and a missing one raises
    `ValueError`. They are the door, and a manifest published with a hole there has
    a third party configure an authorizer that either admits nobody or admits
    anyone who can exchange a token. `exchange["gateway"]`, the A2A gateway's ARN,
    is published as `authorizer.allowedWorkloadConfiguration` when known and left
    out when not (an additive field, so the version does not move).

    `gateway_url` is optional and omitted when empty: publishing a blank field would
    read like a broken deployment rather than an unused option.
    """
    conf.require_exchange(exchange, need_client=True)
    placeholder_card = {
        "name": _PLACEHOLDER_CARD,
        "skills": [{"id": _PLACEHOLDER_SKILL}],
    }
    # Straight from the generator the console's conformance check compares against.
    authorizer_template = conf.authorizer_for(placeholder_card, discovery_url, exchange)
    door_group = a2a_groups.agent_group_name(_PLACEHOLDER_CARD)
    skill_group = a2a_groups.group_name(_PLACEHOLDER_CARD, _PLACEHOLDER_SKILL)
    wildcard_group = a2a_groups.group_name(_PLACEHOLDER_CARD, a2a_groups.WILDCARD)
    card_schemes, card_sec = card_security(
        discovery_url=discovery_url, door_group=_templated(door_group))

    manifest: dict = {
        "manifestVersion": MANIFEST_VERSION,

        "deployment": {
            "region": region,
            "registryId": registry_id,
            "recordType": "AGENT",
            "userPoolId": user_pool_id,
        },

        # ---- what you must configure on YOUR runtime -----------------------
        "authorizer": {
            "type": "customJWTAuthorizer",
            "discoveryUrl": discovery_url,
            # Named explicitly because the two fields validate different claims and
            # are easy to swap: `allowedAudience` is checked against `aud` and
            # `allowedClients` against `client_id`. Here the audience is a resource
            # server identifier, not an app client id.
            "audienceField": "allowedAudience",
            "allowedAudience": authorizer_template["allowedAudience"],
            # Which token arrives, so a container knows what to verify: always an
            # ACCESS token the A2A gateway exchanged for on the end user's behalf
            # (RFC 8693). `aud` is the audience above, `client_id` is the gateway's
            # exchange client, and `sub`, `email`, the brand claim and
            # cognito:groups are the user's. The user's own idToken never reaches a
            # sub-agent; a container that still accepts one has a second door.
            "tokenUse": "access",
            "allowedClients": authorizer_template["allowedClients"],
            "allowedClientsNote": (
                "Set BOTH. The audience says the token was minted for sub-agents; "
                "the client says the A2A gateway minted it. Any workload of this "
                "deployment that can exchange tokens can ask for this audience, so "
                "the audience alone leaves your agent callable around the gateway, "
                "past its policies and its audit trail."),
            # Present when the deployment has an A2A gateway to name. The client
            # above says who MINTED the token; this says who must be PRESENTING it.
            **({"allowedWorkloadConfiguration":
                    authorizer_template["allowedWorkloadConfiguration"],
                "allowedWorkloadConfigurationNote": (
                    "Set it as published. Your runtime then answers only a request "
                    "the A2A gateway forwarded: the same token on a direct call is "
                    "refused with \"Transaction token required\". Without it, a "
                    "principal that can use the gateway's credential provider can call "
                    "your agent around the gateway. It needs nothing from your "
                    "container, and it works because the gateway's targets exchange "
                    "tokens rather than pass the caller's through.")}
               if "allowedWorkloadConfiguration" in authorizer_template else {}),
            "claimName": conf.CLAIM_NAME,
            "claimValueType": conf.CLAIM_VALUE_TYPE,
            "claimMatchOperator": conf.CLAIM_OPERATOR,
            "matchValueTemplate": [_templated(door_group)],
            "stable": True,
            "stabilityNote": (
                "This list has ONE entry and does not change as your card gains or "
                "loses skills, so a card edit is not also a runtime redeploy. "
                "Renaming the card DOES change it — a rename is a different agent to "
                "every enforcement point and existing grants will not follow it. It "
                "must be this door group, not your skill groups: a caller granted "
                f"every skill carries `{_templated(wildcard_group)}` and no per-skill "
                "group, so an authorizer listing skill groups refuses the callers "
                "granted the most."),
            "template": {"customJWTAuthorizer": {
                **{k: v for k, v in authorizer_template.items()
                   if k != "customClaims"},
                "customClaims": [{
                    **{k: v for k, v in authorizer_template["customClaims"][0].items()
                       if k != "authorizingClaimMatchValue"},
                    "authorizingClaimMatchValue": {
                        "claimMatchValue": {
                            "matchValueStringList": [_templated(door_group)]},
                        "claimMatchOperator": conf.CLAIM_OPERATOR,
                    },
                }],
            }},
        },

        # ---- the group naming both sides derive independently --------------
        "groups": {
            "prefix": a2a_groups.GROUP_PREFIX,
            "separator": a2a_groups.SEPARATOR,
            "doorGroup": _templated(door_group),
            "doorGroupPurpose": (
                "What your Runtime authorizer matches. Answers 'may this caller reach "
                "this agent at all'."),
            "skillGroup": _templated(skill_group),
            "skillGroupPurpose": (
                "What YOUR CONTAINER reads out of the same signed claim to decide "
                "which skills the caller holds. Do NOT list these in the authorizer. "
                "A caller granted every skill carries wildcardSkillGroup instead."),
            "wildcard": a2a_groups.WILDCARD,
            "wildcardSkillGroup": _templated(wildcard_group),
            "wildcardSkillGroupPurpose": (
                "Means EVERY skill your card publishes. A caller granted all of them "
                "carries this one group instead of one skillGroup per skill, which "
                "keeps the token small. Your container MUST expand it to your own "
                "card's skill ids before checking a skill: read literally it matches "
                "no skill, and you refuse your best-granted callers. The wildcard is "
                "only ever the WHOLE skill part, and only for the card it names; "
                "another card's wildcard grants nothing on yours. It reflects the "
                "card when the token was issued, so a skill you add is covered by "
                "already-issued wildcard tokens until they refresh."),
            "grantLayers": ["platform", "brand", "user"],
            "grantLayersNote": (
                "Which groups a user holds is computed at token issue from three "
                "layers: the platform, the user's brand, then the user. Per agent the "
                "most specific layer with an entry wins, and an empty entry blocks the "
                "agent for that brand or user. You only ever see the resulting groups; "
                "two users of different brands can hold different grants on you."),
            "namePattern": a2a_groups._SAFE.pattern,
            "maxLength": a2a_groups.MAX_GROUP_NAME,
            "note": (
                "A card name or skill id outside namePattern cannot be encoded as a "
                "group, so grants on it are SILENTLY SKIPPED — the user reads as "
                "granted in the console and is refused at the door."),
        },

        # ---- what the Registry will accept --------------------------------
        "card": {
            "requiredFields": ["name", "description", "version", "url", "skills",
                               "capabilities", "defaultInputModes",
                               "defaultOutputModes", "securitySchemes"],
            "namePattern": a2a_groups._SAFE.pattern,
            "skillIdPattern": a2a_groups._SAFE.pattern,
            # Copy these two into your card verbatim. They are the only part of this
            # document that belongs in the card as well as here — see `card_security`.
            "securitySchemes": card_schemes,
            "security": card_sec,
            "securityNote": (
                "DECLARATIVE. It tells a caller what to send; it does not enforce "
                "anything, and nothing on this platform reads it to make an "
                "authorization decision — your Runtime authorizer does that. So "
                "declaring a scheme does not protect your agent, and declaring the "
                "wrong one does not lock it: it strands every caller who believes "
                "you. Keep it true."),
            "urlNote": (
                "A gateway target URL once a target exists (see `gateway`), your "
                "Runtime's invocations URL until then. Either way it is what the "
                "conformance check resolves back to a runtime to read its "
                "authorizer; only the gateway form is callable by the orchestrator."),
            "rejectionNote": (
                "An incomplete card is rejected as 'does not match any supported "
                "version', which sounds like a version problem and is a completeness "
                "problem."),
        },

        # ---- how a delegated request arrives -----------------------------
        "invocation": {
            "protocol": "A2A",
            "method": "message/send",
            "authorization": (
                "Bearer <an access token the A2A gateway exchanged for on the END "
                "USER's behalf>. It names the user (`sub`, `email`), lives five "
                "minutes and is accepted by no other audience. There is no m2m token "
                "and no second header; the grant is the cognito:groups claim on that "
                "token. The user's own idToken is never forwarded."),
            "brandClaim": brands.CLAIM,
            "brandClaimNote": (
                "The END USER's brand id, on the same verified token. The platform "
                "writes it from a server-side binding, never from the client, and "
                "omits it for a user with no brand. Read it if your agent behaves "
                "differently per brand. It is not a grant: cognito:groups already "
                "reflects the brand's grant layer."),
            "requestHeaderAllowlist": ["Authorization"],
            "headerAllowlistNote": (
                "AgentCore's Runtime edge DROPS any header not on your runtime's "
                "allowlist, silently — the request arrives looking like one that chose "
                "not to send it. `Authorization` matters most: it is both the "
                "credential and the source of the grant claim."),
            "sessionIdMetadataKey": a2a_session.SESSION_ID_METADATA_KEY,
            "sessionIdNote": (
                "The orchestrator's session id travels in the A2A "
                f"`Message.metadata.{a2a_session.SESSION_ID_METADATA_KEY}`. Read it "
                "from there and log it, and your spans join the parent turn. It is "
                "ALSO sent as a platform session header, but no container can read "
                "that: the allowlist rejects `x-amzn-*` except the "
                "`X-Amzn-Bedrock-AgentCore-Runtime-Custom-` prefix."),
            "userUtteranceExtension": a2a_session.USER_UTTERANCE_EXTENSION_URI,
            "userUtteranceMetadataKey": a2a_session.USER_UTTERANCE_METADATA_KEY,
            "userUtteranceNote": (
                "By default you receive the orchestrator's restatement of the request, "
                "never the user's own words. If your agent must judge those words "
                "(sentiment, an explicit consent), declare this extension URI in your "
                "card's `capabilities.extensions`; the orchestrator then sends this "
                "turn's user message, cut to "
                f"{a2a_session.MAX_USER_UTTERANCE_CHARS} characters, in "
                f"`Message.metadata.{a2a_session.USER_UTTERANCE_METADATA_KEY}`. The "
                "declaration is on the record an administrator approves. The text is "
                "NOT verified: treat it as the caller's input, and use it only about "
                "the caller themselves."),
        },

        # ---- the lifecycle rules that decide whether you are callable -----
        "lifecycle": {
            "grantableStatuses": ["APPROVED"],
            "inFlightStatuses": sorted(registry_ns.IN_FLIGHT_STATUSES),
            "reapprovalGraceSeconds": grant_grace_seconds,
            "graceNote": (
                "Editing an APPROVED record knocks it back to DRAFT, which makes you "
                "undiscoverable until re-approved. Grants survive that window rather "
                "than being revoked, so an upgrade is downtime, not data loss."),
            "terminalStatuses": ["DEPRECATED"],
            "terminalNote": (
                "DEPRECATED is TERMINAL and the record then vanishes from the API "
                "entirely. Recovery means a new record with a NEW recordId, and grants "
                "are stored per recordId, so every grant is lost. Use `reject` to "
                "disable something reversibly."),
            "versioningNote": (
                "Upgrade in place (same recordId). A new record gets a new recordId, "
                "which orphans every existing grant while looking like success."),
        },

        "docs": DOCS,
    }

    if gateway_url:
        manifest["gateway"] = {
            "url": gateway_url,
            # False since 4.0. The orchestrator's token is minted for THIS gateway,
            # and only the gateway can mint the token a sub-agent's door admits, so
            # a card whose `url` names a runtime is registered and not callable.
            "optional": False,
            "targetUrlTemplate": f"{gateway_url.rstrip('/')}/{{targetName}}",
            "targetNameTemplate": "{cardName}",
            "note": (
                "Required for delegation. The orchestrator calls your card's `url` "
                "with a token minted for this gateway, and the gateway exchanges it "
                "for the one your runtime admits; a runtime URL in the card is "
                "refused at your own door. Register with your runtime URL first so "
                "the platform can read your authorizer and create a target for it "
                "(automatic once the record is APPROVED), then point `url` at "
                "targetUrlTemplate. The gateway is also this deployment's central "
                "A2A egress point, per-target audit and Cedar kill switch."),
        }

    return manifest
