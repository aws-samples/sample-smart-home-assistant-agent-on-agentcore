"""The brand layer through the admin API: every route that takes a scope.

Between the platform (`__global__`) and a user (their sub) sits one layer per brand,
`__brand_<id>__` (shared/config_layers.py). The admin API is where an admin writes
each layer, so a brand scope must be accepted exactly where `__global__` is, be
refused when it names no registered brand, and every read-only view of a lower
layer must show what the brand layer above it contributes — or the console shows
a user a picture their token does not match.

Driven through `index.handler`, against an in-memory skills table and Cognito, so
the HTTP status each refusal gets is part of what is pinned.
"""
import copy
import json
import re
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

def _matches(cond, item) -> bool:
    """Evaluate the boto3 condition objects this Lambda builds."""
    op, vals = cond.expression_operator, cond._values
    if op == "AND":
        return _matches(vals[0], item) and _matches(vals[1], item)
    if op == "OR":
        return _matches(vals[0], item) or _matches(vals[1], item)
    value = item.get(vals[0].name)
    if op == "=":
        return value == vals[1]
    if op == "begins_with":
        return isinstance(value, str) and value.startswith(vals[1])
    raise NotImplementedError(op)


class FakeTable:
    def __init__(self, items=()):
        self.items = {}
        for item in items:
            self.items[(item["userId"], item["skillName"])] = copy.deepcopy(item)

    def get_item(self, Key, **_kw):
        item = self.items.get((Key["userId"], Key["skillName"]))
        return {"Item": copy.deepcopy(item)} if item else {}

    def put_item(self, Item, ConditionExpression=None, **_kw):
        key = (Item["userId"], Item["skillName"])
        if ConditionExpression and key in self.items:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}},
                              "PutItem")
        self.items[key] = copy.deepcopy(Item)

    def delete_item(self, Key, **_kw):
        self.items.pop((Key["userId"], Key["skillName"]), None)

    def query(self, KeyConditionExpression, **_kw):
        return {"Items": [copy.deepcopy(i) for i in self.items.values()
                          if _matches(KeyConditionExpression, i)]}

    def scan(self, FilterExpression=None, **_kw):
        return {"Items": [copy.deepcopy(i) for i in self.items.values()
                          if FilterExpression is None or _matches(FilterExpression, i)]}

    def row(self, user_id, skill_name):
        return self.items.get((user_id, skill_name))


class FakeResource:
    """`index.dynamodb`: only BatchGetItem, over the one fake table."""

    def __init__(self, table, name):
        self._table, self._name = table, name
        self.batch_calls = 0
        self.meta = SimpleNamespace(client=SimpleNamespace(exceptions=SimpleNamespace(
            ConditionalCheckFailedException=type("CCF", (Exception,), {}))))

    def batch_get_item(self, RequestItems):
        self.batch_calls += 1
        keys = RequestItems[self._name]["Keys"]
        found = [self._table.get_item(Key=k).get("Item") for k in keys]
        return {"Responses": {self._name: [f for f in found if f]}, "UnprocessedKeys": {}}


