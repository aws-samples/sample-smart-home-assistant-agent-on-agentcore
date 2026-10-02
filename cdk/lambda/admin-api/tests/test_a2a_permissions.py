"""Tests for the A2A permissions handlers in admin-api/index.py.

Covers:
  - GET /users/{userId}/permissions?action=a2a
  - PUT /users/{userId}/permissions?action=a2a
  - GET /registry/records?action=a2a-grants&recordId=X
"""
import json
from unittest.mock import MagicMock, patch

import pytest

_mock_table = MagicMock()
_mock_ac = MagicMock()


@pytest.fixture(autouse=True)
def _reset():
    _mock_table.reset_mock()
    _mock_ac.reset_mock()
    # reset_mock() keeps side_effect; a test that wired get_item per-key must not
    # leak into the next test's return_value.
    _mock_table.get_item.side_effect = None
    # Same for the Cognito lookups the user-key resolver makes: a directory that
    # knows nobody unless a test says otherwise.
    _mock_ac.list_users.side_effect = None
    _mock_ac.list_users.return_value = {"Users": []}
    # A paginated call answered by a bare MagicMock never ends (its NextToken is
    # truthy), so membership listings answer "no groups" explicitly.
    _mock_ac.admin_list_groups_for_user.side_effect = None
    _mock_ac.admin_list_groups_for_user.return_value = {"Groups": []}


@pytest.fixture(scope="module", autouse=True)
def _install_mocks():
    import os, sys, importlib
    lambda_dir = os.path.abspath(
        os.path.join(os.path.dirname(__file__), os.pardir)
    )
    if sys.path[0] != lambda_dir:
        sys.path.insert(0, lambda_dir)
    sys.modules.pop("index", None)

    with patch("boto3.resource") as mres, patch("boto3.client") as mclient:
        mres.return_value.Table.return_value = _mock_table

        def client_factory(name, **kw):
            return _mock_ac

        mclient.side_effect = client_factory
        import index  # noqa: F401
        importlib.reload(index)
        yield
        sys.modules.pop("index", None)


def _get_event(user_id="alice-sub"):
    return {
        "httpMethod": "GET",
        "resource": "/users/{userId}/permissions",
        "pathParameters": {"userId": user_id},
        "queryStringParameters": {"action": "a2a"},
        "requestContext": {"authorizer": {"claims": {
            "sub": "admin-sub",
            "cognito:groups": "admin",
        }}},
    }


def _put_event(user_id, body):
    return {
        "httpMethod": "PUT",
        "resource": "/users/{userId}/permissions",
        "pathParameters": {"userId": user_id},
        "queryStringParameters": {"action": "a2a"},
        "body": json.dumps(body),
        "requestContext": {"authorizer": {"claims": {
            "sub": "admin-sub",
            "cognito:groups": "admin",
        }}},
    }


def _grants_event(record_id):
    return {
        "httpMethod": "GET",
        "resource": "/registry/records",
        "queryStringParameters": {"action": "a2a-grants", "recordId": record_id},
        "requestContext": {"authorizer": {"claims": {
            "sub": "admin-sub",
            "cognito:groups": "admin",
        }}},
    }


def _approved_catalog_mocks():
    """Wire mock control-plane to return 2 APPROVED A2A records."""
    _mock_ac.list_registry_records.return_value = {
        "registryRecords": [
            {"recordId": "rec-energy", "name": "energy-optimization-agent",
             "description": "Energy", "status": "APPROVED", "updatedAt": None},
            {"recordId": "rec-security", "name": "home-security-agent",
             "description": "Security", "status": "APPROVED", "updatedAt": None},
        ]
    }

    def _get(registryId, recordId):
        cards = {
            "rec-energy": {
                "name": "energy-optimization-agent",
                "description": "Energy", "url": "https://x/energy", "version": "1",
                "skills": [
                    {"id": "estimate_savings", "name": "Estimate", "description": "", "examples": []},
                    {"id": "tariff_analysis", "name": "Tariff", "description": "", "examples": []},
                ],
            },
            "rec-security": {
                "name": "home-security-agent",
                "description": "Security", "url": "https://x/security", "version": "1",
                "skills": [
                    {"id": "risk_assessment", "name": "Risk", "description": "", "examples": []},
                    {"id": "incident_response", "name": "IR", "description": "", "examples": []},
                ],
            },
        }
        c = cards[recordId]
        return {"recordId": recordId, "descriptors": {"a2a": {
            "agentCard": {"inlineContent": json.dumps(c)}
        }}}

    _mock_ac.get_registry_record.side_effect = _get


