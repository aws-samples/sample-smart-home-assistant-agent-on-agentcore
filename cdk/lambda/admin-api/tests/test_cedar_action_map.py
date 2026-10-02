"""Tests for resolving a tool to its Cedar action AND to the gateway that holds it.

The Cedar action for a gateway tool is `{TargetName}___{toolName}`, and the map
that produces it is cached for the life of the container. That combination used
to fail silently: register a new gateway target, and any warm container still
holding the old map fell back to the BARE tool name. The resulting policy is
ACTIVE and well-formed, names an action the Gateway never emits, and therefore
permits nothing — a deny that looks exactly like a successful deploy.

Since 2026-08-12 there is a second failure of the same shape. The `web-search`
connector is not offered in us-west-2, so it sits on a gateway in us-east-1, and a
policy engine is regional. A policy for web search written to the us-west-2 engine
would also be ACTIVE, well-formed and completely inert. So "which region" is now
part of what resolving a tool has to answer, and it is returned alongside the
statement rather than looked up separately — two lookups can disagree.

These tests pin the behaviours that prevent both silent denies:
  - the map refreshes on a miss
  - an unresolvable tool gets no policy instead of a bare-name one, and a tool
    on a gateway that could not be read is a failure rather than a skip
  - a connector target contributes tools at all (both old parsers read only
    `mcp.lambda`, so web search was invisible AND ungovernable)
  - a tool's policy is written to its own region's engine
"""
import json
from unittest.mock import MagicMock, patch

import pytest

_mock_table = MagicMock()
_mock_ac = MagicMock()


@pytest.fixture(scope="module", autouse=True)
def _install_mocks():
    import os, sys, importlib
    lambda_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
    if sys.path[0] != lambda_dir:
        sys.path.insert(0, lambda_dir)
    sys.modules.pop("index", None)
    sys.modules.pop("gateway_catalog", None)

    with patch("boto3.resource") as mres, patch("boto3.client") as mclient:
        mres.return_value.Table.return_value = _mock_table
        mclient.side_effect = lambda name, **kw: _mock_ac
        import index  # noqa: F401
        importlib.reload(index)
        yield
        sys.modules.pop("index", None)
        sys.modules.pop("gateway_catalog", None)


@pytest.fixture(autouse=True)
def _reset():
    import gateway_catalog
    _mock_table.reset_mock()
    _mock_ac.reset_mock()
    _mock_ac.get_gateway_target.side_effect = None
    _mock_table.get_item.side_effect = None
    _mock_ac.get_policy.side_effect = None
    # Clear the caches so each test controls what the "container" already knows.
    gateway_catalog._catalog = None
    gateway_catalog._clients.clear()
    # One gateway unless a test says otherwise.
    gateway_catalog.GATEWAY_ID = "gw-tools"
    gateway_catalog.WEBSEARCH_GATEWAY_ID = ""
    gateway_catalog.WEBSEARCH_GATEWAY_REGION = "us-east-1"
    # `control()` is cached per region and the mock is shared, so re-seat it.
    gateway_catalog._clients["us-west-2"] = _mock_ac
    gateway_catalog._clients["us-east-1"] = _mock_ac


def _targets(mapping, connectors=None):
    """Make the mocked control plane describe `mapping` = {target: [tools]}.

    `connectors` = {target: configName} describes connector targets, which carry
    no tool schema at all.
    """
    connectors = connectors or {}
    names = list(mapping) + list(connectors)
    _mock_ac.list_gateway_targets.return_value = {
        "items": [{"name": n, "targetId": f"tid-{n}"} for n in names]
    }

    def get_target(gatewayIdentifier, targetId):
        name = targetId.removeprefix("tid-")
        if name in connectors:
            return {"targetConfiguration": {"mcp": {"connector": {
                "source": {"connectorId": "web-search", "version": "1.2.0"},
                "configurations": [{"name": connectors[name], "parameterValues": {}}],
            }}}}
        return {
            "targetConfiguration": {"mcp": {"lambda": {"toolSchema": {
                "inlinePayload": [{"name": t} for t in mapping[name]],
            }}}},
        }

    _mock_ac.get_gateway_target.side_effect = get_target
    _mock_ac.get_gateway.return_value = {"gatewayArn": "arn:aws:test:gateway/gw-1"}


def test_action_name_carries_the_target_prefix():
    import index
    _targets({"SmartHomeDeviceQuery": ["query_device_state"]})
    entry = index._tool_entry("query_device_state")
    assert entry["actionName"] == "SmartHomeDeviceQuery___query_device_state"
    assert entry["region"] == "us-west-2"