class FakeCognito:
    class exceptions:
        UsernameExistsException = type("UsernameExistsException", (Exception,), {})
        UserNotFoundException = type("UserNotFoundException", (Exception,), {})
        GroupExistsException = type("GroupExistsException", (Exception,), {})

    def __init__(self, users):
        # (username, sub, email)
        self.users = list(users)
        self.groups: set = set()
        self.members = defaultdict(set)
        self.signed_out: list = []
        self.created: list = []

    def _out(self, u, s, e):
        return {"Username": u, "UserStatus": "CONFIRMED", "UserCreateDate": "2026-10-02",
                "Attributes": [{"Name": "sub", "Value": s}, {"Name": "email", "Value": e}]}

    def list_users(self, UserPoolId, Filter=None, **_kw):
        users = self.users
        if Filter:
            field, value = re.match(r'(\w+) = "(.*)"', Filter).groups()
            users = [x for x in users
                     if {"username": x[0], "sub": x[1], "email": x[2]}[field] == value]
        return {"Users": [self._out(*x) for x in users]}

    def admin_list_groups_for_user(self, Username, **_kw):
        return {"Groups": [{"GroupName": g} for g in sorted(self.members[Username])]}

    def create_group(self, GroupName, **_kw):
        if GroupName in self.groups:
            raise self.exceptions.GroupExistsException(GroupName)
        self.groups.add(GroupName)

    def admin_add_user_to_group(self, Username, GroupName, **_kw):
        self.members[Username].add(GroupName)

    def admin_remove_user_from_group(self, Username, GroupName, **_kw):
        self.members[Username].discard(GroupName)

    def admin_user_global_sign_out(self, Username, **_kw):
        self.signed_out.append(Username)

    def admin_create_user(self, Username, UserAttributes, **_kw):
        email = next(a["Value"] for a in UserAttributes if a["Name"] == "email")
        sub = f"sub-new-{len(self.created) + 1}"
        self.created.append((sub, sub, email))
        self.users.append((sub, sub, email))
        return {"User": self._out(sub, sub, email)}

    def admin_set_user_password(self, **_kw):
        pass


CARDS = [
    {"recordId": "rec-energy", "name": "energy-agent", "description": "",
     "skills": [{"id": "estimate", "name": "", "description": ""},
                {"id": "tariff", "name": "", "description": ""}]},
    {"recordId": "rec-security", "name": "security-agent", "description": "",
     "skills": [{"id": "risk", "name": "", "description": ""}]},
    {"recordId": "rec-lights", "name": "lights-agent", "description": "",
     "skills": [{"id": "scene", "name": "", "description": ""}]},
]

REGISTRY = [
    {"userId": "__brand__", "skillName": "aws-a", "displayName": "AWS-A",
     "appClientIds": ["client-a"], "login": "password", "color": "#ff9900",
     "status": "active"},
    {"userId": "__brand__", "skillName": "aws-b", "displayName": "AWS-B",
     "appClientIds": ["client-b"], "login": "oidc", "idpName": "AWSB-IdP",
     "color": "#0073bb", "status": "active"},
    {"userId": "__brand__", "skillName": "retired", "displayName": "Old",
     "appClientIds": [], "status": "disabled"},
]

BINDINGS = [
    {"userId": "sub-alice", "skillName": "__brand__", "brand": "aws-a", "source": "admin"},
    {"userId": "sub-bob", "skillName": "__brand__", "brand": "aws-b", "source": "federated:AWSB-IdP"},
    {"userId": "sub-carol", "skillName": "__brand__", "brand": "aws-b", "source": "federated:AWSB-IdP"},
]

USERS = [
    ("alice", "sub-alice", "alice@x.com"),
    ("AWSB-IdP_bob", "sub-bob", "bob@x.com"),
    ("AWSB-IdP_carol", "sub-carol", "carol@x.com"),
    ("dave", "sub-dave", "dave@x.com"),  # unbound
]


@pytest.fixture
def env():
    import brands
    import index

    brands._reset_cache_for_tests()
    table = FakeTable(REGISTRY + BINDINGS)
    resource = FakeResource(table, index.TABLE_NAME)
    cognito = FakeCognito(USERS)
    with patch.multiple(index, table=table, dynamodb=resource, cognito_client=cognito,
                        COGNITO_USER_POOL_ID="pool", GATEWAY_ID=""), \
            patch.object(index, "_fetch_grantable_a2a_cards", return_value=CARDS):
        yield SimpleNamespace(index=index, table=table, cognito=cognito, resource=resource)
    brands._reset_cache_for_tests()


def call(env, method, resource, path=None, query=None, body=None, admin=True):
    claims = {"sub": "admin-sub", "email": "admin@x.com"}
    if admin:
        claims["cognito:groups"] = "admin"
    resp = env.index.handler({
        "httpMethod": method, "resource": resource,
        "pathParameters": path or {}, "queryStringParameters": query,
        "body": json.dumps(body) if body is not None else None,
        "requestContext": {"authorizer": {"claims": claims}},
    }, None)
    return resp["statusCode"], json.loads(resp["body"])