def test_get_empty_row_returns_empty_grants_plus_catalog():
    import index
    _mock_table.get_item.return_value = {}
    _approved_catalog_mocks()

    resp = index.get_user_a2a_permissions(_get_event("alice-sub"))
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert body["userId"] == "alice-sub"
    assert body["a2aGrants"] == {}
    assert len(body["availableAgents"]) == 2
    ids = {a["recordId"] for a in body["availableAgents"]}
    assert ids == {"rec-energy", "rec-security"}


def test_get_with_existing_grants_returns_them_normalized():
    import index
    _mock_table.get_item.return_value = {
        "Item": {
            "userId": "alice-sub",
            "skillName": "__a2a_permissions__",
            "a2aGrants": {
                "rec-energy": ["tariff_analysis", "estimate_savings"],
            },
            "updatedAt": "2026-05-10T10:00:00Z",
        }
    }
    _approved_catalog_mocks()

    resp = index.get_user_a2a_permissions(_get_event("alice-sub"))
    body = json.loads(resp["body"])
    # Skills are sorted.
    assert body["a2aGrants"] == {"rec-energy": ["estimate_savings", "tariff_analysis"]}
    assert body["updatedAt"] == "2026-05-10T10:00:00Z"


def test_put_writes_valid_grants():
    import index
    _approved_catalog_mocks()

    resp = index.update_user_a2a_permissions(_put_event("alice-sub", {
        "a2aGrants": {
            "rec-energy": ["estimate_savings"],
            "rec-security": ["risk_assessment", "incident_response"],
        }
    }))
    assert resp["statusCode"] == 200, resp["body"]
    body = json.loads(resp["body"])
    assert body["a2aGrants"]["rec-energy"] == ["estimate_savings"]
    assert body["a2aGrants"]["rec-security"] == ["incident_response", "risk_assessment"]
    # Confirm DynamoDB was called.
    _mock_table.put_item.assert_called_once()
    args = _mock_table.put_item.call_args.kwargs["Item"]
    assert args["userId"] == "alice-sub"
    assert args["skillName"] == "__a2a_permissions__"
    assert args["updatedBy"] == "admin-sub"


def test_put_empty_deletes_row():
    import index
    _approved_catalog_mocks()

    resp = index.update_user_a2a_permissions(_put_event("alice-sub", {"a2aGrants": {}}))
    assert resp["statusCode"] == 200
    _mock_table.delete_item.assert_called_once_with(
        Key={"userId": "alice-sub", "skillName": "__a2a_permissions__"}
    )
    _mock_table.put_item.assert_not_called()


def test_put_rejects_unknown_record_id():
    import index
    _approved_catalog_mocks()

    resp = index.update_user_a2a_permissions(_put_event("alice-sub", {
        "a2aGrants": {"rec-ghost": ["estimate_savings"]}
    }))
    assert resp["statusCode"] == 400
    body = json.loads(resp["body"])
    assert any("rec-ghost" in d for d in body["details"])


def test_put_rejects_bad_skill_id():
    import index
    _approved_catalog_mocks()

    resp = index.update_user_a2a_permissions(_put_event("alice-sub", {
        "a2aGrants": {"rec-energy": ["not_a_real_skill"]}
    }))
    assert resp["statusCode"] == 400
    body = json.loads(resp["body"])
    assert any("not_a_real_skill" in d for d in body["details"])


def test_put_rejects_non_list_skills():
    import index
    _approved_catalog_mocks()

    resp = index.update_user_a2a_permissions(_put_event("alice-sub", {
        "a2aGrants": {"rec-energy": "estimate_savings"}
    }))
    assert resp["statusCode"] == 400