def test_a_miss_refreshes_the_cached_map():
    """A tool registered after the container warmed up must still resolve."""
    import gateway_catalog
    import index
    _targets({"SmartHomeDeviceControl": ["control_device"]})
    gateway_catalog.catalog(index.s3_client)  # warm without the new target
    assert gateway_catalog.entry_for("navigate_to_page", index.s3_client) is None

    _targets({
        "SmartHomeDeviceControl": ["control_device"],
        "SmartHomeNavigation": ["navigate_to_page"],
    })
    assert index._tool_entry("navigate_to_page")["actionName"] == \
        "SmartHomeNavigation___navigate_to_page"


def test_an_unknown_tool_gets_no_policy_rather_than_a_bare_name_one():
    """The old fallback produced a policy that permitted nothing, silently."""
    import index
    _targets({"SmartHomeDeviceControl": ["control_device"]})
    _mock_table.scan.return_value = {"Items": [
        {"userId": "sub-alice", "skillName": "__permissions__",
         "allowedTools": ["tool_that_does_not_exist"]}]}
    assert index._tool_entry("tool_that_does_not_exist") is None
    assert index.rebuild_tool_policies({"tool_that_does_not_exist": {"permit"}}) == []
    assert not _mock_ac.create_policy.called


def test_a_tool_on_an_unreadable_gateway_is_a_failure_not_a_skip():
    """Then 'no gateway exposes it' is not known; skipping would answer 200 over a
    policy that was never rewritten."""
    import gateway_catalog
    import index
    gateway_catalog.WEBSEARCH_GATEWAY_ID = "gw-websearch"

    def per_gateway(gatewayIdentifier):
        if gatewayIdentifier == "gw-websearch":
            raise RuntimeError("gateway not found")
        return {"items": []}

    _mock_ac.list_gateway_targets.side_effect = per_gateway
    _mock_table.scan.return_value = {"Items": []}
    (failure,) = index.rebuild_tool_policies({"WebSearch": {"permit"}})
    assert failure["tool"] == "WebSearch" and failure["status"] == "ERROR"
    assert "websearch" in failure["reason"]
    _mock_ac.list_gateway_targets.side_effect = None


def test_refresh_is_not_forced_on_every_call():
    """The cache still has to work — a read path must not re-list the targets."""
    import gateway_catalog
    import index
    _targets({"SmartHomeNavigation": ["navigate_to_page"]})
    gateway_catalog.catalog(index.s3_client)
    calls_after_warm = _mock_ac.list_gateway_targets.call_count
    gateway_catalog.catalog(index.s3_client)
    gateway_catalog.catalog(index.s3_client)
    assert _mock_ac.list_gateway_targets.call_count == calls_after_warm


def test_s3_backed_tool_schema_still_resolves():
    """The older targets store their schema in S3 rather than inline."""
    import index
    _mock_ac.list_gateway_targets.return_value = {
        "items": [{"name": "SmartHomeDeviceDiscovery", "targetId": "tid-1"}]
    }
    _mock_ac.get_gateway_target.side_effect = None
    _mock_ac.get_gateway_target.return_value = {
        "targetConfiguration": {"mcp": {"lambda": {"toolSchema": {
            "s3": {"uri": "s3://bucket/schema.json"},
        }}}},
    }
    _mock_ac.get_gateway.return_value = {"gatewayArn": "arn:aws:test:gateway/gw-1"}
    body = MagicMock()
    body.read.return_value = json.dumps([{"name": "discover_devices"}]).encode()
    with patch.object(index, "s3_client") as s3:
        s3.get_object.return_value = {"Body": body}
        entry = index._tool_entry("discover_devices")
    assert entry["actionName"] == "SmartHomeDeviceDiscovery___discover_devices"


# --- connector targets ------------------------------------------------------

def test_a_connector_target_contributes_a_tool():
    """Both old parsers read only `mcp.lambda`, so web search was invisible to the
    Tool Policy page AND unnameable by Cedar — an ungovernable tool that looks
    like a tool nobody granted."""
    import index
    _targets({}, connectors={"SmartHomeWebSearch": "WebSearch"})
    entry = index._tool_entry("WebSearch")
    assert entry["actionName"] == "SmartHomeWebSearch___WebSearch"
    assert entry["targetKind"] == "connector"


def test_connector_tool_name_matches_what_the_gateway_advertises():
    """Confirmed against a live tools/list: SmartHomeWebSearch___WebSearch."""
    import gateway_catalog
    import index
    _targets({}, connectors={"SmartHomeWebSearch": "WebSearch"})
    entry = gateway_catalog.entry_for("WebSearch", index.s3_client)
    assert entry["actionName"] == "SmartHomeWebSearch___WebSearch"


def test_connector_gets_a_description_rather_than_a_blank_cell():
    import gateway_catalog
    import index
    _targets({}, connectors={"SmartHomeWebSearch": "WebSearch"})
    entry = gateway_catalog.entry_for("WebSearch", index.s3_client)
    assert "web-search" in entry["description"]
    assert "1.2.0" in entry["description"]


