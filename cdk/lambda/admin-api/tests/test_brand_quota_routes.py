"""PUT /brands: a brand's quota, budget and devices, and the gateway rate limits.

The rate limits are derived from the WHOLE brand registry on every quota save, so a
save also repairs whatever an earlier failed one left behind. What is pinned here:

  - only the fields given change, and `null` removes one (absent = no quota, no
    budget, the whole catalog);
  - a quota is applied to BOTH gateways and polled to ACTIVE; any failure is a 409
    that says the row was saved, never a 200 (the "permissions API returns 200 while
    Cedar attach fails" bug, in a new place);
  - nothing outside our two rate limits is ever touched, and a registry row is never
    created by this route.

Driven through `index.handler` against an in-memory table and control plane.
"""
import copy
import json
from decimal import Decimal

import pytest
from botocore.exceptions import ClientError

import brands

TOOL_GW = "smarthome-smarthomegateway-3nu9ktwpag"
A2A_GW = "smarthome-a2a-gw-gazpaav3r9"
BRAND_KEY = "$.context.jwt.brand"
SUB_KEY = "$.context.jwt.sub"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeTable:
    def __init__(self, items=()):
        self.items = {(i["userId"], i["skillName"]): copy.deepcopy(i) for i in items}

    def get_item(self, Key, **_kw):
        item = self.items.get((Key["userId"], Key["skillName"]))
        return {"Item": copy.deepcopy(item)} if item else {}

    def query(self, KeyConditionExpression, **_kw):
        wanted = KeyConditionExpression._values[1]
        return {"Items": [copy.deepcopy(i) for (u, _s), i in self.items.items()
                          if u == wanted]}

    def update_item(self, Key, UpdateExpression, ExpressionAttributeNames,
                    ExpressionAttributeValues, ConditionExpression=None,
                    ReturnValues=None):
        key = (Key["userId"], Key["skillName"])
        if ConditionExpression and key not in self.items:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException",
                                         "Message": "no row"}}, "UpdateItem")
        item = self.items.setdefault(key, dict(Key))
        expr = UpdateExpression
        removes = []
        if " REMOVE " in expr:
            expr, rem = expr.split(" REMOVE ", 1)
            removes = [r.strip() for r in rem.split(",")]
        for clause in expr[len("SET "):].split(", "):
            name, value = (p.strip() for p in clause.split(" = "))
            item[ExpressionAttributeNames[name]] = copy.deepcopy(
                ExpressionAttributeValues[value])
        for name in removes:
            item.pop(ExpressionAttributeNames[name], None)
        return {"Attributes": copy.deepcopy(item)}

    def row(self, brand):
        return self.items.get(("__brand__", brand))


