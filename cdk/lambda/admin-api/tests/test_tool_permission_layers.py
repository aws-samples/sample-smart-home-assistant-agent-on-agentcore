"""GET/PUT /users/{scope}/permissions: tool grants at the platform, brand and user layers.

The route takes `__global__`, `__brand_<id>__` or a user, stores that layer's
allowedTools/deniedTools, and compiles every layer's rows into the tool's Cedar
permit and forbid (tool_grants.py). What these pin:
  - the GET shape: the scope's own lists, what it inherits, and what Cedar ends up
    granting at that scope;
  - the PUT rules: the platform cannot deny, a field left out is kept, a tool no
    gateway exposes cannot be added, allowed-and-denied at once is refused;
  - that a policy which does not end ACTIVE is a 409 naming it, never a 200, and
    that re-sending the save retries it.
"""
import itertools
import json
from unittest.mock import patch

import pytest

import index
import tool_grants

SUB = "11111111-aaaa-4000-8000-000000000001"
GW = "arn:aws:bedrock-agentcore:us-west-2:1:gateway/gw-tools"
CATALOG = ["WebSearch", "control_device", "discover_devices", "navigate_to_page"]


class FakeTable:
    def __init__(self, items=()):
        self.items = {(i["userId"], i["skillName"]): dict(i) for i in items}

    def get_item(self, Key):
        item = self.items.get((Key["userId"], Key["skillName"]))
        return {"Item": dict(item)} if item else {}

    def put_item(self, Item, **_):
        self.items[(Item["userId"], Item["skillName"])] = dict(Item)

    def delete_item(self, Key):
        self.items.pop((Key["userId"], Key["skillName"]), None)

    def scan(self, **_):
        return {"Items": [dict(i) for i in self.items.values()
                          if i["skillName"] == "__permissions__"]}

    def query(self, **_):
        return {"Items": [dict(i) for (u, s), i in self.items.items()
                          if u == "__system__" and s.startswith("__tool_")]}

    def row(self, key):
        return self.items.get((key, "__permissions__"))


class FakeControl:
    """A policy engine whose writes end ACTIVE, unless `outcome` says otherwise. A
    write's outcome sticks until the next write, as a failed attach does."""

    def __init__(self):
        self.policies, self.calls, self.outcome = {}, [], {}
        self._ids = itertools.count(1)

    def _land(self, pid):
        p = self.policies[pid]
        p["status"], p["statusReasons"] = self.outcome.get(p["name"], ("ACTIVE", []))

    def create_policy(self, policyEngineId, name, definition, **_):
        pid = f"pol-{next(self._ids)}"
        self.policies[pid] = {"name": name, "statement": definition["cedar"]["statement"]}
        self._land(pid)
        self.calls.append(("create", name))
        return {"policyId": pid}

    def update_policy(self, policyEngineId, policyId, definition, **_):
        self.policies[policyId]["statement"] = definition["cedar"]["statement"]
        self._land(policyId)
        self.calls.append(("update", self.policies[policyId]["name"]))
        return {}

    def delete_policy(self, policyEngineId, policyId):
        self.calls.append(("delete", self.policies.pop(policyId)["name"]))
        return {}

    def get_policy(self, policyEngineId, policyId):
        if policyId not in self.policies:
            exc = Exception("not found")
            exc.response = {"Error": {"Code": "ResourceNotFoundException"}}
            raise exc
        p = self.policies[policyId]
        return {"status": p["status"], "statusReasons": p["statusReasons"],
                "definition": {"cedar": {"statement": p["statement"]}}}

    def list_policies(self, policyEngineId, **_):
        return {"policies": [{"policyId": k, "name": v["name"]}
                             for k, v in self.policies.items()]}


@pytest.fixture
def env():
    table = FakeTable()
    control = FakeControl()

    def target(tool, engines):
        if tool not in CATALOG:
            return None
        return tool_grants.Target(tool=tool, action_name=f"SmartHomeTarget___{tool}",
                                  gateway_arn=GW, engine_id="eng-1", control=control,
                                  region="us-west-2")

    def resolve(ident):
        if ident.startswith("__") and ident not in ("__global__",) and \
                not ident.startswith("__brand_"):
            raise index.user_keys.UserKeyError(f"{ident} is reserved")
        return ident

    with patch.object(index, "table", table), \
         patch.object(index, "GATEWAY_ID", "gw-tools"), \
         patch.object(index, "_resolve_ddb_user_key", side_effect=resolve), \
         patch.object(index, "_governable_tools", return_value=(CATALOG, "")), \
         patch.object(index, "_tool_target", side_effect=target), \
         patch.object(tool_grants, "_POLL_SECONDS", 0):
        yield table, control