def test_put_rejects_non_dict_body():
    import index
    resp = index.update_user_a2a_permissions(_put_event("alice-sub", {
        "a2aGrants": "oops"
    }))
    assert resp["statusCode"] == 400


def test_grants_reverse_lookup_finds_matching_users():
    import index
    _mock_table.scan.return_value = {
        "Items": [
            {"userId": "alice", "skillName": "__a2a_permissions__",
             "a2aGrants": {"rec-energy": ["estimate_savings"]},
             "updatedAt": "2026-05-10T10:00:00Z"},
            {"userId": "bob", "skillName": "__a2a_permissions__",
             "a2aGrants": {"rec-energy": ["tariff_analysis"], "rec-security": ["risk_assessment"]},
             "updatedAt": "2026-05-10T11:00:00Z"},
            {"userId": "carol", "skillName": "__a2a_permissions__",
             "a2aGrants": {"rec-security": ["incident_response"]},
             "updatedAt": "2026-05-10T12:00:00Z"},
        ]
    }

    resp = index.list_a2a_grants_for_record(_grants_event("rec-energy"))
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert body["recordId"] == "rec-energy"
    users = {g["userId"]: g["skillIds"] for g in body["grants"]}
    assert users == {
        "alice": ["estimate_savings"],
        "bob": ["tariff_analysis"],
    }


def test_grants_reverse_lookup_empty():
    import index
    _mock_table.scan.return_value = {"Items": []}
    resp = index.list_a2a_grants_for_record(_grants_event("rec-energy"))
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert body["grants"] == []


def test_grants_reverse_lookup_requires_record_id():
    import index
    ev = _grants_event("")
    ev["queryStringParameters"]["recordId"] = ""
    resp = index.list_a2a_grants_for_record(ev)
    assert resp["statusCode"] == 400


def _cognito_users(*users):
    """Make the mocked directory answer `ListUsers` filters over these users.

    users: (username, sub, email) tuples.
    """
    import re

    def _list(**kw):
        field, value = re.match(r'(\w+) = "(.*)"', kw["Filter"]).groups()
        out = []
        for username, sub, email in users:
            attrs = {"sub": sub, "email": email, "username": username}
            if attrs.get(field) == value:
                out.append({"Username": username, "Attributes": [
                    {"Name": "sub", "Value": sub}, {"Name": "email", "Value": email}]})
        return {"Users": out}

    _mock_ac.list_users.side_effect = _list


SUB = "88c1a3e0-b041-707c-01ae-3ac4d821adbd"


def test_put_keys_the_row_by_sub_when_the_ui_passes_a_sub():
    """The agent and the pre-token trigger read grant intent by sub, so a row
    under anything else is a grant that silently does not apply."""
    import index
    _approved_catalog_mocks()
    _cognito_users(("alice", SUB, "alice@example.com"))

    with patch.object(index, "COGNITO_USER_POOL_ID", "pool"):
        resp = index.update_user_a2a_permissions(_put_event(SUB, {
            "a2aGrants": {"rec-energy": ["estimate_savings"]}}))
    assert resp["statusCode"] == 200, resp["body"]
    assert _mock_table.put_item.call_args.kwargs["Item"]["userId"] == SUB


def test_put_resolves_an_email_to_its_one_users_sub():
    """The console may still pass an email; the row must land under the sub."""
    import index
    _approved_catalog_mocks()
    _cognito_users(("alice", SUB, "alice@example.com"))

    with patch.object(index, "COGNITO_USER_POOL_ID", "pool"):
        resp = index.update_user_a2a_permissions(_put_event("alice@example.com", {
            "a2aGrants": {"rec-energy": ["estimate_savings"]}}))
    assert resp["statusCode"] == 200, resp["body"]
    item = _mock_table.put_item.call_args.kwargs["Item"]
    assert item["userId"] == SUB, (
        f"expected the sub (the key the agent reads); got {item['userId']}")


def test_put_global_bypasses_sub_resolution():
    """__global__ must not hit the Cognito list_users API."""
    import index
    _approved_catalog_mocks()
    _mock_ac.list_users.reset_mock()

    resp = index.update_user_a2a_permissions(_put_event("__global__", {
        "a2aGrants": {"rec-energy": ["estimate_savings"]}
    }))
    assert resp["statusCode"] == 200
    _mock_ac.list_users.assert_not_called()
    args = _mock_table.put_item.call_args.kwargs["Item"]
    assert args["userId"] == "__global__"