class FakeControl:
    """The rate-limit half of bedrock-agentcore-control, per gateway."""

    def __init__(self, gateways=(TOOL_GW, A2A_GW), settle_after=1):
        self.limits = {g: {} for g in gateways}
        self.calls = []
        self.settle_after = settle_after  # GETs before a write reads ACTIVE
        self.fail = {}                    # (op, gateway) -> error code
        self.gateway_names = {A2A_GW: "smarthome-a2a-gw", TOOL_GW: "smarthome-SmartHomeGateway"}

    def _maybe_fail(self, op, gateway):
        code = self.fail.get((op, gateway))
        if code:
            raise ClientError({"Error": {"Code": code, "Message": f"{op} refused"}}, op)

    # list_gateways, for the A2A gateway lookup by name
    def get_paginator(self, name):
        assert name == "list_gateways"
        control = self

        class _P:
            def paginate(self):
                yield {"items": [{"gatewayId": g, "name": n}
                                 for g, n in control.gateway_names.items()]}
        return _P()

    def list_gateway_rate_limits(self, gatewayIdentifier, maxResults=None, nextToken=None):
        self._maybe_fail("list", gatewayIdentifier)
        return {"rateLimits": [copy.deepcopy(r)
                               for r in self.limits[gatewayIdentifier].values()]}

    def create_gateway_rate_limit(self, gatewayIdentifier, rateLimitId, description,
                                  dimensionKeys, entries):
        self.calls.append(("create", gatewayIdentifier, rateLimitId))
        self._maybe_fail("create", gatewayIdentifier)
        self.limits[gatewayIdentifier][rateLimitId] = {
            "rateLimitId": rateLimitId, "gatewayIdentifier": gatewayIdentifier,
            "description": description, "dimensionKeys": list(dimensionKeys),
            "entries": [dict(e, requests=[{"rate": float(c["rate"]), "period": c["period"]}
                                          for c in e["requests"]]) for e in entries],
            "status": "CREATING", "_gets": 0}
        return {"rateLimitId": rateLimitId, "status": "CREATING"}

    def update_gateway_rate_limit(self, gatewayIdentifier, rateLimitId, description, entries):
        self.calls.append(("update", gatewayIdentifier, rateLimitId))
        self._maybe_fail("update", gatewayIdentifier)
        rl = self.limits[gatewayIdentifier][rateLimitId]
        rl.update(description=description, status="UPDATING", _gets=0,
                  entries=[dict(e, requests=[{"rate": float(c["rate"]), "period": c["period"]}
                                             for c in e["requests"]]) for e in entries])
        return {"rateLimitId": rateLimitId, "status": "UPDATING"}

    def delete_gateway_rate_limit(self, gatewayIdentifier, rateLimitId):
        self.calls.append(("delete", gatewayIdentifier, rateLimitId))
        self.limits[gatewayIdentifier][rateLimitId]["status"] = "DELETING"
        self.limits[gatewayIdentifier][rateLimitId]["_gets"] = 0
        return {"rateLimitId": rateLimitId, "status": "DELETING"}

    def get_gateway_rate_limit(self, gatewayIdentifier, rateLimitId):
        rl = self.limits[gatewayIdentifier].get(rateLimitId)
        if rl is None:
            raise ClientError({"Error": {"Code": "ResourceNotFoundException",
                                         "Message": "gone"}}, "GetGatewayRateLimit")
        rl["_gets"] += 1
        if self.settle_after is not None and rl["_gets"] >= self.settle_after:
            if rl["status"] == "DELETING":
                del self.limits[gatewayIdentifier][rateLimitId]
                raise ClientError({"Error": {"Code": "ResourceNotFoundException",
                                             "Message": "gone"}}, "GetGatewayRateLimit")
            rl["status"] = "ACTIVE"
        return copy.deepcopy(rl)

    def writes(self):
        return [c for c in self.calls if c[0] in ("create", "update", "delete")]


REGISTRY = [
    {"userId": "__brand__", "skillName": "aws-a", "displayName": "AWS-A",
     "appClientIds": ["client-a"], "login": "password", "status": "active"},
    {"userId": "__brand__", "skillName": "aws-b", "displayName": "AWS-B",
     "appClientIds": ["client-b"], "login": "oidc", "idpName": "AWS-B", "status": "active",
     "quota": {"requestsPerMinute": Decimal("300")}},
]


@pytest.fixture
def api(monkeypatch):
    import index
    brands._reset_cache_for_tests()
    table = FakeTable(REGISTRY)
    control = FakeControl()
    monkeypatch.setattr(index, "table", table)
    monkeypatch.setattr(index, "agentcore_control", control)
    monkeypatch.setattr(index, "GATEWAY_ID", TOOL_GW)
    monkeypatch.setattr(index, "RATE_LIMIT_POLL_INTERVAL", 0)
    monkeypatch.setitem(index._a2a_gateway_id_cache, "id", "")
    yield index, table, control
    brands._reset_cache_for_tests()


def _put(index, body, groups="admin"):
    claims = {"sub": "admin-sub", "email": "admin@x"}
    if groups:
        claims["cognito:groups"] = groups
    resp = index.handler({
        "resource": "/brands", "httpMethod": "PUT", "queryStringParameters": None,
        "body": json.dumps(body), "requestContext": {"authorizer": {"claims": claims}}},
        None)
    return resp["statusCode"], json.loads(resp["body"])


def _get(index):
    resp = index.handler({
        "resource": "/brands", "httpMethod": "GET", "queryStringParameters": None,
        "requestContext": {"authorizer": {"claims": {
            "sub": "admin-sub", "email": "admin@x", "cognito:groups": "admin"}}}}, None)
    return resp["statusCode"], json.loads(resp["body"])