def grants_row(scope, grants):
    return {"userId": scope, "skillName": "__a2a_permissions__", "a2aGrants": grants}


# ---------------------------------------------------------------------------
# Which keys are scopes
# ---------------------------------------------------------------------------

def test_a_reserved_key_that_is_no_scope_is_refused_as_not_a_user(env):
    status, body = call(env, "PUT", "/settings/{userId}", {"userId": "__system__"},
                        body={"modelId": "m"})
    assert status == 400 and body["error"] == "NotAUser"
    assert env.table.row("__system__", "__settings__") is None


def test_a_brand_scope_naming_no_registered_brand_is_refused(env):
    status, body = call(env, "PUT", "/settings/{userId}", {"userId": "__brand_aws-z__"},
                        body={"modelId": "m"})
    assert status == 400 and body["error"] == "UnknownBrand"
    status, _ = call(env, "PUT", "/settings/{userId}", {"userId": "__brand_retired__"},
                     body={"modelId": "m"})
    assert status == 400
    assert not [k for k in env.table.items if k[1] == "__settings__"]


def test_a_brand_scope_in_a_shape_no_reader_merges_is_refused(env):
    status, body = call(env, "PUT", "/users/{userId}/permissions",
                        {"userId": "__brand_AWS_B__"}, {"action": "a2a"},
                        body={"a2aGrants": {}})
    assert status == 400 and body["error"] == "UnknownBrand"


def test_an_email_two_brands_share_is_still_a_409(env):
    env.cognito.users.append(("AWSB-IdP_alice", "sub-alice-b", "alice@x.com"))
    status, body = call(env, "GET", "/settings/{userId}", {"userId": "alice@x.com"})
    assert status == 409 and body["error"] == "AmbiguousEmail"


# ---------------------------------------------------------------------------
# GET /brands
# ---------------------------------------------------------------------------

def test_get_brands_lists_each_active_brand_with_the_scope_it_is_written_under(env):
    status, body = call(env, "GET", "/brands")
    assert status == 200
    assert body["brands"] == [
        {"id": "aws-a", "displayName": "AWS-A", "login": "password", "color": "#ff9900",
         "appClientIds": ["client-a"], "scope": "__brand_aws-a__"},
        {"id": "aws-b", "displayName": "AWS-B", "login": "oidc", "color": "#0073bb",
         "appClientIds": ["client-b"], "scope": "__brand_aws-b__", "idpName": "AWSB-IdP"},
    ]
    assert body["defaultBrand"] == "aws-a"


def test_an_unreadable_brand_registry_is_a_503_not_an_empty_list(env):
    with patch.object(env.index.brands, "registry", side_effect=RuntimeError("throttled")):
        status, body = call(env, "GET", "/brands")
    assert status == 503 and body["error"] == "BrandRegistryUnavailable"


def test_get_brands_is_for_platform_admins_only(env):
    status, _ = call(env, "GET", "/brands", admin=False)
    assert status == 403


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------

def test_the_user_listing_carries_each_users_bound_brand_in_one_batch_read(env):
    status, body = call(env, "GET", "/users")
    assert status == 200
    assert {u["sub"]: u["brand"] for u in body["users"]} == {
        "sub-alice": "aws-a", "sub-bob": "aws-b", "sub-carol": "aws-b", "sub-dave": ""}
    assert env.resource.batch_calls == 1


def test_an_admin_created_user_is_bound_to_aws_a_by_default(env):
    status, body = call(env, "POST", "/users", body={"action": "create", "email": "new@x.com"})
    assert status == 200, body
    assert body["brand"] == "aws-a" and body["sub"] == "sub-new-1" and body["password"]
    binding = env.table.row("sub-new-1", "__brand__")
    assert (binding["brand"], binding["source"]) == ("aws-a", "admin")