def test_an_email_two_users_share_is_refused_not_guessed():
    """Two brands, one email, two people. Picking either would hand that person's
    grants to whoever asked, so the save is refused and nothing is written."""
    import index
    _approved_catalog_mocks()
    _cognito_users(("alice", "sub-brand-a", "same@example.com"),
                   ("AWS-B_alice", "sub-brand-b", "same@example.com"))

    with patch.object(index, "COGNITO_USER_POOL_ID", "pool"):
        resp = index.handler(_put_event("same@example.com", {
            "a2aGrants": {"rec-energy": ["estimate_savings"]}}), None)
    assert resp["statusCode"] == 409, resp["body"]
    body = json.loads(resp["body"])
    assert body["error"] == "AmbiguousEmail"
    assert "sub-brand-a" in body["message"] and "sub-brand-b" in body["message"]
    _mock_table.put_item.assert_not_called()


def test_resolve_ddb_user_key_refuses_an_ambiguous_email():
    import index
    import user_keys
    _cognito_users(("alice", "sub-brand-a", "same@example.com"),
                   ("AWS-B_alice", "sub-brand-b", "same@example.com"))
    with patch.object(index, "COGNITO_USER_POOL_ID", "pool"):
        with pytest.raises(user_keys.AmbiguousEmail):
            index._resolve_ddb_user_key("same@example.com")
        # Each user is still addressable, by sub.
        assert index._resolve_ddb_user_key("sub-brand-b") == "sub-brand-b"


def test_an_email_nobody_has_is_refused_rather_than_written_under_the_email():
    import index
    _approved_catalog_mocks()
    _cognito_users()
    with patch.object(index, "COGNITO_USER_POOL_ID", "pool"):
        resp = index.handler(_put_event("ghost@example.com", {
            "a2aGrants": {"rec-energy": ["estimate_savings"]}}), None)
    assert resp["statusCode"] == 404, resp["body"]
    _mock_table.put_item.assert_not_called()


def test_a_federated_username_resolves_to_its_sub():
    """Cognito's admin APIs take the username; the row is keyed by the sub."""
    import index
    _cognito_users(("AWS-B_abc", "sub-brand-b", "same@example.com"))
    with patch.object(index, "COGNITO_USER_POOL_ID", "pool"):
        assert index._resolve_ddb_user_key("AWS-B_abc") == "sub-brand-b"


def test_a_brand_scope_passes_through_unresolved():
    """Checked against the brand registry in the skills table, never Cognito."""
    import brands
    import index
    brands._reset_cache_for_tests()
    _mock_ac.list_users.reset_mock()
    _mock_table.query.side_effect = None
    _mock_table.query.return_value = {"Items": [
        {"userId": "__brand__", "skillName": "aws-b", "status": "active"}]}
    try:
        with patch.object(index, "COGNITO_USER_POOL_ID", "pool"):
            assert index._resolve_ddb_user_key("__brand_aws-b__") == "__brand_aws-b__"
            assert index._resolve_ddb_user_key("__global__") == "__global__"
    finally:
        brands._reset_cache_for_tests()
    _mock_ac.list_users.assert_not_called()


# ---------------------------------------------------------------------------
# An empty catalog and an unreadable catalog must not look the same
#
# Both used to produce `availableAgents: []` inside a 200. The console rendered
# "No approved A2A agents in the registry" either way, so a wrong REGISTRY_ID and
# a missing agent-registry:ListRegistryRecords grant both presented as "nothing to
# approve yet" — and the only evidence was a warning in a Lambda log. That
# ambiguity cost a real misdiagnosis: the empty list was attributed to a stale
# botocore and a missing IAM action, when the registry id was simply pointing at a
# different registry.
# ---------------------------------------------------------------------------

