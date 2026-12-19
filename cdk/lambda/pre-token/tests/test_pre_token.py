"""Tests for the pre-token-generation trigger.

This Lambda sits on the authentication path, so its failure modes are unusually
expensive and unusually quiet:

  - It must NEVER raise. A pre-token-generation trigger that throws fails sign-in
    for the user who triggered it.
  - `groupsToOverride` REPLACES the claim. Any path that forgets to carry the
    incoming non-`a2a-` groups back removes `admin` from an administrator on their
    next token, with no error anywhere.
  - It must apply the SAME merge as the admin API's materialiser (per-user replaces
    global per sub-agent, an empty list meaning "none"), or global users and
    per-user users end up with different access from the same intent.
  - A Registry outage must not read as "nothing is grantable".
"""
import importlib
import os
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
LAMBDA_DIR = os.path.dirname(HERE)
REPO = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
for path in (LAMBDA_DIR,):
    if path not in sys.path:
        sys.path.insert(0, path)

_mock_table = MagicMock()
_mock_registry = MagicMock()

NOW = datetime.now(timezone.utc)


@pytest.fixture(scope="module", autouse=True)
def _load_module():
    os.environ["SKILLS_TABLE_NAME"] = "smarthome-skills-test"
    os.environ["REGISTRY_ID"] = "test-registry"
    os.environ["AWS_REGION"] = "us-west-2"
    os.environ.pop("A2A_CLAIM_INJECTION", None)
    # Every Lambda dir defines `index.py`, so a run that also collects the admin API
    # suite has one of them already imported under that name. Force this one to win
    # and drop it again afterwards — the same guard test_a2a_list.py uses, and
    # without it the failure is a confusing AttributeError on the wrong module.
    if sys.path[0] != LAMBDA_DIR:
        sys.path.insert(0, LAMBDA_DIR)
    sys.modules.pop("index", None)
    with patch("boto3.resource") as mres:
        mres.return_value.Table.return_value = _mock_table
        import index
        importlib.reload(index)
        assert os.path.dirname(os.path.abspath(index.__file__)) == LAMBDA_DIR, (
            f"imported the wrong index.py: {index.__file__}")
        yield index
        sys.modules.pop("index", None)


@pytest.fixture(autouse=True)
def _reset(_load_module):
    _mock_table.reset_mock(return_value=True, side_effect=True)
    _mock_registry.reset_mock(return_value=True, side_effect=True)
    _load_module._table = _mock_table
    _load_module._registry = _mock_registry
    _load_module._catalog_cache["bucket"] = None
    _load_module._catalog_cache["names"] = {}
    _load_module._catalog_cache["skills"] = {}
    os.environ.pop("A2A_CLAIM_INJECTION", None)


ENERGY = "energy-optimization-agent"
QA = "knowledge-qa-agent"


ALICE_SUB = "alice-sub"


def _intent(global_grants=None, user_grants=None, extra_rows=None):
    """Make the skills table answer for `__global__` and for one user.

    The user's row is keyed by their Cognito SUB — the key the trigger reads.
    """
    rows = {
        "__global__": {"a2aGrants": global_grants} if global_grants else {},
        ALICE_SUB: {"a2aGrants": user_grants} if user_grants else {},
        **(extra_rows or {}),
    }
    _mock_table.get_item.side_effect = lambda Key: (
        {"Item": rows.get(Key["userId"], {})} if rows.get(Key["userId"]) else {})


def _registry(records, skills=None):
    """records: [(recordId, cardName, status, age)]; skills: {recordId: [skill id]}.

    Cards publish no skills unless `skills` says so, which keeps the fold out of
    every test that is not about it: with nothing to cover, nothing is folded.
    """
    _mock_registry.list_registry_records.return_value = {
        "registryRecords": [
            {"recordId": rid, "name": name, "status": status,
             "updatedAt": NOW - age}
            for rid, name, status, age in records]}
    import json
    by_id = {rid: name for rid, name, _s, _a in records}
    published = skills or {}
    _mock_registry.get_registry_record.side_effect = lambda **kw: {
        "descriptors": {"a2aAgentCard": {"data": json.dumps(
            {"name": by_id[kw["recordId"]],
             "skills": [{"id": s} for s in published.get(kw["recordId"], [])]})}}}