def _entries(control, gateway, rid):
    return [(e["dimensions"], e["requests"][0]["rate"])
            for e in control.limits[gateway][rid]["entries"]]


# ---------------------------------------------------------------------------
# The route
# ---------------------------------------------------------------------------

def test_only_admins_may_change_a_brand(api):
    index, table, _ = api
    status, _ = _put(index, {"id": "aws-a", "tokenBudgetMonthly": 5}, groups="")
    assert status == 403
    assert "tokenBudgetMonthly" not in table.row("aws-a")


@pytest.mark.parametrize("body,needle", [
    ({"id": "AWS_A", "tokenBudgetMonthly": 5}, "not a brand id"),
    ({"id": "aws-z", "tokenBudgetMonthly": 5}, "no active brand"),
    ({"id": "aws-a"}, "nothing to change"),
    ({"id": "aws-a", "displayName": "Renamed"}, "unknown field"),
    ({"id": "aws-a", "quota": {"requestsPerMinute": 0}}, "at least 1"),
    ({"id": "aws-a", "tokenBudgetMonthly": "lots"}, "whole number"),
    ({"id": "aws-a", "deviceIds": ["kitchen-teleporter-1"]}, "unknown device"),
    ({"id": "aws-a", "deviceIds": "living-fan-1"}, "list of device ids"),
])
def test_a_bad_request_is_a_400_and_writes_nothing(api, body, needle):
    index, table, control = api
    before = copy.deepcopy(table.items)
    status, out = _put(index, body)
    assert status == 400, out
    assert needle in out["error"]
    assert table.items == before and not control.writes()


def test_the_route_never_creates_a_registry_row(api, monkeypatch):
    """A brand is made by setup-brands.py, with its clients and IdP. Here the
    registry cache still lists a brand whose row has since gone."""
    index, table, _ = api
    brands.registry(table)  # warm the cache with aws-b
    del table.items[("__brand__", "aws-b")]
    monkeypatch.setattr(brands, "registry", lambda t, refresh=False: {"aws-b": {}})
    status, out = _put(index, {"id": "aws-b", "tokenBudgetMonthly": 10})
    assert status == 400 and "no brand" in out["error"]
    assert ("__brand__", "aws-b") not in table.items


def test_only_the_fields_given_change(api):
    index, table, control = api
    status, out = _put(index, {"id": "aws-b", "tokenBudgetMonthly": 2_000_000})
    assert status == 200, out
    row = table.row("aws-b")
    assert row["tokenBudgetMonthly"] == 2_000_000
    assert row["quota"] == {"requestsPerMinute": Decimal("300")}  # untouched
    assert row["displayName"] == "AWS-B"
    assert out["brand"]["tokenBudgetMonthly"] == 2_000_000
    # No quota in the body: the gateways are not touched at all.
    assert not control.calls and "rateLimits" not in out


def test_null_removes_a_field(api):
    index, table, _ = api
    _put(index, {"id": "aws-a", "tokenBudgetMonthly": 5, "deviceIds": ["living-fan-1"]})
    status, out = _put(index, {"id": "aws-a", "tokenBudgetMonthly": None, "deviceIds": None})
    assert status == 200, out
    row = table.row("aws-a")
    assert "tokenBudgetMonthly" not in row and "deviceIds" not in row
    assert "tokenBudgetMonthly" not in out["brand"] and "deviceIds" not in out["brand"]


def test_an_empty_device_list_is_kept_as_no_devices_not_the_whole_catalog(api):
    index, table, _ = api
    status, out = _put(index, {"id": "aws-b", "deviceIds": []})
    assert status == 200
    assert table.row("aws-b")["deviceIds"] == []
    assert out["brand"]["deviceIds"] == []


def test_device_ids_are_stored_deduplicated_and_sorted(api):
    index, table, _ = api
    _put(index, {"id": "aws-b", "deviceIds": ["living-fan-1", "bedroom-light-1",
                                              "living-fan-1"]})
    assert table.row("aws-b")["deviceIds"] == ["bedroom-light-1", "living-fan-1"]