def _admin(method, scope, body=None):
    return {
        "httpMethod": method, "resource": "/users/{userId}/permissions",
        "pathParameters": {"userId": scope}, "queryStringParameters": None,
        "body": json.dumps(body) if body is not None else None,
        "requestContext": {"authorizer": {"claims": {
            "cognito:groups": "admin", "sub": "admin-sub", "email": "admin@example.com"}}},
    }


def _call(method, scope, body=None):
    out = index.handler(_admin(method, scope, body), None)
    return out["statusCode"], json.loads(out["body"])


def _rows(table, *rows):
    for key, allowed, denied in rows:
        item = {"userId": key, "skillName": "__permissions__", "allowedTools": allowed}
        if denied:
            item["deniedTools"] = denied
        table.put_item(Item=item)


def _bind(table, sub, brand):
    table.put_item(Item={"userId": sub, "skillName": "__brand__", "brand": brand})


# --- GET ---------------------------------------------------------------------

def test_the_platform_layer_inherits_nothing_and_grants_what_it_allows(env):
    table, _ = env
    _rows(table, ("__global__", ["navigate_to_page"], None))
    status, body = _call("GET", "__global__")
    assert status == 200
    assert body["layer"] == "platform"
    assert body["allowedTools"] == ["navigate_to_page"] and body["deniedTools"] == []
    assert body["inherited"] == {"platform": [], "brand": None}
    assert body["effective"] == ["navigate_to_page"]
    assert body["available"] == CATALOG


def test_a_brand_inherits_the_platform_and_its_denial_beats_it(env):
    table, _ = env
    _rows(table, ("__global__", ["navigate_to_page"], None),
          ("__brand_aws-b__", ["control_device"], ["navigate_to_page"]))
    status, body = _call("GET", "__brand_aws-b__")
    assert status == 200
    assert body["layer"] == "brand"
    assert body["allowedTools"] == ["control_device"]
    assert body["deniedTools"] == ["navigate_to_page"]
    assert body["inherited"] == {"platform": ["navigate_to_page"], "brand": None}
    assert body["effective"] == ["control_device"]


def test_a_user_inherits_their_bound_brand(env):
    table, _ = env
    _bind(table, SUB, "aws-a")
    _rows(table, ("__global__", ["navigate_to_page"], None),
          ("__brand_aws-a__", ["control_device", "discover_devices"], None),
          (SUB, ["WebSearch"], ["discover_devices"]))
    status, body = _call("GET", SUB)
    assert status == 200
    assert body["layer"] == "user"
    assert body["inherited"] == {
        "platform": ["navigate_to_page"],
        "brand": {"id": "aws-a", "allowedTools": ["control_device", "discover_devices"],
                  "deniedTools": []},
    }
    assert body["effective"] == ["WebSearch", "control_device", "navigate_to_page"]


def test_an_unbound_user_inherits_no_brand(env):
    """No binding, no `brand` claim: the brand permit does not match them."""
    table, _ = env
    _rows(table, ("__brand_aws-a__", ["control_device"], None), (SUB, ["WebSearch"], None))
    _, body = _call("GET", SUB)
    assert body["inherited"]["brand"] is None
    assert body["effective"] == ["WebSearch"]


def test_a_user_with_no_row_reads_as_empty_not_missing(env):
    _, body = _call("GET", SUB)
    assert (body["allowedTools"], body["deniedTools"], body["effective"]) == ([], [], [])


def test_a_reserved_key_is_not_a_scope(env):
    status, _ = _call("GET", "__system__")
    assert status == 400


# --- PUT -----------------------------------------------------------------------

def test_the_platform_cannot_deny(env):
    status, body = _call("PUT", "__global__", {"allowedTools": [], "deniedTools": ["control_device"]})
    assert status == 400 and "platform" in body["error"]