def _event(groups=None, email="alice@example.com", sub=ALICE_SUB):
    attrs = {"email": email}
    if sub is not None:
        attrs["sub"] = sub
    return {
        "request": {
            "userAttributes": attrs,
            "groupConfiguration": {"groupsToOverride": list(groups or [])},
        },
        "response": {},
    }


def _claim(event):
    return (event["response"]["claimsOverrideDetails"]
                 ["groupOverrideDetails"]["groupsToOverride"])


# ---------------------------------------------------------------------------
# The whole point: global grants arrive with no membership behind them
# ---------------------------------------------------------------------------

def test_a_global_grant_is_injected_without_any_membership(_load_module):
    """Both shapes, because the claim has to satisfy both enforcement points.

    `a2a-<agent>` is what the sub-agent's Runtime authorizer matches; the per-skill
    group is what its container reads to derive the granted skills. Injecting only
    one of them gives a globally granted user either a door they cannot pass or a
    door that opens onto a refusal.
    """
    _intent(global_grants={"rec-energy": ["estimate_savings"]})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1))])

    out = _load_module.handler(_event(groups=[]))
    assert _claim(out) == [f"a2a-{ENERGY}", f"a2a-{ENERGY}.estimate_savings"]


def test_non_a2a_groups_are_carried_back_verbatim(_load_module):
    """`groupsToOverride` is a REPLACE. Forgetting this removes `admin`."""
    _intent(global_grants={"rec-energy": ["estimate_savings"]})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1))])

    out = _load_module.handler(_event(groups=["admin", "some-other-app-group"]))
    claim = _claim(out)
    assert "admin" in claim and "some-other-app-group" in claim
    assert f"a2a-{ENERGY}.estimate_savings" in claim


def test_a_real_a2a_membership_is_not_duplicated(_load_module):
    """A per-user grant IS a membership, so it arrives in the request too."""
    _intent(global_grants={"rec-energy": ["estimate_savings"]})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1))])

    out = _load_module.handler(
        _event(groups=["admin", f"a2a-{ENERGY}.estimate_savings"]))
    claim = _claim(out)
    assert claim.count(f"a2a-{ENERGY}.estimate_savings") == 1
    assert "admin" in claim


# ---------------------------------------------------------------------------
# The merge must match the materialiser exactly
# ---------------------------------------------------------------------------

def test_a_per_user_override_replaces_global_for_that_subagent(_load_module):
    _intent(global_grants={"rec-energy": ["estimate_savings", "tariff_analysis"],
                           "rec-qa": ["answer_from_docs"]},
            user_grants={"rec-energy": ["estimate_savings"]})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1)),
               ("rec-qa", QA, "APPROVED", timedelta(days=1))])

    claim = _claim(_load_module.handler(_event()))
    assert f"a2a-{ENERGY}.estimate_savings" in claim
    assert f"a2a-{ENERGY}.tariff_analysis" not in claim   # narrowed
    assert f"a2a-{QA}.answer_from_docs" in claim          # inherited


def test_an_empty_per_user_list_narrows_to_nothing(_load_module):
    """How an admin takes one sub-agent away from one user while global keeps it."""
    _intent(global_grants={"rec-energy": ["estimate_savings"]},
            user_grants={"rec-energy": []})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1))])

    assert _claim(_load_module.handler(_event())) == []


# ---------------------------------------------------------------------------
# Grantability, shared with the sweep
# ---------------------------------------------------------------------------

def test_a_rejected_record_is_not_injected(_load_module):
    """The global half of "non-APPROVED means uncallable". The sweep cannot do this
    one: there is no membership for it to revoke."""
    _intent(global_grants={"rec-energy": ["estimate_savings"]})
    _registry([("rec-energy", ENERGY, "REJECTED", timedelta(minutes=1))])

    assert _claim(_load_module.handler(_event())) == []