def test_a_genuinely_empty_registry_reports_no_error():
    """The ordinary empty case must stay quiet, or the warning means nothing."""
    import index
    _mock_table.get_item.return_value = {}
    _mock_ac.list_registry_records.side_effect = None
    _mock_ac.list_registry_records.return_value = {"registryRecords": []}

    resp = index.get_user_a2a_permissions(_get_event("alice-sub"))
    body = json.loads(resp["body"])
    assert resp["statusCode"] == 200
    assert body["availableAgents"] == []
    assert body["catalogError"] == ""


def test_an_unreadable_registry_reports_why():
    import index
    _mock_table.get_item.return_value = {}
    _mock_ac.list_registry_records.side_effect = Exception(
        "ResourceNotFoundException: Registry with ID gqrzwR9mtoL1Y0UK not found.")

    resp = index.get_user_a2a_permissions(_get_event("alice-sub"))
    body = json.loads(resp["body"])
    # Still a 200: the page needs the user's existing grants regardless, and
    # failing the whole request would hide them too.
    assert resp["statusCode"] == 200
    assert body["availableAgents"] == []
    assert body["catalogError"], "a Registry failure must be reported, not swallowed"
    assert "gqrzwR9mtoL1Y0UK" in body["catalogError"], (
        "the message must carry enough detail to tell the causes apart")
    _mock_ac.list_registry_records.side_effect = None


def test_existing_grants_survive_a_catalog_failure():
    """The stale-grant filter must not fire when the catalog simply failed to
    load — otherwise one Registry error looks like a mass revocation."""
    import index
    _mock_table.get_item.return_value = {"Item": {
        "userId": "alice@example.com",
        "a2aGrants": {"rec-energy": ["estimate_savings"]},
    }}
    _mock_ac.list_registry_records.side_effect = Exception("AccessDeniedException")

    resp = index.get_user_a2a_permissions(_get_event("alice-sub"))
    body = json.loads(resp["body"])
    assert body["a2aGrants"] == {"rec-energy": ["estimate_savings"]}
    assert body["staleGrants"] == []
    assert body["catalogError"]
    _mock_ac.list_registry_records.side_effect = None


# ---------------------------------------------------------------------------
# A global save must not discard per-user overrides (found live 2026-08-13)
# ---------------------------------------------------------------------------

def test_a_global_save_reads_each_override_by_sub():
    """The bug an admin actually hit: a revoke that came back.

    Cognito's admin APIs take the `Username`; grant intent is stored under the
    user's SUB (the key the agent and the pre-token trigger read). For a federated
    user the two differ. A change to `__global__` once read each user's override
    under the wrong one, found nothing, fell back to global, and re-granted
    everything — discarding every per-user narrowing while reporting success.
    Observed live: `advisory_review` was removed from one user, the page saved it,
    and a later global save put the group back, so the specialist kept answering.
    """
    import index

    users = {"Username": "AWS-B_zihangh",
             "Attributes": [{"Name": "email", "Value": "zihangh@amazon.com"},
                            {"Name": "sub", "Value": "78d153c0-uuid"}]}
    with patch.object(index, "COGNITO_USER_POOL_ID", "pool"), \
         patch.object(index, "cognito_client") as cog:
        cog.list_users.return_value = {"Users": [users]}
        affected = index._affected_users("__global__")

    assert affected == [("AWS-B_zihangh", "78d153c0-uuid")], (
        "the Cognito username and the DynamoDB intent key must be carried "
        "separately; one string means a global save cannot see an override")


def test_a_per_user_save_resolves_to_the_key_the_write_path_used():
    import index
    import user_keys

    with patch.object(index, "_resolve_user", side_effect=lambda v: user_keys.ResolvedUser(
            key="78d153c0-uuid", username="AWS-B_zihangh")):
        assert index._affected_users("zihangh@amazon.com") == [
            ("AWS-B_zihangh", "78d153c0-uuid")]


def test_a_brand_scope_touches_no_memberships():
    import index
    assert index._affected_users("__brand_aws-b__") == []


def test_a_user_with_no_email_falls_back_to_the_username():
    """An override written under the literal username must still be honoured."""
    import index

    with patch.object(index, "COGNITO_USER_POOL_ID", "pool"), \
         patch.object(index, "cognito_client") as cog:
        cog.list_users.return_value = {"Users": [{"Username": "no-email-user",
                                                  "Attributes": []}]}
        assert index._affected_users("__global__") == [
            ("no-email-user", "no-email-user")]