# --- two gateways, two regions ---------------------------------------------

def test_a_tool_carries_the_region_of_its_own_gateway():
    """The whole point: web search is governed in us-east-1, devices in us-west-2."""
    import gateway_catalog
    import index
    gateway_catalog.WEBSEARCH_GATEWAY_ID = "gw-websearch"

    def per_gateway(gatewayIdentifier):
        if gatewayIdentifier == "gw-websearch":
            return {"items": [{"name": "SmartHomeWebSearch", "targetId": "tid-ws"}]}
        return {"items": [{"name": "SmartHomeDeviceControl", "targetId": "tid-dc"}]}

    _mock_ac.list_gateway_targets.side_effect = per_gateway

    def get_target(gatewayIdentifier, targetId):
        if targetId == "tid-ws":
            return {"targetConfiguration": {"mcp": {"connector": {
                "source": {"connectorId": "web-search", "version": "1.2.0"},
                "configurations": [{"name": "WebSearch"}]}}}}
        return {"targetConfiguration": {"mcp": {"lambda": {"toolSchema": {
            "inlinePayload": [{"name": "control_device"}]}}}}}

    _mock_ac.get_gateway_target.side_effect = get_target
    _mock_ac.get_gateway.return_value = {"gatewayArn": "arn:aws:test:gateway/gw-1"}

    tools, errors = gateway_catalog.catalog(index.s3_client)
    by_name = {t["name"]: t for t in tools}
    assert errors == []
    assert by_name["control_device"]["region"] == "us-west-2"
    assert by_name["WebSearch"]["region"] == "us-east-1"
    assert by_name["WebSearch"]["gatewayId"] == "gw-websearch"
    _mock_ac.list_gateway_targets.side_effect = None


def test_one_unreachable_gateway_does_not_empty_the_other():
    """An empty tool list reads as 'everything was revoked', which sends an admin
    looking in exactly the wrong place."""
    import gateway_catalog
    import index
    gateway_catalog.WEBSEARCH_GATEWAY_ID = "gw-websearch"

    def per_gateway(gatewayIdentifier):
        if gatewayIdentifier == "gw-websearch":
            raise RuntimeError("gateway not found")
        return {"items": [{"name": "SmartHomeDeviceControl", "targetId": "tid-dc"}]}

    _mock_ac.list_gateway_targets.side_effect = per_gateway
    _mock_ac.get_gateway_target.side_effect = lambda gatewayIdentifier, targetId: {
        "targetConfiguration": {"mcp": {"lambda": {"toolSchema": {
            "inlinePayload": [{"name": "control_device"}]}}}}}

    tools, errors = gateway_catalog.catalog(index.s3_client)
    assert [t["name"] for t in tools] == ["control_device"]
    assert len(errors) == 1 and "websearch" in errors[0]
    _mock_ac.list_gateway_targets.side_effect = None


def test_the_home_region_keeps_its_original_policy_engine_row():
    """Sharing one row across regions would make the second region's provisioning
    overwrite the first's engine id."""
    import index
    assert index._policy_engine_sk("us-west-2") == "__policy_engine__"
    assert index._policy_engine_sk("us-east-1") == "__policy_engine_us-east-1__"


def _gateway_with_engine():
    _mock_ac.get_gateway.return_value = {
        "gatewayArn": "arn:aws:test:gateway/gw-1",
        "name": "gw", "roleArn": "arn:role", "protocolType": "MCP",
        "authorizerType": "CUSTOM_JWT",
        "policyEngineConfiguration": {"arn": "arn:eng"},
    }


def test_update_waits_for_a_settling_policy_and_then_reads_its_own_write_back():
    """UpdatePolicy rejects with ConflictException while a previous edit is still
    UPDATING, which used to leave DynamoDB permitting a tool that Cedar denied. The
    write itself is then read back, because the 200 it answers says nothing about
    whether the policy attached."""
    import index
    import tool_grants
    _targets({"SmartHomeNavigation": ["navigate_to_page"]})
    _gateway_with_engine()
    _mock_ac.get_policy.side_effect = [
        {"status": "UPDATING"},  # a previous edit still landing
        {"status": "ACTIVE", "definition": {"cedar": {"statement": "the old one"}}},
        {"status": "ACTIVE"},    # this write, read back
    ]
    _mock_table.get_item.side_effect = [
        {"Item": {"policyEngineId": "eng-1", "policyEngineArn": "arn:eng"}},  # engine
        {"Item": {"policyId": "pol-1"}},  # the tool's permit row
    ]
    _mock_table.scan.return_value = {"Items": [
        {"userId": "sub-alice", "skillName": "__permissions__",
         "allowedTools": ["navigate_to_page"]}]}

    with patch.object(tool_grants, "_POLL_SECONDS", 0):
        assert index.rebuild_tool_policies({"navigate_to_page": {"permit"}}) == []

    assert _mock_ac.get_policy.call_count == 3
    _mock_ac.update_policy.assert_called_once()
    _mock_table.get_item.side_effect = None