def test_an_admin_created_user_is_bound_to_the_chosen_brand(env):
    status, body = call(env, "POST", "/users",
                        body={"action": "create", "email": "b@x.com", "brand": "aws-b"})
    assert status == 200 and body["brand"] == "aws-b"
    assert env.table.row(body["sub"], "__brand__")["brand"] == "aws-b"


def test_an_unknown_brand_is_refused_before_the_user_exists(env):
    status, body = call(env, "POST", "/users",
                        body={"action": "create", "email": "z@x.com", "brand": "aws-z"})
    assert status == 400
    assert env.cognito.created == []


def test_a_failed_bind_is_reported_without_withholding_the_password(env):
    with patch.object(env.index.brands, "bind", side_effect=RuntimeError("ddb down")):
        status, body = call(env, "POST", "/users",
                            body={"action": "create", "email": "n@x.com"})
    assert status == 200 and body["password"]
    assert body["brand"] == "" and "ddb down" in body["brandError"]


def test_the_skills_page_user_list_leaves_out_brand_scopes(env):
    env.table.items[("__brand_aws-b__", "my-skill")] = {
        "userId": "__brand_aws-b__", "skillName": "my-skill"}
    status, body = call(env, "GET", "/skills/users")
    assert status == 200
    assert not [u for u in body["userIds"] if u.startswith("__")]


# ---------------------------------------------------------------------------
# Model settings, skills, skill policy at a brand scope
# ---------------------------------------------------------------------------

def test_a_brand_model_choice_is_stored_under_the_brand_scope(env):
    with patch.object(env.index.model_catalog, "endpoint_for", return_value="runtime"):
        status, _ = call(env, "PUT", "/settings/{userId}", {"userId": "__brand_aws-b__"},
                         body={"modelId": "model-b"})
    assert status == 200
    assert env.table.row("__brand_aws-b__", "__settings__")["modelId"] == "model-b"
    status, body = call(env, "GET", "/settings/{userId}", {"userId": "__brand_aws-b__"})
    assert (body["userKey"], body["modelId"]) == ("__brand_aws-b__", "model-b")


def test_a_brand_skill_is_created_and_listed_under_the_brand_scope(env):
    status, _ = call(env, "POST", "/skills", body={
        "userId": "__brand_aws-b__", "skillName": "brand-tone", "description": "d"})
    assert status == 201
    assert env.table.row("__brand_aws-b__", "brand-tone")
    status, body = call(env, "GET", "/skills", query={"userId": "__brand_aws-b__"})
    assert [s["skillName"] for s in body["skills"]] == ["brand-tone"]


def test_a_brand_disable_list_is_saved_under_the_brand_scope(env):
    status, body = call(env, "PUT", "/users/{userId}/permissions",
                        {"userId": "__brand_aws-b__"}, {"action": "skills"},
                        body={"disabledSkills": ["browser-use"]})
    assert status == 200, body
    assert env.table.row("__brand_aws-b__", "__skill_policy__")["disabledSkills"] == ["browser-use"]


def test_a_users_skill_policy_shows_the_list_their_brand_disables(env):
    env.table.items[("__brand_aws-b__", "__skill_policy__")] = {
        "userId": "__brand_aws-b__", "skillName": "__skill_policy__",
        "disabledSkills": ["code-interpreter"]}
    status, body = call(env, "GET", "/users/{userId}/permissions",
                        {"userId": "sub-bob"}, {"action": "skills"})
    assert status == 200
    assert (body["layer"], body["brand"], body["brandDisabledSkills"]) == (
        "user", "aws-b", ["code-interpreter"])


def test_the_platform_still_has_no_disable_list(env):
    status, _ = call(env, "PUT", "/users/{userId}/permissions",
                     {"userId": "__global__"}, {"action": "skills"},
                     body={"disabledSkills": ["x"]})
    assert status == 400


# ---------------------------------------------------------------------------
# Prompts: what each scope's body is appended to
# ---------------------------------------------------------------------------

def _prompt(env, scope, body):
    env.table.items[(scope, "__prompt_text__")] = {
        "userId": scope, "skillName": "__prompt_text__", "promptBody": body}


