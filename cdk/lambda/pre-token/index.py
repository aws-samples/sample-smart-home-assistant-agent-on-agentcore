"""Pre token generation trigger: the A2A grant claim, written into `cognito:groups`.

Why this Lambda exists
----------------------
A global grant means "every user may reach this sub-agent". Materialising that as
one Cognito group membership per user is a constant written a million times, and the
admin API already could not do it at the scale it has: a single `__global__` save
fans out to EVERY user (a list-groups plus per-group add/remove, plus a forced
sign-out for anyone narrowed), and its own comment records that 39 users serially
already blew past API Gateway's 29s ceiling.

Cognito's quotas make that a wall rather than a slope. Measured from the service
quota tables, not from memory:

  - `AdminAddUserToGroup` / `AdminRemoveUserFromGroup` / `AdminUserGlobalSignOut`
    share the `UserUpdate` category at **25 RPS, account-wide per Region, NOT
    adjustable**. One million users is ~11 hours of nothing but this, competing with
    every other admin write.
  - **100 groups per user**, not adjustable. Per-user grants can live within it;
    global ones would spend it on a value that is the same for everybody.
  - Changing a user's group membership marks that user a monthly active user, so a
    full re-materialisation bills a million MAUs.

So global grants are not stored as memberships at all. They are computed here, at
token issue, and written into the `cognito:groups` claim — the same claim each
sub-agent Runtime's authorizer matches with `CONTAINS_ANY`, and the same claim the
orchestrator reads to decide which `a2a_*` tools to offer. Neither of those knows or
cares whether a group in the claim is backed by a membership.

Per-user grants stay real memberships. They are the minority, they need
`AdminUserGlobalSignOut` to take effect immediately, and keeping them in Cognito
keeps `ListUsersInGroup` working as the reverse lookup for "who can reach this
agent".

Three ways this could break sign-in, and what is done about each
---------------------------------------------------------------
1. **Raising.** A pre-token-generation trigger that throws fails authentication.
   Every path here is wrapped; the fallback returns the event untouched, which is
   exactly equivalent to this Lambda not being installed.
2. **Replacing the claim.** `groupsToOverride` is a REPLACE, not a merge. The
   incoming `request.groupConfiguration.groupsToOverride` is the user's real
   membership list, and it is carried back verbatim except for `a2a-` names. Drop
   that and one sign-in silently removes `admin` from an administrator.
3. **Depending on the Registry.** The grantability filter needs the record catalog.
   On a catalog failure the last successfully cached catalog is used instead of the
   filter, and the failure is logged at ERROR: the orchestrator applies its own
   APPROVED check when building tools, so a momentary Registry blip degrades to "no
   tool is offered" rather than to "every user loses every specialist until Registry
   recovers".

   A container whose FIRST catalog read fails has nothing cached, and there the
   trigger returns the event UNTOUCHED rather than injecting an empty list. That
   distinction is the whole safety property: this trigger REPLACES the claim, so
   answering "I could not find out" with [] strips every A2A grant from the token —
   including the per-user ones that are real Cognito memberships and have nothing to
   do with global grants. Measured on 2026-08-15, when a missing
   `agent-registry-control` service model in Lambda's bundled botocore did exactly
   that: sign-in worked perfectly and every specialist quietly became unreachable.

Three layers, then folded
-------------------------
The claim is computed from all three grant layers (shared/config_layers.py): the
platform (`__global__`), the user's BRAND (`__brand_<id>__`, the brand
`apply_brand_claim` just resolved from the binding) and the user (by sub), merged by
`subagent_policy.effective_grants` — per sub-agent the most specific layer that has
the key wins, `[]` meaning blocked. A user with no brand reads platform and user only.
A brand that could not be LOOKED UP is different from no brand: the brand's layer may
narrow what the platform grants, so reading without it could widen access, and the
claim is left untouched instead, as for an unreadable catalog.

Then `a2a_groups.compress` folds each sub-agent whose effective grant covers every
skill its Registry card publishes into `a2a-<card>.*` (see a2a_groups.py for the rule
and for why memberships never use it). The token rides in a WebSocket subprotocol for
voice, which refuses one over 4096 encoded characters; a large claim is logged as a
warning here, the only place that sees it before a user does (`GROUPS_CLAIM_WARN_BYTES`).

`A2A_CLAIM_INJECTION=off` disables the whole thing without a deploy.

Both trigger versions, and token exchange
-----------------------------------------
Everything above is decided once, in the V1 response shape (`_decide`), and `handler`
re-shapes it for the version the event carries. A V2 pool that receives a V1-shaped
answer does not fail: sign-in succeeds and the tokens simply carry no brand and none
of the computed groups (measured 2026-12-17), so the shape must follow the EVENT, not
a deploy-time constant, or flipping the pool's trigger version in either direction
strips every user's claims without one error.

V2 is what lets `brand` (and `email`) reach an ACCESS token. The agents no longer hold
the user's idToken: AgentCore Identity exchanges it (RFC 8693, `triggerSource`
`TokenGeneration_TokenExchange`) for a short-lived access token bound to one audience,
and this trigger runs again on every exchange, reading the same grant layers. So the
derived token carries the same `cognito:groups` and `brand` a fresh sign-in would, and
a revoked grant is gone from the next exchange rather than at the idToken's expiry.
"""