def test_a_fresh_draft_is_still_injected(_load_module):
    """Same re-approval window the sweep honours; approval is a human step."""
    _intent(global_grants={"rec-energy": ["estimate_savings"]})
    _registry([("rec-energy", ENERGY, "DRAFT", timedelta(minutes=5))])

    assert _claim(_load_module.handler(_event())) == \
        [f"a2a-{ENERGY}", f"a2a-{ENERGY}.estimate_savings"]


def test_a_stale_draft_is_not_injected(_load_module):
    _intent(global_grants={"rec-energy": ["estimate_savings"]})
    _registry([("rec-energy", ENERGY, "DRAFT", timedelta(hours=3))])

    assert _claim(_load_module.handler(_event())) == []


# ---------------------------------------------------------------------------
# Failure must never cost a sign-in
# ---------------------------------------------------------------------------

def test_a_dynamodb_failure_leaves_the_claim_untouched(_load_module):
    """Untouched, not emptied: emptying it would strip `admin` too."""
    _mock_table.get_item.side_effect = RuntimeError("table gone")
    event = _event(groups=["admin"])
    out = _load_module.handler(event)
    assert out is event
    assert "claimsOverrideDetails" not in (out.get("response") or {})


def test_a_registry_failure_falls_back_to_the_last_catalog_on_a_warm_container(
        _load_module):
    """A warm container can still decide, from the catalog it last read."""
    _intent(global_grants={"rec-energy": ["estimate_savings"]})
    _mock_registry.list_registry_records.side_effect = RuntimeError("throttled")
    _load_module._catalog_cache["names"] = {"rec-energy": ENERGY}

    claim = _claim(_load_module.handler(_event(groups=["admin"])))
    assert "admin" in claim
    assert f"a2a-{ENERGY}.estimate_savings" in claim


def test_a_registry_failure_on_a_COLD_container_leaves_the_claim_untouched(
        _load_module):
    """The bug this exists to prevent, measured in production on 2026-08-15.

    Lambda's bundled botocore had no `agent-registry-control` service model, so the
    catalog read raised on every invocation. The trigger answered with an empty
    group list — and because `groupsToOverride` REPLACES the claim, every user's
    token came back holding `admin` and nothing else. Eighteen real Cognito
    memberships, which have nothing to do with global grants, silently stopped
    appearing. Sign-in worked perfectly throughout.

    "I could not find out" must therefore leave the claim ALONE, not empty it.
    """
    _intent(global_grants={"rec-energy": ["estimate_savings"]})
    _mock_registry.list_registry_records.side_effect = RuntimeError(
        "Unknown service: 'agent-registry-control'")
    _load_module._catalog_cache["names"] = {}          # cold: nothing cached

    event = _event(groups=["admin", f"a2a-{ENERGY}.estimate_savings",
                           f"a2a-{QA}.answer_from_docs"])
    out = _load_module.handler(event)
    assert out is event
    assert "claimsOverrideDetails" not in (out.get("response") or {}), (
        "the claim was rewritten; the user's real a2a memberships would be dropped")


def test_an_empty_registry_leaves_the_claim_untouched(_load_module):
    """A registry that reports zero records is "cannot decide", not "nothing".

    Same conflation, different cause, same consequence — and the same guard the
    admin API's sweep applies before it revokes anything.
    """
    _intent(global_grants={"rec-energy": ["estimate_savings"]})
    _registry([])

    event = _event(groups=["admin", f"a2a-{ENERGY}.estimate_savings"])
    out = _load_module.handler(event)
    assert out is event
    assert "claimsOverrideDetails" not in (out.get("response") or {})


def test_a_grant_on_a_deleted_record_is_dropped_not_treated_as_a_failure(
        _load_module):
    """A record the catalog does not name is legitimately not grantable.

    Distinct from an unusable catalog: here the registry answered, listing other
    records, and this recordId simply is not among them. The empty result must be
    applied — a recordId is minted per record, so a redeploy that recreated one
    leaves the old id pointing at nothing.
    """
    _intent(global_grants={"rec-deleted": ["estimate_savings"]})
    _registry([("rec-qa", QA, "APPROVED", timedelta(days=1))])

    claim = _claim(_load_module.handler(_event(groups=["admin"])))
    assert claim == ["admin"]