def test_an_ungovernable_tool_provisions_no_engine():
    """rebuild resolves the gateway BEFORE creating an engine, so a typo'd tool
    name does not leave a policy engine behind for a tool that cannot exist."""
    import index
    _targets({"SmartHomeNavigation": ["navigate_to_page"]})
    _mock_table.scan.return_value = {"Items": []}
    assert index.rebuild_tool_policies({"no_such_tool": {"permit", "block"}}) == []
    assert not _mock_ac.create_policy_engine.called


def _save(old_allowed, body):
    """update_user_permissions for sub-alice, capturing what it asks to rebuild."""
    import index
    rebuilt = {}
    with patch.object(index, "rebuild_tool_policies",
                      side_effect=lambda changed: rebuilt.update(changed) or []), \
         patch.object(index, "GATEWAY_ID", "gw-tools"), \
         patch.object(index, "_resolve_ddb_user_key", side_effect=lambda u: u), \
         patch.object(index, "_governable_tools", return_value=(
             ["WebSearch", "control_device", "discover_devices"], "")), \
         patch.object(index.tool_grants, "unsettled", return_value={}):
        _mock_table.get_item.return_value = {"Item": {"allowedTools": old_allowed}}
        resp = index.update_user_permissions({
            "pathParameters": {"userId": "sub-alice"}, "body": json.dumps(body)})
    return resp, rebuilt


def test_only_tools_whose_membership_changed_are_rebuilt():
    """The union was silently destructive.

    A tool with no Cedar policy is allow-all — measured, the tools gateway runs in
    ENFORCE with zero policies and still serves all six tools. Rebuilding one
    materialises a permit naming only the users who hold it in DynamoDB. With 14 of
    40 users holding a `__permissions__` row, granting ONE new tool to ONE user
    would have revoked the six device tools from the other 26, and reported it as a
    successful save of an unrelated grant.
    """
    resp, rebuilt = _save(["control_device", "discover_devices"], {"allowedTools": [
        "control_device", "discover_devices", "WebSearch"]})
    assert resp["statusCode"] == 200
    assert rebuilt == {"WebSearch": {"permit"}}, (
        f"granting WebSearch rebuilt {rebuilt}; anything beyond WebSearch converts "
        f"an allow-all tool into default-deny as a side effect")


def test_removing_a_tool_still_rebuilds_it():
    """The symmetric difference must not lose the revoke case — that is the whole
    point of rebuilding at all."""
    _, rebuilt = _save(["control_device", "WebSearch"], {"allowedTools": ["control_device"]})
    assert rebuilt == {"WebSearch": {"permit"}}


def test_the_permit_written_names_the_sub_and_keeps_the_entity_type_guard():
    """Two live failures pinned at once.

    An email in place of the sub yields an ACTIVE policy matching nobody. Dropping
    the `principal is` guard yields UPDATE_FAILED — `attribute 'id' on entity type
    'AgentCore::UnauthenticatedUser' not found' — while the API still returns 200.
    """
    import index
    import tool_grants
    _targets({}, connectors={"SmartHomeWebSearch": "WebSearch"})
    _gateway_with_engine()
    sub = "88c1a3e0-b041-707c-01ae-3ac4d821adbd"
    _mock_table.get_item.side_effect = [
        {"Item": {"policyEngineId": "eng-1", "policyEngineArn": "arn:eng"}}, {}]
    _mock_table.scan.return_value = {"Items": [
        {"userId": sub, "skillName": "__permissions__", "allowedTools": ["WebSearch"]},
        {"userId": "alice@example.com", "skillName": "__permissions__",
         "allowedTools": ["WebSearch"]},
    ]}
    _mock_ac.list_policies.return_value = {"policies": []}
    _mock_ac.create_policy.return_value = {"policyId": "pol-9"}
    _mock_ac.get_policy.return_value = {"status": "ACTIVE"}

    with patch.object(tool_grants, "_POLL_SECONDS", 0):
        assert index.rebuild_tool_policies({"WebSearch": {"permit"}}) == []

    stmt = _mock_ac.create_policy.call_args.kwargs["definition"]["cedar"]["statement"]
    assert 'AgentCore::Action::"SmartHomeWebSearch___WebSearch"' in stmt
    assert f'(principal.id) == "{sub}"' in stmt
    assert "principal is AgentCore::OAuthUser" in stmt
    assert "principal is AgentCore::IamEntity" in stmt
    assert "@" not in stmt, "an email reached principal.id; that policy matches nobody"
    _mock_table.get_item.side_effect = None
    _mock_ac.get_policy.return_value = MagicMock()