# ---------------------------------------------------------------------------
# A per-user block must survive the write path (found live 2026-09-18)
#
# `effective_grants` treats `{agent: []}` as a real entry meaning "no skills on
# this sub-agent for this user", and every layer below the API — the merge rule,
# the materialiser, the pre-token trigger — has a test pinning that. The PUT
# handler then dropped every empty list before storing, so the one instruction
# that narrows a user below the global default could not be saved. Measured: an
# admin whose row omitted appliance-maintenance still carried all four of its
# groups in the token and the A2A gateway admitted them with a 200.
# ---------------------------------------------------------------------------

def _intent_rows(rows):
    """Wire get_item to answer per (userId, skillName) from `rows`."""
    def _get(Key):
        item = rows.get((Key["userId"], Key["skillName"]))
        return {"Item": item} if item else {}
    _mock_table.get_item.side_effect = _get


def test_put_keeps_an_empty_per_user_list_as_a_block():
    import index
    _approved_catalog_mocks()
    _intent_rows({})

    resp = index.update_user_a2a_permissions(_put_event("alice-sub", {
        "a2aGrants": {"rec-energy": [], "rec-security": ["risk_assessment"]},
    }))
    assert resp["statusCode"] == 200, resp["body"]
    item = _mock_table.put_item.call_args.kwargs["Item"]
    assert item["a2aGrants"] == {"rec-energy": [], "rec-security": ["risk_assessment"]}, (
        "an empty list is the only way to say 'nothing on this sub-agent' below a "
        "global grant; dropping it silently re-grants global")
    assert json.loads(resp["body"])["a2aGrants"]["rec-energy"] == []


def test_put_of_only_blocks_still_writes_a_row():
    """A row holding nothing but blocks is a real row, not an empty save."""
    import index
    _approved_catalog_mocks()
    _intent_rows({})

    resp = index.update_user_a2a_permissions(_put_event("alice-sub", {
        "a2aGrants": {"rec-energy": []},
    }))
    assert resp["statusCode"] == 200, resp["body"]
    _mock_table.put_item.assert_called_once()
    _mock_table.delete_item.assert_not_called()


def test_put_still_validates_the_record_behind_a_block():
    import index
    _approved_catalog_mocks()
    _intent_rows({})

    resp = index.update_user_a2a_permissions(_put_event("alice-sub", {
        "a2aGrants": {"rec-ghost": []},
    }))
    assert resp["statusCode"] == 400


def test_blocking_a_globally_granted_agent_signs_the_user_out():
    """The grant being taken away lived in the token claim, not in a membership.

    The materialiser signs a user out only when it REMOVED a membership. A global
    grant is never a membership, so blocking it per-user removes nothing and the
    user would keep the specialist until their token expired — the exact
    'revocation that silently does nothing for an hour' this page promises not to
    have. The handler has to compare effective access before and after.
    """
    import index
    _approved_catalog_mocks()
    _intent_rows({
        ("__global__", "__a2a_permissions__"): {
            "a2aGrants": {"rec-energy": ["estimate_savings"]}},
    })

    with patch.object(index, "COGNITO_USER_POOL_ID", "pool"), \
         patch.object(index, "_materialise_a2a_grants",
                      return_value={"ok": True, "users": [], "signedOut": []}), \
         patch.object(index.subagent_policy, "force_token_refresh",
                      return_value=True) as refresh:
        resp = index.update_user_a2a_permissions(_put_event("alice-sub", {
            "a2aGrants": {"rec-energy": []},
        }))

    assert resp["statusCode"] == 200, resp["body"]
    refresh.assert_called_once()
    assert refresh.call_args.args[2] == "alice-sub"
    assert json.loads(resp["body"])["groupSync"]["signedOut"] == ["alice-sub"]