def test_the_change_is_attributed_to_the_admin(api):
    index, table, _ = api
    _put(index, {"id": "aws-a", "tokenBudgetMonthly": 5})
    assert table.row("aws-a")["updatedBy"] == "admin@x"


# ---------------------------------------------------------------------------
# Applying the quota
# ---------------------------------------------------------------------------

def test_a_quota_is_applied_to_both_gateways_from_the_whole_registry(api):
    index, table, control = api
    status, out = _put(index, {"id": "aws-a", "quota": {
        "requestsPerMinute": 600, "perUserRequestsPerMinute": 60}})
    assert status == 200, out
    for gw in (TOOL_GW, A2A_GW):
        # aws-b's existing pool quota is part of the same limit: whole-registry.
        assert _entries(control, gw, "brand-pool") == [
            ({BRAND_KEY: "aws-a"}, 600.0), ({BRAND_KEY: "aws-b"}, 300.0)]
        assert _entries(control, gw, "brand-user") == [
            ({BRAND_KEY: "aws-a", SUB_KEY: "*"}, 60.0)]
        assert all(rl["status"] == "ACTIVE" for rl in control.limits[gw].values())
    report = {g["gateway"]: g for g in out["rateLimits"]["gateways"]}
    assert set(report) == {"tools", "a2a"}
    assert {r["rateLimitId"]: r["status"] for r in report["a2a"]["rateLimits"]} == {
        "brand-pool": "ACTIVE", "brand-user": "ACTIVE"}


def test_saving_the_same_quota_again_writes_nothing(api):
    index, _, control = api
    _put(index, {"id": "aws-a", "quota": {"requestsPerMinute": 600}})
    control.calls.clear()
    status, out = _put(index, {"id": "aws-a", "quota": {"requestsPerMinute": 600}})
    assert status == 200, out
    assert not control.writes()


def test_removing_the_last_per_user_quota_deletes_that_rate_limit(api):
    index, table, control = api
    _put(index, {"id": "aws-a", "quota": {"perUserRequestsPerMinute": 60}})
    assert "brand-user" in control.limits[TOOL_GW]
    status, out = _put(index, {"id": "aws-a", "quota": None})
    assert status == 200, out
    assert "quota" not in table.row("aws-a")
    for gw in (TOOL_GW, A2A_GW):
        assert "brand-user" not in control.limits[gw]
        # aws-b still has a pool quota, so the pool stays.
        assert _entries(control, gw, "brand-pool") == [({BRAND_KEY: "aws-b"}, 300.0)]


def test_a_rate_limit_someone_else_made_is_never_touched(api):
    index, _, control = api
    control.limits[TOOL_GW]["per-target"] = {
        "rateLimitId": "per-target", "dimensionKeys": ["targetName"], "status": "ACTIVE",
        "entries": [{"dimensions": {"targetName": "*"},
                     "requests": [{"rate": 5.0, "period": "second"}]}], "_gets": 0}
    _put(index, {"id": "aws-a", "quota": {"requestsPerMinute": 600}})
    assert ("delete", TOOL_GW, "per-target") not in control.calls
    assert ("update", TOOL_GW, "per-target") not in control.calls
    assert "per-target" in control.limits[TOOL_GW]


def test_a_failed_apply_is_a_409_that_says_the_row_was_saved(api):
    """Never a 200: the console must not report a quota as enforced when it is not."""
    index, table, control = api
    control.fail[("create", A2A_GW)] = "ValidationException"
    status, out = _put(index, {"id": "aws-a", "quota": {"requestsPerMinute": 600}})
    assert status == 409, out
    assert out["saved"] is True
    assert table.row("aws-a")["quota"] == {"requestsPerMinute": 600}
    reasons = [f for f in out["failed"] if f["gateway"] == "a2a"]
    assert reasons and "ValidationException" in reasons[0]["reason"]
    # The tool gateway still converged; the failure is reported, not hidden.
    assert control.limits[TOOL_GW]["brand-pool"]["status"] == "ACTIVE"