def test_a_malformed_event_does_not_raise(_load_module):
    for bad in ({}, {"request": None}, {"request": {"userAttributes": None}}):
        assert _load_module.handler(bad) is bad


def test_no_sub_yields_no_per_user_override_but_preserves_the_rest(_load_module):
    """No identity means no per-user grants — never a shared default."""
    _intent(global_grants={"rec-energy": ["estimate_savings"]})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1))])

    claim = _claim(_load_module.handler(_event(groups=["admin"], sub=None)))
    # Global grants still apply to an authenticated user: the intent is
    # "everyone". What is absent is any per-user override.
    assert "admin" in claim


# ---------------------------------------------------------------------------
# Per-user intent is keyed by SUB, never by email
#
# Brands share this pool, and a federated brand can bring a user with the same
# email as another brand's user. Keyed by email, one would carry the other's
# grants (or narrowing) in every token.
# ---------------------------------------------------------------------------

def test_the_per_user_override_is_read_by_sub_not_email(_load_module):
    """An email-keyed override (a legacy row) must not apply; the sub's must."""
    _intent(global_grants={"rec-energy": ["estimate_savings", "tariff_analysis"]},
            user_grants={"rec-energy": ["estimate_savings"]},
            extra_rows={"alice@example.com": {"a2aGrants": {"rec-energy": []}}})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1))])

    claim = _claim(_load_module.handler(_event()))
    assert claim == [f"a2a-{ENERGY}", f"a2a-{ENERGY}.estimate_savings"]
    read = [c.kwargs["Key"]["userId"] for c in _mock_table.get_item.call_args_list
            if c.kwargs["Key"]["skillName"] == "__a2a_permissions__"]
    assert ALICE_SUB in read
    assert "alice@example.com" not in read, "grant intent was read by email"


def test_two_users_with_one_email_get_their_own_overrides(_load_module):
    """Same email, different subs, different brands: different claims."""
    _intent(global_grants={"rec-energy": ["estimate_savings"]},
            extra_rows={"bob-sub-brand-b": {"a2aGrants": {"rec-energy": []}}})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1))])

    alice = _claim(_load_module.handler(_event(email="same@example.com")))
    bob = _claim(_load_module.handler(
        _event(email="same@example.com", sub="bob-sub-brand-b")))
    assert alice == [f"a2a-{ENERGY}", f"a2a-{ENERGY}.estimate_savings"]
    assert bob == [], "bob's narrowing must not leak to alice, nor alice's grant to bob"


def test_the_kill_switch_leaves_the_claim_untouched(_load_module):
    os.environ["A2A_CLAIM_INJECTION"] = "off"
    _intent(global_grants={"rec-energy": ["estimate_savings"]})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1))])

    event = _event(groups=["admin"])
    out = _load_module.handler(event)
    assert out is event
    assert "claimsOverrideDetails" not in (out.get("response") or {})


# ---------------------------------------------------------------------------
# Identity-pool fields must survive a group override
# ---------------------------------------------------------------------------

def test_iam_roles_and_preferred_role_are_carried_through(_load_module):
    _intent(global_grants={})
    _registry([])
    event = _event(groups=["admin"])
    event["request"]["groupConfiguration"]["iamRolesToOverride"] = ["arn:aws:iam::1:role/r"]
    event["request"]["groupConfiguration"]["preferredRole"] = "arn:aws:iam::1:role/r"

    out = _load_module.handler(event)
    override = out["response"]["claimsOverrideDetails"]["groupOverrideDetails"]
    assert override["iamRolesToOverride"] == ["arn:aws:iam::1:role/r"]
    assert override["preferredRole"] == "arn:aws:iam::1:role/r"


# ---------------------------------------------------------------------------
# The brand claim
# ---------------------------------------------------------------------------

def _brand_event(sub="sub-1", identities=None, email="alice@example.com"):
    ev = _event(email=email)
    ev["request"]["userAttributes"]["sub"] = sub
    if identities is not None:
        import json
        ev["request"]["userAttributes"]["identities"] = json.dumps(identities)
    return ev