def _get_prompt(env, scope):
    status, body = call(env, "GET", "/skills/{userId}/{skillName}",
                        {"userId": scope, "skillName": "__prompt_text__"})
    assert status == 200, body
    return body


def test_the_platform_prompt_is_measured_against_the_builtin_default_only(env):
    _prompt(env, "__global__", "PLATFORM")
    body = _get_prompt(env, "__global__")
    assert body["layer"] == "platform" and body["brandBody"] == ""
    assert body["inheritedBody"] == body["builtinDefault"] != ""


def test_a_brand_prompt_is_appended_to_the_platform_prompt(env):
    _prompt(env, "__global__", "PLATFORM")
    _prompt(env, "__brand_aws-b__", "BRAND-B")
    body = _get_prompt(env, "__brand_aws-b__")
    assert (body["layer"], body["brand"], body["body"], body["brandBody"]) == (
        "brand", "aws-b", "BRAND-B", "BRAND-B")
    assert body["inheritedBody"] == "PLATFORM"


def test_a_brand_prompt_with_no_platform_prompt_is_appended_to_the_default(env):
    """A brand body never replaces the factory prompt (agent.load_system_prompt)."""
    body = _get_prompt(env, "__brand_aws-b__")
    assert body["inheritedBody"] == body["builtinDefault"]


def test_a_users_prompt_inherits_the_platform_then_their_brand(env):
    _prompt(env, "__global__", "PLATFORM")
    _prompt(env, "__brand_aws-b__", "  BRAND-B\n")
    _prompt(env, "sub-bob", "BOB")
    body = _get_prompt(env, "sub-bob")
    assert (body["layer"], body["brand"], body["body"]) == ("user", "aws-b", "BOB")
    assert body["brandBody"] == "  BRAND-B\n"
    # Stripped and joined as the agent joins them.
    assert body["inheritedBody"] == "PLATFORM\n\nBRAND-B"


def test_an_unbound_user_inherits_no_brands_prompt(env):
    _prompt(env, "__brand_aws-b__", "BRAND-B")
    body = _get_prompt(env, "sub-dave")
    assert body["brand"] == "" and body["brandBody"] == ""
    assert body["inheritedBody"] == body["builtinDefault"]


def test_the_prompt_bundle_carries_the_brand_layer_for_both_runtimes(env):
    _prompt(env, "__brand_aws-b__", "BRAND-B")
    status, body = call(env, "GET", "/skills",
                        query={"userId": "sub-bob", "promptBundle": "1"})
    assert status == 200
    assert body["text"]["brandBody"] == "BRAND-B" and body["voice"]["brand"] == "aws-b"


# ---------------------------------------------------------------------------
# A2A grants
# ---------------------------------------------------------------------------

def test_a2a_at_a_brand_scope_shows_the_platform_grants_it_replaces(env):
    env.table.items[("__global__", "__a2a_permissions__")] = grants_row(
        "__global__", {"rec-energy": ["estimate", "tariff"], "rec-security": ["risk"]})
    env.table.items[("__brand_aws-b__", "__a2a_permissions__")] = grants_row(
        "__brand_aws-b__", {"rec-energy": ["estimate"]})
    status, body = call(env, "GET", "/users/{userId}/permissions",
                        {"userId": "__brand_aws-b__"}, {"action": "a2a"})
    assert status == 200
    assert (body["layer"], body["brand"]) == ("brand", "aws-b")
    assert body["a2aGrants"] == {"rec-energy": ["estimate"]}
    assert body["globalGrants"] == {"rec-energy": ["estimate", "tariff"], "rec-security": ["risk"]}
    assert body["effectiveGrants"] == {"rec-energy": ["estimate"], "rec-security": ["risk"]}