def test_the_next_save_repairs_what_a_failed_one_left(api):
    index, _, control = api
    control.fail[("create", A2A_GW)] = "ThrottlingException"
    assert _put(index, {"id": "aws-a", "quota": {"requestsPerMinute": 600}})[0] == 409
    control.fail.clear()
    status, out = _put(index, {"id": "aws-b", "quota": {"requestsPerMinute": 300}})
    assert status == 200, out
    assert _entries(control, A2A_GW, "brand-pool") == [
        ({BRAND_KEY: "aws-a"}, 600.0), ({BRAND_KEY: "aws-b"}, 300.0)]


def test_a_limit_that_never_reaches_active_is_a_409_not_a_hang(api, monkeypatch):
    index, _, control = api
    control.settle_after = None
    monkeypatch.setattr(index, "RATE_LIMIT_POLL_SECONDS", 0)
    status, out = _put(index, {"id": "aws-a", "quota": {"requestsPerMinute": 600}})
    assert status == 409, out
    assert any("still CREATING" in f["reason"] for f in out["failed"])


def test_a_missing_tool_gateway_id_is_a_failure_not_a_skip(api, monkeypatch):
    """A quota enforced on one door and not the other is not the quota set."""
    index, _, control = api
    monkeypatch.setattr(index, "GATEWAY_ID", "")
    status, out = _put(index, {"id": "aws-a", "quota": {"requestsPerMinute": 600}})
    assert status == 409
    assert any(f["gateway"] == "tools" and "GATEWAY_ID" in f["reason"] for f in out["failed"])
    assert "brand-pool" in control.limits[A2A_GW]


def test_the_a2a_gateway_is_found_by_name(api):
    index, _, control = api
    control.gateway_names = {"other-gw-0123456789": "someone-else", A2A_GW: "smarthome-a2a-gw"}
    assert index._a2a_gateway_id() == A2A_GW


def test_no_a2a_gateway_is_a_failure(api):
    index, _, control = api
    control.gateway_names = {TOOL_GW: "smarthome-SmartHomeGateway"}
    status, out = _put(index, {"id": "aws-a", "quota": {"requestsPerMinute": 600}})
    assert status == 409
    assert any(f["gateway"] == "a2a" for f in out["failed"])


def test_someone_elses_limit_on_our_keys_is_reported_as_a_conflict(api):
    index, _, control = api
    control.limits[TOOL_GW]["hand-made"] = {
        "rateLimitId": "hand-made", "dimensionKeys": [BRAND_KEY], "status": "ACTIVE",
        "entries": [{"dimensions": {BRAND_KEY: "aws-a"},
                     "requests": [{"rate": 1.0, "period": "minute"}]}], "_gets": 0}
    status, out = _put(index, {"id": "aws-a", "quota": {"requestsPerMinute": 600}})
    assert status == 409
    assert any("hand-made" in f["reason"] for f in out["failed"])
    assert "hand-made" in control.limits[TOOL_GW]


# ---------------------------------------------------------------------------
# GET /brands shows the fields
# ---------------------------------------------------------------------------

def test_get_brands_lists_quota_budget_and_devices_only_when_set(api):
    index, _, _ = api
    _put(index, {"id": "aws-b", "tokenBudgetMonthly": 1000, "deviceIds": ["living-fan-1"]})
    status, out = _get(index)
    assert status == 200
    by_id = {b["id"]: b for b in out["brands"]}
    assert by_id["aws-b"]["quota"] == {"requestsPerMinute": 300}
    assert by_id["aws-b"]["tokenBudgetMonthly"] == 1000
    assert by_id["aws-b"]["deviceIds"] == ["living-fan-1"]
    # Absent means none / the whole catalog, so nothing is invented for aws-a.
    assert not {"quota", "tokenBudgetMonthly", "deviceIds"} & set(by_id["aws-a"])


def test_get_brands_carries_the_device_catalog_for_the_devices_tab(api):
    index, _, _ = api
    _, out = _get(index)
    ids = {d["deviceId"] for d in out["deviceCatalog"]}
    assert {"living-fan-1", "kitchen-oven-1"} <= ids
    assert all({"deviceId", "deviceType", "room", "displayName"} <= set(d)
               for d in out["deviceCatalog"])