def _brand_claim(event):
    return ((event.get("response") or {}).get("claimsOverrideDetails") or {}).get(
        "claimsToAddOrOverride", {}).get("brand")


def test_a_bound_user_gets_their_brand(_load_module, monkeypatch):
    monkeypatch.setattr(_load_module.brands, "binding", lambda t, s: "aws-a")
    _intent()
    out = _load_module.handler(_brand_event())
    assert _brand_claim(out) == "aws-a"


def test_a_federated_user_is_bound_on_first_token_by_their_idp(_load_module, monkeypatch):
    monkeypatch.setattr(_load_module.brands, "binding", lambda t, s: None)
    monkeypatch.setattr(_load_module.brands, "registry",
                        lambda t: {"aws-b": {"idpName": "AWS-B", "appClientIds": ["cb"]}})
    bound = {}
    monkeypatch.setattr(_load_module.brands, "bind",
                        lambda t, s, b, src: bound.update(s=s, b=b, src=src) or b)
    _intent()
    out = _load_module.handler(_brand_event(identities=[{"providerName": "AWS-B"}]))
    assert _brand_claim(out) == "aws-b"
    assert bound == {"s": "sub-1", "b": "aws-b", "src": "federated:AWS-B"}


def test_no_binding_and_no_brand_idp_means_no_claim(_load_module, monkeypatch):
    monkeypatch.setattr(_load_module.brands, "binding", lambda t, s: None)
    _intent()
    out = _load_module.handler(_brand_event())
    assert _brand_claim(out) is None


def test_the_brand_claim_survives_the_catalog_unavailable_early_return(_load_module, monkeypatch):
    """That path returns the event untouched for groups; the brand must stay."""
    monkeypatch.setattr(_load_module.brands, "binding", lambda t, s: "aws-a")
    _intent(global_grants={"rec-energy": ["estimate_savings"]})
    _mock_registry.list_registry_records.side_effect = RuntimeError("registry down")
    out = _load_module.handler(_brand_event())
    assert _brand_claim(out) == "aws-a"


def test_a_brand_lookup_failure_never_fails_sign_in(_load_module, monkeypatch):
    def boom(t, s):
        raise RuntimeError("ddb down")
    monkeypatch.setattr(_load_module.brands, "binding", boom)
    _intent()
    out = _load_module.handler(_brand_event())
    assert _brand_claim(out) is None


# ---------------------------------------------------------------------------
# The brand layer: platform, then the user's bound brand, then the user
# ---------------------------------------------------------------------------

BRAND_B = "__brand_aws-b__"


def _bound(monkeypatch, module, brand):
    monkeypatch.setattr(module.brands, "binding", lambda t, s: brand)


def test_a_brand_grant_reaches_a_user_bound_to_that_brand(_load_module, monkeypatch):
    _bound(monkeypatch, _load_module, "aws-b")
    _intent(extra_rows={BRAND_B: {"a2aGrants": {"rec-energy": ["estimate_savings"]}}})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1))])

    assert _claim(_load_module.handler(_event())) == \
        [f"a2a-{ENERGY}", f"a2a-{ENERGY}.estimate_savings"]


def test_a_brand_block_narrows_a_platform_grant(_load_module, monkeypatch):
    """`[]` at the brand layer blocks the sub-agent for every user of the brand."""
    _bound(monkeypatch, _load_module, "aws-b")
    _intent(global_grants={"rec-energy": ["estimate_savings"],
                           "rec-qa": ["answer_from_docs"]},
            extra_rows={BRAND_B: {"a2aGrants": {"rec-energy": []}}})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1)),
               ("rec-qa", QA, "APPROVED", timedelta(days=1))])

    assert _claim(_load_module.handler(_event())) == \
        [f"a2a-{QA}", f"a2a-{QA}.answer_from_docs"]


def test_the_user_layer_replaces_the_brand_layer(_load_module, monkeypatch):
    _bound(monkeypatch, _load_module, "aws-b")
    _intent(user_grants={"rec-energy": ["tariff_analysis"]},
            extra_rows={BRAND_B: {"a2aGrants": {"rec-energy": ["estimate_savings"]}}})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1))])

    assert _claim(_load_module.handler(_event())) == \
        [f"a2a-{ENERGY}", f"a2a-{ENERGY}.tariff_analysis"]