def test_a2a_at_a_user_scope_shows_their_brand_and_the_merge_their_token_gets(env):
    env.table.items[("__global__", "__a2a_permissions__")] = grants_row(
        "__global__", {"rec-energy": ["estimate", "tariff"], "rec-security": ["risk"]})
    env.table.items[("__brand_aws-b__", "__a2a_permissions__")] = grants_row(
        "__brand_aws-b__", {"rec-energy": ["estimate"], "rec-lights": ["scene"]})
    env.table.items[("sub-bob", "__a2a_permissions__")] = grants_row(
        "sub-bob", {"rec-security": []})
    status, body = call(env, "GET", "/users/{userId}/permissions",
                        {"userId": "sub-bob"}, {"action": "a2a"})
    assert status == 200
    assert (body["layer"], body["brand"]) == ("user", "aws-b")
    assert body["brandGrants"] == {"rec-energy": ["estimate"], "rec-lights": ["scene"]}
    assert body["effectiveGrants"] == {
        "rec-energy": ["estimate"], "rec-security": [], "rec-lights": ["scene"]}


def test_a_brand_a2a_save_touches_no_membership_but_backs_its_claim_with_groups(env):
    status, body = call(env, "PUT", "/users/{userId}/permissions",
                        {"userId": "__brand_aws-b__"}, {"action": "a2a"},
                        body={"a2aGrants": {"rec-lights": ["scene"]}})
    assert status == 200, body
    assert body["layer"] == "brand"
    assert env.table.row("__brand_aws-b__", "__a2a_permissions__")["a2aGrants"] == {
        "rec-lights": ["scene"]}
    # Claim-injected at token issue, so no user gets a membership or is signed out...
    assert not any(env.cognito.members.values()) and env.cognito.signed_out == []
    # ...but the group names the claim will carry exist for the authorizers to match.
    assert {"a2a-lights-agent", "a2a-lights-agent.scene"} <= env.cognito.groups


def test_a_user_blocking_a_sub_agent_only_their_brand_grants_is_signed_out(env):
    """Without the brand layer in the before/after merge, the user had nothing to
    lose and kept the specialist until their token expired."""
    env.table.items[("__brand_aws-b__", "__a2a_permissions__")] = grants_row(
        "__brand_aws-b__", {"rec-lights": ["scene"]})
    status, body = call(env, "PUT", "/users/{userId}/permissions",
                        {"userId": "sub-bob"}, {"action": "a2a"},
                        body={"a2aGrants": {"rec-lights": []}})
    assert status == 200, body
    assert env.cognito.signed_out == ["AWSB-IdP_bob"]


def test_a_user_of_another_brand_loses_nothing_from_that_brands_grants(env):
    env.table.items[("__brand_aws-b__", "__a2a_permissions__")] = grants_row(
        "__brand_aws-b__", {"rec-lights": ["scene"]})
    call(env, "PUT", "/users/{userId}/permissions", {"userId": "sub-alice"},
         {"action": "a2a"}, body={"a2aGrants": {"rec-lights": []}})
    assert env.cognito.signed_out == []


def test_the_users_a_brand_scope_affects_are_the_users_bound_to_it(env):
    brand = env.index.user_keys.ResolvedUser(key="__brand_aws-b__")
    assert sorted(env.index._affected_users("__brand_aws-b__", resolved=brand)) == [
        ("AWSB-IdP_bob", "sub-bob"), ("AWSB-IdP_carol", "sub-carol")]
    nobody = env.index.user_keys.ResolvedUser(key="__brand_aws-a__")
    env.table.items.pop(("sub-alice", "__brand__"))
    assert env.index._affected_users("__brand_aws-a__", resolved=nobody) == []


def test_a_brand_repair_materialises_only_that_brands_users(env):
    env.table.items[("sub-bob", "__a2a_permissions__")] = grants_row(
        "sub-bob", {"rec-energy": ["tariff"]})
    env.cognito.members["alice"] = {"a2a-stray"}
    env.cognito.members["AWSB-IdP_carol"] = {"a2a-energy-agent"}
    status, body = call(env, "PUT", "/users/{userId}/permissions",
                        {"userId": "__brand_aws-b__"}, {"action": "a2a-reconcile"})
    assert status == 200, body
    assert sorted(u["username"] for u in body["users"]) == ["AWSB-IdP_bob", "AWSB-IdP_carol"]
    assert env.cognito.members["AWSB-IdP_bob"] == {"a2a-energy-agent", "a2a-energy-agent.tariff"}
    assert env.cognito.members["AWSB-IdP_carol"] == set()
    assert env.cognito.members["alice"] == {"a2a-stray"}  # another brand: untouched