from __future__ import annotations

import json
import logging
import math
import os
import time

import boto3

import a2a_groups
import agent_registry as registry_ns
import brands
import config_layers
import subagent_policy

logger = logging.getLogger()
logger.setLevel(logging.INFO)

SKILLS_TABLE_NAME = os.environ.get("SKILLS_TABLE_NAME", "")
REGISTRY_ID = os.environ.get("REGISTRY_ID", "")
GLOBAL_SCOPE = subagent_policy.GLOBAL_SCOPE

# Cached across invocations on purpose: a warm container answers sign-ins without a
# Registry round trip. The bucket forces a miss at least once a minute, which is the
# same 60s staleness the orchestrator's own card cache accepts (`tools/a2a.py`).
_CATALOG_TTL_SECONDS = 60

# The voice client refuses an idToken whose base64url form passes 4096 characters
# (chatbot/src/api/wsBearer.ts). It encodes the whole JWT a second time to carry it
# in a WebSocket subprotocol, so every byte of claim JSON costs 4/3 * 4/3 = 16/9
# characters of that budget. Modelled on what a Cognito idToken here carries (sub,
# iss, aud, email, cognito:username, jti/origin_jti/event_id, the times, `brand`, and a
# federated user's `identities`), a token with NO groups is about 1,870 characters
# once encoded for voice: ~2,230 left, i.e. ~1,250 bytes of `cognito:groups`. A full
# grant on the eight built-in agents was 1,164 bytes per-skill and is 457 folded.
# Warning at 1,024 leaves about a fifth of the budget as headroom, so the warning
# arrives while every user can still connect rather than after the first cannot.
VOICE_TOKEN_LIMIT_CHARS = 4096
GROUPS_CLAIM_WARN_BYTES = 1024

_table = None
_registry = None


def _skills_table():
    global _table
    if _table is None:
        _table = boto3.resource(
            "dynamodb", region_name=os.environ.get("AWS_REGION", "us-west-2")
        ).Table(SKILLS_TABLE_NAME)
    return _table


def _registry_client():
    global _registry
    if _registry is None:
        _registry = registry_ns.registry_client(
            os.environ.get("AWS_REGION", "us-west-2"))
    return _registry


# `names` is {recordId: card name}; `skills` is {card name: [skill id]} from the same
# read, which is what `a2a_groups.compress` needs to tell a full grant from a partial.
_catalog_cache: dict = {"bucket": None, "names": {}, "skills": {}}