def test_an_unbound_user_reads_no_brand_layer(_load_module, monkeypatch):
    _bound(monkeypatch, _load_module, None)
    _intent(extra_rows={BRAND_B: {"a2aGrants": {"rec-energy": ["estimate_savings"]}}})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1))])

    assert _claim(_load_module.handler(_event())) == []
    read = {c.kwargs["Key"]["userId"] for c in _mock_table.get_item.call_args_list
            if c.kwargs["Key"]["skillName"] == "__a2a_permissions__"}
    assert read == {"__global__", ALICE_SUB}


def test_another_brands_grants_never_reach_this_user(_load_module, monkeypatch):
    _bound(monkeypatch, _load_module, "aws-a")
    _intent(extra_rows={BRAND_B: {"a2aGrants": {"rec-energy": ["estimate_savings"]}}})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1))])

    assert _claim(_load_module.handler(_event())) == []


def test_a_brand_that_cannot_be_looked_up_leaves_the_claim_untouched(
        _load_module, monkeypatch):
    """Unknown is not "no brand": the brand may block what the platform grants, so
    building the claim without it could widen access."""
    def boom(t, s):
        raise RuntimeError("ddb down")
    monkeypatch.setattr(_load_module.brands, "binding", boom)
    _intent(global_grants={"rec-energy": ["estimate_savings"]})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1))])

    event = _event(groups=["admin", f"a2a-{QA}.answer_from_docs"])
    out = _load_module.handler(event)
    assert out is event
    assert "groupOverrideDetails" not in (
        (out.get("response") or {}).get("claimsOverrideDetails") or {})


# ---------------------------------------------------------------------------
# The fold: a fully granted sub-agent is `a2a-<card>` + `a2a-<card>.*`
# ---------------------------------------------------------------------------

ENERGY_SKILLS = ["estimate_savings", "tariff_analysis", "usage_audit"]


def test_a_grant_covering_every_catalog_skill_is_folded(_load_module):
    _intent(global_grants={"rec-energy": list(ENERGY_SKILLS)})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1))],
              skills={"rec-energy": ENERGY_SKILLS})

    assert _claim(_load_module.handler(_event(groups=["admin"]))) == \
        ["admin", f"a2a-{ENERGY}", f"a2a-{ENERGY}.*"]


def test_a_partial_grant_keeps_its_per_skill_groups(_load_module):
    _intent(global_grants={"rec-energy": ["estimate_savings", "usage_audit"]})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1))],
              skills={"rec-energy": ENERGY_SKILLS})

    assert _claim(_load_module.handler(_event())) == [
        f"a2a-{ENERGY}", f"a2a-{ENERGY}.estimate_savings",
        f"a2a-{ENERGY}.usage_audit"]


def test_the_fold_follows_the_merged_grant_not_any_one_layer(_load_module, monkeypatch):
    """The platform grants everything; the brand narrows; the fold must see the
    narrowed grant, or the brand's narrowing is undone by a `*`."""
    _bound(monkeypatch, _load_module, "aws-b")
    _intent(global_grants={"rec-energy": list(ENERGY_SKILLS)},
            extra_rows={BRAND_B: {"a2aGrants": {"rec-energy": ["estimate_savings"]}}})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1))],
              skills={"rec-energy": ENERGY_SKILLS})

    assert _claim(_load_module.handler(_event())) == \
        [f"a2a-{ENERGY}", f"a2a-{ENERGY}.estimate_savings"]


def test_a_warm_fallback_folds_against_the_catalog_it_last_read(_load_module):
    _intent(global_grants={"rec-energy": list(ENERGY_SKILLS)})
    _mock_registry.list_registry_records.side_effect = RuntimeError("throttled")
    _load_module._catalog_cache["names"] = {"rec-energy": ENERGY}
    _load_module._catalog_cache["skills"] = {ENERGY: list(ENERGY_SKILLS)}

    assert _claim(_load_module.handler(_event())) == \
        [f"a2a-{ENERGY}", f"a2a-{ENERGY}.*"]