def test_reconcile_reports_what_each_users_claim_injects_from_their_brand(env):
    env.table.items[("__global__", "__a2a_permissions__")] = grants_row(
        "__global__", {"rec-security": ["risk"]})
    env.table.items[("__brand_aws-b__", "__a2a_permissions__")] = grants_row(
        "__brand_aws-b__", {"rec-lights": ["scene"]})
    env.table.items[("sub-carol", "__a2a_permissions__")] = grants_row(
        "sub-carol", {"rec-lights": [], "rec-energy": ["estimate"]})
    env.cognito.members["AWSB-IdP_carol"] = {"a2a-energy-agent", "a2a-energy-agent.estimate"}
    status, body = call(env, "GET", "/users/{userId}/permissions",
                        {"userId": "__global__"}, {"action": "a2a-reconcile"})
    assert status == 200, body
    rows = {u["username"]: u for u in body["users"]}
    security = ["a2a-security-agent", "a2a-security-agent.risk"]
    lights = ["a2a-lights-agent", "a2a-lights-agent.scene"]
    assert rows["alice"]["brand"] == "aws-a" and rows["alice"]["claimInjected"] == security
    assert rows["AWSB-IdP_bob"]["claimInjected"] == sorted(security + lights)
    # Carol blocks the brand's agent and holds her own grant as a membership, which
    # is in sync and not claim-injected.
    assert rows["AWSB-IdP_carol"]["claimInjected"] == security
    assert rows["AWSB-IdP_carol"]["inSync"] is True
    assert rows["dave"]["brand"] == "" and rows["dave"]["claimInjected"] == security
    assert body["claimInjectedGroups"] == security
    assert body["claimInjectedByBrand"] == {"aws-a": security,
                                            "aws-b": sorted(security + lights)}


def test_reconcile_on_a_brand_scope_walks_that_brands_users(env):
    status, body = call(env, "GET", "/users/{userId}/permissions",
                        {"userId": "__brand_aws-b__"}, {"action": "a2a-reconcile"})
    assert status == 200
    assert (body["layer"], body["brand"]) == ("brand", "aws-b")
    assert sorted(u["username"] for u in body["users"]) == ["AWSB-IdP_bob", "AWSB-IdP_carol"]


def test_the_grants_reverse_lookup_labels_brand_rows_as_brand_scopes(env):
    for scope in ("__global__", "__brand_aws-b__", "sub-bob", "__system__"):
        env.table.items[(scope, "__a2a_permissions__")] = grants_row(
            scope, {"rec-energy": ["estimate"]})
    status, body = call(env, "GET", "/registry/records",
                        query={"action": "a2a-grants", "recordId": "rec-energy"})
    assert status == 200
    rows = {g["userId"]: g for g in body["grants"]}
    assert set(rows) == {"__global__", "__brand_aws-b__", "sub-bob"}
    assert rows["__brand_aws-b__"]["scope"] == "brand"
    assert rows["__brand_aws-b__"]["brand"] == "aws-b"
    assert rows["__global__"]["scope"] == "platform" and rows["sub-bob"]["scope"] == "user"


def test_an_optimization_scope_is_checked_against_the_same_brand_registry(env):
    import optimization
    with patch.object(optimization, "_ddb_table", return_value=env.table), \
            patch.object(optimization, "_cognito_client", env.cognito):
        assert optimization._scope_key("__brand_aws-b__") == "__brand_aws-b__"
        with pytest.raises(env.index.user_keys.UnknownBrand):
            optimization._scope_key("__brand_aws-z__")
        with pytest.raises(env.index.user_keys.NotAUser):
            optimization._scope_key("__opt_abtest_x__")