class CatalogUnavailable(RuntimeError):
    """The Registry could not be read, so no `a2a-` decision can be made at all.

    Distinguished from "this user is entitled to nothing" because the two must
    produce opposite behaviour. Answering an unreadable catalog with an empty group
    list looks identical to a legitimate revocation, and this trigger REPLACES the
    claim — so it would strip every A2A grant from every user's token, including the
    per-user ones that are real Cognito memberships and nothing to do with this
    Lambda. Measured on 2026-08-15: exactly that happened, and sign-in kept working
    perfectly while every specialist quietly became unreachable.
    """



def _grantable_record_names() -> dict[str, str]:
    """{recordId: AgentCard name} for every record whose skills may be granted.

    Raises on a Registry failure so the caller can tell "nothing is grantable" from
    "I could not find out" — those are the same value otherwise, and the difference
    decides whether a user keeps their specialists.

    Also raises when the registry reports ZERO agent records. An empty catalog and a
    half-provisioned one are the same value too, and the same guard exists in the
    admin API's sweep for the same reason. An empty GRANTABLE set out of a non-empty
    catalog is a real decision and is returned normally: that is what a rejected
    record, a stale draft or a narrowed-to-nothing override each produce.

    Each grantable card's skill ids are cached alongside (`_catalog_skills`), from
    the same read, so the fold and the grantability filter see one catalog.
    """
    bucket = int(time.time() // _CATALOG_TTL_SECONDS)
    if _catalog_cache["bucket"] == bucket:
        return _catalog_cache["names"]

    client = _registry_client()
    now = time.time()
    grace = registry_ns.grant_grace_seconds()
    names: dict[str, str] = {}
    skills: dict[str, list[str]] = {}
    seen = 0
    token = None
    while True:
        kwargs = {
            "registryId": REGISTRY_ID,
            "maxResults": 50,
            "filters": [{"name": "recordType",
                         "values": [registry_ns.RECORD_TYPE_AGENT]}],
        }
        if token:
            kwargs["nextToken"] = token
        resp = client.list_registry_records(**kwargs)
        for record in resp.get("registryRecords", []):
            record_id = record.get("recordId", "")
            if not record_id:
                continue
            seen += 1
            ok, reason = registry_ns.grantable(record, now, grace)
            if not ok:
                logger.info("record %s is not grantable (%s); its groups will not "
                            "be injected", record_id, reason)
                continue
            # The card name, because that is what a group name encodes and what the
            # sub-agent's authorizer was configured with. One extra GetRegistryRecord
            # per record per minute per container.
            try:
                detail = client.get_registry_record(
                    registryId=REGISTRY_ID, recordId=record_id)
                card_raw = registry_ns.read_agent_card(detail)
            except Exception as exc:  # noqa: BLE001
                logger.warning("could not read the card for %s: %s", record_id, exc)
                continue
            if not card_raw:
                continue
            try:
                card = json.loads(card_raw) or {}
            except ValueError:
                card = {}
            card_name = (card.get("name") or "") if isinstance(card, dict) else ""
            if card_name:
                names[record_id] = card_name
                skills[card_name] = [
                    str(s.get("id")) for s in (card.get("skills") or [])
                    if isinstance(s, dict) and s.get("id")]
        token = resp.get("nextToken")
        if not token:
            break

    if not seen:
        raise CatalogUnavailable("the registry reported zero AGENT records")

    _catalog_cache["bucket"] = bucket
    _catalog_cache["names"] = names
    _catalog_cache["skills"] = skills
    return names


def _catalog_skills() -> dict[str, list[str]]:
    """{card name: [skill id]} from the catalog `_grantable_record_names` last read.

    The fresh read or the last-known one, whichever produced the names in use. `{}`
    folds nothing, which is always correct: per-skill groups are the unfolded claim.
    """
    return _catalog_cache.get("skills") or {}


def _last_known_record_names() -> dict[str, str]:
    """The last catalog this container read successfully, or {}.

    The fallback when the Registry cannot be reached. `{}` on a cold container is
    the accepted limit of it — see the module docstring — and means no `a2a-` group
    is injected on that token rather than that the wrong ones are.
    """
    return _catalog_cache.get("names") or {}


def a2a_groups_for(sub: str, brand: str | None = None) -> list[str]:
    """The `a2a-` group names this user's grant INTENT entitles them to, folded.

    Platform, then `brand`'s layer, then the user's own override, the more specific
    REPLACING the less per sub-agent — `subagent_policy.effective_grants`, the same
    function the admin API materialises with. Two implementations of that merge would
    not fail loudly; one class of user would simply end up with more access than an
    admin granted. No brand (None, "", or not a brand id) reads no brand layer.

    Returned sorted, then `a2a_groups.compress`ed against the catalog's skills, so a
    fully granted sub-agent costs the token two groups however many skills it has.

    The override is read by the user's Cognito SUB, never their email. Several
    brands share this pool and a federated brand can bring a user whose email equals
    another brand's user's: keyed by email, one of them would carry the other's
    grants — or the other's narrowing — in every token.

    Raises `CatalogUnavailable` when the record catalog cannot be resolved. It does
    NOT return [] in that case — see that class.
    """
    table = _skills_table()
    layers = [subagent_policy.read_intent(table, scope)
              for scope in config_layers.scopes(brand or "", sub)]
    effective = subagent_policy.effective_grants(*layers)
    if not effective:
        return []

    try:
        names = _grantable_record_names()
    except Exception as exc:  # noqa: BLE001
        names = _last_known_record_names()
        if not names:
            raise CatalogUnavailable(str(exc)) from exc
        # A warm container can still answer from the last catalog it read. Loud,
        # because a claim built without a fresh grantability check is a state
        # someone must be able to see.
        logger.error("REGISTRY UNAVAILABLE while building the a2a claim for %s... "
                     "(%s) — falling back to the last catalog this container read",
                     sub[:8], exc)

    # An empty result here is a DECISION, not a failure: every granted record was
    # rejected, deprecated, past its window, or narrowed to nothing. The
    # "cannot decide" cases raise above, before this point.
    return a2a_groups.compress(
        sorted(subagent_policy.wanted_groups(effective, names)), _catalog_skills())


def claim_bytes(groups: list[str]) -> int:
    """The size of `cognito:groups` as JSON in the token payload, in bytes."""
    return len(json.dumps(list(groups), separators=(",", ":"),
                          ensure_ascii=False).encode("utf-8"))


def apply_brand_claim(event) -> str | None:
    """Put the user's brand into the ID token as the `brand` claim. Returns it.

    The brand comes from the user's BINDING (brands.py), never from the app client
    this sign-in used. A federated user with no binding yet is bound here, on their
    first token, to the brand that owns their IdP — the IdP is asserted by Cognito,
    not by the browser. A user with no binding and no brand-owning IdP gets no
    claim, and every downstream reader treats "no brand" as least privilege.

    Written into the event before the A2A logic runs, so none of that logic's early
    returns can drop it. Raises nothing the caller does not catch.
    """
    request = event.get("request") or {}
    attrs = request.get("userAttributes") or {}
    sub = (attrs.get("sub") or "").strip()
    if not sub or not SKILLS_TABLE_NAME:
        return None
    table = _skills_table()
    brand = brands.binding(table, sub)
    if not brand:
        provider = brands.federated_provider(attrs)
        if provider:
            owner = brands.brand_for_provider(brands.registry(table), provider)
            if owner:
                brand = brands.bind(table, sub, owner, f"federated:{provider}")
                logger.info("bound federated user %s... to %s via %s",
                            sub[:8], brand, provider)
    if brand:
        response_block = event.setdefault("response", {})
        override = response_block.setdefault("claimsOverrideDetails", {}) or {}
        response_block["claimsOverrideDetails"] = override
        claims = override.setdefault("claimsToAddOrOverride", {}) or {}
        override["claimsToAddOrOverride"] = claims
        claims[brands.CLAIM] = brand
    return brand


# Claims copied from the ID token's overrides into the ACCESS token under V2. An
# access token is what a token exchange issues for a gateway or a sub-agent, and Cedar
# (`getTag("brand")`), the memory actor and the brand-layered config all read `brand`
# from whatever token they are handed.
ACCESS_TOKEN_CLAIMS = (brands.CLAIM,)


def _is_v2(event) -> bool:
    """True when the pool invoked this trigger as V2_0 or V3_0.

    The event says so itself (`version` is "1", "2" or "3"), which is the only
    reliable source: the pool's setting can change without this function redeploying.
    """
    return isinstance(event, dict) and str(event.get("version") or "1").strip()[:1] in ("2", "3")


def shape_for_version(event):
    """Move a V1-shaped decision into the V2 response shape when the event is V2.

    V1 answers in `response.claimsOverrideDetails`; V2 and V3 read ONLY
    `response.claimsAndScopeOverrideDetails` and ignore the V1 key without an error.
    The group override is the same object in both. ID-token claims move to
    `idTokenGeneration`; `ACCESS_TOKEN_CLAIMS` and the user's email are also written
    to `accessTokenGeneration`. An event with no decision in it is returned as is.
    """
    if not _is_v2(event):
        return event
    response = event.get("response")
    if not isinstance(response, dict):
        return event
    v1 = response.pop("claimsOverrideDetails", None)
    if not isinstance(v1, dict) or not v1:
        return event
    v2: dict = {}
    id_claims = dict(v1.get("claimsToAddOrOverride") or {})
    if id_claims:
        v2["idTokenGeneration"] = {"claimsToAddOrOverride": id_claims}
    access_claims = {k: id_claims[k] for k in ACCESS_TOKEN_CLAIMS if id_claims.get(k)}
    email = str(((event.get("request") or {}).get("userAttributes") or {})
                .get("email") or "").strip()
    if email:
        # An access token has no `email` of its own. The agents record it against the
        # session rows an operator reads; identity itself is always the `sub`.
        access_claims["email"] = email
    if access_claims:
        v2["accessTokenGeneration"] = {"claimsToAddOrOverride": access_claims}
    if v1.get("groupOverrideDetails"):
        v2["groupOverrideDetails"] = v1["groupOverrideDetails"]
    response["claimsAndScopeOverrideDetails"] = v2
    return event


def handler(event, _context=None):
    """Cognito pre-token-generation, V1_0 and V2_0. Never raises.

    Fires on sign-in, on `TokenGeneration_RefreshTokens` and on
    `TokenGeneration_TokenExchange`, so a change to grant intent — or a record leaving
    the grantable set — takes effect on the user's next token or next exchange rather
    than needing a sign-out no one could afford at scale.
    """
    decided = _decide(event)
    try:
        return shape_for_version(decided)
    except Exception as exc:  # noqa: BLE001
        # Same promise as everywhere else in this file: never fail authentication.
        logger.exception("could not shape the response for trigger version %r (%s)",
                         (event or {}).get("version") if isinstance(event, dict) else None,
                         exc)
        return decided


def _decide(event):
    """The decision, in the V1 response shape. Never raises.

    Returns the event with `response.claimsOverrideDetails.groupOverrideDetails`
    set (and `claimsToAddOrOverride.brand`); `handler` re-shapes it for V2.
    """
    brand_known = True
    brand = None
    try:
        brand = apply_brand_claim(event)
    except Exception as exc:  # noqa: BLE001
        # No brand claim is the least-privilege outcome, so sign-in proceeds.
        logger.exception("could not resolve the brand claim (%s)", exc)
        brand_known = False

    try:
        if os.environ.get("A2A_CLAIM_INJECTION", "on").strip().lower() == "off":
            logger.info("A2A_CLAIM_INJECTION=off — leaving the claim untouched")
            return event
        if not brand_known:
            # Not "no brand". The brand's layer can NARROW what the platform grants
            # (`[]` blocks a sub-agent for the whole brand), so building the claim
            # without it could hand this user more than an admin allowed. Same answer
            # as an unreadable catalog: leave the claim to the real memberships.
            logger.error("brand unknown for this token — leaving the a2a claim "
                         "untouched so real memberships still apply")
            return event

        request = event.get("request") or {}
        # The sub, not the email: per-user grant intent is keyed by it (see
        # `a2a_groups_for`). Cognito asserts it; the client cannot choose it.
        sub = ((request.get("userAttributes") or {}).get("sub") or "").strip()
        # The user's REAL memberships, which is what `groupsToOverride` replaces.
        existing = list(
            (request.get("groupConfiguration") or {}).get("groupsToOverride") or [])

        # Everything that is not ours is carried back verbatim. Dropping this line
        # would have one sign-in remove `admin` from an administrator.
        preserved = [g for g in existing
                     if not str(g).startswith(a2a_groups.GROUP_PREFIX)]

        try:
            injected = a2a_groups_for(sub, brand)
        except CatalogUnavailable as exc:
            # Leave the claim ALONE. Not "inject nothing" — returning early here is
            # what makes the promise at the top of this file true: the user holds
            # exactly what their real memberships give them, which is what they
            # would hold if this trigger were not installed.
            logger.error("cannot decide a2a groups for %s... (%s) — leaving the "
                         "claim untouched so real memberships still apply",
                         sub[:8], exc)
            return event


        merged = preserved + [g for g in injected if g not in preserved]
        size = claim_bytes(merged)
        who = f"{sub[:8]}..." if sub else "<no sub>"
        logger.info("claim for %s (brand=%s): %d preserved + %d a2a group(s), "
                    "%d bytes", who, brand or "-", len(preserved), len(injected), size)
        if size > GROUPS_CLAIM_WARN_BYTES:
            # Logged, not trimmed: dropping a group to fit would be a silent
            # revocation. The voice client is the first thing to break, and it says
            # so to the user; this line is what lets an operator see it coming.
            logger.warning(
                "TOKEN SIZE: cognito:groups for %s is %d bytes over %d groups "
                "(warn above %d). That costs ~%d of the %d characters the voice "
                "client accepts; reduce per-skill grants or grant whole sub-agents, "
                "which fold to one group each", who, size, len(merged),
                GROUPS_CLAIM_WARN_BYTES, math.ceil(size * 16 / 9),
                VOICE_TOKEN_LIMIT_CHARS)

        response_block = event.setdefault("response", {})
        override = response_block.setdefault("claimsOverrideDetails", {}) or {}
        response_block["claimsOverrideDetails"] = override
        group_override = override.setdefault("groupOverrideDetails", {}) or {}
        override["groupOverrideDetails"] = group_override
        group_override["groupsToOverride"] = merged
        # Carried through untouched. These are only meaningful for identity-pool
        # role selection, and a group override that silently blanked them would
        # change which IAM role a federated user requests.
        incoming_roles = (request.get("groupConfiguration") or {}).get(
            "iamRolesToOverride")
        if incoming_roles is not None:
            group_override["iamRolesToOverride"] = list(incoming_roles)
        preferred = (request.get("groupConfiguration") or {}).get("preferredRole")
        if preferred:
            group_override["preferredRole"] = preferred

        return event
    except Exception as exc:  # noqa: BLE001
        # A raise here fails AUTHENTICATION. Returning the event untouched is
        # exactly equivalent to this trigger not being installed: the user signs in
        # and holds whatever their real memberships give them.
        logger.exception("pre-token-generation failed; leaving the claim "
                         "untouched (%s)", exc)
        return event