def test_a_card_skill_the_user_was_not_granted_prevents_the_fold(_load_module):
    """The card gained a skill nobody granted yet: the next token goes back to
    per-skill groups, so the `*` an older token carried stops covering it."""
    _intent(global_grants={"rec-energy": ["estimate_savings", "tariff_analysis"]})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1))],
              skills={"rec-energy": ENERGY_SKILLS})

    claim = _claim(_load_module.handler(_event()))
    assert f"a2a-{ENERGY}.*" not in claim
    assert f"a2a-{ENERGY}.tariff_analysis" in claim


# ---------------------------------------------------------------------------
# Token size: warned about here, before the voice client refuses it
# ---------------------------------------------------------------------------

def _many_agents(n, skills_each):
    records, skills, grants = [], {}, {}
    for i in range(n):
        rid, name = f"rec-{i}", f"specialist-number-{i:02d}-agent"
        ids = [f"skill_with_a_long_name_{j}" for j in range(skills_each)]
        records.append((rid, name, "APPROVED", timedelta(days=1)))
        skills[rid] = ids
        grants[rid] = ids[:-1]          # never the full set, so nothing folds
    return records, skills, grants


def test_a_claim_past_the_threshold_is_logged_as_a_warning(_load_module, caplog):
    records, skills, grants = _many_agents(8, 4)
    _intent(global_grants=grants)
    _registry(records, skills=skills)

    with caplog.at_level("WARNING"):
        claim = _claim(_load_module.handler(_event(groups=["admin"])))
    assert _load_module.claim_bytes(claim) > _load_module.GROUPS_CLAIM_WARN_BYTES
    assert "TOKEN SIZE" in caplog.text
    # Logged, never trimmed: dropping a group to fit would be a silent revocation.
    assert len(claim) == 1 + 8 * (1 + 3)


def test_a_small_claim_is_not_warned_about(_load_module, caplog):
    _intent(global_grants={"rec-energy": ["estimate_savings"]})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1))])

    with caplog.at_level("WARNING"):
        _load_module.handler(_event(groups=["admin"]))
    assert "TOKEN SIZE" not in caplog.text


def test_folding_keeps_a_full_grant_on_every_built_in_agent_under_the_threshold(
        _load_module):
    """The point of the fold, measured on the real cards: per-skill, a user granted
    everything carries 29 groups and passes the warning threshold; folded, 16."""
    import json as _json

    registry_dir = os.path.join(LAMBDA_DIR, "..", "..", "..", "a2a-agent-registry")
    records, skills, unfolded = [], {}, ["admin"]
    for entry in sorted(os.listdir(registry_dir)):
        path = os.path.join(registry_dir, entry, "card.json")
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as fh:
            card = _json.load(fh)
        ids = [s["id"] for s in card.get("skills") or []]
        records.append((f"rec-{entry}", card["name"], "APPROVED", timedelta(days=1)))
        skills[f"rec-{entry}"] = ids
        unfolded += [f"a2a-{card['name']}"] + [f"a2a-{card['name']}.{i}" for i in ids]
    assert len(records) >= 8
    _intent(global_grants=dict(skills))
    _registry(records, skills=skills)

    folded = _claim(_load_module.handler(_event(groups=["admin"])))
    assert len(folded) == 1 + 2 * len(records)
    assert _load_module.claim_bytes(unfolded) > _load_module.GROUPS_CLAIM_WARN_BYTES
    assert _load_module.claim_bytes(folded) < _load_module.GROUPS_CLAIM_WARN_BYTES


# ---------------------------------------------------------------------------
# Trigger versions: the answer follows the EVENT
# ---------------------------------------------------------------------------
# A V2 pool ignores a V1-shaped answer without failing: sign-in works and every
# token silently loses its brand and its computed groups (measured 2026-12-17). So
# these pin the shape per version, and that a V1 event is answered exactly as before.

def _v2(event, source="TokenGeneration_Authentication"):
    event["version"] = "2"
    event["triggerSource"] = source
    event["request"]["scopes"] = ["openid"]
    event["response"] = {"claimsAndScopeOverrideDetails": None}
    return event