def test_a_brand_save_writes_its_row_and_compiles_a_brand_permit_and_forbid(env):
    table, control = env
    status, body = _call("PUT", "__brand_aws-a__", {
        "allowedTools": ["control_device"], "deniedTools": ["navigate_to_page"]})
    assert status == 200, body
    assert table.row("__brand_aws-a__")["allowedTools"] == ["control_device"]
    assert table.row("__brand_aws-a__")["deniedTools"] == ["navigate_to_page"]
    assert sorted(control.calls) == [("create", "ToolBlock_navigate_to_page"),
                                     ("create", "ToolPolicy_control_device")]
    statements = {p["name"]: p["statement"] for p in control.policies.values()}
    assert 'principal.getTag("brand") == "aws-a"' in statements["ToolPolicy_control_device"]
    assert statements["ToolBlock_navigate_to_page"].startswith(
        "forbid(\n  principal is AgentCore::OAuthUser,")
    assert body["rebuilt"] == ["control_device", "navigate_to_page"]


def test_a_field_left_out_keeps_its_stored_value(env):
    """The console that only knows allowedTools must not wipe a denial it never
    showed, such as the one the layer migration writes to preserve access."""
    table, _ = env
    table.put_item(Item={"userId": SUB, "skillName": "__permissions__",
                         "allowedTools": ["WebSearch"], "deniedTools": ["control_device"],
                         "layersMigratedAt": "2026-10-02T00:00:00Z"})
    status, body = _call("PUT", SUB, {"allowedTools": ["WebSearch", "discover_devices"]})
    assert status == 200, body
    row = table.row(SUB)
    assert row["deniedTools"] == ["control_device"]
    assert row["allowedTools"] == ["WebSearch", "discover_devices"]
    assert row["layersMigratedAt"] == "2026-10-02T00:00:00Z"


def test_emptying_both_lists_deletes_the_row(env):
    table, _ = env
    _rows(table, (SUB, ["WebSearch"], ["control_device"]))
    status, _ = _call("PUT", SUB, {"allowedTools": [], "deniedTools": []})
    assert status == 200
    assert table.row(SUB) is None


def test_a_tool_cannot_be_allowed_and_denied_at_one_layer(env):
    status, body = _call("PUT", SUB, {"allowedTools": ["control_device"],
                                      "deniedTools": ["control_device"]})
    assert status == 400 and "control_device" in body["error"]


def test_adding_a_tool_no_gateway_exposes_is_refused_before_anything_is_written(env):
    table, control = env
    status, body = _call("PUT", SUB, {"allowedTools": ["calculator"]})
    assert status == 400 and body["unknownTools"] == ["calculator"]
    assert table.row(SUB) is None and control.calls == []


def test_removing_a_name_no_gateway_exposes_is_always_possible(env):
    table, _ = env
    _rows(table, (SUB, ["calculator", "WebSearch"], None))
    status, _ = _call("PUT", SUB, {"allowedTools": ["WebSearch"]})
    assert status == 200
    assert table.row(SUB)["allowedTools"] == ["WebSearch"]


@pytest.mark.parametrize("body", [{"allowedTools": "control_device"},
                                  {"deniedTools": [1]}, {"allowedTools": [""]}])
def test_malformed_lists_are_refused(env, body):
    status, _ = _call("PUT", SUB, body)
    assert status == 400


def test_a_policy_that_ends_failed_is_a_409_naming_it_and_a_resend_retries_it(env):
    """The permissions API used to answer 200 while Cedar's attach had failed, and
    the gateway then served the user nothing."""
    table, control = env
    control.outcome["ToolPolicy_control_device"] = (
        "UPDATE_FAILED", ["Insufficient permissions to call gateway"])
    status, body = _call("PUT", SUB, {"allowedTools": ["control_device"]})
    assert status == 409
    assert body["failedPolicies"] == [{
        "tool": "control_device", "policy": "ToolPolicy_control_device",
        "status": "UPDATE_FAILED", "reason": "Insufficient permissions to call gateway"}]
    assert table.row(SUB)["allowedTools"] == ["control_device"]  # the intent is kept

    # Same body again: nothing moved at this scope, yet the failed policy is retried.
    control.outcome.clear()
    status, body = _call("PUT", SUB, {"allowedTools": ["control_device"]})
    assert status == 200, body
    assert body["rebuilt"] == ["control_device"]
    assert ("update", "ToolPolicy_control_device") in control.calls


def test_a_user_denial_becomes_a_forbid_on_their_sub(env):
    table, control = env
    _rows(table, ("__brand_aws-a__", ["control_device"], None))
    status, _ = _call("PUT", SUB, {"deniedTools": ["control_device"]})
    assert status == 200
    (block,) = [p for p in control.policies.values() if p["name"] == "ToolBlock_control_device"]
    assert f'(principal.id) == "{SUB}"' in block["statement"]