def test_widening_a_user_does_not_sign_them_out():
    import index
    _approved_catalog_mocks()
    _intent_rows({
        ("__global__", "__a2a_permissions__"): {
            "a2aGrants": {"rec-energy": ["estimate_savings"]}},
    })

    with patch.object(index, "COGNITO_USER_POOL_ID", "pool"), \
         patch.object(index, "_materialise_a2a_grants",
                      return_value={"ok": True, "users": [], "signedOut": []}), \
         patch.object(index.subagent_policy, "force_token_refresh") as refresh:
        resp = index.update_user_a2a_permissions(_put_event("alice-sub", {
            "a2aGrants": {"rec-energy": ["estimate_savings", "tariff_analysis"]},
        }))

    assert resp["statusCode"] == 200, resp["body"]
    refresh.assert_not_called()


# ---------------------------------------------------------------------------
# Per-user skill policy: GET/PUT /users/{userId}/permissions?action=skills
#
# Skills are global UNION per-user, so before this there was no way to take a
# global skill away from one user — and `browser-use` / `code-interpreter` are
# global, so every user had browse_web and execute_python with no admin lever.
# ---------------------------------------------------------------------------

def _skills_event(method, user_id, body=None):
    ev = {
        "httpMethod": method,
        "resource": "/users/{userId}/permissions",
        "pathParameters": {"userId": user_id},
        "queryStringParameters": {"action": "skills"},
        "requestContext": {"authorizer": {"claims": {
            "sub": "admin-sub", "cognito:groups": "admin"}}},
    }
    if body is not None:
        ev["body"] = json.dumps(body)
    return ev


def test_get_skill_policy_with_no_row_disables_nothing():
    import index
    _mock_table.get_item.return_value = {}
    resp = index.get_user_skill_policy(_skills_event("GET", "alice-sub"))
    assert resp["statusCode"] == 200
    assert json.loads(resp["body"])["disabledSkills"] == []


def test_get_skill_policy_returns_the_stored_list_sorted():
    import index
    _mock_table.get_item.return_value = {"Item": {
        "disabledSkills": ["weather-lookup", "browser-use"], "updatedAt": "t"}}
    resp = index.get_user_skill_policy(_skills_event("GET", "alice-sub"))
    body = json.loads(resp["body"])
    assert body["disabledSkills"] == ["browser-use", "weather-lookup"]
    assert body["updatedAt"] == "t"


def test_put_skill_policy_writes_the_row_under_the_agent_key():
    """The agent reads `__skill_policy__` by the caller's sub; so is it written."""
    import index
    _cognito_users(("alice", "alice-sub", "alice@example.com"))
    with patch.object(index, "COGNITO_USER_POOL_ID", "pool"):
        resp = index.update_user_skill_policy(_skills_event(
            "PUT", "alice@example.com",
            {"disabledSkills": ["browser-use", "browser-use", " "]}))
    assert resp["statusCode"] == 200, resp["body"]
    item = _mock_table.put_item.call_args.kwargs["Item"]
    assert item["userId"] == "alice-sub"
    assert item["skillName"] == "__skill_policy__"
    assert item["disabledSkills"] == ["browser-use"]
    assert json.loads(resp["body"])["disabledSkills"] == ["browser-use"]


def test_put_skill_policy_with_an_empty_list_deletes_the_row():
    import index
    resp = index.update_user_skill_policy(_skills_event(
        "PUT", "alice-sub", {"disabledSkills": []}))
    assert resp["statusCode"] == 200
    _mock_table.delete_item.assert_called_once_with(
        Key={"userId": "alice-sub", "skillName": "__skill_policy__"})
    _mock_table.put_item.assert_not_called()


def test_put_skill_policy_rejects_non_list_and_global_scope():
    import index
    assert index.update_user_skill_policy(_skills_event(
        "PUT", "alice@example.com", {"disabledSkills": "browser-use"}))["statusCode"] == 400
    # A global disable list has no meaning: the global scope IS the baseline.
    assert index.update_user_skill_policy(_skills_event(
        "PUT", "__global__", {"disabledSkills": ["browser-use"]}))["statusCode"] == 400


def test_skills_action_is_dispatched_from_the_permissions_route():
    import index
    _mock_table.get_item.return_value = {}
    resp = index.handler(_skills_event("GET", "alice-sub"), None)
    assert resp["statusCode"] == 200, resp["body"]
    assert "disabledSkills" in json.loads(resp["body"])