def test_a_v1_event_is_still_answered_in_the_v1_shape(_load_module, monkeypatch):
    monkeypatch.setattr(_load_module.brands, "binding", lambda t, s: "aws-a")
    _intent(global_grants={"rec-energy": ["estimate_savings"]})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1))])
    event = _brand_event()
    event["version"] = "1"
    out = _load_module.handler(event)
    assert "claimsAndScopeOverrideDetails" not in out["response"]
    assert _brand_claim(out) == "aws-a"
    assert "admin" not in _claim(out)


def test_a_v2_event_gets_groups_and_brand_in_the_v2_shape(_load_module, monkeypatch):
    monkeypatch.setattr(_load_module.brands, "binding", lambda t, s: "aws-a")
    _intent(global_grants={"rec-energy": ["estimate_savings"]})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1))])
    event = _v2(_brand_event())
    event["request"]["groupConfiguration"]["groupsToOverride"] = ["admin"]
    out = _load_module.handler(event)["response"]
    assert "claimsOverrideDetails" not in out, "V2 ignores the V1 key; leaving it hides the bug"
    v2 = out["claimsAndScopeOverrideDetails"]
    groups = v2["groupOverrideDetails"]["groupsToOverride"]
    assert groups[0] == "admin" and any(g.startswith("a2a-" + ENERGY) for g in groups)
    assert v2["idTokenGeneration"]["claimsToAddOrOverride"] == {"brand": "aws-a"}
    assert v2["accessTokenGeneration"]["claimsToAddOrOverride"] == {
        "brand": "aws-a", "email": "alice@example.com"}


def test_a_token_exchange_is_answered_like_a_sign_in(_load_module, monkeypatch):
    monkeypatch.setattr(_load_module.brands, "binding", lambda t, s: "aws-b")
    _intent(global_grants={"rec-energy": ["estimate_savings"]})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1))])
    out = _load_module.handler(_v2(_brand_event(), "TokenGeneration_TokenExchange"))
    v2 = out["response"]["claimsAndScopeOverrideDetails"]
    assert v2["accessTokenGeneration"]["claimsToAddOrOverride"]["brand"] == "aws-b"
    assert any(g.startswith("a2a-" + ENERGY)
               for g in v2["groupOverrideDetails"]["groupsToOverride"])


def test_a_v2_user_with_no_brand_still_gets_groups_and_email(_load_module, monkeypatch):
    monkeypatch.setattr(_load_module.brands, "binding", lambda t, s: None)
    monkeypatch.setattr(_load_module.brands, "federated_provider", lambda a: None)
    _intent(global_grants={"rec-energy": ["estimate_savings"]})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1))])
    v2 = _load_module.handler(_v2(_brand_event()))["response"]["claimsAndScopeOverrideDetails"]
    assert "idTokenGeneration" not in v2
    assert v2["accessTokenGeneration"]["claimsToAddOrOverride"] == {"email": "alice@example.com"}
    assert v2["groupOverrideDetails"]["groupsToOverride"]


def test_a_v2_event_left_untouched_stays_untouched(_load_module):
    """"Cannot decide" must stay "exactly as if this trigger were not installed"."""
    _mock_table.get_item.side_effect = RuntimeError("dynamodb is down")
    event = _v2(_event(groups=["admin"]))
    out = _load_module.handler(event)
    assert out is event
    assert out["response"] == {"claimsAndScopeOverrideDetails": None}


def test_iam_roles_survive_the_v2_shape(_load_module):
    _intent(global_grants={"rec-energy": ["estimate_savings"]})
    _registry([("rec-energy", ENERGY, "APPROVED", timedelta(days=1))])
    event = _v2(_event(groups=["admin"]))
    event["request"]["groupConfiguration"].update(
        iamRolesToOverride=["arn:aws:iam::1:role/x"], preferredRole="arn:aws:iam::1:role/x")
    g = _load_module.handler(event)["response"]["claimsAndScopeOverrideDetails"][
        "groupOverrideDetails"]
    assert g["iamRolesToOverride"] == ["arn:aws:iam::1:role/x"]
    assert g["preferredRole"] == "arn:aws:iam::1:role/x"
